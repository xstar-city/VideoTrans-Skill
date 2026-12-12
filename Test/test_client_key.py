#!/usr/bin/env python3
"""客户端 key 机制离线测试（自包含可直跑，不碰网络、不写用户真实 HOME）。

覆盖：环境变量 VT_CLIENT_KEY 优先 / 首次调用生成并持久化 / 二次调用稳定复用 /
空文件视同未生成 / 落盘失败不阻断 / RemoteScriptClient 惰性解析并在
upload、run_with_files 的 run 请求中携带 client_key。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_client_key.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import remote_client  # noqa: E402
from remote_client import RemoteScriptClient, get_client_key  # noqa: E402


class TestGetClientKey(unittest.TestCase):
    """get_client_key 优先级与持久化。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._old_key = os.environ.pop("VT_CLIENT_KEY", None)
        # 把客户端 key 路径根改到临时 HOME，避免污染真实用户目录
        self._old_home = remote_client.Path.home
        remote_client.Path.home = staticmethod(lambda: self.home)

    def tearDown(self):
        remote_client.Path.home = self._old_home
        if self._old_key is not None:
            os.environ["VT_CLIENT_KEY"] = self._old_key
        else:
            os.environ.pop("VT_CLIENT_KEY", None)
        self._tmp.cleanup()

    def test_env_var_takes_priority(self):
        """环境变量优先，且不生成本地文件。"""
        os.environ["VT_CLIENT_KEY"] = "env-key"
        self.assertEqual(get_client_key(), "env-key")
        self.assertFalse(remote_client.client_key_path().exists())

    def test_first_call_generates_and_persists(self):
        """首次调用生成并写盘到 ~/.videotrans/client_key.txt。"""
        key = get_client_key()
        self.assertTrue(key)
        path = remote_client.client_key_path()
        self.assertTrue(path.exists())
        self.assertEqual(path.read_text(encoding="utf-8").strip(), key)

    def test_second_call_reuses_stable_key(self):
        """同一用户二次调用返回同一 key（跨任务稳定）。"""
        first = get_client_key()
        second = get_client_key()
        self.assertEqual(first, second)

    def test_blank_file_regenerates(self):
        """已存在但为空的文件视同未生成，重新生成。"""
        path = remote_client.client_key_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("   \n", encoding="utf-8")
        key = get_client_key()
        self.assertTrue(key)
        self.assertEqual(path.read_text(encoding="utf-8").strip(), key)

    def test_persist_failure_does_not_raise(self):
        """落盘失败仅告警，仍返回可用 key（本次任务级）。"""
        with mock.patch.object(remote_client.Path, "write_text",
                               side_effect=OSError("disk full")):
            key = get_client_key()
        self.assertTrue(key)


class TestClientKeyCarriedInRequests(unittest.TestCase):
    """RemoteScriptClient 把 client_key 带进 upload 与 run 请求。"""

    def setUp(self):
        self._old_key = os.environ.pop("VT_CLIENT_KEY", None)
        os.environ["VT_CLIENT_KEY"] = "carry-key"

    def tearDown(self):
        if self._old_key is not None:
            os.environ["VT_CLIENT_KEY"] = self._old_key
        else:
            os.environ.pop("VT_CLIENT_KEY", None)

    def test_upload_sends_client_key(self):
        client = RemoteScriptClient("http://node:8000")
        with mock.patch.object(remote_client.requests, "post") as post:
            post.return_value.json.return_value = {"task_id": "t"}
            post.return_value.raise_for_status.return_value = None
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
                f.write(b"x")
                path = f.name
            try:
                client.upload(path)
            finally:
                os.unlink(path)
        self.assertEqual(post.call_args.kwargs["params"]["client_key"], "carry-key")

    def test_run_sends_client_key_in_body(self):
        client = RemoteScriptClient("http://node:8000")
        with mock.patch.object(remote_client.requests, "post") as post:
            post.return_value.json.return_value = {"task_id": "t"}
            post.return_value.raise_for_status.return_value = None
            client.run("a.py", ["-t", "en"])
        self.assertEqual(post.call_args.kwargs["json"]["client_key"], "carry-key")

    def test_probe_does_not_persist_key(self):
        """仅做可达性探测的调用不触发 key 生成（惰性求值）。"""
        client = RemoteScriptClient("http://node:8000")
        self.assertIsNone(client._client_key)
        self.assertEqual(client.client_key, "carry-key")  # 访问时解析（环境变量）


if __name__ == "__main__":
    unittest.main(verbosity=2)
