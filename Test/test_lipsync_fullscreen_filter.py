#!/usr/bin/env python3
"""Basic 全屏脸过滤判据与接线的离线测试（全离线，不跑 ffmpeg、不发网络请求）。

覆盖（宪法原则 22，细则见 服务端/口型对齐阶段/01-路线与入口.md）：
- fullscreen_span_filter 判据：双簇过滤（线 = 隙两侧几何中点，小簇全滤、
  大簇保留）、单簇不滤（最大倍隙 < 1.5）、倍隙边界（恰 1.5 启用 / 1.49
  不启用）、多驱动身份取各身份 P50 最大值、fail-open（analysis 高度缺失 /
  tracks 空 / span 无 pass_refs / pass_refs 越界 / frames-bboxes 不等长 →
  不抛异常且无尺寸 span 不被过滤）、帧域裁剪（span 帧域外的轨迹框不参与
  P50）、尺度不变（倍隙判定用分析分辨率原始值，换算浮点噪声不改变分簇）。
- 接线冒烟：process_video_pipeline 在 asr_mode="basic" 时向 Step 4 并行编排
  传 fullscreen_filter=True、默认 precise 时 False；_lipsync_analyze 与
  _run_lipsync_parallel 签名均接受 fullscreen_filter 关键字（默认 False =
  既有调用方零变化）；_run_lipsync_parallel → _lipsync_analyze 第二跳转发。
- 过滤应用：_lipsync_analyze 部分过滤（spans 已滤 + 被剔 index 随
  prepared 下发）、真实路径 fail-open（缺尺寸窗保留）与全滤防御分支
  （失败登记 + 旧成片陈旧警示）。
- 并集贯通（双开 --subtitle-mode replace/erase-replace）：含被剔驱动窗的容器整容器跳过（不发
  generate 请求、走兜底），仅 kept 窗容器照常请求生成。
- 成片级覆盖记录判据（精确/并集内层/并集外层三闸统一）：mtime+分辨率+
  覆盖记录一致三条件齐全才跳过；basic(有剔)→normal→basic 双向切换一律
  重装并更新记录、稳定态续跑跳过、旧版无记录成片首次必重装；空覆盖
  （dropped 非空且全部生成失败）照常装配落空记录。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" -m pytest \
      Test/test_lipsync_fullscreen_filter.py -q
  （或 unittest：python Test/test_lipsync_fullscreen_filter.py）
"""
from __future__ import annotations

import contextlib
import inspect
import io
import json
import math
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

CLIENT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CLIENT_ROOT))

import lipsync_units as lsu
import subtitle_union as subu
import video_translate as vt
from Common.language_map import get_language_dir_name

ANALYSIS_WH = (854, 480)
TARGET_WH = (1920, 1080)
SCALE = TARGET_WH[1] / ANALYSIS_WH[1]  # 1080 / 480 = 2.25


def _track(pid, frames, longs):
    """frames 序列 + 各帧框长边 → 轨迹（框取 [0, 0, L, L]，长边 = L）。"""
    return {
        "person_id": pid,
        "kept": True,
        "frames": list(frames),
        "bboxes": [[0, 0, L, L] for L in longs],
    }


def _span(idx, f0, f1, pass_idx=(0,)):
    """最小 span（含帧域 f0/f1 与 pass_refs → 趟号列表）。"""
    return {
        "index": idx,
        "stems": [f"{idx}.000"],
        "t0": f0 / 25.0,
        "t1": f1 / 25.0,
        "n_frames": f1 - f0 + 1,
        "f0": f0,
        "f1": f1,
        "pass_refs": [[pi] for pi in pass_idx],
    }


def _plan(tracks, pass_plans=None, spans=None, **analysis_overrides):
    """最小 plan：analysis 854×480（分析分辨率），tracks/pass_plans 可注入。"""
    analysis = {"width": ANALYSIS_WH[0], "height": ANALYSIS_WH[1],
                "n_total_frames": 200, "asd": {"audio_source": "vocals"}}
    analysis.update(analysis_overrides)
    return {
        "plan_version": 6,
        "payload_fingerprint": "fp",
        "analysis": analysis,
        "tracks": tracks,
        "pass_plans": (pass_plans if pass_plans is not None
                       else [{"persons": [t["person_id"]]} for t in tracks]),
        "spans": spans or [],
    }


def _cluster_plan(sizes_ana):
    """每 span 一个专属身份：轨迹框在 span 帧域内、长边恒 = sizes_ana[i]。

    span 帧域互不重叠（i*100 起 25 帧），身份轨迹只在各自帧域内——
    各 span 尺寸恰好等于 sizes_ana[i] × SCALE。
    """
    tracks = []
    pass_plans = []
    spans = []
    for i, size in enumerate(sizes_ana):
        f0 = i * 100
        f1 = f0 + 24
        pid = f"P{i}"
        frames = list(range(f0, f1 + 1))
        tracks.append(_track(pid, frames, [size] * len(frames)))
        pass_plans.append({"persons": [pid]})
        spans.append(_span(i, f0, f1, pass_idx=(i,)))
    return _plan(tracks, pass_plans, spans), spans


class TestFullscreenSpanFilter(unittest.TestCase):
    """fullscreen_span_filter 判据（宪法原则 22）。"""

    def test_two_clusters_filtered(self):
        """双簇：小簇 [160..320] 大簇 [560,590]（分析分辨率）→ 启用，
        线 = sqrt(小簇最大×大簇最小)。保留/剔除行为由真实路径用例锁
        （TestAnalyzeApply），纯判据用例只断言 line/sizes。"""
        sizes_ana = [160, 170, 230, 240, 300, 320, 560, 590]
        plan, spans = _cluster_plan(sizes_ana)
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNotNone(line)
        # 换算后：小簇最大 320×2.25=720，大簇最小 560×2.25=1260
        expected = math.sqrt(720.0 * 1260.0)
        self.assertAlmostEqual(line, expected, delta=1.0)
        self.assertEqual(len(sizes), len(sizes_ana))
        for i, size in enumerate(sizes_ana):
            self.assertAlmostEqual(sizes[i], size * SCALE, places=6)

    def test_single_cluster_not_filtered(self):
        """单簇 [300,310,320,330]：最大倍隙 < 1.5 → 不启用，尺寸全在。"""
        plan, spans = _cluster_plan([300, 310, 320, 330])
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNone(line)
        self.assertEqual(len(sizes), 4)

    def test_gap_boundary_exactly_ratio_enables(self):
        """相邻倍隙恰 = 1.5：启用，线 = 隙两侧几何中点。"""
        plan, spans = _cluster_plan([100, 150])
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNotNone(line)
        expected = math.sqrt(225.0 * 337.5)
        self.assertAlmostEqual(line, expected, delta=1.0)

    def test_gap_below_ratio_disables(self):
        """相邻倍隙 1.49：不启用。"""
        plan, spans = _cluster_plan([100, 149])
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNone(line)
        self.assertEqual(len(sizes), 2)

    def test_multi_identity_takes_max_p50(self):
        """一个 span 两个驱动身份：取两身份 P50 的较大者。"""
        frames = list(range(0, 25))
        tracks = [
            _track("A", frames, [200] * 25),   # P50 = 200（分析分辨率）
            _track("B", frames, [300] * 25),   # P50 = 300（较大者）
        ]
        plan = _plan(
            tracks,
            pass_plans=[{"persons": ["A"]}, {"persons": ["B"]}],
            spans=[_span(0, 0, 24, pass_idx=(0, 1))],
        )
        line, sizes = lsu.fullscreen_span_filter(plan, [plan["spans"][0]],
                                                 TARGET_WH)
        self.assertIsNone(line)  # 单 span 无相邻倍隙可言
        self.assertAlmostEqual(sizes[0], 300 * SCALE, places=6)

    # ---- fail-open（数据缺失不抛异常、无尺寸 span 不被过滤）------------

    def test_failopen_missing_analysis_height(self):
        plan, spans = _cluster_plan([100, 150])
        del plan["analysis"]["height"]
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNone(line)
        self.assertEqual(sizes, {})

    def test_failopen_empty_tracks(self):
        plan = _plan(tracks=[], spans=[_span(0, 0, 24), _span(1, 100, 124)])
        line, sizes = lsu.fullscreen_span_filter(plan, plan["spans"], TARGET_WH)
        self.assertIsNone(line)
        self.assertEqual(sizes, {})

    def test_failopen_missing_tracks_key(self):
        plan = _plan(tracks=[], spans=[_span(0, 0, 24), _span(1, 100, 124)])
        del plan["tracks"]
        line, sizes = lsu.fullscreen_span_filter(plan, plan["spans"], TARGET_WH)
        self.assertIsNone(line)
        self.assertEqual(sizes, {})

    def test_failopen_span_without_pass_refs(self):
        """span 无 pass_refs：该 span 无尺寸、另一 span 正常计尺寸。
        无尺寸 span 不被过滤的保留行为由真实路径用例锁（TestAnalyzeApply）。"""
        tracks = [_track("A", list(range(0, 25)), [100] * 25)]
        spans = [_span(0, 0, 24), _span(1, 100, 124)]
        spans[1].pop("pass_refs")
        plan = _plan(tracks, pass_plans=[{"persons": ["A"]}], spans=spans)
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNone(line)  # 只剩 1 个尺寸值，无相邻倍隙
        self.assertIn(0, sizes)
        self.assertNotIn(1, sizes)

    def test_failopen_pass_refs_out_of_range(self):
        """pass_refs 趟号越界：该 span 无驱动身份、无尺寸。"""
        tracks = [_track("A", list(range(0, 25)), [100] * 25)]
        spans = [_span(0, 0, 24, pass_idx=(5,))]
        plan = _plan(tracks, pass_plans=[{"persons": ["A"]}], spans=spans)
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNone(line)
        self.assertEqual(sizes, {})

    def test_failopen_frames_bboxes_length_mismatch(self):
        """frames 与 bboxes 不等长的轨迹整体弃用（不猜对位）。"""
        tr = _track("A", list(range(0, 25)), [100] * 25)
        tr["bboxes"] = tr["bboxes"][:-1]  # 破坏等长
        spans = [_span(0, 0, 24), _span(1, 100, 124)]
        plan = _plan([tr], pass_plans=[{"persons": ["A"]}], spans=spans)
        plan["tracks"] = [tr]
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNone(line)
        self.assertEqual(sizes, {})

    # ---- 帧域裁剪 ------------------------------------------------------

    def test_frame_domain_clips_boxes(self):
        """帧域外的框不参与 P50：域内 100（17 帧）/ 域外 500（24 帧），
        若不裁剪，41 框中位数会落到 500。"""
        frames = list(range(0, 41))
        longs = [100] * 17 + [500] * 24  # 帧 0~16 在域内，17~40 在域外
        tracks = [_track("A", frames, longs)]
        spans = [_span(0, 0, 16), _span(1, 100, 124)]
        plan = _plan(tracks, pass_plans=[{"persons": ["A"]}], spans=spans)
        # span1 帧域 [100,124] 与轨迹帧域 [0,40] 无交集 → 无尺寸
        line, sizes = lsu.fullscreen_span_filter(plan, spans, TARGET_WH)
        self.assertIsNone(line)
        self.assertAlmostEqual(sizes[0], 100 * SCALE, places=6)
        self.assertNotIn(1, sizes)

    def test_scale_invariance_under_float_noise(self):
        """T8 尺度不变回归：scale=1.1 的换算浮点噪声（100×1.1 与 150×1.1
        的商 < 1.5）不得改变分簇判定——倍隙恰 1.5 的原始 P50 仍启用，
        线与返回尺寸 = 原始值 × scale。"""
        plan, spans = _cluster_plan([100, 150])
        target = (1056, 528)  # 528 / 480 = 1.1
        line, sizes = lsu.fullscreen_span_filter(plan, spans, target)
        self.assertIsNotNone(line)
        self.assertAlmostEqual(line, math.sqrt(100.0 * 150.0) * 1.1, delta=0.5)
        self.assertAlmostEqual(sizes[0], 100 * 1.1, places=6)
        self.assertAlmostEqual(sizes[1], 150 * 1.1, places=6)


class TestWiring(unittest.TestCase):
    """接线冒烟：process_video_pipeline 按 asr_mode 向 Step 4 传 fullscreen_filter。

    以空视频列表离线跑 process_video_pipeline：Step 1~3 无副作用，Step 4
    调用被替身捕获（手法照 test_lipsync_entry_flags.TestStep4Kwargs）。
    """

    def _capture(self, **kwargs):
        captured = {}

        def fake_stage(*args, **call_kwargs):
            captured.update(call_kwargs)

        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(vt, "detect_gpu_available", lambda: False),
            mock.patch.object(vt, "_run_lipsync_parallel", fake_stage),
        ):
            vt.process_video_pipeline(
                [], ["en"], "http://mock", lipsync=True, **kwargs)
        return captured

    def test_basic_mode_forwards_true(self):
        captured = self._capture(asr_mode="basic")
        self.assertIs(captured.get("fullscreen_filter"), True)

    def test_precise_mode_forwards_false(self):
        captured = self._capture()
        self.assertIs(captured.get("fullscreen_filter"), False)

    def test_signatures_accept_keyword_default_false(self):
        """两处签名均接受 fullscreen_filter 关键字且默认 False（不传 = 现状）。"""
        for func in (vt._lipsync_analyze, vt._run_lipsync_parallel):
            with self.subTest(func=func.__name__):
                param = inspect.signature(func).parameters["fullscreen_filter"]
                self.assertIs(param.default, False)
                self.assertIs(param.kind, inspect.Parameter.KEYWORD_ONLY)


class TestParallelForwarding(unittest.TestCase):
    """T9：_run_lipsync_parallel → _lipsync_analyze 的 fullscreen_filter 转发。"""

    def _run_parallel(self, fullscreen_filter):
        captured = {}

        def fake_analyze(*args, **kwargs):
            captured.update(kwargs)
            return [], [], 0

        def fake_generate(*args, **kwargs):
            return [], [], 0

        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(vt, "_lipsync_analyze", fake_analyze),
            mock.patch.object(vt, "_lipsync_generate", fake_generate),
        ):
            vt._run_lipsync_parallel(
                [], [], ["en"], "http://mock",
                logo_png=None, burn_logo_corner="auto", burn_logo_hold=60.0,
                burn_logo_fade=1.0, burn_logo_rest=2.0, burn_logo_pop=True,
                task_id_dir=None, keep_server_files=False,
                lipsync_clear_cache=False, lipsync_reanalyze=False,
                subtitle_mode=None, fullscreen_filter=fullscreen_filter,
                use_gpu=False)
        return captured

    def test_true_forwarded_to_analyze(self):
        captured = self._run_parallel(True)
        self.assertIs(captured.get("fullscreen_filter"), True)

    def test_false_forwarded_to_analyze(self):
        captured = self._run_parallel(False)
        self.assertIs(captured.get("fullscreen_filter"), False)


class TestAnalyzeApply(unittest.TestCase):
    """T10：_lipsync_analyze(fullscreen_filter=True) 真实应用过滤。

    stub 4a 前置（远程客户端 / 任务号 / 目录探测 / 计划就绪），过滤判据
    真跑（lsu.fullscreen_span_filter 不 stub，全滤场景除外）。
    """

    def _make_env(self):
        tmp = Path(tempfile.mkdtemp(prefix="_ff_test_"))
        video = tmp / "video.mp4"
        video.write_bytes(b"")
        dest = tmp / "dest"
        dest.mkdir()
        seg = tmp / "segments"
        seg.mkdir()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        return tmp, video, dest, seg

    def _analyze(self, video, dest, seg, plan_spans, *, extra_patches=None):
        patches = [
            mock.patch("remote_client.RemoteScriptClient", mock.Mock()),
            mock.patch.object(vt, "build_segments_dir", lambda p: seg),
            mock.patch.object(lsu, "probe_video_stream",
                              lambda *a, **k: {"width": 854, "height": 1080}),
            mock.patch("audio_translate._load_task_id",
                       lambda *a, **k: "tid"),
            mock.patch("audio_translate._compute_dest_dir",
                       lambda *a, **k: str(dest)),
            mock.patch.object(vt, "_lipsync_prepare_plan",
                              lambda *a, **k: plan_spans),
        ] + (extra_patches or [])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                result = vt._lipsync_analyze(
                    {video: {}}, [], ["en"], "http://mock",
                    fullscreen_filter=True)
        return result, out.getvalue()

    def test_partial_filter_records_dropped(self):
        tmp, video, dest, seg = self._make_env()
        plan, spans = _cluster_plan([100, 100, 500, 500])
        prepared, failures, skipped = self._analyze(video, dest, seg,
                                                    (plan, spans))[0]
        self.assertEqual(skipped, 0)
        self.assertEqual(failures, [])
        self.assertEqual(len(prepared), 1)
        entry = prepared[0]
        # spans 已滤：只剩大簇
        self.assertEqual({s["index"] for s in entry["spans"]}, {2, 3})
        # dropped 信息随 prepared 下发（被剔 index 升序列表）
        self.assertEqual(entry["fullscreen_dropped"], [0, 1])

    def test_partial_filter_keeps_missing_size_span(self):
        """真实路径 fail-open：双簇 + 一个无 pass_refs 的窗 → 小簇被剔、
        大簇与无尺寸窗照常保留（保留/剔除行为由编排函数承担）。"""
        tmp, video, dest, seg = self._make_env()
        plan, spans = _cluster_plan([100, 500])
        # 第三窗（帧域 200-224）无 pass_refs → 无尺寸，fail-open 保留
        extra = _span(2, 200, 224)
        extra.pop("pass_refs")
        spans.append(extra)
        plan["spans"] = spans
        prepared, failures, skipped = self._analyze(video, dest, seg,
                                                    (plan, spans))[0]
        self.assertEqual(failures, [])
        self.assertEqual(len(prepared), 1)
        kept_idx = {s["index"] for s in prepared[0]["spans"]}
        self.assertEqual(kept_idx, {1, 2})  # 大簇 + 无尺寸窗保留，小簇被剔
        self.assertEqual(prepared[0]["fullscreen_dropped"], [0])

    def test_all_filtered_marks_failure_and_warns_stale(self):
        tmp, video, dest, seg = self._make_env()
        plan, spans = _cluster_plan([100, 150])
        # 预置旧成片（陈旧警示需 stale.exists()）
        stale = vt.build_lipsync_output_path(
            vt.build_translated_output_path(video, video, "en"))
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_bytes(b"")
        # 正常自适应找线不会全滤（线是隙两侧几何中点，大侧必保留）：
        # stub 判据强造「线高于全部尺寸」验证全滤防御分支
        stub = lambda *a, **k: (1000.0, {0: 100.0, 1: 60.0})
        (prepared, failures, skipped), out = self._analyze(
            video, dest, seg, (plan, spans),
            extra_patches=[mock.patch.object(lsu, "fullscreen_span_filter",
                                             stub)])
        self.assertEqual(prepared, [])
        self.assertEqual(len(failures), 1)
        self.assertIn("全部驱动窗未达全屏脸线", failures[0][1])
        self.assertIn("旧口型成片已陈旧（全部驱动窗被全屏过滤）", out)
        self.assertIn(stale.name, out)


class TestUnionDroppedSkip(unittest.TestCase):
    """T11：并集路径含被剔驱动窗的容器整跳；仅 kept 窗容器照常请求生成。"""

    @staticmethod
    def _make_ctx(tmp, comp_f0, comp_n):
        plan = {
            "analysis": {"n_total_frames": 200},
            "spans": [
                {"index": 0, "f0": 0, "f1": 49, "n_frames": 50,
                 "stems": ["0.000"]},
                {"index": 1, "f0": 50, "f1": 99, "n_frames": 50,
                 "stems": ["1.000"]},
            ],
        }
        ctx = {
            "components": [{"index": 0, "f0": comp_f0,
                            "f1": comp_f0 + comp_n - 1,
                            "n_frames": comp_n, "span_indices": [0, 1]}],
            "containers": [Path("c_u0_hd.mp4")],
            "erased": {},
            "gen_input": {},
            "uploaded_extra": {},
            "remote_sub_dir": "sub",
            "n_total": 200,
            "orig_dims": None,
        }
        return plan, ctx

    def _run_union(self, comp_f0, comp_n, dropped):
        tmp = Path(tempfile.mkdtemp(prefix="_ff_union_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        seg = tmp / "segments"
        (seg / "en").mkdir(parents=True)
        final_audio = seg / "en" / "final.mp3"
        final_audio.write_bytes(b"")
        plan, ctx = self._make_ctx(tmp, comp_f0, comp_n)
        gen_calls = []

        def fake_run_remote_script(client, script, args, task_id, prefix):
            gen_calls.append(list(args))
            raise RuntimeError("offline: no generate")

        dropped_arg = ([0] if dropped else None)
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            mock.patch.object(vt, "_run_remote_script",
                              fake_run_remote_script),
            mock.patch.object(vt, "_lipsync_upload_tts_files",
                              lambda *a, **k: None),
            mock.patch.object(vt, "_assemble_union_video",
                              lambda *a, **k: None),
        ):
            gen, skip, fail = vt._lipsync_process_language_union(
                mock.Mock(), "tid", "dest", tmp / "video.mp4", seg,
                plan, ctx, "en", "en", tmp / "video_en.mp4",
                tmp / "video_en_lipsync.mp4", final_audio,
                target_wh=(854, 480), logo_png=None, logo_corner="auto",
                logo_hold=60.0, logo_fade=1.0, logo_rest=2.0, logo_pop=True,
                keep_server_files=False, use_gpu=False,
                fullscreen_dropped=dropped_arg)
        return gen, skip, fail, gen_calls, out.getvalue()

    def test_container_with_dropped_span_skipped_wholly(self):
        """容器 [0,99] 同含被剔窗 span0 与大脸窗 span1 → 整容器跳过，
        不发任何 generate 请求（大脸窗一并降级，可接受）。"""
        gen, skip, fail, gen_calls, out = self._run_union(0, 100, dropped=True)
        self.assertEqual((gen, skip, fail), (0, 1, 0))
        self.assertEqual(gen_calls, [])
        self.assertIn("含 1 个被全屏过滤剔除的驱动窗", out)
        self.assertIn("整容器跳过口型生成", out)

    def test_container_with_kept_span_only_proceeds(self):
        """容器 [50,149] 只含 kept 窗 span1 → 照常请求生成（此处以
        generate 调用捕获证明未被全屏过滤拦截）。"""
        gen, skip, fail, gen_calls, out = self._run_union(50, 100,
                                                          dropped=True)
        # 生成被 stub 拒 → 重试一次，共两次尝试，两次都指向同一容器生成
        self.assertEqual(len(gen_calls), 2)
        self.assertTrue(all("generate_container" in c for c in gen_calls))
        self.assertEqual((gen, skip, fail), (0, 0, 1))  # 生成被 stub 拒→失败兜底
        self.assertNotIn("整容器跳过口型生成", out)


class TestPreciseCoverageGate(unittest.TestCase):
    """精确路径成片级覆盖记录判据：mtime+分辨率+覆盖记录一致三条件齐全
    才跳过；覆盖变化（basic(有剔)→normal→basic 双向）一律重装并更新记录。"""

    SPANS = [
        {"index": 0, "stems": ["0.000"], "f0": 0, "f1": 99,
         "t0": 0.0, "t1": 4.0, "n_frames": 100},
        {"index": 1, "stems": ["1.000"], "f0": 100, "f1": 199,
         "t0": 4.0, "t1": 8.0, "n_frames": 100},
        {"index": 2, "stems": ["2.000"], "f0": 200, "f1": 299,
         "t0": 8.0, "t1": 12.0, "n_frames": 100},
    ]

    def _make_env(self):
        tmp = Path(tempfile.mkdtemp(prefix="_ff_gate_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        video = tmp / "video.mp4"
        video.write_bytes(b"")
        seg = tmp / "segments"
        (seg / "en").mkdir(parents=True)
        final_audio = seg / "en" / "final.mp3"
        final_audio.write_bytes(b"")
        plan = {"analysis": {"n_total_frames": 300}, "spans": self.SPANS}
        out_video = vt.build_translated_output_path(video, video, "en")
        lipsync_out = vt.build_lipsync_output_path(out_video)
        lipsync_out.write_bytes(b"")  # 旧成片在（新鲜度闸前提）
        # NTFS 同秒 mtime 浮点相等会让「严格新于」不成立：显式推后 10s
        future = time.time() + 10
        os.utime(lipsync_out, (future, future))
        return {"tmp": tmp, "video": video, "seg": seg,
                "final_audio": final_audio, "plan": plan,
                "lipsync_out": lipsync_out,
                "out_video": video.with_name("video_en.mp4")}

    def _run(self, env, spans, dropped, *, span_clip_fresh=True,
             gen_span_exc=None):
        """跑一轮 _lipsync_process_language；返回 (装配捕获, stdout)。"""
        assembled = []

        def fake_assemble(video_path, final_audio, span_clips, span_frames,
                          n_total, out_path, **k):
            assembled.append({"clips": list(span_clips),
                              "frames": [tuple(f) for f in span_frames]})
            return None

        stubs = [
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(lsu, "probe_video_stream",
                              lambda *a, **k: {"width": 854, "height": 480}),
            mock.patch.object(lsu, "assemble_lipsync_video", fake_assemble),
            mock.patch.object(vt, "_span_clip_fresh",
                              lambda *a, **k: span_clip_fresh),
            mock.patch.object(vt, "_span_slice_stale", lambda *a, **k: False),
        ]
        if gen_span_exc is not None:
            stubs.append(mock.patch.object(
                vt, "_lipsync_generate_span",
                mock.Mock(side_effect=gen_span_exc)))
            stubs.append(mock.patch.object(
                vt, "_lipsync_try_download", lambda *a, **k: True))
            stubs.append(mock.patch.object(
                vt, "_lipsync_cleanup_server_span", lambda *a, **k: None))
        with contextlib.ExitStack() as stack:
            out = stack.enter_context(stubs[0])
            for s in stubs[1:]:
                stack.enter_context(s)
            gen, skip, fail = vt._lipsync_process_language(
                mock.Mock(), "tid", "dest", env["video"], env["seg"],
                env["plan"], spans, "en", "en", env["out_video"],
                env["lipsync_out"], env["final_audio"],
                target_wh=(854, 480), logo_png=None, logo_corner="auto",
                logo_hold=60.0, logo_fade=1.0, logo_rest=2.0, logo_pop=True,
                keep_server_files=False, use_gpu=False,
                fullscreen_dropped=dropped)
        return assembled, out.getvalue(), (gen, skip, fail)

    def test_bidirectional_rerun_reassembles_on_change(self):
        """basic(有剔)→normal→basic→稳定态→旧版无记录：每次覆盖变化重装、
        稳定态跳过、记录缺失重装（原则 15 同源）。"""
        env = self._make_env()
        kept_basic = [self.SPANS[1], self.SPANS[2]]  # span0 被剔
        all_spans = list(self.SPANS)
        calls = []
        # 轮 1 basic（有剔）：旧版无记录成片 → 首次必重装，记录落 kept 域
        assembled, out, _ = self._run(env, kept_basic, [0])
        calls.append(len(assembled))
        self.assertEqual(assembled[0]["frames"], [(100, 199), (200, 299)])
        self.assertTrue(lsu.coverage_record_matches(
            env["lipsync_out"], [(100, 199), (200, 299)]))
        self.assertIn("全屏过滤使覆盖范围变化", out)
        # 轮 2 normal（不剔）：覆盖变化 → 重装，记录更新为 3 域
        assembled, out, _ = self._run(env, all_spans, None)
        calls.append(len(assembled))
        self.assertEqual(assembled[0]["frames"],
                         [(0, 99), (100, 199), (200, 299)])
        self.assertIn("成片覆盖记录缺失或不一致，重装", out)
        # 轮 3 basic（有剔）：反向切换 → 重装，记录更新回 2 域
        assembled, out, _ = self._run(env, kept_basic, [0])
        calls.append(len(assembled))
        self.assertEqual(assembled[0]["frames"], [(100, 199), (200, 299)])
        self.assertIn("全屏过滤使覆盖范围变化", out)
        # 轮 4 稳定态续跑：记录一致 → 跳过（装配未被调）
        assembled, out, _ = self._run(env, kept_basic, [0])
        calls.append(len(assembled))
        self.assertEqual(assembled, [])
        self.assertIn("装配产物已新于全部输入且分辨率一致", out)
        # 轮 5 旧版无记录（删 sidecar）：缺失 → 重装（dropped 非空走过滤措辞）
        lsu.assembly_coverage_path(env["lipsync_out"]).unlink()
        assembled, out, _ = self._run(env, kept_basic, [0])
        calls.append(len(assembled))
        self.assertEqual(calls, [1, 1, 1, 0, 1])
        self.assertIn("全屏过滤使覆盖范围变化", out)

    def test_empty_coverage_assembles_when_dropped(self):
        """空覆盖边界：过滤剔窗后全部驱动窗生成失败 → 照常装配（零覆盖
        件=全片原画面）并落空记录；与过滤无关的空覆盖维持跳过装配。"""
        env = self._make_env()
        # dropped=[1] 与传入 kept span（index 0）互斥（真实 4a 组合）
        assembled, out, counts = self._run(
            env, [self.SPANS[0]], [1], span_clip_fresh=False,
            gen_span_exc=RuntimeError("offline"))
        self.assertEqual(counts, (0, 0, 1))
        self.assertEqual(len(assembled), 1)
        self.assertEqual(assembled[0]["clips"], [])
        self.assertEqual(assembled[0]["frames"], [])
        self.assertTrue(lsu.coverage_record_matches(env["lipsync_out"], []))
        self.assertIn("全屏过滤后无可用口型片段，按纯原画面装配", out)
        # 对照：与过滤无关的空覆盖（dropped=None）→ 维持跳过装配
        env2 = self._make_env()
        assembled2, out2, counts2 = self._run(
            env2, [self.SPANS[0]], None, span_clip_fresh=False,
            gen_span_exc=RuntimeError("offline"))
        self.assertEqual(counts2, (0, 0, 1))
        self.assertEqual(assembled2, [])
        self.assertIn("跳过装配（保留旧产物/原画面）", out2)


class TestUnionCoverageGate(unittest.TestCase):
    """并集内层装配闸真实行为：覆盖记录一致才跳过；不匹配/缺失重装并
    更新记录；空覆盖（dropped 非空）照常装配。"""

    def _make_env(self):
        tmp = Path(tempfile.mkdtemp(prefix="_ff_ugate_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        video = tmp / "video.mp4"
        video.write_bytes(b"")
        seg = tmp / "segments"
        (seg / "en" / lsu.LIPSYNC_DIRNAME).mkdir(parents=True)
        (seg / "en" / "final.mp3").write_bytes(b"")
        plan = {
            "analysis": {"n_total_frames": 200},
            "spans": [
                {"index": 0, "f0": 0, "f1": 49, "n_frames": 50,
                 "stems": ["0.000"]},
                {"index": 1, "f0": 50, "f1": 99, "n_frames": 50,
                 "stems": ["1.000"]},
            ],
        }
        ctx = {
            "components": [{"index": 0, "f0": 0, "f1": 99, "n_frames": 100,
                            "span_indices": [0, 1]}],
            "containers": [Path("c_u0_hd.mp4")],
            "erased": {},
            "gen_input": {},
            "uploaded_extra": {},
            "remote_sub_dir": "sub",
            "n_total": 200,
            "orig_dims": None,
        }
        out_video = vt.build_translated_output_path(video, video, "en")
        lipsync_out = vt.build_lipsync_output_path(out_video)
        lipsync_out.write_bytes(b"")
        future = time.time() + 10
        os.utime(lipsync_out, (future, future))
        # 口型版容器（幂等复用前提）：存在 + 类别凭据；mtime 不推后——
        # 成片须严格新于全部 refs（含容器自身），推成同时刻会让「>」失败
        clip = subu.container_clip_path(seg, "en", out_video.stem, 0)
        clip.write_bytes(b"")
        sidecar = (seg / "en" / lsu.LIPSYNC_DIRNAME /
                   "union-inputs.json")
        sidecar.write_text(json.dumps({"0": "original"}), encoding="utf-8")
        return {"video": video, "seg": seg, "plan": plan, "ctx": ctx,
                "lipsync_out": lipsync_out, "clip": clip,
                "final_audio": seg / "en" / "final.mp3"}

    def _run_union(self, env, *, dropped=None, record=None,
                   gen_exc=RuntimeError("offline: no generate")):
        if record is not None:
            lsu.write_assembly_coverage(env["lipsync_out"], record)
        gen_calls = []

        def fake_run_remote_script(client, script, args, task_id, prefix):
            gen_calls.append(list(args))
            raise gen_exc

        assembled = []

        def fake_assemble(video_path, final_audio, clip_paths, clip_frames,
                          n_total, out_path, **k):
            assembled.append({"clips": list(clip_paths),
                              "frames": [tuple(f) for f in clip_frames]})
            return None

        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            mock.patch.object(lsu, "probe_video_stream",
                              lambda *a, **k: {"nb_frames": 100, "width": 854,
                                               "height": 480}),
            mock.patch.object(vt, "_assemble_union_video", fake_assemble),
            mock.patch.object(vt, "_run_remote_script",
                              fake_run_remote_script),
            mock.patch.object(vt, "_lipsync_upload_tts_files",
                              lambda *a, **k: None),
        ):
            counts = vt._lipsync_process_language_union(
                mock.Mock(), "tid", "dest", env["video"], env["seg"],
                env["plan"], env["ctx"], "en", "en",
                vt.build_translated_output_path(env["video"], env["video"],
                                                "en"),
                env["lipsync_out"], env["final_audio"],
                target_wh=(854, 480), logo_png=None, logo_corner="auto",
                logo_hold=60.0, logo_fade=1.0, logo_rest=2.0, logo_pop=True,
                keep_server_files=False, use_gpu=False,
                fullscreen_dropped=dropped)
        return assembled, out.getvalue(), counts, gen_calls

    def test_record_match_skips_assembly(self):
        """覆盖一致 + 记录匹配 + mtime/分辨率新鲜 → 内层闸跳过，装配未调。"""
        env = self._make_env()
        assembled, out, counts, gen_calls = self._run_union(
            env, record=[(0, 99)])
        self.assertEqual(counts, (0, 1, 0))
        self.assertEqual(assembled, [])
        self.assertEqual(gen_calls, [])  # 幂等复用，连生成都不进
        self.assertIn("并集装配产物已新于全部输入且分辨率一致", out)

    def test_record_mismatch_reassembles_and_updates(self):
        """覆盖记录与本次分量覆盖集不一致 → 重装并更新记录。"""
        env = self._make_env()
        assembled, out, counts, _ = self._run_union(
            env, record=[(0, 99), (100, 199)])
        self.assertEqual(counts, (0, 1, 0))
        self.assertEqual(len(assembled), 1)
        self.assertEqual(assembled[0]["frames"], [(0, 99)])
        self.assertTrue(lsu.coverage_record_matches(env["lipsync_out"],
                                                    [(0, 99)]))
        self.assertIn("并集成片覆盖记录缺失或不一致，重装", out)

    def test_empty_coverage_assembles_when_dropped(self):
        """dropped 非空且全部容器无可用口型产物 → 空覆盖照常装配（全片
        原画面）并落空记录；被剔窗容器整跳不发请求、kept 窗容器照常尝试
        生成（两容器拓扑）。"""
        env = self._make_env()
        # 双分量拓扑：comp0 只含被剔窗 span0（整跳）、comp1 只含 kept 窗
        # span1（生成被 stub 拒，无擦除兜底 → covered 空）
        env["ctx"]["components"] = [
            {"index": 0, "f0": 0, "f1": 49, "n_frames": 50,
             "span_indices": [0]},
            {"index": 1, "f0": 50, "f1": 99, "n_frames": 50,
             "span_indices": [1]},
        ]
        env["ctx"]["containers"] = [Path("c_u0_hd.mp4"), Path("c_u1_hd.mp4")]
        assembled, out, counts, gen_calls = self._run_union(
            env, dropped=[0])
        self.assertEqual(counts, (0, 1, 1))
        self.assertEqual(len(assembled), 1)
        self.assertEqual(assembled[0]["frames"], [])
        self.assertTrue(lsu.coverage_record_matches(env["lipsync_out"], []))
        self.assertIn("全屏过滤后无可用口型容器，按纯原画面装配", out)
        self.assertEqual(len(gen_calls), 2)  # kept 容器照常请求生成（重试环）
        self.assertTrue(all("generate_container" in c for c in gen_calls))


class TestUnionProductsReady(unittest.TestCase):
    """外层就绪闸覆盖记录判据：预期覆盖（字幕段∪当前驱动窗纯本地推导）
    与逐语言成片记录一致才判就绪；缺失/不一致/sub_plan 不可用 → 未就绪。"""

    SUB_PLAN = {
        "version": "plan-v1", "analyze_frame_count": 200, "analyze_fps": 25,
        "analyze_size": [854, 480],
        "segments": [{"segment_id": "s0", "start_frame": 1,
                      "end_frame": 100}],
    }
    # 全量预期覆盖 = 字幕段 [0,99] ∪ span0+span1（[150,179]+[180,199] 相邻
    # 合并为 [150,199]；段与窗间隔 50 帧 > τ=25 不合并）→ 两分量
    SPANS = [
        {"index": 0, "f0": 150, "f1": 179, "n_frames": 30},
        {"index": 1, "f0": 180, "f1": 199, "n_frames": 20},
    ]

    def _make_env(self, product_record):
        tmp = Path(tempfile.mkdtemp(prefix="_ff_uready_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        video = tmp / "video.mp4"
        video.write_bytes(b"")
        lang_dir = get_language_dir_name("en")  # 显示名目录（真实布局）
        seg = tmp / "segments"
        (seg / lang_dir / lsu.LIPSYNC_DIRNAME).mkdir(parents=True)
        (seg / lang_dir / "final.mp3").write_bytes(b"")
        (seg / "subtitle").mkdir()
        (seg / "subtitle" / "subtitle-plan.json").write_text(
            json.dumps(self.SUB_PLAN), encoding="utf-8")
        out_video = vt.build_translated_output_path(video, video, "en")
        out_video.write_bytes(b"")  # 翻译成片在（缺失 = 该语言本次不产出）
        product = vt.build_lipsync_output_path(out_video)
        product.write_bytes(b"")
        future = time.time() + 10
        os.utime(product, (future, future))
        # 并集模式标记（口型版容器族）
        (seg / lang_dir / lsu.LIPSYNC_DIRNAME / f"{out_video.stem}_u00.mp4"
         ).write_bytes(b"")
        plan = {"analysis": {"n_total_frames": 200}}
        if product_record is not None:
            lsu.write_assembly_coverage(product, product_record)
        return {"video": video, "seg": seg, "plan": plan}

    def _ready(self, env, spans=None):
        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(vt, "_union_erase_all_done", lambda *a: True),
            mock.patch.object(lsu, "probe_video_stream",
                              lambda *a, **k: {"nb_frames": 200, "width": 854,
                                               "height": 480}),
        ):
            return vt._union_products_ready(
                env["video"], env["seg"], env["plan"],
                spans if spans is not None else self.SPANS,
                ["en"], (854, 480), None)

    def test_matching_record_ready(self):
        """预期覆盖 [[0,99],[150,199]] 与记录一致 → 就绪。"""
        env = self._make_env([(0, 99), (150, 199)])
        self.assertTrue(self._ready(env))

    def test_mismatched_record_not_ready(self):
        """记录与预期覆盖不一致 → 未就绪。"""
        env = self._make_env([(0, 99), (150, 179)])
        self.assertFalse(self._ready(env))

    def test_missing_record_not_ready(self):
        """旧版无记录成片 → 未就绪（宁重算不错跳）。"""
        env = self._make_env(None)
        self.assertFalse(self._ready(env))

    def test_dropped_spans_change_expected_not_ready(self):
        """basic(有剔)：预期覆盖按 kept 驱动窗推导变化 → 旧记录不符。"""
        env = self._make_env([(0, 99), (150, 199)])
        kept = [self.SPANS[1]]  # span0 被剔：[180,199] 不并入 [150,199]
        self.assertFalse(self._ready(env, spans=kept))


class TestPlanInvalidationSidecar(unittest.TestCase):
    """计划失效重分析路径：成片覆盖记录 sidecar 与切片/片段一并删除
    （01/02 计划失效全删语义；glob 视频目录全语言存量记录）。"""

    def test_plan_reanalysis_deletes_coverage_sidecars(self):
        tmp = Path(tempfile.mkdtemp(prefix="_ff_pinv_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        video = tmp / "video.mp4"
        video.write_bytes(b"")
        seg = tmp / "segments"
        (seg / lsu.LIPSYNC_DIRNAME).mkdir(parents=True)
        # 预置旧切片（计划失效全删对象）与两语言历史覆盖记录（en 现役 +
        # fr 历史：glob 不限本次 target_codes）
        stale_slice = seg / lsu.LIPSYNC_DIRNAME / "video_span01_hd.mp4"
        stale_slice.write_bytes(b"")
        for lang in ("en", "fr"):
            sc = vt.build_lipsync_output_path(
                vt.build_translated_output_path(video, video, lang))
            lsu.assembly_coverage_path(sc).write_text(
                json.dumps({"covered": [[0, 99]]}), encoding="utf-8")
        # 压缩件预置（新于原片 → 免现场压缩，离线）
        compressed = tmp / "video_compressed.mp4"
        compressed.write_bytes(b"")
        future = time.time() + 10
        os.utime(compressed, (future, future))
        new_plan = {"plan_version": 6, "spans": [], "analysis": {}}

        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(lsu, "parse_asr_windows",
                              lambda *a, **k: ([{"stem": "x",
                                                 "duration_s": 1.0}], [])),
            mock.patch.object(vt, "build_compressed_upload_path",
                              lambda p: compressed),
            mock.patch.object(lsu, "load_plan", lambda *a, **k: (new_plan,
                                                                 None)),
            mock.patch.object(lsu, "load_plan_meta", lambda *a, **k: None),
            mock.patch.object(vt, "_run_remote_script", lambda *a, **k: None),
            mock.patch.object(lsu, "plan_staleness_reason",
                              lambda *a, **k: "压缩视频内容变更"),
            mock.patch.object(vt, "_atomic_download",
                              lambda *a, **k: None),
            mock.patch.object(vt, "_lipsync_try_download",
                              lambda *a, **k: True),
        ):
            plan, spans = vt._lipsync_prepare_plan(
                mock.Mock(), "tid", "dest", video, seg, use_gpu=False,
                force_reanalyze=False)
        self.assertEqual(spans, [])  # 新 plan 落盘并返回（失效重分析闭环）
        self.assertFalse(stale_slice.exists())  # 切片同删
        for lang in ("en", "fr"):
            sc = vt.build_lipsync_output_path(
                vt.build_translated_output_path(video, video, lang))
            self.assertFalse(lsu.assembly_coverage_path(sc).exists())
        self.assertTrue(lsu.plan_meta_path(seg).is_file())  # 删净才落 meta


if __name__ == "__main__":
    unittest.main(verbosity=2)
