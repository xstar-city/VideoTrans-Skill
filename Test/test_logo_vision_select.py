#!/usr/bin/env python3
"""logo_vision_select 离线测试（自包含可直跑，全离线不跑 ffmpeg、不发网络请求）。

服务端化后的编排测试：fake RemoteScriptClient 记录 upload/run/wait/download/
delete 调用，frames_provider 注入伪造帧。覆盖上传/执行/下载/清理全链参数、
独立任务链式建任务（不复用主任务 id）、fallback 两路、wait/download 失败、
失败日志透出 HTTP 状态码、非法 corner、stat_scores 注入、片头帧常量、
client 为 None 防御、模块不再含网关符号。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_logo_vision_select.py
"""
from __future__ import annotations

import json
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logo_vision_select
from logo_vision_select import VISION_SAMPLE_FRACTIONS, select_logo_corner


class _FakeClient:
    """远程客户端 fake：记录 upload/run/wait/download/delete 调用，可编程失败。

    calls 为统一时间线（按调用发生顺序追加 (方法名, 关键参数) 元组），供时序断言。
    """

    def __init__(self, payload=None, *, fail_wait=False, fail_download=False,
                 wait_raises=None, download_raises=None):
        self.uploads = []      # (path, task_id, dest_path)
        self.runs = []         # (script, args, task_id)
        self.waits = []        # (task_id, timeout)
        self.downloads = []    # (task_id, remote_path, local_path)
        self.deletes = []      # dict(files=..., dirs=...)
        self.calls = []        # 统一时间线：(方法名, 关键参数)
        self._payload = payload
        self._fail_wait = fail_wait
        self._fail_download = fail_download
        self._wait_raises = wait_raises
        self._download_raises = download_raises
        self._next_task = "task-1"

    def upload(self, file_path, task_id=None, dest_path=None):
        self.uploads.append((Path(file_path), task_id, dest_path))
        self.calls.append(("upload", dest_path))
        if task_id is None:
            tid, self._next_task = self._next_task, self._next_task + "+"
        else:
            tid = task_id
        return {"task_id": tid}

    def run(self, script, args, task_id=None):
        self.runs.append((script, list(args), task_id))
        self.calls.append(("run", script))
        return {"task_id": task_id}

    def wait(self, task_id, timeout=None):
        self.waits.append((task_id, timeout))
        self.calls.append(("wait", task_id))
        if self._wait_raises is not None:
            raise self._wait_raises
        if self._fail_wait:
            raise TimeoutError("idle timeout")
        return {"status": "done"}

    def download(self, task_id, remote_path, local_path=None):
        self.downloads.append((task_id, remote_path, local_path))
        self.calls.append(("download", remote_path))
        if self._download_raises is not None:
            raise self._download_raises
        if self._fail_download:
            raise RuntimeError("404")
        Path(local_path).write_text(json.dumps(self._payload), encoding="utf-8")

    def delete_files(self, task_id, files=None, dirs=None):
        self.deletes.append({"files": files, "dirs": dirs})
        self.calls.append(("delete", files))
        return {}


def _ok_payload(corner="br", reason="右下留白", detected=None, model=None):
    return {"status": "ok", "corner": corner, "reason": reason,
            "model": model or "srv", "vision_corner": corner,
            "detected": detected if detected is not None else
            {"tr": None, "br": None, "bl": None, "tl": None},
            "stat_scores": {"tr": 0.001, "br": 0.001, "bl": 0.001, "tl": 0.001},
            "fallback_reason": None}


def _fake_frames(_video_path):
    return [Path("f1.jpg"), Path("f2.jpg"), Path("f3.jpg"), Path("f4.jpg")]


def _stat_arg(run_args) -> str:
    """从 run 的 args 里取出 --stat-scores 的值。"""
    idx = run_args.index("--stat-scores")
    return run_args[idx + 1]


def _out_arg(run_args) -> str:
    """从 run 的 args 里取出 --out 的值。"""
    idx = run_args.index("--out")
    return run_args[idx + 1]


class TestSelectLogoCorner(unittest.TestCase):
    """select_logo_corner 服务端化编排（fake client + frames_provider，全离线）。"""

    def test_normal_selection(self):
        """正常：六字段齐全；上传 4 帧、执行 stage、等待、下载、清理。"""
        client = _FakeClient(payload=_ok_payload())
        result = select_logo_corner(
            "fake.mp4", client=client,
            frames_provider=_fake_frames, stat_scores={"tr": 0.001})
        self.assertIsInstance(result, dict)
        for key in ("corner", "reason", "model", "vision_corner", "detected", "stat_scores"):
            self.assertIn(key, result)
        self.assertEqual(result["corner"], "br")

        self.assertEqual(len(client.uploads), 4)
        self.assertEqual([u[2] for u in client.uploads],
                         [f"logo_frames/frame_{i:02d}.jpg" for i in range(1, 5)])
        self.assertEqual(len(client.runs), 1)
        script, args, task_id = client.runs[0]
        self.assertEqual(script, "logo_corner_stage.py")
        self.assertIn("--frames-dir", args)
        self.assertIn("logo_frames", args)
        self.assertIn("--stat-scores", args)
        self.assertEqual(json.loads(_stat_arg(args)), {"tr": 0.001})
        self.assertEqual(_out_arg(args), "segments/logo-corner.json")
        self.assertEqual(task_id, "task-1")               # 独立任务：首帧上传建的任务 id
        self.assertEqual(len(client.waits), 1)
        self.assertEqual(client.downloads[0][1], "segments/logo-corner.json")
        # 统一时间线：4 次上传 → 执行 → 等待 → 下载；delete 位于 download 之后
        self.assertEqual([c[0] for c in client.calls],
                         ["upload"] * 4 + ["run", "wait", "download", "delete"])
        self.assertGreater(
            [c[0] for c in client.calls].index("delete"),
            [c[0] for c in client.calls].index("download"))
        # 清理了帧目录与结果文件
        self.assertEqual(len(client.deletes), 1)
        self.assertEqual(client.deletes[0]["files"][0], "segments/logo-corner.json")
        self.assertIn("logo_frames", client.deletes[0]["dirs"])

    def test_independent_task_chain(self):
        """独立任务链式：首帧 upload task_id=None 自动建任务，后续帧复用其 id。"""
        client = _FakeClient(payload=_ok_payload())
        select_logo_corner("fake.mp4", client=client,
                           frames_provider=_fake_frames, stat_scores={})
        self.assertIsNone(client.uploads[0][1])                    # 首帧无 task_id（自动建任务）
        first_task = "task-1"                                      # fake 首帧返回值
        self.assertTrue(all(u[1] == first_task for u in client.uploads[1:]))
        self.assertEqual(client.runs[0][2], first_task)            # 执行也挂同一个独立任务

    def test_fallback_payload_returns_none(self):
        """服务端 status=fallback → 返回 None。"""
        client = _FakeClient(payload={"status": "fallback", "corner": None})
        result = select_logo_corner("fake.mp4", client=client,
                                    frames_provider=_fake_frames, stat_scores={})
        self.assertIsNone(result)

    def test_wait_and_download_failures_return_none(self):
        """wait 超时 / download 失败 → 返回 None 不抛异常。"""
        client = _FakeClient(payload=_ok_payload(),
                             wait_raises=TimeoutError("read timeout"))
        self.assertIsNone(select_logo_corner(
            "fake.mp4", client=client,
            frames_provider=_fake_frames, stat_scores={}))

        client2 = _FakeClient(payload=_ok_payload(),
                              download_raises=RuntimeError("404"))
        self.assertIsNone(select_logo_corner(
            "fake.mp4", client=client2,
            frames_provider=_fake_frames, stat_scores={}))

    def test_http_status_code_in_failure_log(self):
        """失败日志透出 HTTP 状态码（403/404/409 现场可辨），仍返回 None。"""
        import io
        from contextlib import redirect_stdout

        class _HttpError(Exception):
            response = types.SimpleNamespace(status_code=403)

        client = _FakeClient(payload=_ok_payload(), wait_raises=_HttpError("forbidden"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = select_logo_corner(
                "fake.mp4", client=client,
                frames_provider=_fake_frames, stat_scores={})
        self.assertIsNone(result)
        self.assertIn("(403)", buf.getvalue())

    def test_http_detail_in_failure_log(self):
        """失败日志透出响应体 detail（区分白名单/可见性/占用闸门），含状态码。"""
        import io
        from contextlib import redirect_stdout

        class _Resp:
            status_code = 403

            def json(self):
                return {"detail": "脚本不在白名单内: logo_corner_stage.py"}

        class _HttpError(Exception):
            response = _Resp()

        client = _FakeClient(payload=_ok_payload(), wait_raises=_HttpError("forbidden"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = select_logo_corner(
                "fake.mp4", client=client,
                frames_provider=_fake_frames, stat_scores={})
        self.assertIsNone(result)
        out = buf.getvalue()
        self.assertIn("(403)", out)
        self.assertIn("脚本不在白名单内", out)

    def test_http_detail_missing_or_truncated(self):
        """detail 解析失败不打冒号段；超长 detail 截断到 160 字符。"""
        import io
        from contextlib import redirect_stdout

        class _BadJsonResp:
            status_code = 403

            def json(self):
                raise ValueError("no json")

        class _BadJsonError(Exception):
            response = _BadJsonResp()

        client = _FakeClient(payload=_ok_payload(), wait_raises=_BadJsonError("x"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = select_logo_corner(
                "fake.mp4", client=client,
                frames_provider=_fake_frames, stat_scores={})
        self.assertIsNone(result)
        out = buf.getvalue()
        self.assertIn("(403)", out)
        self.assertNotIn("：", out)              # 无 detail → 不加全角冒号段

        long_detail = "长" * 200

        class _LongResp:
            status_code = 409

            def json(self):
                return {"detail": long_detail}

        class _LongError(Exception):
            response = _LongResp()

        client2 = _FakeClient(payload=_ok_payload(), wait_raises=_LongError("x"))
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            result2 = select_logo_corner(
                "fake.mp4", client=client2,
                frames_provider=_fake_frames, stat_scores={})
        self.assertIsNone(result2)
        out2 = buf2.getvalue()
        self.assertIn("(409)", out2)
        self.assertIn("长" * 160, out2)          # 前 160 字符保留
        self.assertNotIn("长" * 161, out2)       # 超出部分被截断

    def test_invalid_corner_in_payload_returns_none(self):
        """payload status=ok 但 corner 非法 → None。"""
        client = _FakeClient(payload={"status": "ok", "corner": "center"})
        self.assertIsNone(select_logo_corner(
            "fake.mp4", client=client,
            frames_provider=_fake_frames, stat_scores={}))

    def test_stat_scores_injection(self):
        """stat_scores 注入：传值原样进 --stat-scores；None 时走本地 compute（注入缝）。"""
        client = _FakeClient(payload=_ok_payload())
        select_logo_corner("fake.mp4", client=client,
                           frames_provider=_fake_frames, stat_scores={"tr": 0.5})
        self.assertEqual(json.loads(_stat_arg(client.runs[0][1])), {"tr": 0.5})

        # stat_scores=None：monkeypatch compute_corner_scores 返回 {} 免跑 ffmpeg
        orig = logo_vision_select.compute_corner_scores
        logo_vision_select.compute_corner_scores = lambda _p: {}
        try:
            client2 = _FakeClient(payload=_ok_payload())
            select_logo_corner("fake.mp4", client=client2,
                               frames_provider=_fake_frames, stat_scores=None)
        finally:
            logo_vision_select.compute_corner_scores = orig
        self.assertEqual(_stat_arg(client2.runs[0][1]), "{}")

    def test_client_none_returns_none(self):
        """防御：client 传 None → 返回 None 不抛异常。"""
        self.assertIsNone(select_logo_corner(
            "fake.mp4", client=None, frames_provider=_fake_frames, stat_scores={}))


class TestConstantsAndSymbols(unittest.TestCase):
    """常量与符号面：片头帧保留、模块不再含网关符号。"""

    def test_head_frame_fraction(self):
        """视觉抽帧时点首值 0.01（片头帧保留，片头台标/审核编号不漏判）。"""
        self.assertEqual(VISION_SAMPLE_FRACTIONS[0], 0.01)

    def test_no_gateway_symbols(self):
        """模块不再含 DEFAULT_VISION_MODELS 属性，源码全文不含 NEWAPI 任意形式。"""
        self.assertFalse(hasattr(logo_vision_select, "DEFAULT_VISION_MODELS"))
        self.assertFalse(hasattr(logo_vision_select, "_post_json_urllib"))
        src = Path(logo_vision_select.__file__).read_text(encoding="utf-8")
        self.assertNotIn("NEWAPI", src)
        self.assertNotIn("urllib", src)
        self.assertNotIn("api_key", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
