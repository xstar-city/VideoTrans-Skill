#!/usr/bin/env python3
"""口型生成路径 TTS 分句在场性离线测试（自包含可直跑，全离线不发网络请求）。

缺陷背景（2026-12-09 E2E 实锤）：两种口型生成形态（span 精确 / union 并集）
都不上传 TTS 分句，服务端 generate 从任务 workspace 的
`segments/<语言>/<stem>.mp3` 自取；服务端语言目录音频被清后重跑必报
「TTS 分句缺失」失败。修复 = 生成远程调用前幂等补传 TTS 分句（同内容覆盖），
本地缺失句跳过、由服务端「缺句显式报错」兜底。

覆盖：
- `_lipsync_upload_tts_files`：目标路径 `{dest_dir}/segments/<语言>/<stem>.mp3`、
  本地缺失跳过不阻断
- `_lipsync_generate_span`：TTS 补传发生在远程 generate（client.run）之前，
  集合恰为该 span 的 stems
- `_lipsync_process_language_union`：同上，集合恰为该容器 stems 并集
  （含多 drive-window 共用句去重）

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_lipsync_tts_presence.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lipsync_units as lsu
import subtitle_union as subu
import video_translate as vt


class _RecordingClient:
    """记录 upload / run / download 调用顺序（离线替身）。

    presets 控制 download 返回值（类属性，download 读 type(self).presets）；
    用例所在 TestCase 的 setUp 负责重置为 {}，防跨用例残留（审查 P3）。
    """

    presets: dict = {}

    def __init__(self):
        self.calls: list[tuple] = []

    def upload(self, file_path, task_id=None, dest_path=None):
        self.calls.append(('upload', str(Path(file_path)), dest_path))
        return {}

    def run(self, script, args=[], task_id=None, **kwargs):
        self.calls.append(('run', script, list(args)))
        return {}

    def wait(self, task_id, poll_interval=2.0, on_progress=None,
             timeout=900.0, network_retry_seconds=60.0):
        self.calls.append(('wait',))
        return {'status': 'done', 'return_code': 0}

    def cancel(self, task_id):
        self.calls.append(('cancel',))

    def download(self, task_id, remote_path, local_path=None):
        self.calls.append(('download', remote_path, str(local_path)))
        local = Path(local_path)
        local.parent.mkdir(parents=True, exist_ok=True)
        data = type(self).presets.get(Path(remote_path).name)
        if data is None:
            raise FileNotFoundError(remote_path)
        local.write_bytes(data)
        return local

    def delete_files(self, task_id, paths):
        self.calls.append(('delete_files', list(paths)))
        return {}


def _index_of(calls: list[tuple], kind: str, needle: str | None = None) -> int:
    """首个匹配调用下标；needle 匹配 args 中任一元素子串。"""
    for i, call in enumerate(calls):
        if call[0] != kind:
            continue
        if needle is None:
            return i
        for arg in call[1:]:
            if isinstance(arg, (list, tuple)):
                if any(needle in str(a) for a in arg):
                    return i
            elif needle in str(arg):
                return i
    raise AssertionError(f'未找到 {kind}({needle}) 调用: {calls}')


def _tts_uploads(calls: list[tuple], lang_dir_name: str) -> list[str]:
    prefix = f'segments/{lang_dir_name}/'
    out = []
    for call in calls:
        if call[0] != 'upload':
            continue
        dest = call[2] or ''
        if prefix in dest and dest.endswith('.mp3'):
            out.append(dest)
    return out


class TestUploadTtsFilesHelper(unittest.TestCase):
    """_lipsync_upload_tts_files：目标路径与缺失跳过。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_targets_language_dir_and_skips_missing(self):
        present = self.dir / '1.380.mp3'
        present.write_bytes(b'tts')
        missing = self.dir / '9.999.mp3'
        client = _RecordingClient()
        vt._lipsync_upload_tts_files(
            client, 'task-1', 'remotejob', 'English', [present, missing])
        self.assertEqual(
            [c for c in client.calls if c[0] == 'upload'],
            [('upload', str(present),
              'remotejob/segments/English/1.380.mp3')])

    def test_empty_list_no_upload(self):
        client = _RecordingClient()
        vt._lipsync_upload_tts_files(
            client, 'task-1', 'remotejob', 'English', [])
        self.assertEqual(client.calls, [])


class TestSpanTtsPresence(unittest.TestCase):
    """span 精确路径：TTS 补传先于远程 generate，集合恰为该 span stems。"""

    def setUp(self):
        _RecordingClient.presets = {}   # 类属性重置，防跨用例残留（审查 P3）
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.lang_segments = self.dir / 'segments' / 'English'
        self.lang_segments.mkdir(parents=True)
        self.stems = ['1.380', '4.200']
        for stem in self.stems:
            (self.lang_segments / f'{stem}.mp3').write_bytes(b'tts')
        self.hd_slice = lsu.hd_slice_path(
            self.dir / 'segments', '1', 3)
        self.clip = lsu.span_clip_path(
            self.dir / 'segments', 'English', '1_translated_en', 3)

    def _run(self, client):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            vt._lipsync_generate_span(
                client, 'task-1', 'remotejob',
                {'index': 3, 'stems': self.stems, 'n_frames': 120},
                'English', self.hd_slice, self.clip,
                [self.lang_segments / f'{s}.mp3' for s in self.stems],
                keep_server_files=False)
        return buf.getvalue()

    def test_tts_uploads_before_generate(self):
        _RecordingClient.presets = {self.clip.name: b'clip'}
        client = _RecordingClient()
        with mock.patch.object(vt.lsu, 'count_video_frames',
                               lambda p: 120):
            self._run(client)
        tts_dests = _tts_uploads(client.calls, 'English')
        self.assertEqual(
            sorted(tts_dests),
            sorted(f'remotejob/segments/English/{s}.mp3' for s in self.stems))
        run_idx = _index_of(client.calls, 'run', 'generate')
        upload_idx = _index_of(client.calls, 'upload', '1.380.mp3')
        self.assertLess(upload_idx, run_idx, 'TTS 分句须在远程 generate 之前上传')

    def test_missing_local_tts_skipped_not_blocking(self):
        (self.lang_segments / '4.200.mp3').unlink()
        _RecordingClient.presets = {self.clip.name: b'clip'}
        client = _RecordingClient()
        with mock.patch.object(vt.lsu, 'count_video_frames',
                               lambda p: 120):
            self._run(client)
        self.assertEqual(
            _tts_uploads(client.calls, 'English'),
            ['remotejob/segments/English/1.380.mp3'])
        # 缺失句不阻断：远程 generate 照常发出，由服务端缺句报错兜底
        _index_of(client.calls, 'run', 'generate')


class TestUnionTtsPresence(unittest.TestCase):
    """union 并集路径：容器 generate_container 前 TTS 补传，集合恰为容器 stems。"""

    def setUp(self):
        _RecordingClient.presets = {}   # 类属性重置，防跨用例残留（审查 P3）
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.segments = self.dir / 'segments'
        self.lang_segments = self.segments / 'English'
        self.lang_segments.mkdir(parents=True)
        self.stems = ['1.380', '4.200', '7.050']
        for stem in self.stems:
            (self.lang_segments / f'{stem}.mp3').write_bytes(b'tts')
        (self.lang_segments / '9.999.mp3').write_bytes(b'other')
        # 幂等闸所需本地件：plan / subtitle plan / 输入容器
        self.plan_file = lsu.plan_path(self.segments)
        self.plan_file.parent.mkdir(parents=True, exist_ok=True)
        plan = {'spans': [
            {'index': 0, 'stems': ['1.380', '4.200']},
            {'index': 1, 'stems': ['4.200', '7.050']},
        ]}
        self.plan_file.write_text(json.dumps(plan), encoding='utf-8')
        self.sub_plan_file = subu.plan_path(self.segments)
        self.sub_plan_file.parent.mkdir(parents=True, exist_ok=True)
        self.sub_plan_file.write_bytes(b'{}')
        self.style_meta = subu.style_meta_path(self.segments)
        self.style_meta.write_bytes(b'{}')
        (self.lang_segments / vt._RENDER_READY_SRT_FILENAME).write_bytes(b'srt')
        self.container = self.segments / 'subtitle' / '1_u00_hd.mp4'
        self.container.parent.mkdir(parents=True, exist_ok=True)
        self.container.write_bytes(b'container')
        self.clip = subu.container_clip_path(
            self.segments, 'English', '1_translated_en', 0)
        self.out_rel = ('remotejob/segments/English/lipsync/'
                        f'{self.clip.name}')

    def _ctx(self):
        return {
            'components': [{
                'index': 0,
                'span_indices': [0, 1],
                'f0': 0,
                'f1': 119,
                'n_frames': 120,
                'has_segments': True,
                'clip_start_frame': 0,
            }],
            'containers': {0: self.container},
            'erased': {},
            'gen_input': {0: 'remotejob/segments/subtitle/1_u00_hd.mp4'},
            'uploaded': {},
            'uploaded_extra': {},
            'remote_sub_dir': 'remotejob/segments/subtitle',
            'n_total': 120,
            'orig_dims': (1280, 720),
        }

    def _run(self, client):
        buf = io.StringIO()
        with mock.patch.object(vt.lsu, 'count_video_frames',
                               lambda p: 120), \
                mock.patch.object(vt, '_assemble_union_video',
                                  lambda *a, **k: None), \
                contextlib.redirect_stdout(buf):
            vt._lipsync_process_language_union(
                client, 'task-1', 'remotejob', self.dir / '1.mp4',
                self.segments, {'spans': [
                    {'index': 0, 'stems': ['1.380', '4.200']},
                    {'index': 1, 'stems': ['4.200', '7.050']},
                ]}, self._ctx(), 'en', 'English',
                self.dir / '1_translated_en.mp4',
                self.dir / '1_translated_en_lipsync.mp4',
                self.lang_segments / 'final.mp3',
                target_wh=(1280, 720), logo_png=None, logo_corner='br',
                logo_hold=0.0, logo_fade=0.0, logo_rest=0.0,
                logo_pop=False, keep_server_files=False, use_gpu=False)
        return buf.getvalue()

    def test_tts_uploads_before_container_generate(self):
        _RecordingClient.presets = {self.clip.name: b'clip'}
        client = _RecordingClient()
        self._run(client)
        self.assertEqual(
            sorted(_tts_uploads(client.calls, 'English')),
            sorted(f'remotejob/segments/English/{s}.mp3'
                   for s in ('1.380', '4.200', '7.050')))
        run_idx = _index_of(client.calls, 'run', 'generate_container')
        upload_idx = _index_of(client.calls, 'upload', '1.380.mp3')
        self.assertLess(upload_idx, run_idx,
                        'TTS 分句须在 generate_container 之前上传')

    def test_missing_local_tts_skipped_not_blocking(self):
        (self.lang_segments / '4.200.mp3').unlink()
        _RecordingClient.presets = {self.clip.name: b'clip'}
        client = _RecordingClient()
        self._run(client)
        self.assertEqual(
            sorted(_tts_uploads(client.calls, 'English')),
            sorted(f'remotejob/segments/English/{s}.mp3'
                   for s in ('1.380', '7.050')))
        _index_of(client.calls, 'run', 'generate_container')


if __name__ == '__main__':
    unittest.main(verbosity=2)
