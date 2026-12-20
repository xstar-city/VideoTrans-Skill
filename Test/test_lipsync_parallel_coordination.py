#!/usr/bin/env python3
"""后期链并行协调纯逻辑测试（自包含可直跑，全离线不发网络请求）。

背景（用户 2026-12-09 拍板）：Step 2 完成后，Step 3 成片烧录（本地 CPU 旁路）
与 Step 4a 口型分析（远程 GPU 串行队列）并行墙钟交错。本测试只验证协调层
的纯逻辑（分支结果聚合 / join / 异常与取消传播 / 依赖序 gate），用 monkeypatch
替身替换阶段函数，不跑真实 ffmpeg/网络：

- `_run_branch_capturing` / `_join_branch` / `_BranchError`：工作分支成功归一
  为 None、非取消异常收回 _BranchError（不静默）、KeyboardInterrupt 原样上抛；
- `_run_lipsync_parallel`：Thread B（烧录）与主线程（分析）并行发起、分析
  完成且烧录 join 后才进入生成（依赖序 gate）、烧录线程异常仅告警不阻断、
  分析阶段级异常按「口型失败不阻断」告警返回、生成阶段 ClientFatalError 上抛
  （干净整体失败）、Ctrl+C 取消传播；
- `_lipsync_analyze` + `_lipsync_generate` 串行组合的 `_run_lipsync_stage`
  与并行路径产物无关性（互不重复调用阶段）。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" \
      Test/test_lipsync_parallel_coordination.py
"""
from __future__ import annotations

import contextlib
import io
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import video_translate as vt


class TestBranchCapturing(unittest.TestCase):
    """_run_branch_capturing / _join_branch：分支结果归一。"""

    def _run(self, body):
        with ThreadPoolExecutor(max_workers=1) as ex:
            return vt._join_branch(ex.submit(vt._run_branch_capturing, body))

    def test_success_returns_none(self):
        self.assertIsNone(self._run(lambda: None))

    def test_non_cancel_exception_captured_not_raised(self):
        def boom():
            raise RuntimeError("mux 挂了")
        result = self._run(boom)
        self.assertIsInstance(result, vt._BranchError)
        self.assertIsInstance(result.exc, RuntimeError)
        self.assertIn("mux 挂了", str(result.exc))
        self.assertIn("Traceback", result.traceback_text)

    def test_keyboard_interrupt_propagates(self):
        def cancel():
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self._run(cancel)

    def test_base_exception_also_captured(self):
        def boom():
            raise SystemExit(3)
        result = self._run(boom)
        self.assertIsInstance(result, vt._BranchError)
        self.assertIsInstance(result.exc, SystemExit)


class TestLipsyncParallelOrchestration(unittest.TestCase):
    """_run_lipsync_parallel：并行发起、依赖序 gate、异常/取消语义。"""

    def _run_parallel(self, *, analyze, generate, burn=None, log=None):
        """以替身跑 _run_lipsync_parallel。

        analyze/ generate 替身签名同真实阶段；burn 替身替换 _burn_translated_videos。
        记录调用顺序到 log（时间线断言用）。
        """
        log = log if log is not None else []
        events = []

        def burn_body(*a, **k):
            # 与真实 _burn_translated_videos 同签名（位置参数 + 关键字）
            events.append("burn_start")
            if burn is not None:
                burn(*a, **k)
            events.append("burn_end")

        def analyze_stub(*a, **k):
            events.append("analyze_start")
            r = analyze(*a, **k)
            events.append("analyze_end")
            return r

        def generate_stub(*a, **k):
            events.append("generate_start")
            r = generate(*a, **k)
            events.append("generate_end")
            return r

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
                mock.patch.object(vt, "_burn_translated_videos", burn_body), \
                mock.patch.object(vt, "_lipsync_analyze", analyze_stub), \
                mock.patch.object(vt, "_lipsync_generate", generate_stub):
            vt._run_lipsync_parallel(
                {}, [], ["en"], "http://mock",
                logo_png=None, burn_logo_corner="auto", burn_logo_hold=60.0,
                burn_logo_fade=1.0, burn_logo_rest=2.0, burn_logo_pop=True,
                task_id_dir=None, keep_server_files=False,
                lipsync_clear_cache=False, lipsync_reanalyze=False,
                subtitle_mode=None, use_gpu=False)
        return events, buf.getvalue()

    def test_generate_gated_after_analyze_and_burn_join(self):
        """生成在「分析完成」且「烧录 join」之后才启动（依赖序 gate）。"""
        def analyze(*a, **k):
            return [], [], 0

        events, _ = self._run_parallel(
            analyze=analyze, generate=lambda *a, **k: ([], [], 0))
        # burn_start 在 analyze_start 之前发起（并行），但 generate_start 必在
        # analyze_end 与 burn_end 之后
        self.assertLess(events.index("burn_start"),
                        events.index("generate_start"))
        self.assertLess(events.index("analyze_end"),
                        events.index("generate_start"))
        self.assertLess(events.index("burn_end"),
                        events.index("generate_start"))

    def test_analyze_and_burn_overlap(self):
        """分析期与烧录期真实并发：烧录未结束时分析已开始。"""
        burn_started = threading.Event()
        release_burn = threading.Event()

        def burn(*a, **k):
            burn_started.set()
            release_burn.wait(timeout=5)  # 卡住烧录，直到分析已开跑

        def analyze(*a, **k):
            self.assertTrue(burn_started.wait(timeout=5),
                            "烧录应在分析前已发起")
            release_burn.set()  # 分析开始 → 放行烧录
            return [], [], 0

        events, _ = self._run_parallel(
            burn=burn, analyze=analyze,
            generate=lambda *a, **k: ([], [], 0))
        self.assertLess(events.index("analyze_start"),
                        events.index("burn_end"))

    def test_burn_thread_error_warns_not_blocks(self):
        """烧录线程级异常：仅告警，不阻断口型生成。"""
        def burn(*a, **k):
            raise RuntimeError("线程崩了")

        gen_called = []

        def generate(*a, **k):
            gen_called.append(True)
            return [], [], 0

        events, out = self._run_parallel(
            burn=burn, analyze=lambda *a, **k: ([{"x": 1}], [], 0),
            generate=generate)
        self.assertTrue(gen_called, "烧录异常不应阻断生成")
        self.assertIn("成片烧录线程异常", out)

    def test_analyze_fatal_error_clean_raise_after_join(self):
        """分析阶段 ClientFatalError：join 烧录后干净上抛（整体失败）。"""
        burn_done = []

        def burn(*a, **k):
            burn_done.append(True)

        def analyze(*a, **k):
            raise vt.ClientFatalError("E_SUBTITLE", "字幕链前置失败")

        with self.assertRaises(vt.ClientFatalError):
            self._run_parallel(burn=burn, analyze=analyze,
                               generate=lambda *a, **k: ([], [], 0))
        self.assertTrue(burn_done, "致命上抛前须 join 烧录（不留半途）")

    def test_analyze_generic_error_warns_and_skips(self):
        """分析阶段级普通异常：告警跳过（口型失败不阻断），不进生成。"""
        gen_called = []

        def analyze(*a, **k):
            raise RuntimeError("客户端构造失败")

        events, out = self._run_parallel(
            analyze=analyze,
            generate=lambda *a, **k: gen_called.append(True))
        self.assertFalse(gen_called, "分析阶段异常后不应进入生成")
        self.assertIn("口型对齐阶段异常，已跳过", out)

    def test_generate_fatal_error_propagates(self):
        """生成阶段 ClientFatalError：上抛（干净整体失败）。"""
        def generate(*a, **k):
            raise vt.ClientFatalError("E_SUBTITLE", "字幕链前置失败")

        with self.assertRaises(vt.ClientFatalError):
            self._run_parallel(
                analyze=lambda *a, **k: ([{"x": 1}], [], 0), generate=generate)

    def test_generate_generic_error_warns(self):
        """生成阶段普通异常：告警跳过（不中断翻译成片交付）。"""
        def generate(*a, **k):
            raise RuntimeError("生成阶段崩了")

        _, out = self._run_parallel(
            analyze=lambda *a, **k: ([{"x": 1}], [], 0), generate=generate)
        self.assertIn("口型对齐阶段异常，已跳过", out)

    def test_keyboard_interrupt_propagates(self):
        """Ctrl+C：取消原样上抛（外层走 130）。"""
        def analyze(*a, **k):
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self._run_parallel(
                analyze=analyze, generate=lambda *a, **k: ([], [], 0))


class TestSubtitleCutAhead(unittest.TestCase):
    """Step 3.5 字幕擦除∥切片（重叠点 2）：跨视频预切 + 缓存避免重切。

    两个视频，第二个视频的段切片应在播放第一个视频远程擦除时被预切；主循环
    消费缓存，不再重复切（cut_segment_clips 每视频至多一次），擦除仍按视频序
    串行发起（远程 GPU 队列）。
    """

    def setUp(self):
        import tempfile
        import json
        import subtitle_union as subu
        self.subu = subu
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.videos = []
        for name in ("1", "2"):
            vdir = self.root / name
            vdir.mkdir()
            video = vdir / f"{name}.mp4"
            video.write_bytes(b"v")
            seg_dir = vt.build_segments_dir(video)
            (seg_dir / subu.SUBTITLE_DIRNAME).mkdir(parents=True)
            # 单位置段 + 帧域匹配的 plan（fps 与探测一致）
            plan = {
                "version": "plan-v1",
                "analyze_fps": 30.0,
                "analyze_frame_count": 120,
                "analyze_size": [320, 240],
                "segments": [{"segment_id": f"seg-{name}-001",
                              "start_frame": 1, "end_frame": 10}],
            }
            subu.plan_path(seg_dir).write_text(json.dumps(plan),
                                               encoding="utf-8")
            subu.write_plan_meta(subu.plan_meta_path(seg_dir), video)
            # 翻译成片 + final.mp3 就位（否则装配循环按「成片不存在/音频缺失」跳过）
            out_video = vt.build_translated_output_path(video, video, "en")
            out_video.write_bytes(b"film")
            lang_dir = seg_dir / "en"
            lang_dir.mkdir(parents=True, exist_ok=True)
            (lang_dir / vt.FINAL_AUDIO_FILENAME).write_bytes(b"audio")
            self.videos.append(video)

    def test_cut_once_per_video_with_cross_video_prefetch(self):
        cut_calls = []
        erase_order = []

        def fake_cut(base_video, plan, seg_dir, stem, *, fps=None):
            cut_calls.append(str(stem))
            # 返回一个真实存在的小文件作为切片
            clip = seg_dir / self.subu.subtitle_dir(seg_dir).name / "x.mp4"
            clip.parent.mkdir(parents=True, exist_ok=True)
            clip.write_bytes(b"c")
            return [clip]

        def fake_download_erased(client, task_id, seg_dir, remote_out_dir,
                                 result_path, segments, plan_file, dims):
            return {}, []

        class OkClient:
            def __init__(self, url):
                pass

            def upload(self, *a, **k):
                return {}

            def run(self, script, args=[], task_id=None, **k):
                erase_order.append(args)
                return {}

            def wait(self, *a, **k):
                return {"status": "done", "return_code": 0}

            def cancel(self, *a, **k):
                pass

        info = {"width": 320, "height": 240, "fps": 30.0, "nb_frames": 120}
        video_data = {v: {"upload": v} for v in self.videos}
        buf = io.StringIO()
        import audio_translate
        import remote_client
        with contextlib.redirect_stdout(buf), \
                mock.patch.object(remote_client, "RemoteScriptClient", OkClient), \
                mock.patch.object(audio_translate, "_load_task_id",
                                  lambda v, task_id_dir=None: "task-1"), \
                mock.patch.object(audio_translate, "_compute_dest_dir",
                                  lambda v: "job"), \
                mock.patch.object(vt.lsu, "probe_video_stream",
                                  lambda p: dict(info)), \
                mock.patch.object(vt.subu, "cut_segment_clips", fake_cut), \
                mock.patch.object(vt, "_subtitle_products_ready",
                                  lambda *a, **k: False), \
                mock.patch.object(vt, "_download_subtitle_erased",
                                  fake_download_erased), \
                mock.patch.object(vt, "_atomic_download",
                                  lambda *a, **k: None), \
                mock.patch.object(vt, "_assemble_subtitle_video",
                                  lambda *a, **k: None):
            vt._run_subtitle_stage(video_data, [], ["en"], "http://mock")
        # 每个视频只切一次（第二个视频消费了预切缓存，不再重复切）
        self.assertEqual(sorted(cut_calls), ["1", "2"])
        # 两个视频都发起了远程擦除（GPU 队列按视频序）
        self.assertEqual(len(erase_order), 2)

    def test_ready_video_not_precut_nor_touched(self):
        """就绪免预切：已就绪视频不得触发切段，主循环对其零动作。

        回归 P0：视频2 字幕替换成片已就绪（就绪态），视频1 擦除在飞时，预切
        登记点对视频2 补「产物已就绪」短路——不登记预切（不切段、不翻新段
        切片 mtime），主循环进视频2 时整视频跳过：不重切、不上传、不重擦。
        """
        cut_calls = []
        upload_calls = []
        erase_order = []

        def fake_cut(base_video, plan, seg_dir, stem, *, fps=None):
            cut_calls.append(str(stem))
            clip = seg_dir / self.subu.subtitle_dir(seg_dir).name / "x.mp4"
            clip.parent.mkdir(parents=True, exist_ok=True)
            clip.write_bytes(b"c")
            return [clip]

        def fake_download_erased(client, task_id, seg_dir, remote_out_dir,
                                 result_path, segments, plan_file, dims):
            return {}, []

        class OkClient:
            def __init__(self, url):
                pass

            def upload(self, path, *a, **k):
                upload_calls.append(str(getattr(path, "name", path)))
                return {}

            def run(self, script, args=[], task_id=None, **k):
                erase_order.append(args)
                return {}

            def wait(self, *a, **k):
                return {"status": "done", "return_code": 0}

            def cancel(self, *a, **k):
                pass

        info = {"width": 320, "height": 240, "fps": 30.0, "nb_frames": 120}
        video_data = {v: {"upload": v} for v in self.videos}

        # 就绪态仅对视频2成立（视频1 未就绪 → 照常切/擦）
        ready_video = self.videos[1]

        def fake_ready(video_path, *a, **k):
            return Path(video_path) == ready_video

        buf = io.StringIO()
        import audio_translate
        import remote_client
        with contextlib.redirect_stdout(buf), \
                mock.patch.object(remote_client, "RemoteScriptClient", OkClient), \
                mock.patch.object(audio_translate, "_load_task_id",
                                  lambda v, task_id_dir=None: "task-1"), \
                mock.patch.object(audio_translate, "_compute_dest_dir",
                                  lambda v: "job"), \
                mock.patch.object(vt.lsu, "probe_video_stream",
                                  lambda p: dict(info)), \
                mock.patch.object(vt.subu, "cut_segment_clips", fake_cut), \
                mock.patch.object(vt, "_subtitle_products_ready", fake_ready), \
                mock.patch.object(vt, "_download_subtitle_erased",
                                  fake_download_erased), \
                mock.patch.object(vt, "_atomic_download",
                                  lambda *a, **k: None), \
                mock.patch.object(vt, "_assemble_subtitle_video",
                                  lambda *a, **k: None):
            vt._run_subtitle_stage(video_data, [], ["en"], "http://mock")

        # 视频2 就绪：未被预切、主循环也未重切（切段只发生在视频1）
        self.assertEqual(cut_calls, ["1"])
        # 只对视频1 发起一次远程擦除（视频2 整视频跳过，零远程动作）
        self.assertEqual(len(erase_order), 1)
        # 视频2 的段切片未被上传（零上传动作）
        self.assertFalse(any(n.startswith("2") for n in upload_calls))


class TestSerialStageComposition(unittest.TestCase):
    """_run_lipsync_stage = _lipsync_analyze + _lipsync_generate 串行组合。"""

    def test_calls_analyze_then_generate(self):
        order = []

        def fake_analyze(*a, **k):
            order.append("analyze")
            return [{"x": 1}], [], 0

        def fake_generate(*a, **k):
            order.append("generate")
            return [], [], 0

        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(vt, "_lipsync_analyze", fake_analyze), \
                mock.patch.object(vt, "_lipsync_generate", fake_generate):
            vt._run_lipsync_stage({}, [], ["en"], "http://mock")
        self.assertEqual(order, ["analyze", "generate"])

    def test_generate_receives_analyze_failures(self):
        captured = {}

        def fake_analyze(*a, **k):
            return [{"x": 1}], [("v", "prepare_plan: boom")], 2

        def fake_generate(prepared, target_codes, server_url, **k):
            captured.update(k)
            return [], [], 0

        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(vt, "_lipsync_analyze", fake_analyze), \
                mock.patch.object(vt, "_lipsync_generate", fake_generate):
            vt._run_lipsync_stage({}, [], ["en"], "http://mock")
        self.assertEqual(captured["failures"], [("v", "prepare_plan: boom")])
        self.assertEqual(captured["skipped"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
