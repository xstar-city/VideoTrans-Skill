#!/usr/bin/env python3
"""批量视频翻译客户端。

扫描本地目录中的视频文件，将所有视频一次性传给 video_translate.process_video_pipeline()
进行翻译（提取音频 -> 远程翻译 -> 本地合并音轨）。核心优化：所有视频在单次流水线调用中
完成，避免模型反复加载/卸载。

与 video_translate.py 的区别：
    - 输入为目录（命令行位置参数）而非文件列表
    - 递归扫描目录，自动发现视频文件
    - 校验：独立目录、目录名唯一、SRT 缺失警告
    - 视频时长统计 + 批量计时报告

调用链：
    batch_video_translate.py
      ├── 目录扫描 + 校验
      └── video_translate.process_video_pipeline()  # 直接 import 调用
            ├── Step 1: 本地提取音频 / 压缩视频
            ├── Step 2: audio_translate.main()      # 远程翻译（上传+执行+下载）
            ├── Step 3: mux_audio_into_video()       # 本地合并音轨（禁止伸缩）
            │           # 默认打品牌水印：避让选角 + 60s 循环 + 弹出动画
            └── US3 归档

依赖：
    - ffmpeg / ffprobe 在 PATH 中可用
    - requests（audio_translate.py 依赖）
    - Common/ 下的共享模块

示例：
    python batch_video_translate.py "E:\\短剧\\《逐玉》" -t en
    python batch_video_translate.py "D:\\videos" -t en ja -v
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path
from time import perf_counter

from Common.asr_languages import ALL_ASR_LANGUAGE_CODES
from Common.config import (
    VIDEO_CONTAINER_SUFFIXES,
    PIPELINE_DERIVED_STEM_MARKERS,
    TTS_AWARE_MIN_CANDIDATE_COUNT,
    TTS_AWARE_MAX_DURATION_RETRIES,
    FINAL_AUDIO_LUFS,
    CLIENT_VISIBLE_LOG_PREFIX,
)
from Common.language_map import normalize_target_language_codes
from Common.tts_languages import ALL_TTS_LANGUAGE_CODES
from Common.video_utils import get_video_duration
from video_translate import (
    DEFAULT_MODELS,
    ClientFatalError,
    _speech_rate_preference_arg,
    _SUBTITLE_MODE_CHOICES,
)
from remote_client import resolve_server
import scheduler_client


# ============================================================
# 常量
# ============================================================

# 排除流水线派生文件（如 _translated_en.mp4、_vocals.wav、_upload_480p.mp4 等）
# 统一引用 Common 中的 PIPELINE_DERIVED_STEM_MARKERS，新增派生类型时只需在 Common 中添加
_IGNORED_STEM_MARKERS = PIPELINE_DERIVED_STEM_MARKERS


# ============================================================
# 辅助函数
# ============================================================

def _log(msg: str):
    """带时间戳的日志输出，用于关键节点。"""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    print(f"[{timestamp}] {msg}", flush=True)


def _is_candidate_video(path: Path) -> bool:
    """判断是否为待翻译的候选视频文件（排除流水线派生文件）。"""
    if not path.is_file():
        return False
    if path.suffix.lower() not in VIDEO_CONTAINER_SUFFIXES:
        return False
    stem_lower = path.stem.lower()
    return not any(marker in stem_lower for marker in _IGNORED_STEM_MARKERS)


def _format_seconds(seconds: float) -> str:
    """将秒数格式化为 HH:MM:SS。"""
    total_seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


# ============================================================
# 目录扫描与校验
# ============================================================

def scan_videos_recursive(root_dir: Path) -> list[Path]:
    """递归扫描目录，发现所有候选视频文件。

    返回按路径排序的视频列表。
    """
    videos: list[Path] = []
    for path in sorted(root_dir.rglob("*")):
        if _is_candidate_video(path):
            videos.append(path)
    return videos


def dedup_stem_variants(videos: list[Path]) -> list[Path]:
    """对同目录下的 stem 变种视频去重，保留最短 stem（即原始视频）。

    场景：同一目录下可能有原视频及其派生文件（如 xxx_upload_480p.mp4、
    xxx_translated_en.mp4）。虽然 PIPELINE_DERIVED_STEM_MARKERS 已过滤已知派生模式，
    但可能出现未登记的变种命名。此函数作为兜底：如果同目录下多个候选视频的 stem
    存在"前缀 + _"关系，则视为同源变种，只保留 stem 最短的那个（原始视频）。

    例如：家里家外1.mp4 + 家里家外1_edited.mp4 -> 保留 家里家外1.mp4
    """
    # 按父目录分组
    dir_to_videos: dict[str, list[Path]] = {}
    for vp in videos:
        dir_key = str(vp.resolve().parent)
        dir_to_videos.setdefault(dir_key, []).append(vp)

    result: list[Path] = []
    for dir_key, vps in dir_to_videos.items():
        if len(vps) <= 1:
            result.extend(vps)
            continue

        # 按 stem 长度排序，最短的在前
        sorted_vps = sorted(vps, key=lambda p: len(p.stem))
        base = sorted_vps[0]
        base_stem = base.stem.lower()

        # 检查所有其他视频是否都是 base 的变种（stem 以 base_stem + "_" 开头）
        all_variants = all(
            vp.stem.lower().startswith(base_stem + "_")
            for vp in sorted_vps[1:]
        )

        if all_variants:
            # 保留 base，警告变种被跳过
            variants_str = ", ".join(vp.name for vp in sorted_vps[1:])
            print(f"[跳过] {base.parent.name}/: 检测到 stem 变种，"
                  f"保留 {base.name}，跳过 {variants_str}")
            result.append(base)
        else:
            # 存在真正不同的视频，全部保留（由 validate_independent_dirs 报错）
            result.extend(vps)

    return sorted(result)


def validate_independent_dirs(videos: list[Path]) -> None:
    """校验每个视频的父目录只含这一个视频文件。

    不满足则报错退出，提示使用 Tools/organize_videos_into_folders.py 整理。
    """
    # 按父目录分组
    dir_to_videos: dict[str, list[Path]] = {}
    for vp in videos:
        dir_key = str(vp.resolve().parent)
        dir_to_videos.setdefault(dir_key, []).append(vp)

    multi_video_dirs = {d: vps for d, vps in dir_to_videos.items() if len(vps) > 1}
    if multi_video_dirs:
        _log('[错误] 以下目录中包含多个视频文件，违反"每个视频独立目录"规则：')
        for dir_path, vps in multi_video_dirs.items():
            print(f"  目录: {dir_path}")
            for vp in vps:
                print(f"    - {vp.name}")
        print()
        print('每个视频文件必须在独立目录下，且同一批量任务中各目录名不能重复，')
        print('否则翻译中间结果（segments/ 等）会互相覆盖导致错乱。')
        print()
        print('推荐做法：将每集放入独立子目录，目录名和文件名用集号对应，如：')
        print('  短剧/1/1.mp4')
        print('  短剧/2/2.mp4')
        print('  短剧/3/3.mp4')
        print()
        print('可使用 Tools/organize_videos_into_folders.py 自动整理视频到独立目录。')
        sys.exit(1)


def validate_unique_dir_names(videos: list[Path]) -> None:
    """校验所有视频父目录名不重复。

    服务端用父目录名作为子目录名（_compute_dest_dir），目录名冲突会导致
    segments 结果互相覆盖。冲突则报错退出，建议缩小范围。
    """
    name_to_paths: dict[str, list[Path]] = {}
    for vp in videos:
        parent_name = vp.resolve().parent.name
        name_to_paths.setdefault(parent_name, []).append(vp)

    duplicates = {name: paths for name, paths in name_to_paths.items() if len(paths) > 1}
    if duplicates:
        _log("[错误] 多个视频的目录名重复，服务端子目录会冲突，segments 结果将互相覆盖！")
        for name, paths in duplicates.items():
            print(f'  目录名 "{name}":')
            for p in paths:
                print(f"    {p}")
        print()
        print('每个视频的目录名在同一个批量任务中必须唯一。')
        print('建议缩小范围，例如只跑某一季（season1）下的视频，避免不同季同名目录冲突。')
        sys.exit(1)


def check_srt_files(videos: list[Path]) -> None:
    """检查每个视频目录下是否有同 stem 的 SRT 文件，缺失则警告。

    SRT 缺失不影响翻译，只影响 ASR 校准精度。
    """
    missing: list[Path] = []
    for vp in videos:
        srt_path = vp.with_suffix(".srt")
        if not srt_path.exists():
            # 也检查大写扩展名
            srt_path_upper = vp.with_suffix(".SRT")
            if not srt_path_upper.exists():
                missing.append(vp)

    if missing:
        print(f"[警告] 以下 {len(missing)} 个视频缺少同名 SRT 字幕文件（不影响翻译，只影响 ASR 校准精度）：")
        for vp in missing[:10]:
            print(f"  {vp.parent.name}/{vp.name}")
        if len(missing) > 10:
            print(f"  ... 还有 {len(missing) - 10} 个")
        print()


# ============================================================
# 视频时长统计
# ============================================================

def print_video_summary(videos: list[Path]) -> float:
    """打印视频时长统计，返回总时长（秒）。"""
    _log(f"--- 视频时长统计 ({len(videos)} 个视频) ---")
    total_duration = 0.0
    for vp in videos:
        try:
            duration = get_video_duration(vp)
            total_duration += duration
            size_mb = vp.stat().st_size / (1024 * 1024)
            print(f"  {vp.parent.name}/{vp.name}  {_format_seconds(duration)}  {size_mb:.1f}MB")
        except Exception as e:
            print(f"  {vp.parent.name}/{vp.name}  [时长获取失败: {e}]")
    print(f"  {'─' * 50}")
    print(f"  总时长: {_format_seconds(total_duration)}  共 {len(videos)} 个视频")
    print()
    return total_duration


def print_batch_timing(
    start_time: datetime,
    end_time: datetime,
    elapsed: float,
    total_duration: float,
) -> None:
    """打印批量计时报告。"""
    _log(f"{'=' * 60}")
    _log(f"批量翻译完成！")
    _log(f"  开始: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    _log(f"  结束: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
    _log(f"  总耗时: {_format_seconds(elapsed)}")
    _log(f"  视频总时长: {_format_seconds(total_duration)}")
    if total_duration > 0:
        ratio = elapsed / total_duration
        _log(f"  处理速度比: {ratio:.2f}x（耗时 / 视频时长）")
    _log(f"{'=' * 60}")


# ============================================================
# 命令行入口
# ============================================================

class _LangArgParser(argparse.ArgumentParser):
    """语种参数（--source/--target）报错单行化：不输出 usage 与完整 choices 表。"""

    def error(self, message: str):
        if 'arguments are required' in message:
            if '--source' in message:
                self.exit(2, '缺少 --source（源语言代码，必填，例如 zh/en），完整列表见 --help\n')
            if '--target' in message:
                self.exit(2, '缺少 --target（目标语言代码，例如 zh/en），完整列表见 --help\n')
        elif 'invalid choice' in message:
            value = message.split('invalid choice: ', 1)[1].split(' (choose from', 1)[0].strip()
            if '--source' in message:
                self.exit(2, f"无效的 --source 值: {value}（源语言代码，例如 zh/en），完整列表见 --help\n")
            if '--target' in message:
                self.exit(2, f"无效的 --target 值: {value}（目标语言代码，例如 zh/en），完整列表见 --help\n")
        super().error(message)


def build_arg_parser() -> argparse.ArgumentParser:
    p = _LangArgParser(
        description="批量视频翻译：扫描目录 -> 委托 process_video_pipeline（提取音频 -> 远程翻译 -> 本地合并音轨）"
    )
    p.add_argument("input_dir", help="包含视频文件的根目录，递归扫描所有子目录。")
    p.add_argument('--target', '-t', dest='targets', nargs='+', default=['en'],
                   choices=ALL_TTS_LANGUAGE_CODES,
                   help='要翻译输出的目标语言代码，默认：en（English）')
    p.add_argument('--source', '-s', required=True, choices=ALL_ASR_LANGUAGE_CODES,
                   help='输入音频的源语言代码（必填，例如 en, zh）。源语言路由 ASR 引擎与识别模式，缺失即报错，不设默认值')
    p.add_argument('--separate', action=argparse.BooleanOptionalAction, default=True,
                   help='是否运行人声分离以去除背景音。默认开启；传 --no-separate 关闭。')
    p.add_argument('--detect-nonverbal-and-singing', action=argparse.BooleanOptionalAction, default=True,
                   help='检测「非语言人声」（笑/咳/喷嚏/掌声/叹息）与「唱歌」段，从 vocals 分流到背景音轨道以保留在最终输出中。'
                        '适用于短剧、电影等场景。默认开启；传 --no-detect-nonverbal-and-singing 关闭。')
    p.add_argument('--denoise', choices=['none', 'normal', 'aggressive'], default='aggressive',
                   help='音频降噪类型（需要人声分离）。none=不降噪，normal=标准降噪，aggressive=激进降噪。默认：aggressive')
    p.add_argument('--extract-residual-noise', action=argparse.BooleanOptionalAction, default=True,
                   help='提取 ASR 未识别区间的背景噪音片段（写字、摩擦、开门等），在最终混音时叠加到背景音轨道。'
                        '需要启用人声分离。默认开启；传 --no-extract-residual-noise 关闭。')
    
    p.add_argument('--asr-mode', choices=['basic', 'precise'], default='precise',
                   help='ASR 说话人切分模式: basic=ASR 自带说话人切分, precise=二次精细说话人切分（默认）')
    p.add_argument('--enable-visual-diarization', '-vd', action=argparse.BooleanOptionalAction, default=False,
                   help='是否启用视觉辅助说话人切分（视觉 diarization）。默认关闭。'
                        '默认（未指定 --subtitle-mode 且不开 --lipsync）本地抽 mp3 上传服务端（带宽友好）；'
                        '开启时压缩视频后上传（--subtitle-mode 指定时 720p/25fps，'
                        '默认 480p/25fps），由服务端在 diarization 阶段结合人脸跟踪/嘴部运动等'
                        '视觉信号辅助说话人切分。最终合成视频仍使用本地高清原版。')

    p.add_argument('--translation-models', default=",".join(DEFAULT_MODELS),
                   help='翻译模型列表，以逗号分隔，按顺序依次尝试。同一模型可重复出现，重复=失败后用该模型再采样一次。空值使用默认模型。')
    p.add_argument('--extra-translation-guideline',
                   help='包含额外翻译指南（e.g.定制化场景要求）的文本文件路径（可选参数）')
    p.add_argument('--tts-aware-max-retries', type=int, default=TTS_AWARE_MAX_DURATION_RETRIES,
                   help=f'TTS感知翻译中每句的自适应翻译重试次数（默认: {TTS_AWARE_MAX_DURATION_RETRIES}）')
    p.add_argument('--tts-speech-rate-preference', type=_speech_rate_preference_arg,
                   default=None,
                   help='TTS 语速偏好：auto=自动（默认，按语言对语速特性自动定值，'
                        '目标语言更啰嗦自动放慢、更简洁自动加快，调整幅度 ±20%% 以内）；'
                        '填数字则严格执行：1.0=与原声等速，<1 偏慢、>1 偏快，合法区间 [0.5, 2.0]')
    p.add_argument('--tts-aware-min-candidate-count', type=int, default=TTS_AWARE_MIN_CANDIDATE_COUNT,
                   help=f'收集阶段凑满目标：哑火/质量筛选后的存活候选条数（1-10），越大阶段 3 ASR 选优范围越广。默认: {TTS_AWARE_MIN_CANDIDATE_COUNT}')
    p.add_argument('--asr-reselect', action=argparse.BooleanOptionalAction, default=True,
                   help='在所有段翻译完成后执行 ASR 候选重选：用更大 ASR 模型批量识别候选音频，'
                        '回听比对结果（判定 FAIL / 召回率不足）只扣分不淘汰，'
                        '与文本+音色+音质综合排序（幻觉嫌疑候选先降位）。'
                        '默认开启；传 --no-asr-reselect 关闭。')
    p.add_argument('--final-lufs', type=float, default=FINAL_AUDIO_LUFS,
                   help=f'最终音频 final.mp3 的整体响度目标，单位 LUFS'
                        f'（EBU R128 / ATSC A/85 广播电视响度标准，数值越接近 0 越响）。'
                        f'控制视频合成后的最终音量：服务端在最终混音后把整条音频归一化到此响度。'
                        f'默认 {FINAL_AUDIO_LUFS}（广播电视标准响度）；要更响可调到 -18，要更轻可调到 -30。')

    p.add_argument('--burn-logo', action=argparse.BooleanOptionalAction, default=True,
                   help='在翻译成片打品牌水印 logo：默认智能避让选角（对角优先） + 60s 循环 + 弹出动画'
                        '（logo 高约视频高 5.5%%，详见 品牌水印logo说明.md）。'
                        '默认开启；传 --no-burn-logo 关闭。'
                        '打标会对视频流重编码（有 GPU 时走 NVENC 硬件加速），合成耗时会相应增加。')
    p.add_argument('--burn-logo-corner', choices=['auto', 'tr', 'br', 'bl', 'tl'], default='auto',
                   help='水印角：auto=抽帧检测四角占用自动避让（默认，对角优先：无占用选 tr，'
                        '有占用优先选占用角的对角，原视频自带台标时不叠上去）；'
                        'tr/bl/br/tl=手动指定。仅 --burn-logo 开启时生效。')
    p.add_argument('--burn-logo-static', action='store_true',
                   help='水印整片常亮（旧行为）：关闭 60s 循环与弹出动画；'
                        '避让选角仍生效。仅 --burn-logo 开启时生效。')
    p.add_argument('--burn-logo-image', type=Path, default=None,
                   help='自定义水印图 PNG 路径：换成你自己的 logo（替代品牌默认图），'
                        '避让选角、60s 循环与弹出动画规格不变；文件缺失直接报错。'
                        '仅 --burn-logo 开启时生效，详见 品牌水印logo说明.md。')

    p.add_argument('--subtitle-mode', choices=list(_SUBTITLE_MODE_CHOICES),
                   default=None,
                   help='字幕处理模式（默认不启用）: '
                        'replace=翻译前做字幕分析拿源 SRT，翻译后直接贴译制字幕（不擦除原字幕）；'
                        'erase-replace=翻译前做字幕分析拿源 SRT，翻译后擦除原字幕+贴译制字幕；'
                        'recognize=只做字幕分析产出源 SRT 供 ASR 联合校准（不贴字、不擦除、不产出字幕成片）')
    p.add_argument('--lipsync', '-l', action='store_true',
                   help='翻译成片后追加口型对齐（上传压缩视频远程分析归属 → 逐驱动窗切高清片段远程生成 → '
                        '本地装配），输出 <原名>_translated_<语言>_lipsync.mp4，翻译成片不受影响。'
                        '将自动上传压缩视频：--subtitle-mode 指定时压缩到 720p/25fps，'
                        '默认压缩短边 Basic 单人入口 256、其余入口 480（25fps）。'
                        '交付分辨率长边 ≤1920。视频分析不限时长（超长视频分析耗时约与视频等长）；'
                        '句级增量重跑，失败只警告并继续。默认关闭。')
    p.add_argument('--lipsync-clear-cache', action='store_true',
                   help='删除全部已缓存的口型产物（HD 切片、口型片段、装配成片及报告）后重做'
                        '（归属计划仍合法时复用，不重跑分析）。'
                        '仅 --lipsync 开启时生效。')
    p.add_argument('--lipsync-reanalyze', action='store_true',
                   help='口型对齐重新分析归属计划：跳过计划复用判定，重跑远程分析；'
                        '旧口型切片/片段全部作废并重新生成，装配成片自动重装配'
                        '（分析约 1× 视频时长）。用于归属计划仍判可复用、'
                        '但需按当前分析逻辑重出的场景。'
                        '仅 --lipsync 开启时生效。')
    p.add_argument('--lipsync-face-ratio', type=float, default=0.12,
                   help='口型对齐轨迹质量脸高占比门覆盖值（float，默认 0.12）：'
                        '覆盖服务端归属分析的 face_height_ratio_p50 门，'
                        '越小越宽松。默认 0.12 与现行一致，默认路径行为不变；'
                        '仅 --lipsync 开启时生效。')
    # 连接目标：--local 直连本机服务端（调试用）；默认走云端调度器自动分配
    p.add_argument('--local', action='store_true',
                   help='连接本机服务端 http://localhost:8000/video-translate（调试用）；'
                        '不指定则走云端调度器自动分配空闲节点')
    p.add_argument('--edit-rerun', '-e', action='store_true',
                   help='编辑重跑模式：检测本地编辑（改ASR/改翻译/替换合成音频/删语种/删mp3/删txt），'
                        '上传修改的文件并删除服务端对应的下游产物，服务端跳过ASR直接从翻译开始。'
                        '要求服务端已有该任务的运行记录。')
    p.add_argument('--stop-after-translation', action='store_true',
                   help='翻译完成后停止流水线，跳过 TTS / 音频合并 / 最终混音。'
                        '翻译完成后始终生成 full_translation.srt 字幕文件（无论是否启用此参数）。'
                        '核心用途：翻译文本后人工介入检查，确认无误后再继续后续流程。')
    p.add_argument('--new-task', '-n', action='store_true',
                   help='强制从头重新翻译：删除本地已翻译视频、segments 目录和 .vt_task_id 文件，'
                        '在服务端创建全新任务。用于需要完全重跑的场景。'
                        '批量模式下删除的是根目录下的统一 .vt_task_id 文件。')

    return p


def main():
    p = build_arg_parser()
    args = p.parse_args()

    # 解析输入目录
    root_dir = Path(args.input_dir).resolve()
    if not root_dir.exists() or not root_dir.is_dir():
        _log(f"[错误] 目录不存在: {root_dir}")
        sys.exit(1)

    # ── Step 1: 递归扫描目录，发现视频文件 ──────────────────
    step_start = perf_counter()
    _log(f"--- Step 1: 扫描目录 ---")
    _log(f"扫描目录: {root_dir}")
    videos = scan_videos_recursive(root_dir)
    if not videos:
        _log("未发现可翻译的视频文件。")
        return

    _log(f"发现 {len(videos)} 个视频文件。")

    # 去重同目录下的 stem 变种（如原视频 + 未登记的派生文件）
    videos = dedup_stem_variants(videos)

    _log(f"Step 1 完成，耗时 {_format_seconds(perf_counter() - step_start)}")
    step_start = perf_counter()

    # ── Step 2: 校验 ────────────────────────────────────────
    _log("--- Step 2: 校验视频目录 ---")
    validate_independent_dirs(videos)
    validate_unique_dir_names(videos)
    check_srt_files(videos)

    _log(f"Step 2 完成，耗时 {_format_seconds(perf_counter() - step_start)}")
    step_start = perf_counter()

    # 解析服务端地址：--local 直连本机（调试用）；云端走调度器任务流程
    #（登记任务（幂等键持久化于根目录 .vt_job.json）→ 排队分配节点）
    if args.local:
        server_url = resolve_server(local=True)
    else:
        if args.new_task:
            scheduler_client.clear_submission_state(root_dir)
        try:
            _session = scheduler_client.JobSession.ensure(
                state_dir=root_dir, input_files=videos,
                force_new_key=args.edit_rerun,
                source_language=args.source)
            server_url = _session.worker_url
        except scheduler_client.JobClosed as e:
            print(str(e))
            sys.exit(0)
        except KeyboardInterrupt:
            print("已退出排队/取消")
            sys.exit(130)
        except (ConnectionError, RuntimeError, FileNotFoundError, OSError) as e:
            _log(f"[错误] {e}")
            sys.exit(1)

    # ── Step 3: 视频时长统计 ────────────────────────────────
    _log("--- Step 3: 视频时长统计 ---")
    total_duration = print_video_summary(videos)

    _log(f"Step 3 完成，耗时 {_format_seconds(perf_counter() - step_start)}")
    step_start = perf_counter()

    # ── Step 4: 单次调用 process_video_pipeline ─────────────
    targets = normalize_target_language_codes(args.targets)

    _log("--- Step 4: 启动批量视频翻译流水线 ---")
    _log(f"视频数: {len(videos)}, 目标语言: {', '.join(targets)}")
    if args.local:
        _log("服务端: 本机直连（--local 调试）")
    else:
        _log("服务端: 已通过调度器分配执行节点")

    batch_start_time = datetime.now()
    batch_start_counter = perf_counter()

    try:
        from video_translate import process_video_pipeline
        process_video_pipeline(
            videos,
            targets,
            server_url,
            source=args.source,
            separate=args.separate,
            detect_nonverbal_and_singing=args.detect_nonverbal_and_singing,
            denoise=args.denoise,
            extract_residual_noise=args.extract_residual_noise,
            asr_mode=args.asr_mode,
            translation_models=args.translation_models,
            tts_aware_max_retries=args.tts_aware_max_retries,
            tts_speech_rate_preference=args.tts_speech_rate_preference,
            tts_aware_min_candidate_count=args.tts_aware_min_candidate_count,
            extra_translation_guideline=args.extra_translation_guideline,
            enable_visual_diarization=args.enable_visual_diarization,
            edit_rerun=args.edit_rerun,
            stop_after_translation=args.stop_after_translation,
            new_task=args.new_task,
            keep_server_files=os.environ.get('VT_KEEP_SERVER_FILES') == '1',
            task_id_dir=root_dir,
            asr_reselect=args.asr_reselect,
            final_lufs=args.final_lufs,
            lipsync=args.lipsync,
            subtitle_mode=args.subtitle_mode,
            lipsync_clear_cache=args.lipsync_clear_cache,
            lipsync_reanalyze=args.lipsync_reanalyze,
            lipsync_face_ratio=args.lipsync_face_ratio,
            burn_logo=args.burn_logo,
            burn_logo_image=args.burn_logo_image,
            burn_logo_corner=args.burn_logo_corner,
            burn_logo_hold=999999.0 if args.burn_logo_static else 60.0,
            burn_logo_pop=not args.burn_logo_static,
        )
    except KeyboardInterrupt:
        print("\n\n用户取消，批量视频翻译流程已中断。")
        sys.exit(130)
    except SystemExit:
        raise
    except ClientFatalError as e:
        # 显式开关失约 = 硬中断：与 video_translate.main 同形态
        # （>>> ERROR: {code} | {message} + 非零退出），不降级继续
        print(f"{CLIENT_VISIBLE_LOG_PREFIX} ERROR: {e.code} | {e.message}")
        print("错误代码说明请参考: 错误代码说明.md")
        sys.exit(1)
    except Exception as e:
        _log(f"[错误] {e}")
        sys.exit(1)

    # ── Step 5: 批量计时报告 ────────────────────────────────
    _log(f"Step 4 完成，耗时 {_format_seconds(perf_counter() - step_start)}")
    batch_elapsed = perf_counter() - batch_start_counter
    batch_end_time = datetime.now()
    print_batch_timing(batch_start_time, batch_end_time, batch_elapsed, total_duration)


if __name__ == "__main__":
    main()
