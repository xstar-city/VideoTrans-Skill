"""编辑重跑模式：检测本地对 segments/ 的编辑并同步到服务端。

启动后，客户端逐一对比本地与服务端的文件内容/存在性，检测以下编辑后自动处理：

术语：
  - ASR 文本：segments/ASR/{stem}.txt（原声音频的语音识别结果）
    格式：第一行=ASR 文本，第二行=音频时长秒数（三位小数）
  - ASR 字幕：segments/ASR/full_text.srt（SRT 格式的全文识别字幕，含时间戳）
    编辑后返修只覆盖文本（保留原始时长/断句），SRT 优先于 txt 独立修改
  - 翻译文本：segments/{lang}/{stem}.txt（ASR 文本翻译到目标语言后的文本）
  - 原声音频 mp3：segments/{stem}.mp3（按句切分的原始音频片段，本场景不涉及编辑）
  - 合成音频 mp3：segments/{lang}/{stem}.mp3（基于翻译文本 TTS 合成的目标语言音频）
  - 翻译候选 md：segments/{lang}/{stem}.md（翻译过程中保存的候选/调试信息）

| 场景            | 操作方式                              | 客户端检测                          | 自动执行                                                              |
| --------------- | ------------------------------------ | ----------------------------------- | -------------------------------------------------------------------- |
| 改 ASR 字幕     | 编辑 segments/ASR/full_text.srt       | 下载服务端 SRT 对比，内容不一致       | 解析 SRT 只将文本写回对应 txt（保留原始时长，不修改断句）并上传；删除所有语言目录下同 stem 的翻译文本+合成音频 mp3+翻译候选 md+候选目录；忽略 txt 的独立修改 |
| 改 ASR 文本     | 编辑 segments/ASR/{stem}.txt          | 下载服务端 ASR 文本逐字对比，内容不一致 | 上传新 ASR 文本；删除所有语言目录下同 stem 的 翻译文本 + 合成音频 mp3 + 翻译候选 md + 候选目录 |
|                  |                                      |                                     | 若时长行（第二行）也变更：额外删除 segments/{stem}.mp3 + 各语言目录下 {stem}.mp3 + md + 候选目录，服务端重新切分 |
| 新增 ASR 文本   | 在 segments/ASR/ 下新建 {stem}.txt    | 客户端有但服务端没有                 | 校验两行格式 + 时长 > 0.3s -> 上传 txt；服务端自动从人声音频切分 mp3   |
| 改翻译文本      | 编辑 segments/{lang}/{stem}.txt       | 下载服务端翻译文本逐字对比，内容不一致   | 上传新翻译文本；删除该语言目录下同 stem 的 合成音频 mp3 + 翻译候选 md + 候选目录  |
| 替换合成音频    | 用候选/外部音频替换 segments/{lang}/{stem}.mp3 | 对比本地与服务端文件大小，大小不一致 | 上传新 MP3；删除 combined.mp3 + final.mp3 触发重新合成                    |
| 删语种         | 删除本地语言目录（如 English/）         | 本地目录不存在                       | 删除服务端对应语言目录                                                  |
| 删某句合成音频  | 删除 segments/{lang}/{stem}.mp3       | 本地合成音频 mp3 缺失                | 删除服务端对应合成音频 mp3 + 翻译候选 md + 候选目录                      |
| 删某句翻译文本  | 删除 segments/{lang}/{stem}.txt       | 本地翻译文本缺失                     | 删除服务端对应翻译文本 + 合成音频 mp3 + 翻译候选 md + 候选目录              |
| 删ASR句子      | 删除 segments/ASR/{stem}.txt 或 segments/{stem}.mp3 | 本地 ASR txt 或原声音频 mp3 缺失 | 删除服务端 ASR txt + 原声音频 mp3 + 所有语言目录下翻译文本 + 合成音频 mp3 + 翻译候选 md + 候选目录 |
| 改翻译字幕    | 编辑 segments/{lang}/full_translation.srt | 下载服务端 SRT 对比，内容不一致       | 上传 SRT；解析 SRT 将文本写回对应 txt 并上传；删除对应 TTS 产物 + combined/final；忽略 txt 的独立修改 |
| 改翻译指南    | 编辑 segments/{lang}/translation_guidelines.txt | 下载服务端指南对比，内容不一致    | 上传新指南；删除该语言目录下所有翻译 txt + TTS 产物 + combined/final，强制重新翻译 |
| 删非语音片段   | 删除 segments/non_speech_vocal_events/{clip}.mp3 | 本地片段缺失               | 删除服务端对应片段 + 删除所有语言 final.mp3 触发重新混音                  |
| 删残差噪音片段 | 删除 segments/asr_residual_noise/{clip}.mp3 | 本地片段缺失               | 删除服务端对应片段 + 删除所有语言 final.mp3 触发重新混音                  |
| 句级变更联动口型 | 任何句级变更场景（改ASR文本/字幕、删ASR句、改译文/翻译字幕、替换合成音频、删句文本/音频、改翻译指南） | （随各场景自动执行） | 除既有删除外，同步删除该句所在 span 的口型片段：按 segments/lipsync/lipsync-plan.json 的 spans[].stems 定位 span → 删 segments/lipsync/{视频名}_span{NN}_hd.mp4 与各语言 segments/<语言>/lipsync/*_span{NN}.mp4（含同名 .report.md）；plan 不存在或该句不在任何 span → 跳过不报错（删ASR句/新增ASR/时长变更使句窗结构变更时，plan 由口型阶段按存档指纹自动判陈旧重分析，全部切片/片段作废）；本行删除仅本地，服务端口型副本靠生成后瘦身与归档清理。口型成片已存在时编辑重跑自动续开口型阶段精准刷新（容器幂等复用；2026-12-12 长久机制裁决） |

处理完成后，服务端跳过整个 ASR 流程（人声分离、语音识别、残差噪音提取），直接从翻译步骤开始，
仅重跑受影响的部分。

新增/修改 ASR 文本时，服务端会在翻译前执行「音频修复」步骤：
扫描 ASR txt 对应的 mp3，缺失则从人声音频切分（含响度兜底），并更新 final-asr-result.json。
时长变更的检测和旧 mp3 删除由客户端负责（对比本地与服务端 txt 的第二行时长，
服务端旧 txt 可能没有第二行，此时只要客户端有时长行就视为变更）。

每次返修会话结束后，变更详情（含文本前后内容）追加到 segments/edit_rerun_log.jsonl，
由服务端分配序号和时间戳。
"""

from __future__ import annotations

from datetime import datetime
from collections import Counter

import difflib
import hashlib
import re
import shutil
import sys
import time
from pathlib import Path

import requests

from Common.config import (
    SEGMENTS_DIRNAME,
    ASR_DIRNAME,
    ASR_FULL_TEXT_FILENAME,
    ASR_SENTENCE_RECONCILE_FILENAME,
    SECONDARY_DIARIZATION_CALIBRATE_LOG_FILENAME,
    COMBINED_AUDIO_FILENAME,
    FINAL_AUDIO_FILENAME,
    FLEXSED_EVENTS_DIRNAME,
    ASR_RESIDUAL_NOISE_DIRNAME,
    TRANSLATION_GUIDELINES_FILENAME,
    build_segments_dir,
)
from Common.language_map import get_language_dir_name, normalize_target_language_codes

import lipsync_units as lsu
from remote_client import RemoteScriptClient


def _log(msg: str):
    """带时间戳的日志输出，用于关键节点。"""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    print(f"[{timestamp}] {msg}", flush=True)


# 服务端 segments/ASR/ 下的非 txt 文件（full_text.srt 等），对比时跳过
_ASR_NON_TXT_FILES = frozenset({
    ASR_FULL_TEXT_FILENAME,  # full_text.srt
    ASR_SENTENCE_RECONCILE_FILENAME,
    SECONDARY_DIARIZATION_CALIBRATE_LOG_FILENAME,
})

# 完整翻译字幕文件名（由 stop_after_translation 模式生成）
FULL_TRANSLATION_SRT_FILENAME = 'full_translation.srt'

# SRT 时间戳正则：00:00:01,234 --> 00:00:03,456
_SRT_TIMESTAMP_RE = re.compile(
    r'(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})'
)

# SRT 开始时间匹配 txt stem 的容差（秒）
# 字幕编辑软件可能微调时间戳，此容差用于兜底匹配
_SRT_START_MATCH_TOLERANCE_S = 0.3


def _parse_srt_to_segments(srt_content: str) -> list[tuple[float, str]]:
    """解析 SRT 文件内容，返回 [(start_s, text), ...] 列表。

    SRT 格式：
        1
        00:00:00,000 --> 00:00:02,500
        翻译文本

    start_s 用于匹配 txt 文件名 stem（float(stem) ≈ start_s）。
    文本可能跨多行，用换行符拼接。
    """
    segments: list[tuple[float, str]] = []
    blocks = srt_content.strip().split('\n\n')
    for block in blocks:
        lines = block.strip().split('\n')
        if len(lines) < 3:
            continue
        # 第二行是时间戳行
        match = _SRT_TIMESTAMP_RE.search(lines[1])
        if not match:
            continue
        h, m, s, ms = (int(x) for x in match.groups()[:4])
        start_s = h * 3600 + m * 60 + s + ms / 1000.0
        # 第三行开始是文本（可能多行）
        text = '\n'.join(lines[2:]).strip()
        segments.append((start_s, text))
    return segments


def _match_stem_by_start_s(
    start_s: float,
    existing_stems: dict[str, str],
    tolerance: float = _SRT_START_MATCH_TOLERANCE_S,
) -> str | None:
    """根据 SRT 开始时间匹配最近的 txt 文件 stem。

    在 tolerance 容差范围内寻找时间差最小的 stem。

    Args:
        start_s: SRT 解析出的开始时间（秒）
        existing_stems: {stem_str: stem_str} 字典（key 和 value 相同，方便查找）
        tolerance: 允许的时间误差（秒），默认 _SRT_START_MATCH_TOLERANCE_S（0.3s）。
                   字幕编辑软件可能微调时间戳，此容差用于兜底匹配。

    Returns:
        匹配的 stem 字符串，未匹配返回 None
    """
    best_stem: str | None = None
    best_diff: float = tolerance  # 初始化为容差上限
    for stem in existing_stems:
        try:
            diff = abs(float(stem) - start_s)
        except ValueError:
            continue
        if diff <= best_diff:
            best_diff = diff
            best_stem = stem
    return best_stem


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


def _delete_local_tts_artifacts(local_lang_dir: Path, stem: str):
    """删除客户端本地语言目录下指定 stem 的 TTS 产物（mp3 + md + 候选目录）。

    用于编辑重跑时同步清理客户端本地文件，避免后续同步混乱。
    """
    for ext in ('.mp3', '.md'):
        f = local_lang_dir / f"{stem}{ext}"
        if f.exists():
            f.unlink()
    candidate_dir = local_lang_dir / stem
    if candidate_dir.is_dir():
        shutil.rmtree(candidate_dir, ignore_errors=True)


def _check_server_time(client: RemoteScriptClient):
    """检查客户端与服务端系统时间是否一致，差异过大时打印警告。"""
    try:
        result = client.get_server_time()
    except Exception as e:
        print(f"[警告] 无法获取服务端时间: {e}")
        return

    server_time = result.get("server_time", 0)
    local_time = time.time()
    offset = server_time - local_time
    abs_offset = abs(offset)

    if abs_offset > 60:
        print(f"[强烈警告] 客户端与服务端时间差异 {abs_offset:.1f}s "
              f"(服务端 {'快' if offset > 0 else '慢'} {abs_offset:.1f}s)！")
        print(f"  服务端时区: {result.get('timezone', '?')}")
        print("  时间差异过大会影响文件同步和缓存判断，建议同步系统时间后重试。")
    elif abs_offset > 5:
        print(f"[警告] 客户端与服务端时间差异 {abs_offset:.1f}s "
              f"(服务端 {'快' if offset > 0 else '慢'} {abs_offset:.1f}s)")
    else:
        print(f"时间同步检查通过（差异 {abs_offset:.1f}s）")


def _download_server_txt(client: RemoteScriptClient, task_id: str,
                         remote_path: str) -> str | None:
    """下载服务端 txt 文件内容到内存，返回文本内容。失败返回 None。"""
    try:
        resp = requests.get(
            f"{client.base_url}/download/{task_id}/{remote_path}",
            headers=client._headers(),
            timeout=client.timeout,
            stream=True,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        # 服务端 txt 均为 UTF-8 编码，requests 默认用 ISO-8859-1 解码会导致中文乱码
        resp.encoding = 'utf-8'
        return resp.text
    except Exception:
        return None


def _print_txt_diff(local_content: str, server_content: str, label: str):
    """打印客户端与服务端文本的 unified diff。

    Args:
        local_content: 客户端文件内容
        server_content: 服务端文件内容
        label: 文件标识（如 "ASR/62.300.txt"），用于 diff 头部显示
    """
    local_lines = local_content.splitlines()
    server_lines = server_content.splitlines()
    diff = list(difflib.unified_diff(
        server_lines, local_lines,
        fromfile=f"服务端/{label}",
        tofile=f"客户端/{label}",
        lineterm="",
    ))
    if diff:
        for line in diff:
            print(f"    {line}")


def _parse_duration_line(content: str) -> float | None:
    """从 ASR txt 内容中解析第二行的音频时长（秒）。

    txt 格式：第一行=ASR 文本，第二行=音频时长秒数（三位小数）。
    旧格式 txt（仅一行文本）返回 None。
    """
    lines = content.splitlines()
    if len(lines) < 2:
        return None
    try:
        return float(lines[1].strip())
    except (ValueError, IndexError):
        return None


def _extract_asr_text(content: str) -> str:
    """从 ASR txt 内容中提取第一行文本（ASR 识别文本）。

    txt 格式：第一行=ASR 文本，第二行=音频时长秒数。
    """
    lines = content.splitlines()
    return lines[0].strip() if lines else ""


# ── 返修日志辅助 ──────────────────────────────────────────

# action 中文标签（用于生成摘要）
_ACTION_LABELS = {
    "modify_asr_srt": "改ASR字幕",
    "modify_asr_text": "改ASR文本",
    "add_asr_text": "新增ASR文本",
    "delete_asr_sentence": "删ASR句子",
    "modify_translation": "改翻译文本",
    "replace_tts_audio": "替换合成音频",
    "delete_language": "删语种",
    "delete_tts_audio": "删合成音频",
    "delete_translation": "删翻译文本",
    "modify_translation_srt": "改翻译字幕",
    "modify_translation_guidelines": "改翻译指南",
    "delete_non_speech_event": "删非语音片段",
    "delete_residual_noise": "删残差噪音片段",
}


def _build_change_summary(changes: list[dict]) -> str:
    """根据变更列表生成人类可读的摘要。"""
    if not changes:
        return ""
    counts = Counter(c["action"] for c in changes)
    parts = []
    for action, count in counts.items():
        label = _ACTION_LABELS.get(action, action)
        if action in ("modify_asr_srt", "modify_translation_srt"):
            # SRT 类型的变更，统计涉及的 stem 数
            stem_count = sum(
                len(c.get("details", {}).get("stem_texts", []))
                for c in changes
                if c["action"] == action
            )
            parts.append(f"{label} {count} 次（{stem_count} 句）")
        elif action in ("delete_non_speech_event", "delete_residual_noise"):
            clip_count = sum(
                len(c.get("details", {}).get("deleted_clips", []))
                for c in changes
                if c["action"] == action
            )
            parts.append(f"{label} {clip_count} 个")
        else:
            parts.append(f"{label} {count} 句")
    return f"{len(changes)} 项变更：" + "，".join(parts)


def _validate_asr_txt_for_new_segment(txt_path: Path) -> tuple[str, float] | None:
    """校验新增 ASR txt 文件是否符合要求。

    要求：
    - 必须两行（第一行=文本，第二行=时长秒数）
    - 第二行能解析为 float 且 > 0.3
    - 文件名（stem）能解析为起始秒数

    Returns:
        (stem, duration_s) 校验通过；None 校验失败（已打印错误信息）
    """
    name = txt_path.name
    stem = txt_path.stem
    try:
        start_s = float(stem)
    except ValueError:
        print(f"  [错误] 新增 ASR txt 文件名 '{name}' 不是有效的秒数")
        return None

    content = txt_path.read_text(encoding="utf-8")
    lines = content.splitlines()
    if len(lines) < 2:
        print(f"  [错误] 新增 ASR txt '{name}' 必须两行（第一行文本，第二行时长秒数），"
              f"当前仅 {len(lines)} 行")
        return None

    text = lines[0].strip()
    if not text:
        print(f"  [错误] 新增 ASR txt '{name}' 第一行文本为空")
        return None

    try:
        duration_s = float(lines[1].strip())
    except ValueError:
        print(f"  [错误] 新增 ASR txt '{name}' 第二行时长不是有效数字: '{lines[1]}'")
        return None

    if duration_s <= 0.3:
        print(f"  [错误] 新增 ASR txt '{name}' 第二行时长 {duration_s:.3f}s ≤ 0.3s，"
              f"时长过短不允许新增")
        return None

    return (stem, duration_s)


# ASR 级变更 action（下游所有语言的译文/合成音频全部重做 → 成片删除 = 全语言）
_ASR_LEVEL_ACTIONS = frozenset({
    "modify_asr_srt", "modify_asr_text", "add_asr_text", "delete_asr_sentence",
})

# 纯混音变更 action（只触发 final.mp3 重新混音，无句级变更 → 口型不动）
_MIX_ONLY_ACTIONS = frozenset({
    "delete_non_speech_event", "delete_residual_noise",
})


def _summarize_change_details(input_changes: list[dict],
                              local_segments_dir: Path) -> dict:
    """把单输入的返修变更汇总为结构化明细（语言感知）。

    返回 {asr_level, changed_stems, lang_changed_stems, mix_only}：
    - asr_level: 存在 ASR 级变更（改ASR/删ASR句/新增ASR）——成片删除 = 全语言；
    - changed_stems: ASR 级句变更 stems（下游所有语言的译文/合成音频重做）；
    - lang_changed_stems: {语言目录名: 句变更 stems}——只影响该语言；
    - mix_only: 仅混音变更（删非语音/残差片段），无句级变更——口型不动。
    """
    detail: dict = {
        "asr_level": False,
        "changed_stems": set(),
        "lang_changed_stems": {},
        "mix_only": False,
    }
    for change in input_changes:
        action = change["action"]
        if action in _ASR_LEVEL_ACTIONS:
            detail["asr_level"] = True
            if action == "modify_asr_srt":
                detail["changed_stems"] |= {
                    t["stem"] for t in change.get("details", {}).get("stem_texts", [])
                }
            elif change.get("stem"):
                detail["changed_stems"].add(change["stem"])
        elif action in _MIX_ONLY_ACTIONS:
            detail["mix_only"] = True
        elif action == "modify_translation_guidelines":
            # 指南变更 = 该语言全部句子重译：句变更 stems 全集优先取场景 9
            # 删除前捕获的 details.stems（本地 txt 已随之删光，事后 glob 只
            # 得空集）；本地目录现存 txt 作兜底并集
            lang_dir_name = change.get("target_lang")
            stems: set[str] = set(change.get("details", {}).get("stems") or [])
            local_lang_dir = local_segments_dir / lang_dir_name if lang_dir_name else None
            if local_lang_dir is not None and local_lang_dir.is_dir():
                stems |= {
                    f.stem for f in local_lang_dir.glob("*.txt")
                    if f.name not in (TRANSLATION_GUIDELINES_FILENAME,
                                      FULL_TRANSLATION_SRT_FILENAME)
                }
            detail["lang_changed_stems"].setdefault(lang_dir_name, set()).update(stems)
        elif action == "modify_translation_srt":
            lang_dir_name = change.get("target_lang")
            detail["lang_changed_stems"].setdefault(lang_dir_name, set()).update(
                t["stem"] for t in change.get("details", {}).get("stem_texts", [])
            )
        elif action == "delete_language":
            # 语言整体删除：无句级明细（该语言成片/片段随之退役，不触发删除）
            detail["lang_changed_stems"].setdefault(change.get("target_lang"), set())
        else:
            # modify_translation / replace_tts_audio / delete_tts_audio / delete_translation
            lang_dir_name = change.get("target_lang")
            if change.get("stem"):
                detail["lang_changed_stems"].setdefault(
                    lang_dir_name, set()).add(change["stem"])
    return detail


def _detect_and_apply_edits(
    client: RemoteScriptClient,
    task_id: str,
    input_paths: list[Path],
    target_codes: list[str],
    compute_dest_dir,
):
    """编辑重跑预处理：检测本地编辑 -> 上传修改 -> 删除下游产物 -> 记录返修日志。

    检测场景：
    0. 改 ASR 字幕：full_text.srt 内容不一致 -> 解析 SRT 只将文本写回 txt（保留原始时长）+ 上传 + 删除所有语言目录下游产物（同场景 1）；忽略 txt 独立修改
    1. 改 ASR 文本：内容不一致 -> 上传 ASR 文本 + 删除所有语言目录下对应 翻译文本/合成音频 mp3/翻译候选 md/候选目录
       - 若时长行（第二行）也变更 -> 额外删除 segments/{stem}.mp3 + 各语言目录下 mp3/md/候选目录，服务端重新切分
    1b. 删 ASR 句子：本地 ASR txt 或原声音频 mp3 缺失 -> 删除 ASR txt + 原声音频 mp3 + 所有语言目录下翻译文本/合成音频 mp3/翻译候选 md/候选目录
    2. 新增 ASR txt：客户端有但服务端没有 -> 校验两行格式 + 时长 > 0.3s -> 上传（服务端自动切分 mp3）
    3. 改翻译文本：内容不一致 -> 上传翻译文本 + 删除该语言目录下对应 合成音频 mp3/翻译候选 md/候选目录
    4. 替换合成音频：文件大小不一致 -> 上传新 MP3 + 删除 combined.mp3/final.mp3 触发重新合成
    5. 删语种：本地语言目录不存在 -> 删除服务端对应目录
    6. 删某句合成音频：本地合成音频 mp3 缺失 -> 删除服务端对应 合成音频 mp3/翻译候选 md/候选目录
    7. 删某句翻译文本：本地翻译文本缺失 -> 删除服务端对应 翻译文本+合成音频 mp3+翻译候选 md+候选目录
    8. 改翻译字幕：full_translation.srt 内容不一致 -> 上传 SRT + 解析 SRT 写回 txt 并上传 + 删除 TTS 产物 + 忽略 txt 独立修改
    9. 改翻译指南：translation_guidelines.txt 内容不一致 -> 上传新指南 + 删除所有翻译产物强制重新翻译
    10. 删非语音片段：本地 non_speech_vocal_events/{clip}.mp3 缺失 -> 删除服务端片段 + 删除所有语言 final.mp3 触发重新混音
    11. 删残差噪音片段：本地 asr_residual_noise/{clip}.mp3 缺失 -> 删除服务端片段 + 删除所有语言 final.mp3 触发重新混音

    常规删除操作同时清理服务端和客户端本地文件，避免后续同步混乱；例外：
    句级变更联动口型删除（delete_span_artifacts）仅清客户端本地——服务端
    口型副本靠生成后瘦身与 US3 归档清理。
    每次会话结束后，变更详情（含文本前后内容）追加到 segments/edit_rerun_log.jsonl。

    句级变更联动口型：句级变更句所在 span 的 HD 切片与各语言口型片段一并
    删除（plan 不存在或该句不在任何 span → 跳过不报错）。

    Args:
        client: 远程脚本客户端
        task_id: 任务 ID
        input_paths: 输入音频文件路径列表
        target_codes: 目标语言代码列表
        compute_dest_dir: 计算输入文件在服务端工作目录中的子目录名的函数
                        （由 audio_translate.py 提供，避免重复实现）

    Returns:
        (changed_dest_dirs, change_details)：
        - changed_dest_dirs: 有变更的 dest_dir 集合（既有语义不变）；
        - change_details: {dest_dir: {asr_level, changed_stems,
          lang_changed_stems, mix_only}}——供 video_translate.py Step 2
          成片删除语言感知与 Step 4 口型增量消费。
    """
    upload_list: list[tuple[Path, str]] = []   # (本地文件路径, 服务端相对路径)
    delete_files: list[str] = []
    delete_dirs: list[str] = []
    # 已在 ASR 句子删除检查中用户确认过的 stem，全局删除检查时排除，避免重复确认
    confirmed_asr_stems: set[str] = set()

    # 收集返修日志数据（按输入分组）
    rerun_log_groups: list[dict] = []  # [{dest_dir, input_name, changes}, ...]
    # 变更明细（dest_dir -> 结构化明细，供 video_translate Step 2/4 消费）
    change_details: dict[str, dict] = {}

    for input_path in input_paths:
        p = Path(input_path)
        dest_dir = compute_dest_dir(p)
        local_segments_dir = build_segments_dir(p)
        input_changes: list[dict] = []  # 当前输入的返修变更
        # 视频标识前缀，多视频时区分操作针对的是哪个视频
        _vid = f"[{dest_dir}]"
        _log(f"--- 检查编辑变更: {dest_dir} ({p.name}) ---")

        # ── 递归列出服务端 segments/ 目录结构 ──
        def _list_server_files(sub_dir: str, with_hash: bool = False) -> list[dict]:
            """列出服务端指定子目录的文件和目录"""
            try:
                result = client.list_files(task_id, sub_dir=sub_dir, since=0,
                                           with_hash=with_hash)
                return result.get("items", [])
            except Exception:
                return []

        # 获取服务端 segments/ 下的内容
        server_segments_subdir = f"{dest_dir}/{SEGMENTS_DIRNAME}"
        server_segments_items = _list_server_files(server_segments_subdir)

        if not server_segments_items:
            _log(f"{_vid} [错误] 服务端 {dest_dir}/segments/ 不存在或为空，"
                  f"请确认任务 {task_id} 已完成过 ASR 阶段。")
            sys.exit(1)

        # 收集服务端 segments/ASR/ 下的 ASR 文本（txt）
        server_asr_subdir = f"{server_segments_subdir}/{ASR_DIRNAME}"
        server_asr_items = _list_server_files(server_asr_subdir)
        server_asr_txts: set[str] = set()  # ASR 文本文件名（如 "0.000.txt"）
        for item in server_asr_items:
            if item["type"] == "file" and item["name"].endswith(".txt"):
                if item["name"] not in _ASR_NON_TXT_FILES:
                    server_asr_txts.add(item["name"])

        # ── 场景 0：检测 ASR 字幕（full_text.srt）修改 ──
        # 用户修改 ASR SRT -> 解析 SRT，将文本写回对应 txt（只改文本，不修改断句/时长）
        # SRT 已处理的 stem 在场景 1 中跳过（SRT 优先于 txt 独立修改）
        local_asr_dir = local_segments_dir / ASR_DIRNAME
        changed_asr_stems: set[str] = set()
        # 时长变更的 stem：需额外删除服务端旧 mp3，触发服务端重新切分
        duration_changed_stems: set[str] = set()
        asr_srt_handled_stems: set[str] = set()
        local_asr_srt = local_asr_dir / ASR_FULL_TEXT_FILENAME
        if local_asr_dir.exists() and local_asr_srt.exists():
            server_asr_srt_content = _download_server_txt(
                client, task_id, f"{server_asr_subdir}/{ASR_FULL_TEXT_FILENAME}",
            )
            local_asr_srt_content = local_asr_srt.read_text(encoding="utf-8")
            if server_asr_srt_content is None or local_asr_srt_content != server_asr_srt_content:
                print(f"  {_vid} [改ASR字幕] ASR/{ASR_FULL_TEXT_FILENAME} 内容已修改")
                asr_srt_stem_texts = []  # 收集 SRT 写回的 stem 文本变更
                # 解析 SRT，只取文本写回 txt（不使用 SRT 时间戳，保留原始时长）
                srt_segments = _parse_srt_to_segments(local_asr_srt_content)
                # 收集本地已有的 ASR txt stem
                existing_asr_stems = {
                    f.stem: f.stem for f in local_asr_dir.glob('*.txt')
                    if f.name not in _ASR_NON_TXT_FILES
                }
                for start_s, text in srt_segments:
                    stem = _match_stem_by_start_s(start_s, existing_asr_stems)
                    if stem is None:
                        print(f"    [跳过] ASR SRT 中 start={start_s:.3f}s 未匹配到任何 txt 文件")
                        continue
                    local_txt = local_asr_dir / f"{stem}.txt"
                    existing_content = local_txt.read_text(encoding="utf-8") if local_txt.exists() else ""
                    existing_lines = existing_content.splitlines() if existing_content else []
                    existing_text = existing_lines[0].strip() if existing_lines else ""
                    # 文本相同则跳过（只比较第一行，不比较时长行）
                    if existing_text == text:
                        asr_srt_handled_stems.add(stem)
                        continue
                    # 文本有变更 -> 只替换文本行，保留原始时长行
                    if len(existing_lines) >= 2:
                        new_txt_content = f"{text}\n{existing_lines[1]}\n"
                    else:
                        # 旧格式 txt（无时长行），只写文本
                        new_txt_content = f"{text}\n"
                    local_txt.write_text(new_txt_content, encoding="utf-8")
                    upload_list.append((local_txt, f"{server_asr_subdir}/{stem}.txt"))
                    changed_asr_stems.add(stem)
                    print(f"    [SRT->txt] {stem}.txt 文本已更新")
                    asr_srt_handled_stems.add(stem)
                    asr_srt_stem_texts.append({
                        "stem": stem,
                        "old_text": existing_text,
                        "new_text": text,
                    })
                if asr_srt_stem_texts:
                    input_changes.append({
                        "action": "modify_asr_srt",
                        "stem": None,
                        "target_lang": None,
                        "details": {"stem_texts": asr_srt_stem_texts},
                    })

        # ── 场景 1：检测 ASR 文本内容修改（跳过 SRT 已处理的 stem）──

        # 被删除的 ASR 句子（服务端有 txt 或 mp3 但客户端没有）
        # 删除 ASR txt 或删除原声音频 mp3 都触发"删ASR句子"
        deleted_asr_stems: set[str] = set()

        # 检测被删除的原声音频 mp3（服务端有但客户端没有）
        if local_segments_dir.exists():
            for item in server_segments_items:
                if item.get("type") != "file":
                    continue
                _mp3_name = item["name"]
                if not _mp3_name.endswith(".mp3"):
                    continue
                if not (local_segments_dir / _mp3_name).exists():
                    deleted_asr_stems.add(_mp3_name.rsplit(".", 1)[0])

        if local_asr_dir.exists():
            for asr_txt_name in server_asr_txts:
                local_asr_txt = local_asr_dir / asr_txt_name
                if not local_asr_txt.exists():
                    # 客户端没有此 ASR txt，说明用户删除了这句话
                    deleted_asr_stems.add(asr_txt_name.rsplit(".", 1)[0])
                    continue

                stem = asr_txt_name.rsplit(".", 1)[0]
                # SRT 已处理的 stem 跳过（文本已从 SRT 写入）
                if stem in asr_srt_handled_stems:
                    continue
                # 已标记为删除的句子（mp3 被删除）跳过修改检测
                if stem in deleted_asr_stems:
                    continue

                # 下载服务端 ASR 文本内容对比
                remote_asr_path = f"{server_asr_subdir}/{asr_txt_name}"
                server_content = _download_server_txt(client, task_id, remote_asr_path)
                local_content = local_asr_txt.read_text(encoding="utf-8")

                if server_content is not None and server_content != local_content:
                    changed_asr_stems.add(stem)
                    upload_list.append((local_asr_txt, remote_asr_path))
                    print(f"  {_vid} [改ASR文本] {asr_txt_name} 内容已修改")
                    _print_txt_diff(local_content, server_content, f"ASR/{asr_txt_name}")

                    # 检查时长行（第二行）是否变更 -> 需删除旧 mp3 重新切分
                    # 服务端旧 txt 可能没有第二行（旧格式），此时 server_duration=None，
                    # 只要客户端有时长行就视为变更
                    local_duration = _parse_duration_line(local_content)
                    server_duration = _parse_duration_line(server_content)
                    duration_changed = False
                    if local_duration is not None:
                        if server_duration is None:
                            duration_changed_stems.add(stem)
                            duration_changed = True
                            print(f"    └ 时长新增: 无 -> {local_duration:.3f}s，将删除旧 mp3 重新切分")
                        elif abs(local_duration - server_duration) > 0.001:
                            duration_changed_stems.add(stem)
                            duration_changed = True
                            print(f"    └ 时长变更: {server_duration:.3f}s -> {local_duration:.3f}s，将删除旧 mp3 重新切分")

                    # 收集返修日志
                    change_details = {
                        "old_text": _extract_asr_text(server_content),
                        "new_text": _extract_asr_text(local_content),
                        "duration_changed": duration_changed,
                    }
                    if duration_changed:
                        change_details["old_duration"] = server_duration
                        change_details["new_duration"] = local_duration
                    input_changes.append({
                        "action": "modify_asr_text",
                        "stem": stem,
                        "target_lang": None,
                        "details": change_details,
                    })

        # 时长变更的 segment：删除服务端 segments/ 下的旧 mp3（服务端修复步骤会重新切分）
        # 同时删除翻译目录下对应的 mp3（参考音频长度改变，旧 TTS 产物需重新合成）
        for stem in duration_changed_stems:
            delete_files.append(f"{server_segments_subdir}/{stem}.mp3")
            # 同步删除客户端本地的原声音频 mp3
            _local_seg_mp3 = local_segments_dir / f"{stem}.mp3"
            if _local_seg_mp3.exists():
                _local_seg_mp3.unlink()
            for code in target_codes:
                lang_dir_name = get_language_dir_name(code)
                server_lang_subdir = f"{server_segments_subdir}/{lang_dir_name}"
                local_lang_dir = local_segments_dir / lang_dir_name
                # 服务端：删除 mp3 + md + 候选目录
                delete_files.append(f"{server_lang_subdir}/{stem}.mp3")
                delete_files.append(f"{server_lang_subdir}/{stem}.md")
                delete_dirs.append(f"{server_lang_subdir}/{stem}")
                # 客户端：同步删除 TTS 产物
                _delete_local_tts_artifacts(local_lang_dir, stem)

        if changed_asr_stems:
            # 对每个语言目录，收集需要删除的文件
            for code in target_codes:
                lang_dir_name = get_language_dir_name(code)
                server_lang_subdir = f"{server_segments_subdir}/{lang_dir_name}"
                local_lang_dir = local_segments_dir / lang_dir_name
                for stem in changed_asr_stems:
                    # 服务端：删除翻译文本 + 合成音频 mp3 + 翻译候选 md + 候选目录
                    delete_files.append(f"{server_lang_subdir}/{stem}.txt")
                    delete_files.append(f"{server_lang_subdir}/{stem}.mp3")
                    delete_files.append(f"{server_lang_subdir}/{stem}.md")
                    delete_dirs.append(f"{server_lang_subdir}/{stem}")
                    # 客户端：同步删除翻译文本 + TTS 产物
                    _local_txt = local_lang_dir / f"{stem}.txt"
                    if _local_txt.exists():
                        _local_txt.unlink()
                    _delete_local_tts_artifacts(local_lang_dir, stem)

        # ── 场景 1b：处理被删除的 ASR 句子 ──
        # 用户删除 ASR txt 或删除原声音频 mp3 都说明用户希望删除这句话，
        # 需联动删除：ASR txt + 原声音频 mp3 + 所有语言目录下的翻译文本/合成音频/翻译候选

        # 安全检查：删除 ASR 句子是少数操作，超过 10% 或 10 句时可能是本地文件未同步完整
        # 导致的误判，要求用户确认后再执行删除
        if deleted_asr_stems and server_asr_txts:
            delete_ratio = len(deleted_asr_stems) / len(server_asr_txts)
            if delete_ratio > 0.1 or len(deleted_asr_stems) > 10:
                _log(f"{_vid} [警告] 检测到 {len(deleted_asr_stems)}/{len(server_asr_txts)} "
                     f"({delete_ratio:.0%}) ASR 句子被标记为删除！")
                _log(f"  这可能是因为本地 segments 文件未完整同步，而非用户主动删除。")
                _log(f"  本地 segments 目录: {local_segments_dir}")
                print(f"  如确认要删除这些句子，请输入 y 继续，其他输入退出返修: ", end="", flush=True)
                response = input().strip().lower()
                if response != 'y':
                    # 用户取消说明本地 segments 疑似未完整同步（误判删除），
                    # 继续返修会产生错误变更，直接终止而非跳过删除继续翻译
                    _log(f"{_vid} 用户取消删除，终止返修流程。")
                    _log(f"  疑似本地 segments 未完整同步，请先完整同步本地 segments 后重试。")
                    sys.exit(1)
                else:
                    confirmed_asr_stems.update(deleted_asr_stems)

        for stem in sorted(deleted_asr_stems):
            # 服务端：删除 ASR txt + 原声音频 mp3
            delete_files.append(f"{server_asr_subdir}/{stem}.txt")
            delete_files.append(f"{server_segments_subdir}/{stem}.mp3")
            # 客户端：同步删除原声音频 mp3
            _local_seg_mp3 = local_segments_dir / f"{stem}.mp3"
            if _local_seg_mp3.exists():
                _local_seg_mp3.unlink()
            # 删除所有语言目录下的翻译产物
            for code in target_codes:
                lang_dir_name = get_language_dir_name(code)
                server_lang_subdir = f"{server_segments_subdir}/{lang_dir_name}"
                local_lang_dir = local_segments_dir / lang_dir_name
                delete_files.append(f"{server_lang_subdir}/{stem}.txt")
                delete_files.append(f"{server_lang_subdir}/{stem}.mp3")
                delete_files.append(f"{server_lang_subdir}/{stem}.md")
                delete_dirs.append(f"{server_lang_subdir}/{stem}")
                # 客户端：同步删除翻译文本 + TTS 产物
                _local_txt = local_lang_dir / f"{stem}.txt"
                if _local_txt.exists():
                    _local_txt.unlink()
                _delete_local_tts_artifacts(local_lang_dir, stem)
            print(f"  {_vid} [删ASR句子] {stem} 已删除（ASR txt + 原声音频 + 所有语言翻译产物）")
            input_changes.append({
                "action": "delete_asr_sentence",
                "stem": stem,
                "target_lang": None,
                "details": {},
            })

        # ── 场景 7：检测新增 ASR txt（客户端有但服务端没有）──
        # 用户手动拆句：修改原 txt 的文本和时长 + 新增一个 txt
        # 校验：txt 必须两行，第二行时长 > 0.3s
        # 上传 txt 后，服务端修复步骤会从人声音频切分对应 mp3
        if local_asr_dir.exists():
            local_asr_txt_names = {
                f.name for f in local_asr_dir.glob('*.txt')
                if f.name not in _ASR_NON_TXT_FILES
            }
            new_asr_txts = local_asr_txt_names - server_asr_txts
            for new_txt_name in sorted(new_asr_txts):
                local_txt = local_asr_dir / new_txt_name
                result = _validate_asr_txt_for_new_segment(local_txt)
                if result is None:
                    # 校验失败 -> 中断，不允许继续
                    _log(f"[错误] 新增 ASR txt 校验失败，请修正后重试: {new_txt_name}")
                    sys.exit(1)
                stem, duration_s = result
                remote_asr_path = f"{server_asr_subdir}/{new_txt_name}"
                upload_list.append((local_txt, remote_asr_path))
                print(f"  {_vid} [新增ASR文本] {new_txt_name}（时长 {duration_s:.3f}s）-> 服务端将自动切分 mp3")
                # 收集返修日志
                new_text = _extract_asr_text(local_txt.read_text(encoding="utf-8"))
                input_changes.append({
                    "action": "add_asr_text",
                    "stem": stem,
                    "target_lang": None,
                    "details": {
                        "new_text": new_text,
                        "duration": duration_s,
                    },
                })

        # ── 场景 10 & 11：检测片段删除（FlexSED 非语音事件 + ASR 残差噪音）──
        # 用户删除本地 segments/{clips_dir}/{clip}.mp3
        # -> 删除服务端对应片段 + 删除所有语言的 final.mp3 触发重新混音
        def _detect_deleted_clips(clips_dirname: str, log_label: str) -> list[str]:
            """检测服务端有但本地没有的 .mp3 片段，加入 delete_files，返回被删除的文件名列表。"""
            server_clips_subdir = f"{server_segments_subdir}/{clips_dirname}"
            server_items = _list_server_files(server_clips_subdir)
            if not server_items:
                return []
            local_clips_dir = local_segments_dir / clips_dirname
            deleted_names: list[str] = []
            for item in server_items:
                if item.get("type") != "file":
                    continue
                name = item["name"]
                if not name.endswith(".mp3"):
                    continue
                local_clip = local_clips_dir / name
                if not local_clip.exists():
                    delete_files.append(f"{server_clips_subdir}/{name}")
                    deleted_names.append(name)
                    print(f"  {_vid} [{log_label}] {clips_dirname}/{name} 本地已删除，删除服务端片段")
            return deleted_names

        all_deleted_clips: list[tuple[str, list[str]]] = []  # [(action, clip_names), ...]

        # 场景 10：FlexSED 非语音事件片段（笑声、唱歌等）
        deleted = _detect_deleted_clips(FLEXSED_EVENTS_DIRNAME, "删非语音片段")
        if deleted:
            all_deleted_clips.append(("delete_non_speech_event", deleted))

        # 场景 11：ASR 残差噪音片段（写字、摩擦、开门等）
        deleted = _detect_deleted_clips(ASR_RESIDUAL_NOISE_DIRNAME, "删残差噪音片段")
        if deleted:
            all_deleted_clips.append(("delete_residual_noise", deleted))

        # 任一类型的片段被删除都触发重新混音
        if all_deleted_clips:
            for code in target_codes:
                lang_dir_name = get_language_dir_name(code)
                server_lang_subdir_temp = f"{server_segments_subdir}/{lang_dir_name}"
                delete_files.append(f"{server_lang_subdir_temp}/{FINAL_AUDIO_FILENAME}")
                local_lang_dir_temp = local_segments_dir / lang_dir_name
                local_final = local_lang_dir_temp / FINAL_AUDIO_FILENAME
                if local_final.exists():
                    local_final.unlink()
            print(f"    已触发所有语言 final.mp3 重新混音")
            # 收集返修日志
            for action, clip_names in all_deleted_clips:
                input_changes.append({
                    "action": action,
                    "stem": None,
                    "target_lang": None,
                    "details": {"deleted_clips": clip_names},
                })

        # ── 场景 2-5：检测各语言目录的编辑 ──
        for code in target_codes:
            lang_dir_name = get_language_dir_name(code)
            server_lang_subdir = f"{server_segments_subdir}/{lang_dir_name}"
            local_lang_dir = local_segments_dir / lang_dir_name

            # 场景 3：语言目录不存在 -> 删除服务端整个目录
            if not local_lang_dir.exists():
                # 检查服务端是否有此目录
                lang_items = _list_server_files(server_lang_subdir)
                if lang_items:
                    delete_dirs.append(server_lang_subdir)
                    print(f"  {_vid} [删语种] 本地 {lang_dir_name}/ 不存在 -> 删除服务端目录")
                    input_changes.append({
                        "action": "delete_language",
                        "stem": None,
                        "target_lang": lang_dir_name,
                        "details": {},
                    })
                continue

            # 列出服务端语言目录下的文件（带 hash，用于 MP3 内容对比）
            server_lang_items = _list_server_files(server_lang_subdir, with_hash=True)
            server_lang_files_info = {
                item["name"]: item for item in server_lang_items if item["type"] == "file"
            }

            # 收集服务端有但本地没有的文件（场景 4、5：客户端删除了某句）
            for server_file in server_lang_files_info:
                if server_file.startswith('.'):
                    continue
                local_file = local_lang_dir / server_file
                if not local_file.exists():
                    stem = server_file.rsplit(".", 1)[0]
                    ext = server_file.rsplit(".", 1)[1] if "." in server_file else ""

                    if ext == "mp3":
                        # 场景 4：删某句合成音频 -> 删除 合成音频 mp3 + 翻译候选 md + 候选目录
                        delete_files.append(f"{server_lang_subdir}/{server_file}")
                        delete_files.append(f"{server_lang_subdir}/{stem}.md")
                        delete_dirs.append(f"{server_lang_subdir}/{stem}")
                        _delete_local_tts_artifacts(local_lang_dir, stem)
                        print(f"  {_vid} [删合成音频] {lang_dir_name}/{server_file} 本地已删除 -> 删除合成音频+翻译候选+候选目录")
                        input_changes.append({
                            "action": "delete_tts_audio",
                            "stem": stem,
                            "target_lang": lang_dir_name,
                            "details": {},
                        })
                    elif ext == "txt":
                        # 场景 5：删某句翻译文本 -> 删除 翻译文本 + 合成音频 mp3 + 翻译候选 md + 候选目录
                        # 下载被删除的翻译文本内容用于日志记录
                        deleted_text = _download_server_txt(
                            client, task_id, f"{server_lang_subdir}/{server_file}",
                        )
                        delete_files.append(f"{server_lang_subdir}/{stem}.txt")
                        delete_files.append(f"{server_lang_subdir}/{stem}.mp3")
                        delete_files.append(f"{server_lang_subdir}/{stem}.md")
                        delete_dirs.append(f"{server_lang_subdir}/{stem}")
                        _delete_local_tts_artifacts(local_lang_dir, stem)
                        print(f"  {_vid} [删翻译文本] {lang_dir_name}/{server_file} 本地已删除 -> 删除翻译文本+合成音频+翻译候选")
                        input_changes.append({
                            "action": "delete_translation",
                            "stem": stem,
                            "target_lang": lang_dir_name,
                            "details": {"deleted_text": deleted_text or ""},
                        })

            # ── 场景 8：检测 full_translation.srt 修改 ──
            # 用户修改 SRT 字幕 -> 解析 SRT，将文本写回对应 txt 文件，忽略 txt 的独立修改
            srt_handled_stems: set[str] = set()
            local_srt = local_lang_dir / FULL_TRANSLATION_SRT_FILENAME
            if local_srt.exists():
                server_srt_content = _download_server_txt(
                    client, task_id, f"{server_lang_subdir}/{FULL_TRANSLATION_SRT_FILENAME}",
                )
                local_srt_content = local_srt.read_text(encoding="utf-8")
                if server_srt_content is None or local_srt_content != server_srt_content:
                    print(f"  {_vid} [改字幕] {lang_dir_name}/{FULL_TRANSLATION_SRT_FILENAME} 内容已修改")
                    # 上传 SRT 文件
                    upload_list.append((local_srt, f"{server_lang_subdir}/{FULL_TRANSLATION_SRT_FILENAME}"))
                    # 解析 SRT，将文本写回对应 txt 文件
                    srt_segments = _parse_srt_to_segments(local_srt_content)
                    # 收集本地已有的 txt stem（排除非逐段文件）
                    existing_stems = {
                        f.stem: f.stem for f in local_lang_dir.glob('*.txt')
                        if f.name not in (
                            TRANSLATION_GUIDELINES_FILENAME,
                            FULL_TRANSLATION_SRT_FILENAME,
                        )
                    }
                    trans_srt_stem_texts = []  # 收集 SRT 写回的 stem 文本变更
                    for start_s, text in srt_segments:
                        stem = _match_stem_by_start_s(start_s, existing_stems)
                        if stem is None:
                            print(f"    [跳过] SRT 中 start={start_s:.3f}s 未匹配到任何 txt 文件")
                            continue
                        local_txt = local_lang_dir / f"{stem}.txt"
                        # 比对 SRT 解析出的文本与现有 txt 内容，一致则跳过
                        existing_text = local_txt.read_text(encoding="utf-8") if local_txt.exists() else ""
                        if existing_text == text:
                            srt_handled_stems.add(stem)
                            continue
                        # 文本有变更 -> 写入本地 txt + 上传 + 删除 TTS 产物
                        local_txt.write_text(text, encoding="utf-8")
                        upload_list.append((local_txt, f"{server_lang_subdir}/{stem}.txt"))
                        delete_files.append(f"{server_lang_subdir}/{stem}.mp3")
                        delete_files.append(f"{server_lang_subdir}/{stem}.md")
                        delete_dirs.append(f"{server_lang_subdir}/{stem}")
                        _delete_local_tts_artifacts(local_lang_dir, stem)
                        srt_handled_stems.add(stem)
                        print(f"    [SRT->txt] {stem}.txt 已更新")
                        trans_srt_stem_texts.append({
                            "stem": stem,
                            "old_text": existing_text,
                            "new_text": text,
                        })
                    # 删除 combined/final（内容已变，需重新合成）
                    delete_files.append(f"{server_lang_subdir}/{COMBINED_AUDIO_FILENAME}")
                    delete_files.append(f"{server_lang_subdir}/{FINAL_AUDIO_FILENAME}")
                    for _fname in (COMBINED_AUDIO_FILENAME, FINAL_AUDIO_FILENAME):
                        _local_f = local_lang_dir / _fname
                        if _local_f.exists():
                            _local_f.unlink()
                    if trans_srt_stem_texts:
                        input_changes.append({
                            "action": "modify_translation_srt",
                            "stem": None,
                            "target_lang": lang_dir_name,
                            "details": {"stem_texts": trans_srt_stem_texts},
                        })

            # ── 场景 9：检测 translation_guidelines.txt 修改 ──
            # 用户修改翻译指南 -> 上传新指南 + 删除所有翻译产物强制重新翻译
            local_guidelines = local_lang_dir / TRANSLATION_GUIDELINES_FILENAME
            if local_guidelines.exists():
                server_guidelines_content = _download_server_txt(
                    client, task_id, f"{server_lang_subdir}/{TRANSLATION_GUIDELINES_FILENAME}",
                )
                local_guidelines_content = local_guidelines.read_text(encoding="utf-8")
                if server_guidelines_content is None or local_guidelines_content != server_guidelines_content:
                    print(f"  {_vid} [改翻译指南] {lang_dir_name}/{TRANSLATION_GUIDELINES_FILENAME} 内容已修改")
                    upload_list.append((local_guidelines, f"{server_lang_subdir}/{TRANSLATION_GUIDELINES_FILENAME}"))
                    # 删除所有翻译 txt + TTS 产物，强制服务端用新指南重新翻译
                    _PROTECTED_FILES = frozenset({
                        TRANSLATION_GUIDELINES_FILENAME,
                        FULL_TRANSLATION_SRT_FILENAME,
                        COMBINED_AUDIO_FILENAME,
                        FINAL_AUDIO_FILENAME,
                    })
                    # 句变更 stems 全集先于本地删除捕获（以服务端清单为准）：
                    # 本场景随后即删光该语言本地翻译 txt，事后 glob 只得空集，
                    # 句级口型联动删除会被打空
                    guideline_stems: set[str] = set()
                    for server_file in server_lang_files_info:
                        if server_file in _PROTECTED_FILES:
                            continue
                        stem = server_file.rsplit(".", 1)[0]
                        ext = server_file.rsplit(".", 1)[1] if "." in server_file else ""
                        if ext in ("txt", "mp3", "md"):
                            delete_files.append(f"{server_lang_subdir}/{server_file}")
                            if ext in ("mp3", "md"):
                                _delete_local_tts_artifacts(local_lang_dir, stem)
                            elif ext == "txt":
                                guideline_stems.add(stem)
                                _local_txt = local_lang_dir / server_file
                                if _local_txt.exists():
                                    _local_txt.unlink()
                        # 删除候选目录
                        delete_dirs.append(f"{server_lang_subdir}/{stem}")
                    # 删除 combined/final
                    delete_files.append(f"{server_lang_subdir}/{COMBINED_AUDIO_FILENAME}")
                    delete_files.append(f"{server_lang_subdir}/{FINAL_AUDIO_FILENAME}")
                    for _fname in (COMBINED_AUDIO_FILENAME, FINAL_AUDIO_FILENAME):
                        _local_f = local_lang_dir / _fname
                        if _local_f.exists():
                            _local_f.unlink()
                    print(f"    已删除 {lang_dir_name}/ 下所有翻译产物，服务端将用新指南重新翻译")
                    # 收集返修日志（details.stems = 删除前捕获的该语言全部句
                    # stems，供变更明细句级联动使用）
                    input_changes.append({
                        "action": "modify_translation_guidelines",
                        "stem": None,
                        "target_lang": lang_dir_name,
                        "details": {
                            "old_text": server_guidelines_content or "",
                            "new_text": local_guidelines_content,
                            "stems": sorted(guideline_stems),
                        },
                    })

            # 场景 2：检测翻译文本内容修改（SRT 已处理的 stem 跳过）
            for local_file in local_lang_dir.iterdir():
                if local_file.name.startswith('.'):
                    continue
                if not local_file.is_file():
                    continue
                if not local_file.name.endswith(".txt"):
                    continue
                # 跳过非逐段 txt 文件（翻译指南等）
                if local_file.name in (TRANSLATION_GUIDELINES_FILENAME,):
                    continue

                stem = local_file.name.rsplit(".", 1)[0]
                # SRT 已处理的 stem 跳过（文本已从 SRT 写入）
                if stem in srt_handled_stems:
                    continue

                server_txt_path = f"{server_lang_subdir}/{local_file.name}"

                # 服务端没有此翻译文本（可能是客户端新增的翻译，不在编辑重跑场景内，跳过）
                if local_file.name not in server_lang_files_info:
                    continue

                # 下载服务端翻译文本对比内容
                server_content = _download_server_txt(client, task_id, server_txt_path)
                local_content = local_file.read_text(encoding="utf-8")

                if server_content is not None and server_content != local_content:
                    # 改翻译文本 -> 上传 + 删除对应 合成音频 mp3 + 翻译候选 md + 候选目录
                    upload_list.append((local_file, server_txt_path))
                    delete_files.append(f"{server_lang_subdir}/{stem}.mp3")
                    delete_files.append(f"{server_lang_subdir}/{stem}.md")
                    delete_dirs.append(f"{server_lang_subdir}/{stem}")
                    # 客户端：同步删除 TTS 产物
                    _delete_local_tts_artifacts(local_lang_dir, stem)
                    print(f"  {_vid} [改翻译文本] {lang_dir_name}/{local_file.name} 内容已修改")
                    _print_txt_diff(local_content, server_content, f"{lang_dir_name}/{local_file.name}")
                    # 收集返修日志
                    input_changes.append({
                        "action": "modify_translation",
                        "stem": stem,
                        "target_lang": lang_dir_name,
                        "details": {
                            "old_text": server_content,
                            "new_text": local_content,
                        },
                    })

            # 场景 6：检测合成音频 MP3 被替换
            # 对比策略：先比大小，大小相同再比 MD5 哈希。
            # 纯大小对比无法检测"同大小不同内容"的替换（如从候选目录拷贝同时长不同候选）。
            # 不用 mtime：客户端从服务端下载文件时本地 mtime 会被刷新为下载时间，
            # 导致 mtime 永远比服务端新，无法区分"下载"和"替换"。
            for local_file in local_lang_dir.iterdir():
                if local_file.name.startswith('.'):
                    continue
                if not local_file.is_file():
                    continue
                if not local_file.name.endswith(".mp3"):
                    continue
                # 跳过 combined.mp3 / final.mp3（非逐句合成音频）
                if local_file.name in (COMBINED_AUDIO_FILENAME, FINAL_AUDIO_FILENAME):
                    continue

                server_file_info = server_lang_files_info.get(local_file.name)
                if server_file_info is None:
                    continue  # 服务端没有此文件，不在本场景处理

                local_size = local_file.stat().st_size
                server_size = server_file_info.get("size")
                server_hash = server_file_info.get("hash")

                if server_size is not None and local_size == server_size:
                    # 大小相同，比较哈希确认内容是否一致
                    local_hash = _compute_file_hash(local_file)
                    if local_hash == server_hash:
                        continue  # 内容相同，未修改
                    diff_reason = "hash_mismatch"
                    diff_detail = f"内容不同 (hash {local_hash[:8]}.. vs {server_hash[:8]}..)"
                else:
                    diff_reason = "size_mismatch"
                    diff_detail = f"大小不同 (本地 {local_size} bytes vs 服务端 {server_size} bytes)"

                # MP3 已被替换 -> 上传 + 删除 combined/final 触发重新合成
                remote_mp3_path = f"{server_lang_subdir}/{local_file.name}"
                upload_list.append((local_file, remote_mp3_path))
                delete_files.append(f"{server_lang_subdir}/{COMBINED_AUDIO_FILENAME}")
                delete_files.append(f"{server_lang_subdir}/{FINAL_AUDIO_FILENAME}")
                # 客户端：同步删除 combined/final
                for _fname in (COMBINED_AUDIO_FILENAME, FINAL_AUDIO_FILENAME):
                    _local_f = local_lang_dir / _fname
                    if _local_f.exists():
                        _local_f.unlink()
                print(f"  {_vid} [替换合成音频] {lang_dir_name}/{local_file.name} {diff_detail}")
                # 收集返修日志
                input_changes.append({
                    "action": "replace_tts_audio",
                    "stem": local_file.stem,
                    "target_lang": lang_dir_name,
                    "details": {
                        "diff_reason": diff_reason,
                        "local_size": local_size,
                        "server_size": server_size,
                    },
                })

        # 保存当前输入的返修日志分组
        if input_changes:
            rerun_log_groups.append({
                "dest_dir": dest_dir,
                "input_name": p.name,
                "changes": input_changes,
            })
            summary = _build_change_summary(input_changes)
            _log(f"{_vid} {summary}")

            # ── 变更明细结构化 + 句级变更联动删除口型片段 ──
            # （句级变更 → 删除该句所在 span 的 HD 切片与各语言口型片段）
            detail = _summarize_change_details(input_changes, local_segments_dir)
            change_details[dest_dir] = detail
            sentence_stems = set(detail["changed_stems"])
            for stems in detail["lang_changed_stems"].values():
                sentence_stems |= stems
            if sentence_stems:
                plan_file = lsu.plan_path(local_segments_dir)
                plan, plan_err = lsu.load_plan(plan_file)
                if plan is None and plan_file.exists():
                    # 区分「无 plan」（静默跳过）与「plan 损坏」：
                    # 后者提示一行便于发现，重分析由口型阶段按存档指纹自动触发
                    print(f"  {_vid} [句级变更联动] 口型 plan 不可读"
                          f"（{plan_err}），跳过联动删除")
                if plan is not None:
                    span_indices = lsu.stems_to_span_indices(plan, sentence_stems)
                    if span_indices:
                        deleted = lsu.delete_span_artifacts(
                            local_segments_dir, p.stem, span_indices)
                        if deleted:
                            print(f"  {_vid} [句级变更联动] 已删除 "
                                  f"{len(deleted)} 个口型切片/片段"
                                  f"（spans {sorted(span_indices)}）")
        else:
            _log(f"{_vid} 未检测到编辑变更")

    # ── 执行上传 ──
    if upload_list:
        _log(f"上传 {len(upload_list)} 个修改的文件...")
        for local_file, remote_path in upload_list:
            try:
                client.upload(local_file, task_id=task_id, dest_path=remote_path)
                print(f"  已上传: {remote_path}")
                # 上传成功后 touch 本地文件，更新 mtime 为当前时间。
                # 防止后续同步逻辑因"服务端 mtime > 本地 mtime"而重新下载覆盖。
                # （用户从候选目录拷贝文件时 mtime 可能保留为旧值，导致同步误判）
                local_file.touch()
            except Exception as e:
                print(f"  [错误] 上传失败 {remote_path}: {e}")

    # ── 执行删除 ──
    if delete_files or delete_dirs:
        # 安全检查：统计待删除的唯一句子 stem 数（以开始时间戳命名的文件/目录）
        # 超过 10 个时可能是本地 segments 文件未完整同步而非主动编辑
        # 已在 ASR 句子删除检查中确认过的 stem 不重复计数
        deleted_sentence_stems: set[str] = set()
        for f in delete_files:
            filename = f.rsplit('/', 1)[-1]
            stem = filename.rsplit('.', 1)[0] if '.' in filename else filename
            try:
                float(stem)
            except ValueError:
                continue
            deleted_sentence_stems.add(stem)
        for d in delete_dirs:
            dirname = d.rsplit('/', 1)[-1]
            try:
                float(dirname)
            except ValueError:
                continue
            deleted_sentence_stems.add(dirname)
        unconfirmed_stems = deleted_sentence_stems - confirmed_asr_stems
        if len(unconfirmed_stems) > 10:
            _log(f"[警告] 本次将删除 {len(unconfirmed_stems)} 个唯一句子的相关文件，"
                 f"数量较多，可能是本地 segments 文件未完整同步而非主动编辑。")
            print(f"  涉及的句子（最多显示 20 个）:")
            for stem in sorted(unconfirmed_stems)[:20]:
                print(f"    {stem}")
            if len(unconfirmed_stems) > 20:
                print(f"    ... 还有 {len(unconfirmed_stems) - 20} 个句子未显示")
            print(f"  确认删除请输入 y 继续，其他输入退出返修: ", end="", flush=True)
            response = input().strip().lower()
            if response != 'y':
                # 用户跳过删除说明本地 segments 疑似未完整同步而非主动编辑，
                # 继续翻译会基于错误的文件状态产生错误变更，直接终止返修流程
                _log(f"用户取消删除，终止返修流程。")
                _log(f"疑似本地 segments 未完整同步，请先完整同步本地 segments 目录后重试。")
                if upload_list:
                    _log(f"注意：此前已上传的 {len(upload_list)} 个修改文件将保留在服务端，"
                         f"下次重跑不会重复上传。")
                sys.exit(1)

    if delete_files or delete_dirs:
        _log(f"删除 {len(delete_files)} 个文件 + {len(delete_dirs)} 个目录...")
        try:
            result = client.delete_files(
                task_id,
                files=delete_files,
                dirs=delete_dirs,
            )
            deleted_files = result.get("deleted_files", [])
            deleted_dirs = result.get("deleted_dirs", [])
            errors = result.get("errors", [])
            if deleted_files:
                print(f"  已删除 {len(deleted_files)} 个文件")
            if deleted_dirs:
                print(f"  已删除 {len(deleted_dirs)} 个目录")
            if errors:
                print(f"  [警告] {len(errors)} 个删除错误:")
                for err in errors[:10]:
                    print(f"    {err}")
        except Exception as e:
            print(f"  [错误] 批量删除失败: {e}")

    # ── 发送返修日志 ──
    if rerun_log_groups:
        for group in rerun_log_groups:
            group_dest_dir = group["dest_dir"]
            seg_prefix = f"{group_dest_dir}/{SEGMENTS_DIRNAME}/"
            # 将服务端路径转为 segments/ 相对路径
            group_uploads = [
                up[1][len(seg_prefix):] if up[1].startswith(seg_prefix) else up[1]
                for up in upload_list
                if up[1].startswith(seg_prefix)
            ]
            group_deletes_files = [
                f[len(seg_prefix):] if f.startswith(seg_prefix) else f
                for f in delete_files
                if f.startswith(seg_prefix)
            ]
            group_deletes_dirs = [
                d[len(seg_prefix):] if d.startswith(seg_prefix) else d
                for d in delete_dirs
                if d.startswith(seg_prefix)
            ]
            summary = _build_change_summary(group["changes"])
            try:
                result = client.append_rerun_log(
                    task_id=task_id,
                    dest_dir=group_dest_dir,
                    input_files=[group["input_name"]],
                    changes=group["changes"],
                    uploads=group_uploads,
                    deletes_files=group_deletes_files,
                    deletes_dirs=group_deletes_dirs,
                    summary=summary,
                )
                _log(f"返修日志已记录 (seq={result.get('seq')})")
            except Exception as e:
                print(f"  [警告] 返修日志记录失败: {e}")

    # 计算实际发生变更的 dest_dir 集合（基于已执行的上传和删除操作）
    changed_dest_dirs: set[str] = set()
    for _, remote_path in upload_list:
        changed_dest_dirs.add(remote_path.split('/', 1)[0])
    for f in delete_files:
        changed_dest_dirs.add(f.split('/', 1)[0])
    for d in delete_dirs:
        changed_dest_dirs.add(d.split('/', 1)[0])
    if not changed_dest_dirs:
        _log("未检测到任何编辑变更，服务端文件已是最新。")
    return changed_dest_dirs, change_details


def preprocess_edit_rerun(
    client: RemoteScriptClient,
    task_id: str | None,
    input_paths: list[Path],
    target_languages: list[str] | None,
    compute_dest_dir,
):
    """编辑重跑预处理入口：在主流程上传文件之后、调用服务端脚本之前调用。

    1. 校验 task_id 存在（编辑重跑必须有历史任务）
    2. 时间同步检查
    3. 校验服务端 segments/ 已存在（必须跑过 ASR）
    4. 校验服务端无正在运行的任务
    5. 解析目标语言代码，执行 _detect_and_apply_edits

    Args:
        client: 远程脚本客户端
        task_id: 任务 ID（不能为 None）
        input_paths: 输入音频文件路径列表
        target_languages: 目标语言原始字符串列表（来自 args.targets）
        compute_dest_dir: 计算输入文件在服务端工作目录中的子目录名的函数

    Returns:
        (changed_dest_dirs, change_details)：有变更的 dest_dir 集合 + 结构化
        变更明细（见 _detect_and_apply_edits docstring）。
    """
    if not task_id:
        _log("[错误] 编辑重跑模式需要已有的 task_id，但未找到 .vt_task_id 文件。")
        print("  编辑重跑模式要求服务端之前已跑过此任务。如需新建任务，去掉 --edit-rerun 参数。")
        sys.exit(1)

    _log("--- 编辑重跑预处理 ---")

    # 时间同步检查
    _check_server_time(client)

    # 验证服务端已有 segments 输出（list_files 检查）
    # 多视频模式下需要检查每个输入的 segments 目录
    for input_path in input_paths:
        p = Path(input_path)
        dest_dir = compute_dest_dir(p)
        segments_subdir = f"{dest_dir}/{SEGMENTS_DIRNAME}"
        try:
            result = client.list_files(task_id, sub_dir=segments_subdir, since=0)
            if not result.get("items"):
                _log(f"[错误] 服务端 {segments_subdir} 不存在或为空，"
                      f"请确认任务 {task_id} 已完成过 ASR 阶段。")
                sys.exit(1)
        except Exception as e:
            _log(f"[错误] 无法访问服务端 segments 目录: {e}")
            sys.exit(1)

    # 检查服务端无正在运行的任务
    try:
        running = client.status(task_id, since_line=0)
        if running.get("status") == "running":
            _log(f"[错误] 任务 {task_id} 正在运行中，请等待完成后再编辑重跑。")
            sys.exit(1)
    except Exception:
        pass  # 查询失败不阻断

    # 解析目标语言
    target_codes = normalize_target_language_codes(target_languages) if target_languages else []

    # 执行编辑检测和变更，返回有变更的 dest_dir 集合 + 结构化变更明细
    changed_dest_dirs, change_details = _detect_and_apply_edits(
        client, task_id, input_paths, target_codes, compute_dest_dir)

    _log("--- 编辑重跑预处理完成 ---")
    return changed_dest_dirs, change_details
