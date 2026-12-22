#!/usr/bin/env python3
"""音频翻译客户端代理

将音频文件上传到服务端远程执行翻译流水线，实时查看步骤进度，增量下载翻译结果到本地。

用法：
    python audio_translate.py input.mp3 -t en

断点续跑（task_id 机制）：
    客户端与服务端为一对一模式：一个 task_id 对应一个固定的工作目录。
    上传音频后，会在第一个音频文件所在目录生成 .vt_task_id 文件记录 task_id。
    再次运行时（同一音频目录），脚本自动读取该文件，复用老 task_id 重新执行脚本--
    效果等价于登录服务器在同一目录下重新跑命令：服务端工作目录不变，
    audio_translate.py 内部的缓存检查机制会自动跳过已完成的步骤（ASR、翻译、TTS 等），
    只执行之前失败或未完成的步骤，实现断点续跑。
    如需强制从零开始，使用 --new-task 参数或手动删除 .vt_task_id 文件。

依赖：
    - requests（pip install requests）
    - remote_client.py（通用 HTTP 客户端）
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from datetime import datetime
from pathlib import Path


from Common.asr_languages import ALL_ASR_LANGUAGE_CODES
from Common.tts_languages import ALL_TTS_LANGUAGE_CODES
from Common.config import (
    TTS_AWARE_MIN_CANDIDATE_COUNT,
    TTS_AWARE_MAX_DURATION_RETRIES,
    FINAL_AUDIO_LUFS,
    CLIENT_VISIBLE_LOG_PREFIX,
)


from remote_client import RemoteScriptClient, normalize_server_url, resolve_server

from edit_rerun import preprocess_edit_rerun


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


# 静默心跳阈值（秒）：服务端连续无新输出达到该时长，客户端打一行心跳
# （照抄 video_translate.py 的展示层口径）。
_SILENT_HEARTBEAT_SECONDS = 60.0
# 非「正在运行的阶段」的 >>> 行关键字：状态/收尾行不当作阶段名。
_HEARTBEAT_STAGE_EXCLUDE_KW = (
    '取消', '跳过', 'ERROR', 'WARN', '编辑重跑', '任务已', '完成')


def _heartbeat_stage_name(line: str) -> str | None:
    """从一行服务端输出中解析阶段名（`>>> <阶段名>`）；非阶段行返回 None。

    排除取消/跳过/ERROR/WARN/编辑重跑/任务已/完成 等状态或收尾行，
    `|` 之后的技术明细剥掉只留阶段名（`>>> 响度标准化 | 语言=en` → `响度标准化`）。
    """
    stripped = line.lstrip()
    prefix = f'{CLIENT_VISIBLE_LOG_PREFIX} '
    if not stripped.startswith(prefix):
        return None
    content = stripped[len(prefix):].strip()
    if not content or any(kw in content for kw in _HEARTBEAT_STAGE_EXCLUDE_KW):
        return None
    return content.split(' | ', 1)[0].strip()


class _SilentHeartbeat:
    """长阶段静默心跳：服务端连续无新输出时的展示层提示（纯客户端本地行为）。

    每段静默期（相邻两次非空 stdout 之间）最多打一行心跳；收到新输出即重新
    计时并重新开放心跳，下一段静默会再打。只读本地时钟，不碰 total_lines /
    raw_total_lines，与 print、网络、看门狗完全解耦。
    """

    def __init__(self, task_id: str, interval: float = _SILENT_HEARTBEAT_SECONDS):
        self.task_id = task_id
        self.interval = interval
        self.last_output_time = time.monotonic()
        self.last_stage = '远程任务'
        self._beaten = False

    def feed(self, stdout: str, now: float | None = None) -> None:
        """收到非空 stdout：刷新静默起点、重新开放心跳、抽取最近阶段名。"""
        if now is None:
            now = time.monotonic()
        self.last_output_time = now
        self._beaten = False
        for line in stdout.splitlines():
            name = _heartbeat_stage_name(line)
            if name:
                self.last_stage = name

    def heartbeat_line(self, now: float | None = None) -> str | None:
        """到阈值且本段静默未打过 → 返回心跳行（并置已打）；否则 None。"""
        if now is None:
            now = time.monotonic()
        idle = now - self.last_output_time
        if idle < self.interval or self._beaten:
            return None
        self._beaten = True
        minutes = max(1, int(idle // 60))
        return (f"[心跳] {self.last_stage}阶段运行中，已 {minutes} 分钟无新输出"
                f"（服务端正常，任务 {self.task_id}）")


# ─── task_id 持久化 ───────────────────────────────────────

TASK_ID_FILENAME = ".vt_task_id"


def _get_task_id_marker(audio_path: Path, task_id_dir: Path | None = None) -> Path:
    """返回 .vt_task_id 文件路径。

    task_id_dir 优先（批量模式：统一存放在根目录），
    否则回退到 audio_path.parent（单视频模式：每个视频目录各一个）。
    """
    if task_id_dir is not None:
        return task_id_dir / TASK_ID_FILENAME
    return audio_path.parent / TASK_ID_FILENAME


def _save_task_id(audio_path: Path, task_id: str, task_id_dir: Path | None = None):
    """将 task_id 保存到 .vt_task_id 文件"""
    marker = _get_task_id_marker(audio_path, task_id_dir)
    marker.write_text(task_id, encoding="utf-8")


def _save_task_id_all(input_paths: list[Path], task_id: str, task_id_dir: Path | None = None):
    """将同一个 task_id 保存到所有输入文件所在目录的 .vt_task_id 文件。

    task_id_dir 不为 None 时（批量模式），只写一个文件到 task_id_dir。
    """
    if task_id_dir is not None:
        _save_task_id(input_paths[0], task_id, task_id_dir)
    else:
        for p in input_paths:
            _save_task_id(p, task_id)


def _load_task_id(audio_path: Path, task_id_dir: Path | None = None) -> str | None:
    """从 .vt_task_id 文件读取之前保存的 task_id"""
    marker = _get_task_id_marker(audio_path, task_id_dir)
    if marker.exists():
        task_id = marker.read_text(encoding="utf-8").strip()
        if task_id:
            return task_id
    return None


def _validate_task_ids(input_paths: list[Path], task_id_dir: Path | None = None) -> str | None:
    """检查所有输入文件目录下的 .vt_task_id 是否一致。

    task_id_dir 不为 None 时（批量模式），只检查 task_id_dir/.vt_task_id 一个文件。

    返回:
        一致的 task_id（所有目录都有且相同时）
        None（所有目录都没有 .vt_task_id）

    异常退出:
        如果某些目录有、某些没有，或 task_id 不一致，报错退出。
    """
    # 批量模式：单一文件，无需校验一致性
    if task_id_dir is not None:
        return _load_task_id(input_paths[0], task_id_dir)

    dir_task_ids: dict[str, str | None] = {}  # {目录绝对路径: task_id 或 None}
    for p in input_paths:
        dir_key = str(p.resolve().parent)
        if dir_key not in dir_task_ids:
            dir_task_ids[dir_key] = _load_task_id(p)

    # 去重后的 task_id 集合（排除 None）
    unique_ids = {v for v in dir_task_ids.values() if v is not None}

    if not unique_ids:
        # 所有目录都没有 task_id
        return None

    if len(unique_ids) > 1:
        # 多个不同的 task_id
        id_dirs = {}
        for dir_key, tid in dir_task_ids.items():
            if tid:
                id_dirs.setdefault(tid, []).append(dir_key)
        details = "\n".join(
            f"  task_id={tid}: {', '.join(dirs)}"
            for tid, dirs in id_dirs.items()
        )
        _log("[错误] 不同视频目录下的 .vt_task_id 不一致，不能混合执行！")
        print(f"  这些视频曾在不同任务中运行过，请先删除不需要的 .vt_task_id 文件：")
        print(details)
        sys.exit(1)

    # 只有一个 task_id，检查是否所有目录都有
    the_id = unique_ids.pop()
    missing_dirs = [k for k, v in dir_task_ids.items() if v is None]
    if missing_dirs:
        _log("[错误] 部分视频目录缺少 .vt_task_id，不能混合执行！")
        print(f"  task_id={the_id} 存在于部分目录，但以下目录没有：")
        for d in missing_dirs:
            print(f"    {d}")
        print("  这些视频从未在此任务中运行过，混合执行会导致文件混乱。")
        print("  如需重新跑，请删除所有相关目录下的 .vt_task_id 文件后重试。")
        sys.exit(1)

    return the_id


def _exit_task_not_found(task_id: str, input_paths: list[Path]):
    """task_id 在服务端不存在时报错退出。

    说明该任务的历史记录不在此服务器上（workspace 可能已被清理或此为另一台服务器）。
    """
    _log(f"[错误] 已保存的 task_id={task_id} 在服务端不存在。")
    print(f"  该任务的历史记录不在此服务器上（workspace 可能已被清理或此为另一台服务器）。")
    print(f"  解决方法：")
    print(f"    1. 删除以下 .vt_task_id 文件后重试：")
    for p in input_paths:
        marker = Path(p).parent / TASK_ID_FILENAME
        print(f"       {marker}")
    print(f"    2. 或使用 --new-task 参数强制创建新任务")
    sys.exit(1)


def _validate_input_files_match(client: RemoteScriptClient, task_id: str,
                                 input_paths: list[Path],
                                 upload_as_map: dict[str, str] | None = None):
    """校验当前输入文件与服务端历史任务是否一致。

    如果服务端已有不同的媒体文件，说明用户在同一个 task_id 下换了视频/音频文件，
    会导致翻译中间结果互相覆盖。此时应报错退出。

    匹配规则（按文件名 stem 比较，不比较扩展名）：
      - stem 完全相同 -> 同一源文件（如之前上传 .mp3，现在上传 .mp4）
      - 服务端文件 stem 以 "{input_stem}_" 开头 -> 流水线派生文件
        （如 {stem}_vocals.mp3、{stem}_others.mp3、{stem}_vocals_denoised.mp3）
      - 以上都不匹配，且服务端有其他媒体文件 -> 不同源，报错

    注意：当 --upload-as 映射存在时（如视觉 diarization 压缩视频用原文件名上传），
    使用映射后的服务端文件名 stem 做匹配，而非本地文件名。
    """
    if upload_as_map is None:
        upload_as_map = {}
    media_exts = {'.mp3', '.mp4', '.wav', '.m4a', '.flac', '.aac', '.ogg'}
    for input_path in input_paths:
        p = Path(input_path)
        dest_dir = _compute_dest_dir(p)
        try:
            result = client.list_files(task_id, sub_dir=dest_dir, since=0)
            server_files = {item["name"] for item in result.get("items", [])
                           if item["type"] == "file"}
        except Exception:
            # 子目录不存在，跳过检查（可能是新目录）
            continue

        # 使用映射后的服务端文件名 stem 做匹配（如压缩视频 _upload_480p -> 原文件名）
        server_name = upload_as_map.get(str(p), p.name)
        input_stem = Path(server_name).stem
        server_stems = {Path(f).stem for f in server_files}

        # 同一源文件（扩展名可能不同，如 mp3 -> mp4）
        if input_stem in server_stems:
            continue

        # 流水线派生文件（{stem}_vocals.mp3、{stem}_others.mp3 等）
        if any(s.startswith(f"{input_stem}_") for s in server_stems):
            continue

        # 当前文件不在服务端，检查是否有其他媒体文件（不同源视频/音频）
        server_media = {f for f in server_files
                       if Path(f).suffix.lower() in media_exts}
        if server_media:
            _log(f"[错误] 输入文件与历史任务不匹配！")
            print(f"  当前输入: {dest_dir}/{server_name}")
            print(f"  服务端历史文件: {', '.join(sorted(server_media))}")
            print(f"  task_id={task_id} 对应的任务使用的是不同的视频/音频文件。")
            print(f"  每次任务的视频/音频文件必须在独立文件夹下，")
            print(f"  否则翻译中间结果会互相覆盖导致错乱。")
            print(f"  解决方法：将要翻译的视频/音频拷贝到新的独立目录下再执行。")
            sys.exit(1)




# ─── 辅助函数 ─────────────────────────────────────────────

def _compute_dest_dir(file_path: Path) -> str:
    """计算文件在服务端工作目录中的子目录名（直接用父目录名）。

    例如：E:\\...\\《逐玉》\\1.mp3 -> "《逐玉》"

    多输入时，调用方应先通过 _validate_unique_parent_dirs 校验
    各输入文件的父目录名不重复，否则 segments 目录会冲突。
    """
    return file_path.resolve().parent.name


def _validate_independent_dirs(input_paths: list[Path]):
    """校验多个输入文件是否各自在独立目录中。

    同一目录下不能有多个输入文件，否则翻译中间结果（segments/、.vt_task_id 等）
    会互相覆盖导致错乱。
    """
    if len(input_paths) <= 1:
        return

    dir_to_files: dict[str, list[Path]] = {}
    for p in input_paths:
        dir_key = str(p.resolve().parent)
        dir_to_files.setdefault(dir_key, []).append(p)

    multi_file_dirs = {d: fps for d, fps in dir_to_files.items() if len(fps) > 1}
    if multi_file_dirs:
        _log('[错误] 以下目录中包含多个输入文件，违反"每个视频/音频独立目录"规则：')
        for dir_path, fps in multi_file_dirs.items():
            print(f"  目录: {dir_path}")
            for fp in fps:
                print(f"    - {fp.name}")
        print('每个视频/音频文件必须在独立目录下，且同一批量任务中各目录名不能重复，')
        print('否则翻译中间结果（segments/、.vt_task_id 等）会互相覆盖导致错乱。')
        print('推荐做法：将每集放入独立子目录，目录名和文件名用集号对应，如：')
        print('  短剧/1/1.mp4')
        print('  短剧/2/2.mp4')
        print('  短剧/3/3.mp4')
        print('解决方法：将每个视频/音频拷贝到新的独立目录下再执行。')
        sys.exit(1)


def _validate_unique_parent_dirs(input_paths: list[Path]):
    """校验多个输入文件的父目录名是否唯一。

    服务端用父目录名作为子目录名（_compute_dest_dir），
    如果两个不同路径的输入文件父目录名相同（如 ...\\A\\1.mp3 和 ...\\B\\A\\2.mp3），
    它们的 segments 会写到同一个子目录下，导致结果互相覆盖。

    检测到重名时直接 sys.exit(1) 提示用户。
    """
    if len(input_paths) <= 1:
        return

    name_to_paths: dict[str, list[Path]] = {}
    for p in input_paths:
        parent_name = p.resolve().parent.name
        name_to_paths.setdefault(parent_name, []).append(p)

    duplicates = {name: paths for name, paths in name_to_paths.items() if len(paths) > 1}
    if duplicates:
        _log("[错误] 多个输入文件的目录名重复，服务端子目录会冲突，segments 结果将互相覆盖！")
        for name, paths in duplicates.items():
            print(f"  目录名 \"{name}\":")
            for p in paths:
                print(f"    {p}")
        print('每个视频/音频文件必须在独立目录下，且同一批量任务中各目录名不能重复。')
        print('推荐做法：将每集放入独立子目录，目录名和文件名用集号对应，如：')
        print('  短剧/1/1.mp4')
        print('  短剧/2/2.mp4')
        print('  短剧/3/3.mp4')
        print('请将各视频/音频放入不同名称的目录后再运行。')
        sys.exit(1)


def _compute_video_summary(file_paths: list[Path]) -> str:
    """计算视频名称摘要，用于 dashboard 展示。

    单文件：最后3层父路径，如 Demo\\多语种翻译\\《逐玉》
    多文件：公共父目录的最后3层 + 数量，如 10部测试\\测试\\ (30个视频)
    """
    def _single_summary(p: Path) -> str:
        parts = p.resolve().parent.parts
        return "\\".join(parts[-3:]) if len(parts) >= 3 else "\\".join(parts)

    if len(file_paths) == 1:
        return _single_summary(file_paths[0])

    # 多文件：取公共父目录
    resolved = [p.resolve() for p in file_paths]
    common = Path(os.path.commonpath(resolved))
    # 如果公共路径就是某个文件的父目录（如所有文件在同一目录），再上一层更有辨识度
    if common == resolved[0].parent:
        common = common.parent
    parts = common.parts
    short_dir = "\\".join(parts[-3:]) if len(parts) >= 3 else "\\".join(parts)
    return f"{short_dir} ({len(file_paths)}个视频)"


def _find_matching_srt(audio_path: Path) -> Path | None:
    """查找与音频同名的 SRT 文件。"""
    for suffix in ('.srt', '.SRT'):
        srt_path = audio_path.with_suffix(suffix)
        if srt_path.exists():
            return srt_path
    return None

def _build_remote_args(args) -> list[str]:
    """将客户端参数转换为服务端脚本的命令行参数。

    大批量文件（>20）时，将服务端相对路径写入 _remote_input_list.txt，
    通过 --file-list 传给服务端，避免命令行过长（Windows 32K 限制）。
    """
    remote_args = []
    upload_as_map: dict[str, str] = getattr(args, '_upload_as_map', {})

    # 构建服务端相对路径列表
    server_paths: list[str] = []
    for input_path in args.inputs:
        p = Path(input_path)
        dest_dir = _compute_dest_dir(p)
        # 若提供了 --upload-as 映射，用映射的服务端文件名（保持 stem 一致）
        server_name = upload_as_map.get(str(p), p.name)
        server_paths.append(f"{dest_dir}/{server_name}")

    # 大批量时写文件列表，避免服务端命令行过长
    if len(server_paths) > 20:
        list_file = Path(args.inputs[0]).parent / "_remote_input_list.txt"
        list_file.write_text("\n".join(server_paths), encoding="utf-8")
        remote_args.extend(["--file-list", list_file.name])
    else:
        remote_args.extend(server_paths)

    # 目标语言
    if args.targets:
        remote_args.extend(['--target'] + args.targets)

    # 源语言
    if args.source:
        remote_args.extend(['--source', args.source])

    # 人声分离：默认开启；只在用户显式关闭时透传 --no-separate
    if not args.separate:
        remote_args.append('--no-separate')

    # 额外翻译指南
    if args.extra_translation_guideline:
        # 上传指南文件，传文件名
        guideline_path = Path(args.extra_translation_guideline)
        remote_args.extend(['--extra_translation_guideline', guideline_path.name])

    # 非语言人声 + 唱歌检测：默认开启；只在用户显式关闭时透传 --no- 标志
    if not args.detect_nonverbal_and_singing:
        remote_args.append('--no-detect-nonverbal-and-singing')

    # 残差噪音提取：默认开启；只在用户显式关闭时透传 --no- 标志
    if not args.extract_residual_noise:
        remote_args.append('--no-extract-residual-noise')

    # 降噪
    remote_args.extend(['--denoise', args.denoise])

    # ASR 模式
    remote_args.extend(['--asr-mode', args.asr_mode])

    # TTS 说话人模式（single=克隆参考取上一句续写，multi=简单多人恒本句，默认）
    remote_args.extend(['--tts-speaker-mode', args.tts_speaker_mode])

    # 翻译模型
    if args.translation_models:
        remote_args.extend(['--translation-models', args.translation_models])

    # 审查模型
    if args.review_models:
        remote_args.extend(['--review-models', args.review_models])

    # TTS 感知重试次数
    remote_args.extend(['--tts-aware-max-retries', str(args.tts_aware_max_retries)])

    # TTS 语速偏好（文本闸判定窗中心）
    # None（Auto）透传为 'auto'，服务端按语言对语速特性自动定值
    remote_args.extend(['--tts-speech-rate-preference',
                        'auto' if args.tts_speech_rate_preference is None
                        else str(args.tts_speech_rate_preference)])

    # TTS 时长感知翻译：收集阶段凑满目标（哑火/质量筛选存活候选数，服务端限制 1~10）
    remote_args.extend(['--tts-aware-min-candidate-count', str(args.tts_aware_min_candidate_count)])

    # 最终音频整体响度（服务端在最终混音后对 final.mp3 做整体标准化）
    remote_args.extend(['--final-lufs', str(args.final_lufs)])

    # ASR 候选重选：客户端默认开启，必须显式双形式透传——服务端
    # argparse 默认 False，不传参数等于关闭
    remote_args.append(
        '--asr-reselect' if getattr(args, 'asr_reselect', True) else '--no-asr-reselect'
    )

    # 视觉辅助说话人切分（默认关闭，仅在显式开启时透传）
    if getattr(args, 'enable_visual_diarization', False):
        remote_args.append('--enable-visual-diarization')

    # 编辑重跑模式：透传 --skip-asr（跳过 ASR）+ --edit-rerun（编辑重跑门控，
    # 服务端据此才允许复用定稿 txt 自动重合成）——两参数语义分离，均显式传递
    if getattr(args, 'edit_rerun', False):
        remote_args.append('--skip-asr')
        remote_args.append('--edit-rerun')

    # 仅翻译模式：透传 --stop-after-translation 让服务端跳过 TTS / 合并 / 混音
    if getattr(args, 'stop_after_translation', False):
        remote_args.append('--stop-after-translation')

    # 自由时长模式（00 原则 38，默认关）：仅显式开启时透传
    if getattr(args, 'free_duration', False):
        remote_args.append('--free-duration')

    return remote_args


# 客户端可见文件扩展名（与服务端 client_visibility.py 白名单一致）
# 仅这些扩展名的文件参与孤儿清理，其他文件（.mp4/.wav/隐藏文件等）不受影响
_SYNC_MANAGED_EXTS = frozenset({'.mp3', '.txt', '.srt'})


def _cleanup_stale_sync_files(local_dir: Path, server_names: set[str]) -> int:
    """删除本地存在但服务端已不存在的同步管理文件（.mp3/.txt/.srt）。

    这些文件通常是因为服务端重命名/重新生成后，旧文件残留在客户端。
    典型场景：VAD 裁剪将 132.700.mp3 改名为 132.920.mp3，
    服务端已删除旧文件但客户端仍残留。

    返回删除的文件数。
    """
    if not local_dir.exists():
        return 0
    removed = 0
    for local_file in local_dir.iterdir():
        if local_file.is_dir():
            continue
        # 隐藏文件（.vt_task_id 等）不动
        if local_file.name.startswith('.'):
            continue
        # 仅清理同步管理扩展名
        if local_file.suffix.lower() not in _SYNC_MANAGED_EXTS:
            continue
        if local_file.name not in server_names:
            local_file.unlink()
            removed += 1
    if removed:
        print(f"  清理了 {removed} 个过时文件（服务端已不再有）: {local_dir.name}/")
    return removed


def _compute_file_hash(path: Path, chunk_size: int = 65536) -> str:
    """计算文件的 MD5 哈希值，用于内容对比。"""
    md5 = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            md5.update(chunk)
    return md5.hexdigest()


def _sync_files(client: RemoteScriptClient, task_id: str, local_dir: Path,
                sub_dir: str = "", since: float = 0,
                cleanup_stale: bool = False,
                with_hash: bool = True) -> float:
    """从服务端增量下载文件到本地目录，返回最新的 mtime。

    cleanup_stale=True 时，同步完成后删除本地过时文件
    （服务端已不存在的 .mp3/.txt/.srt，如 VAD 裁剪改名后的旧文件）。
    with_hash=False 时跳过服务端 hash 计算，仅用 size+mtime 判断是否需要下载，
    适用于运行时周期同步等不需要精确内容比对的场景。
    """
    result = client.list_files(task_id, sub_dir=sub_dir, since=since, with_hash=with_hash)
    latest_mtime = since

    # 记录服务端可见条目名，用于清理本地孤儿文件
    server_names: set[str] = set()

    for item in result.get("items", []):
        name = item["name"]
        server_names.add(name)
        mtime = item.get("mtime", 0)
        if mtime > latest_mtime:
            latest_mtime = mtime

        if item["type"] == "dir":
            # 递归同步子目录
            local_sub = local_dir / name
            local_sub.mkdir(parents=True, exist_ok=True)
            sub_latest = _sync_files(
                client, task_id, local_sub,
                sub_dir=f"{sub_dir}/{name}" if sub_dir else name,
                since=since,
                cleanup_stale=cleanup_stale,
                with_hash=with_hash,
            )
            if sub_latest > latest_mtime:
                latest_mtime = sub_latest
        else:
            # 下载文件（size + mtime + hash 三级对比，避免重复下载）
            # 对比优先级：size -> mtime -> hash
            # mtime 检查：服务端重新生成文件后（如 edit-rerun 触发 TTS 重合成），
            # 即使 size 不变也能检测到并重新下载。但 mtime 受客户端/服务端时间差影响，
            # 可能误判 -> hash 兜底：size 相同且 hash 相同则跳过，无论 mtime 如何。
            # with_hash=False 时跳过 hash，仅用 size+mtime：mtime 更新即重新下载。
            local_file = local_dir / name
            remote_path = f"{sub_dir}/{name}" if sub_dir else name
            remote_size = item.get("size", -1)
            remote_mtime = item.get("mtime", 0)
            remote_hash = item.get("hash")
            if local_file.exists() and remote_size >= 0:
                try:
                    local_stat = local_file.stat()
                    if local_stat.st_size == remote_size:
                        if with_hash:
                            # size 匹配，检查 mtime
                            if remote_mtime > 0 and remote_mtime > local_stat.st_mtime:
                                # mtime 提示服务端文件更新，但可能是时间波动 -> hash 兜底
                                if remote_hash:
                                    local_hash = _compute_file_hash(local_file)
                                    if local_hash == remote_hash:
                                        continue  # hash 相同，内容未变，跳过
                                print(f"  [更新] {remote_path} (服务端文件已更新，重新下载)")
                            else:
                                continue  # size 和 mtime 都匹配，跳过
                        else:
                            # 无 hash 模式：仅用 size 判断，mtime 不可靠（时间差）故不参与
                            continue
                except OSError:
                    pass
            try:
                client.download(task_id, remote_path, local_path=local_file)
            except Exception as e:
                if "404" in str(e):
                    # 文件在列表获取后被改名/删除（如 VAD 裁剪改名），下一轮同步会拿到新文件名
                    pass
                else:
                    print(f"  下载失败 {remote_path}: {e}")

    # 清理孤儿文件（仅在最终同步时执行，避免轮询期间临时清空）
    if cleanup_stale:
        _cleanup_stale_sync_files(local_dir, server_names)

    return latest_mtime


def _verify_sync(client: RemoteScriptClient, task_id: str, local_dir: Path,
                 sub_dir: str = "", with_hash: bool = True) -> list[str]:
    """验证本地文件与服务端一致，返回缺失或大小不匹配的文件路径列表。

    与 _sync_files 不同，此函数只检查不下载，用于最终确认所有文件已同步完成。
    with_hash=False 时仅用 size 检查，不做 mtime/hash 校验。
    """
    missing = []
    try:
        result = client.list_files(task_id, sub_dir=sub_dir, since=0, with_hash=with_hash)
    except Exception:
        # 无法连接服务端时，无法验证，返回空列表
        return missing

    for item in result.get("items", []):
        name = item["name"]
        if item["type"] == "dir":
            # 递归验证子目录
            local_sub = local_dir / name
            sub_missing = _verify_sync(
                client, task_id, local_sub,
                sub_dir=f"{sub_dir}/{name}" if sub_dir else name,
                with_hash=with_hash,
            )
            missing.extend(sub_missing)
        else:
            local_file = local_dir / name
            remote_path = f"{sub_dir}/{name}" if sub_dir else name
            remote_size = item.get("size", -1)
            remote_mtime = item.get("mtime", 0)
            remote_hash = item.get("hash")
            if not local_file.exists():
                missing.append(remote_path)
            elif remote_size >= 0:
                try:
                    local_stat = local_file.stat()
                    if local_stat.st_size != remote_size:
                        missing.append(f"{remote_path} (大小不匹配: 本地{local_stat.st_size} vs 服务端{remote_size})")
                    elif with_hash and remote_mtime > 0 and remote_mtime > local_stat.st_mtime:
                        # size 匹配但 mtime 不同，可能是时间波动 -> hash 兜底
                        if remote_hash:
                            local_hash = _compute_file_hash(local_file)
                            if local_hash == remote_hash:
                                continue  # hash 相同，内容未变，不算缺失
                        missing.append(f"{remote_path} (服务端文件已更新: mtime {remote_mtime:.0f} > 本地 {local_stat.st_mtime:.0f})")
                except OSError:
                    missing.append(remote_path)
    return missing


def _find_local_only_files(
    client: RemoteScriptClient, task_id: str,
    local_dir: Path, sub_dir: str = ""
) -> list[str]:
    """检查本地存在但服务端不存在的同步管理文件（.mp3/.txt/.srt）。

    与 _verify_sync 互补：_verify_sync 检查"服务端->本地"方向（服务端有的文件本地是否也有），
    此函数检查"本地->服务端"方向（本地有的文件服务端是否也有）。

    返回多余本地文件的相对路径列表。
    """
    extras = []

    if not local_dir.exists():
        return extras

    try:
        result = client.list_files(task_id, sub_dir=sub_dir, since=0)
    except Exception:
        # 无法连接服务端时跳过此目录的检查
        return extras

    server_file_names: set[str] = set()
    for item in result.get("items", []):
        if item["type"] == "file":
            server_file_names.add(item["name"])

    for local_file in local_dir.iterdir():
        if local_file.name.startswith('.'):
            continue
        if local_file.is_dir():
            child_sub = f"{sub_dir}/{local_file.name}" if sub_dir else local_file.name
            child_extras = _find_local_only_files(
                client, task_id, local_file, sub_dir=child_sub
            )
            extras.extend(child_extras)
        elif local_file.suffix.lower() in _SYNC_MANAGED_EXTS:
            if local_file.name not in server_file_names:
                rel = f"{sub_dir}/{local_file.name}" if sub_dir else local_file.name
                extras.append(f"{rel} (服务端不存在)")

    return extras


# ─── 错误代码解析 ─────────────────────────────────────────

def _parse_error_code(stdout_lines: list[str]) -> tuple[str | None, str | None]:
    """从 stdout 行中解析服务端输出的错误代码。

    服务端输出格式：>>> ERROR: {code} | {message}

    返回 (error_code, error_message)，未找到则返回 (None, None)。
    """
    for line in reversed(stdout_lines):
        line = line.strip()
        if line.startswith(f'{CLIENT_VISIBLE_LOG_PREFIX} ERROR:'):
            rest = line[len(f'{CLIENT_VISIBLE_LOG_PREFIX} ERROR:'):].strip()
            if '|' in rest:
                code, msg = rest.split('|', 1)
                return code.strip(), msg.strip()
            return rest, None
    return None, None


def _parse_warning_codes(stdout_lines: list[str]) -> list[str]:
    """从 stdout 行中解析服务端输出的所有质量警告。

    服务端输出格式：>>> WARN: {code} | {message}

    返回所有警告行列表（去重保序），未找到则返回空列表。
    """
    seen = set()
    warnings = []
    for line in stdout_lines:
        line = line.strip()
        if line.startswith(f'{CLIENT_VISIBLE_LOG_PREFIX} WARN:'):
            if line not in seen:
                seen.add(line)
                warnings.append(line)
    return warnings


# 编辑重跑检测到变更的 dest_dir 集合（供 video_translate.py 决定删除哪些已翻译视频）
edit_rerun_had_changes: set[str] = set()

# 编辑重跑变更明细（dest_dir -> {asr_level, changed_stems, lang_changed_stems,
# mix_only}）：Step 2 成片删除消费 asr_level/lang_changed_stems；口型增量由
# edit_rerun 句级联动就地删除 + Step 4 片段级幂等实现，Step 4 不读本表；
# mix_only 仅诊断输出，无代码消费（结构见 edit_rerun._summarize_change_details）
edit_rerun_change_details: dict[str, dict] = {}

# ─── 主流程 ────────────────────────────────────────────────

# TTS 语速偏好 CLI 校验（argparse type）：'auto'/'none'/空 → None（Auto
# 模式，服务端按语言对语速特性自动定值）；数字 → 校验 [0.5, 2.0]
# （本脚本是独立入口不 import video_translate，与彼处同款小函数各自持有）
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
    p = argparse.ArgumentParser(description='音频翻译客户端：上传音频到服务端远程执行翻译，增量下载结果。')
    p.add_argument('inputs', nargs='+', help='本地音频文件路径列表 (mp3)。')
    p.add_argument('--target', '-t', dest='targets', nargs='+', default=['en'], choices=ALL_TTS_LANGUAGE_CODES, help='要翻译输出的目标语言代码，默认：en（English）')
    p.add_argument('--source', '-s', required=True, choices=ALL_ASR_LANGUAGE_CODES, help='输入音频的源语言代码（必填，例如 en, zh）。源语言路由 ASR 引擎与识别模式，缺失即报错，不设默认值')
    p.add_argument('--separate', action=argparse.BooleanOptionalAction, default=True,
                   help='是否运行人声分离以去除背景音。默认开启；传 --no-separate 关闭，跳过分离直接使用原始音频。')
    p.add_argument('--detect-nonverbal-and-singing', action=argparse.BooleanOptionalAction, default=True,
                   help='检测「非语言人声」（笑/咳/喷嚏/掌声/叹息）与「唱歌」段，从 vocals 分流到背景音轨道以保留在最终输出中。'
                        '这些虽是人声但无需翻译，适用于短剧、电影等场景。默认开启；'
                        '传 --no-detect-nonverbal-and-singing 关闭。')
    p.add_argument('--denoise', choices=['none', 'normal', 'aggressive'], default='aggressive', help='降噪类型（需要人声分离）。none=不降噪，normal=标准降噪，aggressive=激进降噪。默认：aggressive')
    p.add_argument('--extract-residual-noise', action=argparse.BooleanOptionalAction, default=True,
                   help='提取 ASR 未识别区间的背景噪音片段（写字、摩擦、开门等），在最终混音时叠加到背景音轨道。'
                        '需要启用人声分离。默认开启；传 --no-extract-residual-noise 关闭。')
    
    p.add_argument('--asr-mode', choices=['basic', 'precise'], default='precise', help='ASR 说话人切分模式: basic=ASR 自带说话人切分, precise=二次精细说话人切分（默认）')
    p.add_argument('--tts-speaker-mode', choices=['single', 'multi'], default='multi', help='TTS 说话人模式: single=单人（TTS 克隆参考取上一句续写，00 原则 46）；multi=简单多人（两人对话不重叠，克隆参考恒用本句，默认）')
    p.add_argument('--enable-visual-diarization', dest='enable_visual_diarization', action='store_true', default=False, help=argparse.SUPPRESS)
    
    p.add_argument('--translation-models', default='', help='用于翻译的逗号分隔模型列表。空值使用服务端默认值。')
    p.add_argument('--review-models', default='', help='用于翻译质量审查的逗号分隔模型列表。空值使用服务端默认值。')
    p.add_argument('--extra-translation-guideline', help='包含额外翻译指南（e.g.定制化场景要求）的文本文件路径（可选参数）')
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
    p.add_argument('--free-duration', action='store_true', default=False,
                   help='自由时长模式（纯人声场景专用）：不卡时长、译文语义优先、'
                        '成品为纯人声（不混背景音乐/音效）、总时长随内容自然漂移。'
                        '适合讲座/访谈/播客谈话；有背景音乐/音效需求的内容不适用。默认关闭。')
    p.add_argument('--stop-after-translation', action='store_true',
                   help='翻译完成后停止流水线，跳过 TTS / 音频合并 / 最终混音。'
                        '翻译完成后始终生成 full_translation.srt 字幕文件（无论是否启用此参数）。'
                        '核心用途：翻译文本后人工介入检查，核查字幕内容和翻译指南，确认无误后再继续后续流程。')
    p.add_argument('--no-archive', action='store_true',
                   help='不自动归档任务到 US3。由调用方（如 video_translate.py）在后续步骤完成后手动归档。'
                        '独立使用 audio_translate.py 时无需指定此参数，默认在同步校验完成后归档。')

    # 连接目标：--local 直连本机服务端（调试用）；默认走云端调度器自动分配
    p.add_argument('--local', action='store_true',
                   help='连接本机服务端 http://localhost:8000（调试用）；'
                        '不指定则走云端调度器自动分配空闲节点')
    # 内部参数：仅供 video_translate.py 传入已解析好的服务端 URL（多视频/视觉
    # diarization 模式下与主入口共用同一个已分配节点）；不在 --help 中展示。
    # 命名避开 --server 前缀：allow_abbrev 会把老用户的 --server 静默前缀
    # 匹配成直连、绕过调度器；现在敲 --server 直接报 unrecognized arguments
    p.add_argument('--pipeline-server-url', default=None, help=argparse.SUPPRESS)
    p.add_argument('--new-task', action='store_true', help='忽略本地保存的 task_id，强制创建新任务。')
    p.add_argument('--edit-rerun', action='store_true',
                   help='编辑重跑模式：检测本地编辑（改ASR/改翻译/替换合成音频/删语种/删mp3/删txt），'
                        '上传修改的文件并删除服务端对应的下游产物，服务端跳过ASR直接从翻译开始。'
                        '要求服务端已有该任务的运行记录。')
    # 内部参数：仅供 video_translate.py 传入，指定本地路径到服务端文件名的映射（JSON）。
    # 用于视觉 diarization 模式：本地压缩为 _upload_480p.mp4，但上传时用原文件名，保持 stem 一致。
    p.add_argument('--upload-as', default=None, help=argparse.SUPPRESS)
    # 内部参数：仅供 batch_video_translate.py 传入，指定 .vt_task_id 的统一存放目录。
    # 批量模式下，task_id 只写一个文件到该目录，而非每个视频目录各一份。
    p.add_argument('--task-id-dir', default=None, help=argparse.SUPPRESS)
    # 内部参数：仅供客户端 video_translate.py 透传给服务端；不在 --help 中展示，
    # 终端用户不应通过 audio_translate 的命令行使用此开关（它要求输入是视频，与音频翻译入口职责冲突）。
    args = p.parse_args()

    pipeline_start = time.perf_counter()
    step_start = time.perf_counter()

    # 解析 --upload-as 映射：本地路径 -> 服务端文件名
    # 用于视觉 diarization 模式：本地压缩为 _upload_480p.mp4，上传时用原文件名保持 stem 一致
    upload_as_map: dict[str, str] = {}
    if args.upload_as:
        import json
        upload_as_map = json.loads(args.upload_as)
    args._upload_as_map = upload_as_map

    # 解析 --task-id-dir：批量模式下 .vt_task_id 的统一存放目录
    task_id_dir = Path(args.task_id_dir) if args.task_id_dir else None

    # 解析服务端地址：--pipeline-server-url 为 video_translate 内部管道传入的
    # 已解析 URL（直连）；否则 --local 直连本机（调试用），默认走云端调度器自动分配
    try:
        if args.pipeline_server_url:
            server_url = normalize_server_url(args.pipeline_server_url)
        else:
            server_url = resolve_server(local=args.local)
    except (ConnectionError, RuntimeError) as e:
        _log(f"[错误] {e}")
        sys.exit(1)
    client = RemoteScriptClient(server_url)

    # ── 预检：验证服务端可达 ──────────────────────────────────
    try:
        client.check_server()
    except ConnectionError as e:
        _log(f"[错误] {e}")
        sys.exit(1)

    first_input = Path(args.inputs[0])

    # ── 0. 检查本地是否有保存的 task_id ──────────────────────
    # 有则直接复用老 task_id 重新执行脚本，服务端工作目录不变，缓存文件可用
    # 无则上传文件 + 创建新任务
    # 多视频时，所有视频目录的 .vt_task_id 必须一致，否则报错
    input_paths = [Path(p) for p in args.inputs]

    # 校验多个输入文件各自在独立目录中（同一目录下不能有多个输入文件）
    _validate_independent_dirs(input_paths)

    # 校验多输入时父目录名不重复（否则服务端子目录冲突）
    _validate_unique_parent_dirs(input_paths)

    task_id = None
    if not args.new_task:
        task_id = _validate_task_ids(input_paths, task_id_dir=task_id_dir)
        if task_id:
            if client.task_exists(task_id):
                _log(f"发现已保存的 task_id={task_id}，复用该任务继续跑...")
                # 校验输入文件与历史任务是否一致（防止换视频导致中间结果覆盖）
                _validate_input_files_match(client, task_id, input_paths, upload_as_map)
            else:
                # 本地不存在，尝试从 US3 归档恢复
                _log(f"本地未找到任务 task_id={task_id}，正在从 US3 归档恢复...")
                restore_result = client.restore_task(task_id)
                if restore_result is not None:
                    status = restore_result.get("status", "unknown")
                    if status == "already_local":
                        print(f"  US3 无归档数据，任务目录已存在于本地，直接复用")
                    elif status == "restored":
                        downloaded = restore_result.get("downloaded", 0)
                        skipped = restore_result.get("skipped", 0)
                        failed = restore_result.get("failed", 0)
                        _log(f"US3 归档恢复完成：下载 {downloaded} 个文件，跳过 {skipped} 个已存在文件")
                        if failed > 0:
                            print(f"  [警告] 有 {failed} 个文件下载失败，断点续跑可能不完整")
                    else:
                        print(f"  US3 归档恢复结果：{status}")

                    # 恢复后验证任务目录确实可用
                    if not client.task_exists(task_id):
                        _log(f"[错误] US3 恢复后任务目录仍不存在，无法继续")
                        sys.exit(1)
                    _log(f"复用该任务继续跑...")
                    _validate_input_files_match(client, task_id, input_paths, upload_as_map)
                else:
                    _exit_task_not_found(task_id, input_paths)

    # ── 1. 上传音频文件 ──────────────────────────────────────
    # 老 task_id 时先查询服务端已有文件，size 一致则跳过上传
    existing_remote_files: dict[str, int] = {}  # {相对路径: size}
    if task_id:
        # 查询根目录文件（翻译指南等放根目录）
        try:
            result = client.list_files(task_id, sub_dir="", since=0)
            for item in result.get("items", []):
                if item["type"] == "file":
                    size = item.get("size", -1)
                    if size >= 0:
                        existing_remote_files[item["name"]] = size
        except Exception:
            pass
        # 查询各子目录中的文件
        for input_path in args.inputs:
            dest_dir = _compute_dest_dir(Path(input_path))
            try:
                result = client.list_files(task_id, sub_dir=dest_dir, since=0)
                for item in result.get("items", []):
                    if item["type"] == "file":
                        key = f"{dest_dir}/{item['name']}"
                        size = item.get("size", -1)
                        if size >= 0:
                            existing_remote_files[key] = size
            except Exception:
                pass  # 子目录不存在时不阻断，走全量上传

    # 上传进度跟踪
    upload_count = 0
    skip_count = 0
    upload_bytes = 0
    last_progress_time = time.time()
    _PROGRESS_INTERVAL = 10.0  # 秒

    def _check_upload_progress():
        """每 10 秒打印一次上传进度，避免大量文件时刷屏。"""
        nonlocal last_progress_time
        now = time.time()
        if now - last_progress_time >= _PROGRESS_INTERVAL:
            total = upload_count + skip_count
            print(f"  [上传进度] 已处理 {total} 个文件 (上传 {upload_count}, 跳过 {skip_count}), "
                  f"已上传 {upload_bytes / (1024 * 1024):.0f}MB")
            last_progress_time = now

    for input_path in args.inputs:
        path = Path(input_path)
        dest_dir = _compute_dest_dir(path)
        # 若提供了 --upload-as 映射，用映射的服务端文件名（保持 stem 一致）
        server_name = upload_as_map.get(str(path), path.name)
        dest_path = f"{dest_dir}/{server_name}"

        if args.edit_rerun:
            # 编辑重跑模式：跳过音视频文件上传，仅验证服务端文件存在
            if dest_path not in existing_remote_files:
                _log(f"[错误] 编辑重跑模式：服务端缺少文件 {dest_path}，"
                     f"请先完成首次翻译后再使用 --edit-rerun。")
                sys.exit(1)
            skip_count += 1
            continue

        if not path.exists():
            _log(f"文件不存在: {path}")
            sys.exit(1)

        local_size = path.stat().st_size
        remote_size = existing_remote_files.get(dest_path)
        if remote_size is not None and remote_size == local_size:
            skip_count += 1
            _check_upload_progress()
            continue

        file_size_mb = local_size / (1024 * 1024)
        print(f"上传: {dest_path} ({file_size_mb:.1f} MB)...")
        result = client.upload(path, task_id=task_id, dest_path=dest_path)
        task_id = result["task_id"]
        upload_count += 1
        upload_bytes += local_size
        _check_upload_progress()

    if args.edit_rerun:
        _log(f"编辑重跑模式：跳过 {len(args.inputs)} 个音视频文件上传（服务端文件已存在）")

    # 持久化 task_id（保存到所有输入文件所在目录，或批量模式的统一目录）
    _save_task_id_all(input_paths, task_id, task_id_dir=task_id_dir)

    # ── 2. 自动发现并上传同名 SRT 和翻译指南 ──────────────
    for input_path in args.inputs:
        path = Path(input_path)
        # 若有 --upload-as 映射（压缩视频用原文件名上传），用原文件名查找 SRT
        server_name = upload_as_map.get(str(path), path.name)
        srt_lookup_path = path.with_name(server_name)
        srt_path = _find_matching_srt(srt_lookup_path)
        if srt_path:
            dest_dir = _compute_dest_dir(Path(input_path))
            srt_dest = f"{dest_dir}/{srt_path.name}"
            local_size = srt_path.stat().st_size
            remote_size = existing_remote_files.get(srt_dest)
            if remote_size is not None and remote_size == local_size:
                skip_count += 1
                _check_upload_progress()
            else:
                print(f"上传辅助文件: {srt_dest}...")
                client.upload(srt_path, task_id=task_id, dest_path=srt_dest)
                upload_count += 1
                upload_bytes += local_size
                _check_upload_progress()

    if args.extra_translation_guideline:
        guideline_path = Path(args.extra_translation_guideline)
        if guideline_path.exists():
            local_size = guideline_path.stat().st_size
            remote_size = existing_remote_files.get(guideline_path.name)
            if remote_size is not None and remote_size == local_size:
                skip_count += 1
                _check_upload_progress()
            else:
                print(f"上传翻译指南: {guideline_path.name}...")
                client.upload(guideline_path, task_id=task_id)
                upload_count += 1
                upload_bytes += local_size
                _check_upload_progress()

    # 上传统计
    _log(f"上传完成: {upload_count} 个文件已上传, {skip_count} 个已跳过, "
         f"总计 {upload_bytes / (1024 * 1024):.0f}MB, 耗时 {_format_duration(time.perf_counter() - step_start)}")
    step_start = time.perf_counter()

    # ── 2b. 上传后校验 ─────────────────────────────────────
    # 逐子目录查询服务端文件列表，确认所有音频 + SRT 都已到位。
    # 注意：跳过 .mp4 文件——服务端 list_files 不返回 .mp4（client_visibility 白名单不含），
    # 因为压缩视频仅供服务端人脸检测，不应被客户端下载覆盖高清原版。
    _log("校验服务端文件...")
    expected_files: dict[str, set[str]] = {}  # {dest_dir: {filename, ...}}
    for input_path in args.inputs:
        path = Path(input_path)
        dest_dir = _compute_dest_dir(path)
        server_name = upload_as_map.get(str(path), path.name)
        if not server_name.lower().endswith('.mp4'):
            expected_files.setdefault(dest_dir, set()).add(server_name)
        else:
            expected_files.setdefault(dest_dir, set())  # 确保目录在校验范围内
        # SRT
        srt_lookup_path = path.with_name(server_name)
        srt_path = _find_matching_srt(srt_lookup_path)
        if srt_path:
            expected_files[dest_dir].add(srt_path.name)

    missing_files: list[str] = []
    for dest_dir, filenames in expected_files.items():
        try:
            result = client.list_files(task_id, sub_dir=dest_dir, since=0)
            server_names = {item["name"] for item in result.get("items", [])
                           if item["type"] == "file"}
        except Exception:
            continue  # 子目录不存在，跳过校验
        for fname in filenames:
            if fname not in server_names:
                missing_files.append(f"{dest_dir}/{fname}")

    if missing_files:
        print(f"[警告] 以下 {len(missing_files)} 个文件未在服务端找到（可能是上传延迟）：")
        for f in missing_files[:20]:
            print(f"  - {f}")
        if len(missing_files) > 20:
            print(f"  ... 还有 {len(missing_files) - 20} 个")
    else:
        _log("服务端文件校验通过。")

    # ── 2b. 编辑重跑预处理 ─────────────────────────────────
    # 注意：编辑重跑模式下，客户端是标准（客户端 -> 服务端），不能预同步。
    # 如果预同步，用户故意删除的文件会被服务端补回来，导致编辑重跑失效。
    # 安全机制由 edit_rerun.py 中的大批量删除安全检查（50% 阈值确认）保障。
    # 为每个输入文件计算本地目录和对应的子目录名
    input_sync_info = []
    for input_path in args.inputs:
        p = Path(input_path)
        input_sync_info.append((p.parent, _compute_dest_dir(p)))

    if args.edit_rerun:
        global edit_rerun_had_changes, edit_rerun_change_details
        edit_rerun_had_changes, edit_rerun_change_details = preprocess_edit_rerun(
            client=client,
            task_id=task_id,
            input_paths=input_paths,
            target_languages=args.targets,
            compute_dest_dir=_compute_dest_dir,
        )

    # 编辑重跑模式：仅同步有变更的输入目录，跳过未变更的
    # （服务端不会修改未变更输入的文件，无需在周期同步和最终同步中重复扫描）
    if args.edit_rerun:
        sync_info_final = [(local_dir, dest_dir) for local_dir, dest_dir in input_sync_info
                           if dest_dir in edit_rerun_had_changes]
        skipped_count = len(input_sync_info) - len(sync_info_final)
        if skipped_count > 0:
            _log(f"编辑重跑模式：跳过 {skipped_count} 个未变更输入的同步检查")
    else:
        sync_info_final = input_sync_info

    _log(f"校验 + 预处理完成，耗时 {_format_duration(time.perf_counter() - step_start)}")
    step_start = time.perf_counter()

    # ── 3. 远程执行 ─────────────────────────────────────────
    remote_args = _build_remote_args(args)

    # 如果 _build_remote_args 生成了文件列表（大批量时），上传到服务端 task 根目录
    # 上传成功后本地不再需要，立即清理（避免失败路径遗留临时文件）
    if "--file-list" in remote_args:
        list_file = Path(args.inputs[0]).parent / "_remote_input_list.txt"
        if list_file.exists():
            _log(f"上传文件列表: {list_file.name}...")
            client.upload(list_file, task_id=task_id, dest_path=list_file.name)
            try:
                list_file.unlink()
            except OSError:
                pass

    video_summary = _compute_video_summary([Path(p) for p in args.inputs])
    _log(f"启动远程翻译 (client_mode)...")
    try:
        client.run('audio_translate.py', remote_args, task_id=task_id,
                   client_mode=True, video_summary=video_summary)
    except Exception as e:
        # 服务端可能因为一对一约束拒绝（409），此时给出提示
        if "409" in str(e) or "并发上限" in str(e):
            _log(f"[错误] 服务端已有任务运行中，请等待或通过 Web UI 取消。")
            print(f"  task_id={task_id} 已保存，稍后可重跑此命令恢复。")
            sys.exit(1)
        raise

    # ── 4. 轮询 + 全量扫描下载 ──────────────────────────────
    last_sync_check = 0.0  # 同步频率控制：wall clock
    last_line = 0
    last_stdout_lines: list[str] = []  # 捕获 stdout 行，用于错误代码解析
    heartbeat = _SilentHeartbeat(task_id)  # 长阶段静默心跳（展示层）

    # 流水线阶段计时跟踪
    _stage_state = {'name': None, 'start': None, 'timings': []}
    _STAGE_EXCLUDE_KW = ('取消', '跳过', 'ERROR', 'WARN', '编辑重跑', '任务已')

    def _check_stage_marker(line: str):
        """检测服务端 >>> 阶段标记，记录上一阶段耗时。"""
        if not line.startswith(f'{CLIENT_VISIBLE_LOG_PREFIX} '):
            return
        content = line[4:].strip()
        if any(kw in content for kw in _STAGE_EXCLUDE_KW):
            return
        now = time.perf_counter()
        if _stage_state['start'] is not None and _stage_state['name'] is not None:
            dur = now - _stage_state['start']
            _stage_state['timings'].append((_stage_state['name'], dur))
            _log(f"  {_stage_state['name']} 完成，耗时 {_format_duration(dur)}")
        _stage_state['name'] = content
        _stage_state['start'] = now

    def _log_stage_summary():
        """记录最后阶段耗时并打印汇总。"""
        if _stage_state['start'] is not None and _stage_state['name'] is not None:
            dur = time.perf_counter() - _stage_state['start']
            _stage_state['timings'].append((_stage_state['name'], dur))
            _log(f"  {_stage_state['name']} 完成，耗时 {_format_duration(dur)}")
            _stage_state['start'] = None
            _stage_state['name'] = None
        if _stage_state['timings']:
            _log("--- 远程流水线阶段耗时 ---")
            for name, dur in _stage_state['timings']:
                _log(f"  {name}: {_format_duration(dur)}")

    def on_progress(status_info):
        nonlocal last_sync_check, last_line

        # 打印增量日志
        stdout = status_info.get("stdout", "")
        if stdout:
            print(stdout, end='', flush=True)
            last_stdout_lines.extend(stdout.splitlines())
            for line in stdout.splitlines():
                _check_stage_marker(line)
            heartbeat.feed(stdout)
        last_line = status_info.get("total_lines", last_line)
        # 静默心跳：服务端连续无新输出时的展示层提示。纯本地打印，不参与
        # wait() 的活跃度看门狗（后者只认服务端 raw_total_lines 增长）。
        hb_line = heartbeat.heartbeat_line()
        if hb_line:
            print("\n" + hb_line, flush=True)

        # 每 3 秒全量扫描下载：确保之前下载失败的文件被重试
        # 运行时不需要 hash 精度，跳过服务端 hash 计算以减少开销
        now = time.time()
        if now - last_sync_check >= 3.0:
            try:
                for local_dir, dest_dir in sync_info_final:
                    _sync_files(
                        client, task_id, local_dir,
                        sub_dir=dest_dir, since=0,
                        with_hash=False,
                    )
            except Exception:
                pass
            last_sync_check = now

    try:
        client.wait(task_id, poll_interval=2.0, on_progress=on_progress)
    except KeyboardInterrupt:
        _log_stage_summary()
        # 捕获 Ctrl+C：通知服务端取消任务，然后退出
        _log(f"中断信号收到，正在取消服务端任务 {task_id}...")
        try:
            result = client.cancel(task_id)
            status = result.get('status', 'unknown')
            _log(f"任务已取消: {status}")
            # 容器重启在服务端进程内完成（按需重启当前正在使用的 GPU 容器）
        except Exception as e:
            print(f"取消任务失败: {e}")
        print(f"task_id={task_id} 已保存，重跑可恢复。")
        sys.exit(130)
    except RuntimeError as e:
        _log_stage_summary()
        # 安全网：最后一次轮询可能遗漏最后的 stdout（如 >>> ERROR 行），
        # 再拉取一次确保获取完整输出用于错误代码解析
        try:
            final_info = client.status(task_id, since_line=last_line)
            final_stdout = final_info.get("stdout", "")
            if final_stdout:
                print(final_stdout, end='', flush=True)
                last_stdout_lines.extend(final_stdout.splitlines())
        except Exception:
            pass
        # 尝试从已捕获的 stdout 中解析服务端输出的错误代码
        error_code, error_msg = _parse_error_code(last_stdout_lines)
        if error_code:
            if error_code == 'E_CANCEL':
                _log(f"任务已取消 (E_CANCEL)")
                print(f"task_id={task_id} 已保存，重跑可恢复。")
                sys.exit(1)
            else:
                _log(f"[错误] {error_code}: {error_msg or '流水线执行失败'}")
                print(f"错误代码说明请参考: 错误代码说明.md")
                print(f"task_id={task_id} 已保存，重跑可恢复。")
                sys.exit(1)
        else:
            _log(f"任务失败: {e}")
            print(f"task_id={task_id} 已保存，重跑可恢复。")
            sys.exit(1)
    except TimeoutError as e:
        _log(f"任务超时: {e}")
        # 查询服务端任务当前状态，帮助用户判断是否仍在运行
        try:
            info = client.status(task_id)
            srv_status = info.get("status", "unknown")
            total_lines = info.get("total_lines", 0)
            if srv_status == "running":
                print(f"  服务端任务仍在运行 (已输出 {total_lines} 行)，可重新运行此命令恢复监听。")
                print(f"  task_id={task_id} 已保存。")
            else:
                print(f"  服务端任务状态: {srv_status}")
        except Exception:
            print(f"  无法查询服务端状态，task_id={task_id} 已保存，可重新运行此命令恢复。")
        sys.exit(1)

    _log(f"远程执行完成，耗时 {_format_duration(time.perf_counter() - step_start)}")
    _log_stage_summary()

    # 检查并显示质量警告
    warnings = _parse_warning_codes(last_stdout_lines)
    if warnings:
        _log(f"[警告] 共 {len(warnings)} 条质量警告（详见错误代码说明.md）：")
        for w in warnings:
            print(f"  {w}")

    step_start = time.perf_counter()

    # ── 5. 最终全量同步（带验证和重试） ─────────────────────
    MAX_SYNC_ROUNDS = 3
    all_missing = []
    for round_num in range(1, MAX_SYNC_ROUNDS + 1):
        # 全量扫描下载（首轮启用孤儿文件清理：删除服务端已改名/删除但本地仍残留的文件）
        # 最终同步需要 hash 精度：combined.mp3/final.mp3 等文件重新合成后 size 可能不变但内容已变
        for local_dir, dest_dir in sync_info_final:
            _sync_files(client, task_id, local_dir, sub_dir=dest_dir, since=0,
                        cleanup_stale=(round_num == 1))

        # 验证：检查服务端所有可见文件是否已同步到本地（使用 hash 精确校验）
        all_missing = []
        for local_dir, dest_dir in sync_info_final:
            missing = _verify_sync(client, task_id, local_dir, sub_dir=dest_dir)
            all_missing.extend(missing)

        if not all_missing:
            break

        if round_num < MAX_SYNC_ROUNDS:
            print(f"  仍有 {len(all_missing)} 个文件未同步完成，2秒后重试 (第{round_num+1}/{MAX_SYNC_ROUNDS}轮)...")
            time.sleep(2)

    if all_missing:
        _log(f"[错误] 以下 {len(all_missing)} 个文件未能同步到本地：")
        for f in all_missing[:20]:
            print(f"  - {f}")
        if len(all_missing) > 20:
            print(f"  ...等共 {len(all_missing)} 个")
        print("文件同步不完整，无法进行后续视频合成。请重跑以恢复同步。")
        print(f"task_id={task_id} 已保存。")
        sys.exit(1)

    # ── 6. 最终清理 + 双向校验 ──────────────────────────────
    # 经过 3 轮同步重试后，再执行一次孤儿文件清理（删除本地有但服务端没有的过时文件），
    # 然后验证本地与服务端文件一一对应。
    # _verify_sync 已确保"服务端有的文件本地也有"，
    # 此步骤先删除"本地有但服务端没有"的残留文件，再做最终确认。
    for local_dir, dest_dir in sync_info_final:
        _sync_files(client, task_id, local_dir, sub_dir=dest_dir, since=0,
                    cleanup_stale=True, with_hash=False)

    # 验证：清理后确认本地与服务端文件一一对应
    extra_local = []
    for local_dir, dest_dir in sync_info_final:
        extras = _find_local_only_files(client, task_id, local_dir, sub_dir=dest_dir)
        extra_local.extend(extras)

    if extra_local:
        _log(f"[错误] 清理后仍有 {len(extra_local)} 个本地文件在服务端不存在：")
        for f in extra_local[:20]:
            print(f"  - {f}")
        if len(extra_local) > 20:
            print(f"  ...等共 {len(extra_local)} 个")
        print("客户端与服务端文件不一致，请重跑以恢复同步。")
        print(f"task_id={task_id} 已保存。")
        sys.exit(1)

    _log(f"所有文件同步完成，客户端与服务端文件一一对应。")
    _log(f"文件同步完成，耗时 {_format_duration(time.perf_counter() - step_start)}")



    step_start = time.perf_counter()

    # ── 7. 归档任务到 US3（可选）──────────────────────────
    # 客户端已下载并校验完所有文件后，通知服务端上传到 US3 并删除本地文件
    # --no-archive 时跳过（由调用方如 video_translate.py 在后续步骤后手动归档）
    if not args.no_archive:
        _log(f"--- Step 7: 归档任务到 US3 ---")
        _log(f"正在归档历史任务 (task_id={task_id})...")
        try:
            archive_result = client.archive_task(task_id)
            archive_status = archive_result.get("status", "unknown")
            if archive_status == "archived":
                uploaded = archive_result.get("uploaded", 0)
                skipped = archive_result.get("skipped", 0)
                _log(f"归档完成：上传 {uploaded} 个文件，跳过 {skipped} 个已存在文件。")
                print(f"服务端本地文件已清理。")
            elif archive_status == "failed":
                error_msg = archive_result.get("error", "未知错误")
                print(f"[警告] 归档失败：{error_msg}")
                print(f"服务端本地文件已保留，后续可手动重试归档。")
            else:
                print(f"归档结果：{archive_status}")
        except Exception as e:
            print(f"[警告] 归档请求失败：{e}")
            print(f"服务端本地文件已保留，不影响已下载的翻译结果。")

    if not args.no_archive:
        _log(f"归档完成，耗时 {_format_duration(time.perf_counter() - step_start)}")
    _log(f"任务总耗时: {_format_duration(time.perf_counter() - pipeline_start)}")


if __name__ == '__main__':
    main()
