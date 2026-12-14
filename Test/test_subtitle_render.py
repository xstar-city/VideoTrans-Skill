#!/usr/bin/env python3
"""subtitle_render 单测（自包含可直跑）。

覆盖（离线部分不跑 ffmpeg；烧录/装配部分跑真 ffmpeg，自造纯色视频）：
- parse_srt / load_style_meta 解析与校验
- anchor_for_cue 条目↔轨迹时间重叠匹配、联合包络、±1 帧容差、退化盒、
  scale、包络 ± buffer 外扩（擦除掩蔽）
- 字体解析：静态优先 / VF 字重挂载 / 缺字形回退告警 / 目录兜底
- 排版：包络高均分 / 宽度自然舒展换行 / 行数上限收缩下限 / 复杂脚本整段
- 字号统一（2026-12-14 裁决）：uniform_font_px 最小值口径 / 短长 cue
  同字号 / 旧行为半档跳变固化 / force_px 渲染路径
- 擦除掩蔽显示窗外延：_extend_cue_windows 时间外扩与相邻对分钳制
- 渲染层：全帧尺寸 / 水平画面居中 / 垂直底对齐包络底 / 填充色
- burn_subtitles：帧数保持 / 时间窗精确 / 音轨透传 / 空文本与无轨迹告警
- assemble_subtitled_video：铺段拼接 + 跨段 cue 双段各烧
- assemble_splice_subtitled：原片基底 + 擦除段替换 + 贴字 + logo 链兼容

跑法（前置：wheel 已随包安装，见 requirements.txt / 字幕渲染接入说明.md：
    pip install -r requirements.txt）：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_subtitle_render.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CLIENT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CLIENT_ROOT))

import subtitle_render as sr

# 字体包（字幕服务 fonts/，只读；缺目录时字体相关用例跳过）
FONT_DIR = Path('D:/Code/VideoStudio/05-字幕与语言/subtitle-removal-refs/MiniMax-Remover/fonts')
HAVE_FONTS = FONT_DIR.is_dir() and (FONT_DIR / 'NotoSansSC-VF.ttf').is_file()

# 分析分辨率 640x360（与测试视频同尺寸，scale=1）；轨迹 t-001 =
# 全局 1.0s~2.0s（帧 26~50 @25fps），包络底 y1=336
META = {
    'version': 'style-meta-v1',
    'video_fingerprint': 'test0000000',
    'analyze_size': [640, 360],
    'analyze_fps': 25.0,
    'render_rules': {},
    'fonts': [
        {'file': 'NotoSansSC-VF.ttf', 'variable': True,
         'weights': ['Regular', 'Medium', 'Bold'], 'scripts': ['cjk']},
        {'file': 'NotoSans-Regular.ttf', 'variable': True,
         'weights': ['Regular', 'Medium', 'Bold'],
         'scripts': ['latin', 'fallback']},
    ],
    'tracks': [
        {'track_id': 't-001', 'start_frame': 26, 'end_frame': 50,
         'envelope': [200.0, 440.0, 300.0, 336.0], 'text': '原文',
         'style': {'px_height': 40.0, 'stroke_px': 3.0, 'weight': 'regular',
                   'color': '#FFFFFF', 'stroke_color': '#101010'}},
    ],
}

SRT_1 = "1\n00:00:01,000 --> 00:00:02,000\n你好世界\n"


def make_renderer(meta=None, w=640, h=360, fonts_dir=FONT_DIR):
    return sr.SubtitleLayerRenderer(meta or META, w, h, fonts_dir)


def run_ffmpeg_ok(args):
    r = subprocess.run(['ffmpeg', '-y', *args], stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, text=True,
                       encoding='utf-8', errors='ignore')
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {(r.stderr or '')[-300:]}")


def make_video(path, w=640, h=360, dur=4.0, color='0x204060', fps=25,
               frames=None, audio=False):
    """造纯色 CFR 测试视频（可选正弦音轨 / 钉死帧数）。"""
    args = ['-f', 'lavfi',
            '-i', f'color=c={color}:s={w}x{h}:d={dur:g}:r={fps}']
    if audio:
        args += ['-f', 'lavfi',
                 '-i', f'sine=frequency=440:duration={dur:g}']
    args += ['-c:v', 'libx264', '-pix_fmt', 'yuv420p']
    if frames is not None:
        args += ['-frames:v', str(frames)]
    if audio:
        args += ['-c:a', 'aac', '-shortest']
    else:
        args += ['-an']
    run_ffmpeg_ok([*args, str(path)])


def grab_frame(video, t, out_png):
    run_ffmpeg_ok(['-ss', f'{t:.3f}', '-i', str(video),
                   '-frames:v', '1', str(out_png)])


def ink_brightness(video, t, tmp, region=(240, 400, 285, 340)):
    """抽 t 时刻帧，扫描字幕区是否有亮墨迹；返回最大亮度值。"""
    fr = Path(tmp) / f'frame_{t:.2f}.png'
    grab_frame(video, t, fr)
    from PIL import Image
    im = Image.open(fr).convert('RGB')
    x0, x1, y0, y1 = region
    best = 0
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 3):
            px = im.getpixel((x, y))
            best = max(best, min(px))
    return best


# ============================================================
# 离线：解析与校验
# ============================================================

class TestParseSrt(unittest.TestCase):

    def test_normal(self):
        entries = sr.parse_srt(SRT_1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['index'], 1)
        self.assertEqual(entries[0]['start_ms'], 1000)
        self.assertEqual(entries[0]['end_ms'], 2000)
        self.assertEqual(entries[0]['text'], '你好世界')

    def test_crlf_bom_multiline(self):
        text = ("\ufeff1\r\n00:00:00,500 --> 00:00:01,000\r\n第一行\r\n第二行\r\n\r\n"
                "2\r\n00:00:02,000 --> 00:00:03,500\r\nsecond\r\n")
        entries = sr.parse_srt(text)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]['text'], '第一行\n第二行')
        self.assertEqual(entries[1]['start_ms'], 2000)
        self.assertEqual(entries[1]['end_ms'], 3500)

    def test_empty(self):
        self.assertEqual(sr.parse_srt(''), [])

    def test_index_disorder_rejected(self):
        with self.assertRaises(ValueError):
            sr.parse_srt("2\n00:00:01,000 --> 00:00:02,000\nx\n")

    def test_tolerant_time_forms(self):
        # 服务端 core._parse_srt 同口径容错：1 位小时、1~2 位毫秒右补零
        # （",5" = 500ms）、时间行尾随内容（位置属性）
        text = "1\n0:00:01,5 --> 0:00:02,5\n容忍形态\n"
        entries = sr.parse_srt(text)
        self.assertEqual(entries[0]['start_ms'], 1500)
        self.assertEqual(entries[0]['end_ms'], 2500)
        text2 = "1\n00:00:01,000 --> 00:00:02,000 X1:100 X2:200\n尾随\n"
        entries2 = sr.parse_srt(text2)
        self.assertEqual(entries2[0]['start_ms'], 1000)
        self.assertEqual(entries2[0]['end_ms'], 2000)

    def test_bad_time_rejected(self):
        with self.assertRaises(ValueError):
            sr.parse_srt("1\n00:00:01 --> 00:00:02\nx\n")


class TestLoadStyleMeta(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_dict_rules_defaults_filled(self):
        meta = sr.load_style_meta(META)
        self.assertEqual(meta['render_rules']['font_size_ratio'], 0.8)
        self.assertEqual(meta['render_rules']['wrap_width_ratio'], 0.9)
        self.assertEqual(meta['render_rules']['max_lines'], 2)
        self.assertEqual(meta['render_rules']['min_font_ratio'], 0.6)
        self.assertEqual(meta['render_rules']['line_leading'], 1.2)
        # 原 dict 不被改动
        self.assertEqual(META['render_rules'], {})

    def test_from_json_file(self):
        p = self.dir / 'meta.json'
        p.write_text(json.dumps(META, ensure_ascii=False), encoding='utf-8')
        meta = sr.load_style_meta(p)
        self.assertEqual(meta['version'], 'style-meta-v1')
        self.assertEqual(len(meta['tracks']), 1)

    def test_bad_version_rejected(self):
        with self.assertRaises(ValueError):
            sr.load_style_meta({'version': 'style-meta-v0', 'analyze_size': [1, 2],
                                'tracks': []})

    def test_missing_tracks_rejected(self):
        with self.assertRaises(ValueError):
            sr.load_style_meta({'version': 'style-meta-v1',
                                'analyze_size': [640, 360]})

    def test_malformed_track_rejected(self):
        bad = json.loads(json.dumps(META))
        bad['tracks'][0].pop('envelope')
        with self.assertRaises(ValueError):
            sr.load_style_meta(bad)

    def test_missing_fps_rejected(self):
        # analyze_fps 缺失/非正显式拒（静默兜 25 会把 30fps 源时间轴错位）
        for bad_val in (None, 0, -25, 'x'):
            bad = json.loads(json.dumps(META))
            if bad_val is None:
                del bad['analyze_fps']
            else:
                bad['analyze_fps'] = bad_val
            with self.assertRaises(ValueError):
                sr.load_style_meta(bad)

    def test_unreadable_file_rejected(self):
        with self.assertRaises(ValueError):
            sr.load_style_meta(self.dir / 'nope.json')


# ============================================================
# 离线：条目 ↔ 轨迹锚
# ============================================================

class TestAnchorForCue(unittest.TestCase):

    def test_basic_match(self):
        r = make_renderer()
        anchor = r.anchor_for_cue(
            {'index': 1, 'start_ms': 1000, 'end_ms': 2000, 'text': 'x'})
        self.assertIsNotNone(anchor)
        box, style = anchor
        # 擦除掩蔽：包络 ± buffer（x 20 / y 15）× scale(1)
        self.assertEqual(box, (180.0, 285.0, 460.0, 351.0))
        self.assertEqual(style['px_height'], 40.0)

    def test_no_overlap_returns_none(self):
        r = make_renderer()
        self.assertIsNone(r.anchor_for_cue(
            {'index': 1, 'start_ms': 3000, 'end_ms': 4000, 'text': 'x'}))

    def test_one_frame_tolerance(self):
        # tol = 40ms：cue 2.02~2.04s 与轨迹尾 2.0s 差 20ms → 仍命中
        r = make_renderer()
        anchor = r.anchor_for_cue(
            {'index': 1, 'start_ms': 2020, 'end_ms': 2040, 'text': 'x'})
        self.assertIsNotNone(anchor)
        # 2.1s 起（超 1 帧容差）→ 不命中
        self.assertIsNone(r.anchor_for_cue(
            {'index': 1, 'start_ms': 2100, 'end_ms': 2200, 'text': 'x'}))

    def test_stacked_union_envelope(self):
        meta = json.loads(json.dumps(META))
        meta['tracks'].append({
            'track_id': 't-002', 'start_frame': 30, 'end_frame': 45,
            'envelope': [180.0, 500.0, 250.0, 290.0], 'text': '上行',
            'style': None})
        r = make_renderer(meta)
        box, style = r.anchor_for_cue(
            {'index': 1, 'start_ms': 1100, 'end_ms': 1600, 'text': 'x'})
        # 联合包络：x [180,500]、y [250,336]（未外扩前）；擦除掩蔽外扩
        # buffer 后 x [160,520]、y [235,351]
        self.assertEqual(box, (160.0, 235.0, 520.0, 351.0))
        # style 取首个带 style 的轨迹（t-001 有、t-002 无）
        self.assertEqual(style['px_height'], 40.0)

    def test_degenerate_box_returns_none(self):
        # 擦除掩蔽外扩后仍退化：包络整体在画面左外侧（x1 外扩后仍为负，
        # clamp 后宽度 ≤1px）
        meta = json.loads(json.dumps(META))
        meta['tracks'][0]['envelope'] = [-100.0, -60.0, 300.0, 336.0]
        r = make_renderer(meta)
        self.assertIsNone(r.anchor_for_cue(
            {'index': 1, 'start_ms': 1000, 'end_ms': 2000, 'text': 'x'}))

    def test_scale_double(self):
        # 分析分辨率减半 → scale=2；包络 ± buffer 后 ×2（取仍在画面内的）
        meta = json.loads(json.dumps(META))
        meta['analyze_size'] = [320, 180]
        meta['tracks'][0]['envelope'] = [100.0, 220.0, 150.0, 168.0]
        r = make_renderer(meta, w=640, h=360)
        box, _ = r.anchor_for_cue(
            {'index': 1, 'start_ms': 1000, 'end_ms': 2000, 'text': 'x'})
        # x [(100-20)×2, (220+20)×2]；y [(150-15)×2, (168+15)×2→clamp 360]
        self.assertEqual(box, (160.0, 270.0, 480.0, 360.0))

    def test_buffer_clamped_to_frame(self):
        # 擦除掩蔽外扩贴画面边时仍被 clamp 进画面
        meta = json.loads(json.dumps(META))
        meta['tracks'][0]['envelope'] = [5.0, 200.0, 10.0, 350.0]
        r = make_renderer(meta)
        box, _ = r.anchor_for_cue(
            {'index': 1, 'start_ms': 1000, 'end_ms': 2000, 'text': 'x'})
        # x0 = 5-20 → clamp 0；y1 = 350+15 → clamp 360
        self.assertEqual(box, (0.0, 0.0, 220.0, 360.0))

    def test_render_cfg_font_px_lock(self):
        r = make_renderer()
        cfg = r._render_cfg({'px_height': 40.0, 'stroke_px': 3.0,
                             'weight': 'bold', 'color': '#FFFFFF',
                             'stroke_color': '#101010'})
        # 规范 1：字号 = px_height × scale(1) × ratio(0.8)
        self.assertEqual(cfg['font_px'], 32.0)
        self.assertEqual(cfg['stroke_px'], 3)
        self.assertEqual(cfg['weight'], 'bold')
        # 规范 8：底影 = default_stroke_px 一半量级、色 default_stroke_color
        self.assertEqual(cfg['shadow_px'], 2)
        self.assertEqual(cfg['shadow_color'], '#000000')

    def test_render_cfg_defaults_without_style(self):
        r = make_renderer()
        cfg = r._render_cfg(None)
        self.assertNotIn('font_px', cfg)  # 探针失败 → 旧几何兜底
        self.assertEqual(cfg['color'], '#FFFFFF')
        self.assertEqual(cfg['stroke_px'], 3)
        self.assertEqual(cfg['weight'], 'regular')


# ============================================================
# 擦除掩蔽：显示窗外延（_extend_cue_windows）
# ============================================================

class TestExtendCueWindows(unittest.TestCase):
    # 25fps 时 pad = 8 帧 = 320ms
    FPS = 25.0

    @staticmethod
    def _entries(*pairs):
        return [{'index': i + 1, 'start_ms': s, 'end_ms': e, 'text': t}
                for i, (s, e, t) in enumerate(pairs)]

    def test_full_extend_when_gap_ample(self):
        # 单条 + duration 充裕：前后各延 320ms
        entries = self._entries((1000, 2000, '甲'))
        sr._extend_cue_windows(entries, self.FPS, 10.0)
        self.assertEqual(entries[0]['start_ms'], 680)
        self.assertEqual(entries[0]['end_ms'], 2320)

    def test_gap_short_midpoint_split_no_overlap(self):
        # 间隙 200ms < 2×320：两窗在原边界中点 2100ms 对分，不重叠
        entries = self._entries((1000, 2000, '甲'), (2200, 3000, '乙'))
        sr._extend_cue_windows(entries, self.FPS, 10.0)
        self.assertEqual((entries[0]['start_ms'], entries[0]['end_ms']),
                         (680, 2100))
        self.assertEqual((entries[1]['start_ms'], entries[1]['end_ms']),
                         (2100, 3320))

    def test_never_narrower_than_original(self):
        # 相邻原窗已重叠（中点落在原窗内）：新窗不缩于原窗
        entries = self._entries((1000, 3000, '甲'), (2500, 3500, '乙'))
        sr._extend_cue_windows(entries, self.FPS, 10.0)
        self.assertEqual((entries[0]['start_ms'], entries[0]['end_ms']),
                         (680, 3000))
        self.assertEqual((entries[1]['start_ms'], entries[1]['end_ms']),
                         (2500, 3820))

    def test_zero_and_duration_clamp(self):
        # 起点钳到 0、终点钳到 duration（0.6s=600ms 真绑定钳制：820 钳到 600）
        entries = self._entries((100, 500, '甲'))
        sr._extend_cue_windows(entries, self.FPS, 0.6)
        self.assertEqual(entries[0]['start_ms'], 0)
        self.assertEqual(entries[0]['end_ms'], 600)

    def test_unsorted_input_no_overlap(self):
        # 非升序输入（parse_srt 不校验时间序）：内部排序后中点对分，
        # 任意两非空 cue 窗口不重叠
        entries = self._entries(
            (3000, 3500, '丙'), (1000, 2000, '甲'), (2200, 2800, '乙'))
        sr._extend_cue_windows(entries, self.FPS, 10.0)
        wins = sorted(
            (e['start_ms'], e['end_ms'])
            for e in entries if (e.get('text') or '').strip())
        for (_, end), (next_start, _) in zip(wins, wins[1:]):
            self.assertLessEqual(end, next_start,
                                 f'窗口重叠：{wins}')

    def test_empty_text_not_extended_nor_blocking(self):
        # 空文本条目不外延、不挡道；两侧非空条目按彼此间距外延（跨过
        # 空条目所在窗口）
        entries = self._entries(
            (1000, 1500, '甲'), (1550, 1600, ''), (2500, 3000, '乙'))
        sr._extend_cue_windows(entries, self.FPS, 10.0)
        self.assertEqual((entries[0]['start_ms'], entries[0]['end_ms']),
                         (680, 1820))
        self.assertEqual((entries[1]['start_ms'], entries[1]['end_ms']),
                         (1550, 1600))  # 空条目原样
        self.assertEqual((entries[2]['start_ms'], entries[2]['end_ms']),
                         (2180, 3320))


# ============================================================
# 字体解析（真字体目录）
# ============================================================

@unittest.skipUnless(HAVE_FONTS, '字体包目录缺失')
class TestResolveFont(unittest.TestCase):

    def setUp(self):
        self.r = make_renderer()

    def test_cjk_regular_static_first(self):
        path, used = self.r._resolve_font('cjk', 'regular')
        self.assertEqual(path.name, 'NotoSansSC-Regular.otf')
        self.assertEqual(used, 'cjk')

    def test_cjk_bold_prefers_vf(self):
        path, used = self.r._resolve_font('cjk', 'bold')
        self.assertEqual(path.name, 'NotoSansSC-VF.ttf')

    def test_regular_script(self):
        path, used = self.r._resolve_font('regular', 'regular')
        self.assertEqual(path.name, 'NotoSans-Regular.ttf')

    def test_arabic_script(self):
        path, used = self.r._resolve_font('arabic', 'regular')
        self.assertEqual(path.name, 'NotoSansArabic-Regular.ttf')

    def test_missing_dir_raises(self):
        r = make_renderer(fonts_dir=Path('Z:/no/such/fonts'))
        with self.assertRaises(RuntimeError):
            r._resolve_font('cjk', 'regular')

    def test_directory_scan_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / 'SomeFont.ttf').write_bytes(
                (FONT_DIR / 'NotoSansSC-Regular.otf').read_bytes())
            r = make_renderer(fonts_dir=d)
            path, used = r._resolve_font('cjk', 'regular')
            self.assertEqual(path.name, 'SomeFont.ttf')
            self.assertEqual(used, 'fallback')

    def test_vf_bold_loads_variation_without_warning(self):
        path, _ = self.r._resolve_font('cjk', 'bold')
        font = self.r._load_font(path, 40, 'bold')
        self.assertEqual(self.r.warnings, [])

    def test_static_bold_warns_and_falls_back(self):
        # 字体包全部是 VF（含 Bold 实例）：用真静态字体（系统 arial）验证
        # 无变体轴时的告警 + 默认实例回退
        arial = Path('C:/Windows/Fonts/arial.ttf')
        if not arial.is_file():
            self.skipTest('系统 arial 缺失')
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / 'StaticTest.ttf').write_bytes(arial.read_bytes())
            r = make_renderer(fonts_dir=d)
            path, _ = r._resolve_font('cjk', 'bold')
            self.assertEqual(path.name, 'StaticTest.ttf')  # 目录兜底
            font = r._load_font(path, 40, 'bold')
            self.assertTrue(any('字体不支持可变字重' in w
                                for w in r.warnings))


# ============================================================
# 排版（规范 1/2/4/5/6）
# ============================================================

@unittest.skipUnless(HAVE_FONTS, '字体包目录缺失')
class TestWrapAndFit(unittest.TestCase):

    def setUp(self):
        self.r = make_renderer()
        from PIL import Image, ImageDraw
        self.img = Image.new('RGB', (640, 360))
        self.draw = ImageDraw.Draw(self.img)

    def test_wrap_units_cjk_per_char(self):
        units = sr._wrap_units('你好世界')
        self.assertEqual([u[0] for u in units], list('你好世界'))
        self.assertEqual(units[0][1], 'cjk')

    def test_wrap_units_latin_per_word(self):
        units = sr._wrap_units('the quick brown')
        texts = [u[0] for u in units]
        self.assertIn('the ', texts)
        self.assertIn('quick ', texts)
        self.assertIn('brown', texts)

    def test_wrap_units_complex_script_whole_run(self):
        # 复杂脚本整 run 一个单元（保整形，不逐字拆）
        units = sr._wrap_units('مرحبا')
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0][1], 'arabic')
        # 带空格按词拆，但不拆词内
        units2 = sr._wrap_units('مرحبا بكم')
        joined = ''.join(u[0] for u in units2).replace(' ', '')
        self.assertEqual(joined, 'مرحبابكم')

    def test_wrap_units_newline_hard_boundary(self):
        units = sr._wrap_units('甲\n乙')
        self.assertIn(('\n', 'newline'), units)

    def test_fallback_multi_line_division(self):
        # 擦除掩蔽：字号走包络高均分——两行时 line_h = 补丁高 / 2、
        # size = line_h × 0.8（不再按墨迹高度锁定）
        cfg = {'weight': 'regular'}
        text = '这是一条需要换行显示的中文长句内容' * 2  # 32 字
        fit = self.r._fit_text_layout(self.draw, text, 576.0, 80.0, cfg)
        self.assertIsNotNone(fit)
        lines, line_h, size = fit
        self.assertEqual(line_h, 40.0)
        self.assertEqual(size, 32)
        self.assertEqual(len(lines), 2)
        self.assertLessEqual(len(lines), 2)

    def test_width_natural_wrap(self):
        # 规范 2：换行宽度 = wrap_w（画面 90%），行宽不超
        cfg = {'weight': 'regular'}
        text = '这是一条需要换行显示的中文长句内容'
        lines, _, _ = self.r._fit_text_layout(self.draw, text, 576.0, 80.0, cfg)
        for line in lines:
            self.assertLessEqual(sum(seg[2] for seg in line), 576.0 + 1e-6)

    def test_overflow_shrinks_then_none(self):
        # 规范 4：2 行内自适应；缩至 min_font_ratio 下限仍放不下 → None
        cfg = {'weight': 'regular'}
        fit = self.r._fit_text_layout(
            self.draw, '汉' * 100, 576.0, 36.0, cfg)
        self.assertIsNotNone(fit)
        lines, line_h, size = fit
        self.assertEqual(len(lines), 2)
        self.assertEqual(line_h, 18.0)  # box_h / max_lines
        self.assertLess(size, 14)       # 已按 min_font_ratio 收缩
        self.assertIsNone(
            self.r._fit_text_layout(
                self.draw, '汉' * 200, 576.0, 36.0, cfg))

    def test_legacy_mode_without_font_px(self):
        # 无 font_px（擦除掩蔽后的唯一路径）：包络高均分几何
        cfg = {}
        fit = self.r._fit_text_layout(
            self.draw, '你好世界', 576.0, 80.0, cfg)
        self.assertIsNotNone(fit)
        lines, line_h, size = fit
        # 单行：line_h = 80，size = 80 × 0.8 = 64
        self.assertEqual(line_h, 80.0)
        self.assertEqual(size, 64)

    def test_single_unit_too_wide_returns_none_at_size(self):
        # 复杂脚本单 run 超宽：该字号放不下（交缩字号），不拆 run
        cfg = {'weight': 'regular'}
        long_ar = 'مرحبا' * 40  # 单 run 超宽
        fit = self.r._fit_text_layout(self.draw, long_ar, 200.0, 36.0, cfg)
        # 缩到下限仍单 run 超宽 → None（跳过并告警由 render 层兜）
        self.assertIsNone(fit)


# ============================================================
# 渲染层（规范 3 / 8）
# ============================================================

@unittest.skipUnless(HAVE_FONTS, '字体包目录缺失')
class TestRenderLayer(unittest.TestCase):

    def setUp(self):
        self.r = make_renderer()
        self.box = (200.0, 300.0, 440.0, 336.0)
        self.style = META['tracks'][0]['style']

    def test_layer_geometry(self):
        img, warns = self.r.render('你好世界', self.box, self.style)
        self.assertEqual(img.size, (640, 360))
        self.assertEqual(warns, [])
        bbox = img.getchannel('A').getbbox()
        self.assertIsNotNone(bbox)
        # 规范 3：水平画面居中
        cx = (bbox[0] + bbox[2]) / 2
        self.assertAlmostEqual(cx, 320.0, delta=8)
        # 擦除掩蔽：短文本单行、n=1 档放不下（字号大换两行）→ 落 n=2 档
        # 以半高字号单行放下，块竖向居中于补丁（不再整块贴底留上裸带）
        box = (200.0, 200.0, 440.0, 300.0)  # box_h=100
        text = '你好世界你好世界你好'  # 10 字：n=1 size 80 换两行、n=2 size 40 单行
        from PIL import Image, ImageDraw
        cfg = self.r._render_cfg(self.style)
        cfg.pop('font_px', None)  # 镜像 render() 的擦除掩蔽 pop，走均分分支
        fit = self.r._fit_text_layout(
            ImageDraw.Draw(Image.new('RGB', (640, 360))), text,
            int(640 * 0.9), 100.0, cfg)
        self.assertIsNotNone(fit)
        lines, line_h, _size = fit
        self.assertEqual(len(lines), 1)
        self.assertEqual(line_h, 50.0)  # box_h / 2 → 半高字号单行
        img2, _ = self.r.render(text, box, self.style)
        bbox2 = img2.getchannel('A').getbbox()
        # 居中：墨迹竖直中心 ≈ 补丁中线 y0 + box_h/2 = 250（贴底则 ≈275）
        center_y = (bbox2[1] + bbox2[3]) / 2
        self.assertAlmostEqual(center_y, 250.0, delta=15)

    def test_fill_color_white(self):
        img, _ = self.r.render('你好世界', self.box, self.style)
        bbox = img.getchannel('A').getbbox()
        alpha = img.getchannel('A')
        # 实心墨迹里应有白字填充（描边/底影像素是深色，取最亮的实心像素）
        best = 0
        for y in range(bbox[1], bbox[3], 2):
            for x in range(bbox[0], bbox[2], 2):
                if alpha.getpixel((x, y)) > 200:
                    px = img.getpixel((x, y))
                    best = max(best, min(px))
        self.assertGreater(best, 200, f'未找到白色填充墨迹（最亮 {best}）')

    def test_two_lines_same_position_family(self):
        img, warns = self.r.render('这是一条需要换行显示的中文长句子',
                                   self.box, self.style)
        self.assertEqual(warns, [])
        bbox = img.getchannel('A').getbbox()
        self.assertIsNotNone(bbox)
        cx = (bbox[0] + bbox[2]) / 2
        self.assertAlmostEqual(cx, 320.0, delta=8)

    def test_overflow_returns_none_with_warning(self):
        # 擦除掩蔽后走包络高均分兜底：超长文本缩至下限仍超 max_lines → None
        img, warns = self.r.render('汉' * 200, self.box, self.style)
        self.assertIsNone(img)
        self.assertEqual(len(warns), 1)
        self.assertIn('放不下', warns[0])

    def test_bold_weight_changes_ink(self):
        style_bold = dict(self.style, weight='bold')
        img_b, _ = self.r.render('你好世界', self.box, style_bold)
        self.assertIsNotNone(img_b)
        # bold 走 VF（NotoSansSC-VF 有 Bold 实例），无字重告警
        self.assertEqual(self.r.warnings, [])


# ============================================================
# 字号统一（2026-12-14 裁决：全片统一字号）
# ============================================================

# 1080p 画面 + 分析分辨率同尺寸（scale=1）：补丁同高（box_h 130），
# 一条短 cue（1 行档 104px 单行放得下）与一条 51 字长 cue（1 行档放
# 不下必换 2 行）。统一字号 = 长 cue 的 2 行可容字号（66），短 cue 也
# 用 66——不再出现长 cue 掉到 52（2 行档减半）而短 cue 104 的跳变。
META_1080P = {
    'version': 'style-meta-v1',
    'analyze_size': [1920, 1080],
    'analyze_fps': 25.0,
    'render_rules': {},
    'fonts': META['fonts'],
    'tracks': [
        {'track_id': 't-001', 'start_frame': 26, 'end_frame': 50,
         'envelope': [700.0, 1220.0, 950.0, 1050.0], 'text': '原文1',
         'style': META['tracks'][0]['style']},
        {'track_id': 't-002', 'start_frame': 126, 'end_frame': 163,
         'envelope': [700.0, 1220.0, 950.0, 1050.0], 'text': '原文2',
         'style': META['tracks'][0]['style']},
    ],
}
LONG_TEXT = '这是一条需要换行显示的中文长句内容' * 3  # 51 字


@unittest.skipUnless(HAVE_FONTS, '字体包目录缺失')
class TestUniformFontPx(unittest.TestCase):

    def setUp(self):
        self.r = sr.SubtitleLayerRenderer(META_1080P, 1920, 1080, FONT_DIR)
        self.box, self.style = self.r.anchor_for_cue(
            {'index': 1, 'start_ms': 1000, 'end_ms': 2000, 'text': 'x'})
        from PIL import Image, ImageDraw
        self.draw = ImageDraw.Draw(Image.new('RGB', (1, 1)))

    def _cues(self):
        # 轨迹 t-001 = 1.0~2.0s、t-002 = 5.0~6.52s（帧 126~163 @25fps）
        return [{'index': 1, 'start_ms': 1000, 'end_ms': 2000,
                 'text': '你好世界'},
                {'index': 2, 'start_ms': 5000, 'end_ms': 6500,
                 'text': LONG_TEXT}]

    def _legacy_fit(self, text):
        """镜像 render(force_px=None) 的旧路径（行数档位字号）。"""
        cfg = self.r._render_cfg(self.style)
        cfg.pop('font_px', None)
        return self.r._fit_text_layout(
            self.draw, text, int(1920 * 0.9), self.box[3] - self.box[1], cfg)

    def _forced_fit(self, text, force_px):
        cfg = self.r._render_cfg(self.style)
        cfg.pop('font_px', None)
        cfg['font_px'] = int(force_px)
        return self.r._fit_text_layout(
            self.draw, text, int(1920 * 0.9), self.box[3] - self.box[1], cfg)

    def test_uniform_bounded_by_hardest_cue(self):
        # 统一字号 = 各参与 cue 最大可容字号的**最小值**：长 cue 1 行档
        # 放不下（2 行可容 66），短 cue 1 行档 104 可容 → 统一 66
        self.assertEqual(self.r.uniform_font_px(self._cues()), 66)

    def test_empty_entries_returns_none(self):
        # 空文本 / 无锚条目不参与；无参与条目 → None（退化为旧行为）
        self.assertIsNone(self.r.uniform_font_px([]))
        self.assertIsNone(self.r.uniform_font_px(
            [{'index': 1, 'start_ms': 1000, 'end_ms': 2000, 'text': '  '}]))

    def test_uniform_excludes_overflow_cue(self):
        # 缩至下限仍放不下的条目被排除（不参与最小值），渲染期另行告警
        cues = self._cues() + [{'index': 3, 'start_ms': 5000, 'end_ms': 6500,
                                'text': '汉' * 400}]
        self.assertEqual(self.r.uniform_font_px(cues), 66)

    def test_short_and_long_cue_same_size(self):
        # 统一字号路径：短 cue 与 51 字长 cue 排版字号一致
        force_px = self.r.uniform_font_px(self._cues())
        short = self._forced_fit('你好世界', force_px)
        long_ = self._forced_fit(LONG_TEXT, force_px)
        self.assertIsNotNone(short)
        self.assertIsNotNone(long_)
        self.assertEqual(short[2], 66)
        self.assertEqual(long_[2], 66)
        self.assertEqual(len(short[0]), 1)
        self.assertEqual(len(long_[0]), 2)

    def test_legacy_long_cue_halves_size(self):
        # 旧行为（force_px=None）的跳变：短 cue 104（1 行档）、长 cue 52
        # （2 行档减半）——本用例固化「旧行为存在」这个事实，新行为
        # 不再有此差（上一条）
        self.assertEqual(self._legacy_fit('你好世界')[2], 104)
        self.assertEqual(self._legacy_fit(LONG_TEXT)[2], 52)

    def test_render_forced_no_halving_in_ink(self):
        # 渲染层面：force_px 下长 cue 两行墨迹高均显著大于半档
        # （旧路径 2 行档 52px 字号，统一后 66px）
        img, warns = self.r.render(LONG_TEXT, self.box, self.style,
                                   force_px=66)
        self.assertEqual(warns, [])
        band_hs = _ink_band_heights(img)
        self.assertEqual(len(band_hs), 2)
        for h in band_hs:
            self.assertGreater(h, 40, f'行墨迹高 {h} 疑为半档字号')

    def test_render_force_px_overflow_returns_none(self):
        # force_px 路径仍按 min_font_ratio 收缩；缩至下限仍超行数 → None
        img, warns = self.r.render('汉' * 400, self.box, self.style,
                                   force_px=66)
        self.assertIsNone(img)
        self.assertEqual(len(warns), 1)
        self.assertIn('放不下', warns[0])


def _ink_band_heights(img):
    """全帧 RGBA 层的逐行墨迹带高（按 y 扫描 alpha 非零行，间隙 ≤2px
    视为同一行；用于量每行字面的实际字高）。"""
    alpha = img.getchannel('A')
    w, h = img.size
    bands = []
    for y in range(h):
        if not any(alpha.getpixel((x, y)) for x in range(0, w, 2)):
            continue
        if bands and y - bands[-1][1] <= 2:
            bands[-1][1] = y
        else:
            bands.append([y, y])
    return [b[1] - b[0] + 1 for b in bands]


# ============================================================
# 端到端：burn_subtitles（真 ffmpeg）
# ============================================================

class TestBurnSubtitles(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.video = self.dir / 'in.mp4'
        make_video(self.video, dur=4.0)
        self.out = self.dir / 'out.mp4'
        self.srt_file = self.dir / 'tr.srt'
        self.srt_file.write_text(SRT_1, encoding='utf-8')

    def tearDown(self):
        self._tmp.cleanup()

    def test_burn_basic(self):
        warnings = sr.burn_subtitles(self.video, self.srt_file, META,
                                     FONT_DIR, self.out)
        self.assertEqual(warnings, [])
        info = sr.probe_video(self.out)
        self.assertEqual((info['width'], info['height']), (640, 360))
        self.assertEqual(sr.count_video_frames(self.out), 100)
        # 窗口内（t=1.5）有字、窗口外（t=0.5 / t=2.5）无字
        self.assertGreater(ink_brightness(self.out, 1.5, self.dir), 200)
        self.assertLess(ink_brightness(self.out, 0.5, self.dir), 100)
        self.assertLess(ink_brightness(self.out, 2.5, self.dir), 100)

    def test_burn_from_str_srt_and_dict_meta(self):
        warnings = sr.burn_subtitles(self.video, SRT_1, META,
                                     FONT_DIR, self.out)
        self.assertEqual(warnings, [])
        self.assertGreater(ink_brightness(self.out, 1.5, self.dir), 200)

    def test_audio_passthrough(self):
        video = self.dir / 'audio_in.mp4'
        make_video(video, dur=4.0, audio=True)
        warnings = sr.burn_subtitles(video, SRT_1, META, FONT_DIR, self.out)
        self.assertEqual(warnings, [])
        self.assertTrue(sr.probe_has_audio(self.out))
        self.assertEqual(sr.count_video_frames(self.out), 100)

    def test_empty_srt_remux_no_reencode(self):
        # 条目存在但文本为空 → 空文本告警 + 无 cue 重封装
        srt = "1\n00:00:01,000 --> 00:00:02,000\n\n"
        warnings = sr.burn_subtitles(self.video, srt, META, FONT_DIR, self.out)
        self.assertIn('空文本跳过 1 条', warnings)
        self.assertEqual(sr.count_video_frames(self.out), 100)

    def test_no_track_match_warns(self):
        srt = "1\n00:00:03,500 --> 00:00:03,900\n无轨迹条\n"
        warnings = sr.burn_subtitles(self.video, srt, META, FONT_DIR, self.out)
        self.assertTrue(any('无匹配轨迹' in w for w in warnings))

    def test_timeline_offset(self):
        # 片段模式：全局 1~2s 的 cue 在起点 1.0s 的片段上 = 局部 0~1s
        warnings = sr.burn_subtitles(self.video, SRT_1, META, FONT_DIR,
                                     self.out, timeline_offset_s=1.0)
        self.assertEqual(warnings, [])
        self.assertGreater(ink_brightness(self.out, 0.5, self.dir), 200)
        self.assertLess(ink_brightness(self.out, 2.5, self.dir), 100)

    def test_failure_leaves_no_half_product(self):
        with mock.patch.object(sr, '_run_ffmpeg',
                               side_effect=RuntimeError('boom')), \
                self.assertRaises(RuntimeError):
            sr.burn_subtitles(self.video, SRT_1, META, FONT_DIR, self.out)
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.dir.glob('*_subtitle_burning*')))


# ============================================================
# 端到端：assemble_subtitled_video（铺段拼接，真 ffmpeg）
# ============================================================

class TestAssemblePlain(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _meta(self):
        # 三条轨迹：1~2s / 5~6.5s / 3.5~4.5s（跨段 cue）
        meta = json.loads(json.dumps(META))
        meta['tracks'] = [
            dict(META['tracks'][0]),
            {'track_id': 't-002', 'start_frame': 126, 'end_frame': 163,
             'envelope': [180.0, 460.0, 298.0, 336.0], 'text': '原文2',
             'style': META['tracks'][0]['style']},
            {'track_id': 't-003', 'start_frame': 88, 'end_frame': 113,
             'envelope': [200.0, 440.0, 296.0, 336.0], 'text': '原文3',
             'style': META['tracks'][0]['style']},
        ]
        return meta

    def test_assemble_two_segments_with_straddle_cue(self):
        seg1, seg2 = self.dir / 'seg1.mp4', self.dir / 'seg2.mp4'
        make_video(seg1, dur=4.0, color='0x204060')
        make_video(seg2, dur=4.0, color='0x602040')
        srt = ("1\n00:00:01,000 --> 00:00:02,000\n第一段字幕\n\n"
               "2\n00:00:05,000 --> 00:00:06,500\n第二段字幕\n\n"
               "3\n00:00:03,500 --> 00:00:04,500\n跨段字幕内容\n")
        out = self.dir / 'assembled.mp4'
        warnings = []
        reason = sr.assemble_subtitled_video(
            [seg1, seg2], [0.0, 4.0], srt, self._meta(), FONT_DIR, out,
            warnings=warnings)
        self.assertIsNone(reason)
        self.assertEqual(warnings, [])
        self.assertEqual(sr.count_video_frames(out), 200)
        self.assertFalse(sr.probe_has_audio(out))
        # 段1 背景 + cue1；段2 背景 + cue2；跨段 cue 在 3.8/4.2 都有字
        self.assertGreater(ink_brightness(out, 1.5, self.dir), 200)
        self.assertGreater(ink_brightness(out, 5.5, self.dir), 200)
        self.assertGreater(ink_brightness(out, 3.8, self.dir), 200)
        self.assertGreater(ink_brightness(out, 4.2, self.dir), 200)
        self.assertLess(ink_brightness(out, 2.5, self.dir), 100)

    def test_assemble_uniform_font_computed_once_across_segments(self):
        # 字号统一跨段只算一次：段1 只有短 cue（段内各算 → 104），段2
        # 有长 cue（段内各算 → 52）；全量一次算 = 66，两段都用 66——
        # 逐段各算的话段1 字号会与段2 不同（跨段跳变）
        seg1, seg2 = self.dir / 'seg1.mp4', self.dir / 'seg2.mp4'
        make_video(seg1, w=1920, h=1080, dur=4.0, color='0x204060')
        make_video(seg2, w=1920, h=1080, dur=4.0, color='0x602040')
        meta = json.loads(json.dumps(META_1080P))
        srt = ("1\n00:00:01,000 --> 00:00:02,000\n你好世界\n\n"
               f"2\n00:00:05,000 --> 00:00:06,500\n{LONG_TEXT}\n")
        r = sr.SubtitleLayerRenderer(meta, 1920, 1080, FONT_DIR)
        entries = sr.parse_srt(srt)
        self.assertEqual(r.uniform_font_px(entries), 66)
        # 段1 子集（仅短 cue）单独算 → 104；段2 子集 → 66；两者不等，
        # 证明「只算一次（全量 66）」与逐段各算在行为上可区分
        self.assertEqual(r.uniform_font_px(entries[:1]), 104)
        self.assertEqual(r.uniform_font_px(entries[1:]), 66)
        out = self.dir / 'assembled.mp4'
        warnings = []
        reason = sr.assemble_subtitled_video(
            [seg1, seg2], [0.0, 4.0], srt, meta, FONT_DIR, out,
            warnings=warnings)
        self.assertIsNone(reason)
        self.assertEqual(warnings, [])
        self.assertEqual(sr.count_video_frames(out), 200)
        # 段1 短 cue 的墨迹高度按全量统一字号 66 渲染（单行字面 ~60 行）；
        # 若逐段各算会用 104（字面 ~101 行）——以此区分「只算一次」
        frame = self.dir / 'seg1_frame.png'
        grab_frame(out, 1.5, frame)
        from PIL import Image
        im = Image.open(frame).convert('RGB')
        rows = [y for y in range(900, 1080)
                if any(min(im.getpixel((x, y))) > 120
                       for x in range(600, 1300, 4))]
        self.assertTrue(rows, '段1 字幕区未检出墨迹')
        self.assertLess(max(rows) - min(rows) + 1, 80,
                        '段1 字幕按段内字号（104）渲染，统一字号未跨段共用')

    def test_reason_on_missing_segment(self):
        reason = sr.assemble_subtitled_video(
            [self.dir / 'nope.mp4'], [0.0], SRT_1, META, FONT_DIR,
            self.dir / 'out.mp4')
        self.assertIn('缺失', reason)

    def test_assemble_skip_counts_aggregate_across_segments(self):
        # 跨段告警口径：跳过计数按条目集合跨段累计、收尾一条（不同段的
        # 空文本条目合计计数，不被前缀去重吞掉）
        seg1, seg2 = self.dir / 'seg1.mp4', self.dir / 'seg2.mp4'
        make_video(seg1, dur=4.0, color='0x204060')
        make_video(seg2, dur=4.0, color='0x602040')
        srt = ("1\n00:00:01,000 --> 00:00:01,500\n\n"
               "2\n00:00:05,000 --> 00:00:05,500\n\n"
               "3\n00:00:02,500 --> 00:00:02,600\n无轨迹条\n"
               "4\n00:00:05,600 --> 00:00:06,500\n第二段字幕\n")
        warnings = []
        reason = sr.assemble_subtitled_video(
            [seg1, seg2], [0.0, 4.0], srt, self._meta(), FONT_DIR,
            self.dir / 'out.mp4', warnings=warnings)
        self.assertIsNone(reason)
        self.assertIn('空文本跳过 2 条', warnings)
        self.assertTrue(any('无匹配轨迹跳过 1 条' in w for w in warnings))

    def test_reason_on_non_contiguous_starts(self):
        seg1, seg2 = self.dir / 'seg1.mp4', self.dir / 'seg2.mp4'
        make_video(seg1, dur=4.0)
        make_video(seg2, dur=4.0)
        reason = sr.assemble_subtitled_video(
            [seg1, seg2], [0.0, 5.0], SRT_1, META, FONT_DIR,
            self.dir / 'out.mp4')
        self.assertIn('不衔接', reason)

    def test_assemble_failure_leaves_no_half_product(self):
        seg1, seg2 = self.dir / 'seg1.mp4', self.dir / 'seg2.mp4'
        make_video(seg1, dur=4.0)
        make_video(seg2, dur=4.0)
        out = self.dir / 'out.mp4'
        with mock.patch.object(sr, '_run_ffmpeg',
                               side_effect=RuntimeError('boom')):
            reason = sr.assemble_subtitled_video(
                [seg1, seg2], [0.0, 4.0], SRT_1, META, FONT_DIR, out,
                warnings=[])
        self.assertIn('boom', reason)
        self.assertFalse(out.exists())
        self.assertFalse(list(self.dir.glob('*_subtitle_burning*')))

    def test_reason_on_resolution_mismatch(self):
        seg1, seg2 = self.dir / 'a.mp4', self.dir / 'b.mp4'
        make_video(seg1, dur=2.0)
        make_video(seg2, w=320, h=180, dur=2.0)
        reason = sr.assemble_subtitled_video(
            [seg1, seg2], [0.0, 2.0], SRT_1, META, FONT_DIR,
            self.dir / 'out.mp4')
        self.assertIn('分辨率', reason)


# ============================================================
# 端到端：assemble_splice_subtitled（原片基底 + 擦除段替换 + logo 链）
# ============================================================

class TestAssembleSplice(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _meta(self):
        # 轨迹1 = 全局 1.1~1.9s（帧 28~48，落段1 [26,50]）；
        # 轨迹2 = 全局 4.1~4.7s（帧 103~118，落段2 [101,125]）
        meta = json.loads(json.dumps(META))
        meta['tracks'] = [
            {'track_id': 't-001', 'start_frame': 28, 'end_frame': 48,
             'envelope': [200.0, 440.0, 300.0, 336.0], 'text': '原文1',
             'style': META['tracks'][0]['style']},
            {'track_id': 't-002', 'start_frame': 103, 'end_frame': 118,
             'envelope': [180.0, 460.0, 298.0, 336.0], 'text': '原文2',
             'style': META['tracks'][0]['style']},
        ]
        return meta

    def _segments(self):
        seg1, seg2 = self.dir / 'seg1.mp4', self.dir / 'seg2.mp4'
        make_video(seg1, dur=1.0, color='0x305070', frames=25)
        make_video(seg2, dur=1.0, color='0x705030', frames=25)
        return seg1, seg2

    def test_splice_basic(self):
        original = self.dir / 'orig.mp4'
        make_video(original, dur=6.0, color='0x204060')
        seg1, seg2 = self._segments()
        srt = ("1\n00:00:01,100 --> 00:00:01,900\n擦除区字幕一\n\n"
               "2\n00:00:04,100 --> 00:00:04,700\n擦除区字幕二\n")
        out = self.dir / 'spliced.mp4'
        warnings = []
        reason = sr.assemble_splice_subtitled(
            original, [seg1, seg2], [(26, 50), (101, 125)], 150,
            srt, self._meta(), FONT_DIR, out, warnings=warnings)
        self.assertIsNone(reason, str(reason))
        self.assertEqual(warnings, [])
        self.assertEqual(sr.count_video_frames(out), 150)
        # 擦除段位置（1.0s / 4.0s 附近）是段片色 + 字；基底位置（3.0s）原色无字
        self.assertGreater(ink_brightness(out, 1.5, self.dir), 200)
        self.assertGreater(ink_brightness(out, 4.4, self.dir), 200)
        self.assertLess(ink_brightness(out, 3.0, self.dir), 100)

    def test_splice_with_logo(self):
        from PIL import Image
        original = self.dir / 'orig.mp4'
        make_video(original, dur=6.0, color='0x204060')
        seg1, seg2 = self._segments()
        logo = self.dir / 'logo.png'
        Image.new('RGBA', (60, 60), (255, 255, 0, 255)).save(logo)
        out = self.dir / 'spliced_logo.mp4'
        reason = sr.assemble_splice_subtitled(
            original, [seg1, seg2], [(26, 50), (101, 125)], 150,
            SRT_1.replace('你好世界', '带水印'), self._meta(), FONT_DIR, out,
            logo_png=logo, logo_corner='br')
        self.assertIsNone(reason, str(reason))
        self.assertEqual(sr.count_video_frames(out), 150)
        # logo 右下角出现（黄色墨迹）
        fr = self.dir / 'logo_check.png'
        grab_frame(out, 5.5, fr)
        im = Image.open(fr).convert('RGB')
        found = any(im.getpixel((x, y))[2] < 120
                    and im.getpixel((x, y))[1] > 180
                    for x in range(560, 640, 4)
                    for y in range(300, 360, 4))
        self.assertTrue(found, '右下角未检出 logo 墨迹')

    def test_splice_failure_leaves_no_half_product(self):
        original = self.dir / 'orig.mp4'
        make_video(original, dur=6.0)
        seg1, seg2 = self._segments()
        out = self.dir / 'out.mp4'
        with mock.patch.object(sr, '_run_ffmpeg',
                               side_effect=RuntimeError('boom')):
            reason = sr.assemble_splice_subtitled(
                original, [seg1, seg2], [(26, 50), (101, 125)], 150,
                SRT_1, self._meta(), FONT_DIR, out)
        self.assertIn('boom', reason)
        self.assertFalse(out.exists())
        self.assertFalse(list(self.dir.glob('*_subtitle_burning*')))

    def test_run_ffmpeg_rejects_overlong_command(self):
        # Windows ~32k 命令行上限显式闸（错误文本指引片段级分片）
        with self.assertRaises(RuntimeError) as cm:
            sr._run_ffmpeg(['-i', 'x' * 40000])
        self.assertIn('命令行超长', str(cm.exception))
        self.assertIn('片段级', str(cm.exception))

    def test_reason_on_frame_count_mismatch(self):
        original = self.dir / 'orig.mp4'
        make_video(original, dur=6.0)
        seg1, seg2 = self._segments()
        reason = sr.assemble_splice_subtitled(
            original, [seg1, seg2], [(26, 50), (101, 125)], 200,
            SRT_1, self._meta(), FONT_DIR, self.dir / 'out.mp4')
        self.assertIn('帧数', reason)

    def test_reason_on_out_of_range_frames(self):
        original = self.dir / 'orig.mp4'
        make_video(original, dur=6.0)
        seg1, seg2 = self._segments()
        reason = sr.assemble_splice_subtitled(
            original, [seg1, seg2], [(26, 50), (140, 160)], 150,
            SRT_1, self._meta(), FONT_DIR, self.dir / 'out.mp4')
        self.assertIn('越界', reason)


if __name__ == '__main__':
    unittest.main(verbosity=2)
