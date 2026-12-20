#!/usr/bin/env python3
"""subtitle_union 纯函数离线测试（自包含可直跑，全离线不发网络请求）。

覆盖批次①函数（此前无测试）+ 批次③新增：
- 命名族路径构建（两位零填充 / segment_id 权威名 / erased 子目录）
- load_subtitle_plan / load_plan_meta / plan_staleness_reason（md5 变、
  口径版本变、sidecar 缺失损坏、可复用）
- compute_union_components：区间并、τ 合并、1-based↔0-based、帧域一致性闸
  （差 1 通过 / 差 2 拒）、空 S 空 L 退化、分量字段（归属/起点）
- build_union_manifest / cut_union_containers（t0/n_frames/scale 注入）
- cut_segment_clips：源网格直切参数（无 fps 滤镜、无 scale）、帧数钉死
  复核分支（不足补头部克隆 / 缺口超限失败 / 超出截断）；ffmpeg 与帧数
  全部 mock（离线）
- delete_subtitle_products：只删 `_sub` 成片族
- build_cover_pieces / build_concat_filter 的 fps 参数化（默认 25 不破坏
  现行调用方；非整数帧率保留足量精度）
- 批次③回炉（video_translate）：
  - `_subtitle_erase_all_done` 凭据七形态防御解析（全 done/部分 failed/
    顶层非对象/segments 非数组/条目缺 segment_id/缺 output/文件缺失）
  - `_subtitle_products_ready`（对账全 done+成片 fresh→True；含 failed→
    False；产物缺失/陈旧→False；replace 模式 require_erase=False 不看擦除
    凭据）
  - `_assemble_subtitle_video` / `_assemble_union_video` 原子落盘：mux 失败
    /验收失败不覆盖旧产物、临时件清理、成功才替换（ffmpeg/mux mock）
  - Step 3.5 基底帧率域闸：29.97 源 vs plan 30 → 基底回退压缩件+告警；
    压缩件缺失 → 跳过该视频；帧率匹配 → 保持原片基底（全程 mock）
  - Step 3.5 入口闸：--subtitle-mode replace/erase-replace 进入字幕替换
    阶段，recognize 只到 Step 2 不进入；三模式单开压缩失败均硬中断

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_subtitle_union.py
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import audio_translate
import lipsync_units as lsu
import remote_client
import subtitle_union as subu
import video_translate as vt


def _plan(segments, frame_count=1500, fps=25.0):
    """构造最小合法字幕计划（plan-v1）。"""
    return {
        'version': 'plan-v1',
        'segments': segments,
        'analyze_frame_count': frame_count,
        'analyze_fps': fps,
        'analyze_size': [720, 1280],
    }


def _seg(sid, start, end):
    """1-based 含端字幕段。"""
    return {'segment_id': sid, 'start_frame': start, 'end_frame': end}


class TestNamingPaths(unittest.TestCase):
    """命名族：两位零填充、segment_id 权威名、erased 子目录。"""

    def test_fixed_filenames(self):
        seg_dir = Path('work/segments')
        self.assertEqual(subu.plan_path(seg_dir),
                         Path('work/segments/subtitle/subtitle-plan.json'))
        self.assertEqual(subu.plan_meta_path(seg_dir),
                         Path('work/segments/subtitle/'
                              'subtitle-plan.meta.json'))
        self.assertEqual(subu.source_srt_path(seg_dir),
                         Path('work/segments/subtitle/source.srt'))
        self.assertEqual(subu.style_meta_path(seg_dir),
                         Path('work/segments/subtitle/'
                              'subtitle-style-meta.json'))
        self.assertEqual(subu.union_manifest_path(seg_dir),
                         Path('work/segments/subtitle/union-manifest.json'))

    def test_container_two_digit_padding(self):
        seg_dir = Path('work/segments')
        self.assertEqual(subu.container_hd_path(seg_dir, 'v', 3),
                         Path('work/segments/subtitle/v_u03_hd.mp4'))
        self.assertEqual(subu.container_hd_path(seg_dir, 'v', 123),
                         Path('work/segments/subtitle/v_u123_hd.mp4'))
        self.assertEqual(
            subu.container_clip_path(seg_dir, 'en',
                                     'v_translated_en', 7),
            Path('work/segments/en/lipsync/v_translated_en_u07.mp4'))

    def test_segment_clip_and_erased(self):
        seg_dir = Path('work/segments')
        self.assertEqual(subu.segment_clip_path(seg_dir, 'seg-001'),
                         Path('work/segments/subtitle/seg-001.mp4'))
        self.assertEqual(
            subu.erased_segment_path(seg_dir, 'seg-001_erased.mp4'),
            Path('work/segments/subtitle/erased/seg-001_erased.mp4'))
        self.assertEqual(subu.erased_dir(seg_dir),
                         Path('work/segments/subtitle/erased'))


class TestLoadPlan(unittest.TestCase):
    """load_subtitle_plan：消费侧最小校验。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, payload) -> Path:
        p = self.dir / 'plan.json'
        p.write_text(json.dumps(payload), encoding='utf-8')
        return p

    def test_valid(self):
        plan, err = subu.load_subtitle_plan(self._write(_plan([_seg('s1', 1, 2)])))
        self.assertIsNone(err)
        self.assertEqual(plan['version'], 'plan-v1')

    def test_missing_file(self):
        plan, err = subu.load_subtitle_plan(self.dir / 'nope.json')
        self.assertIsNone(plan)
        self.assertIn('不存在', err)

    def test_bad_json(self):
        p = self.dir / 'bad.json'
        p.write_text('{not json', encoding='utf-8')
        plan, err = subu.load_subtitle_plan(p)
        self.assertIsNone(plan)
        self.assertIn('不可读', err)

    def test_wrong_version(self):
        plan, err = subu.load_subtitle_plan(self._write(
            {'version': 'plan-v2', 'segments': []}))
        self.assertIsNone(plan)
        self.assertIn('版本不受支持', err)

    def test_segments_not_list(self):
        payload = _plan([])
        payload['segments'] = {'a': 1}
        plan, err = subu.load_subtitle_plan(self._write(payload))
        self.assertIsNone(plan)
        self.assertIn('segments', err)

    def test_missing_analyze_key(self):
        payload = _plan([])
        del payload['analyze_fps']
        plan, err = subu.load_subtitle_plan(self._write(payload))
        self.assertIsNone(plan)
        self.assertIn('analyze_fps', err)

    def test_load_meta_missing_or_corrupt(self):
        self.assertIsNone(subu.load_plan_meta(self.dir / 'none.json'))
        bad = self.dir / 'bad.json'
        bad.write_text('{', encoding='utf-8')
        self.assertIsNone(subu.load_plan_meta(bad))


class TestPlanStaleness(unittest.TestCase):
    """plan_staleness_reason：口径版本 / 压缩件 md5 / 缺失损坏。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.video = self.dir / 'v_upload.mp4'
        self.video.write_bytes(b'video-bytes')
        self.meta_file = self.dir / 'meta.json'

    def tearDown(self):
        self._tmp.cleanup()

    def _write_meta(self, **overrides):
        subu.write_plan_meta(self.meta_file, self.video)
        meta = json.loads(self.meta_file.read_text(encoding='utf-8'))
        meta.update(overrides)
        self.meta_file.write_text(json.dumps(meta), encoding='utf-8')
        return meta

    def test_reusable_when_consistent(self):
        meta = self._write_meta()
        md5 = lsu.compute_file_md5(self.video)
        self.assertIsNone(
            subu.plan_staleness_reason(_plan([]), meta, md5))

    def test_write_meta_records_md5_and_version(self):
        meta = self._write_meta()
        self.assertEqual(meta['analyzer_version'],
                         subu.SUBTITLE_ANALYZER_VERSION)
        self.assertEqual(meta['compressed_video_md5'],
                         lsu.compute_file_md5(self.video))
        self.assertEqual(meta['compressed_video'], 'v_upload.mp4')

    def test_plan_none(self):
        self.assertEqual(subu.plan_staleness_reason(None, {}, None),
                         '计划缺失或不可读')

    def test_meta_missing(self):
        self.assertIn('指纹缺失',
                      subu.plan_staleness_reason(_plan([]), None, None))

    def test_version_changed(self):
        meta = self._write_meta(
            analyzer_version=subu.SUBTITLE_ANALYZER_VERSION + 1)
        reason = subu.plan_staleness_reason(_plan([]), meta, None)
        self.assertIn('分析口径版本变更', reason)

    def test_version_not_int(self):
        meta = self._write_meta(analyzer_version='1')
        self.assertIn('非法',
                      subu.plan_staleness_reason(_plan([]), meta, None))

    def test_md5_changed(self):
        meta = self._write_meta()
        reason = subu.plan_staleness_reason(_plan([]), meta, 'other-md5')
        self.assertEqual(reason, '压缩视频内容变更')

    def test_md5_not_checked_when_none(self):
        meta = self._write_meta()
        # 调用方不提供当前 md5 时只比口径版本（Step 3.5 复用序）
        self.assertIsNone(subu.plan_staleness_reason(_plan([]), meta, None))


class TestComputeUnionComponents(unittest.TestCase):
    """compute_union_components：区间并 / τ 合并 / 帧域闸 / 退化。"""

    def test_segment_union_and_split(self):
        plan = _plan([_seg('seg-001', 1, 11), _seg('seg-002', 101, 111)],
                     frame_count=1500)
        spans = [{'index': 0, 'f0': 0, 'f1': 30}]
        comps = subu.compute_union_components(plan, spans, 1500)
        self.assertEqual(len(comps), 2)
        first, second = comps
        # 1-based [1,11] → 0-based [0,10]，与 span [0,30] 重叠合并
        self.assertEqual((first['f0'], first['f1']), (0, 30))
        self.assertEqual(first['n_frames'], 31)
        self.assertEqual(first['clip_start_frame'], 1)
        self.assertEqual(first['segment_ids'], ['seg-001'])
        self.assertEqual(first['span_indices'], [0])
        self.assertTrue(first['has_segments'])
        # 段 [101,111] → 0-based [100,110]，与首分量间隙 69 帧 > τ 断开
        self.assertEqual((second['f0'], second['f1']), (100, 110))
        self.assertEqual(second['clip_start_frame'], 101)
        self.assertEqual(second['segment_ids'], ['seg-002'])
        self.assertEqual(second['span_indices'], [])
        self.assertTrue(second['has_segments'])

    def test_tau_merge_at_threshold(self):
        # 25fps 下 1.0s = 25 帧间隙；gap_frame = f0_next - f1_prev - 1
        plan = _plan([], frame_count=1500)
        spans = [{'index': 0, 'f0': 0, 'f1': 10},
                 {'index': 1, 'f0': 36, 'f1': 40}]  # 间隙 25
        comps = subu.compute_union_components(plan, spans, 1500)
        self.assertEqual(len(comps), 1)
        self.assertEqual((comps[0]['f0'], comps[0]['f1']), (0, 40))
        self.assertFalse(comps[0]['has_segments'])

    def test_tau_split_above_threshold(self):
        plan = _plan([], frame_count=1500)
        spans = [{'index': 0, 'f0': 0, 'f1': 10},
                 {'index': 1, 'f0': 37, 'f1': 40}]  # 间隙 26
        comps = subu.compute_union_components(plan, spans, 1500)
        self.assertEqual(len(comps), 2)

    def test_one_based_to_zero_based_single_frame(self):
        plan = _plan([_seg('s', 1, 1)], frame_count=100)
        comps = subu.compute_union_components(plan, [], 100)
        self.assertEqual((comps[0]['f0'], comps[0]['f1']), (0, 0))
        self.assertEqual(comps[0]['n_frames'], 1)
        self.assertEqual(comps[0]['clip_start_frame'], 1)

    def test_frame_domain_gate_rejects_diff_two(self):
        plan = _plan([_seg('s', 1, 2)], frame_count=1500)
        with self.assertRaises(ValueError) as ctx:
            subu.compute_union_components(plan, [], 1502)
        self.assertIn('1500', str(ctx.exception))
        self.assertIn('1502', str(ctx.exception))

    def test_frame_domain_gate_allows_diff_one(self):
        plan = _plan([_seg('s', 1, 2)], frame_count=1500)
        self.assertEqual(
            len(subu.compute_union_components(plan, [], 1501)), 1)

    def test_empty_segments_and_spans(self):
        plan = _plan([], frame_count=1500)
        self.assertEqual(subu.compute_union_components(plan, [], 1500), [])

    def test_empty_segments_only_spans(self):
        plan = _plan([], frame_count=1500)
        comps = subu.compute_union_components(
            plan, [{'index': 0, 'f0': 5, 'f1': 9}], 1500)
        self.assertEqual(len(comps), 1)
        self.assertFalse(comps[0]['has_segments'])
        self.assertEqual(comps[0]['span_indices'], [0])

    def test_empty_spans_only_segments(self):
        plan = _plan([_seg('s', 3, 6)], frame_count=1500)
        comps = subu.compute_union_components(plan, [], 1500)
        self.assertEqual(len(comps), 1)
        self.assertTrue(comps[0]['has_segments'])
        self.assertEqual(comps[0]['span_indices'], [])

    def test_reversed_segment_raises(self):
        plan = _plan([_seg('s', 9, 3)], frame_count=1500)
        with self.assertRaises(ValueError):
            subu.compute_union_components(plan, [], 1500)

    def test_missing_frame_count_raises(self):
        plan = _plan([])
        del plan['analyze_frame_count']
        with self.assertRaises(ValueError):
            subu.compute_union_components(plan, [], 1500)

    def test_build_manifest(self):
        plan = _plan([_seg('s', 1, 2)], frame_count=1500)
        comps = subu.compute_union_components(plan, [], 1500)
        manifest = subu.build_union_manifest(comps, 'fp-s', 'fp-l')
        self.assertEqual(manifest['plan_version'], 1)
        self.assertEqual(manifest['components'], comps)
        self.assertEqual(manifest['subtitle_plan_fingerprint'], 'fp-s')
        self.assertEqual(manifest['lipsync_plan_fingerprint'], 'fp-l')
        self.assertIn('archived_at', manifest)

    def test_segment_frame_range(self):
        self.assertEqual(subu.segment_frame_range(_seg('s', 5, 9)), (4, 8))


class TestContainerDrivingSpans(unittest.TestCase):
    """_container_driving_spans：容器帧域内完整驱动窗（镜像服务端窗过滤）。

    无完整窗的容器由调用方跳过口型生成（TBDub 整容器显式拒属内容事实非
    失败）；半重叠窗不算完整窗（计划/容器不匹配）。
    """

    def test_span_inside_container(self):
        spans = [{'index': 0, 'f0': 10, 'f1': 30, 'n_frames': 21}]
        got = vt._container_driving_spans(spans, 0, 40)
        self.assertEqual([s['index'] for s in got], [0])

    def test_no_span_in_container(self):
        # 容器 [100,139] 内无窗：一处全前、一处全后 → 空
        spans = [{'index': 0, 'f0': 0, 'f1': 20, 'n_frames': 21},
                 {'index': 1, 'f0': 200, 'f1': 220, 'n_frames': 21}]
        self.assertEqual(vt._container_driving_spans(spans, 100, 40), [])

    def test_half_overlap_not_complete(self):
        # 窗 [30,50] 与容器 [40,79] 半重叠 → 不算完整窗（服务端显式拒同口径）
        spans = [{'index': 0, 'f0': 30, 'f1': 50, 'n_frames': 21}]
        self.assertEqual(vt._container_driving_spans(spans, 40, 40), [])

    def test_n_frames_fallback(self):
        # 缺 n_frames 时按 f1-f0+1 推；窗口恰好贴容器两端算完整
        spans = [{'index': 0, 'f0': 5, 'f1': 14}]
        self.assertEqual(
            [s['index'] for s in vt._container_driving_spans(spans, 5, 10)],
            [0])

    def test_bad_span_raises(self):
        with self.assertRaises((KeyError, ValueError, TypeError)):
            vt._container_driving_spans([{'index': 0}], 0, 40)


class TestCutUnionContainers(unittest.TestCase):
    """cut_union_containers：t0=f0/25、n_frames、dst 命名、scale 透传。"""

    def test_calls_cut_hd_slice(self):
        calls = []

        def fake_cut_hd_slice(video_path, t0, n_frames, dst, scale_wh=None):
            calls.append((video_path, t0, n_frames, Path(dst), scale_wh))

        comps = [
            {'index': 0, 'f0': 0, 'f1': 24, 'n_frames': 25},
            {'index': 1, 'f0': 75, 'f1': 99, 'n_frames': 25},
        ]
        with mock.patch.object(subu.lsu, 'cut_hd_slice', fake_cut_hd_slice):
            out = subu.cut_union_containers(
                Path('v.mp4'), comps, Path('s/segments'), 'v',
                scale_wh=(1280, 720))
        self.assertEqual(len(out), 2)
        self.assertEqual(calls[0][1], 0.0)
        self.assertEqual(calls[1][1], 3.0)
        self.assertEqual(calls[0][2], 25)
        self.assertEqual(calls[0][3],
                         Path('s/segments/subtitle/v_u00_hd.mp4'))
        self.assertEqual(calls[0][4], (1280, 720))


class TestCutSegmentClips(unittest.TestCase):
    """cut_segment_clips：源网格直切（无 fps 滤镜 / 无 scale）、帧数钉死。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.video = self.dir / 'base.mp4'
        self.video.write_bytes(b'x')

    def tearDown(self):
        self._tmp.cleanup()

    def _cut(self, segments, fps=30.0, frames=None):
        """跑 cut_segment_clips；frames 为 count_video_frames 返回值序列。"""
        plan = _plan(segments)
        ff_calls = []

        def fake_ffmpeg(args):
            ff_calls.append(list(args))
            Path(args[-1]).write_bytes(b'x')  # 伪产物供补帧 os.replace

        count_calls = iter(frames or [999] * 100)
        with mock.patch.object(subu.lsu, '_run_ffmpeg', fake_ffmpeg), \
                mock.patch.object(subu.lsu, 'count_video_frames',
                                  lambda p: next(count_calls)):
            clips = subu.cut_segment_clips(
                self.video, plan, self.dir / 'segments', 'v', fps=fps)
        return clips, ff_calls

    def test_source_grid_direct_cut(self):
        clips, calls = self._cut([_seg('seg-001', 1, 11)],
                                 frames=[11])
        self.assertEqual(len(calls), 1)
        args = calls[0]
        self.assertEqual(args[args.index('-ss') + 1], '0.000000')
        self.assertEqual(args[args.index('-frames:v') + 1], '11')
        self.assertNotIn('-vf', args)           # 源网格直切：无 fps 滤镜
        self.assertNotIn('scale', ' '.join(args))
        self.assertIn('-an', args)
        self.assertEqual(clips[0], self.dir / 'segments' / 'subtitle'
                         / 'seg-001.mp4')

    def test_t0_uses_probed_fps(self):
        _, calls = self._cut([_seg('seg-001', 31, 40)], fps=30.0,
                             frames=[10])
        # (31-1)/30 = 1.0
        self.assertEqual(calls[0][calls[0].index('-ss') + 1], '1.000000')

    def test_multiple_segments_in_plan_order(self):
        clips, calls = self._cut(
            [_seg('seg-001', 1, 5), _seg('seg-002', 21, 25)],
            frames=[5, 5])
        self.assertEqual([c.name for c in clips],
                         ['seg-001.mp4', 'seg-002.mp4'])
        self.assertEqual(len(calls), 2)

    def test_invalid_segment_id_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._cut([_seg('a/b', 1, 2)], frames=[2])
        self.assertIn('segment_id', str(ctx.exception))

    def test_short_by_one_patches_head_clone(self):
        # 首遍实切 10 帧（声明 11）→ tpad 补头部 1 帧 → 终态 11
        _, calls = self._cut([_seg('seg-001', 1, 11)], frames=[10, 11])
        self.assertEqual(len(calls), 2)
        patch = calls[1]
        self.assertEqual(patch[patch.index('-vf') + 1],
                         'tpad=start_mode=clone:start_duration=0.033333')
        self.assertEqual(patch[patch.index('-frames:v') + 1], '11')

    def test_large_gap_fails(self):
        with self.assertRaises(RuntimeError) as ctx:
            self._cut([_seg('seg-001', 1, 11)], frames=[8])
        self.assertIn('补帧缺口异常', str(ctx.exception))

    def test_overlong_truncated(self):
        # 实切 12 帧（声明 11）→ 不做 tpad，直接 -frames:v 截断
        _, calls = self._cut([_seg('seg-001', 1, 11)], frames=[12, 11])
        self.assertEqual(len(calls), 2)
        self.assertNotIn('-vf', calls[1])
        self.assertEqual(calls[1][calls[1].index('-frames:v') + 1], '11')


class TestDeleteSubtitleProducts(unittest.TestCase):
    """delete_subtitle_products：只删 `_sub` 成片族（含旧报告）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_deletes_sub_products_only(self):
        video = self.dir / '1.mp4'
        sub = self.dir / '1_translated_en_sub.mp4'
        report = self.dir / '1_translated_en_sub.report.md'
        lipsync = self.dir / '1_translated_en_lipsync.mp4'
        for f in (sub, report, lipsync):
            f.write_bytes(b'x')

        def build_out(video_path, mux_source, code):
            return self.dir / f'1_translated_{code}.mp4'

        def build_sub(out_video):
            return out_video.with_name(out_video.stem + '_sub.mp4')

        deleted = subu.delete_subtitle_products(
            video, ['en'], build_out, build_sub)
        self.assertEqual(set(deleted), {sub, report})
        self.assertFalse(sub.exists())
        self.assertFalse(report.exists())
        self.assertTrue(lipsync.exists())


class TestFpsParameterization(unittest.TestCase):
    """build_cover_pieces / build_concat_filter 的 fps 参数化。"""

    def test_concat_filter_default_25(self):
        flt = lsu.build_concat_filter([{'kind': 'base', 'f0': 0, 'f1': 9}])
        self.assertTrue(flt.startswith('[0:v]fps=25,trim=start_frame=0'))

    def test_concat_filter_source_fps(self):
        flt = lsu.build_concat_filter(
            [{'kind': 'base', 'f0': 0, 'f1': 9}], fps=30.0)
        self.assertTrue(flt.startswith('[0:v]fps=30,trim=start_frame=0'))

    def test_concat_filter_non_integer_fps_precision(self):
        # 30000/1001 记法差需保留足量小数，防 CFR 微调长时间累积漂移
        flt = lsu.build_concat_filter(
            [{'kind': 'base', 'f0': 0, 'f1': 9}], fps=30000 / 1001)
        self.assertIn('fps=29.97002997,', flt)

    def test_cover_pieces_fps_is_noop(self):
        default = lsu.build_cover_pieces(100, [(10, 19)])
        withfps = lsu.build_cover_pieces(100, [(10, 19)], fps=30.0)
        self.assertEqual(default, withfps)


class TestSubtitleEraseCredential(unittest.TestCase):
    """_subtitle_erase_all_done：擦除结果凭据七形态防御解析。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.segments_dir = self.dir / 'segments'
        self.result = (self.segments_dir / subu.SUBTITLE_DIRNAME /
                       vt._SUBTITLE_ERASE_RESULT_FILENAME)
        self.result.parent.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, payload):
        self.result.write_text(json.dumps(payload), encoding='utf-8')

    @staticmethod
    def _entry(sid='seg-001', state='done', output='seg-001_erased.mp4'):
        return {'segment_id': sid, 'state': state, 'output': output}

    def test_all_done(self):
        self._write({'segments': [self._entry(), self._entry('seg-002')]})
        self.assertTrue(vt._subtitle_erase_all_done(
            self.segments_dir, {'seg-001', 'seg-002'}))

    def test_partial_failed(self):
        self._write({'segments': [
            self._entry(),
            self._entry('seg-002', state='failed', output=None)]})
        self.assertFalse(vt._subtitle_erase_all_done(
            self.segments_dir, {'seg-001', 'seg-002'}))

    def test_top_level_not_object(self):
        self._write([self._entry()])
        self.assertFalse(vt._subtitle_erase_all_done(
            self.segments_dir, {'seg-001'}))

    def test_segments_not_list(self):
        self._write({'segments': {'seg-001': 'done'}})
        self.assertFalse(vt._subtitle_erase_all_done(
            self.segments_dir, {'seg-001'}))

    def test_entry_missing_segment_id(self):
        self._write({'segments': [{'state': 'done', 'output': 'x.mp4'}]})
        self.assertFalse(vt._subtitle_erase_all_done(
            self.segments_dir, {'seg-001'}))

    def test_entry_missing_output(self):
        self._write({'segments': [{'segment_id': 'seg-001',
                                   'state': 'done'}]})
        self.assertFalse(vt._subtitle_erase_all_done(
            self.segments_dir, {'seg-001'}))

    def test_result_file_missing(self):
        self.assertFalse(vt._subtitle_erase_all_done(
            self.segments_dir, {'seg-001'}))

    def test_empty_expected_ids_is_true(self):
        self.assertTrue(vt._subtitle_erase_all_done(self.segments_dir, set()))


class TestSubtitleProductsReady(unittest.TestCase):
    """_subtitle_products_ready：全 done+成片 fresh→True；其余→False。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.video = self.dir / '1.mp4'
        self.video.write_bytes(b'v')
        self.segments_dir = vt.build_segments_dir(self.video)
        sub_dir = self.segments_dir / subu.SUBTITLE_DIRNAME
        sub_dir.mkdir(parents=True)
        self.plan = _plan([_seg('seg-001', 1, 10)], frame_count=120, fps=25.0)
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(self.plan), encoding='utf-8')
        subu.style_meta_path(self.segments_dir).write_text(
            '{}', encoding='utf-8')
        self.clip = sub_dir / 'seg-001.mp4'
        self.clip.write_bytes(b'c')
        self.out_video = vt.build_translated_output_path(
            self.video, self.video, 'en')
        self.out_video.write_bytes(b'o')
        self.lang_dir = self.segments_dir / vt.get_language_dir_name('en')
        self.lang_dir.mkdir()
        self.final_audio = self.lang_dir / vt.FINAL_AUDIO_FILENAME
        self.final_audio.write_bytes(b'a')
        self.render_ready = self.lang_dir / vt._RENDER_READY_SRT_FILENAME
        self.render_ready.write_bytes(b'1\n00:00:00,000 --> 00:00:01,000\n')
        self.product = vt.build_subtitle_output_path(self.out_video)
        self.product.write_bytes(b'p')
        for f in (self.video, subu.plan_path(self.segments_dir),
                  subu.style_meta_path(self.segments_dir), self.clip,
                  self.out_video, self.final_audio, self.render_ready):
            os.utime(f, (1000, 1000))
        os.utime(self.product, (2000, 2000))
        self.result = sub_dir / vt._SUBTITLE_ERASE_RESULT_FILENAME
        self._write_result([{'segment_id': 'seg-001', 'state': 'done',
                             'output': 'seg-001_erased.mp4'}])

    def tearDown(self):
        self._tmp.cleanup()

    def _write_result(self, entries):
        self.result.write_text(
            json.dumps({'segments': entries}), encoding='utf-8')

    def _ready(self, frames=120, **kwargs):
        info = {'width': 1280, 'height': 720, 'fps': 25.0,
                'nb_frames': frames}
        with mock.patch.object(vt.lsu, 'probe_video_stream',
                               lambda path: dict(info)):
            return vt._subtitle_products_ready(
                self.video, self.video, self.segments_dir, self.plan,
                ['en'], (1280, 720), 120, None, **kwargs)

    def test_ready_true(self):
        self.assertTrue(self._ready())

    def test_replace_mode_ignores_erase_credential(self):
        """replace（require_erase=False）不看段级擦除凭据；erase-replace 仍要求。"""
        self.result.unlink()  # 无擦除对账：erase-replace 判未就绪
        self.assertFalse(self._ready())
        self.assertTrue(self._ready(require_erase=False))

    def test_failed_credential_not_ready(self):
        self._write_result([{'segment_id': 'seg-001', 'state': 'failed',
                             'output': None}])
        self.assertFalse(self._ready())

    def test_product_missing_not_ready(self):
        self.product.unlink()
        self.assertFalse(self._ready())

    def test_product_stale_not_ready(self):
        os.utime(self.product, (500, 500))
        self.assertFalse(self._ready())

    def test_frame_mismatch_not_ready(self):
        self.assertFalse(self._ready(frames=118))


class TestAssembleAtomicWrite(unittest.TestCase):
    """装配产物原子落盘：失败不覆盖旧产物、临时件清理、成功才替换。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.base = self.dir / 'base.mp4'
        self.audio = self.dir / 'final.mp3'
        self.clip = self.dir / 'seg-001.mp4'
        for f in (self.base, self.audio, self.clip):
            f.write_bytes(b'x')
        self.product = self.dir / '1_translated_en_sub.mp4'
        self.product.write_bytes(b'OLD')
        self.missing = self.dir / 'missing'  # 不存在 → 跳过贴字分支

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _fake_ffmpeg(args):
        Path(args[-1]).write_bytes(b'concat')

    @staticmethod
    def _mux_ok(video, audio, out, **kw):
        Path(out).write_bytes(b'NEW')

    @staticmethod
    def _mux_fail(*args, **kwargs):
        raise RuntimeError('mock mux boom')

    def _assert_no_tmp(self):
        self.assertEqual(
            [p.name for p in self.dir.iterdir() if '.tmp.' in p.name], [])

    def _subtitle(self, mux, validate):
        with mock.patch.object(vt, '_run_ffmpeg', self._fake_ffmpeg), \
                mock.patch.object(vt, 'mux_audio_into_video', mux), \
                mock.patch.object(vt, '_validate_subtitle_output', validate):
            return vt._assemble_subtitle_video(
                self.base, self.audio, [self.clip], [(0, 9)], 120, 30.0,
                self.product, base_dims=(320, 240), use_gpu=False,
                render_ready_srt=self.missing,
                style_meta_src=self.missing, fonts_dir=self.missing,
                logo_png=None, logo_corner='br', logo_hold=60.0,
                logo_fade=1.0, logo_rest=2.0, logo_pop=True)

    def _union(self, mux, validate):
        with mock.patch.object(vt, '_run_ffmpeg', self._fake_ffmpeg), \
                mock.patch.object(vt, 'mux_audio_into_video', mux), \
                mock.patch.object(vt, '_validate_union_output', validate):
            return vt._assemble_union_video(
                self.base, self.audio, [self.clip], [(0, 9)], 120,
                self.product, target_wh=(320, 240), orig_dims=(320, 240),
                use_gpu=False, render_ready_srt=self.missing,
                style_meta_src=self.missing, fonts_dir=self.missing,
                logo_png=None, logo_corner='br', logo_hold=60.0,
                logo_fade=1.0, logo_rest=2.0, logo_pop=True)

    def test_subtitle_mux_failure_keeps_old_product(self):
        mtime = self.product.stat().st_mtime_ns
        reason = self._subtitle(self._mux_fail, lambda *a: None)
        self.assertIn('混音失败', reason)
        self.assertEqual(self.product.read_bytes(), b'OLD')
        self.assertEqual(self.product.stat().st_mtime_ns, mtime)
        self._assert_no_tmp()

    def test_subtitle_validation_failure_keeps_old_product(self):
        mtime = self.product.stat().st_mtime_ns
        reason = self._subtitle(self._mux_ok, lambda *a: '总帧数 100 != 120')
        self.assertEqual(reason, '总帧数 100 != 120')
        self.assertEqual(self.product.read_bytes(), b'OLD')
        self.assertEqual(self.product.stat().st_mtime_ns, mtime)
        self._assert_no_tmp()

    def test_subtitle_replace_failure_keeps_old_product(self):
        with mock.patch.object(Path, 'replace',
                               side_effect=OSError('locked')):
            reason = self._subtitle(self._mux_ok, lambda *a: None)
        self.assertIn('装配产物落盘替换失败', reason)
        self.assertEqual(self.product.read_bytes(), b'OLD')
        self._assert_no_tmp()

    def test_subtitle_success_replaces_product(self):
        reason = self._subtitle(self._mux_ok, lambda *a: None)
        self.assertIsNone(reason)
        self.assertEqual(self.product.read_bytes(), b'NEW')
        self._assert_no_tmp()

    def test_union_mux_failure_keeps_old_product(self):
        mtime = self.product.stat().st_mtime_ns
        reason = self._union(self._mux_fail, lambda *a: None)
        self.assertIn('混音失败', reason)
        self.assertEqual(self.product.read_bytes(), b'OLD')
        self.assertEqual(self.product.stat().st_mtime_ns, mtime)
        self._assert_no_tmp()

    def test_union_validation_failure_keeps_old_product(self):
        mtime = self.product.stat().st_mtime_ns
        reason = self._union(self._mux_ok, lambda *a: '总帧数 100 != 120')
        self.assertEqual(reason, '总帧数 100 != 120')
        self.assertEqual(self.product.read_bytes(), b'OLD')
        self.assertEqual(self.product.stat().st_mtime_ns, mtime)
        self._assert_no_tmp()

    def test_union_success_replaces_product(self):
        reason = self._union(self._mux_ok, lambda *a: None)
        self.assertIsNone(reason)
        self.assertEqual(self.product.read_bytes(), b'NEW')
        self._assert_no_tmp()


class TestSubtitleBaseFpsGate(unittest.TestCase):
    """Step 3.5 基底帧率域闸：不符回退压缩件；压缩件缺/不符跳过。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.video = self.dir / '1.mp4'
        self.video.write_bytes(b'v')
        self.compressed = vt.build_compressed_upload_path(self.video)
        self.segments_dir = vt.build_segments_dir(self.video)
        sub_dir = self.segments_dir / subu.SUBTITLE_DIRNAME
        sub_dir.mkdir(parents=True)
        self.plan = _plan([_seg('seg-001', 1, 10)], frame_count=120, fps=30.0)
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(self.plan), encoding='utf-8')
        subu.write_plan_meta(subu.plan_meta_path(self.segments_dir),
                             self.video)

    def tearDown(self):
        self._tmp.cleanup()

    def _probe_info(self, w, h, fps):
        return {'width': w, 'height': h, 'fps': fps, 'nb_frames': 120}

    def _run(self, infos):
        calls = []

        def fake_ready(video_path, base_video, *args, **kwargs):
            calls.append(Path(base_video))
            return True  # 就绪即结束本轮，不再切段/上传

        def fake_probe(path):
            name = Path(path).name
            if name not in infos:
                raise RuntimeError(f'意外 probe: {path}')
            return dict(infos[name])

        buf = io.StringIO()
        with mock.patch.object(remote_client, 'RemoteScriptClient',
                               lambda url: mock.Mock()), \
                mock.patch.object(audio_translate, '_load_task_id',
                                  lambda v, task_id_dir=None: 'task-1'), \
                mock.patch.object(audio_translate, '_compute_dest_dir',
                                  lambda v: 'remotejob'), \
                mock.patch.object(vt.lsu, 'probe_video_stream', fake_probe), \
                mock.patch.object(vt, '_subtitle_products_ready',
                                  fake_ready), \
                contextlib.redirect_stdout(buf):
            vt._run_subtitle_stage(
                {self.video: {'upload': self.video}}, [], ['en'],
                'http://mock')
        return calls, buf.getvalue()

    def test_ntsc_mismatch_falls_back_to_compressed(self):
        self.compressed.write_bytes(b'c')
        calls, output = self._run({
            self.video.name: self._probe_info(320, 240, 29.97),
            self.compressed.name: self._probe_info(1280, 720, 30.0),
        })
        self.assertEqual(calls, [self.compressed])
        self.assertIn('源帧率与字幕计划帧域不符', output)
        self.assertIn('以压缩件为基底', output)

    def test_compressed_missing_skips_video(self):
        calls, output = self._run({
            self.video.name: self._probe_info(320, 240, 29.97),
        })
        self.assertEqual(calls, [])
        self.assertIn('帧域无法对齐', output)
        self.assertIn('跳过该视频', output)

    def test_matching_domain_keeps_original_base(self):
        self.compressed.write_bytes(b'c')
        calls, output = self._run({
            self.video.name: self._probe_info(320, 240, 30.0),
            self.compressed.name: self._probe_info(1280, 720, 30.0),
        })
        self.assertEqual(calls, [self.video])
        self.assertNotIn('源帧率与字幕计划帧域不符', output)


class TestCredentialHygiene(unittest.TestCase):
    """上传失败 = 契约失约 → 硬中断不降级（2026-12-08 拍板）；不再清理退化轮凭据。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.video = self.dir / '1.mp4'
        self.video.write_bytes(b'v')
        self.segments_dir = vt.build_segments_dir(self.video)
        sub_dir = self.segments_dir / subu.SUBTITLE_DIRNAME
        sub_dir.mkdir(parents=True)
        self.plan = _plan([_seg('seg-001', 1, 10)], frame_count=120, fps=30.0)
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(self.plan), encoding='utf-8')
        subu.write_plan_meta(subu.plan_meta_path(self.segments_dir),
                             self.video)
        self.clip = sub_dir / 'seg-001.mp4'
        self.clip.write_bytes(b'c')
        self.result = sub_dir / vt._SUBTITLE_ERASE_RESULT_FILENAME
        self.result.write_text(json.dumps({'segments': [
            {'segment_id': 'seg-001', 'state': 'done',
             'output': 'seg-001_erased.mp4'}]}), encoding='utf-8')

    def tearDown(self):
        self._tmp.cleanup()

    def test_subtitle_stage_upload_failure_raises(self):
        """计划上传失败 = 字幕服务不可达/契约失约 → 硬中断（不降级跳过擦除）。"""
        class FailingClient:
            def __init__(self, url):
                pass

            def upload(self, *args, **kwargs):
                raise RuntimeError('net down')

        info = {'width': 320, 'height': 240, 'fps': 30.0, 'nb_frames': 120}
        with mock.patch.object(remote_client, 'RemoteScriptClient',
                               FailingClient), \
                mock.patch.object(audio_translate, '_load_task_id',
                                  lambda v, task_id_dir=None: 'task-1'), \
                mock.patch.object(audio_translate, '_compute_dest_dir',
                                  lambda v: 'remotejob'), \
                mock.patch.object(vt.lsu, 'probe_video_stream',
                                  lambda p: dict(info)), \
                mock.patch.object(vt.subu, 'cut_segment_clips',
                                  lambda *a, **k: [self.clip]), \
                mock.patch.object(vt, '_subtitle_products_ready',
                                  lambda *a, **k: False), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(vt.ClientFatalError) as cm:
                vt._run_subtitle_stage(
                    {self.video: {'upload': self.video}}, [], ['en'],
                    'http://mock')
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('上传失败', cm.exception.message)

    def test_union_prepare_upload_failure_raises(self):
        """并集容器上传失败 = 字幕服务不可达/契约失约 → 硬中断（不退化纯口型）。"""
        class FlakyClient:
            def __init__(self):
                self.uploads = 0

            def upload(self, local, task_id=None, dest_path=None, **kwargs):
                self.uploads += 1
                if self.uploads == 1:
                    return  # 计划补传成功
                raise RuntimeError('net down')

            def list_files(self, task_id, sub_dir=None, **kwargs):
                return {'items': []}

            def delete_files(self, *args, **kwargs):
                pass

        spans = [{'index': 0, 'f0': 0, 'f1': 9}]
        plan = {'analysis': {'n_total_frames': 120},
                'payload_fingerprint': 'fp-l'}
        with mock.patch.object(vt.subu, 'cut_union_containers',
                               lambda *a, **k: []), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(vt.ClientFatalError) as cm:
                vt._union_prepare(
                    FlakyClient(), 'task-1', 'remotejob', self.video,
                    self.segments_dir, plan, spans, (1280, 720), (320, 240))
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('上传失败', cm.exception.message)


class TestSubtitleContractHardInterrupt(unittest.TestCase):
    """2026-12-08 拍板：显式 --subtitle-mode 字幕链前置失约 = 硬中断不降级；
    零检出（内容事实）仍降级。共 14 例：
    - 预分析（C1/R3/R6①③）：客户端初始化失败、逐视频分析失败带底层详情、
      skipped 计划缺失补跑、skipped 陈旧计划补跑、skipped 计划+分析源双缺
      中断、skipped 计划有效维持跳过（6）
    - 消费段单开（C3/R2/R6②）：计划不可用/陈旧中断、零检出降级、客户端
      构造失败中断、远程擦除任务失败中断（5）
    - 双开并集（C3/R2）：计划不可用/陈旧中断、零检出降级（3）
    - 上传失败契约失约中断见 TestCredentialHygiene（2 例，另计）
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.video = self.dir / '1' / '1.mp4'
        self.video.parent.mkdir()
        self.video.write_bytes(b'v')
        self.segments_dir = vt.build_segments_dir(self.video)
        (self.segments_dir / subu.SUBTITLE_DIRNAME).mkdir(parents=True)
        self.upload = self.video.parent / '1_upload.mp4'
        self.upload.write_bytes(b'u')

    def tearDown(self):
        self._tmp.cleanup()

    def _patches(self, client):
        return (
            mock.patch.object(remote_client, 'RemoteScriptClient',
                              lambda url: client if not callable(client)
                              else client(url)),
            mock.patch.object(audio_translate, '_load_task_id',
                              lambda v, task_id_dir=None: 'task-1'),
            mock.patch.object(audio_translate, '_compute_dest_dir',
                              lambda v: 'job'),
            mock.patch.object(audio_translate, '_save_task_id_all',
                              lambda *a, **k: None),
        )

    def _run_stage(self, client, buf):
        p1, p2, p3, p4 = self._patches(client)
        with p1, p2, p3, p4, contextlib.redirect_stdout(buf):
            vt._run_subtitle_stage(
                {self.video: {'upload': self.upload}}, [], ['en'],
                'http://mock')

    # ── C3 消费侧：计划不可用 / 陈旧 → 硬中断 ──────────────
    def test_run_stage_plan_missing_raises(self):
        buf = io.StringIO()
        with self.assertRaises(vt.ClientFatalError) as cm:
            self._run_stage(mock.Mock(), buf)
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('字幕计划不可用', cm.exception.message)

    def test_run_stage_plan_stale_raises(self):
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(_plan([_seg('seg-001', 1, 10)])), encoding='utf-8')
        # 无 sidecar meta → plan_staleness_reason 判「存档指纹缺失」
        buf = io.StringIO()
        with self.assertRaises(vt.ClientFatalError) as cm:
            self._run_stage(mock.Mock(), buf)
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('陈旧', cm.exception.message)

    def test_run_stage_zero_detection_still_degrades(self):
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(_plan([])), encoding='utf-8')
        buf = io.StringIO()
        # 零检出 = 内容事实，不抛错、降级跳过
        self._run_stage(mock.Mock(), buf)
        out = buf.getvalue()
        self.assertIn('零检出', out)
        self.assertIn('跳过字幕替换', out)

    # ── C3 双开并集：计划不可用 / 陈旧 → 硬中断；零检出降级 ──
    def _union(self, buf):
        plan = {'analysis': {'n_total_frames': 120}}
        with contextlib.redirect_stdout(buf):
            return vt._union_prepare(
                mock.Mock(), 'task-1', 'job', self.video, self.segments_dir,
                plan, [], (1280, 720), (320, 240))

    def test_union_plan_missing_raises(self):
        with self.assertRaises(vt.ClientFatalError) as cm:
            self._union(io.StringIO())
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('字幕计划不可用', cm.exception.message)

    def test_union_plan_stale_raises(self):
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(_plan([_seg('seg-001', 1, 10)])), encoding='utf-8')
        with self.assertRaises(vt.ClientFatalError) as cm:
            self._union(io.StringIO())
        self.assertIn('陈旧', cm.exception.message)

    def test_union_zero_detection_degrades_to_none(self):
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(_plan([])), encoding='utf-8')
        buf = io.StringIO()
        self.assertIsNone(self._union(buf))
        self.assertIn('零检出', buf.getvalue())

    # ── R6② 消费段服务不可达 → 硬中断 ──
    def _run_stage_with(self, client, ready_plan=True):
        """跑到 _run_subtitle_stage 外层；ready_plan 写有效计划。"""
        if ready_plan:
            subu.plan_path(self.segments_dir).write_text(
                json.dumps(_plan([_seg('seg-001', 1, 10)])), encoding='utf-8')
            subu.write_plan_meta(
                subu.plan_meta_path(self.segments_dir), self.video)
        info = {'width': 320, 'height': 240, 'fps': 25.0, 'nb_frames': 120}
        buf = io.StringIO()
        p1, p2, p3, p4 = self._patches(client)
        with p1, p2, p3, p4, \
                mock.patch.object(vt.lsu, 'probe_video_stream',
                                  lambda p: dict(info)), \
                mock.patch.object(vt, '_subtitle_products_ready',
                                  lambda *a, **k: False), \
                contextlib.redirect_stdout(buf):
            vt._run_subtitle_stage(
                {self.video: {'upload': self.upload}}, [], ['en'],
                'http://mock')

    def test_run_stage_client_init_failure_raises(self):
        def boom(url):
            raise ConnectionError('Errno 101 NameResolutionError')

        with self.assertRaises(vt.ClientFatalError) as cm:
            self._run_stage_with(boom, ready_plan=False)
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('初始化失败', cm.exception.message)

    def test_run_stage_erase_task_failure_raises(self):
        class EraseFailClient:
            def upload(self, *a, **k):
                return {}

            def run(self, *a, **k):
                return {}

            def wait(self, *a, **k):
                return {'status': 'failed', 'return_code': 1}

        with mock.patch.object(vt.subu, 'cut_segment_clips',
                               lambda *a, **k: [self.upload]):
            with self.assertRaises(vt.ClientFatalError) as cm:
                self._run_stage_with(lambda url: EraseFailClient())
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('擦除', cm.exception.message)

    # ── C1 预分析：客户端初始化失败 / 逐视频分析失败 → 硬中断 ──
    def test_prepare_client_init_failure_raises(self):
        def boom(url):
            raise RuntimeError('init down')

        buf = io.StringIO()
        p1, p2, p3, p4 = self._patches(boom)
        with p1, p2, p3, p4, contextlib.redirect_stdout(buf):
            with self.assertRaises(vt.ClientFatalError) as cm:
                vt._subtitle_prepare_stage(
                    {self.video: {'upload': self.upload}}, [], 'http://mock')
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('初始化失败', cm.exception.message)

    def test_prepare_analysis_failure_raises_with_detail(self):
        class FailingClient:
            def upload(self, *a, **k):
                raise ConnectionError('Errno 101 NameResolutionError')

            def task_exists(self, task_id):
                return True

        buf = io.StringIO()
        p1, p2, p3, p4 = self._patches(lambda url: FailingClient())
        with p1, p2, p3, p4, contextlib.redirect_stdout(buf):
            with self.assertRaises(vt.ClientFatalError) as cm:
                vt._subtitle_prepare_stage(
                    {self.video: {'upload': self.upload}}, [], 'http://mock')
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        # 底层异常全文进错误信息（让用户看出哪个服务没起）
        self.assertIn('Errno 101', cm.exception.message)
        self.assertIn('1.mp4', cm.exception.message)

    # ── C2 续跑恢复：skipped 视频计划缺失 → 补跑（不再静默跳过） ──
    def test_prepare_skipped_missing_plan_attempts_analysis(self):
        calls = []

        class RecordingClient:
            def upload(self, *a, **k):
                calls.append(a)
                raise ConnectionError('net down')

            def task_exists(self, task_id):
                return True

        # skipped 视频（无 video_data 上传件）；分析源用压缩件
        vt.build_compressed_upload_path(self.video).write_bytes(b'c')
        buf = io.StringIO()
        p1, p2, p3, p4 = self._patches(lambda url: RecordingClient())
        with p1, p2, p3, p4, contextlib.redirect_stdout(buf):
            with self.assertRaises(vt.ClientFatalError):
                vt._subtitle_prepare_stage(
                    {}, [self.video], 'http://mock')
        self.assertTrue(calls, '计划缺失的 skipped 视频应尝试补跑分析，不得静默跳过')

    # ── R6① skipped + 计划缺失 + 分析源缺失 → E_SUBTITLE 兜底中断 ──
    def test_prepare_skipped_plan_and_source_missing_raises(self):
        # 不建压缩件、不建计划：_subtitle_analyze_source 返回缺失路径
        buf = io.StringIO()
        p1, p2, p3, p4 = self._patches(lambda url: mock.Mock())
        with p1, p2, p3, p4, contextlib.redirect_stdout(buf):
            with self.assertRaises(vt.ClientFatalError) as cm:
                vt._subtitle_prepare_stage({}, [self.video], 'http://mock')
        self.assertEqual(cm.exception.code, 'E_SUBTITLE')
        self.assertIn('分析源缺失', cm.exception.message)

    # ── R6③ 陈旧计划（sidecar 缺失）→ 补跑，不静默跳过 ──
    def test_prepare_skipped_stale_plan_attempts_analysis(self):
        # 计划在位但无 sidecar meta → plan_staleness_reason 非 None（陈旧）
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(_plan([_seg('seg-001', 1, 10)])), encoding='utf-8')
        vt.build_compressed_upload_path(self.video).write_bytes(b'c')
        calls = []

        class RecordingClient:
            def upload(self, *a, **k):
                calls.append(a)
                raise ConnectionError('net down')

            def task_exists(self, task_id):
                return True

        buf = io.StringIO()
        p1, p2, p3, p4 = self._patches(lambda url: RecordingClient())
        with p1, p2, p3, p4, contextlib.redirect_stdout(buf):
            with self.assertRaises(vt.ClientFatalError):
                vt._subtitle_prepare_stage({}, [self.video], 'http://mock')
        self.assertTrue(calls, '陈旧计划的 skipped 视频应补跑分析，不得静默跳过')

    def test_prepare_skipped_with_valid_plan_skips(self):
        subu.plan_path(self.segments_dir).write_text(
            json.dumps(_plan([_seg('seg-001', 1, 10)])), encoding='utf-8')
        # 计划在位且有效（R3 新口径：陈旧也要补跑）——写 sidecar 使非陈旧
        subu.write_plan_meta(subu.plan_meta_path(self.segments_dir), self.video)
        calls = []

        class RecordingClient:
            def upload(self, *a, **k):
                calls.append(a)

            def task_exists(self, task_id):
                return True

        buf = io.StringIO()
        p1, p2, p3, p4 = self._patches(lambda url: RecordingClient())
        with p1, p2, p3, p4, contextlib.redirect_stdout(buf):
            effective = vt._subtitle_prepare_stage(
                {}, [self.video], 'http://mock')
        self.assertEqual(effective, {})
        self.assertEqual(calls, [], '计划在位的 skipped 视频维持跳过，不发起上传')


class _TempVideoCaseMixin:
    """每个视频独立目录 + 空 mp4 占位（压缩/探测前不读内容）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.video = Path(self._tmp.name) / '1' / '1.mp4'
        self.video.parent.mkdir()
        self.video.write_bytes(b'x')

    def tearDown(self):
        self._tmp.cleanup()


class TestSubtitleCompressFailureInterrupt(_TempVideoCaseMixin, unittest.TestCase):
    """--subtitle-mode 任一模式非 --lipsync 形态：字幕分析源压缩失败 = 前置失约
    → 硬中断（不退回原片）。"""

    def test_single_subtitle_mode_compress_failure_raises(self):
        def boom(src, out, **kw):
            raise RuntimeError('ffmpeg encode failed')

        for mode in ('replace', 'erase-replace', 'recognize'):
            with self.subTest(mode=mode):
                with mock.patch.object(vt, 'compress_video_for_upload', boom), \
                        mock.patch.object(vt, 'detect_gpu_available',
                                          lambda: False), \
                        mock.patch.object(vt.lsu, 'probe_video_stream',
                                          side_effect=RuntimeError('no probe')), \
                        contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(vt.ClientFatalError) as cm:
                        vt.process_video_pipeline(
                            [self.video], ['en'], 'http://mock',
                            stop_after_translation=True,
                            subtitle_mode=mode)
                self.assertEqual(cm.exception.code, 'E_SUBTITLE')
                self.assertIn('压缩失败', cm.exception.message)


class TestSubtitleModeStep35Entry(unittest.TestCase):
    """Step 3.5 入口闸：仅 replace/erase-replace 进入；recognize 只到 Step 2。"""

    def _calls_for(self, mode):
        calls = []

        def fake_stage(*args, **kwargs):
            calls.append(kwargs)

        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(vt, 'detect_gpu_available', lambda: False), \
                mock.patch.object(vt, '_run_subtitle_stage', fake_stage):
            vt.process_video_pipeline(
                [], ['en'], 'http://mock', subtitle_mode=mode)
        return calls

    def test_recognize_skips_step35(self):
        self.assertEqual(self._calls_for('recognize'), [])

    def test_replace_modes_enter_step35_with_mode(self):
        for mode in ('replace', 'erase-replace'):
            with self.subTest(mode=mode):
                calls = self._calls_for(mode)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0].get('subtitle_mode'), mode)


class TestEntryFatalErrorPrint(unittest.TestCase):
    """三入口对 ClientFatalError 打印 `>>> ERROR: E_xxx | ...` 并非零退出。"""

    def test_main_prints_error_code_and_exits_nonzero(self):
        def boom(*a, **k):
            raise vt.ClientFatalError('E_SUBTITLE', '字幕链前置失败（测试）')

        buf = io.StringIO()
        with mock.patch.object(vt, 'resolve_server',
                               lambda local=False: 'http://mock'), \
                mock.patch.object(vt, 'process_video_pipeline', boom), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as se:
                with tempfile.TemporaryDirectory() as tmp:
                    video = Path(tmp) / '1' / '1.mp4'
                    video.parent.mkdir()
                    video.write_bytes(b'x')
                    with mock.patch.object(
                            sys, 'argv', ['vt', str(video), '--local']):
                        vt.main()
        self.assertNotEqual(se.exception.code, 0)
        self.assertIn('>>> ERROR: E_SUBTITLE', buf.getvalue())

    def test_basic_entry_prints_error_code_and_exits_nonzero(self):
        import video_translate_basic as vtb

        def boom(*a, **k):
            raise vt.ClientFatalError('E_SUBTITLE', '字幕链前置失败（测试）')

        buf = io.StringIO()
        with mock.patch.object(vtb, 'resolve_server',
                               lambda local=False: 'http://mock'), \
                mock.patch.object(vtb, 'process_video_pipeline', boom), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as se:
                with tempfile.TemporaryDirectory() as tmp:
                    video = Path(tmp) / '1' / '1.mp4'
                    video.parent.mkdir()
                    video.write_bytes(b'x')
                    with mock.patch.object(
                            sys, 'argv', ['vtb', str(video)]):
                        vtb.main()
        self.assertNotEqual(se.exception.code, 0)
        self.assertIn('>>> ERROR: E_SUBTITLE', buf.getvalue())

    def test_batch_entry_prints_error_code_and_exits_nonzero(self):
        import batch_video_translate as bvt

        def boom(*a, **k):
            raise vt.ClientFatalError('E_SUBTITLE', '字幕链前置失败（测试）')

        buf = io.StringIO()
        # batch 入口在 process_video_pipeline 内部用函数级 import，
        # patch 掉模块属性即拦截调用并抛致命错误；resolve_server 也须打
        # batch 自己的模块级名（避免真连调度器挂起）
        with mock.patch.object(bvt, 'resolve_server',
                               lambda local=False: 'http://mock'), \
                mock.patch.object(vt, 'process_video_pipeline', boom), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as se:
                with tempfile.TemporaryDirectory() as tmp:
                    video = Path(tmp) / '1' / '1.mp4'
                    video.parent.mkdir()
                    video.write_bytes(b'x')
                    with mock.patch.object(sys, 'argv', ['batch', tmp, '--local']):
                        bvt.main()
        self.assertNotEqual(se.exception.code, 0)
        self.assertIn('>>> ERROR: E_SUBTITLE', buf.getvalue())


class TestSubtitleErrorDoc(unittest.TestCase):
    """错误代码说明.md 收录 E_SUBTITLE 且写明零检出仍降级。"""

    def test_doc_has_subtitle_code(self):
        doc = (Path(__file__).resolve().parent.parent /
               '错误代码说明.md').read_text(encoding='utf-8')
        self.assertIn('`E_SUBTITLE`', doc)
        self.assertIn('硬中断不降级', doc)
        self.assertIn('零检出', doc)


if __name__ == '__main__':
    unittest.main(verbosity=2)