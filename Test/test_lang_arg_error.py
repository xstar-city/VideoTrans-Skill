#!/usr/bin/env python3
"""语种参数报错单行化离线测试（自包含可直跑，全离线不跑 ffmpeg、不发网络请求）。

目的：钉死「--source/--target 传错值或漏传时，三个入口（video_translate.py /
video_voice_replace.py / batch_video_translate.py）只打一行可读提示，不再把
几百个语种 choices 全打进报错；退出码仍为 2；--help 仍列全表」。

覆盖：
- 漏传 --source：stderr 恰一行、含「缺少 --source」、不含 usage / choose from。
- 无效 --source 值 'xx'：stderr 恰一行、含「无效的 --source 值: 'xx'」。
- 无效 --target 值 'xx'（有 --target 的两个入口）：stderr 恰一行、含
  「无效的 --target 值: 'xx'」。
- --help 面：三入口 --help 退出码 0，源/目标语种码仍完整列出。
- 其余报错面：非语言参数错误仍走 argparse 默认报错（带 usage），行为不变。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_lang_arg_error.py
"""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path

CLIENT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CLIENT_ROOT))

import batch_video_translate
import video_translate
import video_voice_replace
from Common.asr_languages import ALL_ASR_LANGUAGE_CODES
from Common.tts_languages import ALL_TTS_LANGUAGE_CODES

# 入口 -> (模块, 满足位置参数的基线 argv)
ENTRIES = {
    "video_translate.py": (video_translate, ["video.mp4"]),
    "video_voice_replace.py": (video_voice_replace, ["video.mp4", "--ref", "ref.wav"]),
    "batch_video_translate.py": (batch_video_translate, ["some_dir"]),
}
TARGET_ENTRIES = ("video_translate.py", "batch_video_translate.py")


def _run_parse(module, argv: list[str]) -> tuple[int, str]:
    """用模块的 build_arg_parser() 解析 argv，返回 (SystemExit.code, stderr)。"""
    parser = module.build_arg_parser()
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        try:
            parser.parse_args(argv)
        except SystemExit as exc:
            return exc.code, stderr.getvalue()
    raise AssertionError("parse_args 未抛 SystemExit")


class TestLangArgError(unittest.TestCase):
    """三个入口的语种参数报错均为单行提示且退出码为 2。"""

    def test_missing_source_single_line(self):
        for entry, (module, base) in ENTRIES.items():
            with self.subTest(entry=entry):
                code, err = _run_parse(module, base)
                self.assertEqual(code, 2)
                lines = err.splitlines()
                self.assertEqual(lines, ["缺少 --source（源语言代码，必填，例如 zh/en），完整列表见 --help"])
                self.assertNotIn("usage:", err)
                self.assertNotIn("choose from", err)

    def test_invalid_source_value_single_line(self):
        for entry, (module, base) in ENTRIES.items():
            with self.subTest(entry=entry):
                code, err = _run_parse(module, base + ["--source", "xx"])
                self.assertEqual(code, 2)
                lines = err.splitlines()
                self.assertEqual(lines, ["无效的 --source 值: 'xx'（源语言代码，例如 zh/en），完整列表见 --help"])
                self.assertNotIn("usage:", err)
                self.assertNotIn("choose from", err)
                self.assertNotIn("'zh'", err)

    def test_invalid_target_value_single_line(self):
        for entry in TARGET_ENTRIES:
            module, base = ENTRIES[entry]
            with self.subTest(entry=entry):
                code, err = _run_parse(
                    module, base + ["--source", "zh", "--target", "xx"])
                self.assertEqual(code, 2)
                lines = err.splitlines()
                self.assertEqual(lines, ["无效的 --target 值: 'xx'（目标语言代码，例如 zh/en），完整列表见 --help"])
                self.assertNotIn("usage:", err)
                self.assertNotIn("choose from", err)

    def test_help_keeps_full_choices(self):
        for entry, (module, _base) in ENTRIES.items():
            with self.subTest(entry=entry):
                parser = module.build_arg_parser()
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args(["--help"])
                self.assertEqual(ctx.exception.code, 0)
                help_text = stdout.getvalue()
                for code in ALL_ASR_LANGUAGE_CODES:
                    self.assertIn(code, help_text)
                if entry in TARGET_ENTRIES:
                    for code in ALL_TTS_LANGUAGE_CODES:
                        self.assertIn(code, help_text)

    def test_other_error_unchanged(self):
        """非语言参数错误仍走 argparse 默认报错（带 usage，退出码 2）。"""
        for entry, (module, base) in ENTRIES.items():
            with self.subTest(entry=entry):
                code, err = _run_parse(module, base + ["--denoise", "bogus"])
                self.assertEqual(code, 2)
                self.assertIn("usage:", err)
                self.assertIn("invalid choice", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
