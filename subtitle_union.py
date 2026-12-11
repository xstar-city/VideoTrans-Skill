#!/usr/bin/env python3
"""客户端字幕计划与「字幕∪口型」并集工具模块（不进 Common）。

纯函数库，承载字幕替换主流程（Step 1.5 预分析 / Step 4 双开并集装配）
所需的命名族、计划加载与陈旧判定、并集连通分量计算、容器切割：

- 字幕计划加载与陈旧判定（压缩视频 md5 + 字幕分析口径版本 与 sidecar 比对）
- 字幕段（1-based 含端）∪ 口型窗（0-based 含端）→ 统一 0-based 帧域的并集
  连通分量（gap ≤ τ_merge 合并；span 自身连续 ⇒ 恒落单分量）
- 并集容器高清无声切片（复用 lipsync_units.cut_hd_slice：25fps CFR + 帧数钉死）
- 字幕单开段切片（源网格直切：不转帧率、不缩放、帧数钉死）与新任务清理

命名规则（客户端独立发布红线：常量在本地定义，不 import 服务端 Common；
与 服务端 subtitle_stage.py 命名族逐字一致）：

    segments/subtitle/subtitle-plan.json                字幕计划（服务端 analyze 产）
    segments/subtitle/subtitle-plan.meta.json           客户端陈旧判定 sidecar（本侧写）
    segments/subtitle/source.srt                        源字幕文本（翻译链输入）
    segments/subtitle/subtitle-style-meta.json          贴字风格元数据
    segments/subtitle/union-manifest.json               并集容器清单（纯客户端产物）
    segments/subtitle/{video}_u{NN}_hd.mp4              上传容器（25fps 交付分辨率）
    segments/subtitle/{segment_id}.mp4                  单开段切片（源帧率原分辨率，1:1 契约）
    segments/subtitle/erased/{segment_id}_erased.mp4    段级擦除产物（服务端 erase_batch 产）
    segments/<语言>/lipsync/{translated}_u{NN}.mp4      口型版容器（下载物）

NN = 并集分量序号两位零填充（序号 ≥100 自然进三位，对齐 lsu.span_tag 族）。
单开段切片的文件名 stem = plan segment_id（服务端 1:1 段契约权威名）。

帧域约定：字幕计划段 start_frame/end_frame 为 1-based 含端；口型 plan span
f0/f1 为 0-based 含端；本模块统一换算为 0-based 含端后做并集。

plan 陈旧判定 sidecar（对齐 lipsync_units 先例）：字幕计划载荷由服务端权威
校验，客户端不改 plan 本体，因此「压缩视频 md5 + 字幕分析口径版本」记录在
独立 sidecar；任一与当前不符或记录缺失损坏 → 判陈旧重跑 analyze。译文 /
TTS 变更不触发（指纹不含译制产物）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import lipsync_units as lsu

# ── 常量 ────────────────────────────────────────────────────

# segments 下的字幕工作目录名（与服务端 subtitle_stage.py 逐字一致）
SUBTITLE_DIRNAME = 'subtitle'

# 字幕计划 / 源字幕 / 风格元数据 / 客户端 sidecar / 并集清单文件名
SUBTITLE_PLAN_FILENAME = 'subtitle-plan.json'
SUBTITLE_SOURCE_SRT_FILENAME = 'source.srt'
SUBTITLE_STYLE_META_FILENAME = 'subtitle-style-meta.json'
SUBTITLE_PLAN_META_FILENAME = 'subtitle-plan.meta.json'
UNION_MANIFEST_FILENAME = 'union-manifest.json'

# 字幕分析口径版本：analyze 链的坐标基准/分段规则等口径变更时递增；
# sidecar 记录与当前不符即判计划陈旧（重跑 analyze）
# v3 对齐服务端 SUB_DETECT_SCHEMA_VERSION=2（带先验并集修订）
# v4 对齐服务端 SUB_DETECT_SCHEMA_VERSION=3（轨级常驻判别+视觉回验：常驻浮层轨
#    不进 source.srt、对白零检出告警）——客户端计划复用闸随之失效重跑 analyze
SUBTITLE_ANALYZER_VERSION = 4

# τ_merge：并集区间合并的字幕间隙阈值（秒），与字幕分段阈值同值（拍板 D-7）
UNION_MERGE_GAP_S = 1.0

# 擦除产物子目录名（与服务端 erase_batch 的 output_dir 命名对齐）：
# segments/subtitle/erased/{segment_id}_erased.mp4
SUBTITLE_ERASED_DIRNAME = 'erased'

# 段切片补帧缺口上限：源网格直切的相位缺口正常为 0–1 帧，>2 视为源异常
# （显式失败，不补大片克隆帧）。本模块独立定义，不复用口型链常量。
SEGMENT_PATCH_GAP_LIMIT = 2


# ============================================================
# 命名规则路径构建（客户端本地定义，不 import 服务端常量）
# ============================================================

def subtitle_dir(segments_dir: Path) -> Path:
    """语言无关字幕工作目录：segments/subtitle/。"""
    return Path(segments_dir) / SUBTITLE_DIRNAME


def plan_path(segments_dir: Path) -> Path:
    """字幕计划：segments/subtitle/subtitle-plan.json。"""
    return subtitle_dir(segments_dir) / SUBTITLE_PLAN_FILENAME


def source_srt_path(segments_dir: Path) -> Path:
    """源字幕文本：segments/subtitle/source.srt。"""
    return subtitle_dir(segments_dir) / SUBTITLE_SOURCE_SRT_FILENAME


def style_meta_path(segments_dir: Path) -> Path:
    """贴字风格元数据：segments/subtitle/subtitle-style-meta.json。"""
    return subtitle_dir(segments_dir) / SUBTITLE_STYLE_META_FILENAME


def plan_meta_path(segments_dir: Path) -> Path:
    """客户端陈旧判定 sidecar：segments/subtitle/subtitle-plan.meta.json。"""
    return subtitle_dir(segments_dir) / SUBTITLE_PLAN_META_FILENAME


def union_manifest_path(segments_dir: Path) -> Path:
    """并集容器清单：segments/subtitle/union-manifest.json。"""
    return subtitle_dir(segments_dir) / UNION_MANIFEST_FILENAME


def erased_dir(segments_dir: Path) -> Path:
    """擦除产物目录：segments/subtitle/erased/。"""
    return subtitle_dir(segments_dir) / SUBTITLE_ERASED_DIRNAME


def segment_clip_path(segments_dir: Path, segment_id: str) -> Path:
    """单开段切片路径：segments/subtitle/{segment_id}.mp4。

    文件名 stem 必须 = plan segment_id（服务端 erase_batch 1:1 段契约：
    片段目录文件名 = <segment_id>.<视频后缀>）。
    """
    return subtitle_dir(segments_dir) / f"{segment_id}.mp4"


def erased_segment_path(segments_dir: Path, filename: str) -> Path:
    """擦除段产物路径：segments/subtitle/erased/{filename}。

    filename 传服务端对账 json 的 output（`{segment_id}_erased.mp4`）。
    """
    return erased_dir(segments_dir) / filename


def container_hd_path(segments_dir: Path, video_stem: str,
                      component_index: int) -> Path:
    """上传容器路径：segments/subtitle/{video}_u{NN}_hd.mp4。"""
    return subtitle_dir(segments_dir) / \
        f"{video_stem}_u{component_index:02d}_hd.mp4"


def container_clip_path(segments_dir: Path, lang_dir_name: str,
                        translated_stem: str, component_index: int) -> Path:
    """口型版容器路径：segments/<语言>/lipsync/{translated}_u{NN}.mp4。

    translated_stem 传翻译成片 stem（已含 `_translated_{lang_code}`，
    与成片家族同风格）。
    """
    return Path(segments_dir) / lang_dir_name / lsu.LIPSYNC_DIRNAME / \
        f"{translated_stem}_u{component_index:02d}.mp4"


# ============================================================
# 字幕计划加载与陈旧判定（plan 过期与否由本侧判定）
# ============================================================

def load_subtitle_plan(plan_file: Path) -> tuple[dict | None, str | None]:
    """加载字幕计划，返回 (plan, 失败原因)。

    只做消费侧最小校验（version == plan-v1 / segments 为数组 /
    analyze_frame_count、analyze_fps、analyze_size 在位）；载荷完整性与
    段级帧域一致性由字幕服务侧深校验（两层失效校验）。
    """
    try:
        plan = json.loads(Path(plan_file).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None, f"计划文件不存在: {plan_file}"
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"计划文件不可读（{exc}）"
    if not isinstance(plan, dict):
        return None, "计划结构异常（非对象）"
    if plan.get('version') != 'plan-v1':
        return None, f"计划版本不受支持: {plan.get('version')!r}"
    if not isinstance(plan.get('segments'), list):
        return None, "计划缺少 segments 数组"
    for key in ('analyze_frame_count', 'analyze_fps', 'analyze_size'):
        if plan.get(key) is None:
            return None, f"计划缺少 {key}"
    return plan, None


def load_plan_meta(meta_file: Path) -> dict | None:
    """加载客户端陈旧判定 sidecar（不存在/损坏返回 None = 判陈旧）。"""
    try:
        meta = json.loads(Path(meta_file).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    return meta if isinstance(meta, dict) else None


def write_plan_meta(meta_file: Path, compressed_video: Path,
                    analyzer_fp: str | None = None) -> None:
    """存档计划时写入陈旧判定 sidecar（压缩视频 md5 + 分析口径版本 + 服务端口径戳）。"""
    meta = {
        'compressed_video': Path(compressed_video).name,
        'compressed_video_md5': lsu.compute_file_md5(Path(compressed_video)),
        'analyzer_version': SUBTITLE_ANALYZER_VERSION,
        **({'analyzer_fp': analyzer_fp} if analyzer_fp else {}),
        'archived_at': datetime.now().isoformat(timespec='seconds'),
    }
    meta_file = Path(meta_file)
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    meta_file.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')


def plan_staleness_reason(plan: dict | None, meta: dict | None,
                          compressed_md5: str | None,
                          current_analyzer_fp: str | None = None) -> str | None:
    """判定字幕计划是否陈旧，返回原因文本；None = 可复用。

    失效判据：字幕分析口径版本变更 / 服务端口径戳变更（传入 current_analyzer_fp 时）/ 压缩视频内容变更 / 计划本体或存档
    记录缺失损坏（存档未记录或非整数分析口径版本同判陈旧）。
    译文 / TTS 变更不触发（指纹不含译制产物）。
    """
    if plan is None:
        # load_subtitle_plan 的失败原因由调用方另行打印；这里给统一口径
        return '计划缺失或不可读'
    if meta is None:
        return ('计划存档指纹缺失（subtitle-plan.meta.json 不存在或损坏）')
    archived_version = meta.get('analyzer_version')
    if archived_version is None:
        return (f'存档未记录分析口径版本，当前口径版本 '
                f'{SUBTITLE_ANALYZER_VERSION}')
    if type(archived_version) is not int:
        return (f'存档分析口径版本非法（{archived_version!r}），当前口径版本 '
                f'{SUBTITLE_ANALYZER_VERSION}')
    if archived_version != SUBTITLE_ANALYZER_VERSION:
        return (f'分析口径版本变更：存档 {archived_version} → 当前 '
                f'{SUBTITLE_ANALYZER_VERSION}')
    archived_fp = meta.get('analyzer_fp')
    if current_analyzer_fp and archived_fp \
            and archived_fp != current_analyzer_fp:
        return (f'服务端分析口径变更：存档 {archived_fp} → 现行 '
                f'{current_analyzer_fp}')
    if compressed_md5 is not None and \
            meta.get('compressed_video_md5') != compressed_md5:
        return '压缩视频内容变更'
    return None


# ============================================================
# 并集连通分量（字幕段 ∪ 口型窗，统一 0-based 含端）
# ============================================================

def _segment_interval(seg: dict) -> tuple[int, int]:
    """字幕段 → 0-based 含端区间（1-based 含端 [start, end] → [start-1, end-1]）。"""
    try:
        start = int(seg['start_frame'])
        end = int(seg['end_frame'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"字幕段缺少合法的 start_frame/end_frame"
            f"（segment_id={seg.get('segment_id')!r}）") from exc
    if end < start:
        raise ValueError(
            f"字幕段帧域颠倒：{seg.get('segment_id')!r} "
            f"[{start},{end}]")
    return start - 1, end - 1


def segment_frame_range(seg: dict) -> tuple[int, int]:
    """字幕段 → 0-based 含端帧区间（1-based 含端 [start,end] → [start-1,end-1]）。

    公开包装：Step 3.5 装配/对账侧按段帧域裁剪基底与校验擦除产物帧数。
    """
    return _segment_interval(seg)


def _span_interval(span: dict) -> tuple[int, int]:
    """口型窗 → 0-based 含端区间（plan span 原生 0-based 含端）。"""
    try:
        f0 = int(span['f0'])
        f1 = int(span['f1'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"口型窗缺少合法的 f0/f1（index={span.get('index')!r}）") from exc
    if f1 < f0:
        raise ValueError(
            f"口型窗帧域颠倒：index={span.get('index')!r} [{f0},{f1}]")
    return f0, f1


def _merge_intervals(intervals: list[tuple[int, int]],
                     max_gap_frames: int) -> list[tuple[int, int]]:
    """区间合并：重叠或间隙 ≤ max_gap_frames（帧）合并为连通分量。"""
    merged: list[tuple[int, int]] = []
    for f0, f1 in sorted(intervals):
        if merged and f0 - merged[-1][1] - 1 <= max_gap_frames:
            merged[-1] = (merged[-1][0], max(merged[-1][1], f1))
        else:
            merged.append((f0, f1))
    return merged


def compute_union_components(subtitle_plan: dict, lipsync_spans: list[dict],
                             n_total_frames: int) -> list[dict]:
    """字幕段 ∪ 口型窗 → 并集连通分量（0-based 含端）。

    帧域一致性闸：字幕计划 analyze_frame_count 与口型计划 n_total_frames
    相差 > 1 帧即 ValueError（双计划帧域不同，判废重析——由调用方决策）。
    τ_merge = UNION_MERGE_GAP_S（秒），按字幕计划 analyze_fps 换算为帧。

    返回每个分量：
      {'index', 'f0', 'f1', 'n_frames', 'clip_start_frame',
       'segment_ids', 'span_indices', 'has_segments'}
    段/窗归属按区间包含判定（分量帧域完整覆盖该段/窗）；clip_start_frame
    为 1-based 全局起始帧（供 generate_container 的 clip_start_frame）。
    """
    try:
        plan_frames = int(subtitle_plan['analyze_frame_count'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            '字幕计划缺少 analyze_frame_count，无法做帧域一致性校验') from exc
    lipsync_frames = int(n_total_frames)
    if abs(plan_frames - lipsync_frames) > 1:
        raise ValueError(
            f"字幕计划帧数与口型计划不一致：字幕 {plan_frames}，"
            f"口型 {lipsync_frames}（差 >1 帧，双计划判废需重析）")

    fps = float(subtitle_plan.get('analyze_fps') or lsu.WORK_FPS)
    if fps <= 0:
        raise ValueError(f"字幕计划 analyze_fps 非法: {fps!r}")
    tau_frames = int(round(UNION_MERGE_GAP_S * fps))

    seg_ivs: list[tuple[int, int, str]] = []
    for seg in subtitle_plan.get('segments') or []:
        f0, f1 = _segment_interval(seg)
        seg_ivs.append((f0, f1, seg.get('segment_id')))
    span_ivs: list[tuple[int, int, int]] = []
    for span in lipsync_spans or []:
        f0, f1 = _span_interval(span)
        span_ivs.append((f0, f1, span.get('index')))

    all_ivs = [(f0, f1) for f0, f1, _ in seg_ivs] + \
              [(f0, f1) for f0, f1, _ in span_ivs]
    components: list[dict] = []
    for idx, (f0, f1) in enumerate(_merge_intervals(all_ivs, tau_frames)):
        segment_ids = [sid for s0, s1, sid in seg_ivs
                       if f0 <= s0 and s1 <= f1]
        span_indices = [sidx for s0, s1, sidx in span_ivs
                        if f0 <= s0 and s1 <= f1]
        components.append({
            'index': idx,
            'f0': f0,
            'f1': f1,
            'n_frames': f1 - f0 + 1,
            'clip_start_frame': f0 + 1,
            'segment_ids': segment_ids,
            'span_indices': span_indices,
            'has_segments': bool(segment_ids),
        })
    return components


def build_union_manifest(components: list[dict], plan_fingerprint_s: str,
                         lipsync_fingerprint: str) -> dict:
    """组并集容器清单（纯客户端产物，服务端零消费）。

    components 原样入清单；两个指纹用于追溯本次并集对应的字幕/口型计划
    载荷（plan_fingerprint_s = 字幕计划指纹，lipsync_fingerprint = 口型
    计划载荷指纹）。
    """
    return {
        'plan_version': 1,
        'components': components,
        'subtitle_plan_fingerprint': plan_fingerprint_s,
        'lipsync_plan_fingerprint': lipsync_fingerprint,
        'archived_at': datetime.now().isoformat(timespec='seconds'),
    }


# ============================================================
# 并集容器切割（25fps CFR + 帧数钉死，复用 lipsync_units）
# ============================================================

def cut_union_containers(video_path: Path, components: list[dict],
                         segments_dir: Path, video_stem: str,
                         scale_wh: tuple[int, int] | None = None) -> list[Path]:
    """逐并集分量切上传容器，返回容器路径列表（与 components 同序）。

    切片机制复用 lsu.cut_hd_slice：fps=25 + -frames:v 钉死 + 交付分辨率
    （scale_wh 非 None 时 lanczos 缩放）+ 无音轨 + 补帧兜底。t0 = f0 / 25
    （分量帧域即 25fps 全局帧域）。
    """
    containers: list[Path] = []
    for comp in components:
        dst = container_hd_path(segments_dir, video_stem, comp['index'])
        lsu.cut_hd_slice(
            video_path,
            t0=comp['f0'] / lsu.WORK_FPS,
            n_frames=comp['n_frames'],
            dst=dst,
            scale_wh=scale_wh,
        )
        containers.append(dst)
    return containers


# ============================================================
# 字幕单开段切片（源网格直切：不转帧率、不缩放、帧数钉死）
# ============================================================

def _ensure_segment_frames(path: Path, n_frames: int, fps: float) -> None:
    """段切片帧数复核：不足补头部克隆（缺口 >上限显式失败）/ 超出截断。

    终态断言帧数 == 声明。逻辑风格对齐 lsu.cut_hd_slice 的帧账复核，但
    本处是源网格（无 fps 转换），补帧只用 tpad，不做帧率滤镜。
    """
    actual = lsu.count_video_frames(path)
    if actual == n_frames:
        return
    encode_args = ['-an', '-c:v', 'libx264', '-preset', 'fast', '-crf', '18',
                   '-pix_fmt', 'yuv420p']
    args = ['-i', str(path)]
    if actual < n_frames:
        gap = n_frames - actual
        if gap > SEGMENT_PATCH_GAP_LIMIT:
            raise RuntimeError(
                f"段切片补帧缺口异常: {path}（缺口 {gap} 帧，上限 "
                f"{SEGMENT_PATCH_GAP_LIMIT}，疑似源异常）")
        args += ['-vf',
                 f"tpad=start_mode=clone:start_duration={gap / fps:.6f}"]
    # 不足时 tpad 后按帧数截断；超出时直接按帧数截断
    args += ['-frames:v', str(n_frames), *encode_args]
    patched = path.with_name(f"{path.stem}.patched{path.suffix}")
    try:
        lsu._run_ffmpeg([*args, str(patched)])
    except Exception:
        # 二遍补帧失败：清掉可能残留的临时件再抛原异常（不留半成品）
        patched.unlink(missing_ok=True)
        raise
    os.replace(patched, path)
    actual = lsu.count_video_frames(path)
    if actual != n_frames:
        raise RuntimeError(
            f"段切片帧数与声明不符: {path}（实际 {actual}，声明 {n_frames}）")


def cut_segment_clips(video_path: Path, subtitle_plan: dict, segments_dir: Path,
                      video_stem: str, *, fps: float | None = None) -> list[Path]:
    """逐字幕段切源网格直切片段，返回片段路径列表（与 plan.segments 同序）。

    与 lsu.cut_hd_slice 的区别：cut_hd_slice 的 `fps=25` 滤镜是口型交付的
    帧率转换硬语义；本函数是**源网格直切**——不转帧率（无 fps 滤镜）、
    不缩放（原分辨率），只用 `-ss` + `-frames:v` 钉死段帧数，保证片段与
    基底视频同帧域。fps 取调用方对基底的 probe 实测值（缺省时自行探测）。

    帧数复核 + 补帧兜底见 _ensure_segment_frames。片段文件名 = plan
    segment_id（服务端 erase_batch 1:1 段契约的权威名）。video_stem 仅作
    日志口径（产物命名以 segment_id 为权威）。
    """
    base = Path(video_path)
    if fps is None:
        fps = lsu.probe_video_stream(base)['fps']
    fps = float(fps)
    if fps <= 0:
        raise ValueError(f"源视频帧率非法: {fps!r}（{video_stem}）")
    clips: list[Path] = []
    for seg in subtitle_plan.get('segments') or []:
        sid = seg.get('segment_id')
        if not isinstance(sid, str) or not sid or \
                any(ch in sid for ch in '\\/'):
            raise ValueError(
                f"字幕段 segment_id 不能作为片段文件名: {sid!r}（{video_stem}）")
        f0, f1 = _segment_interval(seg)
        n_frames = f1 - f0 + 1
        dst = segment_clip_path(segments_dir, sid)
        dst.parent.mkdir(parents=True, exist_ok=True)
        lsu._run_ffmpeg([
            '-ss', f"{f0 / fps:.6f}",
            '-i', str(base),
            '-frames:v', str(n_frames),
            '-an', '-c:v', 'libx264', '-preset', 'fast', '-crf', '18',
            '-pix_fmt', 'yuv420p',
            str(dst),
        ])
        _ensure_segment_frames(dst, n_frames, fps)
        clips.append(dst)
    return clips


# ============================================================
# 新任务清理（-n 新任务连 _sub 成片一并删除）
# ============================================================

def delete_subtitle_products(video_path: Path, target_codes: list[str],
                             build_translated_output_path,
                             build_subtitle_output_path) -> list[Path]:
    """删除字幕替换装配成片族（`_sub` 与旧报告）；不动 `_lipsync` 成片。

    `_lipsync` 成片族由 lsu.delete_lipsync_products 照旧清理（-n 新任务调用点
    并列调用）；segments/subtitle/ 随 segments 目录整体删除覆盖。
    返回实际删除的文件列表。
    """
    deleted: list[Path] = []
    for code in target_codes:
        out_video = build_translated_output_path(video_path, video_path, code)
        product = build_subtitle_output_path(out_video)
        for f in (product,
                  product.with_name(product.stem + '.report.md')):
            if f.is_file():
                f.unlink()
                deleted.append(f)
    return deleted


__all__ = [
    'SUBTITLE_DIRNAME', 'SUBTITLE_PLAN_FILENAME',
    'SUBTITLE_SOURCE_SRT_FILENAME', 'SUBTITLE_STYLE_META_FILENAME',
    'SUBTITLE_PLAN_META_FILENAME', 'UNION_MANIFEST_FILENAME',
    'SUBTITLE_ERASED_DIRNAME', 'SEGMENT_PATCH_GAP_LIMIT',
    'SUBTITLE_ANALYZER_VERSION', 'UNION_MERGE_GAP_S',
    'subtitle_dir', 'plan_path', 'source_srt_path', 'style_meta_path',
    'plan_meta_path', 'union_manifest_path',
    'erased_dir', 'segment_clip_path', 'erased_segment_path',
    'container_hd_path', 'container_clip_path',
    'load_subtitle_plan', 'load_plan_meta', 'write_plan_meta',
    'plan_staleness_reason',
    'compute_union_components', 'build_union_manifest',
    'cut_union_containers', 'cut_segment_clips', 'segment_frame_range',
    'delete_subtitle_products',
]
