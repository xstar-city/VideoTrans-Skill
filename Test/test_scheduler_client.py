#!/usr/bin/env python3
"""调度器任务客户端离线测试（自包含可直跑，不碰真实网络、不写用户真实 HOME）。

覆盖：
  A. PAT 读取（临时 HOME）：去空白 / 缺失或为空抛 FileNotFoundError / 构造传 pat 不读文件；
  B. 提交摘要与持久提交键：摘要顺序无关、size 变化与新增文件变化、原子写、损坏或缺 idempotency_key/request_digest 返回 None（job_id=None 合法）；
  C. SchedulerClient 协议：登记/查询/取消/分配/释放/续租/确认/结果/链接签发与撤销（本地 stub 调度器）；
  D. remote_client 会话令牌：模块级默认继承、显式覆盖、清除、api_key 优先、构造时快照；
  E. JobSession.ensure 全流程：登记→分配（排队/50x 容错/Ctrl+C 撤销）→续租线程→释放；
     release 幂等、cancel/confirm、cancel_active_job 活动会话登记。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_scheduler_client.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest

import requests
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys_path_insert = str(Path(__file__).resolve().parent.parent)
import sys  # noqa: E402

if sys_path_insert not in sys.path:
    sys.path.insert(0, sys_path_insert)

import remote_client  # noqa: E402
import scheduler_client  # noqa: E402
from remote_client import RemoteScriptClient  # noqa: E402
from scheduler_client import (  # noqa: E402
    JobClosed,
    JobSession,
    SchedulerClient,
    SchedulerError,
    cancel_active_job,
    clear_submission_state,
    compute_request_digest,
    confirm_active_delivery,
    declare_batch_task,
    declare_batch_task_ids,
    load_pat,
    load_submission_state,
    pat_path,
    save_submission_state,
    submission_state_path,
)


# ─── 离线 stub 调度器 ──────────────────────────────────────────


# 路由哨兵：不回任何响应直接断连（模拟网络层故障/连接被重置）
_DROP_CONNECTION = object()


class _StubSchedulerHandler(BaseHTTPRequestHandler):
    """按 (method, path) 路由 canned 响应的本地调度器桩。"""

    routes: dict = {}
    requests: list = []

    def log_message(self, fmt, *args):
        pass

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            body = None
        type(self).requests.append({
            "method": method,
            "path": self.path,
            "body": body,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        queue = type(self).routes.get((method, self.path))
        if not queue:
            status, payload = 404, {"detail": {"message": f"未配置路由: {method} {self.path}"}}
        elif len(queue) > 1:
            status, payload = queue.pop(0)
        else:
            # 最后一条响应常驻复用
            status, payload = queue[0]
        if status is _DROP_CONNECTION:
            # 模拟连接被断开：不发响应直接关闭连接
            self.close_connection = True
            return
        if isinstance(payload, (bytes, bytearray)):
            # 原始字节响应（离线取回文件下载用）
            data = bytes(payload)
            content_type = "application/octet-stream"
        else:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
            content_type = "application/json; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_POST(self):  # noqa: N802
        self._handle("POST")


def _route(method: str, path: str, status: int, payload) -> None:
    """登记一条 stub 响应（同路由多条按 FIFO 消费，最后一条常驻）。"""
    _StubSchedulerHandler.routes.setdefault((method, path), []).append((status, payload))


def _recorded(method: str | None = None, path: str | None = None) -> list[dict]:
    """返回 stub 收到的请求记录（可按方法/路径过滤）。"""
    out = []
    for rec in _StubSchedulerHandler.requests:
        if method is not None and rec["method"] != method:
            continue
        if path is not None and rec["path"] != path:
            continue
        out.append(rec)
    return out


class _StubServerMixin:
    """起一个独立线程的本地 stub 调度器（随机端口）。"""

    @classmethod
    def setUpClass(cls):
        cls._server = ThreadingHTTPServer(("127.0.0.1", 0), _StubSchedulerHandler)
        cls._server.daemon_threads = True
        cls._thread = threading.Thread(target=cls._server.serve_forever, daemon=True)
        cls._thread.start()
        cls.stub_url = f"http://127.0.0.1:{cls._server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls._server.shutdown()
        cls._server.server_close()
        cls._thread.join(timeout=2)

    def setUp(self):
        _StubSchedulerHandler.routes = {}
        _StubSchedulerHandler.requests = []


# ─── A. PAT ────────────────────────────────────────────────────


class TestPat(unittest.TestCase):
    """PAT 路径与读取（临时 HOME）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._home_patch = mock.patch.object(
            scheduler_client.Path, "home", return_value=self.home)
        self._home_patch.start()

    def tearDown(self):
        self._home_patch.stop()
        self._tmp.cleanup()

    def test_load_pat_returns_stripped_content(self):
        """pat 文件存在 → 返回去除空白内容。"""
        path = pat_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("  pat-abc-123 \n", encoding="utf-8")
        self.assertEqual(load_pat(), "pat-abc-123")
        self.assertEqual(path, self.home / ".videotrans" / "newapi_pat")

    def test_load_pat_missing_raises_with_path(self):
        """文件缺失 → FileNotFoundError 且文案含 newapi_pat 路径。"""
        with self.assertRaises(FileNotFoundError) as cm:
            load_pat()
        msg = str(cm.exception)
        self.assertIn("newapi_pat", msg)
        self.assertIn(str(pat_path()), msg)

    def test_load_pat_blank_raises(self):
        """文件存在但为空 → 同样抛 FileNotFoundError。"""
        path = pat_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("  \n\t", encoding="utf-8")
        with self.assertRaises(FileNotFoundError):
            load_pat()

    def test_client_with_pat_param_does_not_read_file(self):
        """构造传 pat 参数 → 惰性不读文件（load_pat 未被调用）。"""
        with mock.patch.object(scheduler_client, "load_pat") as load_mock:
            client = SchedulerClient("http://127.0.0.1:1", pat="inject-pat")
            load_mock.assert_not_called()
            self.assertEqual(client._headers(), {"Authorization": "Bearer inject-pat"})
            load_mock.assert_not_called()

    def test_client_lazy_load_pat_on_first_request(self):
        """不传 pat → 构造时不读文件，首次取头像时才调用 load_pat。"""
        with mock.patch.object(scheduler_client, "load_pat", return_value="lazy-pat") as load_mock:
            client = SchedulerClient("http://127.0.0.1:1")
            load_mock.assert_not_called()
            self.assertEqual(client._headers(), {"Authorization": "Bearer lazy-pat"})
            load_mock.assert_called_once()


# ─── B. 提交摘要与持久键 ───────────────────────────────────────


class TestDigestAndState(unittest.TestCase):
    """compute_request_digest 与 .vt_job.json 持久化。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _make(self, name: str, size: int) -> Path:
        p = self.root / name
        p.write_bytes(b"x" * size)
        return p

    def test_digest_order_independent_same_size(self):
        """同名同 size 两文件任意顺序摘要相等。"""
        a = self._make("a.mp4", 10)
        b = self._make("b.mp4", 20)
        d1 = compute_request_digest([a, b])
        d2 = compute_request_digest([str(b), str(a)])
        self.assertEqual(d1, d2)
        self.assertEqual(len(d1), 64)
        self.assertTrue(all(c in "0123456789abcdef" for c in d1))

    def test_digest_changes_on_size_change(self):
        """文件 size 变化 → 摘要变化。"""
        a = self._make("a.mp4", 10)
        d1 = compute_request_digest([a])
        a.write_bytes(b"y" * 11)
        d2 = compute_request_digest([a])
        self.assertNotEqual(d1, d2)

    def test_digest_changes_on_added_file(self):
        """新增文件 → 摘要变化。"""
        a = self._make("a.mp4", 10)
        b = self._make("b.mp4", 10)
        d1 = compute_request_digest([a])
        d2 = compute_request_digest([a, b])
        self.assertNotEqual(d1, d2)

    def test_digest_missing_file_raises(self):
        """输入文件缺失 → FileNotFoundError。"""
        with self.assertRaises(FileNotFoundError):
            compute_request_digest([self.root / "不存在.mp4"])

    def test_digest_ignores_content_same_size_and_name(self):
        """口径仅含文件名与字节数：同名同 size 内容不同摘要相同。"""
        a = self._make("a.mp4", 10)
        d1 = compute_request_digest([a])
        a.write_bytes(b"z" * 10)
        d2 = compute_request_digest([a])
        self.assertEqual(d1, d2)

    def test_state_roundtrip(self):
        """save/load 往返且路径为 state_dir/.vt_job.json。"""
        data = {"job_id": "job-1", "idempotency_key": "key-1",
                "request_digest": "dig-1", "scheduler_url": "http://s:8000"}
        path = save_submission_state(self.state_dir, data)
        self.assertEqual(path, submission_state_path(self.state_dir))
        self.assertEqual(path.name, ".vt_job.json")
        self.assertEqual(load_submission_state(self.state_dir), data)

    def test_state_corrupt_json_returns_none(self):
        """损坏 JSON → 打印警告并返回 None，不抛异常。"""
        submission_state_path(self.state_dir).write_text("{bad json", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertIsNone(load_submission_state(self.state_dir))
        self.assertIn("警告", buf.getvalue())

    def test_state_missing_digest_or_key_returns_none(self):
        """缺 request_digest 或缺 idempotency_key → 视为损坏返回 None。"""
        for data in (
            {"job_id": "j", "idempotency_key": "k"},
            {"job_id": "j", "request_digest": "d"},
        ):
            save_submission_state(self.state_dir, data)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertIsNone(load_submission_state(self.state_dir))
            self.assertIn("警告", buf.getvalue())

    def test_state_job_id_none_is_valid(self):
        """job_id=None（登记响应丢失）属合法中间态，load 正常返回。"""
        data = {"job_id": None, "idempotency_key": "k", "request_digest": "d"}
        save_submission_state(self.state_dir, data)
        self.assertEqual(load_submission_state(self.state_dir), data)

    def test_state_missing_file_returns_none(self):
        """文件不存在 → None，无警告。"""
        self.assertIsNone(load_submission_state(self.state_dir))

    def test_clear_submission_state(self):
        """clear 后 load 为 None；重复 clear 静默。"""
        save_submission_state(self.state_dir, {
            "job_id": "j", "idempotency_key": "k", "request_digest": "d"})
        clear_submission_state(self.state_dir)
        self.assertIsNone(load_submission_state(self.state_dir))
        clear_submission_state(self.state_dir)  # 不存在时不抛

    def test_save_is_atomic_no_tmp_leftover(self):
        """save 原子写：目录内只有 .vt_job.json，无残留 .tmp。"""
        save_submission_state(self.state_dir, {
            "job_id": "j", "idempotency_key": "k", "request_digest": "d"})
        names = sorted(p.name for p in self.state_dir.iterdir())
        self.assertEqual(names, [".vt_job.json"])

    def test_save_file_lock_winerror_32_or_5_raises_friendly_error(self):
        """Windows 共享冲突(32)/拒绝访问(5) → RuntimeError 友好文案并保留原异常链。"""
        data = {"job_id": "j", "idempotency_key": "k", "request_digest": "d"}
        for winerror in (32, 5):
            with self.subTest(winerror=winerror):
                err = PermissionError(13, "in use", None, winerror)
                with mock.patch.object(Path, "write_text", side_effect=err):
                    with self.assertRaises(RuntimeError) as cm:
                        save_submission_state(self.state_dir, data)
                msg = str(cm.exception)
                self.assertIn("已有客户端正在处理此目录的任务，请等它结束或换目录", msg)
                self.assertIn(str(submission_state_path(self.state_dir)), msg)
                self.assertIs(cm.exception.__cause__, err)
                self.assertFalse((self.state_dir / ".vt_job.json.tmp").exists())

    def test_save_other_oserror_propagates_and_cleans_tmp(self):
        """普通 OSError（winerror 非 32/5/None）→ 原样上抛并清理 .tmp。"""
        err = OSError("disk full")
        data = {"job_id": "j", "idempotency_key": "k", "request_digest": "d"}
        with mock.patch.object(Path, "write_text", side_effect=err):
            with self.assertRaises(OSError) as cm:
                save_submission_state(self.state_dir, data)
        self.assertIs(cm.exception, err)
        self.assertFalse((self.state_dir / ".vt_job.json.tmp").exists())


# ─── C. SchedulerClient 协议 ───────────────────────────────────


class TestSchedulerClientProtocol(_StubServerMixin, unittest.TestCase):
    """SchedulerClient 各端点请求形状与错误映射（本地 stub）。"""

    def _client(self) -> SchedulerClient:
        return SchedulerClient(self.stub_url, pat="test-pat", timeout=5)

    def test_register_job_request_and_result(self):
        """register_job：POST /jobs，四字段 body + Bearer PAT；200 带 job_id。"""
        _route("POST", "/jobs", 200, {"job_id": "job-1", "status": "queued"})
        result = self._client().register_job("client-1", "idem-1", "dig-1")
        self.assertEqual(result["job_id"], "job-1")
        recs = _recorded("POST", "/jobs")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["body"], {
            "client_id": "client-1",
            "idempotency_key": "idem-1",
            "node_type": "vt",
            "request_digest": "dig-1",
        })
        self.assertEqual(recs[0]["headers"].get("authorization"), "Bearer test-pat")

    def test_register_job_source_language_body(self):
        """source_language 登记：报文带 source_language、不带 node_type（二选一）。"""
        _route("POST", "/jobs", 200, {"job_id": "job-sl-1"})
        result = self._client().register_job("c", "k", "d",
                                             source_language="en")
        self.assertEqual(result["job_id"], "job-sl-1")
        body = _recorded("POST", "/jobs")[0]["body"]
        self.assertEqual(body, {
            "client_id": "c",
            "idempotency_key": "k",
            "source_language": "en",
            "request_digest": "d",
        })

    def test_register_job_source_language_conflicts_with_explicit_type(self):
        """source_language 与显式 node_type 同给 → ValueError，零 HTTP 请求。"""
        with self.assertRaises(ValueError) as cm:
            self._client().register_job("c", "k", "d", node_type="vt",
                                        source_language="en")
        self.assertIn("不可同时指定", str(cm.exception))
        self.assertEqual(_recorded("POST", "/jobs"), [], "冲突须在发请求前拒绝")

    def test_register_job_201_with_custom_node_type(self):
        """201 也视为成功，node_type 进 body。"""
        _route("POST", "/jobs", 201, {"job_id": "job-2"})
        result = self._client().register_job("c", "k", "d", node_type="tbdub")
        self.assertEqual(result["job_id"], "job-2")
        self.assertEqual(_recorded("POST", "/jobs")[0]["body"]["node_type"], "tbdub")

    def test_register_job_missing_job_id_raises(self):
        """200 响应缺 job_id → SchedulerError。"""
        _route("POST", "/jobs", 200, {"status": "queued"})
        with self.assertRaises(SchedulerError):
            self._client().register_job("c", "k", "d")

    def test_register_job_409_conflict(self):
        """409 → SchedulerError(status_code=409)，文案含提交键冲突与 --new-task。"""
        _route("POST", "/jobs", 409, {"detail": {"message": "conflict"}})
        with self.assertRaises(SchedulerError) as cm:
            self._client().register_job("c", "k", "d")
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("提交键冲突", str(cm.exception))
        self.assertIn("--new-task", str(cm.exception))

    def test_register_job_403_forbidden(self):
        """403 → 无权操作文案（不含 --new-task/新建任务引导）。"""
        _route("POST", "/jobs", 403, {"detail": {"message": "forbidden"}})
        with self.assertRaises(SchedulerError) as cm:
            self._client().register_job("c", "k", "d")
        self.assertEqual(cm.exception.status_code, 403)
        msg = str(cm.exception)
        self.assertIn("无权", msg)
        self.assertNotIn("--new-task", msg)
        self.assertNotIn("新建", msg)
        self.assertIn("PAT", msg)

    def test_register_job_401_auth(self):
        """401 → SchedulerError(status_code=401)，文案含鉴权失败。"""
        _route("POST", "/jobs", 401, {"detail": "invalid token"})
        with self.assertRaises(SchedulerError) as cm:
            self._client().register_job("c", "k", "d")
        self.assertEqual(cm.exception.status_code, 401)
        self.assertIn("鉴权失败", str(cm.exception))

    def test_register_job_503_detail_message(self):
        """503 → detail.message 透传。"""
        _route("POST", "/jobs", 503, {"detail": {"message": "额度不足，请充值"}})
        with self.assertRaises(SchedulerError) as cm:
            self._client().register_job("c", "k", "d")
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("额度不足，请充值", str(cm.exception))

    def test_register_job_503_no_message_default(self):
        """503 无 detail → 默认文案。"""
        _route("POST", "/jobs", 503, {})
        with self.assertRaises(SchedulerError) as cm:
            self._client().register_job("c", "k", "d")
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("调度器暂时不可用", str(cm.exception))

    def test_register_job_503_non_quota_default_wording(self):
        """503 非 quota 无 detail → 文案为「拥塞或维护中」。"""
        _route("POST", "/jobs", 503, {})
        with self.assertRaises(SchedulerError) as cm:
            self._client().register_job("c", "k", "d")
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("拥塞或维护中", str(cm.exception))

    def test_detail_matches_quota_message_case_insensitive(self):
        """quota 判定对 message 大小写不敏感。"""
        self.assertTrue(scheduler_client._detail_matches_quota(
            {"message": "QUOTA 已用尽"}))
        self.assertTrue(scheduler_client._detail_matches_quota(
            {"message": "余额不足"}))
        self.assertFalse(scheduler_client._detail_matches_quota(
            {"message": "暂时拥塞"}))

    def test_register_job_other_error(self):
        """其他非 2xx → SchedulerError 含 HTTP 码与 detail。"""
        _route("POST", "/jobs", 500, {"detail": {"message": "内部错误"}})
        with self.assertRaises(SchedulerError) as cm:
            self._client().register_job("c", "k", "d")
        self.assertEqual(cm.exception.status_code, 500)
        self.assertIn("任务登记失败 (HTTP 500)", str(cm.exception))
        self.assertIn("内部错误", str(cm.exception))

    def test_get_job_and_404(self):
        """GET /jobs/{job_id}；404 → SchedulerError(404)。"""
        _route("GET", "/jobs/job-1", 200, {"job_id": "job-1", "status": "running"})
        self.assertEqual(self._client().get_job("job-1")["status"], "running")
        self.assertEqual(_recorded("GET", "/jobs/job-1")[0]["method"], "GET")
        _route("GET", "/jobs/job-404", 404, {"detail": {"message": "任务不存在"}})
        with self.assertRaises(SchedulerError) as cm:
            self._client().get_job("job-404")
        self.assertEqual(cm.exception.status_code, 404)
        self.assertIn("任务不存在", str(cm.exception))

    def test_cancel_job(self):
        """POST /jobs/{job_id}/cancel。"""
        _route("POST", "/jobs/job-1/cancel", 200, {"job_id": "job-1", "status": "cancelling"})
        result = self._client().cancel_job("job-1")
        self.assertEqual(result["status"], "cancelling")
        self.assertEqual(len(_recorded("POST", "/jobs/job-1/cancel")), 1)

    def test_allocate_200_returns_allocation(self):
        """allocate 200 → 返回含关键字段的 dict，body 含 job_id/client_id。"""
        alloc = {
            "url": "http://node:8000", "job_id": "job-1", "sid": "sid-1",
            "instance_id": "inst-1", "epoch": 3, "session_token": "sess-tok",
            "expires_at": "2026-12-16T01:00:00Z",
        }
        _route("POST", "/allocate", 200, alloc)
        result = self._client().allocate("job-1", "client-1")
        self.assertEqual(result, alloc)
        rec = _recorded("POST", "/allocate")[0]
        self.assertEqual(rec["body"], {"job_id": "job-1", "client_id": "client-1"})

    def test_allocate_200_missing_url_raises(self):
        """200 缺 url → SchedulerError。"""
        payload = {
            "url": "http://node:8000", "job_id": "job-1", "sid": "s",
            "instance_id": "i", "epoch": 1, "session_token": "t",
        }
        payload.pop("url")
        _route("POST", "/allocate", 200, payload)
        with self.assertRaises(SchedulerError):
            self._client().allocate("job-1", "client-1")

    def test_allocate_200_missing_session_token_raises(self):
        """200 缺 session_token → SchedulerError。"""
        payload = {
            "url": "http://node:8000", "job_id": "job-1", "sid": "s",
            "instance_id": "i", "epoch": 1,
        }
        _route("POST", "/allocate", 200, payload)
        with self.assertRaises(SchedulerError):
            self._client().allocate("job-1", "client-1")

    def test_allocate_202_returns_none(self):
        """202 未获配（排队中）→ None。"""
        _route("POST", "/allocate", 202, {"detail": {"message": "排队中", "position": 2}})
        self.assertIsNone(self._client().allocate("job-1", "client-1"))

    def test_allocate_error_passes_detail(self):
        """allocate 非 2xx → SchedulerError 透传 detail.message。"""
        _route("POST", "/allocate", 403, {"detail": {"message": "余额不足"}})
        with self.assertRaises(SchedulerError) as cm:
            self._client().allocate("job-1", "client-1")
        self.assertEqual(cm.exception.status_code, 403)
        self.assertIn("余额不足", str(cm.exception))

    def test_release_renew_confirm_four_tuple(self):
        """release/renew/confirm 的 POST 路径与四元组 body 正确。"""
        _route("POST", "/release", 200, {"ok": True})
        _route("POST", "/jobs/job-1/renew", 200, {"ok": True})
        _route("POST", "/jobs/job-1/confirm", 200, {"confirmed": True})
        client = self._client()
        expected = {"job_id": "job-1", "sid": "sid-1",
                    "instance_id": "inst-1", "epoch": 4}
        self.assertTrue(client.release("job-1", "sid-1", "inst-1", 4)["ok"])
        self.assertTrue(client.renew("job-1", "sid-1", "inst-1", 4)["ok"])
        self.assertTrue(client.confirm_delivery("job-1", "sid-1", "inst-1", 4)["confirmed"])
        self.assertEqual(_recorded("POST", "/release")[0]["body"], expected)
        self.assertEqual(_recorded("POST", "/jobs/job-1/renew")[0]["body"], expected)
        self.assertEqual(_recorded("POST", "/jobs/job-1/confirm")[0]["body"], expected)

    def test_release_error_passes_detail(self):
        """release 非 2xx → SchedulerError 透传 detail.message。"""
        _route("POST", "/release", 403, {"detail": {"message": "归属不符"}})
        with self.assertRaises(SchedulerError) as cm:
            self._client().release("job-1", "sid-1", "inst-1", 4)
        self.assertEqual(cm.exception.status_code, 403)
        self.assertIn("归属不符", str(cm.exception))

    def test_get_result_path(self):
        """GET /jobs/{job_id}/result。"""
        _route("GET", "/jobs/job-1/result", 200, {"available": True})
        result = self._client().get_result("job-1")
        self.assertTrue(result["available"])
        self.assertEqual(len(_recorded("GET", "/jobs/job-1/result")), 1)

    def test_submit_batch_sorted_unique_body(self):
        """submit_batch：POST /jobs/{id}/batch，四元组 + 去重排序 task_ids + client_id。"""
        _route("POST", "/jobs/job-1/batch", 200, {"ok": True})
        result = self._client().submit_batch(
            "job-1", "sid-1", "inst-1", 4, ["b", "a", "b"], "client-1")
        self.assertTrue(result["ok"])
        rec = _recorded("POST", "/jobs/job-1/batch")[0]
        self.assertEqual(rec["body"], {
            "job_id": "job-1", "sid": "sid-1", "instance_id": "inst-1",
            "epoch": 4, "task_ids": ["a", "b"], "client_id": "client-1"})

    def test_submit_batch_requires_client_id(self):
        """submit_batch 不传 client_id → TypeError（必传语义）。"""
        with self.assertRaises(TypeError):
            self._client().submit_batch(
                "job-1", "sid-1", "inst-1", 4, ["a"])

    def test_mint_link_minimal_body(self):
        """mint_link 仅传 client_key → body 无 job_id/ttl_sec。"""
        _route("POST", "/api/link", 200, {"url": "http://panel/x", "nonce": "n1", "exp": 123})
        result = self._client().mint_link("ck-1")
        self.assertEqual(result["nonce"], "n1")
        rec = _recorded("POST", "/api/link")[0]
        self.assertEqual(rec["body"], {"client_key": "ck-1"})

    def test_mint_link_full_body(self):
        """mint_link 全参数 → body 齐全。"""
        _route("POST", "/api/link", 200, {"url": "http://panel/x", "nonce": "n2", "exp": 456})
        self._client().mint_link("ck-2", job_id="job-1", ttl_sec=600)
        rec = _recorded("POST", "/api/link")[0]
        self.assertEqual(rec["body"], {"client_key": "ck-2", "job_id": "job-1", "ttl_sec": 600})

    def test_revoke_link_nonce_or_client_key(self):
        """revoke_link：nonce 与 client_key 恰传其一，都传或都不传 → ValueError。"""
        _route("POST", "/api/link/revoke", 200, {"revoked": True})
        client = self._client()
        client.revoke_link(nonce="n1")
        client.revoke_link(client_key="ck-1")
        self.assertEqual(_recorded("POST", "/api/link/revoke")[0]["body"], {"nonce": "n1"})
        self.assertEqual(_recorded("POST", "/api/link/revoke")[1]["body"], {"client_key": "ck-1"})
        with self.assertRaises(ValueError):
            client.revoke_link()
        with self.assertRaises(ValueError):
            client.revoke_link(nonce="n1", client_key="ck-1")
        self.assertEqual(len(_recorded("POST", "/api/link/revoke")), 2)


# ─── D. remote_client 会话令牌 ─────────────────────────────────


class TestRemoteClientSessionToken(unittest.TestCase):
    """RemoteScriptClient 会话令牌继承/覆盖/清除/优先级/快照。"""

    def setUp(self):
        remote_client.clear_default_session_token()

    def tearDown(self):
        remote_client.clear_default_session_token()

    def test_default_token_inherited(self):
        """set_default_session_token 后新建 client（不传参）→ _headers 带 Bearer 该令牌。"""
        remote_client.set_default_session_token("sess-default")
        client = RemoteScriptClient("http://node:8000")
        self.assertEqual(client._headers(), {"Authorization": "Bearer sess-default"})

    def test_explicit_token_overrides_default(self):
        """显式传 session_token 覆盖模块级默认。"""
        remote_client.set_default_session_token("sess-default")
        client = RemoteScriptClient("http://node:8000", session_token="sess-explicit")
        self.assertEqual(client._headers(), {"Authorization": "Bearer sess-explicit"})

    def test_clear_removes_authorization(self):
        """clear 后 _headers 无 Authorization。"""
        remote_client.set_default_session_token("sess-default")
        remote_client.clear_default_session_token()
        client = RemoteScriptClient("http://node:8000")
        self.assertEqual(client._headers(), {})

    def test_api_key_takes_priority(self):
        """api_key 与默认令牌并存 → api_key 优先。"""
        remote_client.set_default_session_token("sess-default")
        client = RemoteScriptClient("http://node:8000", api_key="gateway-key")
        self.assertEqual(client._headers(), {"Authorization": "Bearer gateway-key"})

    def test_token_snapshot_at_construction(self):
        """构造时快照：构造后改模块级默认不影响已建 client。"""
        remote_client.set_default_session_token("token-A")
        client = RemoteScriptClient("http://node:8000")
        remote_client.set_default_session_token("token-B")
        self.assertEqual(client._headers(), {"Authorization": "Bearer token-A"})


# ─── E. JobSession ─────────────────────────────────────────────


class TestJobSession(_StubServerMixin, unittest.TestCase):
    """JobSession.ensure 全流程与资源生命周期（本地 stub）。"""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.input_file = self.root / "input.mp4"
        self.input_file.write_bytes(b"video-bytes")
        self._sessions: list[JobSession] = []
        remote_client.clear_default_session_token()
        scheduler_client._active_session = None
        # 测试内避免触碰真实 HOME 与系统浏览器（open_panel_link 调用这两处）
        self._get_client_key_patch = mock.patch.object(
            scheduler_client, "get_client_key", return_value="ck-test")
        self._get_client_key_patch.start()
        self._webbrowser_patch = mock.patch.object(
            scheduler_client.webbrowser, "open")
        self.webbrowser_open = self._webbrowser_patch.start()
        # 分配后节点就绪等待：默认 health 返回 200，避免既有流程用例真实探活
        self._orig_requests_get = scheduler_client.requests.get

        def _fake_requests_get(url, *args, **kwargs):
            if str(url).endswith("/health"):
                return mock.Mock(status_code=200)
            return self._orig_requests_get(url, *args, **kwargs)

        self._health_get_patch = mock.patch.object(
            scheduler_client.requests, "get", side_effect=_fake_requests_get)
        self._health_get_patch.start()

    def tearDown(self):
        self._health_get_patch.stop()
        with contextlib.redirect_stdout(io.StringIO()):
            for s in self._sessions:
                try:
                    s.release()
                except Exception:
                    pass
        self._webbrowser_patch.stop()
        self._get_client_key_patch.stop()
        remote_client.clear_default_session_token()
        scheduler_client._active_session = None
        self._tmp.cleanup()
        super().tearDown()

    def _alloc(self, job_id: str = "job-1") -> dict:
        return {
            "url": "http://node-test:8000",
            "job_id": job_id,
            "sid": "sid-1",
            "instance_id": "inst-1",
            "epoch": 7,
            "session_token": "sess-token-1",
            "expires_at": "2026-12-16T00:00:00Z",
        }

    def _ensure(self, **overrides) -> JobSession:
        params = dict(
            client_id="client-1",
            scheduler_url=self.stub_url,
            pat="pat-1",
            poll_seconds=0.01,
            renew_interval=60.0,
            _register_atexit=False,
        )
        params.update(overrides)
        session = JobSession.ensure(self.state_dir, [self.input_file], **params)
        self._sessions.append(session)
        return session

    def test_ensure_source_language_routes_via_body(self):
        """ensure 透传 source_language：登记报文带 source_language、不带 node_type。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        with contextlib.redirect_stdout(io.StringIO()):
            session = self._ensure(source_language="en")
        self.assertEqual(session.job_id, "job-1")
        body = _recorded("POST", "/jobs")[0]["body"]
        self.assertEqual(body["source_language"], "en")
        self.assertNotIn("node_type", body)

    def test_ensure_explicit_node_type_conflicts_with_source_language(self):
        """ensure 显式 node_type 与 source_language 同给 → ValueError，零 HTTP。"""
        with self.assertRaises(ValueError) as cm:
            self._ensure(node_type="vt", source_language="en")
        self.assertIn("不可同时指定", str(cm.exception))
        self.assertEqual(_recorded("POST", "/jobs"), [], "冲突须在发请求前拒绝")

    def test_ensure_default_registers_default_node_type(self):
        """ensure 未传 node_type/source_language：按缺省类型 vt 登记（旧行为）。"""
        _route("POST", "/jobs", 201, {"job_id": "job-def-1"})
        _route("POST", "/allocate", 200, self._alloc("job-def-1"))
        with contextlib.redirect_stdout(io.StringIO()):
            session = self._ensure()
        self.assertEqual(session.job_id, "job-def-1")
        body = _recorded("POST", "/jobs")[0]["body"]
        self.assertEqual(body["node_type"], "vt")
        self.assertNotIn("source_language", body)

    def test_ensure_new_submission_full_flow(self):
        """全新提交：新键→登记→分配 200→会话属性与默认令牌就位。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        session = self._ensure()

        self.assertEqual(session.job_id, "job-1")
        self.assertEqual(session.worker_url, "http://node-test:8000")
        self.assertEqual(remote_client._DEFAULT_SESSION_TOKEN, "sess-token-1")

        # 登记请求：摘要与持久化文件一致
        state = load_submission_state(self.state_dir)
        self.assertIsNotNone(state)
        self.assertEqual(state["job_id"], "job-1")
        # 分配成功后四元组（+url）写回 .vt_job.json（供离线交付确认）
        self.assertEqual(state["sid"], "sid-1")
        self.assertEqual(state["instance_id"], "inst-1")
        self.assertEqual(state["epoch"], 7)
        self.assertEqual(state["url"], "http://node-test:8000")
        digest = compute_request_digest([self.input_file])
        self.assertEqual(state["request_digest"], digest)
        reg = _recorded("POST", "/jobs")[0]
        self.assertEqual(reg["body"]["client_id"], "client-1")
        self.assertEqual(reg["body"]["node_type"], "vt")
        self.assertEqual(reg["body"]["request_digest"], digest)
        self.assertEqual(reg["body"]["idempotency_key"], state["idempotency_key"])
        self.assertEqual(reg["headers"].get("authorization"), "Bearer pat-1")
        # 分配请求 body
        alloc_rec = _recorded("POST", "/allocate")[0]
        self.assertEqual(alloc_rec["body"], {"job_id": "job-1", "client_id": "client-1"})

    def test_ensure_persists_key_before_register(self):
        """登记失败（403）时提交键已在登记前落盘（含 idempotency_key，无 job_id）。"""
        _route("POST", "/jobs", 403, {"detail": {"message": "conflict"}})
        with self.assertRaises(SchedulerError) as cm:
            self._ensure()
        self.assertEqual(cm.exception.status_code, 403)
        raw = json.loads(submission_state_path(self.state_dir).read_text(encoding="utf-8"))
        self.assertTrue(raw.get("idempotency_key"))
        self.assertEqual(raw.get("request_digest"), compute_request_digest([self.input_file]))
        self.assertFalse(raw.get("job_id"))
        self.assertIsNone(scheduler_client._active_session)

    def test_ensure_idempotent_rerun_reuses_key(self):
        """同 state_dir 同输入再 ensure → 复用同 idempotency_key。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        first = self._ensure()
        first.release()
        second = self._ensure()
        self.assertEqual(second.job_id, "job-1")
        keys = [r["body"]["idempotency_key"] for r in _recorded("POST", "/jobs")]
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])

    def test_ensure_digest_mismatch_raises(self):
        """输入内容与上次提交不一致 → SchedulerError 文案含 --new-task，不发请求。"""
        save_submission_state(self.state_dir, {
            "job_id": "old-job",
            "idempotency_key": "old-key",
            "request_digest": "mismatched-digest",
        })
        with self.assertRaises(SchedulerError) as cm:
            self._ensure()
        self.assertIn("--new-task", str(cm.exception))
        self.assertEqual(_recorded(), [])

    def test_ensure_corrupt_state_uses_new_key(self):
        """state 缺 request_digest → load 返回 None → ensure 生成全新幂等键。"""
        save_submission_state(self.state_dir, {
            "job_id": "job-1", "idempotency_key": "old-key"})
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        with contextlib.redirect_stdout(io.StringIO()):
            self._ensure()
        key = _recorded("POST", "/jobs")[0]["body"]["idempotency_key"]
        self.assertNotEqual(key, "old-key")

    def test_ensure_lost_register_response_reuses_key(self):
        """登记响应丢失（state 中 job_id=None）→ 复用同一幂等键登记并回写 job_id。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        first = self._ensure()
        first.release()
        state = load_submission_state(self.state_dir)
        state["job_id"] = None
        save_submission_state(self.state_dir, state)
        second = self._ensure()
        self.assertEqual(second.job_id, "job-1")
        keys = [r["body"]["idempotency_key"] for r in _recorded("POST", "/jobs")]
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(load_submission_state(self.state_dir)["job_id"], "job-1")

    def test_ensure_queues_202_then_allocates(self):
        """allocate 先 202 两次再 200 → 打印排队提示并拿到 session。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 202, {"detail": {"message": "排队中", "position": 2, "waiting": 5}})
        _route("POST", "/allocate", 202, {"detail": {"message": "排队中", "position": 1, "waiting": 5}})
        _route("POST", "/allocate", 200, self._alloc())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure()
        out = buf.getvalue()
        self.assertEqual(session.job_id, "job-1")
        self.assertIn("排队", out)
        self.assertEqual(len(_recorded("POST", "/allocate")), 3)

    def test_ensure_allocate_503_retries_then_succeeds(self):
        """allocate 瞬时 503 → 警告并继续重询，最终成功。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 503, {"detail": {"message": "暂时拥塞"}})
        _route("POST", "/allocate", 200, self._alloc())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure()
        self.assertEqual(session.job_id, "job-1")
        self.assertEqual(len(_recorded("POST", "/allocate")), 2)
        self.assertIn("警告", buf.getvalue())

    def test_ensure_allocate_503_quota_raises_immediately(self):
        """allocate 503 余额不足 → 立即抛 SchedulerError 含「充值」，/allocate 仅 1 次无重试。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 503, {
            "detail": {"message": "余额不足请充值", "reason": "quota_exhausted"}})
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SchedulerError) as cm:
                self._ensure()
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("充值", str(cm.exception))
        self.assertEqual(len(_recorded("POST", "/allocate")), 1)

    def test_ensure_register_503_quota_raises_immediately(self):
        """register 503 余额不足 → 立即抛 SchedulerError 含「充值」，不进入分配。"""
        _route("POST", "/jobs", 503, {
            "detail": {"message": "余额不足请充值", "reason": "quota_exhausted"}})
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SchedulerError) as cm:
                self._ensure()
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("充值", str(cm.exception))
        self.assertEqual(len(_recorded("POST", "/jobs")), 1)
        self.assertEqual(_recorded("POST", "/allocate"), [])

    def test_ensure_allocate_connection_drop_then_success(self):
        """allocate 首次连接被断开 → 警告重试，下一次 200 成功且计数清零。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", _DROP_CONNECTION, None)
        _route("POST", "/allocate", 200, self._alloc())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure(poll_seconds=0.05)
        self.assertEqual(session.job_id, "job-1")
        self.assertEqual(session.worker_url, "http://node-test:8000")
        self.assertEqual(len(_recorded("POST", "/allocate")), 2)
        out = buf.getvalue()
        self.assertIn("警告", out)
        self.assertIn("第 1 次", out)
        self.assertIn("无法连接调度器", out)

    def test_ensure_allocate_202_clears_failure_counter(self):
        """瞬时故障后拿到 202 响应 → 计数清零（后续再断 2 次不触发连续 3 次阈值）。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", _DROP_CONNECTION, None)
        _route("POST", "/allocate", 202, {"detail": {"message": "排队中", "position": 1}})
        _route("POST", "/allocate", _DROP_CONNECTION, None)
        _route("POST", "/allocate", _DROP_CONNECTION, None)
        _route("POST", "/allocate", 200, self._alloc())
        with contextlib.redirect_stdout(io.StringIO()):
            session = self._ensure(poll_seconds=0.01)
        self.assertEqual(session.job_id, "job-1")
        self.assertEqual(len(_recorded("POST", "/allocate")), 5)

    def test_ensure_closed_port_raises_connection_error(self):
        """allocate 指向已关闭端口连续失败 3 次 → ConnectionError 且文案含无法连接调度器。"""
        probe = ThreadingHTTPServer(("127.0.0.1", 0), _StubSchedulerHandler)
        closed_port = probe.server_address[1]
        t = threading.Thread(target=probe.serve_forever, daemon=True)
        t.start()
        probe.shutdown()
        probe.server_close()
        t.join(timeout=2)
        with mock.patch.object(SchedulerClient, "register_job",
                               return_value={"job_id": "job-1"}):
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(ConnectionError) as cm:
                    JobSession.ensure(
                        self.state_dir, [self.input_file],
                        client_id="client-1",
                        scheduler_url=f"http://127.0.0.1:{closed_port}",
                        pat="pat-1", poll_seconds=0.05, _register_atexit=False)
        msg = str(cm.exception)
        self.assertIn("无法连接调度器", msg)
        self.assertIn("已连续重试 3 次", msg)

    def test_ensure_allocate_5xx_consecutive_raises_connection_error(self):
        """allocate 连续 3 次 5xx → ConnectionError 文案含调度器持续返回 5xx。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 503, {"detail": {"message": "暂时拥塞"}})
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ConnectionError) as cm:
                self._ensure(poll_seconds=0.01)
        self.assertIn("调度器持续返回 5xx", str(cm.exception))

    def test_ensure_waits_worker_ready_when_node_booting(self):
        """节点 booting/node_starting → 打印启动中提示，health 200 后就绪返回。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        # 登记后恢复门消费一次 get_job；等待循环读两次 booting 后转 online
        states = [
            {"node_state": "booting", "node_starting": True},
            {"node_state": "booting", "node_starting": True},
            {"node_state": "booting", "node_starting": True},
            {"node_state": "online", "node_starting": False},
        ]

        def fake_get_job(self_client, job_id):
            return states.pop(0) if len(states) > 1 else states[0]

        health_effects = [
            requests.exceptions.ConnectionError("refused"),
            mock.Mock(status_code=503),
            mock.Mock(status_code=503),
            mock.Mock(status_code=200),
        ]

        def fake_get(url, *args, **kwargs):
            self.assertTrue(str(url).endswith("/health"))
            self.assertEqual(kwargs.get("timeout"), 10)
            effect = health_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            return effect

        buf = io.StringIO()
        started = time.monotonic()
        with mock.patch.object(scheduler_client.requests, "get", side_effect=fake_get), \
                mock.patch.object(SchedulerClient, "get_job", fake_get_job), \
                mock.patch.object(scheduler_client, "_WORKER_READY_INTERVAL", 0.001):
            with contextlib.redirect_stdout(buf):
                session = self._ensure()
        elapsed = time.monotonic() - started
        self.assertEqual(session.worker_url, "http://node-test:8000")
        out = buf.getvalue()
        self.assertIn("节点启动中，预计 1~2 分钟（调度器节点状态: booting）", out)
        self.assertEqual(out.count("节点启动中，预计 1~2 分钟"), 2)
        self.assertIn("等待节点服务就绪…", out)
        self.assertLess(elapsed, 2.0)

    def test_ensure_worker_ready_timeout_raises_connection_error(self):
        """等待超上限 → ConnectionError 含断点续跑文案，总等待不超上限。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        health_calls = []

        def fake_get(url, *args, **kwargs):
            health_calls.append(url)
            raise requests.exceptions.ConnectionError("refused")

        def fake_get_job(self_client, job_id):
            return {"node_state": "booting", "node_starting": True}

        buf = io.StringIO()
        started = time.monotonic()
        with mock.patch.object(scheduler_client.requests, "get", side_effect=fake_get), \
                mock.patch.object(SchedulerClient, "get_job", fake_get_job), \
                mock.patch.object(scheduler_client, "_WORKER_READY_INTERVAL", 0.01), \
                mock.patch.object(scheduler_client, "_WORKER_READY_TIMEOUT", 0.05):
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(ConnectionError) as cm:
                    self._ensure()
        elapsed = time.monotonic() - started
        msg = str(cm.exception)
        self.assertIn("节点仍在启动中，稍后可重跑续接（断点续跑语义保留）", msg)
        self.assertIn("http://node-test:8000", msg)
        self.assertIn("已等待", msg)
        self.assertIn("节点启动中，预计 1~2 分钟（调度器节点状态: booting）",
                      buf.getvalue())
        self.assertLess(elapsed, 1.0)
        self.assertLessEqual(len(health_calls), 10)

    def test_ensure_worker_ready_failed_node_raises_immediately(self):
        """调度器 node_state=failed → 立即 ConnectionError，不等满上限。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())

        def fake_get(url, *args, **kwargs):
            raise requests.exceptions.ConnectionError("refused")

        def fake_get_job(self_client, job_id):
            return {"node_state": "failed", "node_starting": False}

        started = time.monotonic()
        with mock.patch.object(scheduler_client.requests, "get", side_effect=fake_get), \
                mock.patch.object(SchedulerClient, "get_job", fake_get_job):
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(ConnectionError) as cm:
                    self._ensure()
        elapsed = time.monotonic() - started
        msg = str(cm.exception)
        self.assertIn("failed", msg)
        self.assertIn("http://node-test:8000", msg)
        self.assertLess(elapsed, 1.0)

    def test_ensure_keyboard_interrupt_cancels_queue(self):
        """排队中 Ctrl+C → cancel_job 被调用且 KeyboardInterrupt 原样上抛。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/jobs/job-1/cancel", 200, {"job_id": "job-1", "status": "cancelled"})
        side_effects = [None, KeyboardInterrupt()]

        def fake_allocate(self_client, job_id, client_id):
            effect = side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            return effect

        buf = io.StringIO()
        with mock.patch.object(SchedulerClient, "allocate", fake_allocate):
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(KeyboardInterrupt):
                    self._ensure()
        self.assertEqual(len(_recorded("POST", "/jobs/job-1/cancel")), 1)
        self.assertIn("已请求撤销排队任务", buf.getvalue())
        # 未分配 → 默认令牌未设置
        self.assertIsNone(remote_client._DEFAULT_SESSION_TOKEN)

    def test_release_posts_tuple_clears_token_and_is_idempotent(self):
        """release()：POST /release 四元组、清默认令牌；重复调用幂等不抛。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        session = self._ensure()
        session.release()
        releases = _recorded("POST", "/release")
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]["body"], {
            "job_id": "job-1", "sid": "sid-1", "instance_id": "inst-1", "epoch": 7})
        self.assertIsNone(remote_client._DEFAULT_SESSION_TOKEN)
        session.release()  # 幂等：不抛、不重复 POST
        self.assertEqual(len(_recorded("POST", "/release")), 1)

    def test_release_failure_warns_not_raises(self):
        """release 失败仅警告不抛，仍清默认令牌。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 503, {"detail": {"message": "释放失败"}})
        session = self._ensure()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session.release()
        self.assertIsNone(remote_client._DEFAULT_SESSION_TOKEN)
        self.assertIn("警告", buf.getvalue())

    def test_renew_thread_runs_and_stops_on_release(self):
        """续租线程每 renew_interval 续租；release 后停止增长。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/renew", 200, {"ok": True})
        _route("POST", "/release", 200, {"ok": True})
        session = self._ensure(renew_interval=0.2)
        time.sleep(0.7)
        renews = _recorded("POST", "/jobs/job-1/renew")
        self.assertGreaterEqual(len(renews), 2)
        self.assertEqual(renews[0]["body"], {
            "job_id": "job-1", "sid": "sid-1", "instance_id": "inst-1", "epoch": 7})
        session.release()
        count_after_release = len(_recorded("POST", "/jobs/job-1/renew"))
        time.sleep(0.3)
        self.assertEqual(len(_recorded("POST", "/jobs/job-1/renew")), count_after_release)

    def test_confirm_posts_four_tuple(self):
        """confirm() 发 POST /jobs/{id}/confirm 四元组。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/confirm", 200, {"confirmed": True})
        _route("POST", "/release", 200, {"ok": True})
        session = self._ensure()
        result = session.confirm()
        self.assertTrue(result["confirmed"])
        self.assertEqual(_recorded("POST", "/jobs/job-1/confirm")[0]["body"], {
            "job_id": "job-1", "sid": "sid-1", "instance_id": "inst-1", "epoch": 7})

    def test_cancel_active_job(self):
        """cancel_active_job：有活动会话 → cancel 轮询证实终态 + release；无会话 → 静默。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/cancel", 200, {"job_id": "job-1", "status": "cancelling"})
        _route("GET", "/jobs/job-1", 200, {"job_id": "job-1", "status": "cancelled"})
        _route("POST", "/release", 200, {"ok": True})
        session = self._ensure()
        self.assertIs(scheduler_client._active_session, session)
        with contextlib.redirect_stdout(io.StringIO()):
            cancel_active_job()
        self.assertEqual(len(_recorded("POST", "/jobs/job-1/cancel")), 1)
        self.assertEqual(len(_recorded("POST", "/release")), 1)
        self.assertIsNone(remote_client._DEFAULT_SESSION_TOKEN)
        self.assertIsNone(scheduler_client._active_session)
        # 无活动会话：静默不抛，不发请求
        before = len(_recorded())
        cancel_active_job()
        self.assertEqual(len(_recorded()), before)

    def test_cancel_confirmed_releases(self):
        """cancel 证实：轮询 running→cancelled → release、清默认令牌、hold False。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/cancel", 200, {"job_id": "job-1", "status": "cancelling"})
        _route("GET", "/jobs/job-1", 200, {"job_id": "job-1", "status": "running"})
        _route("GET", "/jobs/job-1", 200, {"job_id": "job-1", "status": "cancelled"})
        _route("POST", "/release", 200, {"ok": True})
        session = self._ensure()
        with contextlib.redirect_stdout(io.StringIO()):
            result = session.cancel(confirm_timeout=1.0, poll_interval=0.05)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(len(_recorded("POST", "/release")), 1)
        self.assertIsNone(remote_client._DEFAULT_SESSION_TOKEN)
        self.assertFalse(session._hold_release)
        self.assertEqual(len(_recorded("GET", "/jobs/job-1")), 2)
        # 已释放后再 release 幂等
        session.release()
        self.assertEqual(len(_recorded("POST", "/release")), 1)

    def test_cancel_unconfirmed_holds_release_and_atexit_skips(self):
        """cancel 轮询耗尽未终态 → 不 release、警告含未证实、hold True、atexit 钩子跳过请求。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/cancel", 200, {"job_id": "job-1", "status": "cancelling"})
        _route("GET", "/jobs/job-1", 200, {"job_id": "job-1", "status": "running"})
        _route("POST", "/release", 200, {"ok": True})
        session = self._ensure(_register_atexit=True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = session.cancel(confirm_timeout=0.2, poll_interval=0.05)
        self.assertIn("未证实", buf.getvalue())
        self.assertEqual(result["status"], "running")
        self.assertTrue(session._hold_release)
        self.assertEqual(len(_recorded("POST", "/release")), 0)
        self.assertEqual(remote_client._DEFAULT_SESSION_TOKEN, "sess-token-1")
        # 直接触发 atexit 钩子：hold 为真 → 跳过 POST /release
        with contextlib.redirect_stdout(io.StringIO()):
            session._atexit_hook()
        self.assertEqual(len(_recorded("POST", "/release")), 0)
        self.assertTrue(session._hold_release)

    def test_hold_then_explicit_release_posts(self):
        """hold 后显式 release() → 正常 POST /release 且 hold 清 False。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/cancel", 200, {"job_id": "job-1", "status": "cancelling"})
        _route("GET", "/jobs/job-1", 200, {"job_id": "job-1", "status": "running"})
        _route("POST", "/release", 200, {"ok": True})
        session = self._ensure()
        with contextlib.redirect_stdout(io.StringIO()):
            session.cancel(confirm_timeout=0.1, poll_interval=0.05)
        self.assertTrue(session._hold_release)
        self.assertEqual(len(_recorded("POST", "/release")), 0)
        session.release()
        self.assertFalse(session._hold_release)
        self.assertEqual(len(_recorded("POST", "/release")), 1)
        self.assertIsNone(remote_client._DEFAULT_SESSION_TOKEN)

    # ─── 登记瞬时故障重试（A1/A7）───────────────────────────

    def test_ensure_register_transient_503_retries_then_success(self):
        """register 503 非 quota 连续 2 次 → 警告重试，第 3 次成功。"""
        _route("POST", "/jobs", 503, {"detail": {"message": "暂时拥塞"}})
        _route("POST", "/jobs", 503, {"detail": {"message": "暂时拥塞"}})
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure()
        self.assertEqual(session.job_id, "job-1")
        self.assertEqual(len(_recorded("POST", "/jobs")), 3)
        self.assertIn("警告", buf.getvalue())

    def test_ensure_register_transient_503_three_times_raises_connection_error(self):
        """register 503 非 quota 连续 3 次 → ConnectionError 且不再进入分配。"""
        _route("POST", "/jobs", 503, {"detail": {"message": "暂时拥塞"}})
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ConnectionError) as cm:
                self._ensure()
        self.assertIn("任务登记失败：调度器连续多次不可达", str(cm.exception))
        self.assertEqual(len(_recorded("POST", "/jobs")), 3)
        self.assertEqual(_recorded("POST", "/allocate"), [])

    def test_ensure_register_503_quota_case_insensitive_immediate(self):
        """register 503 quota（message 大写 QUOTA）→ 立即失败，仅 1 次请求。"""
        _route("POST", "/jobs", 503, {"detail": {"message": "QUOTA exhausted"}})
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SchedulerError) as cm:
                self._ensure()
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("余额不足", str(cm.exception))
        self.assertEqual(len(_recorded("POST", "/jobs")), 1)
        self.assertEqual(_recorded("POST", "/allocate"), [])

    def test_ensure_register_409_conflict_immediate_no_retry(self):
        """register 409（幂等冲突）→ 立即上抛，文案含提交键冲突且零重试。"""
        _route("POST", "/jobs", 409, {"detail": {"message": "conflict"}})
        with self.assertRaises(SchedulerError) as cm:
            self._ensure()
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("提交键冲突", str(cm.exception))
        self.assertIn("--new-task", str(cm.exception))
        self.assertEqual(len(_recorded("POST", "/jobs")), 1)
        self.assertEqual(_recorded("POST", "/allocate"), [])

    def test_ensure_register_403_immediate_no_retry(self):
        """register 403 → 无权操作文案、不含新建任务引导，立即上抛不重试。"""
        _route("POST", "/jobs", 403, {"detail": {"message": "forbidden"}})
        with self.assertRaises(SchedulerError) as cm:
            self._ensure()
        self.assertEqual(cm.exception.status_code, 403)
        msg = str(cm.exception)
        self.assertIn("无权", msg)
        self.assertNotIn("--new-task", msg)
        self.assertNotIn("新建", msg)
        self.assertEqual(len(_recorded("POST", "/jobs")), 1)
        self.assertEqual(_recorded("POST", "/allocate"), [])

    # ─── 监控链接签发/打开/撤销（A2/A3）─────────────────────

    def test_open_panel_link_mints_and_opens_browser(self):
        """登记成功后签发门户链接 → 打印链接、存 nonce、webbrowser.open(portal_url)。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/api/link", 200, {
            "url": "http://panel.example/link/abc",
            "portal_url": "http://panel.example/user?t=xyz",
            "nonce": "nonce-1", "exp": 999})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure()
        self.webbrowser_open.assert_called_once_with(
            "http://panel.example/user?t=xyz")
        self.assertEqual(session._link_nonce, "nonce-1")
        self.assertIn(
            "任务门户链接（本次任务，2 小时时效）: http://panel.example/user?t=xyz",
            buf.getvalue())
        link_rec = _recorded("POST", "/api/link")[0]
        self.assertEqual(link_rec["body"],
                         {"client_key": "ck-test", "job_id": "job-1"})

    def test_open_panel_link_falls_back_to_url_without_portal(self):
        """响应缺 portal_url（旧服务端）→ 回退打开 url 字段。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/api/link", 200, {
            "url": "http://panel.example/link/abc",
            "nonce": "nonce-1", "exp": 999})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure()
        self.webbrowser_open.assert_called_once_with(
            "http://panel.example/link/abc")
        self.assertEqual(session._link_nonce, "nonce-1")

    def test_open_panel_link_mint_failure_prints_note_not_raises(self):
        """mint_link 500 → 不抛、打印说明、不开浏览器、nonce 保持 None。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/api/link", 500, {"detail": {"message": "boom"}})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure()
        self.assertEqual(session.job_id, "job-1")
        self.assertIsNone(session._link_nonce)
        self.webbrowser_open.assert_not_called()
        self.assertIn("监控链接签发失败", buf.getvalue())

    def test_release_revokes_link_nonce(self):
        """release 后调用 /api/link/revoke 且 body={"nonce": ...}。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/api/link", 200, {
            "url": "http://panel.example/link/r",
            "nonce": "nonce-release", "exp": 999})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        _route("POST", "/api/link/revoke", 200, {"revoked": True})
        with contextlib.redirect_stdout(io.StringIO()):
            session = self._ensure()
            session.release()
        revokes = _recorded("POST", "/api/link/revoke")
        self.assertEqual(len(revokes), 1)
        self.assertEqual(revokes[0]["body"], {"nonce": "nonce-release"})

    def test_cancel_confirmed_revokes_link_nonce(self):
        """cancel 证实终态 → release 并撤销监控链接 nonce。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/api/link", 200, {
            "url": "http://panel.example/link/c",
            "nonce": "nonce-cancel", "exp": 999})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/cancel", 200,
               {"job_id": "job-1", "status": "cancelling"})
        _route("GET", "/jobs/job-1", 200, {"job_id": "job-1", "status": "cancelled"})
        _route("POST", "/release", 200, {"ok": True})
        _route("POST", "/api/link/revoke", 200, {"revoked": True})
        with contextlib.redirect_stdout(io.StringIO()):
            session = self._ensure()
            result = session.cancel(confirm_timeout=0.2, poll_interval=0.05)
        self.assertEqual(result["status"], "cancelled")
        revokes = _recorded("POST", "/api/link/revoke")
        self.assertEqual(len(revokes), 1)
        self.assertEqual(revokes[0]["body"], {"nonce": "nonce-cancel"})

    # ─── 交付确认助手（A4）──────────────────────────────────

    def test_confirm_active_delivery_with_session_and_without(self):
        """有活动会话 → 调 /confirm 四元组；无会话 → 零请求静默。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/confirm", 200, {"confirmed": True})
        _route("POST", "/release", 200, {"ok": True})
        with contextlib.redirect_stdout(io.StringIO()):
            session = self._ensure()
        self.assertIs(scheduler_client._active_session, session)
        confirm_active_delivery()
        recs = _recorded("POST", "/jobs/job-1/confirm")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["body"], {
            "job_id": "job-1", "sid": "sid-1",
            "instance_id": "inst-1", "epoch": 7})
        scheduler_client._active_session = None
        before = len(_recorded())
        confirm_active_delivery()
        self.assertEqual(len(_recorded()), before)

    # ─── 登记后恢复状态门（A5）─────────────────────────────

    def _seed_state_with_allocation(self, **extra) -> dict:
        """预置上次提交状态（含分配四元组），模拟上一轮分配成功后的 .vt_job.json。"""
        digest = compute_request_digest([self.input_file])
        data = {
            "job_id": "job-1",
            "idempotency_key": "old-key",
            "request_digest": digest,
            "sid": "sid-old",
            "instance_id": "inst-old",
            "epoch": 3,
            "url": "http://node-old:8000",
        }
        data.update(extra)
        save_submission_state(self.state_dir, data)
        return data

    def test_gate_deliverable_unconsumable_raises_runtime_error(self):
        """deliverable 不可消费清单 → RuntimeError（含「不视为已交付」）、
        零外部下载、零 /confirm、/allocate 零调用。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "deliverable"})
        _route("GET", "/jobs/job-1/result", 200, {"files": []})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(RuntimeError) as cm:
                self._ensure()
        self.assertNotIsInstance(cm.exception, JobClosed)
        msg = str(cm.exception)
        self.assertIn("离线取回通道尚未开通", msg)
        self.assertIn("不视为已交付", msg)
        self.assertEqual(_recorded("POST", "/allocate"), [])
        self.assertEqual(_recorded("POST", "/jobs/job-1/confirm"), [])
        external = [r for r in _recorded("GET")
                    if not r["path"].startswith("/jobs/")]
        self.assertEqual(external, [])

    def test_gate_deliverable_missing_manifest_fields_is_unconsumable(self):
        """deliverable 清单项缺 url/path/size 任一项 → 不可消费，零下载零确认。"""
        for bad_item in (
            {"path": "out/a.mp4", "size": 3},                # 缺 url
            {"url": "http://127.0.0.1:1/a.mp4", "size": 3},  # 缺 path
            {"url": "http://127.0.0.1:1/a.mp4", "path": "out/a.mp4"},  # 缺 size
        ):
            with self.subTest(item=bad_item):
                _StubSchedulerHandler.routes = {}
                _StubSchedulerHandler.requests = []
                _route("POST", "/jobs", 201, {"job_id": "job-1"})
                _route("GET", "/jobs/job-1", 200,
                       {"job_id": "job-1", "status": "deliverable"})
                _route("GET", "/jobs/job-1/result", 200,
                       {"files": [bad_item]})
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(RuntimeError) as cm:
                        self._ensure()
                self.assertNotIsInstance(cm.exception, JobClosed)
                self.assertIn("不视为已交付", str(cm.exception))
                self.assertEqual(_recorded("POST", "/allocate"), [])
                self.assertEqual(_recorded("POST", "/jobs/job-1/confirm"), [])
                external = [r for r in _recorded("GET")
                            if not r["path"].startswith("/jobs/")]
                self.assertEqual(external, [])

    def test_gate_deliverable_partial_failure_raises_runtime_error(self):
        """deliverable 部分文件下载失败 → RuntimeError 含「N/M 取回成功，
        缺 K 个，不视为已交付」，零 /confirm、零 /allocate。"""
        ok_payload = b"good-bytes"
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "deliverable"})
        _route("GET", "/jobs/job-1/result", 200, {"files": [
            {"path": "out/ok.mp4", "url": f"{self.stub_url}/files/ok.mp4",
             "size": len(ok_payload)},
            {"path": "out/bad.mp4", "url": f"{self.stub_url}/files/bad.mp4",
             "size": 5},
        ]})
        _route("GET", "/files/ok.mp4", 200, ok_payload)
        # /files/bad.mp4 未配置路由 → stub 404 → 该项失败
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(RuntimeError) as cm:
                self._ensure()
        self.assertNotIsInstance(cm.exception, JobClosed)
        msg = str(cm.exception)
        self.assertIn("1/2 取回成功", msg)
        self.assertIn("缺 1 个", msg)
        self.assertIn("不视为已交付", msg)
        out = buf.getvalue()
        self.assertIn("成功: out/ok.mp4", out)
        self.assertIn("失败: out/bad.mp4", out)
        retrieved = self.state_dir / "retrieved" / "out"
        self.assertTrue((retrieved / "ok.mp4").exists())
        self.assertFalse((retrieved / "bad.mp4").exists())
        self.assertEqual(_recorded("POST", "/jobs/job-1/confirm"), [])
        self.assertEqual(_recorded("POST", "/allocate"), [])

    def test_gate_deliverable_size_mismatch_raises_runtime_error(self):
        """下载字节数与清单 size 不符 → 校验失败按单项失败处理，RuntimeError。"""
        payload = b"abc"
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "deliverable"})
        _route("GET", "/jobs/job-1/result", 200, {"files": [{
            "path": "out/a.mp4",
            "url": f"{self.stub_url}/files/a.mp4",
            "size": len(payload) + 1,
        }]})
        _route("GET", "/files/a.mp4", 200, payload)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                self._ensure()
        self.assertNotIsInstance(cm.exception, JobClosed)
        self.assertIn("0/1 取回成功", str(cm.exception))
        retrieved = self.state_dir / "retrieved" / "out"
        self.assertFalse((retrieved / "a.mp4").exists())
        self.assertFalse((retrieved / "a.mp4.part").exists())
        self.assertEqual(_recorded("POST", "/jobs/job-1/confirm"), [])

    def test_gate_deliverable_consumable_manifest_downloads_and_confirms(self):
        """deliverable + 可消费清单 → 流式下载到 state_dir/retrieved/（无
        Bearer 头、原子落盘）、打印完成、用 state 四元组离线 confirm、
        /allocate 零调用且抛 JobClosed。"""
        self._seed_state_with_allocation()
        payload = b"offline-file-bytes-123"
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "deliverable"})
        _route("GET", "/jobs/job-1/result", 200, {"files": [{
            "path": "out/final.mp4",
            "url": f"{self.stub_url}/files/out/final.mp4",
            "size": len(payload),
        }]})
        _route("POST", "/jobs/job-1/confirm", 200, {"confirmed": True})
        _route("GET", "/files/out/final.mp4", 200, payload)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(JobClosed) as cm:
                self._ensure()
        out = buf.getvalue()
        dest = self.state_dir / "retrieved" / "out" / "final.mp4"
        self.assertTrue(dest.exists())
        self.assertEqual(dest.read_bytes(), payload)
        self.assertFalse(dest.with_name("final.mp4.part").exists())
        self.assertIn("离线取回完成 1 个文件", out)
        self.assertIn("deliverable", str(cm.exception))
        self.assertEqual(_recorded("POST", "/allocate"), [])
        downloads = _recorded("GET", "/files/out/final.mp4")
        self.assertEqual(len(downloads), 1)
        self.assertNotIn("authorization", downloads[0]["headers"])
        confirms = _recorded("POST", "/jobs/job-1/confirm")
        self.assertEqual(len(confirms), 1)
        self.assertEqual(confirms[0]["body"], {
            "job_id": "job-1", "sid": "sid-old",
            "instance_id": "inst-old", "epoch": 3})

    def test_gate_deliverable_manifest_with_task_id_consumed_and_printed(self):
        """清单项含额外 task_id 字段（服务端实际形态 {url,path,size,task_id}）
        → 必需字段齐全照常消费落盘，成功打印行带该 task_id。"""
        self._seed_state_with_allocation()
        payload = b"offline-file-bytes-123"
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "deliverable"})
        _route("GET", "/jobs/job-1/result", 200, {"files": [{
            "path": "out/final.mp4",
            "url": f"{self.stub_url}/files/out/final.mp4",
            "size": len(payload),
            "task_id": "task-abc-123",
        }]})
        _route("POST", "/jobs/job-1/confirm", 200, {"confirmed": True})
        _route("GET", "/files/out/final.mp4", 200, payload)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(JobClosed):
                self._ensure()
        out = buf.getvalue()
        dest = self.state_dir / "retrieved" / "out" / "final.mp4"
        self.assertTrue(dest.exists())
        self.assertEqual(dest.read_bytes(), payload)
        self.assertIn("task-abc-123", out)
        self.assertIn("成功: out/final.mp4", out)
        self.assertEqual(len(_recorded("POST", "/jobs/job-1/confirm")), 1)

    def test_gate_deliverable_missing_allocation_raises_runtime_error(self):
        """deliverable 全部文件可下载但 state 无四元组 → RuntimeError 非成功路径
        （含「交付确认未上报」）、stub /confirm 零调用、文件仍落盘。"""
        payload = b"all-bytes"
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "deliverable"})
        _route("GET", "/jobs/job-1/result", 200, {"files": [{
            "path": "final.mp4",
            "url": f"{self.stub_url}/files/final.mp4",
            "size": len(payload),
        }]})
        _route("GET", "/files/final.mp4", 200, payload)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(RuntimeError) as cm:
                self._ensure()
        self.assertNotIsInstance(cm.exception, JobClosed)
        msg = str(cm.exception)
        self.assertIn("交付确认未上报", msg)
        self.assertIn("文件已全部取回本地（1 个）", msg)
        self.assertIn("任务未闭环", msg)
        self.assertNotIn("已确认", msg)
        self.assertNotIn("已交付", msg)
        self.assertIn("离线取回完成 1 个文件", buf.getvalue())
        self.assertTrue((self.state_dir / "retrieved" / "final.mp4").exists())
        self.assertEqual(_recorded("POST", "/jobs/job-1/confirm"), [])
        self.assertEqual(_recorded("POST", "/allocate"), [])

    def test_gate_completed_raises_job_closed(self):
        """completed 同键续跑 → 抛 JobClosed（含「已完成」/ -e / -n），零分配。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "completed"})
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(JobClosed) as cm:
                self._ensure()
        msg = str(cm.exception)
        self.assertIn("已完成", msg)
        self.assertIn("-e", msg)
        self.assertIn("-n", msg)
        self.assertEqual(_recorded("POST", "/allocate"), [])

    def test_gate_expired_raises_job_closed(self):
        """expired → 抛 JobClosed（含「保留期」/ -n），零分配。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "expired"})
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(JobClosed) as cm:
                self._ensure()
        msg = str(cm.exception)
        self.assertIn("保留期", msg)
        self.assertIn("-n", msg)
        self.assertEqual(_recorded("POST", "/allocate"), [])

    def test_gate_completed_force_new_key_rolls_key_and_allocates(self):
        """completed + force_new_key → 打印编辑返修文案、第二次 register 键 ≠
        首键并放行到 allocate。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "completed"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure(force_new_key=True)
        self.assertEqual(session.job_id, "job-1")
        self.assertIn("编辑返修：登记新任务（复用服务端工作区）", buf.getvalue())
        keys = [r["body"]["idempotency_key"] for r in _recorded("POST", "/jobs")]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1])
        self.assertEqual(len(_recorded("POST", "/allocate")), 1)
        self.assertEqual(load_submission_state(self.state_dir)["idempotency_key"],
                         keys[1])

    def test_gate_failed_rolls_new_key_and_allocates(self):
        """failed → 打印续跑提示、滚动新幂等键重新登记并放行到 allocate。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "failed"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure()
        self.assertEqual(session.job_id, "job-1")
        self.assertIn("上次任务 failed", buf.getvalue())
        keys = [r["body"]["idempotency_key"] for r in _recorded("POST", "/jobs")]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1])
        self.assertEqual(len(_recorded("POST", "/allocate")), 1)
        self.assertEqual(load_submission_state(self.state_dir)["idempotency_key"],
                         keys[1])

    def test_ensure_recovery_checkpoint_interrupted_continues_to_allocate(self):
        """上次状态 interrupted → 打印「中断」且流程继续到分配。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "interrupted"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            session = self._ensure()
        self.assertEqual(session.worker_url, "http://node-test:8000")
        self.assertIn("中断", buf.getvalue())
        self.assertEqual(len(_recorded("POST", "/allocate")), 1)

    def test_ensure_recovery_checkpoint_running_no_result_call(self):
        """上次状态 running → 静默、/result 端点零调用。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("GET", "/jobs/job-1", 200,
               {"job_id": "job-1", "status": "running"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/release", 200, {"ok": True})
        with contextlib.redirect_stdout(io.StringIO()):
            self._ensure()
        self.assertEqual(_recorded("GET", "/jobs/job-1/result"), [])

    # ─── 批量归属上报（A6）──────────────────────────────────

    def test_declare_batch_task_submits_sorted_unique_task_ids(self):
        """declare_batch_task 重复登记去重，/batch 收到四元组+排序去重 task_ids。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/batch", 200, {"ok": True})
        _route("POST", "/release", 200, {"ok": True})
        with contextlib.redirect_stdout(io.StringIO()):
            session = self._ensure()
        self.assertIs(scheduler_client._active_session, session)
        declare_batch_task("task-b")
        declare_batch_task("task-a")
        declare_batch_task("task-b")
        recs = _recorded("POST", "/jobs/job-1/batch")
        self.assertEqual(len(recs), 3)
        self.assertEqual(recs[-1]["body"], {
            "job_id": "job-1", "sid": "sid-1", "instance_id": "inst-1",
            "epoch": 7, "task_ids": ["task-a", "task-b"], "client_id": "client-1"})
        self.assertEqual(recs[0]["body"]["task_ids"], ["task-b"])
        self.assertEqual(recs[1]["body"]["task_ids"], ["task-a", "task-b"])

    def test_declare_batch_task_without_session_zero_requests(self):
        """无活动会话（--local/未对接）→ 静默、零请求。"""
        scheduler_client._active_session = None
        before = len(_recorded())
        declare_batch_task("task-x")
        self.assertEqual(len(_recorded()), before)

    def test_declare_batch_task_submit_failure_only_warns(self):
        """submit 500 → 仅打印警告不抛（不阻断归档）。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/batch", 500, {"detail": {"message": "boom"}})
        _route("POST", "/release", 200, {"ok": True})
        with contextlib.redirect_stdout(io.StringIO()):
            self._ensure()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            declare_batch_task("task-x")  # 不 raise
        self.assertIn("警告", buf.getvalue())
        self.assertEqual(len(_recorded("POST", "/jobs/job-1/batch")), 1)

    def test_declare_batch_task_ids_submits_full_set_once(self):
        """declare_batch_task_ids → 去重后单次 submit_batch 提交完整集合。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/batch", 200, {"ok": True})
        _route("POST", "/release", 200, {"ok": True})
        with contextlib.redirect_stdout(io.StringIO()):
            self._ensure()
        declare_batch_task_ids(["task-a", "task-b", "task-a", None])
        recs = _recorded("POST", "/jobs/job-1/batch")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["body"]["task_ids"], ["task-a", "task-b"])
        self.assertEqual(recs[0]["body"]["client_id"], "client-1")

    def test_declare_batch_task_ids_without_session_zero_requests(self):
        """无活动会话（--local/未对接）→ 静默、零请求、返回 True。"""
        scheduler_client._active_session = None
        before = len(_recorded())
        self.assertTrue(declare_batch_task_ids(["task-a", "task-b"]))
        self.assertEqual(len(_recorded()), before)

    def test_declare_batch_task_ids_returns_bool(self):
        """成功返回 True；submit 失败返回 False（仅警告不抛）。"""
        _route("POST", "/jobs", 201, {"job_id": "job-1"})
        _route("POST", "/allocate", 200, self._alloc())
        _route("POST", "/jobs/job-1/batch", 200, {"ok": True})
        _route("POST", "/release", 200, {"ok": True})
        with contextlib.redirect_stdout(io.StringIO()):
            self._ensure()
        self.assertTrue(declare_batch_task_ids(["task-a"]))
        _StubSchedulerHandler.routes = {}
        _route("POST", "/jobs/job-1/batch", 500, {"detail": {"message": "boom"}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertFalse(declare_batch_task_ids(["task-b"]))
        self.assertIn("警告", buf.getvalue())

    def test_submit_batch_without_allocation_returns_none(self):
        """未分配会话 submit_batch() → None。"""
        client = SchedulerClient(self.stub_url, pat="pat-1", timeout=5)
        session = JobSession(client, {"job_id": "job-1"}, None, self.state_dir,
                             client_id="ck-test")
        self.assertIsNone(session.submit_batch())


if __name__ == "__main__":
    unittest.main(verbosity=2)