#!/usr/bin/env python3
"""静默期心跳离线测试（自包含可直跑，全离线、不发网络请求）。

背景：批量 ASR / TTS 等长阶段服务端 stdout 连续 5-10 分钟无新行，用户控制台
全静默，分不清「在跑」还是「卡死」（900s 看门狗即此痛点产物）。客户端在
「相邻两次服务端新输出之间的静默期」达到 60s 时打一行心跳，提示仍在运行。

覆盖：
- `_heartbeat_stage_name`：`>>> <阶段名>` 捕获；状态/收尾/WARN 行不当作阶段；
  `|` 后技术明细剥离；非 `>>>` 行返回 None。
- `_SilentHeartbeat`：
  ① 静默 ≥60s 触发心跳行，文案精确；
  ② 每段静默只打一次，收到新输出后下一段静默会再打；
  ③ 静默 <60s 不打；
  ④ last_stage 从 `>>>` 行捕获、无 `>>>` 时兜底「远程任务」；
  ⑤ 分钟数取整（≥1）。
- 看门狗判据：服务端确认任务运行态（status=running）即保活；网络中断或
  服务端持续不确认运行态才判停。on_progress 里频繁打心跳不参与看门狗判定。
- video_translate 与 audio_translate 的 helper 行为一致（照抄口径）。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_silent_heartbeat.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import audio_translate as at
import video_translate as vt
from remote_client import RemoteScriptClient


class TestHeartbeatStageName(unittest.TestCase):
    """`_heartbeat_stage_name`：阶段行解析（两模块同款，抽 video 版验口径）。"""

    def test_capture_plain_stage(self):
        """`>>> 人声分离` → 人声分离。"""
        self.assertEqual(vt._heartbeat_stage_name(">>> 人声分离"), "人声分离")

    def test_capture_with_leading_space(self):
        """行首空白不影响识别。"""
        self.assertEqual(vt._heartbeat_stage_name("   >>> 翻译"), "翻译")

    def test_strip_technical_detail(self):
        """`|` 之后的技术明细剥离，只留阶段名。"""
        self.assertEqual(
            vt._heartbeat_stage_name(">>> 响度标准化 | 语言=en | 片段=00001.mp3"),
            "响度标准化")

    def test_warn_not_stage(self):
        """`>>> WARN: ...` 是告警行，不是阶段。"""
        self.assertIsNone(vt._heartbeat_stage_name(">>> WARN: W_TTS_MISSING | ..."))

    def test_error_not_stage(self):
        """`>>> ERROR: ...` 是错误行，不是阶段。"""
        self.assertIsNone(vt._heartbeat_stage_name(">>> ERROR: E_ASR | ..."))

    def test_completion_not_stage(self):
        """`>>> 口型分析完成` 是收尾行，不当作正在运行的阶段。"""
        self.assertIsNone(vt._heartbeat_stage_name(">>> 口型分析完成"))

    def test_non_marker_returns_none(self):
        """非 `>>>` 前缀的普通日志行不当作阶段。"""
        self.assertIsNone(vt._heartbeat_stage_name("[12:00:00] 普通日志"))

    def test_two_modules_agree(self):
        """video_translate 与 audio_translate 的阶段解析结果一致。"""
        samples = [
            ">>> 人声分离", ">>> 语音合成", ">>> WARN: x", ">>> 字幕分析完成",
            ">>> 响度标准化 | 语言=en", "普通行", "", ">>> ",
        ]
        for s in samples:
            self.assertEqual(vt._heartbeat_stage_name(s),
                             at._heartbeat_stage_name(s), s)


class TestSilentHeartbeat(unittest.TestCase):
    """`_SilentHeartbeat` 核心行为（注入 now，确定性）。"""

    def test_trigger_at_60s_exact_wording(self):
        """① 静默 60s 触发，文案精确（阶段名/分钟数/任务号）。"""
        hb = at._SilentHeartbeat("task123")
        hb.feed(">>> 翻译\n", now=1000.0)
        self.assertEqual(
            hb.heartbeat_line(now=1060.0),
            "[心跳] 翻译阶段运行中，已 1 分钟无新输出"
            "（服务端正常，任务 task123）")

    def test_minutes_round_down_min_one(self):
        """⑤ 分钟数取整下取且至少 1：60s→1、119s→1、120s→2、185s→3。"""
        hb = at._SilentHeartbeat("t")
        hb.feed(">>> 翻译\n", now=0.0)
        self.assertIn("已 1 分钟", hb.heartbeat_line(now=60.0))
        hb.feed(">>> 翻译\n", now=0.0)
        self.assertIn("已 1 分钟", hb.heartbeat_line(now=119.0))
        hb.feed(">>> 翻译\n", now=0.0)
        self.assertIn("已 2 分钟", hb.heartbeat_line(now=120.0))
        hb.feed(">>> 翻译\n", now=0.0)
        self.assertIn("已 3 分钟", hb.heartbeat_line(now=185.0))

    def test_once_per_silent_period(self):
        """② 一段静默只打一次；期间重复轮询不再打。"""
        hb = at._SilentHeartbeat("t")
        hb.feed(">>> 翻译\n", now=100.0)
        self.assertIsNotNone(hb.heartbeat_line(now=160.0))   # 首次打
        self.assertIsNone(hb.heartbeat_line(now=180.0))      # 同段静默不再打
        self.assertIsNone(hb.heartbeat_line(now=300.0))      # 更久也不打

    def test_new_output_reopens_next_silence(self):
        """② 收到新输出 → 重新计时，下一段静默会再打一次。"""
        hb = at._SilentHeartbeat("t")
        hb.feed(">>> 翻译\n", now=100.0)
        self.assertIsNotNone(hb.heartbeat_line(now=160.0))   # 第一段静默
        # 新输出到达（阶段切换），重置
        hb.feed(">>> 语音合成\n", now=205.0)
        self.assertIsNone(hb.heartbeat_line(now=250.0))      # 新静默不足 60s
        line = hb.heartbeat_line(now=265.0)                  # 新静默满 60s
        self.assertIsNotNone(line)
        self.assertIn("语音合成阶段运行中", line)

    def test_below_threshold_no_beat(self):
        """③ 静默 <60s 不打。"""
        hb = at._SilentHeartbeat("t")
        hb.feed(">>> 翻译\n", now=100.0)
        self.assertIsNone(hb.heartbeat_line(now=159.9))

    def test_stage_captured_from_marker(self):
        """④ 从 `>>>` 行捕获最近阶段名（后出现者覆盖前者）。"""
        hb = at._SilentHeartbeat("t")
        hb.feed(">>> 人声分离\n", now=100.0)
        self.assertEqual(hb.last_stage, "人声分离")
        hb.feed(">>> 语音识别\n>>> 翻译\n", now=110.0)
        self.assertEqual(hb.last_stage, "翻译")

    def test_fallback_when_no_marker(self):
        """④ 无 `>>>` 阶段行时兜底「远程任务」。"""
        hb = at._SilentHeartbeat("t")
        hb.feed("", now=100.0)  # 无阶段行，仅刷新起点
        self.assertEqual(hb.last_stage, "远程任务")
        line = hb.heartbeat_line(now=160.0)
        self.assertIn("远程任务阶段运行中", line)

    def test_warn_does_not_overwrite_stage(self):
        """WARN/收尾行不覆盖已捕获的正在运行阶段名。"""
        hb = at._SilentHeartbeat("t")
        hb.feed(">>> 口型分析\n", now=0.0)
        hb.feed(">>> WARN: W_LIPSYNC_GENERATE | ...\n>>> 口型分析完成\n", now=10.0)
        self.assertEqual(hb.last_stage, "口型分析")


class TestWatchdogUnaffected(unittest.TestCase):
    """看门狗语义：服务端确认任务运行态（status=running）即保活；心跳打印不参与。"""

    def _client(self, status_fn) -> RemoteScriptClient:
        c = RemoteScriptClient("http://127.0.0.1:9")
        c.status = status_fn  # 替身：不触网
        return c

    def test_running_status_keeps_watchdog_alive(self):
        """running 状态本身保活：raw_total_lines 不增长也不超时（心跳打满窗口照样正常返回）。"""
        state = {"n": 0}

        def status_fn(tid, since_line=0):
            state["n"] += 1
            n = state["n"]
            return {
                "task_id": "t",
                "status": "done" if n > 30 else "running",
                "return_code": 0 if n > 30 else None,
                "stdout": "", "stderr": "",
                "total_lines": 3,
                "raw_total_lines": 20,  # 恒定，不增长
            }

        beats = []
        hb = at._SilentHeartbeat("t", interval=0.02)

        def on_progress(info):
            # 与真实现同款：喂给心跳 + 打心跳行（interval 极小以便窗口内触发）
            stdout = info.get("stdout", "")
            if stdout:
                hb.feed(stdout)
            line = hb.heartbeat_line()
            if line:
                beats.append(line)

        client = self._client(status_fn)
        # 30 次轮询 × ~0.02s ≈ 0.6s > 0.2s 名义阈值，但 running 本身保活，未超时
        info = client.wait("t", poll_interval=0.02, timeout=0.2,
                           on_progress=on_progress)
        self.assertEqual(info["status"], "done")
        # 心跳确实在窗口内打了不止一次，且未导致任何异常
        self.assertGreaterEqual(len(beats), 1,
                                f"心跳未触发，无法证明其与看门狗解耦: {beats}")

    def test_unknown_status_still_times_out(self):
        """status 持续 unknown（如磁盘 fallback）且 raw 不增长 → 兜底活跃度超时仍生效。"""
        steady = {
            "task_id": "t", "status": "unknown", "return_code": None,
            "stdout": "", "stderr": "", "total_lines": 3, "raw_total_lines": 20,
        }
        client = self._client(lambda tid, since_line=0: dict(steady))
        with self.assertRaises(TimeoutError) as ctx:
            client.wait("t", poll_interval=0.02, timeout=0.2)
        self.assertIn("服务端未确认任务仍在运行", str(ctx.exception))

    def test_raw_growth_keeps_watchdog_alive(self):
        """raw_total_lines 持续增长 → 超过名义 timeout 仍不超时（既有语义锁定）。"""
        state = {"n": 0}

        def status_fn(tid, since_line=0):
            state["n"] += 1
            n = state["n"]
            return {
                "task_id": "t",
                "status": "done" if n > 30 else "running",
                "return_code": 0 if n > 30 else None,
                "stdout": "", "stderr": "",
                "total_lines": 1,
                "raw_total_lines": 100 + n,  # 每次轮询都增长
            }

        client = self._client(status_fn)
        info = client.wait("t", poll_interval=0.02, timeout=0.2)
        # 30 次轮询 × ~0.02s ≈ 0.6s > 0.2s 名义阈值，但因 raw 一直增长，未超时
        self.assertEqual(info["status"], "done")


if __name__ == "__main__":
    unittest.main(verbosity=2)
