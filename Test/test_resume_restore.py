#!/usr/bin/env python3
"""video_translate 断点续跑 restore 接线测试（离线，不联网、不跑真实管线）。

覆盖（对齐 2026-12-13 任务书）：
  ① task_exists 假 → restore_task 被调且续跑继续（不删 id）；
  ② restore 也失败（双 404）→ 删除毒 id 标记（后续自动新建任务）；
  ③ task_exists 真 → 不调 restore；
  ④ 失败跑不写回 .vt_task_id（分析失败时磁盘不留 id）。

被测入口：video_translate._subtitle_prepare_stage（Step 1.5 字幕预分析，
复用 task_id 的唯一入口）。用桩 RemoteScriptClient 替换模块内引用，
并在临时目录构造 video_data / segments，避免触真实文件系统结构。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_resume_restore.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import video_translate as vt  # noqa: E402


class FakeClient:
    """桩客户端：只实现被 _subtitle_prepare_stage 消费的方法。"""

    def __init__(self, *, task_exists: bool, restore_result):
        self._task_exists = task_exists
        self.restore_result = restore_result
        self.restore_calls: list[str] = []
        self.upload_calls: list[tuple] = []
        self.run_calls: list[tuple] = []

    def task_exists(self, task_id):
        return self._task_exists

    def restore_task(self, task_id, timeout=1800.0):
        self.restore_calls.append(task_id)
        # 恢复成功时，后续 task_exists 应为真（模拟工作区回来）
        if self.restore_result is not None:
            self._task_exists = True
        return self.restore_result

    def upload(self, file_path, task_id=None, dest_path=None):
        self.upload_calls.append((str(file_path), task_id, dest_path))
        return {"task_id": task_id or "new-task"}

    def run(self, script, args, task_id=None, **kwargs):
        self.run_calls.append((script, list(args), task_id))
        return {"task_id": task_id, "status": "running"}


def _make_env(tmp: Path):
    """构造一份最小 video_data + 本地 segments 目录。"""
    video = tmp / "movie.mp4"
    video.write_bytes(b"fake-video")
    compressed = tmp / "movie_compressed.mp4"
    compressed.write_bytes(b"fake-compressed")
    data = {"upload": compressed}
    segments = tmp / "segments"
    segments.mkdir()
    return video, data, segments


class TestResumeRestore(unittest.TestCase):
    """复用 task_id 时的 restore 接线与失败不写回。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.video, self.data, self.segments = _make_env(self.tmp)
        # 预先写入 .vt_task_id（模拟上次运行留下的标记）
        self.marker = self.tmp / ".vt_task_id"
        self.marker.write_text("old-task", encoding="utf-8")
        self._patches = [
            # build_segments_dir 指向临时 segments
            mock.patch.object(vt, "build_segments_dir",
                              return_value=self.segments),
            mock.patch.object(vt, "build_compressed_upload_path",
                              return_value=self.video.with_name(
                                  "movie_compressed.mp4")),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _run_stage(self, client: FakeClient, *, fail_run: bool = False):
        """在打桩环境里跑 _subtitle_prepare_stage（计划不新鲜 → 走分析路径）。"""
        fake_rc = mock.MagicMock(return_value=client)
        # 计划读不到（None）→ reason 非 None → 走「需重新分析」分支
        with mock.patch.object(vt.subu, "load_subtitle_plan",
                               return_value=(None, "no plan")), \
             mock.patch.object(vt.subu, "load_plan_meta", return_value={}), \
             mock.patch.object(vt.subu, "write_plan_meta"), \
             mock.patch.object(vt, "_atomic_download"), \
             mock.patch.object(vt, "_run_remote_script") as run_script, \
             mock.patch("remote_client.RemoteScriptClient", fake_rc):
            if fail_run:
                run_script.side_effect = RuntimeError("analyze failed")
            return vt._subtitle_prepare_stage(
                {self.video: self.data}, [], "http://node:8000",
                use_gpu=False, edit_rerun=False)

    def test_task_exists_true_no_restore(self):
        """③ task_exists 真 → 不调 restore，直接复用。"""
        client = FakeClient(task_exists=True, restore_result=None)
        self._run_stage(client)
        self.assertEqual(client.restore_calls, [], "任务存在时不得触发 restore")

    def test_task_missing_restore_called_and_continues(self):
        """① task_exists 假 → restore 被调，恢复成功后继续（不删 id）。"""
        client = FakeClient(task_exists=False,
                            restore_result={"status": "restored",
                                            "downloaded": 3, "skipped": 1})
        self._run_stage(client)
        self.assertEqual(client.restore_calls, ["old-task"],
                         "任务不存在时应调用 restore_task")
        # 续跑继续：走了上传（分析源上传到恢复后的任务目录）
        self.assertTrue(client.upload_calls, "restore 成功后应继续上传分析源")
        # 毒 id 未被删除（标记仍在且仍为 old-task）
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.marker.read_text(encoding="utf-8"), "old-task")

    def test_restore_also_missing_rebuilds_task(self):
        """② restore 也失败（双 404）→ 删除毒 id 并新建任务（标记换新 id）。"""
        client = FakeClient(task_exists=False, restore_result=None)
        self._run_stage(client)
        self.assertEqual(client.restore_calls, ["old-task"])
        # 新任务分析成功后回写：标记存在但已不是旧毒 id
        self.assertTrue(self.marker.exists())
        self.assertNotEqual(self.marker.read_text(encoding="utf-8"), "old-task",
                            "双 404 应删毒 id 并换成新任务 id")

    def test_failed_run_does_not_write_back_task_id(self):
        """④ 分析失败 → 不写回 .vt_task_id（不留毒 id）。"""
        client = FakeClient(task_exists=False, restore_result=None)
        with self.assertRaises(vt.ClientFatalError):
            self._run_stage(client, fail_run=True)
        # 失败后磁盘上不得存在 .vt_task_id（旧毒 id 已删、新 id 未回写）
        self.assertFalse(self.marker.exists(),
                         "字幕分析失败时不得回写 .vt_task_id")


if __name__ == "__main__":
    unittest.main(verbosity=2)
