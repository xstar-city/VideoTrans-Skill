#!/usr/bin/env python3
"""lipsync 交付分辨率离线测试（自包含可直跑，全离线不跑 ffmpeg、不发网络请求）。

覆盖：resolve_lipsync_dims 缩放/边界/奇数对齐；cut_hd_slice 的
scale_wh 注入；build_concat_filter 仅 base 片链缩放；assemble_lipsync_video
的 target_wh 尺寸与验收期望；_validate_assembled 分辨率不符文案。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_lipsync_resolution.py
"""
from __future__ import annotations

import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lipsync_units as lsu


class TestResolveLipsyncDims(unittest.TestCase):
    """resolve_lipsync_dims：长边 ≤1920、偶数对齐、不放大。"""

    def test_4k_landscape(self):
        self.assertEqual(lsu.resolve_lipsync_dims(3840, 2160), (1920, 1080))

    def test_4k_portrait(self):
        self.assertEqual(lsu.resolve_lipsync_dims(2160, 3840), (1080, 1920))

    def test_4096x3072(self):
        self.assertEqual(lsu.resolve_lipsync_dims(4096, 3072), (1920, 1440))

    def test_ultrawide(self):
        self.assertEqual(lsu.resolve_lipsync_dims(2560, 1080), (1920, 810))

    def test_1080p_unchanged(self):
        self.assertEqual(lsu.resolve_lipsync_dims(1920, 1080), (1920, 1080))

    def test_small_no_upscale(self):
        self.assertEqual(lsu.resolve_lipsync_dims(1280, 720), (1280, 720))

    def test_odd_source_even_aligned(self):
        self.assertEqual(lsu.resolve_lipsync_dims(3839, 2159), (1920, 1078))

    def test_exact_boundary_unchanged(self):
        self.assertEqual(lsu.resolve_lipsync_dims(1920, 800), (1920, 800))
        self.assertEqual(lsu.resolve_lipsync_dims(1080, 1920), (1080, 1920))

    def test_max_long_edge_constant(self):
        self.assertEqual(lsu.LIPSYNC_MAX_LONG_EDGE, 1920)


class TestCutHdSlice(unittest.TestCase):
    """cut_hd_slice：scale_wh 注入 -vf，帧数钉死 / -an 不变。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _capture(self, scale_wh):
        calls = []
        with mock.patch.object(lsu, "_run_ffmpeg",
                               lambda args: calls.append(list(args))), \
             mock.patch.object(lsu, "count_video_frames", lambda p: 92):
            lsu.cut_hd_slice(self.dir / "orig.mp4", 1.5, 92,
                             self.dir / "dst.mp4", scale_wh=scale_wh)
        return calls[-1]

    def test_no_scale_by_default(self):
        args = self._capture(None)
        vf = args[args.index("-vf") + 1]
        self.assertEqual(vf, "fps=25")
        self.assertNotIn("scale", " ".join(args))
        self.assertEqual(args[args.index("-frames:v") + 1], "92")
        self.assertIn("-an", args)

    def test_scale_injected(self):
        args = self._capture((1920, 1080))
        vf = args[args.index("-vf") + 1]
        self.assertEqual(vf, "fps=25,scale=1920:1080:flags=lanczos")
        self.assertEqual(args[args.index("-frames:v") + 1], "92")
        self.assertIn("-an", args)


class TestBuildConcatFilter(unittest.TestCase):
    """build_concat_filter：base_scale_wh 只进 base 片链，clip 片无 scale。"""

    def test_base_scaled_clip_not(self):
        pieces = [
            {"kind": "base", "f0": 0, "f1": 4},
            {"kind": "clip", "f0": 5, "f1": 9},
            {"kind": "base", "f0": 10, "f1": 24},
        ]
        flt = lsu.build_concat_filter(pieces, base_scale_wh=(1920, 1080))
        self.assertEqual(flt.count("scale=1920:1080:flags=lanczos"), 2)
        # base 链整串：钉死 scale 位于 setpts=PTS-STARTPTS 之后、format 之前
        base_part = flt.split(";")[0]
        self.assertEqual(
            base_part,
            "[0:v]fps=25,trim=start_frame=0:end_frame=5,"
            "setpts=PTS-STARTPTS,scale=1920:1080:flags=lanczos,"
            "format=yuv420p[pc0]")
        clip_part = flt.split(";")[1]
        self.assertEqual(clip_part,
                         "[1:v]setpts=PTS-STARTPTS,format=yuv420p[pc1]")

    def test_none_no_scale(self):
        pieces = [{"kind": "base", "f0": 0, "f1": 9}]
        flt = lsu.build_concat_filter(pieces)
        self.assertNotIn("scale=", flt)


class TestAssembleResolution(unittest.TestCase):
    """assemble_lipsync_video：target_wh 决定 base 缩放 / logo 尺寸 / 验收期望。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.orig = self.dir / "orig.mp4"
        self.orig.write_bytes(b"x")
        self.final = self.dir / "final.mp3"
        self.final.write_bytes(b"x")
        self.clip = self.dir / "clip.mp4"
        self.clip.write_bytes(b"x")
        self.out = self.dir / "out.mp4"

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, orig_dims, target_wh, logo_png=None):
        ff_calls = []
        val_calls = []

        def fake_ffmpeg(args):
            ff_calls.append(list(args))
            Path(args[-1]).write_bytes(b"x")  # 伪产物，供原子替换
            if "-filter_complex_script" in args:  # 滤镜串在装配后即删，趁在抓取
                filter_script = Path(args[args.index("-filter_complex_script") + 1])
                ff_calls[-1].append("__script__" + filter_script.read_text(encoding="utf-8"))

        def fake_validate(path, n, w, h, dur):
            val_calls.append((n, w, h, dur))
            return None

        with mock.patch.object(lsu, "_run_ffmpeg", fake_ffmpeg), \
                mock.patch.object(lsu, "_probe_dimensions",
                                  lambda p: orig_dims), \
                mock.patch.object(lsu, "get_video_duration", lambda p: 10.0), \
                mock.patch.object(lsu, "_validate_assembled", fake_validate):
            reason = lsu.assemble_lipsync_video(
                self.orig, self.final, [self.clip], [(5, 9)], 25, self.out,
                logo_png=logo_png, logo_corner="br", use_gpu=False,
                target_wh=target_wh)
        return reason, ff_calls, val_calls

    @staticmethod
    def _filter(ff_calls):
        args = ff_calls[-1]
        for a in args:
            if isinstance(a, str) and a.startswith("__script__"):
                return a[len("__script__"):]
        return args[args.index("-filter_complex") + 1]

    def test_scaled_with_logo(self):
        logo = self.dir / "logo.png"
        logo.write_bytes(b"x")
        reason, ff_calls, val_calls = self._run(
            (3840, 2160), (1920, 1080), logo)
        self.assertIsNone(reason)
        flt = self._filter(ff_calls)
        self.assertIn("scale=1920:1080:flags=lanczos", flt)
        self.assertIn("scale=-2:59", flt)  # logo_h = round(1080*0.055)
        self.assertIn(lsu.get_video_corner_xy("br", 1920, 1080), flt)
        self.assertEqual(val_calls[-1], (25, 1920, 1080, 10.0))

    def test_portrait_logo_capped_to_quarter_width(self):
        """竖屏 720×1280：宽度上限生效——logo 高 70px 折算宽超 180 → 封顶到高 35px（品牌图 6156×1204）。"""
        logo = self.dir / "logo.png"
        logo.write_bytes(
            b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">II", 6156, 1204) + b"\x08\x06\x00\x00\x00")
        reason, ff_calls, val_calls = self._run((720, 1280), None, logo)
        self.assertIsNone(reason)
        flt = self._filter(ff_calls)
        self.assertIn("scale=-2:35", flt)  # cap_h = int(720*0.25*1204/6156) = 35

    def test_no_scale_when_equal(self):
        reason, ff_calls, val_calls = self._run((1280, 720), (1280, 720))
        self.assertIsNone(reason)
        flt = self._filter(ff_calls)
        self.assertNotIn("scale=", flt)
        self.assertEqual(val_calls[-1], (25, 1280, 720, 10.0))

    def test_none_keeps_original_4k(self):
        reason, ff_calls, val_calls = self._run((3840, 2160), None)
        self.assertIsNone(reason)
        flt = self._filter(ff_calls)
        self.assertNotIn("scale=", flt)
        self.assertEqual(val_calls[-1], (25, 3840, 2160, 10.0))

    def test_validate_dimension_message(self):
        with mock.patch.object(
                lsu, "probe_video_stream",
                lambda p: {"width": 1280, "height": 720, "fps": 25.0,
                           "nb_frames": 25, "duration_s": 10.0}), \
                mock.patch.object(lsu, "probe_has_audio", lambda p: True):
            reason = lsu._validate_assembled(self.out, 25, 1920, 1080, 10.0)
        self.assertIsNotNone(reason)
        self.assertIn("交付分辨率", reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
