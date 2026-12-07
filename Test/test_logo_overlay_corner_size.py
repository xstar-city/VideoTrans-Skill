#!/usr/bin/env python3
"""logo_overlay 选角默认位与尺寸上限离线测试（自包含可直跑，全离线不发请求）。

覆盖：CORNER_PRIORITY 常量与 MAX_WIDTH_RATIO / pick_corner_from_scores
无占用默认 tr / 对角全占回退优先级首位 tr / 视觉提示词默认 tr /
read_png_dimensions 头解析 / resolve_logo_height 宽度 25% 封顶
（横屏不封顶、竖屏封顶、封顶绝对上限压过 min_size、非 PNG 降级）。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_logo_overlay_corner_size.py
"""
from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from Common.video_utils.logo_overlay import (
    CORNER_PRIORITY,
    MAX_WIDTH_RATIO,
    pick_corner_from_scores,
    read_png_dimensions,
    resolve_logo_height,
)
from logo_vision_select import select_logo_corner

# 真实品牌资产（仓库内静态样本）：6156×1204
BRAND_PNG = Path(__file__).resolve().parent.parent / "assets" / "brand" / "videotrans_logo_white_shadow.png"


def _png_header_bytes(width: int, height: int) -> bytes:
    """构造仅含 PNG 签名 + IHDR 头的字节（read_png_dimensions 只读前 24 字节）。"""
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">II", width, height) + b"\x08\x06\x00\x00\x00")


class TestCornerDefaults(unittest.TestCase):
    """无占用默认位 tr 与回退优先级（2026-12-08 拍板）。"""

    def test_constants(self):
        self.assertEqual(CORNER_PRIORITY, ["tr", "br", "bl", "tl"])
        self.assertEqual(MAX_WIDTH_RATIO, 0.25)

    def test_no_occupied_returns_tr(self):
        """四角全空 → tr 品牌默认位。"""
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0068, "bl": 0.0047, "br": 0.0002, "tl": 0.0085}),
            "tr")
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0, "bl": 0.0, "br": 0.0, "tl": 0.0}),
            "tr")

    def test_diagonal_pair_falls_to_priority_head_tr(self):
        """tl 与 br 对角全占（对角规则无出口）→ 回退优先级首位空角 tr。"""
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0068, "bl": 0.0047, "br": 0.03, "tl": 0.02}),
            "tr")

    def test_tl_occupied_still_returns_diagonal_br(self):
        """对角优先机制不变：tl 占用 → 对角 br。"""
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0068, "bl": 0.0047, "br": 0.0002, "tl": 0.0386}),
            "br")


class TestPromptDefaultCorner(unittest.TestCase):
    """视觉选角提示词的无占用默认 tr（网关配置走显式参数注入，全离线）。"""

    _GATEWAY_ENV_KEYS = ("NEWAPI_BASE_URL", "NEWAPI_API_KEY")

    def setUp(self):
        self._saved = {k: os.environ.pop(k, None) for k in self._GATEWAY_ENV_KEYS}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)

    def test_prompt_default_tr(self):
        calls = []

        def poster(url, payload, headers, timeout_s):
            calls.append(payload)
            content = json.dumps({"corner": "tr", "reason": "右上留白"}, ensure_ascii=False)
            return {"choices": [{"message": {"content": content}}]}

        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test/v1", api_key="sk-test",
            post_json=poster,
            frames_provider=lambda p: ["ZmFrZQ=="] * 4,
            stat_scores={})
        self.assertIsNotNone(result)
        text = calls[0]["messages"][0]["content"][-1]["text"]
        self.assertIn("若四角均无占用默认 tr", text)
        self.assertNotIn("默认 br", text)


class TestResolveLogoHeight(unittest.TestCase):
    """宽度 25% 封顶（2026-12-08 拍板，全场景生效）。"""

    def _write_png(self, directory: Path, name: str, width: int, height: int) -> Path:
        path = directory / name
        path.write_bytes(_png_header_bytes(width, height))
        return path

    def test_read_png_dimensions_brand_asset(self):
        """真实品牌资产头解析：6156×1204。"""
        self.assertEqual(read_png_dimensions(BRAND_PNG), (6156, 1204))

    def test_landscape_not_capped(self):
        """1920×1080 横屏 + 2:1 logo：高 59px，折算宽 118 ≤ 480 不封顶。"""
        with tempfile.TemporaryDirectory() as td:
            png = self._write_png(Path(td), "logo.png", 200, 100)
            self.assertEqual(resolve_logo_height(png, 1920, 1080), 59)

    def test_portrait_capped_to_quarter_width(self):
        """720×1280 竖屏 + 6:1 logo：高 70px 折算宽 420 > 180 → 封顶到高 30px（宽 180）。"""
        with tempfile.TemporaryDirectory() as td:
            png = self._write_png(Path(td), "logo.png", 600, 100)
            self.assertEqual(resolve_logo_height(png, 720, 1280), 30)

    def test_cap_is_absolute_over_min_size(self):
        """320×180 小竖屏 + 8:1 logo：封顶值 10 < min_size 24，上限绝对生效。"""
        with tempfile.TemporaryDirectory() as td:
            png = self._write_png(Path(td), "logo.png", 800, 100)
            self.assertEqual(resolve_logo_height(png, 320, 180), 10)

    def test_non_png_degrades_to_uncapped(self):
        """非 PNG 文件：警告后返回未封顶高度，不抛异常。"""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "fake.png"
            path.write_bytes(b"not a png at all")
            buf = StringIO()
            with redirect_stdout(buf):
                height = resolve_logo_height(path, 1920, 1080)
            self.assertEqual(height, 59)
            self.assertIn("宽度上限封顶跳过", buf.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
