#!/usr/bin/env python3
"""lipsync 入口开关对称性离线测试（自包含可直跑，全离线不跑 ffmpeg、不发网络请求）。

目的：钉死「所有管线入口都走分轨接口，三个口型开关齐全、说明逐字一致且全部
透传」，防止以后新增入口或改动入口时漏掉开关或把说明改岔。

覆盖：
- --help 面：捕获三个管线入口（video_translate.py / batch_video_translate.py /
  video_translate_basic.py）的 ArgumentParser，断言它们均暴露 --lipsync、
  --lipsync-clear-cache、--lipsync-reanalyze（--lipsync-clear-cache / --lipsync-reanalyze
  均为 store_true；--lipsync 三入口均为 store_true 默认关，help 逐字相同），
  且不再暴露
  --lipsync-full-rerun / --lipsync-full-res；--lipsync 的说明均含 1920、
  压缩视频与本地装配等分轨两阶段表述、不含「直传」字样、不含
  --lipsync-full-res；--lipsync-clear-cache / --lipsync-reanalyze 说明三入口逐字相同；
  --lipsync 说明三入口逐字一致。
  另跑三入口 --help 子进程冒烟，退出码必须为 0。
- 透传面：三个入口把 --lipsync / --lipsync-clear-cache / --lipsync-reanalyze
  原样透传给 process_video_pipeline 的 kwargs（带/不带开关两种情形）；kwargs
  中不存在 lipsync_full_rerun / lipsync_full_res。
- Step 4 组装面：process_video_pipeline 以空视频列表离线跑，断言
  --lipsync-reanalyze / --lipsync-clear-cache 进入 _run_lipsync_parallel 的 kwargs。
- 上传路径面：_need_compressed_upload 真值表——-v / --lipsync /
  --subtitle-mode 任一非 None（含 recognize）即压缩上传。
- 字幕模式开关面：三管线入口暴露 --subtitle-mode
  （choices replace/erase-replace/recognize、默认 None——未指定即不做字幕
  处理；无 --replace-sub / -r / --no-replace-sub），说明三入口逐字一致，
  并原样透传 subtitle_mode（默认 None / 三模式指定情形）。
- 字幕模式判定面：_sub_mode_active / _sub_mode_replaces / _sub_mode_erases
  三谓词真值表。
- 云端 runner 对称面：口型专用 runner（内部工具/cloud_lipsync_runner.py）
  不进翻译主流程，不新增 --subtitle-mode、不向 _run_lipsync_stage 传
  subtitle_mode（保持纯口型路径）。
- 命名面：口型成片后缀恒 `.mp4`（非 mp4 源不沿用源后缀）；字幕替换成片
  后缀恒 `_sub.mp4`。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_lipsync_entry_flags.py
"""
from __future__ import annotations

import argparse
import contextlib
import io
import os
import subprocess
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

OLD_FLAGS = ("--lipsync-full-rerun", "--lipsync-full-res")


class _ParserCaptured(Exception):
    """parse_args 被替换后抛出，携带尚未解析的 ArgumentParser。"""

    def __init__(self, parser: argparse.ArgumentParser):
        super().__init__("ArgumentParser captured")
        self.parser = parser


def _capture_parser(module) -> argparse.ArgumentParser:
    """跑 module.main() 到 parse_args() 那一刻，截获并返回其 ArgumentParser。

    三个入口的 main() 均为「建 parser → add_argument… → parse_args()」，
    parse_args() 之前无网络/文件副作用，因此替换 parse_args 后中途抛出即可。
    """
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


class TestHelpSurface(unittest.TestCase):
    """--help 面：捕获各入口 ArgumentParser，校验开关齐全、store_true 与文案一致。"""

    ENTRYPOINTS = (
        "video_translate.py",
        "batch_video_translate.py",
        "video_translate_basic.py",
    )

    MODULES = {
        "video_translate.py": video_translate,
        "batch_video_translate.py": batch_video_translate,
        "video_translate_basic.py": video_translate_basic,
    }

    @classmethod
    def setUpClass(cls):
        # 每个入口的 parser 只需构建一次，多条用例复用
        cls.parsers = {
            entry: _capture_parser(cls.MODULES[entry])
            for entry in cls.ENTRYPOINTS}

    def test_pipeline_entrypoints_expose_all_flags(self):
        for entry in self.ENTRYPOINTS:
            with self.subTest(entry=entry):
                opts = _options(self.parsers[entry])
                for flag in ("--lipsync-clear-cache", "--lipsync-reanalyze"):
                    # 不用 assertIn(opts)：失败信息会把整个选项字典连语种码全打出来
                    self.assertTrue(flag in opts,
                                    f"{entry} 缺少口型开关 {flag}"
                                    f"（现有：{sorted(opts)}）")
                    self.assertIsInstance(
                        opts[flag], argparse._StoreTrueAction)
                self.assertTrue("--lipsync" in opts,
                                f"{entry} 缺少口型开关 --lipsync"
                                f"（现有：{sorted(opts)}）")
                for flag in OLD_FLAGS:
                    self.assertNotIn(flag, opts, f"{entry} 不应再暴露旧开关 {flag}")

    def test_lipsync_action_and_default_per_entry(self):
        """--lipsync 动作与默认：三入口统一 store_true 默认关。"""
        for entry in self.ENTRYPOINTS:
            with self.subTest(entry=entry):
                opts = _options(self.parsers[entry])
                action = opts["--lipsync"]
                self.assertIsInstance(action, argparse._StoreTrueAction)
                self.assertIs(action.default, False)
                self.assertNotIn("--no-lipsync", opts)

    def test_lipsync_help_identical(self):
        """三入口 --lipsync 的说明逐字相同且非空。"""
        helps = []
        for entry in self.ENTRYPOINTS:
            action = _options(self.parsers[entry])["--lipsync"]
            self.assertTrue(action.help)
            helps.append(action.help)
        self.assertEqual(len(set(helps)), 1, helps)

    def test_basic_lipsync_help_mentions_default_off(self):
        """basic --lipsync 说明在逐字一致的基础上如实反映默认关。"""
        help_text = _options(self.parsers["video_translate_basic.py"])["--lipsync"].help
        self.assertTrue(help_text)
        self.assertIn("默认关闭", help_text)
        self.assertNotIn("--no-lipsync", help_text)

    def test_lipsync_clear_cache_help_identical(self):
        """三管线入口 --lipsync-clear-cache 的说明逐字相同且非空。"""
        helps = []
        for entry in self.ENTRYPOINTS:
            action = _options(self.parsers[entry])["--lipsync-clear-cache"]
            self.assertTrue(action.help)
            helps.append(action.help)
        self.assertEqual(len(set(helps)), 1, helps)

    def test_lipsync_reanalyze_help_identical(self):
        """三管线入口 --lipsync-reanalyze 的说明逐字相同且非空。"""
        helps = []
        for entry in self.ENTRYPOINTS:
            action = _options(self.parsers[entry])["--lipsync-reanalyze"]
            self.assertTrue(action.help)
            helps.append(action.help)
        self.assertEqual(len(set(helps)), 1, helps)

    def test_entrypoints_expose_reanalyze(self):
        """全部入口暴露 --lipsync-reanalyze（所有入口都走分轨两阶段）。"""
        for entry in self.ENTRYPOINTS:
            with self.subTest(entry=entry):
                opts = _options(self.parsers[entry])
                self.assertTrue(
                    "--lipsync-reanalyze" in opts,
                    f"{entry} 缺少口型开关 --lipsync-reanalyze"
                    f"（现有：{sorted(opts)}）")
                self.assertIsInstance(
                    opts["--lipsync-reanalyze"], argparse._StoreTrueAction)

    def test_lipsync_help_mentions_1920_and_no_full_res(self):
        """--lipsync 的说明含 1920 且不再提 --lipsync-full-res。"""
        for entry in self.ENTRYPOINTS:
            with self.subTest(entry=entry):
                help_text = _options(self.parsers[entry])["--lipsync"].help
                self.assertIn("1920", help_text)
                self.assertNotIn("--lipsync-full-res", help_text)

    def test_lipsync_help_mentions_split_route(self):
        """--lipsync 的说明标明分轨两阶段，且不再出现直传字样。"""
        for entry in self.ENTRYPOINTS:
            with self.subTest(entry=entry):
                help_text = _options(self.parsers[entry])["--lipsync"].help
                self.assertIn("压缩视频", help_text)
                self.assertIn("本地装配", help_text)
                self.assertNotIn("直传", help_text)

    def test_lipsync_help_mentions_compress_short_side(self):
        """--lipsync 的说明如实区分 Basic 单人入口 256 与其余入口 480（25fps）。"""
        for entry in self.ENTRYPOINTS:
            with self.subTest(entry=entry):
                help_text = _options(self.parsers[entry])["--lipsync"].help
                self.assertIn("256", help_text)
                self.assertIn("480", help_text)
                self.assertIn("25fps", help_text)

    def test_lipsync_face_ratio_flag_exposed_and_help_identical(self):
        """--lipsync-face-ratio 三入口齐全：float、默认 0.12、说明逐字相同。"""
        helps = []
        for entry in self.ENTRYPOINTS:
            with self.subTest(entry=entry):
                opts = _options(self.parsers[entry])
                self.assertTrue(
                    "--lipsync-face-ratio" in opts,
                    f"{entry} 缺少口型开关 --lipsync-face-ratio"
                    f"（现有：{sorted(opts)}）")
                action = opts["--lipsync-face-ratio"]
                self.assertIs(action.type, float)
                self.assertEqual(action.default, 0.12)
                self.assertTrue(action.help)
                helps.append(action.help)
        self.assertEqual(len(set(helps)), 1, helps)

    def test_subtitle_mode_flag_exposed_with_choices(self):
        """三入口暴露 --subtitle-mode（choices 单选、默认 None），旧参数已移除。"""
        for entry in self.ENTRYPOINTS:
            with self.subTest(entry=entry):
                opts = _options(self.parsers[entry])
                self.assertIn("--subtitle-mode", opts,
                              f"{entry} 缺少 --subtitle-mode")
                action = opts["--subtitle-mode"]
                self.assertIsInstance(action, argparse._StoreAction)
                self.assertEqual(
                    list(action.choices),
                    ["replace", "erase-replace", "recognize"])
                self.assertIsNone(action.default)
                for legacy in ("--replace-sub", "-r", "--no-replace-sub"):
                    self.assertNotIn(
                        legacy, opts,
                        f"{entry} 不应再暴露已退役参数 {legacy}")

    def test_subtitle_mode_help_identical(self):
        """三入口 --subtitle-mode 的说明逐字相同、非空，且含三语义与默认不进。"""
        helps = []
        for entry in self.ENTRYPOINTS:
            action = _options(self.parsers[entry])["--subtitle-mode"]
            self.assertTrue(action.help)
            helps.append(action.help)
        self.assertEqual(len(set(helps)), 1, helps)
        for token in ("replace", "erase-replace", "recognize",
                      "贴字", "擦除", "默认不启用"):
            self.assertIn(token, helps[0])

    def test_entry_help_exits_zero(self):
        """三入口 --help 子进程冒烟：退出码必须为 0。"""
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        scripts = list(self.ENTRYPOINTS)
        for script_rel in scripts:
            with self.subTest(entry=script_rel):
                script = CLIENT_ROOT / script_rel
                proc = subprocess.run(
                    [sys.executable, str(script), "--help"],
                    capture_output=True, encoding="utf-8", env=env,
                    timeout=120)
                self.assertEqual(
                    proc.returncode, 0,
                    f"{script_rel} --help 退出码 {proc.returncode}\n"
                    f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")


class TestFlagPassthrough(unittest.TestCase):
    """透传面：三个入口把开关原样透传给 process_video_pipeline。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.video_dir = self.root / "1"
        self.video_dir.mkdir()
        self.video = self.video_dir / "1.mp4"
        self.video.write_bytes(b"x")

    def tearDown(self):
        self._tmp.cleanup()

    def _invoke(self, entry: str, extra_flags: list[str]):
        """跑某个入口的 main()，返回记录的 process_video_pipeline kwargs。"""
        calls = []

        def fake_pipeline(*args, **kwargs):
            calls.append(kwargs)

        # -s 已改为必填（无默认值）：本测试只关注口型/字幕开关透传，
        # 统一补一个合法源语言让参数解析通过
        flags = ["-s", "zh"] + list(extra_flags)
        with contextlib.redirect_stdout(io.StringIO()):
            if entry == "video_translate.py":
                argv = ["video_translate.py", str(self.video),
                        "--local"] + flags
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
                argv = ["batch_video_translate.py", str(self.root),
                        "--local"] + flags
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

        self.assertEqual(len(calls), 1, f"{entry} 应恰好调用一次 process_video_pipeline")
        return calls[-1]

    def test_flags_forwarded_true(self):
        for entry in TestHelpSurface.ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(
                    entry, ["-l", "--lipsync-clear-cache",
                            "--lipsync-reanalyze"])
                self.assertIs(kwargs.get("lipsync"), True)
                self.assertIs(kwargs.get("lipsync_clear_cache"), True)
                self.assertIs(kwargs.get("lipsync_reanalyze"), True)
                self.assertNotIn("lipsync_full_rerun", kwargs)
                self.assertNotIn("lipsync_full_res", kwargs)

    def test_flags_forwarded_false_by_default(self):
        for entry in TestHelpSurface.ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(entry, [])
                self.assertIs(kwargs.get("lipsync"), False)
                self.assertIs(kwargs.get("lipsync_clear_cache"), False)
                self.assertIs(kwargs.get("lipsync_reanalyze"), False)
                self.assertNotIn("lipsync_full_rerun", kwargs)
                self.assertNotIn("lipsync_full_res", kwargs)

    def test_subtitle_mode_forwarded_none_by_default(self):
        """未指定 --subtitle-mode：三入口透传 subtitle_mode=None（无字幕输出）。"""
        for entry in TestHelpSurface.ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(entry, [])
                self.assertIn("subtitle_mode", kwargs)
                self.assertIsNone(kwargs.get("subtitle_mode"))

    def test_subtitle_mode_forwarded_explicit(self):
        """显式 --subtitle-mode：三入口原样透传模式串（三模式逐一验证）。"""
        for entry in TestHelpSurface.ENTRYPOINTS:
            for mode in ("replace", "erase-replace", "recognize"):
                with self.subTest(entry=entry, mode=mode):
                    kwargs = self._invoke(
                        entry, ["--subtitle-mode", mode])
                    self.assertEqual(kwargs.get("subtitle_mode"), mode)

    def test_reanalyze_only_keeps_clear_cache_false(self):
        """只带 --lipsync-reanalyze：重分析为真、清缓存不被串成真。"""
        for entry in TestHelpSurface.ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(
                    entry, ["--lipsync", "--lipsync-reanalyze"])
                self.assertIs(kwargs.get("lipsync_reanalyze"), True)
                self.assertIs(kwargs.get("lipsync_clear_cache"), False)

    def test_clear_cache_only_keeps_reanalyze_false(self):
        """只带 --lipsync-clear-cache：清缓存为真、重分析为假（三开关对称）。"""
        for entry in TestHelpSurface.ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(
                    entry, ["--lipsync", "--lipsync-clear-cache"])
                self.assertIs(kwargs.get("lipsync_clear_cache"), True)
                self.assertIs(kwargs.get("lipsync_reanalyze"), False)

    def test_lipsync_face_ratio_forwarded_default(self):
        """未传 --lipsync-face-ratio：三入口透传默认值 0.12。"""
        for entry in TestHelpSurface.ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(entry, [])
                self.assertEqual(kwargs.get("lipsync_face_ratio"), 0.12)

    def test_lipsync_face_ratio_forwarded_explicit(self):
        """显式 --lipsync-face-ratio 0.15：三入口原样透传。"""
        for entry in TestHelpSurface.ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(
                    entry, ["--lipsync", "--lipsync-face-ratio", "0.15"])
                self.assertEqual(kwargs.get("lipsync_face_ratio"), 0.15)

    def test_compress_target_short_side_per_entry(self):
        """Basic 单人入口传 256；正常/批量入口不传（管线默认 480）。"""
        import inspect
        default_short_side = inspect.signature(
            video_translate.process_video_pipeline
        ).parameters["compress_target_short_side"].default
        self.assertEqual(default_short_side, 480)
        for entry in TestHelpSurface.ENTRYPOINTS:
            with self.subTest(entry=entry):
                kwargs = self._invoke(entry, [])
                if entry == "video_translate_basic.py":
                    self.assertEqual(
                        kwargs.get("compress_target_short_side"), 256)
                else:
                    self.assertNotIn("compress_target_short_side", kwargs)


class TestStep4Kwargs(unittest.TestCase):
    """Step 4 把口型开关放进 _run_lipsync_parallel 的 kwargs（单一路线，无分流）。

    以空视频列表跑 process_video_pipeline：Step 1~3 无副作用，Step 4 调用被
    替身捕获；打桩 detect_gpu_available 避免探测环境。
    """

    def _capture(self, **kwargs):
        captured = {}

        def fake_stage(*args, **call_kwargs):
            captured.update(call_kwargs)

        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(
                video_translate, "detect_gpu_available", lambda: False),
            mock.patch.object(
                video_translate, "_run_lipsync_parallel", fake_stage),
        ):
            video_translate.process_video_pipeline(
                [], ["en"], "http://mock", lipsync=True, **kwargs)
        return captured

    def _assert_common(self, kwargs):
        self.assertIs(kwargs.get("lipsync_clear_cache"), True)
        self.assertIn("logo_png", kwargs)
        self.assertIs(kwargs.get("use_gpu"), False)

    def test_forwards_reanalyze_when_set(self):
        kwargs = self._capture(
            lipsync_clear_cache=True, lipsync_reanalyze=True)
        self.assertIs(kwargs.get("lipsync_reanalyze"), True)
        self._assert_common(kwargs)

    def test_reanalyze_defaults_false(self):
        kwargs = self._capture(lipsync_clear_cache=True)
        self.assertIs(kwargs.get("lipsync_reanalyze"), False)
        self._assert_common(kwargs)


class TestSubtitleModePredicates(unittest.TestCase):
    """字幕模式判定谓词真值表（全链统一走这三个小函数）。"""

    def test_predicates_truth_table(self):
        cases = [
            # (mode, active, replaces, erases)
            (None, False, False, False),
            ("replace", True, True, False),
            ("erase-replace", True, True, True),
            ("recognize", True, False, False),
        ]
        for mode, active, replaces, erases in cases:
            with self.subTest(mode=mode):
                self.assertIs(video_translate._sub_mode_active(mode), active)
                self.assertIs(video_translate._sub_mode_replaces(mode), replaces)
                self.assertIs(video_translate._sub_mode_erases(mode), erases)


class TestLipsyncCompressShortSide(unittest.TestCase):
    """口型分析压缩件有效短边真值表：--subtitle-mode 激活时 720 优先。"""

    def test_truth_table(self):
        cases = [
            # (入口传入短边, subtitle_mode, 期望有效短边)
            (480, None, 480),
            (256, None, 256),
            (256, "replace", 720),
        ]
        for short_side, subtitle_mode, expect in cases:
            with self.subTest(short_side=short_side,
                              subtitle_mode=subtitle_mode):
                self.assertEqual(
                    video_translate._lipsync_compress_short_side(
                        short_side, subtitle_mode),
                    expect)


class TestNeedCompressedUpload(unittest.TestCase):
    """Step 1 上传路径：-v / --lipsync / --subtitle-mode 任一非 None 即压缩上传。"""

    def test_truth_table(self):
        cases = [
            # (visual, lipsync, subtitle_mode, expect)
            (False, False, None, False),
            (False, False, "recognize", True),
            (False, False, "replace", True),
            (False, False, "erase-replace", True),
            (False, True, None, True),
            (True, False, None, True),
            (True, False, "recognize", True),
            (False, True, "erase-replace", True),
            (True, True, "replace", True),
        ]
        for visual, lipsync, subtitle_mode, expect in cases:
            with self.subTest(visual=visual, lipsync=lipsync,
                              subtitle_mode=subtitle_mode):
                self.assertIs(
                    video_translate._need_compressed_upload(
                        visual, lipsync, subtitle_mode),
                    expect)

    def test_subtitle_mode_defaults_none(self):
        """形参默认 None：不指定模式时维持只传 mp3。"""
        self.assertIs(
            video_translate._need_compressed_upload(False, False), False)


class TestCloudRunnerSymmetry(unittest.TestCase):
    """云端口型专用 runner：不进翻译主流程，保持纯口型路径（不传 subtitle_mode）。

    内部工具/cloud_lipsync_runner.py 仅复用 _run_lipsync_stage 做单视频口型
    生成（SSH 替代 HTTP 传输），不经过 --subtitle-mode 的压缩/Step 3.5
    编排：不新增该开关、调用参数保持默认 None（纯口型 span 路径）。
    """

    CL_RUNNER = CLIENT_ROOT.parent / "内部工具" / "cloud_lipsync_runner.py"

    def test_cloud_runner_stays_lipsync_only(self):
        if not self.CL_RUNNER.is_file():
            self.skipTest(f"云端 runner 不在当前检出: {self.CL_RUNNER}")
        src = self.CL_RUNNER.read_text(encoding="utf-8")
        self.assertNotIn("--subtitle-mode", src)
        start = src.find("_run_lipsync_stage(")
        self.assertGreaterEqual(start, 0)
        end = src.find(")", start)
        self.assertGreaterEqual(end, 0)
        call = src[start:end + 1]
        self.assertNotIn("subtitle_mode", call)


class TestLipsyncOutputSuffix(unittest.TestCase):
    """口型成片后缀恒 `.mp4`（宪法原则 4）。"""

    def test_non_mp4_source_gets_mp4_suffix(self):
        self.assertEqual(
            video_translate.build_lipsync_output_path(
                Path("X_translated_zh.mkv")),
            Path("X_translated_zh_lipsync.mp4"))
        self.assertEqual(
            video_translate.build_lipsync_output_path(
                Path("X_translated_zh.mp4")),
            Path("X_translated_zh_lipsync.mp4"))

    def test_subtitle_output_suffix(self):
        """字幕替换成片后缀恒 `_sub.mp4`（镜像 _lipsync 命名）。"""
        self.assertEqual(
            video_translate.build_subtitle_output_path(
                Path("X_translated_zh.mkv")),
            Path("X_translated_zh_sub.mp4"))
        self.assertEqual(
            video_translate.build_subtitle_output_path(
                Path("X_translated_zh.mp4")),
            Path("X_translated_zh_sub.mp4"))


if __name__ == "__main__":
    unittest.main(verbosity=2)