#!/usr/bin/env python3
"""开源版视频翻译入口：本地提取音频 -> 远程翻译 -> 本地视频音轨替换。

与 audio_translate.py 的纯远程调用模式不同，视频翻译采用
"本地视频操作 + 远程音频翻译" 的混合架构，避免上传大视频文件。

调用链：
    video_translate.py
      ├── Step 1: extract_audio_ffmpeg()         # 本地 ffmpeg
      ├── Step 2: audio_translate.main()         # 直接调用（同进程，非 subprocess；
      │           经 resolve_server 解析服务端地址，云端调度器/--local 均在此解析）
      ├── Step 3: mux_audio_into_video()         # 本地 ffmpeg（视频画面不做任何伸缩）
      │           # 默认打品牌水印：避让选角 + 60s 循环 + 弹出动画；--no-burn-logo 关闭、
      │           # --burn-logo-corner 指定/避让选角、--burn-logo-static 旧行为整片常亮
      └── Step 4: lipsync（可选）—— 上传成片 → 远程口型对齐 → 下载 _lipsync 成片

依赖：
    - ffmpeg / ffprobe 在 PATH 中可用
    - requests（audio_translate.py 依赖）
    - Common/ 下的共享模块

示例：
    python video_translate.py "video.mp4" -t en
    python video_translate.py "a.mp4" "b.mp4" -t en
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path


from Common.asr_languages import ALL_ASR_LANGUAGE_CODES
from Common.config import (
    FINAL_AUDIO_FILENAME,
    FINAL_AUDIO_LUFS,
    TTS_AWARE_MIN_CANDIDATE_COUNT,
    TTS_AWARE_MAX_DURATION_RETRIES,
    build_segments_dir,
)
from Common.language_map import get_language_dir_name, normalize_target_language_codes
from Common.tts_languages import ALL_TTS_LANGUAGE_CODES
from Common.config import build_compressed_upload_path, build_translated_output_path
from Common.video_utils import (
    compress_video_for_upload,
    detect_gpu_available,
    extract_audio_ffmpeg,
    mux_audio_into_video,
)
from logo_vision_select import select_logo_corner
from remote_client import resolve_server


# 品牌水印 logo 资产路径（默认水印图：透明底白标 + 描边 + 投影）
BRAND_LOGO_PATH = Path(__file__).resolve().parent / "assets" / "brand" / "videotrans_logo_white_shadow.png"


# ============================================================
# 辅助函数
# ============================================================

def _log(msg: str):
    """带时间戳的日志输出，用于关键节点。"""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    print(f"[{timestamp}] {msg}", flush=True)


def _format_duration(seconds: float) -> str:
    """将秒数格式化为 HH:MM:SS。"""
    total_seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def build_lipsync_output_path(out_video: Path) -> Path:
    """构建口型对齐成片路径：在翻译成片 stem 后追加 `_lipsync`。

    例如：1_translated_en.mp4 -> 1_translated_en_lipsync.mp4。
    批量扫描无需新增排除标记——stem 已含 `_translated_`
    （Common.config.PIPELINE_DERIVED_STEM_MARKERS 覆盖）。
    """
    return out_video.with_name(out_video.stem + "_lipsync" + out_video.suffix)


def _download_lipsync_report(client, task_id: str, remote_report: str,
                             lipsync_path: Path) -> Path | None:
    """尽力下载质量报告；失败仅告警并返回 None（不影响口型成片与失败归类）。

    成功与失败分支都调用：TBDub 判「无合格说话区间」等情形只有报告里的拒因，
    调 --lipsync-speak-thresh 时需要对照。
    """
    try:
        report_path = lipsync_path.with_name(lipsync_path.stem + ".report.md")
        client.download(task_id, remote_report, local_path=report_path)
        print(f"  质量报告已保存: {report_path.name}")
        return report_path
    except Exception as e:
        print(f"  [警告] 质量报告下载失败（不影响口型成片）: {e}")
        return None


def _run_lipsync_stage(
    video_data: dict[Path, dict],
    skipped_videos: list[Path],
    target_codes: list[str],
    server_url: str,
    task_id_dir: Path | None = None,
    lipsync_speak_thresh: float | None = None,
    keep_server_files: bool = False,
) -> None:
    """Step 4：逐视频逐语言上传成片做远程口型对齐，下载 `_lipsync` 成片与报告。

    失败一律「警告并继续」（单个视频/语言失败不影响其余，也不向上抛），
    已合成的翻译成片照常交付；结束时打印成功/跳过/失败汇总。
    Ctrl+C 例外：通知服务端取消后原样上抛（由外层统一走 130 退出链路），
    否则会在节点上留下占 GPU 的孤儿任务（300s 视频最长约 50 分钟）。
    """
    from audio_translate import _compute_dest_dir, _load_task_id
    from remote_client import RemoteScriptClient

    all_entries = list(video_data.items()) + [
        (v, {"upload": v.with_suffix(".mp3")}) for v in skipped_videos
    ]

    client = RemoteScriptClient(server_url)
    succeeded: list[str] = []
    failures: list[tuple[str, str]] = []
    skipped = 0

    for video_path, _data in all_entries:
        task_id = _load_task_id(video_path, task_id_dir=task_id_dir)
        if not task_id:
            print(f"[警告] 未找到 task_id，跳过口型对齐: {video_path.name}")
            skipped += 1
            continue
        dest_dir = _compute_dest_dir(video_path)

        for code in target_codes:
            out_video = build_translated_output_path(video_path, video_path, code)
            label = f"{out_video.name}"
            if not out_video.exists():
                skipped += 1
                continue

            lipsync_path = build_lipsync_output_path(out_video)
            if lipsync_path.exists() and \
                    lipsync_path.stat().st_mtime > out_video.stat().st_mtime:
                print(f"口型成片已存在且新于翻译成片，跳过: {lipsync_path.name}")
                skipped += 1
                continue

            remote_out = f"{dest_dir}/{out_video.name}"
            remote_lipsync = f"{dest_dir}/{lipsync_path.name}"
            remote_report = f"{dest_dir}/{lipsync_path.stem}.report.md"

            try:
                print(f"上传成片做口型对齐: {label}...")
                client.upload(out_video, task_id=task_id, dest_path=remote_out)

                remote_args = [remote_out, remote_lipsync]
                if lipsync_speak_thresh is not None:
                    remote_args.extend(["--speak-thresh", str(lipsync_speak_thresh)])

                print(f"远程口型对齐: {label}（约 10× 视频时长）...")
                client.run("lipsync_stage.py", remote_args, task_id=task_id)

                last_line = 0

                def on_progress(status_info):
                    """增量日志回调：照抄 audio_translate.py 的 stdout 打印口径。"""
                    nonlocal last_line
                    stdout = status_info.get("stdout", "")
                    if stdout:
                        print(stdout, end='', flush=True)
                    last_line = status_info.get("total_lines", last_line)

                try:
                    final_status = client.wait(
                        task_id, poll_interval=2.0, on_progress=on_progress,
                    )
                except KeyboardInterrupt:
                    # 通知服务端取消（尽力），否则节点上留占 GPU 的孤儿任务
                    print(f"\n中断信号收到，正在取消服务端口型任务 {task_id}...")
                    try:
                        client.cancel(task_id)
                        print("  服务端任务已请求取消")
                    except Exception as e:
                        print(f"  [警告] 取消请求失败: {e}")
                    print(f"  task_id={task_id} 已保存，重跑可恢复。")
                    raise

                return_code = final_status.get("return_code")
                if final_status.get("status") != "done" or \
                        (return_code is not None and return_code != 0):
                    # 失败分支也尽力取报告：拒因只在报告里（如无合格说话区间）
                    _download_lipsync_report(
                        client, task_id, remote_report, lipsync_path)
                    raise RuntimeError(
                        f"口型对齐未成功（status={final_status.get('status')}, "
                        f"return_code={return_code}）"
                    )

                client.download(task_id, remote_lipsync, local_path=lipsync_path)
                print(f"  口型成片已保存: {lipsync_path}")
                _download_lipsync_report(
                    client, task_id, remote_report, lipsync_path)

                succeeded.append(label)

                # 归档瘦身：删除 workspace 里的上传成片与产物（含报告）；
                # -k 调试模式（保留服务端文件）下不动，便于排查
                if not keep_server_files:
                    try:
                        client.delete_files(
                            task_id,
                            [remote_out, remote_lipsync, remote_report],
                        )
                    except Exception as e:
                        print(f"  [警告] 服务端临时文件删除失败: {e}")

            except Exception as e:
                print(f"[警告] 对口型失败 {video_path.name} ({code}): {e}，跳过并继续")
                failures.append((f"{video_path.name} ({code})", str(e)))

    print(f"--- 口型对齐汇总: 成功 {len(succeeded)} / 跳过 {skipped} / "
          f"失败 {len(failures)} ---")
    for name, reason in failures:
        print(f"  失败: {name} —— {reason}")


def _archive_task_after_pipeline(
    video_data: dict[Path, dict],
    server_url: str,
    task_id_dir: Path | None = None,
):
    """在视频翻译流水线全部完成后，归档服务端任务到 US3。

    从 .vt_task_id 文件读取 task_id（批量模式从 task_id_dir 读取），
    通知服务端上传到 US3 并删除本地文件。
    归档失败不影响已下载的翻译结果，仅打印警告。
    """
    if not video_data:
        return
    try:
        from audio_translate import _load_task_id
        from remote_client import RemoteScriptClient

        first_video = next(iter(video_data))
        task_id = _load_task_id(first_video, task_id_dir=task_id_dir)
        if not task_id:
            print("[归档] 未找到 task_id，跳过归档")
            return

        _log(f"--- 归档任务到 US3 ---")
        _log(f"正在归档历史任务 (task_id={task_id})...")
        client = RemoteScriptClient(server_url)
        result = client.archive_task(task_id)
        status = result.get("status", "unknown")
        if status == "archived":
            uploaded = result.get("uploaded", 0)
            skipped = result.get("skipped", 0)
            _log(f"归档完成：上传 {uploaded} 个文件，跳过 {skipped} 个已存在文件。")
            _log(f"服务端本地文件已清理。")
        elif status == "failed":
            error_msg = result.get("error", "未知错误")
            print(f"[警告] 归档失败：{error_msg}")
            print(f"服务端本地文件已保留，后续可手动重试归档。")
        else:
            _log(f"归档结果：{status}")
    except Exception as e:
        print(f"[警告] 归档请求失败：{e}")
        print(f"服务端本地文件已保留，不影响已下载的翻译结果。")


# ============================================================
# 主流程
# ============================================================

def process_video_pipeline(
    video_paths: list[Path],
    targets: list[str],
    server_url: str,
    *,
    source: str = "zh",
    separate: bool = True,
    detect_nonverbal_and_singing: bool = True,
    extract_residual_noise: bool = True,
    denoise: str = "aggressive",
    asr_mode: str = "precise",
    translation_models: str = "",
    review_models: str | None = None,
    tts_aware_max_retries: int = TTS_AWARE_MAX_DURATION_RETRIES,
    tts_speech_rate_preference: float | None = None,
    tts_aware_min_candidate_count: int = TTS_AWARE_MIN_CANDIDATE_COUNT,
    extra_translation_guideline: str | None = None,
    enable_visual_diarization: bool = False,
    edit_rerun: bool = False,
    stop_after_translation: bool = False,
    new_task: bool = False,
    keep_server_files: bool = False,
    task_id_dir: Path | None = None,
    asr_reselect: bool = True,
    final_lufs: float = FINAL_AUDIO_LUFS,
    lipsync: bool = False,
    lipsync_speak_thresh: float | None = None,
    burn_logo: bool = True,
    burn_logo_corner: str = "auto",
    burn_logo_hold: float = 60.0,
    burn_logo_fade: float = 1.0,
    burn_logo_rest: float = 2.0,
    burn_logo_pop: bool = True,
):
    """视频翻译主流程：提取音频 -> 远程翻译 -> 本地原视频画面 + 新音轨 mux。

    设计约束（"禁止伸缩"简化）：
        - 视频画面保持原速：不切分、不调速、不重新合并
        - 背景音轨保持原始时长，TTS 每段已被服务端强制贴合原段时长
        - 客户端只需把 final.mp3 mux 进原视频即可

    上传策略：
        - enable_visual_diarization=False（默认）：本地 ffmpeg 抽 mp3 -> 上传 mp3 给服务端，
          节省上传带宽（mp3 体积 ~ mp4 视频流的 1/10）。
        - enable_visual_diarization=True：本地压缩视频到 480p/25fps -> 上传压缩版给服务端，
          供服务端在 diarization 阶段结合视觉信号辅助说话人切分。
          压缩策略：短边 480px（与 S3FD minDetSize 对齐）、25fps、CRF 30，
          体积约为原版的 1/5~1/10。最终合成视频仍使用本地高清原版。
    """
    use_gpu = detect_gpu_available()
    gpu_status = "GPU 加速" if use_gpu else "CPU 模式"
    upload_mode = "上传视频" if enable_visual_diarization else "上传音频"
    _log(f"处理 {len(video_paths)} 个视频文件... ({upload_mode}; 音轨合并: {gpu_status})")

    target_codes = normalize_target_language_codes(targets)

    pipeline_start = time.perf_counter()
    step_start = time.perf_counter()

    # ── Step 1: 准备上传素材 ───────────────────────────────
    # - 默认走"本地抽 mp3 -> 上传 mp3"路径，省带宽
    # - 开启 enable_visual_diarization 则直接上传 mp4，让服务端在 diarization 阶段使用视觉信息
    _log("--- Step 1: 准备上传素材 ---")
    video_data: dict[Path, dict] = {}
    # 记录被跳过的视频（已存在翻译结果），批量模式下仍需同步其 segments
    skipped_videos: list[Path] = []

    # 批量模式 + 新任务：统一删除 task_id_dir 下的 .vt_task_id 文件
    if new_task and task_id_dir is not None:
        batch_task_id_file = task_id_dir / ".vt_task_id"
        if batch_task_id_file.exists():
            try:
                batch_task_id_file.unlink()
                print(f"[新任务] 删除批量任务ID文件: {batch_task_id_file}")
            except OSError as e:
                print(f"[警告] 无法删除 {batch_task_id_file}: {e}")

    for video_path in video_paths:
        if not video_path.exists():
            print(f"文件不存在: {video_path}，跳过")
            continue

        # 编辑重跑模式：不再在此处删除已翻译视频，改为 Step 2 检测到变更后再删除
        # （避免未检测到变更时白白删除视频；批量模式下仅变更的视频会重新合成）

        # 新任务模式：删除所有本地中间结果和输出，强制从头开始
        if new_task:
            # 删除已翻译的输出视频（使跳过检查通过）
            for code in target_codes:
                out_video = build_translated_output_path(video_path, video_path, code)
                if out_video.exists():
                    try:
                        out_video.unlink()
                        print(f"[新任务] 删除已翻译视频: {out_video.name}")
                    except OSError as e:
                        print(f"[警告] 无法删除 {out_video.name}: {e}")

            # 删除 segments 目录（ASR / TTS / 翻译等所有中间结果）
            segments_dir = build_segments_dir(video_path)
            if segments_dir.exists():
                try:
                    shutil.rmtree(segments_dir)
                    print(f"[新任务] 删除中间结果目录: {segments_dir.name}/")
                except OSError as e:
                    print(f"[警告] 无法删除 {segments_dir.name}: {e}")

            # 删除 .vt_task_id 文件（强制服务端创建新任务）
            # 批量模式（task_id_dir 不为 None）由循环外统一删除，此处跳过
            if task_id_dir is None:
                task_id_file = video_path.parent / ".vt_task_id"
                if task_id_file.exists():
                    try:
                        task_id_file.unlink()
                        print(f"[新任务] 删除任务ID文件: {task_id_file.name}")
                    except OSError as e:
                        print(f"[警告] 无法删除 {task_id_file.name}: {e}")

        # 检查是否所有目标语言的视频都已存在（编辑重跑模式跳过此检查，需先检测变更）
        if not edit_rerun and all(
            build_translated_output_path(video_path, video_path, code).exists()
            for code in target_codes
        ):
            print(f"所有目标视频已存在，跳过: {video_path}")
            skipped_videos.append(video_path)
            continue

        if edit_rerun:
            # 编辑重跑模式：跳过音频提取/视频压缩，服务端文件已存在
            mp3_path = video_path.with_suffix(".mp3")
            video_data[video_path] = {"upload": mp3_path}
            continue

        if enable_visual_diarization:
            # 压缩视频后上传（短边 480p / 25fps / CRF 30），节省上传带宽
            # 最终合成视频仍使用本地高清原版（Step 3 中 mux 使用 video_path）
            compressed_path = build_compressed_upload_path(video_path)
            if compressed_path.exists():
                print(f"压缩视频已存在: {compressed_path.name}，跳过压缩。")
            else:
                try:
                    print(f"压缩视频到 480p: {video_path.name}...")
                    compress_video_for_upload(
                        video_path, compressed_path, use_gpu=use_gpu,
                    )
                    orig_size = video_path.stat().st_size / (1024 * 1024)
                    comp_size = compressed_path.stat().st_size / (1024 * 1024)
                    print(f"压缩完成: {orig_size:.1f}MB -> {comp_size:.1f}MB")
                except Exception as e:
                    print(f"压缩视频失败 {video_path}: {e}，回退到上传原视频")
                    compressed_path = video_path
            video_data[video_path] = {"upload": compressed_path}
            print(f"视觉 diarization 已启用，将上传压缩视频: {compressed_path.name}")
        else:
            # 默认行为：本地抽 mp3
            mp3_path = video_path.with_suffix(".mp3")
            video_data[video_path] = {"upload": mp3_path}

            if mp3_path.exists():
                print(f"音频已存在: {mp3_path}，跳过提取。")
            else:
                try:
                    print(f"提取音频: {video_path.name}...")
                    extract_audio_ffmpeg(video_path, mp3_path)
                except Exception as e:
                    print(f"提取音频失败 {video_path}: {e}")
                    del video_data[video_path]

    _log(f"Step 1 完成，耗时 {_format_duration(time.perf_counter() - step_start)}")
    step_start = time.perf_counter()

    # ── Step 2: 远程音频翻译（直接调用 audio_translate.main()）──
    # 注意：不使用 subprocess，否则 Windows 下 Ctrl+C 无法传递给子进程
    _log("--- Step 2: 远程音频翻译 ---")
    upload_paths = [data["upload"] for data in video_data.values()]

    if upload_paths:
        # 构造 audio_translate.py 的命令行参数并直接调用
        audio_argv = [
            *[str(p) for p in upload_paths],
            "--target", *target_codes,
            "--source", source,
            # 内部管道：把已解析好的服务端 URL 传给 audio_translate（其
            # --pipeline-server-url 为 SUPPRESS 隐藏参数，不进 --help）
            "--pipeline-server-url", server_url,
        ]
        if not separate:
            audio_argv.append("--no-separate")
        if not detect_nonverbal_and_singing:
            audio_argv.append("--no-detect-nonverbal-and-singing")
        if not extract_residual_noise:
            audio_argv.append("--no-extract-residual-noise")
        audio_argv.extend(["--denoise", denoise])
        audio_argv.extend(["--asr-mode", asr_mode])
        if translation_models:
            audio_argv.extend(["--translation-models", translation_models])
        # 审查模型链：纯传参；缺省不传则服务端沿用翻译模型链通用段审查
        # （00 原则 39，无提档前插）
        if review_models:
            audio_argv.extend(["--review-models", review_models])
        audio_argv.extend(["--tts-aware-max-retries", str(tts_aware_max_retries)])
        # None（Auto）透传为 'auto'，服务端按语言对语速特性自动定值
        audio_argv.extend(["--tts-speech-rate-preference",
                           'auto' if tts_speech_rate_preference is None
                           else str(tts_speech_rate_preference)])
        audio_argv.extend(["--tts-aware-min-candidate-count", str(tts_aware_min_candidate_count)])
        # 最终音频整体响度（服务端在最终混音后对 final.mp3 做整体标准化）
        audio_argv.extend(["--final-lufs", str(final_lufs)])
        if extra_translation_guideline:
            audio_argv.extend(["--extra-translation-guideline", extra_translation_guideline])

        if enable_visual_diarization:
            audio_argv.append("--enable-visual-diarization")
            # 构建上传文件名映射：压缩视频用原文件名上传，保持服务端 stem 一致
            upload_as_map = {}
            for video_path, data in video_data.items():
                upload_path = data["upload"]
                if upload_path != video_path:
                    upload_as_map[str(upload_path)] = video_path.name
            if upload_as_map:
                import json
                audio_argv.extend(["--upload-as", json.dumps(upload_as_map, ensure_ascii=False)])

        if edit_rerun:
            audio_argv.append("--edit-rerun")

        if stop_after_translation:
            audio_argv.append("--stop-after-translation")

        # ASR 候选重选：客户端默认开启，必须显式双形式透传——服务端
        # argparse 默认 False，不传参数等于关闭
        audio_argv.append("--asr-reselect" if asr_reselect else "--no-asr-reselect")

        if new_task:
            audio_argv.append("--new-task")

        # 批量模式：指定统一的 task_id 存放目录
        if task_id_dir is not None:
            audio_argv.extend(["--task-id-dir", str(task_id_dir)])

        # video_translate.py 在视频合并后自行归档，audio_translate 不自动归档
        audio_argv.append("--no-archive")

        _log(f"调用 audio_translate.py (server={server_url})...")
        # 临时替换 sys.argv 以直接调用 audio_translate.main()
        original_argv = sys.argv
        sys.argv = ["audio_translate.py"] + audio_argv
        try:
            from audio_translate import main as audio_translate_main
            audio_translate_main()
        except SystemExit as e:
            # 退出码 130 = 被信号中断（Ctrl+C），属于主动取消，不报错但也不继续后续步骤
            if e.code == 130:
                sys.exit(130)
            # 0 / None = 正常完成，继续 Step 3
            if e.code not in (0, None):
                print(f"[错误] audio_translate.py 返回非零退出码: {e.code}")
                sys.exit(e.code)
        finally:
            sys.argv = original_argv

        # 编辑重跑模式：仅在检测到变更时删除对应视频的已翻译输出，触发 Step 3 重新合成
        if edit_rerun:
            import audio_translate as _at_module
            changed_dirs = _at_module.edit_rerun_had_changes
            if changed_dirs:
                for video_path in video_data:
                    # dest_dir 与 audio_translate._compute_dest_dir 一致：父目录名
                    dest_dir = video_path.resolve().parent.name
                    if dest_dir not in changed_dirs:
                        continue
                    for code in target_codes:
                        out_video = build_translated_output_path(video_path, video_path, code)
                        if out_video.exists():
                            try:
                                out_video.unlink()
                                print(f"[编辑重跑] 检测到变更，删除已翻译视频: {out_video.name}")
                            except OSError as e:
                                print(f"[警告] 无法删除 {out_video.name}: {e}")
            else:
                _log("编辑重跑未检测到变更，保留已翻译视频")

    _log(f"Step 2 完成，耗时 {_format_duration(time.perf_counter() - step_start)}")

    # ── Step 3: 合并音轨（视频画面保持原速，不做任何切分/调速）──────────
    # stop_after_translation 模式下没有 final.mp3，跳过音轨合并
    if stop_after_translation:
        _log("--- Step 3: 跳过音轨合并（stop-after-translation 模式）---")
        # 批量模式下，跳过的视频仍需同步 segments（服务端 -> 客户端），
        # 确保后续编辑重跑时本地文件完整
        if skipped_videos:
            _log("同步跳过的视频 segments...")
            try:
                from remote_client import RemoteScriptClient
                from audio_translate import _sync_files, _compute_dest_dir, _load_task_id
                sync_client = RemoteScriptClient(server_url)
                for video_path in skipped_videos:
                    task_id = _load_task_id(video_path, task_id_dir=task_id_dir)
                    if task_id:
                        dest_dir = _compute_dest_dir(video_path)
                        _sync_files(sync_client, task_id, video_path.parent,
                                   sub_dir=dest_dir, since=0)
            except Exception as e:
                print(f"  [警告] 跳过视频同步失败: {e}")
        _log("翻译文本和 SRT 字幕已生成，无需 TTS 和音轨合并。")
        # 流水线未跑完（中间状态），不归档、不删除服务端文件，以便后续继续运行
        _log("[stop-after-translation] 流水线未完成，保留服务端任务文件以便后续继续运行。")
        _log(f"流水线总耗时: {_format_duration(time.perf_counter() - pipeline_start)}")
        return

    step_start = time.perf_counter()
    _log("--- Step 3: 合并音轨 ---")

    # 品牌水印：默认打标；资产缺失时警告一次并降级为不打标，不阻断合成
    logo_png: Path | None = None
    if burn_logo:
        if BRAND_LOGO_PATH.exists():
            logo_png = BRAND_LOGO_PATH
        else:
            print(f"[警告] 品牌水印 logo 资产缺失，本次合成不打标: {BRAND_LOGO_PATH}")

    # 合成前同步检查：确保本地文件与服务端一致（所有模式统一执行）
    # 防止服务端重新生成的文件（如 combined.mp3/final.mp3）未被下载到本地
    # 批量模式下，跳过的视频也需要同步（服务端 -> 客户端），
    # 否则后续编辑重跑时本地 segments 不完整会导致误判
    _log("合成前文件同步检查...")
    try:
        from remote_client import RemoteScriptClient
        from audio_translate import _sync_files, _compute_dest_dir, _load_task_id
        sync_client = RemoteScriptClient(server_url)
        # 同步所有视频（包括跳过的），确保本地 segments 与服务端一致
        all_videos = list(video_data.keys()) + skipped_videos
        for video_path in all_videos:
            task_id = _load_task_id(video_path, task_id_dir=task_id_dir)
            if task_id:
                dest_dir = _compute_dest_dir(video_path)
                _sync_files(sync_client, task_id, video_path.parent,
                           sub_dir=dest_dir, since=0)
    except Exception as e:
        print(f"  [警告] 合成前文件同步检查失败: {e}")

    # 视觉选角结果按 video_path 缓存：选角只依赖原视频、与目标语言无关，避免多语言全量首跑重复抽帧+调模型
    video_corner_cache: dict = {}

    for code in target_codes:
        _log(f"处理语言: {code}")
        # Step 1 因"目标视频已存在"被跳过的视频也参与合成检查：
        # 其 final.mp3 若在视频合成后被更新（如响度参数调整触发重新归一化），需重新合成
        all_entries = list(video_data.items()) + [
            (v, {"upload": v.with_suffix(".mp3")}) for v in skipped_videos
        ]
        for video_path, data in all_entries:
            try:
                out_video = build_translated_output_path(video_path, video_path, code)
                mp3_path = data["upload"]
                # segments 目录由 upload 文件的 parent 决定（视频/mp3 同父目录），
                # 所以 build_segments_dir(upload) 与 build_segments_dir(video_path) 等价。
                segments_dir = build_segments_dir(mp3_path)
                lang_dir = segments_dir / get_language_dir_name(code)
                final_audio = lang_dir / FINAL_AUDIO_FILENAME

                if out_video.exists():
                    # 音频更新检测：final.mp3 的 mtime 晚于视频合成时间
                    # （响度参数调整后重新归一化 / 编辑重跑重新混音后同步下载）
                    # -> 删除旧视频，用最新音频重新合成
                    # （两个 mtime 均为本地文件系统时钟，无客户端/服务端时间差问题）
                    if final_audio.exists() and \
                            final_audio.stat().st_mtime > out_video.stat().st_mtime:
                        print(f"音频已更新（新于视频合成时间），删除旧视频重新合成: {out_video.name}")
                        try:
                            out_video.unlink()
                        except OSError as e:
                            print(f"[警告] 无法删除 {out_video.name}: {e}")
                            continue
                    else:
                        print(f"目标视频已存在，跳过: {out_video}")
                        continue

                if not final_audio.exists():
                    print(f"最终音频未找到 ({video_path.name}, {code})，跳过音轨合并")
                    continue

                # 视频不做任何伸缩，直接 mux；logo_png 非 None 时叠加品牌水印
                # （默认避让选角 + 60s 循环 + 弹出动画，共享实现 logo_overlay）
                # 视觉选角：打标开启且 corner=auto 时先问视觉模型；未配置网关/失败
                # 返回 None 维持 auto（mux 内部再走本地统计），显式指定角完全绕过视觉
                mux_corner = burn_logo_corner
                if logo_png is not None and burn_logo_corner == "auto":
                    if video_path not in video_corner_cache:
                        video_corner_cache[video_path] = select_logo_corner(video_path)
                    picked = video_corner_cache[video_path]
                    if picked:
                        mux_corner = picked["corner"]
                        print(f"  [logo选角] 视觉选角生效（{picked.get('model', '未知模型')}）: {mux_corner}")
                _log(f"  合并音轨: {video_path.name} + {final_audio.name} -> {out_video.name}...")
                mux_audio_into_video(video_path, final_audio, out_video, logo_png=logo_png,
                                     logo_corner=mux_corner,
                                     logo_hold=burn_logo_hold,
                                     logo_fade=burn_logo_fade,
                                     logo_rest=burn_logo_rest,
                                     logo_pop=burn_logo_pop)
                _log(f"  翻译视频已保存: {out_video}")

            except Exception as e:
                print(f"[错误] 处理 {video_path.name} ({code}) 失败: {e}")

    _log(f"Step 3 完成，耗时 {_format_duration(time.perf_counter() - step_start)}")

    # ── Step 4: 口型对齐（可选）──────────────────────────────
    # 必须早于 US3 归档：口型阶段要复用服务端任务目录（上传成片 / 下载产物），
    # 归档会把服务端本地文件清掉。失败一律警告并继续，翻译成片照常交付；
    # stop_after_translation 已在上方提前 return，不走本步。
    if lipsync:
        step_start = time.perf_counter()
        _log("--- Step 4: 口型对齐（TBDub）---")
        try:
            _run_lipsync_stage(
                video_data, skipped_videos, target_codes, server_url,
                task_id_dir=task_id_dir,
                lipsync_speak_thresh=lipsync_speak_thresh,
                keep_server_files=keep_server_files,
            )
        except Exception as e:
            # 兜底：阶段级异常也不中断已完成的翻译成片交付
            print(f"[警告] 口型对齐阶段异常，已跳过: {e}")
        _log(f"Step 4 完成，耗时 {_format_duration(time.perf_counter() - step_start)}")

    # 所有视频合并完成后，归档服务端任务到 US3
    if not keep_server_files:
        _archive_task_after_pipeline(video_data, server_url, task_id_dir=task_id_dir)
    else:
        _log("[调试模式] 保留服务端任务文件，跳过归档。")

    _log(f"流水线总耗时: {_format_duration(time.perf_counter() - pipeline_start)}")


# ============================================================
# 命令行入口
# ============================================================

# video pipeline
# 翻译模型 fallback 链：按顺序依次尝试，前一模型请求失败/译文验证不通过时切换下一个。
# 同一模型名可重复出现（如 qwen3.8-flash 两次）：重复 N 次 = 占 N 个槽位、获得 N 次
# 独立采样机会——LLM 输出有随机性，重试同一模型也可能给出不同译文。
# 这是有意设计，列表去重会减少重试机会，请勿"修正"重复项。
# 成本分工：专用翻译模型免费、打头做单句大头采样，通用模型计费、兜底语义与指令跟随（专用不服从长度指令时由方向校验拒绝后落到通用段）。
DEFAULT_MODELS = ['index-translate-35b', 'deepseek-v4.1-flash', 'deepseek-v4.1-flash', 'deepseek-v4.1-flash', 'gpt-6-luna', 'gemini-3.8-flash']

# 审查链由 --review-models 显式定义；缺省不传则服务端用翻译模型链通用段
# 审查（00 原则 39），客户端不设默认审查链。

# TTS 语速偏好 CLI 校验（argparse type）：'auto'/'none'/空 → None（Auto
# 模式，服务端按语言对语速特性自动定值）；数字 → 校验 [0.5, 2.0]
def _speech_rate_preference_arg(value: str):
    if value.strip().lower() in ('auto', 'none', ''):
        return None
    try:
        pref = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"语速偏好必须是数字或 auto，收到: {value!r}")
    if not 0.5 <= pref <= 2.0:
        raise argparse.ArgumentTypeError(
            f"语速偏好必须在 [0.5, 2.0] 区间内（1.0=等速，<1 偏慢，>1 偏快；auto=自动），收到: {pref}")
    return pref

def main():
    p = argparse.ArgumentParser(description="视频翻译：提取音频 -> 远程翻译 -> 本地视频同步")
    p.add_argument("inputs", nargs="+", help="本地视频文件路径列表（如 一个或者多个mp4）。")
    p.add_argument('--target', '-t', dest='targets', nargs='+', default=['en'], choices=ALL_TTS_LANGUAGE_CODES, help='要翻译输出的目标语言代码，默认：en（English）')
    p.add_argument('--source', '-s', default='zh', choices=ALL_ASR_LANGUAGE_CODES, help='输入音频的源语言代码（例如 en, zh），默认：zh（普通话，也支持中国方言），一般中文和英文视频，此参数可不管')
    p.add_argument('--separate', action=argparse.BooleanOptionalAction, default=True,
                   help='是否运行人声分离以去除背景音。默认开启；传 --no-separate 关闭，跳过分离直接使用原始音频。')
    p.add_argument('--detect-nonverbal-and-singing', action=argparse.BooleanOptionalAction, default=True,
                   help='检测「非语言人声」（笑/咳/喷嚏/掌声/叹息）与「唱歌」段，从 vocals 分流到背景音轨道以保留在最终输出中。'
                        '这些虽是人声但无需翻译，适用于短剧、电影等场景。默认开启；'
                        '传 --no-detect-nonverbal-and-singing 关闭。')
    p.add_argument('--denoise', choices=['none', 'normal', 'aggressive'], default='aggressive', help='音频降噪类型（需要人声分离）。none=不降噪，normal=标准降噪，aggressive=激进降噪。默认：aggressive')
    p.add_argument('--extract-residual-noise', action=argparse.BooleanOptionalAction, default=True,
                   help='提取 ASR 未识别区间的背景噪音片段（写字、摩擦、开门等），在最终混音时叠加到背景音轨道。'
                        '需要启用人声分离。默认开启；传 --no-extract-residual-noise 关闭。')
    
    p.add_argument('--asr-mode', choices=['basic', 'precise'], default='precise', help='ASR 说话人切分模式: basic=ASR 自带说话人切分, precise=二次精细说话人切分（默认）')
    p.add_argument('--enable-visual-diarization', '-v', action=argparse.BooleanOptionalAction, default=False,
                   help='是否启用视觉辅助说话人切分（视觉 diarization）。默认关闭。'
                        '关闭时本地抽 mp3 上传服务端（带宽友好）；'
                        '开启时本地压缩视频到 480p/25fps 后上传，由服务端在 diarization 阶段结合人脸跟踪/嘴部运动等'
                        '视觉信号辅助说话人切分。最终合成视频仍使用本地高清原版。')

    p.add_argument('--translation-models', default=",".join(DEFAULT_MODELS), help='翻译模型列表，以逗号分隔，按顺序依次尝试。同一模型可重复出现，重复=失败后用该模型再采样一次。空值使用默认模型。理论上可接任意模型，未来可拓展。')
    p.add_argument('--review-models', default=None,
                   help='审查模型列表，逗号分隔，仅通用模型有效（专用自动过滤）；'
                        '同一模型可重复=多次采样。'
                        '缺省不传则服务端沿用翻译模型链通用段审查。')
    p.add_argument('--extra-translation-guideline', help='包含额外翻译指南（e.g.定制化场景要求）的文本文件路径（可选参数）')
    p.add_argument('--tts-aware-max-retries', type=int, default=TTS_AWARE_MAX_DURATION_RETRIES,
                   help=f'TTS感知翻译中每句的自适应翻译重试次数（默认: {TTS_AWARE_MAX_DURATION_RETRIES}）')
    p.add_argument('--tts-speech-rate-preference', type=_speech_rate_preference_arg,
                   default=None,
                   help='TTS 语速偏好：auto=自动（默认，按语言对语速特性自动定值，'
                        '目标语言更啰嗦自动放慢、更简洁自动加快，调整幅度 ±20%% 以内）；'
                        '填数字则严格执行：1.0=与原声等速，<1 偏慢、>1 偏快，合法区间 [0.5, 2.0]')
    p.add_argument('--tts-aware-min-candidate-count', type=int, default=TTS_AWARE_MIN_CANDIDATE_COUNT,
                   help=f'收集阶段凑满目标：质量筛选后的存活候选条数（1-10），越大阶段 3 ASR 选优范围越广。默认: {TTS_AWARE_MIN_CANDIDATE_COUNT}')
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

    p.add_argument('--lipsync', action='store_true',
                   help='翻译成片后追加口型对齐（TBDub）：上传成片到节点远程重绘嘴部，'
                        '下载 <原名>_lipsync 成片与质量报告。成本约 10× 视频时长（3090 实测），'
                        '默认关闭。单条视频上限 300s（超出该视频跳过口型，翻译成片不受影响）；'
                        '失败只警告并继续，已合成的翻译成片照常交付。')
    p.add_argument('--lipsync-speak-thresh', type=float, default=None,
                   help='口型对齐的「是否说话」逐帧判定 logit 阈值（TBDub mask_speak_thresh）。'
                        '缺省不传、跟随 TBDub 服务端默认（当前 0.0）。'
                        '调高（0.5~1.5）判「说话」更严、听者误对齐更少，'
                        '但句首句尾轻声帧可能保留原片出现瞬态不同步；'
                        '调低（-1.0 附近）口型跟得更满、听者误对齐回升。')

    # 连接目标：--local 直连本机服务端（调试用）；默认走云端调度器自动分配
    p.add_argument('--local', action='store_true',
                   help='连接本机服务端 http://localhost:8000（调试用）；'
                        '不指定则走云端调度器自动分配空闲节点')
    p.add_argument('--edit-rerun', '-e', action='store_true',
                   help='编辑重跑模式：检测本地编辑（改ASR/改翻译/替换合成音频/删语种/删mp3/删txt），'
                        '上传修改的文件并删除服务端对应的下游产物，服务端跳过ASR直接从翻译开始。'
                        '要求服务端已有该任务的运行记录。')
    p.add_argument('--stop-after-translation', action='store_true',
                   help='翻译完成后停止流水线，跳过 TTS / 音频合并 / 最终混音。'
                        '翻译完成后始终生成 full_translation.srt 字幕文件（无论是否启用此参数）。'
                        '核心用途：翻译文本后人工介入检查，核查字幕内容和翻译指南，确认无误后再继续后续流程。')
    p.add_argument('--new-task', '-n', action='store_true',
                   help='强制从头重新翻译：删除本地已翻译视频、segments 目录和 .vt_task_id 文件，'
                        '在服务端创建全新任务。用于需要完全重跑的场景。')
    p.add_argument('--keep-server-files', '-k', action='store_true',
                   help='调试用：跑完后不归档、不删除服务端任务目录，方便检查中间产物。'
                        '注意：audio_translate 已通过 --no-archive 禁止自动归档，'
                        '本参数额外跳过 video_translate 最终的归档步骤。')

    
    args = p.parse_args()

    # 解析输入路径
    video_paths = [Path(p) for p in args.inputs]
    video_paths = [p for p in video_paths if p.exists()]
    if not video_paths:
        print("未找到有效的输入文件")
        sys.exit(1)

    # 检查每个视频是否在独立目录中（不同视频不能共享同一父目录）
    dir_to_videos: dict[str, list[Path]] = {}
    for vp in video_paths:
        dir_key = str(vp.resolve().parent)
        dir_to_videos.setdefault(dir_key, []).append(vp)
    multi_video_dirs = {d: vps for d, vps in dir_to_videos.items() if len(vps) > 1}
    if multi_video_dirs:
        print('[错误] 以下目录中包含多个视频文件，违反"每个视频独立目录"规则：')
        for dir_path, vps in multi_video_dirs.items():
            print(f"  目录: {dir_path}")
            for vp in vps:
                print(f"    - {vp.name}")
        print('每个视频/音频文件必须在独立目录下，且同一批量任务中各目录名不能重复，')
        print('否则翻译中间结果（segments/、.vt_task_id 等）会互相覆盖导致错乱。')
        print('推荐做法：将每集放入独立子目录，目录名和文件名用集号对应，如：')
        print('  短剧/1/1.mp4')
        print('  短剧/2/2.mp4')
        print('  短剧/3/3.mp4')
        print('解决方法：将每个视频拷贝到新的独立目录下再执行。')
        sys.exit(1)

    # 解析服务端地址：--local 直连本机（调试用），默认走云端调度器自动分配
    try:
        server_url = resolve_server(local=args.local)
    except (ConnectionError, RuntimeError) as e:
        print(f"[错误] {e}")
        sys.exit(1)

    try:
        process_video_pipeline(
            video_paths,
            args.targets,
            server_url,
            source=args.source,
            separate=args.separate,
            detect_nonverbal_and_singing=args.detect_nonverbal_and_singing,
            extract_residual_noise=args.extract_residual_noise,
            denoise=args.denoise,
            asr_mode=args.asr_mode,
            translation_models=args.translation_models,
            review_models=args.review_models,
            tts_aware_max_retries=args.tts_aware_max_retries,
            tts_speech_rate_preference=args.tts_speech_rate_preference,
            tts_aware_min_candidate_count=args.tts_aware_min_candidate_count,
            extra_translation_guideline=args.extra_translation_guideline,
            enable_visual_diarization=args.enable_visual_diarization,
            edit_rerun=args.edit_rerun,
            stop_after_translation=args.stop_after_translation,
            new_task=args.new_task,
            keep_server_files=args.keep_server_files,
            asr_reselect=args.asr_reselect,
            final_lufs=args.final_lufs,
            lipsync=args.lipsync,
            lipsync_speak_thresh=args.lipsync_speak_thresh,
            burn_logo=args.burn_logo,
            burn_logo_corner=args.burn_logo_corner,
            burn_logo_hold=999999.0 if args.burn_logo_static else 60.0,
            burn_logo_pop=not args.burn_logo_static,
        )
    except KeyboardInterrupt:
        print("\n\n用户取消，视频翻译流程已中断。")
        sys.exit(130)
    except Exception as e:
        print(f"错误: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
