#!/usr/bin/env python3
"""编辑重跑口型成片自动刷新离线测试（自包含可直跑，全离线、不发网络请求）。

机制（2026-12-12 用户裁决，长久机制）：编辑重跑（`-e`）时若口型成片
`{stem}_translated_<语言>_lipsync.mp4` 已存在，必须自动续开口型阶段精准
刷新——口型交付物永远与最新音频同步，不留滞后成片；精准性由口型阶段内部
既有幂等闸保证（归属计划复用 / 容器 mtime 与输入凭据复用 / 装配幂等）；
口型成片不存在则不自动开口型，维持现状。

覆盖：
- `_lipsync_auto_refresh_outputs`：单视频单语言成片存在 → 返回该路径；
  成片不存在 → 空列表。
- 同上：多视频 / 多语言只收实际存在的成片，顺序按 视频×语言。
- 命名链路：`build_lipsync_output_path(build_translated_output_path(...))`
  产 `{stem}_translated_<lang>_lipsync.mp4`。
- 门控真值表：`_lipsync_should_auto_refresh`——显式 -l 不自动（走原路径）、
  非编辑重跑不自动、编辑重跑且成片在才自动。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_lipsync_auto_refresh.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import video_translate as vt
from Common.config import build_translated_output_path


class _TmpVideoDir(unittest.TestCase):
    """每个用例一个临时视频目录（模拟「每个视频一个独立文件夹」）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _video(self, name: str = "1") -> Path:
        """建一个视频占位文件，返回其路径（同目录产物按 stem 命名）。"""
        d = self.root / name
        d.mkdir()
        video = d / f"{name}.mp4"
        video.write_bytes(b"x")
        return video

    def _lipsync_path(self, video: Path, lang: str) -> Path:
        """按管线真实链路构建口型成片路径。"""
        return vt.build_lipsync_output_path(
            build_translated_output_path(video, video, lang))


class TestAutoRefreshOutputs(_TmpVideoDir):
    """`_lipsync_auto_refresh_outputs`：只收实际存在的口型成片。"""

    def test_existing_output_collected(self):
        """成片存在 → 返回该路径。"""
        video = self._video()
        lipsync_out = self._lipsync_path(video, "en")
        lipsync_out.write_bytes(b"x")

        outputs = vt._lipsync_auto_refresh_outputs({video: {}}, ["en"])
        self.assertEqual(outputs, [lipsync_out])

    def test_missing_output_returns_empty(self):
        """成片不存在 → 空列表（不自动开口型）。"""
        video = self._video()
        self.assertEqual(vt._lipsync_auto_refresh_outputs({video: {}}, ["en"]), [])

    def test_multi_video_multi_lang_only_existing(self):
        """多视频 / 多语言：只收存在的成片，缺失的跳过。"""
        v1, v2 = self._video("1"), self._video("2")
        v1_en = self._lipsync_path(v1, "en")
        v2_ja = self._lipsync_path(v2, "ja")
        v1_en.write_bytes(b"x")
        v2_ja.write_bytes(b"x")

        outputs = vt._lipsync_auto_refresh_outputs(
            {v1: {}, v2: {}}, ["en", "ja"])
        # 顺序 = 视频外层 × 语言内层；只含 v1_en 与 v2_ja（v1_ja / v2_en 不存在）
        self.assertEqual(outputs, [v1_en, v2_ja])

    def test_naming_chain(self):
        """命名链路：build_lipsync(build_translated(...)) → {stem}_translated_<lang>_lipsync.mp4。"""
        video = self.root / "1" / "1.mp4"
        self.assertEqual(
            self._lipsync_path(video, "en"),
            self.root / "1" / "1_translated_en_lipsync.mp4")
        self.assertEqual(
            self._lipsync_path(video, "ja"),
            self.root / "1" / "1_translated_ja_lipsync.mp4")


class TestShouldAutoRefresh(unittest.TestCase):
    """门控真值表：`_lipsync_should_auto_refresh`。

    条件 = 口型成片已存在（outputs 非空）∧ 编辑重跑（edit_rerun）∧ 未显式
    -l（lipsync=False）。
    """

    def test_explicit_lipsync_never_auto(self):
        """显式 -l：不自动（照常走原路径，避免重复触发）。"""
        self.assertIs(
            vt._lipsync_should_auto_refresh(True, True, [Path("x")]), False)

    def test_not_edit_rerun_never_auto(self):
        """非编辑重跑：不自动（普通续跑不改口型阶段门控）。"""
        self.assertIs(
            vt._lipsync_should_auto_refresh(False, False, [Path("x")]), False)

    def test_no_output_never_auto(self):
        """口型成片不存在：不自动开口型，维持现状。"""
        self.assertIs(
            vt._lipsync_should_auto_refresh(False, True, []), False)

    def test_edit_rerun_with_output_auto(self):
        """编辑重跑且成片已在、未显式 -l：自动续开口型阶段。"""
        self.assertIs(
            vt._lipsync_should_auto_refresh(False, True, [Path("x")]), True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
