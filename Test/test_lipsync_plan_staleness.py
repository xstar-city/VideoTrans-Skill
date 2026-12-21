#!/usr/bin/env python3
"""归属计划陈旧判定与 --lipsync-reanalyze 离线测试（全离线，不跑 ffmpeg、不发网络请求）。

覆盖：
- plan_staleness_reason 判据顺序与文案：分析口径版本（未记录 / 非整数 / 变更）
  先于压缩视频 md5 与 ASR 句窗指纹；plan / meta 缺失口径；判据 7
  （plan.analysis.asd.audio_source：vocals 复用 / embedded 陈旧 / 缺字段陈旧）；
  判据 8 脸高占比门覆盖值（存档未记录 / 不符陈旧，相等可复用）。
- write_plan_meta 写出的 sidecar 键集与取值（analyzer_version == 当前口径版本，
  face_height_ratio 入档，md5 == compute_file_md5）。
- _lipsync_prepare_plan：fresh 复用（只刷新服务端 plan 副本、本地文件不动）；
  版本变更 / 旧存档无版本 / 脸高占比变更或旧存档无记录 / force_reanalyze /
  md5 变更 / 句窗变更 / 证据音源口径漂移（embedded → 当前须 vocals）→ 重分析
  （上传压缩件、跑 analyze（携带 --face-height-ratio）、删旧切片与片段、下载
  新 plan 与报告、写回带版本与脸高占比的 meta）；旧切片删不掉 → RuntimeError
  且 plan/meta 保持重分析前内容。
- _run_lipsync_stage：分析 0 个驱动区间 → 警告（指向分析报告）并计失败；
  旧 _lipsync 成片提示 --lipsync-reanalyze；lipsync_reanalyze 透传 force_reanalyze。

打桩：remote_client.RemoteScriptClient 换成记录调用、按远端文件名预置内容写盘的
替身；audio_translate._load_task_id / _compute_dest_dir 与 lsu.probe_video_stream、
vt._lipsync_prepare_plan 按用例打桩。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_lipsync_plan_staleness.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CLIENT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CLIENT_ROOT))

import audio_translate
import lipsync_units as lsu
import remote_client
import video_translate as vt

_OK = {"status": "done", "return_code": 0}

LOCAL_PLAN = {
    "plan_version": 7,
    "payload_fingerprint": "fp-local",
    "analysis": {"n_total_frames": 50,
                 "asd": {"audio_source": "vocals"}},
    "spans": [
        {"index": 0, "stems": ["0.510"], "t0": 0.0, "t1": 2.0, "n_frames": 50},
    ],
}

NEW_PLAN = {
    "plan_version": 7,
    "payload_fingerprint": "fp-remote-new",
    "analysis": {"n_total_frames": 100,
                 "asd": {"audio_source": "vocals"}},
    "spans": [
        {"index": 0, "stems": ["0.510"], "t0": 0.0, "t1": 2.0, "n_frames": 50},
        {"index": 1, "stems": ["3.000"], "t0": 3.0, "t1": 4.5, "n_frames": 38},
    ],
}

NEW_REPORT = "# 新分析报告：两段驱动区间\n"


def _plan_bytes(plan: dict) -> bytes:
    return json.dumps(plan, ensure_ascii=False, indent=2).encode("utf-8")


def _stale_embedded_plan() -> dict:
    """音源口径为 embedded 的计划（判据 7 应判陈旧，供「证据口径漂移重分析」用例）。"""
    return {
        "plan_version": 7,
        "payload_fingerprint": "fp-embedded",
        "analysis": {"n_total_frames": 20,
                     "asd": {"audio_source": "embedded"}},
        "spans": [{"index": 0, "stems": ["0.510"], "t0": 0.0,
                   "t1": 1.0, "n_frames": 25}],
    }


class _FakeClient:
    """RemoteScriptClient 替身：记录调用，download 按远端文件名写预置内容。"""

    presets: dict = {}

    def __init__(self, base_url):
        self.base_url = base_url
        self.calls = []

    def upload(self, file_path, task_id=None, dest_path=None):
        self.calls.append(("upload", str(Path(file_path)), dest_path))
        return {}

    def run(self, script, args=[], task_id=None, **kwargs):
        self.calls.append(("run", script, list(args)))
        return {}

    def wait(self, task_id, poll_interval=2.0, on_progress=None,
             timeout=900.0, network_retry_seconds=60.0):
        self.calls.append(("wait",))
        return dict(_OK)

    def download(self, task_id, remote_path, local_path=None):
        self.calls.append(("download", remote_path, str(local_path)))
        data = type(self).presets[Path(remote_path).name]
        local = Path(local_path)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)
        return local


class _StageFakeClient:
    """_run_lipsync_stage 内部新建 client 的替身（spans 空分支不发请求）。"""

    def __init__(self, base_url):
        self.base_url = base_url


class TestPlanStalenessReason(unittest.TestCase):
    """plan_staleness_reason：判据顺序与文案。"""

    def _plan(self, asd_audio_source='vocals'):
        """组最小 plan；asd_audio_source=None 表示 plan 无 analysis.asd 字段。"""
        plan = {"plan_version": 7, "payload_fingerprint": "fp",
                "analysis": {"n_total_frames": 50}, "spans": [{"index": 0}]}
        if asd_audio_source is not None:
            plan["analysis"]["asd"] = {"audio_source": asd_audio_source}
        return plan

    def _meta(self, **overrides):
        meta = {
            "compressed_video": "1_upload_480p.mp4",
            "compressed_video_md5": "md5-a",
            "asr_windows_fingerprint": "fp-a",
            "analyzer_version": lsu.LIPSYNC_ANALYZER_VERSION,
            "face_height_ratio": 0.12,
            "n_windows": 1,
            "archived_at": "2026-01-01T00:00:00",
        }
        meta.update(overrides)
        return meta

    def test_fresh_returns_none(self):
        self.assertIsNone(lsu.plan_staleness_reason(
            self._plan(), self._meta(), "md5-a", "fp-a"))

    def test_version_changed(self):
        old = lsu.LIPSYNC_ANALYZER_VERSION + 3
        reason = lsu.plan_staleness_reason(
            self._plan(), self._meta(analyzer_version=old), "md5-a", "fp-a")
        self.assertIn("分析口径版本变更", reason)
        self.assertIn(str(old), reason)
        self.assertIn(str(lsu.LIPSYNC_ANALYZER_VERSION), reason)

    def test_version_missing(self):
        meta = self._meta()
        meta.pop("analyzer_version")
        reason = lsu.plan_staleness_reason(self._plan(), meta, "md5-a", "fp-a")
        self.assertIn("未记录分析口径版本", reason)

    def test_version_wrong_type_is_stale(self):
        for bad in (True, 1.0, "1"):
            with self.subTest(bad=bad):
                reason = lsu.plan_staleness_reason(
                    self._plan(), self._meta(analyzer_version=bad), "md5-a", "fp-a")
                self.assertIsNotNone(reason)
                self.assertIn("非法", reason)

    def test_meta_missing(self):
        reason = lsu.plan_staleness_reason(self._plan(), None, "md5-a", "fp-a")
        self.assertIn("存档指纹缺失", reason)

    def test_plan_missing(self):
        self.assertEqual(
            lsu.plan_staleness_reason(None, self._meta(), "md5-a", "fp-a"),
            "plan 缺失或不可读")

    def test_md5_changed(self):
        self.assertEqual(
            lsu.plan_staleness_reason(
                self._plan(), self._meta(), "md5-b", "fp-a"),
            "压缩视频内容变更")

    def test_windows_changed(self):
        self.assertEqual(
            lsu.plan_staleness_reason(
                self._plan(), self._meta(), "md5-a", "fp-b"),
            "ASR 句窗结构变更")

    def test_version_checked_before_md5(self):
        old = lsu.LIPSYNC_ANALYZER_VERSION + 3
        reason = lsu.plan_staleness_reason(
            self._plan(), self._meta(analyzer_version=old), "md5-b", "fp-a")
        self.assertIn("分析口径版本变更", reason)
        self.assertNotIn("压缩视频内容变更", reason)

    # ---- 判据 7：说话人脸证据音源口径（vocals / 非 vocals / 缺字段）--------

    def test_asd_audio_source_vocals_fresh(self):
        """计划记录音源 = 分离人声轨（vocals）：不触发陈旧。"""
        self.assertIsNone(lsu.plan_staleness_reason(
            self._plan("vocals"), self._meta(), "md5-a", "fp-a"))

    def test_asd_audio_source_embedded_is_stale(self):
        """计划记录音源 = 视频自带原声（embedded，独立调用产出）：判陈旧。"""
        reason = lsu.plan_staleness_reason(
            self._plan("embedded"), self._meta(), "md5-a", "fp-a")
        self.assertIsNotNone(reason)
        self.assertIn("说话人脸证据音源口径不符", reason)
        self.assertIn("vocals", reason)

    def test_asd_audio_source_missing_field_is_stale(self):
        """旧 plan 无 analysis.asd 字段：按非 vocals 处理，判陈旧。"""
        reason = lsu.plan_staleness_reason(
            self._plan(None), self._meta(), "md5-a", "fp-a")
        self.assertIsNotNone(reason)
        self.assertIn("说话人脸证据音源口径不符", reason)

    def test_asd_audio_source_checked_after_windows(self):
        """判据顺序：句窗指纹先于判据 7（两者都不符时先报句窗）。"""
        reason = lsu.plan_staleness_reason(
            self._plan("embedded"), self._meta(), "md5-a", "fp-b")
        self.assertEqual(reason, "ASR 句窗结构变更")

    # ---- 判据 8：脸高占比门覆盖值（原则 23）------------------------------

    def test_face_height_ratio_missing_is_stale(self):
        """旧存档 meta 无 face_height_ratio 键：零兼容，判陈旧。"""
        meta = self._meta()
        meta.pop("face_height_ratio")
        reason = lsu.plan_staleness_reason(
            self._plan(), meta, "md5-a", "fp-a")
        self.assertIsNotNone(reason)
        self.assertIn("未记录脸高占比门覆盖值", reason)

    def test_face_height_ratio_changed_is_stale(self):
        """存档 0.12 vs 本次期望 0.15：判陈旧。"""
        reason = lsu.plan_staleness_reason(
            self._plan(), self._meta(face_height_ratio=0.12),
            "md5-a", "fp-a", face_height_ratio=0.15)
        self.assertIsNotNone(reason)
        self.assertIn("脸高占比门覆盖值变更", reason)
        self.assertIn("0.12", reason)
        self.assertIn("0.15", reason)

    def test_face_height_ratio_match_reusable(self):
        """存档与本次期望相等（0.12）：该维度不判陈旧，可复用。"""
        self.assertIsNone(lsu.plan_staleness_reason(
            self._plan(), self._meta(face_height_ratio=0.12),
            "md5-a", "fp-a", face_height_ratio=0.12))

    def test_face_height_ratio_checked_after_md5(self):
        """判据顺序：压缩视频 md5（判据 5）先于判据 8。"""
        reason = lsu.plan_staleness_reason(
            self._plan(), self._meta(face_height_ratio=0.15),
            "md5-b", "fp-a", face_height_ratio=0.12)
        self.assertEqual(reason, "压缩视频内容变更")


class TestWritePlanMeta(unittest.TestCase):
    """write_plan_meta：sidecar 键集与取值。"""

    def test_keys_and_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            compressed = root / "1_upload_480p.mp4"
            compressed.write_bytes(b"compressed-bytes")
            windows = [
                {"stem": "0.510", "start_s": 0.51, "duration_s": 2.0},
                {"stem": "3.000", "start_s": 3.0, "duration_s": 1.5},
            ]
            meta_file = root / "lipsync-plan.meta.json"
            lsu.write_plan_meta(meta_file, compressed, windows)
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual(
                set(meta),
                {"compressed_video", "compressed_video_md5",
                 "asr_windows_fingerprint", "analyzer_version",
                 "face_height_ratio", "n_windows", "archived_at"})
            self.assertEqual(
                meta["analyzer_version"], lsu.LIPSYNC_ANALYZER_VERSION)
            self.assertEqual(meta["face_height_ratio"], 0.12)
            self.assertEqual(
                meta["compressed_video_md5"],
                lsu.compute_file_md5(compressed))
            self.assertEqual(meta["n_windows"], 2)

    def test_face_height_ratio_recorded(self):
        """face_height_ratio 传入值落 sidecar 键，写入后读回一致。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            compressed = root / "1_upload_480p.mp4"
            compressed.write_bytes(b"compressed-bytes")
            windows = [
                {"stem": "0.510", "start_s": 0.51, "duration_s": 2.0},
            ]
            meta_file = root / "lipsync-plan.meta.json"
            lsu.write_plan_meta(meta_file, compressed, windows,
                                face_height_ratio=0.15)
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual(meta["face_height_ratio"], 0.15)


class _PlanFixture(unittest.TestCase):
    """任务目录夹具：ASR 句窗 + 压缩件 + 本地 plan/meta/报告 + 旧 span 产物。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.video_dir = self.root / "1"
        self.video_dir.mkdir()
        self.video = self.video_dir / "1.mp4"
        self.video.write_bytes(b"video")
        self.segments = vt.build_segments_dir(self.video)
        asr = self.segments / vt.ASR_DIRNAME
        asr.mkdir(parents=True)
        (asr / "0.510.txt").write_text("第一句\n2.000\n", encoding="utf-8")
        (asr / "3.000.txt").write_text("第二句\n1.500\n", encoding="utf-8")
        # 压缩件 mtime 新于原视频，避免 prepare_plan 触发现场压缩
        self.compressed = vt.build_compressed_upload_path(self.video)
        self.compressed.parent.mkdir(parents=True, exist_ok=True)
        self.compressed.write_bytes(b"compressed")
        base = self.video.stat().st_mtime
        os.utime(self.compressed, (base + 10, base + 10))
        # 本地 plan（满足 load_plan 最小校验）+ sidecar + 分析报告
        self.plan_file = lsu.plan_path(self.segments)
        self.plan_file.parent.mkdir(parents=True, exist_ok=True)
        self.plan_file.write_bytes(_plan_bytes(LOCAL_PLAN))
        self.meta_file = lsu.plan_meta_path(self.segments)
        self.windows, _ = lsu.parse_asr_windows(self.segments / vt.ASR_DIRNAME)
        lsu.write_plan_meta(self.meta_file, self.compressed, self.windows)
        self.report_file = lsu.plan_report_path(self.segments)
        self.report_file.write_bytes(b"old-report")
        # 旧产物占位：重分析应全部删除
        self.hd_slice = lsu.hd_slice_path(self.segments, "1", 0)
        self.hd_slice.parent.mkdir(parents=True, exist_ok=True)
        self.hd_slice.write_bytes(b"old-hd")
        self.clip = lsu.span_clip_path(
            self.segments, "Chinese", "1_translated_zh", 0)
        self.clip.parent.mkdir(parents=True, exist_ok=True)
        self.clip.write_bytes(b"old-clip")
        lsu.span_report_path(self.clip).write_bytes(b"old-clip-report")
        self.plan_bytes = self.plan_file.read_bytes()
        self.meta_bytes = self.meta_file.read_bytes()
        self.report_bytes = self.report_file.read_bytes()
        _FakeClient.presets = {
            "lipsync-plan.json": _plan_bytes(NEW_PLAN),
            "lipsync-plan.report.md": NEW_REPORT.encode("utf-8"),
        }
        # 压缩件已新鲜：prepare_plan 不应触发现场压缩
        patcher = mock.patch.object(
            vt, "compress_video_for_upload",
            side_effect=AssertionError("压缩件新鲜时不应现场压缩"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _rewrite_meta(self, **overrides):
        meta = json.loads(self.meta_file.read_text(encoding="utf-8"))
        for key in overrides.pop("_drop", ()):
            meta.pop(key, None)
        meta.update(overrides)
        self.meta_file.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    def _prepare(self, *, force_reanalyze=False):
        client = _FakeClient("http://mock")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            plan, spans = vt._lipsync_prepare_plan(
                client, "task-1", "1", self.video, self.segments, False,
                force_reanalyze=force_reanalyze)
        return client, plan, spans, out.getvalue()


class TestPreparePlan(_PlanFixture):
    """_lipsync_prepare_plan：复用 / 重分析 / 强制重分析 / 删旧产物失败。"""

    def _runs(self, client):
        return [c for c in client.calls if c[0] == "run"]

    def _uploads(self, client):
        return [c for c in client.calls if c[0] == "upload"]

    def test_fresh_reuses_plan(self):
        client, plan, spans, _text = self._prepare()
        self.assertEqual(self._runs(client), [])
        self.assertEqual(
            self._uploads(client),
            [("upload", str(self.plan_file),
              "1/segments/lipsync/lipsync-plan.json")])
        self.assertEqual(spans, LOCAL_PLAN["spans"])
        self.assertEqual(self.plan_file.read_bytes(), self.plan_bytes)
        self.assertEqual(self.meta_file.read_bytes(), self.meta_bytes)
        self.assertEqual(self.report_file.read_bytes(), self.report_bytes)

    def test_version_changed_reanalyzes(self):
        orig = lsu.LIPSYNC_ANALYZER_VERSION
        with mock.patch.object(lsu, "LIPSYNC_ANALYZER_VERSION", orig + 1):
            client, plan, spans, _text = self._prepare()
        self.assertEqual(
            self._runs(client),
            [("run", "lipsync_stage.py",
              ["analyze", "1/1.mp4", "--face-height-ratio", "0.12"])])
        self.assertEqual(
            self._uploads(client),
            [("upload", str(self.compressed), "1/1.mp4")])
        self.assertFalse(self.hd_slice.exists())
        self.assertFalse(self.clip.exists())
        self.assertFalse(lsu.span_report_path(self.clip).exists())
        self.assertEqual(
            json.loads(self.plan_file.read_text(encoding="utf-8")), NEW_PLAN)
        self.assertEqual(
            self.report_file.read_text(encoding="utf-8"), NEW_REPORT)
        meta = json.loads(self.meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["analyzer_version"], orig + 1)
        self.assertEqual(spans, NEW_PLAN["spans"])

    def test_old_archive_without_version_reanalyzes(self):
        self._rewrite_meta(_drop=("analyzer_version",))
        client, plan, spans, _text = self._prepare()
        self.assertEqual(len(self._runs(client)), 1)
        meta = json.loads(self.meta_file.read_text(encoding="utf-8"))
        self.assertEqual(
            meta["analyzer_version"], lsu.LIPSYNC_ANALYZER_VERSION)
        self.assertEqual(spans, NEW_PLAN["spans"])

    def test_old_archive_without_face_ratio_reanalyzes(self):
        """旧存档 sidecar 无 face_height_ratio：零兼容，重分析并写入期望值。"""
        self._rewrite_meta(_drop=("face_height_ratio",))
        client, _plan, spans, text = self._prepare()
        self.assertEqual(len(self._runs(client)), 1)
        self.assertIn("未记录脸高占比门覆盖值", text)
        meta = json.loads(self.meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["face_height_ratio"], 0.12)
        self.assertEqual(spans, NEW_PLAN["spans"])

    def test_face_ratio_changed_reanalyzes(self):
        """脸高占比覆盖值变更：重分析；存档值 == 本次发送 analyze 的参数值。"""
        client = _FakeClient("http://mock")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _plan, spans = vt._lipsync_prepare_plan(
                client, "task-1", "1", self.video, self.segments, False,
                lipsync_face_ratio=0.15)
        self.assertEqual(
            self._runs(client),
            [("run", "lipsync_stage.py",
              ["analyze", "1/1.mp4", "--face-height-ratio", "0.15"])])
        meta = json.loads(self.meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["face_height_ratio"], 0.15)
        self.assertEqual(spans, NEW_PLAN["spans"])

    def test_force_reanalyze_on_fresh_plan(self):
        client, _plan, spans, text = self._prepare(force_reanalyze=True)
        self.assertEqual(len(self._runs(client)), 1)
        self.assertEqual(spans, NEW_PLAN["spans"])
        self.assertIn("--lipsync-reanalyze 手动重分析", text)

    def test_md5_changed_reanalyzes(self):
        self._rewrite_meta(compressed_video_md5="deadbeef")
        client, _plan, spans, text = self._prepare()
        self.assertEqual(len(self._runs(client)), 1)
        self.assertIn("压缩视频内容变更", text)
        self.assertEqual(spans, NEW_PLAN["spans"])

    def test_windows_changed_reanalyzes(self):
        self._rewrite_meta(asr_windows_fingerprint="deadbeef")
        client, _plan, spans, text = self._prepare()
        self.assertEqual(len(self._runs(client)), 1)
        self.assertIn("ASR 句窗结构变更", text)
        self.assertEqual(spans, NEW_PLAN["spans"])

    def test_asd_audio_source_embedded_reanalyzes(self):
        """判据 7：存档计划音源口径为 embedded（非分离人声轨）→ 重跑分析。"""
        self.plan_file.write_bytes(_plan_bytes(_stale_embedded_plan()))
        client, _plan, spans, text = self._prepare()
        self.assertEqual(
            self._runs(client),
            [("run", "lipsync_stage.py",
              ["analyze", "1/1.mp4", "--face-height-ratio", "0.12"])])
        self.assertIn("说话人脸证据音源口径不符", text)
        self.assertEqual(spans, NEW_PLAN["spans"])

    def test_undeletable_old_artifact_raises_and_keeps_archive(self):
        self._rewrite_meta(compressed_video_md5="deadbeef")
        meta_before = self.meta_file.read_bytes()
        orig_unlink = Path.unlink
        locked = self.hd_slice

        def fake_unlink(path_self, missing_ok=False):
            if Path(path_self) == locked:
                raise OSError("模拟文件被占用")
            return orig_unlink(path_self, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", fake_unlink):
            with self.assertRaises(RuntimeError) as ctx:
                self._prepare()
        self.assertIn("删除失败", str(ctx.exception))
        self.assertEqual(self.plan_file.read_bytes(), self.plan_bytes)
        self.assertEqual(self.meta_file.read_bytes(), meta_before)


class TestStageNoDrivingSpans(unittest.TestCase):
    """_run_lipsync_stage：分析 0 个驱动区间 → 警告 + 计失败。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.video_dir = self.root / "1"
        self.video_dir.mkdir()
        self.video = self.video_dir / "1.mp4"
        self.video.write_bytes(b"video")

    def _stale_output(self):
        out_video = vt.build_translated_output_path(
            self.video, self.video, "zh")
        stale = vt.build_lipsync_output_path(out_video)
        stale.write_bytes(b"old-film")
        return stale

    def _run(self, *, lipsync_reanalyze=False):
        force_calls = []

        def fake_prepare(client, task_id, dest_dir, video_path, segments_dir,
                         use_gpu, *, force_reanalyze=False,
                         lipsync_face_ratio=0.12,
                         compress_target_short_side=480):
            force_calls.append(force_reanalyze)
            return ({"plan_version": 7, "payload_fingerprint": "fp",
                     "analysis": {"n_total_frames": 1,
                                  "asd": {"audio_source": "vocals"}},
                     "spans": []}, [])

        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(
                    remote_client, "RemoteScriptClient", _StageFakeClient), \
                mock.patch.object(
                    audio_translate, "_load_task_id",
                    lambda p, task_id_dir=None: "task-1"), \
                mock.patch.object(
                    audio_translate, "_compute_dest_dir",
                    lambda p: "/ws/1"), \
                mock.patch.object(
                    lsu, "probe_video_stream",
                    lambda p: {"width": 1280, "height": 720, "fps": 25.0,
                               "nb_frames": 100, "duration_s": 4.0}), \
                mock.patch.object(vt, "_lipsync_prepare_plan", fake_prepare):
            vt._run_lipsync_stage(
                {self.video: {}}, [], ["zh"], "http://mock",
                lipsync_reanalyze=lipsync_reanalyze)
        return out.getvalue(), force_calls

    def test_no_spans_warns_and_counts_failure(self):
        text, _calls = self._run()
        self.assertIn("[警告]", text)
        self.assertIn("segments/lipsync/lipsync-plan.report.md", text)
        self.assertNotIn("[提示]", text)
        self.assertIn("成功 0 / 跳过 0 / 失败 1", text)
        self.assertIn("失败: ", text)

    def test_stale_output_suggests_reanalyze(self):
        self._stale_output()
        text, _calls = self._run()
        self.assertIn("--lipsync-reanalyze", text)

    def test_reanalyze_flag_forwarded(self):
        _text, calls = self._run(lipsync_reanalyze=True)
        self.assertEqual(calls, [True])

    def test_reanalyze_flag_default_false(self):
        _text, calls = self._run()
        self.assertEqual(calls, [False])


if __name__ == "__main__":
    unittest.main(verbosity=2)
