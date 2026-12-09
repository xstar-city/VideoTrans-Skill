#!/usr/bin/env python3
"""--burn-logo-image 入口开关离线测试（自包含可直跑，全离线不跑 ffmpeg、不发网络请求）。

目的：钉死「三个翻译入口（video_translate.py / video_translate_basic.py /
batch_video_translate.py）都暴露 --burn-logo-image 并原样透传给
process_video_pipeline；管线入口对自定义水印图做存在性校验」。

覆盖：
- --help 面：捕获三个入口的 ArgumentParser，断言均暴露 --burn-logo-image，
  default 为 None。
- 透传面：跑入口 main()（打桩 resolve_server / process_video_pipeline 等副作用），
  断言带 --burn-logo-image 时 kwargs['burn_logo_image'] 为对应 Path，默认不传时为 None。
- 校验面：直接调 process_video_pipeline（空视频列表 + 不存在的图），断言抛
  ValueError 且消息含 --burn-logo-image（校验在函数最前面，不触网）。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_burn_logo_image_flags.py
"""
from __future__ import annotations

import argparse
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CLIENT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CLIENT_ROOT))

import batch_video_translate
import video_translate
import video_translate_basic

ENTRYPOINTS = (
    "video_translate.py",
    "video_translate_basic.py",
    "batch_video_translate.py",
)
MODULES = {
    "video_translate.py": video_translate,
    "video_translate_basic.py": video_translate_basic,
    "batch_video_translate.py": batch_video_translate,
}
FLAG = "--burn-logo-image"


class _ParserCaptured(Exception):
    """parse_args 被替换后抛出，携带尚未解析的 ArgumentParser。"""

    def __init__(self, parser: argparse.ArgumentParser):
        super().__init__("ArgumentParser captured")
        self.parser = parser


def _capture_parser(module) -> argparse.ArgumentParser:
    """跑 module.main() 到 parse_args() 那一刻，截获并返回其 ArgumentParser。"""
    def _capture(self, *args, **kwargs):
        raise _ParserCaptured(self)

    with mock.patch.object(argparse.ArgumentParser, "parse_args", _capture):
        try:
            module.main()
        except _ParserCaptured as exc:
            return exc.parser
    raise AssertionError(f"{module.__name__}.main() 未在 parse_args 处停下")


def _options(parser: argparse.ArgumentParser) -> dict:
    """{option_string: action}：遍历 parser._actions 收集全部选项串。"""
    opts = {}
    for action in parser._actions:
        for option in action.option_strings:
            opts[option] = action
    return opts


class TestFlagSurface(unittest.TestCase):
    """--help 面：三个入口均暴露 --burn-logo-image 且 default 为 None。"""

    @classmethod
    def setUpClass(cls):
        cls.parsers = {
            entry: _capture_parser(MODULES[entry]) for entry in ENTRYPOINTS}

    def test_three_entries_expose_burn_logo_image(self):
        for entry in ENTRYPOINTS:
            with self.subTest(entry=entry):
                opts = _options(self.parsers[entry])
                self.assertIn(
                    FLAG, opts,
                    f"{entry} 缺少开关 {FLAG}（现有：{sorted(opts)}）")
                self.assertIsNone(
                    opts[FLAG].default,
                    f"{entry} 的 {FLAG} default 应为 None")
                self.assertIn(
                    "品牌水印logo说明.md", opts[FLAG].help or "",
                    f"{entry} 的 {FLAG} 说明应指向 品牌水印logo说明.md")
                self.assertIn(
                    "仅 --burn-logo 开启时生效", opts[FLAG].help or "",
                    f"{entry} 的 {FLAG} 说明应标注仅在 --burn-logo 开启时生效")


class TestLogoPngSelection(unittest.TestCase):
    """选图分支：process_video_pipeline 的 logo_png 取图优先级。

    以空视频列表跑 process_video_pipeline（Step 1~3 无合成副作用），Step 4
    调用被替身捕获，从传入 kwargs 读回 logo_png；打桩 detect_gpu_available
    避免探测环境。
    """

    def _capture(self, **kwargs) -> dict:
        captured = {}

        def fake_step(*args, **call_kwargs):
            captured.update(call_kwargs)

        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(
                video_translate, "detect_gpu_available", lambda: False),
            mock.patch.object(
                video_translate, "_run_lipsync_parallel", fake_step),
        ):
            video_translate.process_video_pipeline(
                [], ["en"], "http://mock", lipsync=True, **kwargs)
        return captured

    def test_logo_png_selection_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "my_logo.png"
            custom.write_bytes(b"png")
            # 分支 1：burn_logo 开 + 传自定义图 -> logo_png 等于该图
            kwargs = self._capture(burn_logo_image=custom)
            self.assertIsInstance(kwargs.get("logo_png"), Path)
            self.assertEqual(kwargs.get("logo_png"), custom)
        # 分支 2：burn_logo 开 + 不传图 -> 品牌默认图
        kwargs = self._capture()
        self.assertEqual(
            kwargs.get("logo_png"), video_translate.BRAND_LOGO_PATH)
        # 分支 3：--no-burn-logo + 传了图 -> 忽略自定义图，logo_png 为 None
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "my_logo.png"
            custom.write_bytes(b"png")
            kwargs = self._capture(burn_logo=False, burn_logo_image=custom)
            self.assertIn("logo_png", kwargs)
            self.assertIsNone(kwargs.get("logo_png"))


class TestFlagPassthrough(unittest.TestCase):
    """透传面：三个入口把 --burn-logo-image 原样透传给 process_video_pipeline。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.video_dir = self.root / "1"
        self.video_dir.mkdir()
        self.video = self.video_dir / "1.mp4"
        self.video.write_bytes(b"x")
        self.logo = self.root / "my_logo.png"
        self.logo.write_bytes(b"png")

    def tearDown(self):
        self._tmp.cleanup()

    def _invoke(self, entry: str, extra_flags: list[str]) -> dict:
        """跑某个入口的 main()，返回记录的 process_video_pipeline kwargs。"""
        calls = []

        def fake_pipeline(*args, **kwargs):
            calls.append(kwargs)

        flags = list(extra_flags)
        with contextlib.redirect_stdout(io.StringIO()):
            if entry == "video_translate.py":
                argv = ["video_translate.py", str(self.video)] + flags
                with mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(
                            video_translate, "resolve_server",
                            lambda local=False: "http://mock"), \
                        mock.patch.object(
                            video_translate, "process_video_pipeline",
                            fake_pipeline):
                    video_translate.main()
            elif entry == "video_translate_basic.py":
                argv = ["video_translate_basic.py", str(self.video)] + flags
                with mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(
                            video_translate_basic, "resolve_server",
                            lambda local=False: "http://mock"), \
                        mock.patch.object(
                            video_translate_basic, "process_video_pipeline",
                            fake_pipeline):
                    video_translate_basic.main()
            elif entry == "batch_video_translate.py":
                argv = ["batch_video_translate.py", str(self.root)] + flags
                with mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(
                            batch_video_translate, "resolve_server",
                            lambda local=False: "http://mock"), \
                        mock.patch.object(
                            batch_video_translate, "get_video_duration",
                            lambda p: 10.0), \
                        mock.patch.object(
                            video_translate, "process_video_pipeline",
                            fake_pipeline):
                    batch_video_translate.main()
            else:
                raise AssertionError(f"未知入口: {entry}")

        self.assertEqual(
            len(calls), 1, f"{entry} 应恰好调用一次 process_video_pipeline")
        return calls[-1]

    def test_flag_forwarded_when_passed(self):
        for entry in ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(entry, [FLAG, str(self.logo)])
                forwarded = kwargs.get("burn_logo_image")
                self.assertIsInstance(forwarded, Path)
                self.assertEqual(forwarded, self.logo)

    def test_forwarded_none_by_default(self):
        for entry in ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(entry, [])
                self.assertIn("burn_logo_image", kwargs)
                self.assertIsNone(kwargs.get("burn_logo_image"))


class TestPipelineValidation(unittest.TestCase):
    """校验面：process_video_pipeline 对不存在的自定义水印图直接报错。"""

    def test_pipeline_rejects_missing_image(self):
        missing = Path("___no_such_logo___.png")
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError) as ctx:
                video_translate.process_video_pipeline(
                    [], ["en"], "http://mock", burn_logo_image=missing)
        self.assertIn(FLAG, str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)