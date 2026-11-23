#!/usr/bin/env python3
"""口型对齐单元切分 spike（验证脚本，不进管线）。

按目标语言 full_translation.srt 的句窗做联通分量合并，得到「切分单元」
（时间上重叠的句子并成一个单元——重叠段两人同框，必须整窗一起对口型），
再从原始视频与目标语言 final.mp3 各切出单元片段：

    <任务目录>/lipsync_units/<单元起始秒三位小数>/
    ├── <起秒>.mp4        原始视频窗口片段（25fps CFR，TBDub 工作帧率）
    ├── <起秒>.wav        驱动音频窗口片段（final.mp3 精确切点，pcm 无编码延迟）
    └── meta.json         单元窗口 / 覆盖句 / 重叠标记 / padding 后边界

为什么切原始视频而非翻译成片：TBDub 吃零代理的源画面（成片已叠 logo 且
多一道编码）；驱动音频显式传 audio_path（重叠单元的 final.mp3 窗口天然
含两人混音，不需要"多传音频"）。

用法（任务路径内置为默认值，规避命令行中文路径乱码）：
    python cut_lipsync_units.py [--lang Chinese] [--pad 0.3]
                                [--min-unit-seconds 0] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
from pathlib import Path

# 内置默认任务（spike 目标；argv 传中文路径在 Windows bash 下会乱码）
DEFAULT_TASK_DIR = r"E:\工作区\文章\微博\aihot观点视频\2026-11-09_60Minutes"
DEFAULT_VIDEO_NAME = "1.mp4"

# 单元切分后统一转 25fps CFR（TBDub 工作帧率，与其 default_params FPS 对齐）
WORK_FPS = 25

SRT_TIME_RE = re.compile(
    r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def parse_srt(path: Path) -> list[dict]:
    """解析 SRT 为句窗列表 [{idx, start, end, text}]（秒，浮点）。"""
    entries: list[dict] = []
    blocks = path.read_text(encoding="utf-8").strip().split("\n\n")
    for block in blocks:
        lines = [ln for ln in block.strip().splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        m = SRT_TIME_RE.search(lines[1])
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        entries.append({
            "idx": int(lines[0].strip()) if lines[0].strip().isdigit() else len(entries) + 1,
            "start": start,
            "end": end,
            "text": " ".join(lines[2:]),
        })
    return entries


def parse_asr_windows(asr_dir: Path) -> list[dict]:
    """从 ASR 逐句 txt 解析句窗（stem = 起始秒，第二行 = 时长）。

    句窗权威源：覆盖全部句子（full_translation.srt 可能缺句——本任务实测
    46 句只收 41 条），中文译文 txt 无时长行，故窗口一律取 ASR 侧。
    """
    entries: list[dict] = []
    for txt in sorted(asr_dir.glob("*.txt")):
        try:
            start = float(txt.stem)
        except ValueError:
            continue  # full_text 等非句窗文件
        lines = txt.read_text(encoding="utf-8").splitlines()
        if len(lines) < 2:
            print(f"[警告] ASR txt 缺时长行，跳过: {txt.name}")
            continue
        try:
            duration = float(lines[1].strip())
        except ValueError:
            print(f"[警告] ASR txt 时长行无法解析，跳过: {txt.name}")
            continue
        entries.append({
            "idx": len(entries) + 1,
            "stem": txt.stem,
            "start": start,
            "end": start + duration,
            "text": lines[0].strip(),
        })
    return entries


def connected_components(entries: list[dict]) -> list[dict]:
    """按句窗时间重叠做联通分量：重叠句（含两人同框重叠段）并成一个单元。"""
    units: list[dict] = []
    for entry in sorted(entries, key=lambda e: (e["start"], e["end"])):
        if units and entry["start"] < units[-1]["end"] - 1e-9:
            # 与当前单元时间重叠 → 并入（链式：end 取最大）
            units[-1]["end"] = max(units[-1]["end"], entry["end"])
            units[-1]["entries"].append(entry)
        else:
            units.append({
                "start": entry["start"], "end": entry["end"],
                "entries": [entry],
            })
    return units


def merge_short_units(units: list[dict], min_seconds: float) -> list[dict]:
    """贪心合并过短单元：与最近邻合并直至达到 min_seconds（0 = 不合并）。"""
    if min_seconds <= 0:
        return units
    result = [dict(u) for u in units]
    while len(result) > 1:
        durations = [u["end"] - u["start"] for u in result]
        if min(durations) >= min_seconds:
            break
        # 找最短单元，与间隙更小的一侧邻居合并
        i = durations.index(min(durations))
        if i == 0:
            j = 1
        elif i == len(result) - 1:
            j = i - 1
        else:
            left_gap = result[i]["start"] - result[i - 1]["end"]
            right_gap = result[i + 1]["start"] - result[i]["end"]
            j = i - 1 if left_gap <= right_gap else i + 1
        lo, hi = min(i, j), max(i, j)
        merged = {
            "start": result[lo]["start"],
            "end": max(result[lo]["end"], result[hi]["end"]),
            "entries": result[lo]["entries"] + result[hi]["entries"],
        }
        result[lo:hi + 1] = [merged]
    return result


def pad_units(units: list[dict], pad: float, total_duration: float) -> None:
    """就地给单元两侧扩 padding（给 TBDub 轨迹检测留上下文）。

    受两侧约束：不越过相邻单元（取间隙中点，保证单元互不重叠）、
    不越出视频边界。
    """
    n = len(units)
    for i, u in enumerate(units):
        left_lim = 0.0 if i == 0 else (units[i - 1]["end"] + u["start"]) / 2
        right_lim = total_duration if i == n - 1 \
            else (u["end"] + units[i + 1]["start"]) / 2
        u["t0"] = max(u["start"] - pad, left_lim)
        u["t1"] = min(u["end"] + pad, right_lim)


def run_ffmpeg(args: list[str]) -> None:
    result = subprocess.run(
        ["ffmpeg", "-y", *args], stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="ignore")
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {(result.stderr or '')[-300:]}")


def cut_unit_video(src: Path, t0: float, t1: float, dst: Path) -> None:
    """切原始视频窗口并转 25fps CFR；保留原声轨（TBDub 显式传驱动音频时不消费，
    留着规避「视频无音轨」类服务端校验）。"""
    run_ffmpeg([
        "-ss", f"{t0:.3f}", "-to", f"{t1:.3f}", "-i", str(src),
        "-vf", f"fps={WORK_FPS}",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-c:a", "aac", "-b:a", "128k",
        str(dst),
    ])


def cut_unit_audio(src: Path, t0: float, t1: float, dst: Path) -> None:
    """切驱动音频窗口为 wav（pcm 无编码器 priming，切点即口型驱动时基）。"""
    run_ffmpeg([
        "-ss", f"{t0:.3f}", "-to", f"{t1:.3f}", "-i", str(src),
        "-c:a", "pcm_s16le", "-ar", "48000",
        str(dst),
    ])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task-dir", default=DEFAULT_TASK_DIR)
    parser.add_argument("--video", default=None,
                        help="原始视频文件名（默认取任务目录下第一个 .mp4）")
    parser.add_argument("--lang", default="Chinese")
    parser.add_argument("--pad", type=float, default=0.3,
                        help="单元两侧 padding 秒（受间隙中点与视频边界约束），默认 0.3")
    parser.add_argument("--min-unit-seconds", type=float, default=0.0,
                        help="过短单元贪心合并阈值（0=纯联通分量不合并）")
    parser.add_argument("--out-name", default="lipsync_units")
    parser.add_argument("--dry-run", action="store_true",
                        help="只算单元与统计，不切文件")
    args = parser.parse_args()

    task_dir = Path(args.task_dir)
    lang_dir = task_dir / "segments" / args.lang
    asr_dir = task_dir / "segments" / "ASR"
    srt_path = lang_dir / "full_translation.srt"
    final_audio = lang_dir / "final.mp3"
    video = Path(args.video) if args.video else None
    if video is None:
        mp4s = sorted(task_dir.glob("*.mp4"))
        mp4s = [p for p in mp4s if "translated" not in p.name]
        if not mp4s:
            print(f"[错误] 任务目录下未找到原始视频: {task_dir}")
            return 1
        video = mp4s[0]

    for required in (srt_path, final_audio, video):
        if not required.is_file():
            print(f"[错误] 缺少输入: {required}")
            return 1

    # 视频时长（ffprobe）
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        encoding="utf-8")
    total_duration = float(probe.stdout.strip())

    entries = parse_asr_windows(asr_dir)

    # 交叉校验：full_translation.srt 覆盖的句数（缺句仅告警，不影响切分）
    srt_entries = parse_srt(srt_path) if srt_path.is_file() else []
    if srt_entries and len(srt_entries) != len(entries):
        srt_starts = {f"{e['start']:.3f}" for e in srt_entries}
        missing = [e["stem"] for e in entries if e["stem"] not in srt_starts]
        print(f"[校验] full_translation.srt {len(srt_entries)} 条 vs ASR 句窗 "
              f"{len(entries)} 条，SRT 缺 {len(missing)} 句: {', '.join(missing)}")

    units = connected_components(entries)
    n_overlap = sum(1 for u in units if len(u["entries"]) > 1)
    units = merge_short_units(units, args.min_unit_seconds)
    pad_units(units, args.pad, total_duration)

    # ── 统计 ──────────────────────────────────────────────
    durations = [u["end"] - u["start"] for u in units]
    short = [(f"{u['start']:.3f}", u["end"] - u["start"])
             for u in units if (u["end"] - u["start"]) < 6.0]
    print(f"句子 {len(entries)} 条 → 联通分量单元 {len(units)} 个"
          f"（其中重叠多句单元 {n_overlap} 个）")
    print(f"单元时长: 最小 {min(durations):.2f}s / 中位 {statistics.median(durations):.2f}s"
          f" / 最大 {max(durations):.2f}s，合计 {sum(durations):.1f}s"
          f"（视频 {total_duration:.1f}s，覆盖率 {sum(durations) / total_duration:.0%}）")
    if short:
        print(f"短于 6s 的单元 {len(short)} 个（TBDub 双证据门控整条拒风险，"
              f"可 --min-unit-seconds 合并）: "
              + ", ".join(f"{s}({d:.1f}s)" for s, d in short))

    out_root = task_dir / args.out_name
    manifest = {
        "video": video.name, "lang": args.lang, "total_duration": total_duration,
        "pad": args.pad, "min_unit_seconds": args.min_unit_seconds,
        "units": [],
    }

    for u in units:
        stem = f"{u['start']:.3f}"
        unit_dir = out_root / stem
        meta = {
            "stem": stem,
            "start": round(u["start"], 3), "end": round(u["end"], 3),
            "t0": round(u["t0"], 3), "t1": round(u["t1"], 3),
            "padded_duration": round(u["t1"] - u["t0"], 3),
            "sentences": [
                {"idx": e["idx"], "start": round(e["start"], 3),
                 "end": round(e["end"], 3), "text": e["text"]}
                for e in u["entries"]
            ],
            "overlap": len(u["entries"]) > 1,
        }
        manifest["units"].append(meta)
        if args.dry_run:
            continue

        unit_dir.mkdir(parents=True, exist_ok=True)
        cut_unit_video(video, u["t0"], u["t1"], unit_dir / f"{stem}.mp4")
        cut_unit_audio(final_audio, u["t0"], u["t1"], unit_dir / f"{stem}.wav")
        (unit_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  切分完成 {stem} [{u['t0']:.3f} → {u['t1']:.3f}]"
              f"（{len(u['entries'])} 句{'，重叠' if len(u['entries']) > 1 else ''}）")

    if not args.dry_run:
        out_root.mkdir(parents=True, exist_ok=True)
        (out_root / "units.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"单元清单: {out_root / 'units.json'}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
