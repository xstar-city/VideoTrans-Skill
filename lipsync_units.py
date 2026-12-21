#!/usr/bin/env python3
"""客户端本地口型片段工具模块（两阶段口型对齐，不进 Common）。

口型对齐客户端单元：统一命名规则、HD 切片帧数钉死、plan 陈旧由本侧判定、
句窗唯一来源 = ASR 逐句 txt、客户端装配 + final.mp3 整轨。本模块承载
Step 4 两阶段编排所需的纯函数与 ffmpeg 操作，供 video_translate.py /
edit_rerun.py 复用：

- 句窗解析（ASR txt stem + 时长行）
- plan 加载与陈旧判定（压缩视频 md5 + ASR 句窗指纹 + 分析口径版本 与存档记录比对）
- HD 无声切片（-ss t0 -an -vf fps=25[,lanczos scale] -frames:v N 钉死帧数）
- 客户端装配（未覆盖区按帧号 trim + 口型片段 concat + logo 叠加 + final.mp3 整轨）
- 口型产物删除（句级 span 删除 / 全量作废 / 新任务清理）

命名规则（NN = plan span 序号两位零填充）：

    segments/lipsync/lipsync-plan.json                      归属计划（语言无关）
    segments/lipsync/lipsync-plan.report.md                 分析归属报告
    segments/lipsync/lipsync-plan.meta.json                 客户端陈旧判定存档（sidecar，见下）
    segments/lipsync/{video}_span{NN}_hd.mp4                HD 无声切片（语言无关共用）
    segments/<语言>/lipsync/{video}_translated_{lang}_span{NN}.mp4      口型片段（纯视频）
    segments/<语言>/lipsync/{video}_translated_{lang}_span{NN}.report.md 片段生成报告
    {video}_translated_{lang}_lipsync.mp4                   装配成片（视频同目录）

plan 陈旧判定 sidecar 说明：口型服务 plan v1 全载荷 sha256 指纹冻结（任何字段改动
即被其 load 拒绝），客户端不能把自记字段写进 plan 本体，因此「压缩视频 hash +
ASR 句窗指纹 + 分析口径版本」记录在独立 sidecar lipsync-plan.meta.json（客户端
存档 plan 时写入）；任一与当前不符或记录缺失 → plan 作废重跑 analyze（失效判据：
压缩视频、句窗结构或分析口径版本变更 → 重跑；仅译文 / TTS 变更 → plan 复用）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
import subprocess
from datetime import datetime
from pathlib import Path

from Common.video_utils.logo_overlay import detect_corner, get_video_corner_xy, resolve_logo_height
from Common.video_utils.probe import detect_gpu_available, get_video_duration

# ── 常量 ────────────────────────────────────────────────────

# segments 下的口型工作目录名（命名规则）
LIPSYNC_DIRNAME = 'lipsync'

# 归属计划与报告 / 客户端陈旧判定 sidecar 文件名
PLAN_FILENAME = 'lipsync-plan.json'
PLAN_REPORT_FILENAME = 'lipsync-plan.report.md'
PLAN_META_FILENAME = 'lipsync-plan.meta.json'

# 分析口径版本：归属分析（analyze）链的口径代号。归属分析逻辑或其默认参数
# 变更时递增；仅片段生成逻辑变更不递增（片段重做走 --lipsync-clear-cache）。
# plan 由旧口径产出（含未记录版本的旧存档）即判陈旧，重跑 analyze
# v2：分析口径变更（单身份直通）。
# v3：分析口径变更（相对择优归属：绝对准入线改择优+胜者保底，plan_version 2）。
# v4：分析口径变更（声纹相对化：受理线废止、归属与自检只比相对，plan_version 3）。
# v5：分析口径变更（声纹最近者归属：裁决=全部有样本身份纯 argmax、差距线与
#     样本自检废止、直接归属删优势线，plan_version 4）。
# v6：分析口径变更（说话判定音源统一分离人声轨 + 说话人脸证据口径记入计划
#     `analysis.asd`；证据一份制，口型宪法原则 19，plan_version 5）。
# v7：分析口径变更（段窗归一：TBDub 自测时长含 mp3 padding 裁到下句起点，
#     plan_version 6）。
# v8：分析口径变更（脸高占比门参数化：覆盖值入档并参与陈旧判定，plan_version 7）。
LIPSYNC_ANALYZER_VERSION = 8

# 口型服务工作帧率（交付统一 25fps）
WORK_FPS = 25

# 交付分辨率长边上限（宪法原则 2：长边 ≤1920，等比缩小、偶数对齐、不放大）
LIPSYNC_MAX_LONG_EDGE = 1920

# span 序号在文件名中的形态：`:02d` 两位零填充（序号 ≥100 自然进三位，
# 与口型服务侧输出名对齐）。口型片段 `*_span{NN}.mp4` 与其报告
# `*_span{NN}.mp4.report.md`——消费端正则按 `\d{2,}` 匹配，两位/三位通吃
_SPAN_ARTIFACT_RE = re.compile(r'_span\d{2,}\.mp4(\.report\.md)?$')

# 装配成片临时文件后缀（校验通过后原子替换为正式产物；stem 含
# `_translated_` 标记，不会被批量扫描误认为原始视频）
_ASSEMBLING_SUFFIX = '_lipsync_assembling'


# ============================================================
# 句窗解析与指纹（句窗唯一来源 = ASR 逐句 txt）
# ============================================================

def parse_asr_windows(asr_dir: Path) -> tuple[list[dict], list[str]]:
    """从 ASR 逐句 txt 解析句窗（stem = 起始秒，第二行 = 时长秒）。

    返回 (windows, warnings)：windows 按起始秒排序，每项
    {"stem", "start_s", "duration_s"}；warnings 为无法解析的文件说明
    （full_text 等非句窗文件不计入警告）。

    full_translation.srt 会缺句，不得作为切分输入——本函数
    是句窗的唯一权威入口。
    """
    windows: list[dict] = []
    warnings: list[str] = []
    if not asr_dir.is_dir():
        return windows, [f"ASR 目录不存在: {asr_dir}"]
    for txt in sorted(asr_dir.glob('*.txt')):
        try:
            start_s = float(txt.stem)
        except ValueError:
            continue  # full_text 等非句窗文件
        lines = txt.read_text(encoding='utf-8').splitlines()
        if len(lines) < 2:
            warnings.append(f"{txt.name} 缺时长行")
            continue
        try:
            duration_s = float(lines[1].strip())
        except ValueError:
            warnings.append(f"{txt.name} 时长行无法解析")
            continue
        windows.append({
            'stem': txt.stem,
            'start_s': start_s,
            'duration_s': duration_s,
        })
    windows.sort(key=lambda w: w['start_s'])
    return windows, warnings


def asr_windows_fingerprint(windows: list[dict]) -> str:
    """句窗结构指纹：canonical（stem|时长三位小数）sha256。

    只含 stem 与时长——译文文本变化不影响指纹（归属只依赖原声，
    仅译文 / TTS 变更 → plan 复用）。
    """
    canonical = '\n'.join(
        f"{w['stem']}|{w['duration_s']:.3f}" for w in windows
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def build_manifest_entries(windows: list[dict]) -> list[dict]:
    """组口型服务 analyze 的 segments_manifest（语言无关 stem 命名）。

    tts_file / orig_file 均用 `<stem>.mp3` 占名：分析不需要 TTS（声纹只用
    原声），原声分句 = 服务端 segments/<stem>.mp3，basename
    与 manifest 一致；generate 阶段 TTS 分句 basename 与 plan 一致。
    """
    return [
        {
            'start_s': w['start_s'],
            'tts_file': f"{w['stem']}.mp3",
            'orig_file': f"{w['stem']}.mp3",
        }
        for w in windows
    ]


def compute_file_md5(path: Path, chunk_size: int = 1 << 20) -> str:
    """计算文件 MD5（压缩视频陈旧判定的内容比对）。"""
    md5 = hashlib.md5()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            md5.update(chunk)
    return md5.hexdigest()


# ============================================================
# plan 加载与陈旧判定（plan 过期与否由本侧判定）
# ============================================================

def load_plan(plan_file: Path) -> tuple[dict | None, str | None]:
    """加载客户端存档的 plan.json，返回 (plan, 失败原因)。

    只做消费侧最小校验（plan_version / spans / payload_fingerprint 在位）；
    载荷完整性与帧域一致性由口型服务侧 load 深校验（两层失效校验）。
    """
    try:
        plan = json.loads(plan_file.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None, f"plan 文件不存在: {plan_file}"
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"plan 文件不可读（{exc}）"
    if not isinstance(plan, dict):
        return None, "plan 结构异常（非对象）"
    if plan.get('plan_version') != 7:
        return None, f"plan_version 不受支持: {plan.get('plan_version')!r}"
    if not isinstance(plan.get('spans'), list):
        return None, "plan 缺少 spans 数组"
    if not plan.get('payload_fingerprint'):
        return None, "plan 缺少载荷指纹（旧版 plan，口型服务侧会拒绝）"
    return plan, None


def load_plan_meta(meta_file: Path) -> dict | None:
    """加载客户端陈旧判定 sidecar（不存在/损坏返回 None = 判陈旧）。"""
    try:
        meta = json.loads(meta_file.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    return meta if isinstance(meta, dict) else None


def write_plan_meta(meta_file: Path, compressed_video: Path,
                    windows: list[dict], *,
                    face_height_ratio: float = 0.12) -> None:
    """存档 plan 时写入陈旧判定 sidecar（压缩视频 md5 + 句窗指纹 + 分析口径
    版本 + 脸高占比门覆盖值）。"""
    meta = {
        'compressed_video': compressed_video.name,
        'compressed_video_md5': compute_file_md5(compressed_video),
        'asr_windows_fingerprint': asr_windows_fingerprint(windows),
        'analyzer_version': LIPSYNC_ANALYZER_VERSION,
        'face_height_ratio': face_height_ratio,
        'n_windows': len(windows),
        'archived_at': datetime.now().isoformat(timespec='seconds'),
    }
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    meta_file.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')


def plan_staleness_reason(plan: dict | None, meta: dict | None,
                          compressed_md5: str | None,
                          windows_fp: str,
                          face_height_ratio: float = 0.12) -> str | None:
    """判定 plan 是否陈旧，返回原因文本；None = 可复用。

    失效判据（按序）：① 计划缺失或不可读；② 存档 sidecar 缺失或损坏；
    ③ 存档未记录分析口径版本 / 记录值非整数（零兼容，旧存档与损坏存档一律重跑）；
    ④ 分析口径版本与当前不符；⑤ 压缩视频内容变更；⑥ 句窗结构变更；
    ⑦ 计划的说话人脸证据音源口径非分离人声轨（判据 7，管此后漂移；
    03 §2 / 04 §2）；⑧ 存档未记录脸高占比门覆盖值（零兼容）或与本次
    请求值不符（判据 8，原则 23，03 §2）。
    译文 / TTS 变更不触发（指纹不含文本）。
    """
    if plan is None:
        # load_plan 的失败原因由调用方另行打印；这里给统一口径
        return 'plan 缺失或不可读'
    if meta is None:
        return 'plan 存档指纹缺失（lipsync-plan.meta.json 不存在或损坏）'
    archived_version = meta.get('analyzer_version')
    if archived_version is None:
        return (f'存档未记录分析口径版本，当前口径版本 '
                f'{LIPSYNC_ANALYZER_VERSION}')
    if type(archived_version) is not int:
        return (f'存档分析口径版本非法（{archived_version!r}），当前口径版本 '
                f'{LIPSYNC_ANALYZER_VERSION}')
    if archived_version != LIPSYNC_ANALYZER_VERSION:
        return (f'分析口径版本变更：存档 {archived_version} → 当前 '
                f'{LIPSYNC_ANALYZER_VERSION}')
    if compressed_md5 is not None and \
            meta.get('compressed_video_md5') != compressed_md5:
        return '压缩视频内容变更'
    if meta.get('asr_windows_fingerprint') != windows_fp:
        return 'ASR 句窗结构变更'
    audio_source = plan_asd_audio_source(plan)
    if audio_source != 'vocals':
        return (f'说话人脸证据音源口径不符：计划 {audio_source!r} → 当前 '
                f'须为分离人声轨（vocals）')
    archived_ratio = meta.get('face_height_ratio')
    if archived_ratio is None:
        return (f'存档未记录脸高占比门覆盖值，当前请求值 '
                f'{face_height_ratio}')
    if archived_ratio != face_height_ratio:
        return (f'脸高占比门覆盖值变更：存档 {archived_ratio} → 当前 '
                f'{face_height_ratio}')
    return None


def plan_asd_audio_source(plan: dict | None) -> str | None:
    """读计划记录的说话人脸证据音源口径（`analysis.asd.audio_source`）。

    旧 plan 无 `asd` 字段 / 字段缺失返回 None（按非 vocals 处理，判陈旧）。
    """
    if not isinstance(plan, dict):
        return None
    analysis = plan.get('analysis')
    if not isinstance(analysis, dict):
        return None
    asd = analysis.get('asd')
    if not isinstance(asd, dict):
        return None
    source = asd.get('audio_source')
    return source if isinstance(source, str) else None


# ============================================================
# 命名规则路径构建（客户端本地定义，沿用
# build_lipsync_output_path 先例）
# ============================================================
def lipsync_dir(segments_dir: Path) -> Path:
    """语言无关口型工作目录：segments/lipsync/。"""
    return Path(segments_dir) / LIPSYNC_DIRNAME


def lang_lipsync_dir(segments_dir: Path, lang_dir_name: str) -> Path:
    """语言绑定口型片段目录：segments/<语言>/lipsync/。"""
    return Path(segments_dir) / lang_dir_name / LIPSYNC_DIRNAME


def plan_path(segments_dir: Path) -> Path:
    return lipsync_dir(segments_dir) / PLAN_FILENAME


def plan_report_path(segments_dir: Path) -> Path:
    return lipsync_dir(segments_dir) / PLAN_REPORT_FILENAME


def plan_meta_path(segments_dir: Path) -> Path:
    return lipsync_dir(segments_dir) / PLAN_META_FILENAME


def span_tag(span_index: int) -> str:
    """span 序号 → 文件名片段（`:02d` 两位零填充；序号 ≥100 自然进三位）。"""
    return f"_span{span_index:02d}"


def hd_slice_path(segments_dir: Path, video_stem: str, span_index: int) -> Path:
    """HD 无声切片路径：segments/lipsync/{video}_span{NN}_hd.mp4。"""
    return lipsync_dir(segments_dir) / \
        f"{video_stem}{span_tag(span_index)}_hd.mp4"


def span_clip_path(segments_dir: Path, lang_dir_name: str,
                   translated_stem: str, span_index: int) -> Path:
    """口型片段路径：segments/<语言>/lipsync/{translated}_span{NN}.mp4。

    translated_stem 传翻译成片 stem（已含 `_translated_{lang_code}`，
    与成片家族同风格）。
    """
    return lang_lipsync_dir(segments_dir, lang_dir_name) / \
        f"{translated_stem}{span_tag(span_index)}.mp4"


def span_report_path(clip: Path) -> Path:
    """片段生成报告：与片段同名 + .report.md。"""
    return clip.with_name(clip.name + '.report.md')


# ============================================================
# span ↔ 句映射与产物删除（句级变更 → span 级失效 / 增量删除）
# ============================================================

def stems_to_span_indices(plan: dict, stems) -> list[int]:
    """句子 stems → 覆盖这些句的 span 序号列表（按 plan 顺序）。

    plan 不存在或句子不在任何 span（未归属句）→ 空列表（调用方跳过不报错）。
    """
    wanted = set(stems)
    indices: list[int] = []
    for span in plan.get('spans') or []:
        if wanted & set(span.get('stems') or []):
            indices.append(span['index'])
    return indices


def _iter_lang_lipsync_dirs(segments_dir: Path):
    """遍历各语言 segments/<lang>/lipsync/ 目录（存在才产出）。"""
    segments_dir = Path(segments_dir)
    if not segments_dir.is_dir():
        return
    for child in sorted(segments_dir.iterdir()):
        ld = child / LIPSYNC_DIRNAME
        if child.is_dir() and ld.is_dir() and child.name != LIPSYNC_DIRNAME:
            yield ld


def delete_span_artifacts(segments_dir: Path, video_stem: str,
                          span_indices) -> list[Path]:
    """句级变更失效删除。

    删除指定 span 的 HD 切片（语言无关）与**所有语言**的口型片段及报告
    ——失效粒度 = span，非语言；缺失文件静默跳过。
    返回实际删除的文件列表。
    """
    segments_dir = Path(segments_dir)
    deleted: list[Path] = []
    for idx in span_indices:
        tag = span_tag(idx)
        hd = lipsync_dir(segments_dir) / f"{video_stem}{tag}_hd.mp4"
        if hd.is_file():
            hd.unlink()
            deleted.append(hd)
        for ld in _iter_lang_lipsync_dirs(segments_dir):
            for f in sorted(ld.iterdir()):
                # 片段 `*{tag}.mp4` 与报告 `*{tag}.mp4.report.md`
                if f.is_file() and f.name.endswith((f"{tag}.mp4",
                                                    f"{tag}.mp4.report.md")):
                    f.unlink()
                    deleted.append(f)
    return deleted


def delete_all_span_artifacts(segments_dir: Path, *,
                              coverage_sidecars=None) -> tuple[list[Path], list[Path]]:
    """全量作废：删全部 HD 切片与各语言口型片段及报告（plan 重分析后调用）。

    plan 重分析后 span 序号全部重派生，旧切片/片段与新 plan 无对应关系，
    一并删除；plan 与 sidecar 本体保留。coverage_sidecars = 成片覆盖记录
    sidecar 路径列表（成片同目录，不在 segments 内，由调用方传入）——
    计划失效全删语义随批删除，容错同款。
    逐文件容错（Windows 文件占用等不中断）：返回 (已删除, 未删净)——
    未删净时调用方不得落新 plan/meta，否则下轮幂等会静默复用错位旧片段，
    须重删干净后再存档。
    """
    segments_dir = Path(segments_dir)
    deleted: list[Path] = []
    undeleted: list[Path] = []
    ldir = lipsync_dir(segments_dir)
    if ldir.is_dir():
        for f in sorted(ldir.iterdir()):
            # 同时匹配 tpad 补帧失败残留的 <...>_hd.patched.mp4 半成品
            if f.is_file() and re.search(r'_span\d{2,}_hd(\.patched)?\.mp4$', f.name):
                try:
                    f.unlink()
                except OSError:
                    undeleted.append(f)
                else:
                    deleted.append(f)
    for f in (coverage_sidecars or []):
        f = Path(f)
        if f.is_file():
            try:
                f.unlink()
            except OSError:
                undeleted.append(f)
            else:
                deleted.append(f)
    for ld in _iter_lang_lipsync_dirs(segments_dir):
        for f in sorted(ld.iterdir()):
            if f.is_file() and _SPAN_ARTIFACT_RE.search(f.name):
                try:
                    f.unlink()
                except OSError:
                    undeleted.append(f)
                else:
                    deleted.append(f)
    return deleted, undeleted


# ============================================================
# ffprobe / ffmpeg 操作
# ============================================================

def _run_ffmpeg(args: list[str]) -> None:
    """执行 ffmpeg，失败抛 RuntimeError（带 stderr 尾部）。"""
    result = subprocess.run(
        ['ffmpeg', '-y', *args],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', errors='ignore',
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {(result.stderr or '')[-300:]}")


def probe_video_stream(path: Path) -> dict:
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
    nb_frames = int(stream.get('nb_frames') or 0)
    return {
        'width': int(stream.get('width') or 0),
        'height': int(stream.get('height') or 0),
        'fps': fps,
        'nb_frames': nb_frames,
        'duration_s': float(data.get('format', {}).get('duration') or 0.0),
    }


def probe_has_audio(path: Path) -> bool:
    """ffprobe 判断文件是否含音频流。"""
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'a',
         '-show_entries', 'stream=index', '-of', 'csv=p=0', str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8', errors='ignore',
    )
    return bool((result.stdout or '').strip())


def count_video_frames(path: Path) -> int:
    """数视频帧数（nb_frames 缺失/为 0 时回退逐包计数）。"""
    info = probe_video_stream(path)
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


def resolve_lipsync_dims(orig_w: int, orig_h: int) -> tuple[int, int]:
    """交付分辨率：长边 ≤1920 等比缩小（偶数对齐、不放大）；已不超上限保持原样。"""
    if max(orig_w, orig_h) <= LIPSYNC_MAX_LONG_EDGE:
        return orig_w, orig_h
    ratio = LIPSYNC_MAX_LONG_EDGE / max(orig_w, orig_h)
    return int(orig_w * ratio) // 2 * 2, int(orig_h * ratio) // 2 * 2


def cut_hd_slice(video_path: Path, t0: float, n_frames: int, dst: Path,
                 scale_wh: tuple[int, int] | None = None) -> None:
    """从原始视频切 HD 无声切片（交付分辨率 + 25fps CFR + 帧数钉死）。

    交付分辨率（默认长边 ≤1920，scale_wh 由调用方按宪法原则 2 解析）：
    scale_wh 非 None 时以 lanczos 缩放，None 保持原分辨率。
    `-frames:v N`（N = span.n_frames）必须钉死——
    23.976→25 转码自然 `-t` 切割常态 ±1 帧漂移，口型服务入口硬契约（帧数 ==
    plan 声明）会显式拒绝（实证：同素材自然切割 93 帧 vs plan 92）。
    编码参数对齐口型服务的口型片段产物（h264 / yuv420p）；无音轨（-an）。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    vf = f'fps={WORK_FPS}'
    if scale_wh is not None:
        vf += f',scale={scale_wh[0]}:{scale_wh[1]}:flags=lanczos'
    _run_ffmpeg([
        '-ss', f"{t0:.3f}",
        '-i', str(video_path),
        '-an',
        '-vf', vf,
        '-frames:v', str(int(n_frames)),
        '-c:v', 'libx264', '-preset', 'fast', '-crf', '18',
        '-pix_fmt', 'yuv420p',
        str(dst),
    ])


# ============================================================
# 客户端装配（口型片段 + 未覆盖区 + final.mp3 整轨 + logo）
# ============================================================

# ── logo 滤镜链本地复刻 ──────────────────────────────────────
# Common.video_utils.logo_overlay.build_logo_filter_chain 的输入标签硬编码
# [0:v]/[1:v]，装配的主画面是 concat 产物（自定义标签）——滤镜公式
# 逐行复刻自该模块，
# 位置计算 get_video_corner_xy 仍从 Common 引入（公开函数，位置口径不漂移）。
# 修改此处须同步 Common.video_utils.logo_overlay。

def _fmt_num(v: float) -> str:
    """数值格式化进 ffmpeg 表达式（与 Common 复刻源一致）。"""
    if v == int(v):
        return str(int(v))
    return f"{v:g}"


def _logo_alpha_expr(hold: float, fade: float, rest: float) -> str:
    """geq alpha 时间表达式（复刻自 Common ...logo_overlay._build_alpha_expr）。"""
    t_fade_out_end = hold + fade
    t_rest_end = hold + fade + rest
    return (
        f"alpha(X,Y)*(if(lt(st(0,mod(T,{_fmt_num(hold + 2 * fade + rest)})),{_fmt_num(hold)}),255,"
        f"if(lt(ld(0),{_fmt_num(t_fade_out_end)}),255*(1-(ld(0)-{_fmt_num(hold)})/{_fmt_num(fade)}),"
        f"if(lt(ld(0),{_fmt_num(t_rest_end)}),0,"
        f"255*(ld(0)-{_fmt_num(t_rest_end)})/{_fmt_num(fade)}))))/255"
    )


def _logo_pop_scale_expr(cycle: float, pop_dur: float) -> str:
    """弹出动画缩放表达式（复刻自 Common ...logo_overlay._build_pop_scale_expr）。"""
    pd = _fmt_num(pop_dur)
    x = f"(ld(0)/{pd})"
    return (
        f"if(lt(st(0,mod(t,{_fmt_num(cycle)})),{pd}),"
        f"if(lt({x},0.7),0.3+1.25*{x},1.175-0.5833*({x}-0.7)),1)"
    )


def build_assembly_logo_chain(logo_h: int, corner: str, main_w: int, main_h: int,
                              hold: float, fade: float, rest: float, pop: bool,
                              main_label: str, logo_index: int,
                              out_label: str = 'vout',
                              pop_dur: float = 0.4) -> str:
    """装配版 logo 滤镜链：主画面标签可指定（concat 产物）。

    main_label / out_label 传裸标签名（不带方括号）。形态与
    Common.video_utils.logo_overlay.build_logo_filter_chain 一致，仅
    [0:v]/[1:v] 换成 [{main_label}] / [logo_index:v]：
      [{logo_index}:v]scale=-2:{logo_h},format=rgba,geq=...[lg];
      [{main}][lg]overlay=x=...,y=...,eval=frame:eof_action=pass[{out}]
    """
    if fade <= 0:
        raise ValueError("fade 必须 > 0（淡入淡出表达式以 fade 为除数）")
    lh = _fmt_num(logo_h)
    alpha = _logo_alpha_expr(hold, fade, rest)
    chain = (
        f"[{logo_index}:v]scale=-2:{lh},format=rgba,"
        f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='{alpha}'"
    )
    if pop:
        s = _logo_pop_scale_expr(hold + 2 * fade + rest, pop_dur)
        chain += f"[lg0];[lg0]scale=w='iw*({s})':h='ih*({s})':eval=frame[lg];"
    else:
        chain += "[lg];"
    pos = get_video_corner_xy(corner, main_w, main_h)
    return f"{chain}[{main_label}][lg]overlay={pos}:eval=frame:eof_action=pass[{out_label}]"


def build_cover_pieces(n_total_frames: int,
                       covered: list[tuple[int, int]],
                       fps: float = WORK_FPS) -> list[dict]:
    """按帧号切装配片：未覆盖区（原片基底）与覆盖区（口型片段）交替。

    covered = [(f0, f1) 含端]，需互不相交且在 [0, n_total_frames-1] 内
    （plan span 帧域天然满足）；返回按帧序排列的片列表：
      [{"kind": "base", "f0", "f1"} | {"kind": "clip", "f0", "f1"}]
    clip 片与 covered 顺序一一对应（调用方据此映射 ffmpeg 输入序号）。
    fps：帧域帧率口径标注（本函数只做帧号算术，换算与帧域无关），供装配链
    与 build_concat_filter 统一传参（口型链 25fps；字幕单开源帧率网格）。
    """
    pieces: list[dict] = []
    cursor = 0
    for f0, f1 in sorted(covered):
        if f0 < cursor:
            raise ValueError(f"覆盖区帧域重叠: [{f0},{f1}] 与游标 {cursor}")
        if f1 < f0 or f1 >= n_total_frames:
            raise ValueError(f"覆盖区帧域越界: [{f0},{f1}]（总帧 {n_total_frames}）")
        if f0 > cursor:
            pieces.append({'kind': 'base', 'f0': cursor, 'f1': f0 - 1})
        pieces.append({'kind': 'clip', 'f0': f0, 'f1': f1})
        cursor = f1 + 1
    if cursor < n_total_frames:
        pieces.append({'kind': 'base', 'f0': cursor, 'f1': n_total_frames - 1})
    return pieces


def _fmt_fps(fps: float) -> str:
    """帧率进 ffmpeg 表达式：整数原样，非整数保留足量精度。

    非整数帧率（如 30000/1001 = 29.97002997）用 `fps=29.97` 会把 CFR 网格
    微调到 29.97，长时间视频累积漂移（小时级数帧）；保留 8 位小数吸收记法差。
    """
    if fps == int(fps):
        return str(int(fps))
    return f"{fps:.8f}".rstrip('0').rstrip('.')


def build_concat_filter(pieces: list[dict], base_index: int = 0,
                        clip_input_base: int = 1,
                        out_label: str = '[vcat]',
                        base_scale_wh: tuple[int, int] | None = None,
                        fps: float = WORK_FPS) -> str:
    """构造装配 filter_complex（不含 logo）。

    基底片：[0:v]fps={fps},trim=start_frame/end_frame（帧号 = base 视频自身
    帧域：口型链为 25fps 全局网格；字幕单开为源帧率网格），clip 片：输入
    序号 = clip_input_base + clip 序。base_scale_wh 非 None 时基底片以
    lanczos 缩放到交付分辨率；clip 片不缩放（生成闸已保证片段同分辨率）。
    全部片 setpts 重锚 + format=yuv420p 后 concat。
    """
    labels: list[str] = []
    parts: list[str] = []
    clip_seq = 0
    for i, piece in enumerate(pieces):
        label = f'[pc{i}]'
        labels.append(label)
        if piece['kind'] == 'base':
            scale_seg = (
                f"scale={base_scale_wh[0]}:{base_scale_wh[1]}:flags=lanczos,"
                if base_scale_wh is not None else ""
            )
            parts.append(
                f"[{base_index}:v]fps={_fmt_fps(fps)},"
                f"trim=start_frame={piece['f0']}:end_frame={piece['f1'] + 1},"
                f"setpts=PTS-STARTPTS,{scale_seg}format=yuv420p{label}"
            )
        else:
            idx = clip_input_base + clip_seq
            clip_seq += 1
            parts.append(
                f"[{idx}:v]setpts=PTS-STARTPTS,format=yuv420p{label}"
            )
    parts.append(
        f"{''.join(labels)}concat=n={len(labels)}:v=1:a=0{out_label}"
    )
    return ';'.join(parts)


def assemble_lipsync_video(
    original_video: Path,
    final_audio: Path,
    span_clips: list[Path],
    span_frames: list[tuple[int, int]],
    n_total_frames: int,
    out_path: Path,
    *,
    logo_png: Path | None = None,
    logo_height_ratio: float = 0.055,
    logo_corner: str = 'auto',
    logo_hold: float = 60.0,
    logo_fade: float = 1.0,
    logo_rest: float = 2.0,
    logo_pop: bool = True,
    use_gpu: bool | None = None,
    target_wh: tuple[int, int] | None = None,
) -> str | None:
    """单次装配：原片基底 + 口型片段替换 + final.mp3 整轨 + logo。

    成功返回 None；失败返回原因文本（产物写临时文件、ffprobe 校验通过后
    原子替换正式产物——失败路径保留旧产物）。
    span_clips 与 span_frames 一一对应；缺失的 span 不传入（按未覆盖区
    处理，保留原画面）。
    """
    if len(span_clips) != len(span_frames):
        return f"span_clips 与 span_frames 数量不一致（{len(span_clips)} vs {len(span_frames)}）"
    for clip in span_clips:
        if not clip.is_file():
            return f"口型片段缺失: {clip}"
    if not final_audio.is_file():
        return f"最终音频缺失: {final_audio}"

    if use_gpu is None:
        use_gpu = detect_gpu_available()

    orig_w, orig_h = _probe_dimensions(original_video)
    out_w, out_h = target_wh or (orig_w, orig_h)
    duration = get_video_duration(original_video)

    pieces = build_cover_pieces(n_total_frames, list(span_frames))
    base_scale_wh = ((out_w, out_h)
                     if (out_w, out_h) != (orig_w, orig_h) else None)
    filter_complex = build_concat_filter(pieces, base_index=0,
                                         clip_input_base=1,
                                         base_scale_wh=base_scale_wh)

    n_clips = len(span_clips)
    # 输入布局：0=原始视频，1..n=口型片段，[logo 位]，最后=final.mp3
    logo_index = 1 + n_clips
    audio_index = logo_index + (1 if logo_png else 0)
    if logo_png is not None:
        logo_h = resolve_logo_height(logo_png, out_w, out_h, logo_height_ratio, 24)
        corner = logo_corner
        if corner == 'auto':
            corner = detect_corner(original_video)
        filter_complex += ';' + build_assembly_logo_chain(
            logo_h, corner, out_w, out_h,
            logo_hold, logo_fade, logo_rest, logo_pop,
            main_label='vcat', logo_index=logo_index,
        )
        video_map = '[vout]'
    else:
        video_map = '[vcat]'

    if use_gpu:
        vcodec_args = ['-c:v', 'h264_nvenc', '-preset', 'p5', '-cq', '19']
    else:
        vcodec_args = ['-c:v', 'libx264', '-preset', 'medium', '-crf', '18']

    tmp_path = out_path.with_name(out_path.stem + _ASSEMBLING_SUFFIX + out_path.suffix)
    # 滤镜串走 -filter_complex_script 临时文件：长视频 span 多（上百段）时
    # 滤镜串远超 Windows CreateProcess 32760 字符命令行上限（WinError 206）
    filter_script = tmp_path.with_name(tmp_path.stem + '_filter.txt')
    filter_script.write_text(filter_complex, encoding='utf-8')
    cmd = [
        'ffmpeg', '-y',
        '-i', str(original_video),
        *[part for clip in span_clips for part in ('-i', str(clip))],
    ]
    if logo_png is not None:
        cmd += ['-loop', '1', '-t', f"{duration + 2:.3f}", '-i', str(logo_png)]
    cmd += [
        '-i', str(final_audio),
        '-filter_complex_script', str(filter_script),
        '-map', video_map,
        '-map', f'{audio_index}:a:0',
        *vcodec_args,
        '-filter:a', 'volume=2.5',
        # 时长封顶 = n_total_frames/25（非 -shortest：音频 mp3 编码 padding 常比
        # 视频长几毫秒，-shortest 会吞掉最后一帧——帧账以 plan 总帧数为权威）
        '-t', f"{n_total_frames / WORK_FPS:.3f}",
        str(tmp_path),
    ]
    try:
        _run_ffmpeg(cmd[1:])
        reason = _validate_assembled(tmp_path, n_total_frames, out_w, out_h,
                                     duration)
    except RuntimeError as exc:
        reason = str(exc)
    finally:
        try:
            filter_script.unlink()
        except OSError:
            pass
    if reason is not None:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return reason
    try:
        tmp_path.replace(out_path)
    except OSError as exc:
        # 归入 reason 协议走调用方既有重试环（如 Windows 目标文件被占用）；
        # 临时件尽力清理，残留时下轮 -y 覆盖可接受
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return f"装配产物落盘替换失败: {exc}"
    return None


def _probe_dimensions(video: Path) -> tuple[int, int]:
    info = probe_video_stream(video)
    return info['width'], info['height']


def _validate_assembled(path: Path, n_total_frames: int,
                        expect_w: int, expect_h: int,
                        expect_duration_s: float) -> str | None:
    """装配产物 ffprobe 校验：总帧数 / 帧率 / 分辨率 / 音轨。

    通过返回 None，否则返回原因（调用方据此重试一次，仍失败则警告并
    保留旧产物）。
    """
    try:
        info = probe_video_stream(path)
    except RuntimeError as exc:
        return str(exc)
    if not probe_has_audio(path):
        return '产物缺音轨'
    if abs(info['fps'] - WORK_FPS) > 0.01:
        return f"帧率 {info['fps']:.3f} != {WORK_FPS}"
    if (info['width'], info['height']) != (expect_w, expect_h):
        return f"分辨率 {info['width']}x{info['height']} != 交付分辨率 {expect_w}x{expect_h}"
    n_frames = info['nb_frames'] or count_video_frames(path)
    if abs(n_frames - n_total_frames) > 1:
        return f"总帧数 {n_frames} != plan 声明 {n_total_frames}（±1 容差）"
    if info['duration_s'] and expect_duration_s and \
            abs(info['duration_s'] - expect_duration_s) > 1.0:
        return f"时长 {info['duration_s']:.3f}s 与原片 {expect_duration_s:.3f}s 偏差超 1s"
    return None


# ============================================================
# 新任务清理（-n 新任务连 _lipsync 成片与计划一并删除）
# ============================================================

def delete_lipsync_products(video_path: Path, target_codes: list[str],
                            build_translated_output_path,
                            build_lipsync_output_path) -> list[Path]:
    """删除装配成片（含旧单轨时代的成片级报告）；segments 内的口型
    工作目录（segments/lipsync/ 与各语言 segments/<lang>/lipsync/）随
    segments 整体删除覆盖，此处不重复处理。

    返回实际删除的文件列表。
    """
    deleted: list[Path] = []
    for code in target_codes:
        out_video = build_translated_output_path(video_path, video_path, code)
        product = build_lipsync_output_path(out_video)
        for f in (product,
                  product.with_name(product.stem + '.report.md')):
            if f.is_file():
                f.unlink()
                deleted.append(f)
    return deleted


# ============================================================
# 成片覆盖记录 sidecar（成片级新鲜度跳过的第三判据，宪法原则 15 同源）
# ============================================================

def assembly_coverage_path(out_video: Path) -> Path:
    """成片覆盖记录 sidecar 路径：与成片同目录同名 + `_lipsync_coverage.json`。"""
    return out_video.with_name(out_video.stem + '_lipsync_coverage.json')


def write_assembly_coverage(out_video: Path, covered_domains) -> None:
    """装配成功后存档覆盖记录（本次装配实际覆盖的帧域 [(f0, f1), ...]）。

    排序后写 `{"covered": [[f0, f1], ...]}`；原子落盘（临时件 + replace，
    失败留旧记录——旧记录至多导致下轮多一次重装，不致错跳）。
    """
    record_file = assembly_coverage_path(out_video)
    payload = {'covered': sorted([int(a), int(b)]
                                 for a, b in covered_domains or [])}
    record_file.parent.mkdir(parents=True, exist_ok=True)
    part = record_file.with_name(record_file.name + '.part')
    try:
        part.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding='utf-8')
        part.replace(record_file)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def coverage_record_matches(out_video: Path, covered_domains) -> bool:
    """成片覆盖记录与本次覆盖集是否一致（成片级新鲜度跳过的必要条件）。

    记录存在且排序后帧域列表完全一致才算匹配；记录缺失、损坏或 IO 异常
    一律按不匹配处理（宁重装不错跳：未记录当前判据的旧存档一律失效重跑，
    旧版无记录产物自然重装一次）。
    """
    try:
        data = json.loads(
            assembly_coverage_path(out_video).read_text(encoding='utf-8'))
        recorded = sorted([int(a), int(b)] for a, b in data['covered'])
    except Exception:
        return False
    current = sorted([int(a), int(b)] for a, b in covered_domains or [])
    return recorded == current


# ============================================================
# Basic 全屏脸过滤判据（宪法原则 22，Basic 单人入口专用）
# ============================================================

# Basic 全屏脸过滤倍隙启用线（宪法原则 22）：span 脸尺寸排序后最大相邻
# 倍隙（大/小）≥ 此值才认定「存在显著大小分簇」并启用过滤。
FULLSCREEN_GAP_RATIO = 1.5


def fullscreen_span_filter(plan, spans, target_wh):
    """Basic 全屏脸过滤判据（宪法原则 22，细则见 口型对齐阶段/01-路线与入口.md）。

    纯函数。返回 (line_px | None, sizes)：
      line_px = 过滤线（生成分辨率像素）；None = 未启用（无显著倍隙或数据缺失）
      sizes   = {span_index: 驱动脸长边 P50（生成分辨率 px）}

    判定口径：
    - span 驱动身份 = plan["pass_plans"] 经 span["pass_refs"] 的趟号取 persons；
    - 该身份轨迹（plan["tracks"] 按 person_id）在 span 帧域 [f0, f1] 内的框
      长边 max(w,h)，先取 P50；倍隙判定用分析分辨率原始值（尺度不变），
      按 target_wh[1] / plan["analysis"]["height"] 的换算仅作用于返回值；
      多身份取各身份 P50 最大值；
    - 全部 span 尺寸升序，找最大相邻倍隙；倍隙 ≥ FULLSCREEN_GAP_RATIO 才
      启用，线 = 隙两侧值的几何中点 sqrt(小×大)。
    - 容错（fail-open）：plan 缺 analysis 高度、tracks/pass_plans 缺失、span
      无驱动身份或无帧域内框 → 该 span 无尺寸值，不参与找线，且**不被过滤**
      （照常生成）；整体数据缺失则直接返回 (None, {})。
    """
    analysis = plan.get("analysis") if isinstance(plan, dict) else None
    ana_h = analysis.get("height") if isinstance(analysis, dict) else None
    tracks = plan.get("tracks") if isinstance(plan, dict) else None
    pass_plans = plan.get("pass_plans") if isinstance(plan, dict) else None
    if not isinstance(ana_h, (int, float)) or ana_h <= 0:
        return None, {}
    if not isinstance(tracks, list) or not isinstance(pass_plans, list):
        return None, {}
    if not target_wh or not target_wh[1]:
        return None, {}
    scale = target_wh[1] / ana_h

    # 身份 → [(frames, bboxes), ...]：frames 与 bboxes 等长按位对齐，
    # 缺失或长度不符的轨迹整体弃用（不猜对位）
    by_person: dict = {}
    for tr in tracks:
        if not isinstance(tr, dict):
            continue
        pid = tr.get("person_id")
        frames = tr.get("frames")
        bboxes = tr.get("bboxes")
        if pid is None or not isinstance(frames, list) \
                or not isinstance(bboxes, list) or len(frames) != len(bboxes):
            continue
        by_person.setdefault(pid, []).append((frames, bboxes))

    sizes: dict = {}
    for span in spans:
        if not isinstance(span, dict):
            continue
        idx = span.get("index")
        f0 = span.get("f0")
        f1 = span.get("f1")
        if not isinstance(idx, int) \
                or not isinstance(f0, (int, float)) \
                or not isinstance(f1, (int, float)):
            continue
        persons: set = set()
        for ref in span.get("pass_refs") or []:
            if not isinstance(ref, (list, tuple)) or not ref:
                continue
            pi = ref[0]
            if not isinstance(pi, int) or not 0 <= pi < len(pass_plans):
                continue
            pp = pass_plans[pi]
            if isinstance(pp, dict):
                persons.update(
                    p for p in (pp.get("persons") or []) if p is not None)
        if not persons:
            continue
        p50s = []
        for pid in persons:
            longs = []
            for frames, bboxes in by_person.get(pid, ()):
                for fr, bb in zip(frames, bboxes):
                    if not isinstance(fr, (int, float)) or not f0 <= fr <= f1:
                        continue
                    if not isinstance(bb, (list, tuple)) or len(bb) < 4:
                        continue
                    try:
                        w = bb[2] - bb[0]
                        h = bb[3] - bb[1]
                    except TypeError:
                        continue
                    if w > 0 and h > 0:
                        longs.append(max(w, h))
            if longs:
                p50s.append(statistics.median(longs))
        if p50s:
            sizes[idx] = max(p50s)

    # 尺度不变：倍隙判定用分析分辨率原始值（统一缩放不改变分簇判定），
    # target/analysis 换算仅作用于返回值（line_px 与 sizes 均为生成分辨率 px）
    scaled_sizes = {idx: v * scale for idx, v in sizes.items()}
    if len(sizes) < 2:
        # 不足两个尺寸值无「相邻倍隙」可言：不启用（无尺寸的 span 已不在
        # sizes，调用方按 fail-open 照常生成）
        return None, scaled_sizes
    ordered = sorted(sizes.values())
    gap_ratio = 1.0
    gap_lo = gap_hi = None
    for lo, hi in zip(ordered, ordered[1:]):
        if lo <= 0:
            continue
        ratio = hi / lo
        if ratio > gap_ratio:
            gap_ratio = ratio
            gap_lo, gap_hi = lo, hi
    if gap_lo is None or gap_ratio < FULLSCREEN_GAP_RATIO:
        return None, scaled_sizes
    return ((gap_lo * gap_hi) ** 0.5) * scale, scaled_sizes


__all__ = [
    'LIPSYNC_DIRNAME', 'PLAN_FILENAME', 'PLAN_REPORT_FILENAME',
    'PLAN_META_FILENAME', 'LIPSYNC_ANALYZER_VERSION', 'WORK_FPS',
    'LIPSYNC_MAX_LONG_EDGE', 'FULLSCREEN_GAP_RATIO',
    'parse_asr_windows', 'asr_windows_fingerprint', 'build_manifest_entries',
    'compute_file_md5',
    'load_plan', 'load_plan_meta', 'write_plan_meta', 'plan_staleness_reason',
    'lipsync_dir', 'lang_lipsync_dir', 'plan_path', 'plan_report_path',
    'plan_meta_path', 'span_tag', 'hd_slice_path', 'span_clip_path',
    'span_report_path',
    'stems_to_span_indices', 'delete_span_artifacts', 'delete_all_span_artifacts',
    'probe_video_stream', 'probe_has_audio', 'count_video_frames',
    'resolve_lipsync_dims', 'cut_hd_slice',
    'build_assembly_logo_chain', 'build_cover_pieces', 'build_concat_filter',
    'assemble_lipsync_video',
    'delete_lipsync_products',
    'assembly_coverage_path', 'write_assembly_coverage',
    'coverage_record_matches',
    'fullscreen_span_filter',
]
