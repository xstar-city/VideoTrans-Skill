#!/usr/bin/env python3
"""编辑重跑（-e）上传名映射离线回归测试（自包含可直跑，全离线不跑 ffmpeg、不发网络请求）。

缺陷背景（任务 f6a09b1e0463，2026-12-04 00:12）：
  压缩视频上传形态下（-v / --lipsync / --replace-sub 任一开启），Step 2 会构建
  upload_as_map {上传路径: 视频原名} 并透传 --upload-as。-e 分支只上传 mp3，
  映射随之把 -e 校验名错映射成视频原名（.mp4）——.mp4 不在服务端可见性白名单
  内，-e 校验结构性失败。缺陷发生时（2026-12-04 拍板翻转前）basic 入口默认 --replace-sub 开启即落此形态；拍板后三入口 --replace-sub 均默认关，压缩上传形态仅在显式开启 --replace-sub 或开启 --lipsync/-v 时出现。

修复：--upload-as 构建条件改为 upload_compressed_video and not edit_rerun
（-e 跳过上传，映射无意义），非 -e 路径的映射行为保持不变。

覆盖：
- -e + replace_sub=True（旧死锁条件）：audio_argv 不含 --upload-as，含
  --edit-rerun，上传输入为 mp3。
- -e + replace_sub=False（音频形态）：同样不含 --upload-as。
- 非 -e + replace_sub=True（离线打桩压缩）：audio_argv 仍含 --upload-as，
  映射目标为视频原名，证明修复只作用于 -e。
- basic 入口显式透传 replace_sub：kwargs 中必带该键（不依赖
  process_video_pipeline 签名默认值），默认 False（2026-12-04 拍板翻转）、--replace-sub 为 True。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_edit_rerun_upload_as.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

CLIENT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CLIENT_ROOT))

import video_translate
import video_translate_basic


def _fake_audio_module(captured: list[list[str]]) -> types.ModuleType:
    """替身 audio_translate：捕获 Step 2 构造的 sys.argv，模拟正常退出。

    同时提供编辑重跑收尾分支读取的两个模块级属性（无变更）。
    """
    mod = types.ModuleType("audio_translate")

    def _main():
        captured.append(list(sys.argv))
        raise SystemExit(0)

    mod.main = _main
    mod.edit_rerun_had_changes = set()
    mod.edit_rerun_change_details = {}
    # _subtitle_prepare_stage 在 edit_rerun 早退前先 import 这三个名字
    mod._compute_dest_dir = lambda video_path: video_path.parent.name
    mod._load_task_id = lambda video_path, task_id_dir=None: None
    mod._save_task_id_all = lambda *args, **kwargs: None
    return mod


class _TempVideoCase(unittest.TestCase):
    """每个视频独立目录 + 空 mp4 占位（-e 分支不读文件内容）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.video = Path(self._tmp.name) / "1" / "1.mp4"
        self.video.parent.mkdir()
        self.video.write_bytes(b"x")

    def tearDown(self):
        self._tmp.cleanup()


class TestEditRerunUploadAs(_TempVideoCase):
    """Step 2 的 audio_argv：-e 不得携带 --upload-as，非 -e 照常构建。"""

    def _run(self, **kwargs) -> list[str]:
        captured: list[list[str]] = []
        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.dict(sys.modules,
                            {"audio_translate": _fake_audio_module(captured)}),
            mock.patch.object(
                video_translate, "detect_gpu_available", lambda: False),
        ):
            video_translate.process_video_pipeline(
                [self.video], ["en"], "http://mock",
                # stop_after_translation 让流程在 Step 2 后返回，不触 Step 3 网络
                stop_after_translation=True, **kwargs)
        self.assertEqual(len(captured), 1, "应恰好调用一次 audio_translate.main")
        return captured[0]

    def test_edit_rerun_with_replace_sub_omits_upload_as(self):
        """旧死锁条件（-e + 压缩上传形态）下不再构建 --upload-as。"""
        argv = self._run(replace_sub=True, edit_rerun=True)
        self.assertIn("--edit-rerun", argv)
        self.assertNotIn("--upload-as", argv)
        # -e 只上传 mp3：首个位置参数是 mp3，不是视频原名
        self.assertEqual(argv[1], str(self.video.with_suffix(".mp3")))

    def test_edit_rerun_audio_form_also_omits_upload_as(self):
        """-e + 音频形态（replace_sub=False）同样无 --upload-as。"""
        argv = self._run(replace_sub=False, edit_rerun=True)
        self.assertNotIn("--upload-as", argv)

    def test_non_edit_rerun_keeps_upload_as_map(self):
        """非 -e 的压缩上传形态仍构建 --upload-as（修复只作用于 -e）。"""
        def fake_compress(src, out, **kw):
            out.write_bytes(b"v" * 1024)

        with mock.patch.object(
                video_translate, "compress_video_for_upload", fake_compress), \
                mock.patch.object(
                    video_translate.lsu, "probe_video_stream",
                    side_effect=RuntimeError("mock 探测失败")), \
                mock.patch.object(
                    video_translate, "_subtitle_prepare_stage",
                    lambda *a, **k: {}):
            argv = self._run(replace_sub=True, edit_rerun=False)

        self.assertIn("--upload-as", argv)
        mapping = json.loads(argv[argv.index("--upload-as") + 1])
        # 键必须是压缩上传件的本地路径 str()（与 audio_translate 的
        # upload_as_map.get(str(p)) 键口径对齐）；只校验 values 会漏掉键格式
        # 回归——键若误用 upload_path.name，服务端查表落空回退到本地文件名，
        # stem 错位复发而 values 断言仍绿。
        compressed = video_translate.build_compressed_upload_path(self.video)
        self.assertEqual(mapping, {str(compressed): self.video.name})


class TestBasicEntryReplaceSubExplicit(unittest.TestCase):
    """basic 入口显式透传 replace_sub，不依赖共享签名的默认值。"""

    def _invoke(self, flags: list[str]) -> dict:
        calls = []

        def fake_pipeline(*args, **kwargs):
            calls.append(kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "1" / "1.mp4"
            video.parent.mkdir()
            video.write_bytes(b"x")
            argv = ["video_translate_basic.py", str(video)] + flags
            with contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(
                        video_translate_basic, "resolve_server",
                        lambda local=False: "http://mock"), \
                    mock.patch.object(
                        video_translate_basic, "process_video_pipeline",
                        fake_pipeline):
                video_translate_basic.main()

        self.assertEqual(len(calls), 1, "basic 应恰好调用一次 process_video_pipeline")
        return calls[-1]

    def test_replace_sub_forwarded_explicitly_false_by_default(self):
        """默认：kwargs 含 replace_sub 且为 False（basic --replace-sub 默认关）。"""
        kwargs = self._invoke([])
        self.assertIn("replace_sub", kwargs)
        self.assertIs(kwargs["replace_sub"], False)

    def test_replace_sub_forwarded_true_explicit(self):
        """--replace-sub 显式开启：kwargs 含 replace_sub 且为 True。"""
        kwargs = self._invoke(["--replace-sub"])
        self.assertIn("replace_sub", kwargs)
        self.assertIs(kwargs["replace_sub"], True)

    def test_no_replace_sub_forwarded_false(self):
        """--no-replace-sub：kwargs 含 replace_sub 且为 False。"""
        kwargs = self._invoke(["--no-replace-sub"])
        self.assertIn("replace_sub", kwargs)
        self.assertIs(kwargs["replace_sub"], False)


if __name__ == "__main__":
    unittest.main(verbosity=2)