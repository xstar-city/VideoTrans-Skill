#!/usr/bin/env python3
"""译制字幕客户端本地渲染与末端装配（字幕服务集成 · 客户端窗口A）。

架构位置（字幕服务宪法「贴字默认在客户端」，2026-12-02 拍板）：云端 GPU
只承担擦除并产出 style_meta（style-meta-v1）；本模块在客户端按
Shared.Vision.SubtitleStyle 的「客户端渲染规范」九条，用 PIL 绘字、
ffmpeg 烧录，把译制字幕贴回擦除产物——视频不上传回云端，多语言零额外
传输（对比服务端贴字：每语言要多传一轮视频）。

渲染效果与服务端 PIL 参考实现（MiniMax-Remover ``core.render_subtitle_text``）
对齐：排版 / 换行 / 字体回退 / 字重逻辑逐条镜像；唯一刻意差异 = 渲染
锚点按**条目窗口取轨迹联合包络**（服务端逐帧重算包络，堆叠轨迹进出
条目窗口时服务端会中途跳位，本侧整条同位更稳）。

九条渲染规范 → 实现位置速查（规范全文见 Shared/Vision/SubtitleStyle
README「客户端渲染规范」，即
D:\\BaiduSyncdisk\\Code\\Python\\Shared\\Vision\\SubtitleStyle\\README.md）：

====  ==============================================================
 1   高度锁定：_fit_text_layout 高度锁定分支（font_px 出自
     to_render_cfg = px_height × scale × font_size_ratio，多行同字号）
 2   宽度自然舒展：_fit_text_layout 入参 wrap_w = 帧宽 × wrap_width_ratio
 3   水平画面居中 / 垂直底对齐原字幕包络底：render（center_x /
     top = 包络底 y1 − 行高 × 行数）
 4   行数 ≤ max_lines、放不下按 min_font_ratio 收缩、仍放不下跳过告警：
     _fit_text_layout
 5   行距 = 字号 × line_leading：_fit_text_layout
 6   复杂脚本整段绘制不拆行：_split_script_runs / _wrap_units
 7   字重按字体包 variation 挂：_resolve_font / _load_font
 8   颜色 / 描边按 style（底影 = default_stroke_px 一半量级、色
     default_stroke_color）：_render_cfg / render
 9   时间轴用原 SRT（文本 = 翻译条目）：burn_subtitles 的 cue 窗口取
     SRT 条目时间
====  ==============================================================

擦除掩蔽（2026-12-12 增改，覆盖规范 1 / 3 / 9 的字面口径）：擦除补丁 =
轨迹包络 ± buffer（ERASE_COVER_BUFFER_X/Y，镜像字幕服务
SUB_TRACK_BUFFER 20/15 分析 px）× scale，时间 = 轨迹区间 ± pad 帧
（ERASE_COVER_PAD_FRAMES=8，镜像 SUB_TRACK_PAD_FRAMES）。贴字两轴
放大到盖满补丁——① 锚 box 取包络外扩后的补丁矩形（anchor_for_cue）；
② 字号弃用墨迹高度锁定（font_px），改按补丁高均分（_fit_text_layout
的包络高均分分支，行高 × 行数 = 补丁高），实际行数不足档位时块竖向
居中于补丁（恰满时铺满；规范 3 垂直底锚相应改为居中，恰满时等价）；③ 显示窗前后各延 pad 帧
（_extend_cue_windows，相邻非空 cue 中点对分防叠字，空条目不挡道）。
目的：擦除补丁整个压在字幕底下，掩盖贴回跳变。

字号统一（2026-12-14 用户裁决）：贴字字号全片统一——入口先全局计算
「所有 cue 均放得下」的最大统一字号（各 cue 自身补丁 1 行档字号为上界、
取其最小值），长句不再因换行档位掉字号；擦除补丁露出部分为擦净底，
不再要求字块盖满补丁。原 2026-12-12「按补丁高均分」口径保留为
force_px 缺省时的旧行为。

输入契约：
- 渲染 SRT：时间跨度 = 原字幕时间、文本 = 译文（规范 9）。⚠ 其精确形态
  待窗口B定稿（「渲染就绪 SRT」）——当前按普通 SRT 对接，条目与
  style_meta 轨迹按时间重叠匹配（容差 ±1 帧，02-接口契约口径）；B 定稿
  后只需调整 SubtitleLayerRenderer.anchor_for_cue 的匹配逻辑。
- style_meta：字幕服务 analyze 端点产出（dict 或 JSON 文件路径；schema
  见 Shared/Vision/SubtitleStyle README style-meta-v1）。
- 字体目录：Noto 系列字体包（清单见 style_meta.fonts；可变字体经
  set_variation_by_name 挂字重）。
- 擦除片段：无音轨、与原片同分辨率同帧数（02-接口契约 端点 2 输出）；
  splice 装配模式（assemble_splice_subtitled）额外要求 25fps CFR（与
  lipsync_units 装配网格一致，cut_hd_slice 同款口径）。

对外 API：
- burn_subtitles                单视频 + SRT + style_meta → 贴字视频
- assemble_subtitled_video      擦除片段列表铺满时间轴 → 贴字成片（拼接）
- assemble_splice_subtitled     原片基底 + 擦除段替换 + 贴字 → 成片
  （复用 lipsync_units 的 concat / logo 滤镜链；纯视频轨，混音归主流程
  final.mp3 阶段——与 lipsync 装配链分工一致）

烧录机制：每条 cue 用 PIL 渲染成全帧 RGBA PNG，ffmpeg 单趟
``[主画面][k:v]overlay=enable='between(t,起,止)'`` 链烧录（PNG 单帧流
经 overlay 默认 eof_action=repeat 全程可用，enable 窗口外不生效、窗口
含端点；已原型实测帧数保持不变）。滤镜图统一走
``-filter_complex_script`` 文件，规避 Windows 命令行长度上限。

依赖：``Shared.Vision.SubtitleStyle`` wheel 随包分发（``wheels/`` +
``requirements.txt``，``pip install -r requirements.txt`` 安装；见
字幕渲染接入说明.md）——不是源码级依赖，客户端保持独立可发布。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from Shared.Vision.SubtitleStyle import to_render_cfg

__all__ = [
    'RENDER_RULES_DEFAULTS',
    'parse_srt', 'load_style_meta',
    'SubtitleLayerRenderer',
    'burn_subtitles',
    'assemble_subtitled_video', 'assemble_splice_subtitled',
    'probe_video', 'probe_has_audio',
]


# ── 常量 ────────────────────────────────────────────────────

# 渲染规则缺省值（style_meta.render_rules 缺键时兜底；与
# Shared/Vision/SubtitleStyle README 及服务端 default_params 对齐）。
# height_lock / align / vertical_anchor 三键在 schema v1 只有单一合法值
# （true / center / envelope_bottom），行为即默认值——实现不读这三键，
# schema 扩值时需补读取与非默认值告警。
RENDER_RULES_DEFAULTS = {
    'height_lock': True,
    'font_size_ratio': 0.8,
    'wrap_width_ratio': 0.9,
    'max_lines': 2,
    'min_font_ratio': 0.6,
    'line_leading': 1.2,
    'align': 'center',
    'vertical_anchor': 'envelope_bottom',
    'default_color': '#FFFFFF',
    'default_stroke_px': 3,
    'default_stroke_color': '#000000',
}

# 擦除掩蔽（2026-12-12 拍板）：目标字幕放大盖住擦除补丁，掩盖贴回跳变。
# 数值镜像字幕服务擦除侧 default_params.py（SUB_TRACK_PAD_FRAMES /
# SUB_TRACK_BUFFER_X / SUB_TRACK_BUFFER_Y，一期轨迹精准 mask 口径）——
# 服务端改值须同步此处。
ERASE_COVER_PAD_FRAMES = 8   # 显示窗时间外扩（帧，前后各延）
ERASE_COVER_BUFFER_X = 20    # 擦除补丁水平外扩（分析分辨率 px）
ERASE_COVER_BUFFER_Y = 15    # 擦除补丁垂直外扩（分析分辨率 px）

# 复杂脚本（整 run 绘制保整形，换行不拆；规范 6）
COMPLEX_SCRIPTS = frozenset({'arabic', 'devanagari', 'thai', 'hebrew'})

# 字重 → 静态文件名后缀 / 可变字体实例名（规范 7）
_WEIGHT_TITLE = {'regular': 'Regular', 'medium': 'Medium', 'bold': 'Bold'}

# 脚本 → 静态字重字体家族（文件名 f"{家族}-{字重}.{ext}"，优先于 VF）
_WEIGHT_FONT_FAMILIES = {
    'cjk': ['NotoSansCJK', 'NotoSansCJKsc', 'NotoSansCJKtc',
            'NotoSansJapanese', 'NotoSansSC'],
    'devanagari': ['NotoSansDevanagari'],
    'thai': ['NotoSansThai'],
    'arabic': ['NotoSansArabic'],
    'hebrew': ['NotoSansHebrew'],
    'regular': ['NotoSans'],
}
_FONT_EXTS = ('.otf', '.ttf', '.ttc')

# 脚本 → 基础字体文件候选（Regular；与字体包 README 清单一致）
_FONT_FILES = {
    'cjk': ['NotoSansCJK-Regular.ttc', 'NotoSansCJKsc-Regular.otf',
            'NotoSansCJKtc-Regular.otf', 'NotoSansJapanese-Regular.otf',
            'NotoSansSC-Regular.otf', 'NotoSansCJK-Regular.otf'],
    'devanagari': ['NotoSansDevanagari-Regular.ttf'],
    'thai': ['NotoSansThai-Regular.ttf'],
    'arabic': ['NotoSansArabic-Regular.ttf'],
    'hebrew': ['NotoSansHebrew-Regular.ttf'],
    'regular': ['NotoSans-Regular.ttf', 'NotoSansCJK-Regular.ttc',
                'DejaVuSans.ttf'],
}

# 脚本 → 可变字体候选（VF 经 set_variation_by_name 挂字重）
_VARIABLE_FONT_FILES = {
    'cjk': ['NotoSansSC-VF.ttf', 'NotoSansSC-Regular.otf',
            'NotoSansSC-Regular.ttf'],
    'devanagari': ['NotoSansDevanagari-VF.ttf'],
    'thai': ['NotoSansThai-VF.ttf'],
    'arabic': ['NotoSansArabic-VF.ttf'],
    'hebrew': ['NotoSansHebrew-VF.ttf'],
    'regular': ['NotoSans-VF.ttf'],
}

# style_meta.fonts 清单的 scripts 名 → 本模块脚本键（latin/fallback 同走
# NotoSans-Regular 回退链）
_MANIFEST_SCRIPT_ALIASES = {'latin': 'regular', 'fallback': 'regular'}

# 烧录编码参数（对齐 lipsync_units 装配链交付口径：h264 / crf18 /
# yuv420p；字幕烧录为轻量 CPU 任务，暂不走 nvenc）
_BURN_VCODEC_ARGS = ['-c:v', 'libx264', '-preset', 'medium', '-crf', '18']

# 临时件后缀（ffprobe 校验通过后原子替换正式产物；失败路径不留半成品）
_BURNING_SUFFIX = '_subtitle_burning'

# 工作帧率（splice 装配网格，与 lipsync_units.WORK_FPS 一致）
_WORK_FPS = 25


# ============================================================
# SRT 解析（渲染就绪 SRT · 普通形态；窗口B定稿后只动匹配层不动这里）
# ============================================================

_SRT_TIME_RE = re.compile(
    r'(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*'
    r'(\d+):(\d{2}):(\d{2})[,.](\d{1,3})')


def _srt_ms(h: str, m: str, s: str, frac: str) -> int:
    # 毫秒 1~3 位右补零（服务端 core._srt_ms 同口径：",5" = 500ms）
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 \
        + int(frac.ljust(3, '0'))


def parse_srt(text: str) -> list[dict]:
    """轻量 SRT 解析（镜像服务端 core._parse_srt 口径，含容错宽度）。

    容错 BOM / CRLF / 1 位小时 / 1~2 位毫秒（右补零）/ 时间行尾随内容
    （位置属性等）；序号必须从 1 连续递增，格式错误显式抛 ValueError
    （02 契约「失败抛错不静默」）。返回
    ``[{"index", "start_ms", "end_ms", "text"}]``；text 保留内部换行
    （堆叠合并条目的多行是硬换行边界，见 _wrap_units）。
    """
    entries: list[dict] = []
    if not text:
        return entries
    text = text.lstrip('\ufeff')
    lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        if not line.isdigit():
            raise ValueError(
                f"SRT 解析失败：第 {i + 1} 行应为序号，实得 {line[:40]!r}")
        idx = int(line)
        i += 1
        if i >= len(lines):
            raise ValueError("SRT 解析失败：缺少时间行")
        m = _SRT_TIME_RE.match(lines[i].strip())
        i += 1
        if not m:
            raise ValueError(
                f"SRT 解析失败：第 {idx} 条时间行格式错误"
                "（应为 HH:MM:SS,mmm --> HH:MM:SS,mmm）")
        g = m.groups()
        start_ms = _srt_ms(g[0], g[1], g[2], g[3])
        end_ms = _srt_ms(g[4], g[5], g[6], g[7])
        text_lines: list[str] = []
        while i < len(lines) and lines[i].strip() != '':
            text_lines.append(lines[i].rstrip())
            i += 1
        entries.append({
            'index': idx,
            'start_ms': start_ms,
            'end_ms': end_ms,
            'text': '\n'.join(text_lines),
        })
    for k, e in enumerate(entries, 1):
        if e['index'] != k:
            raise ValueError(
                f"SRT 序号错乱：第 {k} 条序号为 {e['index']}（期望 {k}）")
    return entries


def _read_text_source(source) -> str:
    """SRT 来源 → 文本（多行 str 原样；Path / 存在的路径串读文件）。

    SRT 正文必含换行，路径不含——据此区分 str 传的是正文还是路径。
    """
    if isinstance(source, Path):
        return source.read_text(encoding='utf-8-sig')
    s = str(source)
    if s and '\n' not in s and len(s) < 500 and Path(s).is_file():
        return Path(s).read_text(encoding='utf-8-sig')
    return s


# ============================================================
# style_meta 加载与轨迹换算
# ============================================================

def load_style_meta(source) -> dict:
    """加载并最小校验 style_meta（dict 或 JSON 文件路径）。

    校验：version == style-meta-v1、analyze_size 为双元素正数、
    analyze_fps 为正数（缺失/非正抛错——02 契约失败不静默，静默按 25
    兜底会把 30fps 源的时间轴整体错位）、tracks 为列表且逐条含帧区间
    与包络。不合规显式抛 ValueError。返回填充了 render_rules
    缺省值的浅拷贝（原 dict 不被改动）。
    """
    if isinstance(source, dict):
        meta = dict(source)
    else:
        try:
            meta = json.loads(Path(source).read_text(encoding='utf-8-sig'))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"style_meta 不可读: {source}（{exc}）") from exc
    if not isinstance(meta, dict) or meta.get('version') != 'style-meta-v1':
        raise ValueError(
            f"style_meta 版本不受支持: {meta.get('version')!r}"
            "（期望 style-meta-v1）")
    size = meta.get('analyze_size')
    if (not isinstance(size, (list, tuple)) or len(size) < 2
            or not size[0] or not size[1]):
        raise ValueError(f"style_meta.analyze_size 非法: {size!r}")
    try:
        fps = float(meta.get('analyze_fps'))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"style_meta.analyze_fps 非法: {meta.get('analyze_fps')!r}"
            "（帧↔毫秒换算必需，缺失/损坏即拒）") from exc
    if fps <= 0:
        raise ValueError(
            f"style_meta.analyze_fps 非正: {meta.get('analyze_fps')!r}"
            "（帧↔毫秒换算必需）")
    meta['analyze_fps'] = fps
    tracks = meta.get('tracks')
    if not isinstance(tracks, list):
        raise ValueError("style_meta.tracks 缺失或非列表")
    for k, t in enumerate(tracks):
        if not isinstance(t, dict):
            raise ValueError(f"style_meta.tracks[{k}] 非对象")
        try:
            int(t['start_frame'])
            int(t['end_frame'])
            env = t['envelope']
            if not isinstance(env, (list, tuple)) or len(env) < 4:
                raise ValueError
            [float(v) for v in env[:4]]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"style_meta.tracks[{k}] 帧区间/包络字段非法"
                f"（track_id={t.get('track_id')!r}）") from exc
    rules = dict(RENDER_RULES_DEFAULTS)
    rules.update(meta.get('render_rules') or {})
    meta['render_rules'] = rules
    return meta


def _track_ms_window(track: dict, fps: float) -> tuple[int, int]:
    """轨迹帧区间（全局 1-based 含端）→ 毫秒（02 契约换算式）。

    start_ms = round((start_frame - 1) / fps × 1000)；含端帧覆盖到
    end_ms = round(end_frame / fps × 1000)。
    """
    start_ms = round((int(track['start_frame']) - 1) / fps * 1000)
    end_ms = round(int(track['end_frame']) / fps * 1000)
    return start_ms, end_ms


# ============================================================
# 字符脚本分类与排版单元（规范 6：复杂脚本整段 / CJK 逐字 / Latin 按词）
# ============================================================

def _char_script(ch: str) -> str:
    """单码点归属脚本键：cjk/devanagari/thai/arabic/hebrew/regular。

    regular 覆盖拉丁字母、数字、西文标点、空白等其它全部字符
    （CJK 标点与全角形式归 cjk，NotoSansSC 承载）
    ——与服务端 core._char_script 同口径。
    """
    cp = ord(ch)
    if (0x3000 <= cp <= 0x303F or 0x3040 <= cp <= 0x30FF
            or 0x3400 <= cp <= 0x4DBF or 0x4E00 <= cp <= 0x9FFF
            or 0xAC00 <= cp <= 0xD7AF or 0xF900 <= cp <= 0xFAFF
            or 0xFE30 <= cp <= 0xFE4F or 0xFF00 <= cp <= 0xFFEF):
        return 'cjk'
    if 0x0900 <= cp <= 0x097F:
        return 'devanagari'
    if 0x0E00 <= cp <= 0x0E7F:
        return 'thai'
    if (0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F
            or 0x08A0 <= cp <= 0x08FF):
        return 'arabic'
    if 0x0590 <= cp <= 0x05FF:
        return 'hebrew'
    return 'regular'


def _split_script_runs(text: str) -> list[tuple[Optional[str], str]]:
    """文本切成连续同脚本 run；换行保留为 (None, '\\n')。"""
    runs: list[tuple[Optional[str], str]] = []
    cur_script: Optional[str] = None
    cur = ''
    for ch in text:
        if ch == '\n':
            if cur:
                runs.append((cur_script, cur))
                cur, cur_script = '', None
            runs.append((None, '\n'))
            continue
        sc = _char_script(ch)
        if cur and sc == cur_script:
            cur += ch
        else:
            if cur:
                runs.append((cur_script, cur))
            cur, cur_script = ch, sc
    if cur:
        runs.append((cur_script, cur))
    return runs


def _wrap_units(text: str) -> list[tuple[str, str]]:
    """文本切成排版单元 (unit_text, run_script)——规范 6。

    复杂脚本（Arabic/Devanagari/Thai/Hebrew）整 run 作单元（保复杂
    整形）；CJK 逐字；其余按词（含尾随空白，便于换行）；换行是硬边界
    （unit_text == '\\n'）。单元脚本决定测量/绘制字体。
    """
    units: list[tuple[str, str]] = []
    for script, run in _split_script_runs(text):
        if script is None:
            units.append(('\n', 'newline'))
        elif script in COMPLEX_SCRIPTS:
            units.append((run, script))
        elif script == 'cjk':
            for ch in run:
                units.append((ch, script))
        else:
            for m in re.finditer(r'\S+\s*|\s+', run):
                units.append((m.group(0), script))
    return units


def _hex_to_rgb(value, default=(0, 0, 0)) -> tuple[int, int, int]:
    """``#RRGGBB`` → RGB 元组；非法值回退 default。"""
    try:
        text = str(value).strip().lstrip('#')
        if len(text) != 6:
            return default
        return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
    except (TypeError, ValueError):
        return default


# ============================================================
# ffprobe / ffmpeg 基础件（与 lipsync_units 同口径的本地副本，模块保持
# 独立可单测；改动须同步 lipsync_units 同名件）
# ============================================================

def _run_ffmpeg(args: list[str]) -> None:
    """执行 ffmpeg，失败抛 RuntimeError（带 stderr 尾部）。

    命令行超长显式拒（Windows CreateProcess ~32k 字符上限；每条 cue
    一个 PNG 输入，长片**整段**烧录会触顶——错误文本指引走片段级
    烧录/装配分片，后者天然按段分片不受限）。
    """
    cmdline = subprocess.list2cmdline(['ffmpeg', '-y', *args])
    if len(cmdline) > 30000:
        raise RuntimeError(
            f"ffmpeg 命令行超长（{len(cmdline)} 字符 > 30000，Windows 上限"
            "约 32k）：PNG 输入数过多（每条 cue 一个输入）。长片请改用"
            "片段级烧录或装配函数（按段分片，单命令 cue 数恒少）")
    result = subprocess.run(
        ['ffmpeg', '-y', *args],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', errors='ignore',
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {(result.stderr or '')[-300:]}")


def probe_video(path) -> dict:
    """ffprobe 视频流参数：width/height/fps/nb_frames + 容器时长。"""
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
         '-show_entries', 'stream=width,height,r_frame_rate,nb_frames',
         '-show_entries', 'format=duration',
         '-of', 'json', str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8', errors='ignore',
    )
    try:
        data = json.loads(result.stdout or '{}')
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe 输出不可解析: {path}（{exc}）") from exc
    streams = data.get('streams') or []
    if not streams:
        raise RuntimeError(f"无视频流: {path}")
    stream = streams[0]
    rate = str(stream.get('r_frame_rate') or '0/1')
    try:
        num, den = rate.split('/')
        fps = float(num) / float(den) if float(den) else 0.0
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    return {
        'width': int(stream.get('width') or 0),
        'height': int(stream.get('height') or 0),
        'fps': fps,
        'nb_frames': int(stream.get('nb_frames') or 0),
        'duration_s': float(data.get('format', {}).get('duration') or 0.0),
    }


def probe_has_audio(path) -> bool:
    """ffprobe 判断文件是否含音频流。"""
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'a',
         '-show_entries', 'stream=index', '-of', 'csv=p=0', str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8', errors='ignore',
    )
    return bool((result.stdout or '').strip())


def count_video_frames(path) -> int:
    """数视频帧数（nb_frames 缺失/为 0 时回退逐包计数）。"""
    info = probe_video(path)
    if info['nb_frames'] > 0:
        return info['nb_frames']
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
         '-count_packets', '-show_entries', 'stream=nb_read_packets',
         '-of', 'csv=p=0', str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8', errors='ignore',
    )
    try:
        return int((result.stdout or '').strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0


# ============================================================
# 贴字层渲染器（九条规范载体；PIL 全帧 RGBA 层）
# ============================================================

class SubtitleLayerRenderer:
    """逐 cue 渲染全帧 RGBA 贴字层。

    持有 style_meta 解析结果 / 目标帧尺寸 / 字体目录与清单、字体与 cmap
    缓存、去重告警池。anchor_for_cue 按**时间重叠**把 SRT 条目锚到
    style_meta 轨迹（联合包络 + 首个可测 style）；render 出
    (PIL RGBA 图 | None, 本条告警列表)。

    ⚠ 渲染就绪 SRT 的精确形态待窗口B定稿：当前条目↔轨迹按时间重叠匹配
    （容差 ±1 帧），B 定稿后只改 anchor_for_cue。
    """

    def __init__(self, style_meta: dict, frame_w: int, frame_h: int,
                 fonts_dir):
        # load_style_meta 幂等（dict 浅拷贝 + render_rules 补默认值），
        # 传已归一化 meta 重复调用无害
        meta = load_style_meta(style_meta)
        self.rules = meta['render_rules']
        self.fps = float(meta['analyze_fps'])
        self.tracks = meta['tracks']
        self.analyze_w = float(meta['analyze_size'][0])
        self.frame_w = int(frame_w)
        self.frame_h = int(frame_h)
        # 坐标契约：scale = 高清宽 / 分析宽（等比，横竖屏通用）
        self.scale = self.frame_w / self.analyze_w
        self.fonts_dir = Path(fonts_dir)
        # style_meta.fonts 清单 → 脚本键候选（增补在硬编码候选之后）
        self._manifest_names: dict[str, list[str]] = {}
        for entry in meta.get('fonts') or []:
            if not isinstance(entry, dict) or not entry.get('file'):
                continue
            for s in entry.get('scripts') or []:
                key = _MANIFEST_SCRIPT_ALIASES.get(str(s), str(s))
                self._manifest_names.setdefault(key, [])
                if entry['file'] not in self._manifest_names[key]:
                    self._manifest_names[key].append(entry['file'])
        self._font_cache: dict[tuple, ImageFont.FreeTypeFont] = {}
        self._cmap_cache: dict[str, object] = {}
        self.warnings: list[str] = []

    # ── 告警（去重：同前缀只留首条，服务端口径） ──────────────

    def warn(self, message: str, dedup_prefix: Optional[str] = None) -> None:
        prefix = dedup_prefix if dedup_prefix is not None else message
        if not any(w.startswith(prefix) for w in self.warnings):
            self.warnings.append(message)

    # ── 条目 → 轨迹锚（规范 3 垂直锚 / 02 契约多轨迹共现口径） ──

    def anchor_for_cue(self, cue: dict):
        """cue → (box(x0,y0,x1,y1), style|None)；无有效锚返回 None。

        匹配 = 轨迹毫秒窗与 cue 毫秒窗重叠（±1 帧容差）。命中多条
        （堆叠 / 窗口内更替）取**联合包络**；style 取首个带 style 的轨迹
        （02 契约「多轨迹共现」口径；窗口级并集——比服务端逐帧重算更稳，
        堆叠轨迹进出窗口不中途跳位）。包络 ± buffer 外扩后 × scale 换算并
        clamp 进画面（擦除掩蔽），退化盒（宽/高 ≤1px）视为无锚。
        """
        tol = round(1000.0 / self.fps)
        cs, ce = int(cue['start_ms']), int(cue['end_ms'])
        matched = []
        for t in self.tracks:
            ts, te = _track_ms_window(t, self.fps)
            if max(ts - tol, cs) < min(te + tol, ce):
                matched.append(t)
        if not matched:
            return None
        envs = [t['envelope'] for t in matched]
        # 擦除掩蔽：包络四边外扩 buffer——锚 box 即擦除补丁矩形，
        # 贴字块据此盖满补丁，补丁边缘不裸露。
        buf_x = ERASE_COVER_BUFFER_X * self.scale
        buf_y = ERASE_COVER_BUFFER_Y * self.scale
        x0 = min(float(e[0]) for e in envs) * self.scale - buf_x
        x1 = max(float(e[1]) for e in envs) * self.scale + buf_x
        y0 = min(float(e[2]) for e in envs) * self.scale - buf_y
        y1 = max(float(e[3]) for e in envs) * self.scale + buf_y
        x0, y0 = max(0.0, x0), max(0.0, y0)
        x1 = min(float(self.frame_w), x1)
        y1 = min(float(self.frame_h), y1)
        if x1 - x0 <= 1 or y1 - y0 <= 1:
            return None
        style = next((t.get('style') for t in matched if t.get('style')), None)
        return (x0, y0, x1, y1), style

    # ── 渲染参数（规范 1 / 8：to_render_cfg + render_rules 兜底） ──

    def _render_cfg(self, style: Optional[dict]) -> dict:
        """轨迹 style → 高清像素域渲染参数（规范 8 优先级：
        轨迹 style > render_rules 默认）。font_px 出自 to_render_cfg
        （规范 1 高度锁定的字号来源）。
        """
        cfg = to_render_cfg(style, self.scale, {
            'font_size_ratio': self.rules['font_size_ratio']})
        cfg.setdefault('color', self.rules['default_color'])
        cfg.setdefault('stroke_px', int(self.rules['default_stroke_px']))
        cfg.setdefault('stroke_color', self.rules['default_stroke_color'])
        cfg.setdefault('weight', 'regular')
        # 底影（规范 8 建议项）：偏移 = default_stroke_px 一半量级、
        # 色 = default_stroke_color（与服务端默认 shadow_px=2 对齐）
        cfg['shadow_px'] = int(cfg.get(
            'shadow_px', max(1, round(self.rules['default_stroke_px'] / 2))))
        cfg['shadow_color'] = self.rules['default_stroke_color']
        return cfg

    # ── 字体解析（规范 7：静态字重 → VF variation → Regular 回退） ──

    def _resolve_font(self, script: str, weight: str) -> tuple[Path, str]:
        """在字体目录找脚本字体，返回 (路径, 实际脚本键)。

        顺序镜像服务端 core._resolve_font：① 静态字重文件
        （NotoSans{家族}-{Weight}.{ext}）；② 可变字体；③ 基础清单；
        ④ style_meta.fonts 清单增补；regular 兜底；全缺时目录内任一字体
        文件兜底；目录空/缺则 RuntimeError 列期望（字体包不入库，
        部署方放置）。
        """
        order = [script] if script == 'regular' else [script, 'regular']
        for name in order:
            for fn in self._weight_font_candidates(name, weight):
                path = self.fonts_dir / fn
                if path.is_file():
                    return path, name
        try:
            for fn in sorted(os.listdir(self.fonts_dir)):
                if fn.lower().endswith(_FONT_EXTS):
                    return self.fonts_dir / fn, 'fallback'
        except OSError:
            pass
        expected = sorted({fn for fns in _FONT_FILES.values() for fn in fns})
        raise RuntimeError(
            f"字幕渲染字体缺失：请把 Noto 系列字体放入 {self.fonts_dir}"
            f"（期望文件任选其一：{', '.join(expected[:8])}…）")

    def _weight_font_candidates(self, script: str, weight: str) -> list[str]:
        """按「静态字重 → VF → 基础清单 → 清单增补」排列候选文件名。"""
        if weight not in _WEIGHT_TITLE or weight == 'regular':
            names = list(_FONT_FILES.get(script, []))
            for fn in _VARIABLE_FONT_FILES.get(script, []):
                if fn not in names:
                    names.append(fn)
        else:
            title = _WEIGHT_TITLE[weight]
            names = [f'{family}-{title}{ext}'
                     for family in _WEIGHT_FONT_FAMILIES.get(script, [])
                     for ext in _FONT_EXTS]
            for fn in (_VARIABLE_FONT_FILES.get(script, [])
                       + _FONT_FILES.get(script, [])):
                if fn not in names:
                    names.append(fn)
        for fn in self._manifest_names.get(script, []):
            if fn not in names:
                names.append(fn)
        return names

    def _load_font(self, path: Path, size: int, weight: str
                   ) -> ImageFont.FreeTypeFont:
        """按字重加载字体（缓存键含字重）：VF 用 set_variation_by_name
        挂 Regular/Medium/Bold 实例；静态字体无该实例时回退默认实例并
        告警（去重；规范 7）。
        """
        weight = weight if weight in _WEIGHT_TITLE else 'regular'
        key = (str(path), int(size), weight)
        if key in self._font_cache:
            return self._font_cache[key]
        font = ImageFont.truetype(str(path), int(size))
        if weight != 'regular':
            title = _WEIGHT_TITLE[weight]
            names: list[str] = []
            try:
                names = [n.decode('utf-8', 'ignore')
                         if isinstance(n, bytes) else str(n)
                         for n in font.get_variation_names()]
            except Exception:  # noqa: BLE001 —— 静态字体无变体轴
                names = []
            # 镜像服务端：实例在列且挂载成功才静默；挂载失败/不在列/
            # 静态文件名无字重后缀 → 告警并回退默认实例
            applied = False
            if title in names:
                try:
                    font.set_variation_by_name(title)
                    applied = True
                except Exception:  # noqa: BLE001
                    pass
            if not applied and f'-{title}.' not in os.path.basename(str(path)):
                self.warn(
                    f"字体不支持可变字重 {weight}"
                    f"（{os.path.basename(str(path))}），已用默认实例",
                    dedup_prefix='字体不支持可变字重')
        self._font_cache[key] = font
        return font

    # ── 字形覆盖检查（fontTools 精确 → PIL .notdef 兜底） ──────

    def _font_cmap(self, path: Path):
        try:
            from fontTools.ttLib import TTFont  # noqa: PLC0415
        except ImportError:
            return None
        try:
            tt = TTFont(str(path), fontNumber=0)
            try:
                return set(tt.getBestCmap().keys())
            finally:
                tt.close()
        except Exception:  # noqa: BLE001
            return None

    def _get_cmap(self, path: Path):
        key = str(path)
        if key not in self._cmap_cache:
            self._cmap_cache[key] = self._font_cmap(path)
        return self._cmap_cache[key]

    @staticmethod
    def _glyph_sig(font: ImageFont.FreeTypeFont, ch: str):
        m = font.getmask(ch)
        return (m.size, bytes(m))

    @staticmethod
    def _glyph_nonempty(font: ImageFont.FreeTypeFont, ch: str) -> bool:
        m = font.getmask(ch)
        return m.size[0] > 0 and m.size[1] > 0 and any(bytes(m))

    def _missing_char(self, path: Path, text: str, size: int):
        """text 中在字体里缺字形的第一个字符；全覆盖返回 None。

        优先 fontTools cmap（精确）；不可用退化为「字形位图 == .notdef
        位图」比较（U+0378 为未分配码点，几乎必落 .notdef）——
        与服务端 core._missing_char 同口径。
        """
        chars = [ch for ch in text if not ch.isspace()]
        if not chars:
            return None
        cmap = self._get_cmap(path)
        if cmap is not None:
            for ch in chars:
                if ord(ch) not in cmap:
                    return ch
            return None
        font = ImageFont.truetype(str(path), size)
        if not self._glyph_nonempty(font, 'M'):
            return None  # 参照字形也空：字体异常，判定不可信
        nd = self._glyph_sig(font, '\u0378')
        for ch in chars:
            sig = self._glyph_sig(font, ch)
            if sig == nd or not self._glyph_nonempty(font, ch):
                return ch
        return None

    def _choose_run_font(self, run_script: str, run_text: str, size: int,
                         weight: str) -> ImageFont.FreeTypeFont:
        """为单个 run 选字体；缺字形 fallback 到 Regular 并告警（去重）。

        主字体缺字形时回退 NotoSans-Regular；仍缺则用 Regular 画并告警
        （含缺失脚本与样本字符）——与服务端 core._choose_run_font 同口径。
        """
        primary = run_script if run_script != 'newline' else 'regular'
        p_path, p_used = self._resolve_font(primary, weight)
        if self._missing_char(p_path, run_text, size) is None:
            return self._load_font(p_path, size, weight)
        r_path, r_used = self._resolve_font('regular', weight)
        miss = self._missing_char(r_path, run_text, size)
        sample = miss or next(
            (ch for ch in run_text if not ch.isspace()), '')
        if r_used != primary:
            prefix = f'字体回退：{primary}→{r_used}'
            self.warn(
                f'{prefix}（缺字形脚本 {run_script}，样本 {sample!r}）',
                dedup_prefix=prefix)
        else:
            prefix = f'字体缺字形：{run_script}'
            self.warn(
                f'{prefix} run 在 {r_used} 中无 {sample!r}（仍绘制）',
                dedup_prefix=prefix)
        return self._load_font(r_path, size, weight)

    # ── 排版与渲染（规范 1-5 / 8-9 的字号·换行·行距·颜色载体） ──

    def _layout_lines(self, draw: ImageDraw.ImageDraw,
                      units: list[tuple[str, str]], size: int, box_w: float,
                      weight: str):
        """按单元宽度换行，返回每行 [(text, font, width)]。

        单单元超宽返回 None（交给缩字号）；镜像服务端
        core._layout_lines（含按词单元的尾随空白换行口径）。
        """
        font_cache: dict[tuple[str, str], ImageFont.FreeTypeFont] = {}

        def _font_for(script: str, text: str):
            key = (script, text)
            if key not in font_cache:
                font_cache[key] = self._choose_run_font(
                    script, text, size, weight)
            return font_cache[key]

        lines: list[list[tuple[str, object, float]]] = [[]]
        line_w = 0.0
        for text, script in units:
            if script == 'newline':
                lines.append([])
                line_w = 0.0
                continue
            font = _font_for(script, text)
            w = float(draw.textlength(text, font=font))
            if w > box_w and text.strip():
                return None  # 单单元超宽：交给缩字号
            if lines[-1] and line_w + w > box_w:
                lines.append([])
                line_w = 0.0
            lines[-1].append((text, font, w))
            line_w += w
        lines = [ln for ln in lines if ln]
        return lines or None

    def _fit_text_layout(self, draw: ImageDraw.ImageDraw, text: str,
                         box_w: float, box_h: float, cfg: dict):
        """求排版 (lines, line_h, size)；放不下返回 None——规范 1/2/4/5。

        轨迹 style 提供 font_px 时进入**高度锁定**（规范 1）：字号 =
        font_px（不按行数均分、不随换行缩），换行宽度 = 调用方给的
        wrap_w（规范 2：画面 × wrap_width_ratio，不受原框约束），行距 =
        字号 × line_leading（规范 5）；超 max_lines 才按 0.9 步进缩到
        min_font_ratio 下限（规范 4），仍放不下由调用方跳过并告警。
        无 font_px（探针失败/外部计划）沿用包络高均分旧几何（服务端
        同款兜底）。
        """
        max_lines = int(self.rules['max_lines'])
        ratio = float(self.rules['font_size_ratio'])
        min_ratio = float(self.rules['min_font_ratio'])
        leading = float(self.rules['line_leading'])
        weight = str(cfg.get('weight', 'regular'))
        units = _wrap_units(text)
        base_px = cfg.get('font_px')
        if base_px:
            size = int(max(1, round(float(base_px))))
            line_h = size * leading
            lines = self._layout_lines(draw, units, size, box_w, weight)
            if lines is not None and len(lines) <= max_lines:
                return lines, line_h, size
            size_min = max(1, int(size * min_ratio))
            s = size
            while s >= size_min:
                lines = self._layout_lines(draw, units, s, box_w, weight)
                if lines is not None and len(lines) <= max_lines:
                    return lines, s * leading, s
                s = int(s * 0.9)
            return None
        for n_lines in range(1, max_lines + 1):
            line_h = box_h / float(n_lines)
            size = int(max(1, line_h * ratio))
            lines = self._layout_lines(draw, units, size, box_w, weight)
            if lines is not None and len(lines) <= n_lines:
                return lines, line_h, size
        line_h = box_h / float(max(1, max_lines))
        size0 = int(max(1, line_h * ratio))
        size_min = max(1, int(size0 * min_ratio))
        s = size0
        while s >= size_min:
            lines = self._layout_lines(draw, units, s, box_w, weight)
            if lines is not None and len(lines) <= max_lines:
                return lines, line_h, s
            s = int(s * 0.9)
        return None

    def uniform_font_px(self, entries: list[dict]) -> Optional[int]:
        """全片统一字号：所有参与 cue 均放得下的最大字号（2026-12-14 裁决）。

        逐条目求自身「最大可容纳字号」——以补丁 1 行档字号
        int(box_h × font_size_ratio) 为上界，按 render(force_px) 同款
        超限收缩（wrap_w = 帧宽 × wrap_width_ratio、max_lines、0.9 步进、
        min_font_ratio 下限）求最大可放字号。anchor 为 None / 空文本的
        条目不参与（与烧录循环跳过口径一致）；缩至下限仍放不下的条目
        也不参与——此类条目渲染期在统一字号收缩区间内放得下时会以小于
        统一值的字号渲染（静默），仍放不下才 overflow 告警。
        统一字号计算内不硬失败。
        返回参与条目的最小值；无参与条目返回 None（render 退化为按
        补丁高均分的旧行为）。
        """
        ratio = float(self.rules['font_size_ratio'])
        wrap_w = int(self.frame_w * self.rules['wrap_width_ratio'])
        # draw 只用于测宽：临时小图上建 ImageDraw，不开全帧 RGBA
        draw = ImageDraw.Draw(Image.new('RGB', (1, 1)))
        best: Optional[int] = None
        for cue in entries:
            text = (cue.get('text') or '').strip()
            if not text:
                continue
            anchor = self.anchor_for_cue(cue)
            if anchor is None:
                continue
            box, style = anchor
            box_h = box[3] - box[1]
            cfg = self._render_cfg(style)
            cfg.pop('font_px', None)  # 擦除掩蔽：字号不取墨迹高度锁定
            cfg['font_px'] = int(max(1, box_h * ratio))  # 1 行档字号为上界
            fit = self._fit_text_layout(draw, text, wrap_w, box_h, cfg)
            if fit is None:
                continue  # 缩至下限仍放不下：不参与（渲染期再告警）
            size = int(fit[2])
            best = size if best is None else min(best, size)
        return best

    def render(self, text: str, box: tuple[float, float, float, float],
               style: Optional[dict], *,
               force_px: Optional[int] = None
               ) -> tuple[Optional[Image.Image], list[str]]:
        """把一条文本渲染成全帧 RGBA 贴字层——规范 3 / 8 的绘制载体。

        水平画面居中（center_x）；填充 = cfg.color、描边宽 = cfg.stroke_px、
        描边色 = cfg.stroke_color、底影 = (shadow_px 偏移,
        default_stroke_color)。（擦除掩蔽：box = 包络 ± buffer 的擦除
        补丁，块竖向居中于补丁）

        force_px：全片统一字号（2026-12-14 裁决，入口由
        uniform_font_px 全局算出）。非空时跳过行数档位字号、直接以
        force_px 起步，超限仍按 wrap_w / max_lines / 0.9 步进 /
        min_font_ratio 收缩，仍放不下返回 (None, 告警)。为空时保持
        按补丁高均分的行数档位旧行为（兼容旧调用与单测）。
        放不下（缩至下限仍超行数）返回 (None, 告警)。
        """
        x0, y0, x1, y1 = box
        box_h = y1 - y0
        cfg = self._render_cfg(style)
        # 擦除掩蔽：弃用墨迹高度锁定（font_px），字号改按补丁高均分
        # ——行数恰满时行高×行数=补丁高；不足时 render 竖向居中补丁。
        cfg.pop('font_px', None)
        if force_px:
            # 字号统一：全片统一字号起步，走高度锁定分支的超限收缩
            cfg['font_px'] = int(force_px)
        wrap_w = int(self.frame_w * self.rules['wrap_width_ratio'])
        center_x = self.frame_w / 2.0
        img = Image.new('RGBA', (self.frame_w, self.frame_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        fit = self._fit_text_layout(draw, text, wrap_w, box_h, cfg)
        if fit is None:
            msg = (f"文本放不下（超 {self.rules['max_lines']} 行且缩至"
                   f" {self.rules['min_font_ratio']} 下限），跳过："
                   f"{text[:20]!r}")
            return None, [msg]
        lines, line_h, _size = fit
        stroke = int(cfg['stroke_px'])
        shadow = int(cfg['shadow_px'])
        fill = _hex_to_rgb(cfg['color'], (255, 255, 255))
        stroke_color = _hex_to_rgb(cfg['stroke_color'], (0, 0, 0))
        shadow_color = _hex_to_rgb(cfg['shadow_color'], (0, 0, 0))
        # 擦除掩蔽：文本块竖向居中于补丁——行数恰满时铺满（top=y0），
        # 实际行数少于档位时对称居中，不再整块贴底留整条上裸带。
        # 防御性下钳：块高超 box（_fit_text_layout 残留 font_px 分支
        # 多行、生产不可达）时块顶不出补丁上沿。
        top = max(y0, y0 + int(round((box_h - line_h * len(lines)) / 2.0)))
        for j, segments in enumerate(lines):
            total_w = sum(seg[2] for seg in segments)
            tx = center_x - total_w / 2.0
            ty = top + j * line_h
            for seg_text, font, seg_w in segments:
                if shadow > 0:
                    draw.text((tx + shadow, ty + shadow), seg_text,
                              font=font, fill=shadow_color)
                draw.text((tx, ty), seg_text, font=font, fill=fill,
                          stroke_width=stroke, stroke_fill=stroke_color)
                tx += seg_w
        return img, []


# ============================================================
# 烧录（单视频：cue PNG + overlay 链 + enable 时间窗）
# ============================================================

def _overlay_chain(base_label: str, png_input_start: int,
                   windows: list[tuple[float, float]]
                   ) -> tuple[list[str], str]:
    """构造贴字 overlay 链片段，返回 (片段列表, 末级标签)。

    每条 cue 一个 PNG 输入（序号 png_input_start 起），enable 窗口 =
    between(t, 起, 止)（含端点；主画面时间轴秒）。零 cue 时返回
    ([], base_label)——调用方直接续接尾链。
    """
    parts: list[str] = []
    cur = base_label
    for k, (a, b) in enumerate(windows):
        idx = png_input_start + k
        parts.append(
            f"[{cur}][{idx}:v]overlay=enable='between(t,"
            f"{max(0.0, a):.3f},{b:.3f})'[ov{k}]")
        cur = f"ov{k}"
    return parts, cur


def _extend_cue_windows(entries: list[dict], fps: float,
                         duration_s: float) -> None:
    """擦除掩蔽：非空 cue 显示窗前后各外延 pad 帧，盖住擦除 mask 的
    时间外扩（轨迹区间 ±pad 帧）——原窗边界处补丁裸露的跳变被字幕
    盖住。

    钳制：起点不早于 0、终点不晚于 duration_s；与相邻**非空** cue
    不重叠——间隙不足 2×pad 时按两窗原边界中点对分。空文本条目既不
    外延也不挡道（它本来不渲染，盖住其窗口区正是目的）。新窗永不
    缩窄于原窗。内部按 start_ms 升序排序处理，不依赖 SRT 文件序
    （parse_srt 不校验时间序）。原地改写 start_ms / end_ms。
    """
    pad_ms = round(ERASE_COVER_PAD_FRAMES * 1000.0 / max(fps, 1e-6))
    dur_ms = round(float(duration_s) * 1000.0) if duration_s else None
    rendered = [e for e in entries if (e.get('text') or '').strip()]
    rendered.sort(key=lambda e: int(e['start_ms']))
    orig = [(int(e['start_ms']), int(e['end_ms'])) for e in rendered]
    for i, cue in enumerate(rendered):
        start, end = orig[i]
        new_start = start - pad_ms
        if i > 0:
            prev_end = orig[i - 1][1]
            new_start = max(new_start, (prev_end + start) // 2)
        new_start = max(0, min(start, new_start))
        new_end = end + pad_ms
        if i + 1 < len(rendered):
            next_start = orig[i + 1][0]
            new_end = min(new_end, (end + next_start) // 2)
        if dur_ms is not None:
            new_end = min(new_end, dur_ms)
        new_end = max(end, new_end)
        cue['start_ms'], cue['end_ms'] = new_start, new_end


def _collect_cue_layers(renderer: SubtitleLayerRenderer, entries: list[dict],
                        offset_s: float, duration_s: float,
                        png_dir: Path, force_px: Optional[int] = None
                        ) -> tuple[list[tuple[Path, float, float]],
                                                dict]:
    """渲染本时间轴（[0, duration_s]）内的 cue 层 PNG。

    cue 全局窗口平移 offset_s 后与 [0, duration_s] 取交；不交（属其它
    片段，片段模式正常）静默跳过——**窗口归属先行**（空文本等条目级
    缺陷也只在其窗口所在段计数，跨段条目不重复计）。返回
    ([(png, 起, 止)] 本地时间轴窗口, 跳过计数 dict)。

    force_px：全片统一字号（调用方由 uniform_font_px 全局算好一次，
    跨段装配全段共用），原样转发给每条 cue 的 render。

    跳过计数按**条目序号集合**累计（同一条目跨段只算一次），由调用方
    跨段合并后经 _emit_skip_warnings 统一告警（02 契约「总数一条」
    口径——不在本函数内逐段告警，避免前缀去重互相吞计数）。
    """
    png_dir.mkdir(parents=True, exist_ok=True)
    out: list[tuple[Path, float, float]] = []
    counts = {'empty': set(), 'no_anchor': set(), 'overflow': set()}
    for cue in entries:
        ls = cue['start_ms'] / 1000.0 - offset_s
        le = min(cue['end_ms'] / 1000.0 - offset_s, duration_s)
        ls = max(ls, 0.0)
        if le <= ls:
            continue  # 窗口不属本段时间轴（含条目级缺陷：归其窗口所在段计）
        text = (cue.get('text') or '').strip()
        if not text:
            counts['empty'].add(cue['index'])
            continue
        anchor = renderer.anchor_for_cue(cue)
        if anchor is None:
            counts['no_anchor'].add(cue['index'])
            continue
        box, style = anchor
        img, _cue_warns = renderer.render(text, box, style, force_px=force_px)
        if img is None:
            counts['overflow'].add(cue['index'])
            continue
        png = png_dir / f"cue_{cue['index']:06d}.png"
        img.save(png)
        out.append((png, ls, le))
    return out, counts


def _emit_skip_warnings(renderer: SubtitleLayerRenderer, counts: dict) -> None:
    """跳过类告警统一出口（02 契约：计数汇总一条，不逐条刷屏）。"""
    if counts['empty']:
        renderer.warn(f"空文本跳过 {len(counts['empty'])} 条",
                      dedup_prefix='空文本跳过')
    if counts['no_anchor']:
        idx = sorted(counts['no_anchor'])
        renderer.warn(
            f"无匹配轨迹跳过 {len(idx)} 条（时间重叠 ±1 帧容差内无活跃"
            f"轨迹或包络退化；条目 {idx[:10]}）",
            dedup_prefix='无匹配轨迹跳过')
    if counts['overflow']:
        idx = sorted(counts['overflow'])
        renderer.warn(
            f"文本放不下跳过 {len(idx)} 条（缩至下限仍超 max_lines；"
            f"条目 {idx[:10]}）",
            dedup_prefix='文本放不下跳过')


def _merge_skip_counts(total: dict, counts: dict) -> None:
    """跨段合并跳过计数（集合并集：同一条目跨段只算一次）。"""
    for key in total:
        total[key] |= counts[key]


def burn_subtitles(video_in, srt, style_meta, fonts_dir, out_path,
                   *, timeline_offset_s: float = 0.0) -> list[str]:
    """把译制字幕烧进单个视频（片段或整段），返回告警列表。

    - srt / style_meta：str / Path / dict（见模块 docstring 输入契约）。
    - timeline_offset_s：该视频在全局时间轴上的起点秒（片段模式平移
      cue 窗口；整段传 0）。
    - 时间轴 = SRT 条目时间（规范 9），文本 = 条目文本。
    - 输出保持输入帧数 / 分辨率；有音轨则无损透传（-c:a copy）；
      无 cue 时原样重封装（-c copy，不重编码）。
    - 失败（ffmpeg / 校验不过）抛 RuntimeError，产物原子替换不留半成品。
    """
    video_in, out_path = Path(video_in), Path(out_path)
    meta = load_style_meta(style_meta)
    entries = parse_srt(_read_text_source(srt))
    info = probe_video(video_in)
    frame_w, frame_h = info['width'], info['height']
    duration = info['duration_s'] or (
        count_video_frames(video_in) / (info['fps'] or 25.0))
    has_audio = probe_has_audio(video_in)
    renderer = SubtitleLayerRenderer(meta, frame_w, frame_h, fonts_dir)
    _extend_cue_windows(entries, meta['analyze_fps'], duration)
    # 字号统一（2026-12-14 裁决）：入口算一次全片统一字号，逐 cue 共用
    # ——锚基于外延后的 cue 窗口，与渲染循环匹配口径一致
    force_px = renderer.uniform_font_px(entries)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='subburn_') as td:
        tmpdir = Path(td)
        cue_windows, counts = _collect_cue_layers(
            renderer, entries, float(timeline_offset_s), duration, tmpdir,
            force_px=force_px)
        _emit_skip_warnings(renderer, counts)
        tmp_out = out_path.with_name(
            out_path.stem + _BURNING_SUFFIX + out_path.suffix)
        try:
            if not cue_windows:
                _run_ffmpeg(['-i', str(video_in), '-c', 'copy',
                             str(tmp_out)])
            else:
                parts, cur = _overlay_chain('0:v', 1,
                                            [(a, b) for _, a, b in
                                             cue_windows])
                parts.append(f"[{cur}]format=yuv420p[vout]")
                flt_file = tmpdir / 'filter.txt'
                flt_file.write_text(';'.join(parts), encoding='utf-8')
                args = ['-i', str(video_in)]
                for png, _, _ in cue_windows:
                    args += ['-i', str(png)]
                args += ['-filter_complex_script', str(flt_file),
                         '-map', '[vout]']
                if has_audio:
                    args += ['-map', '0:a?', '-c:a', 'copy']
                args += [*_BURN_VCODEC_ARGS, str(tmp_out)]
                _run_ffmpeg(args)
            reason = _validate_burned(tmp_out, video_in, info)
        except Exception:
            tmp_out.unlink(missing_ok=True)
            raise
        if reason is not None:
            tmp_out.unlink(missing_ok=True)
            raise RuntimeError(f"贴字烧录校验失败: {reason}")
        tmp_out.replace(out_path)
    return renderer.warnings


def _validate_burned(out_path: Path, in_path: Path, in_info: dict
                     ) -> Optional[str]:
    """烧录产物校验：分辨率一致、帧数一致（±1）、时长偏差 <0.5s。"""
    try:
        out_info = probe_video(out_path)
    except RuntimeError as exc:
        return str(exc)
    if (out_info['width'], out_info['height']) != \
            (in_info['width'], in_info['height']):
        return (f"分辨率 {out_info['width']}x{out_info['height']} != "
                f"输入 {in_info['width']}x{in_info['height']}")
    expect_frames = in_info['nb_frames'] or count_video_frames(in_path)
    actual_frames = out_info['nb_frames'] or count_video_frames(out_path)
    if abs(actual_frames - expect_frames) > 1:
        return f"帧数 {actual_frames} != 输入 {expect_frames}（±1 容差）"
    if in_info['duration_s'] and out_info['duration_s'] and \
            abs(out_info['duration_s'] - in_info['duration_s']) > 0.5:
        return (f"时长 {out_info['duration_s']:.3f}s 与输入 "
                f"{in_info['duration_s']:.3f}s 偏差超 0.5s")
    return None


# ============================================================
# 装配挂点 1：擦除片段列表铺满时间轴 → 贴字成片
# ============================================================

def assemble_subtitled_video(segment_videos, segment_starts_s, srt,
                             style_meta, fonts_dir, out_path, *,
                             warnings: Optional[list] = None
                             ) -> Optional[str]:
    """擦除片段列表（铺满时间轴）+ 渲染 SRT + style_meta + 字体包 → 贴字成片。

    单趟 ffmpeg：逐片段贴字（cue 窗口按片段起点平移、与片段时长取交，
    跨段 cue 各段渲染各段烧）→ 统一 fps（各段实测一致值）→ format →
    concat。产物为**纯视频轨**（擦除片段无音轨；混音归主流程——与
    lipsync 装配链分工一致）。

    成功返回 None；失败返回原因文本（镜像 assemble_lipsync_video 协议：
    临时件 + ffprobe 校验 + 原子替换，失败路径保留旧产物）。
    warnings 传列表则追加渲染告警（02 告警协议）。
    """
    segments = [Path(p) for p in segment_videos]
    starts = [float(s) for s in segment_starts_s]
    if len(segments) != len(starts):
        return (f"segment_videos 与 segment_starts_s 数量不一致"
                f"（{len(segments)} vs {len(starts)}）")
    if not segments:
        return "擦除片段列表为空"
    for seg in segments:
        if not seg.is_file():
            return f"擦除片段缺失: {seg}"

    infos = []
    for seg in segments:
        try:
            infos.append(probe_video(seg))
        except RuntimeError as exc:
            return str(exc)
    frame_w, frame_h = infos[0]['width'], infos[0]['height']
    fps = infos[0]['fps'] or _WORK_FPS
    for i, inf in enumerate(infos):
        if (inf['width'], inf['height']) != (frame_w, frame_h):
            return (f"片段 {i + 1} 分辨率 {inf['width']}x{inf['height']}"
                    f" != 首段 {frame_w}x{frame_h}")
        if abs(inf['fps'] - fps) > 0.01:
            return (f"片段 {i + 1} 帧率 {inf['fps']:.3f} != 首段 "
                    f"{fps:.3f}（concat 需一致）")
    # starts 铺满连续性校验（本函数契约 = 片段铺满时间轴；起点传错会
    # 静默贴错位置，违例显式拒绝——±0.5s 容差吸收容器时长毫秒级抖动）
    if starts[0] < 0:
        return f"segment_starts_s[0] 为负（{starts[0]}）"
    for i in range(len(starts) - 1):
        if not infos[i]['duration_s']:
            continue  # 探针缺时长（罕见）：该项不校验
        gap = starts[i + 1] - (starts[i] + infos[i]['duration_s'])
        if abs(gap) > 0.5:
            return (f"segment_starts_s[{i + 1}]={starts[i + 1]} 与段 {i + 1} "
                    f"实测时长不衔接（差 {gap:+.3f}s，±0.5s 容差）——"
                    f"非铺满时间轴布局或起点传错")
    expect_frames = sum(inf['nb_frames'] or count_video_frames(seg)
                        for inf, seg in zip(infos, segments))
    expect_duration = sum(inf['duration_s'] for inf in infos)

    meta = load_style_meta(style_meta)
    entries = parse_srt(_read_text_source(srt))
    renderer = SubtitleLayerRenderer(meta, frame_w, frame_h, fonts_dir)
    _extend_cue_windows(entries, meta['analyze_fps'], expect_duration)
    # 字号统一（2026-12-14 裁决）：全量条目算一次、全段共用——anchor
    # 匹配按时间窗，与片段切分无关，逐段各算会因段内条目子集不同而
    # 得到不同字号（跨段字号跳变）
    force_px = renderer.uniform_font_px(entries)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(
        out_path.stem + _BURNING_SUFFIX + out_path.suffix)
    with tempfile.TemporaryDirectory(prefix='subasm_') as td:
        tmpdir = Path(td)
        try:
            # 逐段贴字（PNG 输入全局编号：段数之后顺延）
            parts: list[str] = []
            labels: list[str] = []
            seg_windows: list[list[tuple[Path, float, float]]] = []
            totals = {'empty': set(), 'no_anchor': set(), 'overflow': set()}
            png_input = len(segments)
            for i, (seg, inf, start) in enumerate(
                    zip(segments, infos, starts)):
                windows, counts = _collect_cue_layers(
                    renderer, entries, start,
                    inf['duration_s'] or 1e9, tmpdir / f'seg{i}',
                    force_px=force_px)
                _merge_skip_counts(totals, counts)
                seg_windows.append(windows)
                seg_parts, cur = _overlay_chain(
                    f'{i}:v', png_input, [(a, b) for _, a, b in windows])
                png_input += len(windows)
                label = f'[sg{i}]'
                seg_parts.append(
                    f"[{cur}]fps={fps:g},format=yuv420p{label}")
                parts += seg_parts
                labels.append(label)
            # 跳过计数跨段合并后统一告警（02 契约「总数一条」口径）
            _emit_skip_warnings(renderer, totals)
            parts.append(f"{''.join(labels)}concat=n={len(labels)}:"
                         f"v=1:a=0[vout]")
            flt_file = tmpdir / 'filter.txt'
            flt_file.write_text(';'.join(parts), encoding='utf-8')
            args: list[str] = []
            for seg in segments:
                args += ['-i', str(seg)]
            # PNG 输入按窗口分配序直接追加（不用 glob 排序——窗口序即
            # _overlay_chain 的输入序号序，与 cue 序号宽度无关）
            for windows in seg_windows:
                for png, _, _ in windows:
                    args += ['-i', str(png)]
            args += ['-filter_complex_script', str(flt_file),
                     '-map', '[vout]', *_BURN_VCODEC_ARGS, str(tmp_out)]
            _run_ffmpeg(args)
            reason = _validate_assembled_concat(
                tmp_out, expect_frames, frame_w, frame_h, expect_duration)
        except RuntimeError as exc:
            tmp_out.unlink(missing_ok=True)
            return str(exc)
        except OSError as exc:
            tmp_out.unlink(missing_ok=True)
            return f"装配落盘失败: {exc}"
        if reason is not None:
            tmp_out.unlink(missing_ok=True)
            return reason
        try:
            tmp_out.replace(out_path)
        except OSError as exc:
            tmp_out.unlink(missing_ok=True)
            return f"装配产物落盘替换失败: {exc}"
    if warnings is not None:
        warnings.extend(renderer.warnings)
    return None


def _validate_assembled_concat(path: Path, expect_frames: int,
                               expect_w: int, expect_h: int,
                               expect_duration_s: float) -> Optional[str]:
    """拼接成片校验：分辨率 / 帧数 / 时长。

    固定容差：帧数 ±2、时长 ±1.0s（单趟确定性 concat + fps 滤镜正常
    路径零漂移，容差只兜编码器计数抖动，不随段数缩放）。
    """
    try:
        info = probe_video(path)
    except RuntimeError as exc:
        return str(exc)
    if (info['width'], info['height']) != (expect_w, expect_h):
        return (f"分辨率 {info['width']}x{info['height']} != "
                f"{expect_w}x{expect_h}")
    n_frames = info['nb_frames'] or count_video_frames(path)
    if abs(n_frames - expect_frames) > 2:
        return f"总帧数 {n_frames} != 段帧数和 {expect_frames}（±2 容差）"
    if info['duration_s'] and expect_duration_s and \
            abs(info['duration_s'] - expect_duration_s) > 1.0:
        return (f"时长 {info['duration_s']:.3f}s 与段时长和 "
                f"{expect_duration_s:.3f}s 偏差超 1s")
    return None


# ============================================================
# 装配挂点 2：原片基底 + 擦除段替换 + 贴字（复用 lipsync_units 链）
# ============================================================

def assemble_splice_subtitled(
    original_video, segment_videos, segment_frames, n_total_frames, srt,
    style_meta, fonts_dir, out_path, *,
    target_wh: Optional[tuple[int, int]] = None,
    logo_png=None, logo_height_ratio: float = 0.055,
    logo_corner: str = 'auto', logo_hold: float = 60.0,
    logo_fade: float = 1.0, logo_rest: float = 2.0, logo_pop: bool = True,
    warnings: Optional[list] = None,
) -> Optional[str]:
    """原片基底 + 擦除段替换 + 贴字 → 纯视频成片（lipsync 装配链兼容）。

    - segment_frames：各擦除段的**全局 1-based 含端帧区间**（字幕服务
      plan 口径；本函数内部转 lipsync 的 0-based 基底裁剪网格）。
    - 贴字在 concat 产物 [vcat] 上按**全局时间轴**烧（cue 时间即原片
      时间轴，不裁到段边界——原片时间轴连续）。
    - 擦除段须 25fps CFR、分辨率 = 交付分辨率（cut_hd_slice 同款口径；
      段级校验不过返回原因文本）。
    - logo 链复用 lipsync_units.build_assembly_logo_chain，叠加在字幕
      之上；target_wh 语义同 assemble_lipsync_video（基底缩放、段片不
      缩放）。混音不在此做（主流程 final.mp3 阶段处理）。
    - 成功返回 None；失败返回原因文本（临时件 + 校验 + 原子替换）。
    """
    import lipsync_units as lsu  # noqa: PLC0415 —— 惰性导入保持本模块独立

    original_video = Path(original_video)
    segments = [Path(p) for p in segment_videos]
    n_total = int(n_total_frames)
    if len(segments) != len(segment_frames):
        return (f"segment_videos 与 segment_frames 数量不一致"
                f"（{len(segments)} vs {len(segment_frames)}）")
    for seg in segments:
        if not seg.is_file():
            return f"擦除片段缺失: {seg}"

    try:
        orig_info = probe_video(original_video)
    except RuntimeError as exc:
        return str(exc)
    orig_w, orig_h = orig_info['width'], orig_info['height']
    out_w, out_h = target_wh or (orig_w, orig_h)
    duration = orig_info['duration_s'] or (
        count_video_frames(original_video) / _WORK_FPS)

    # 段级校验：25fps CFR 网格 + 交付分辨率 + 帧数 = 声明区间帧数
    covered: list[tuple[int, int]] = []
    for i, (seg, (sf, ef)) in enumerate(zip(segments, segment_frames)):
        sf, ef = int(sf), int(ef)
        if ef < sf or sf < 1 or ef > n_total:
            return (f"段 {i + 1} 帧区间 [{sf},{ef}] 越界"
                    f"（总帧 {n_total}）")
        try:
            info = probe_video(seg)
        except RuntimeError as exc:
            return str(exc)
        if abs(info['fps'] - _WORK_FPS) > 0.01:
            return (f"段 {i + 1} 帧率 {info['fps']:.3f} != "
                    f"{_WORK_FPS}（lipsync 装配网格要求）")
        if (info['width'], info['height']) != (out_w, out_h):
            return (f"段 {i + 1} 分辨率 {info['width']}x{info['height']}"
                    f" != 交付分辨率 {out_w}x{out_h}")
        seg_frames = info['nb_frames'] or count_video_frames(seg)
        if abs(seg_frames - (ef - sf + 1)) > 1:
            return (f"段 {i + 1} 帧数 {seg_frames} != 区间声明 "
                    f"{ef - sf + 1}（±1 容差）")
        covered.append((sf - 1, ef - 1))  # 1-based 含端 → 0-based 含端

    try:
        pieces = lsu.build_cover_pieces(n_total, covered)
    except ValueError as exc:
        return f"覆盖区帧域非法: {exc}"
    base_scale_wh = (out_w, out_h) if (out_w, out_h) != (orig_w, orig_h) \
        else None
    concat_flt = lsu.build_concat_filter(
        pieces, base_index=0, clip_input_base=1, out_label='[vcat]',
        base_scale_wh=base_scale_wh)

    meta = load_style_meta(style_meta)
    entries = parse_srt(_read_text_source(srt))
    renderer = SubtitleLayerRenderer(meta, out_w, out_h, fonts_dir)
    _extend_cue_windows(entries, meta['analyze_fps'], duration)
    # 字号统一（2026-12-14 裁决）：入口算一次，贴字层全时间轴共用
    force_px = renderer.uniform_font_px(entries)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(
        out_path.stem + _BURNING_SUFFIX + out_path.suffix)
    with tempfile.TemporaryDirectory(prefix='subsplice_') as td:
        tmpdir = Path(td)
        try:
            # 贴字层（全局时间轴，不裁段边界；offset=0）
            cue_windows, counts = _collect_cue_layers(
                renderer, entries, 0.0, duration, tmpdir, force_px=force_px)
            _emit_skip_warnings(renderer, counts)
            png_input = 1 + len(segments)
            parts, cur = _overlay_chain(
                'vcat', png_input, [(a, b) for _, a, b in cue_windows])
            png_input += len(cue_windows)
            # logo 链（lipsync_units 复用；叠加在字幕之上）
            logo_index = png_input
            if logo_png is not None:
                corner = logo_corner
                if corner == 'auto':
                    # lipsync 链不认 'auto'：与 assemble_lipsync_video 同款
                    # 在链外解析（统计选角）
                    corner = lsu.detect_corner(original_video)
                logo_h = lsu.resolve_logo_height(
                    logo_png, out_w, out_h, logo_height_ratio, 24)
                parts.append(f"[{cur}]format=yuv420p[vpre]")
                parts.append(lsu.build_assembly_logo_chain(
                    logo_h, corner,
                    out_w, out_h, logo_hold, logo_fade, logo_rest,
                    logo_pop, main_label='vpre', logo_index=logo_index))
            else:
                parts.append(f"[{cur}]format=yuv420p[vout]")
            flt_file = tmpdir / 'filter.txt'
            flt_file.write_text(concat_flt + ';' + ';'.join(parts),
                                encoding='utf-8')
            args = ['-i', str(original_video)]
            for seg in segments:
                args += ['-i', str(seg)]
            for png, _, _ in cue_windows:
                args += ['-i', str(png)]
            if logo_png is not None:
                args += ['-loop', '1', '-t', f'{duration + 2:.3f}',
                         '-i', str(logo_png)]
            args += ['-filter_complex_script', str(flt_file),
                     '-map', '[vout]', *_BURN_VCODEC_ARGS,
                     '-t', f'{n_total / _WORK_FPS:.3f}', str(tmp_out)]
            _run_ffmpeg(args)
            reason = _validate_assembled_concat(
                tmp_out, n_total, out_w, out_h, duration)
        except RuntimeError as exc:
            tmp_out.unlink(missing_ok=True)
            return str(exc)
        except OSError as exc:
            tmp_out.unlink(missing_ok=True)
            return f"装配落盘失败: {exc}"
        if reason is not None:
            tmp_out.unlink(missing_ok=True)
            return reason
        try:
            tmp_out.replace(out_path)
        except OSError as exc:
            tmp_out.unlink(missing_ok=True)
            return f"装配产物落盘替换失败: {exc}"
    if warnings is not None:
        warnings.extend(renderer.warnings)
    return None
