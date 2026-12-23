#!/usr/bin/env python3
"""给已有成品视频叠加品牌水印 logo（避让选角 + 循环弹出动画），独立 CLI 工具。

面向已有成品视频（第三方素材、历史成片等未经翻译管线的视频）。翻译管线的
成片默认打同款水印（Common.video_utils.ffmpeg_ops 的 mux_audio_into_video
logo_png 分支），本工具不改动那条管线，只用于给成品视频补打/重打水印。

--corner auto（默认）先由服务端做视觉选角（logo_vision_select，需 --server
指定服务地址；未指定或视觉失败自动回退统计），统计口径：无占用选 tr（品牌默认位，2026-12-08 拍板）、占用角
对角优先、四角全占回退最空角。检测、位置与滤镜链逻辑抽在 Common.video_utils.logo_overlay 共享
模块（2026-11-14 品牌水印统一升级：mux 管线与本工具同一实现），本文件只保留
CLI 编排。默认循环节奏：每周期起点弹出 0.4s → 常亮 60s → 淡出 1s →
熄灭 2s → 淡入 1s（周期 64 秒）；--hold 取超大值（如 9999）即整片常亮。

用法示例：
    python Tools/burn_logo.py "1.mp4"                        # 自动选角 + 默认循环
    python Tools/burn_logo.py "1.mp4" "2.mp4" --corner tr    # 指定角，多文件
    python Tools/burn_logo.py "1.mp4" --dry-run              # 只看检测结果与命令

依赖：videotrans conda 环境（Common 已随环境安装，import 与 cwd 无关；
numpy/PIL 仅检测需要，缺失时回退 tr）；ffmpeg/ffprobe 在 PATH。
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from Common.video_utils.logo_overlay import (
    build_logo_filter_chain,
    detect_corner,
    resolve_logo_height,
    resolve_out_path,
)
from Common.video_utils.probe import (
    detect_nvenc_encoder,
    get_video_dimensions,
    get_video_duration,
)
from logo_vision_select import select_logo_corner
from remote_client import RemoteScriptClient

# 品牌默认水印资产（与 video_translate.py 的 BRAND_LOGO_PATH 同源，Tools/ 下多一级目录）
BRAND_LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "brand" / "videotrans_logo_white_shadow.png"

# 音轨直拷失败的关键词（stderr 小写匹配）：命中则改用 AAC 重编码音轨重试一次。
# webm 容器（只收 VP8/VP9/AV1 + Vorbis/Opus，装不下 h264/aac）在 process_video 前置拦截。
_AUDIO_FALLBACK_KEYWORDS = (
    "opus", "vorbis", "flac",
    "could not find tag",
    "only vp8",
    "codec not currently supported in container",
    "automatic codec selection",
)


def _build_ffmpeg_cmd(video: Path, logo: Path, out_path: Path, duration: float,
                      filter_complex: str, nvenc_codec: str | None) -> list[str]:
    """构建单视频 overlay 合成命令（输入布局 0=视频 1=水印，与滤镜链对齐）。"""
    if nvenc_codec is not None:
        vcodec_args = ["-c:v", nvenc_codec, "-preset", "p5", "-cq", "19"]
    else:
        vcodec_args = ["-c:v", "libx264", "-preset", "medium", "-crf", "18"]
    return [
        shutil.which("ffmpeg"), "-y",
        "-i", str(video),
        "-loop", "1", "-t", f"{duration + 2:.3f}", "-i", str(logo),
        "-filter_complex", filter_complex,
        "-map", "[v]",
        "-map", "0:a?",
        *vcodec_args,
        "-c:a", "copy",
        "-shortest",
        str(out_path),
    ]


def process_video(video: Path, args: argparse.Namespace, logo_path: Path, nvenc_codec: str | None) -> None:
    """处理单个视频：探测 → 选角 → 构建命令 → 合成（--dry-run 只打印）。"""
    duration = get_video_duration(video)
    video_w, video_h = get_video_dimensions(video)

    if args.corner == "auto":
        print(f"  分辨率 {video_w}x{video_h}，时长 {duration:.3f}s，自动选角：")
        # 先视觉后统计：视觉选角在服务端执行（需 --server）；未指定服务地址或
        # 视觉失败（含网关故障/超时）返回 None，走原四角统计检测
        picked = None
        if args.server:
            try:
                picked = select_logo_corner(video, client=RemoteScriptClient(args.server))
            except Exception as exc:
                print(f"  [logo选角] 服务不可用，回退统计选角（{type(exc).__name__}）")
        corner = picked["corner"] if picked else detect_corner(video)
    else:
        corner = args.corner
        print(f"  分辨率 {video_w}x{video_h}，时长 {duration:.3f}s，指定水印角: {corner}")

    logo_h = resolve_logo_height(logo_path, video_w, video_h,
                                 args.height_ratio, args.min_size)
    filter_complex = build_logo_filter_chain(logo_h, corner, video_w, video_h,
                                             args.hold, args.fade, args.rest,
                                             args.pop, args.pop_dur)
    cycle = args.hold + 2 * args.fade + args.rest
    pop_txt = f"，每周期起点弹出 {args.pop_dur:g}s" if args.pop else "，无弹出动画"
    print(f"  logo 高 {logo_h}px，循环周期 {cycle:g}s（常亮 {args.hold:g}s → 淡出 {args.fade:g}s "
          f"→ 熄灭 {args.rest:g}s → 淡入 {args.fade:g}s{pop_txt}）")

    out_path = resolve_out_path(video, args.suffix)
    cmd = _build_ffmpeg_cmd(video, logo_path, out_path, duration, filter_complex, nvenc_codec)

    if args.dry_run:
        print(f"  [dry-run] 将输出: {out_path}")
        print(f"  [dry-run] ffmpeg 命令:\n    {' '.join(str(part) for part in cmd)}")
        return

    gpu_status = f"GPU 加速 ({nvenc_codec} p5/cq19)" if nvenc_codec is not None else "CPU 编码 (libx264 medium/crf18)"
    print(f"  视频编码: {gpu_status}")
    print(f"  输出: {out_path}")

    # webm 容器装不下 h264/aac（只收 VP8/VP9/AV1 + Vorbis/Opus），提前拦截
    if video.suffix.lower() == ".webm":
        raise ValueError("webm 容器不支持（h264 无法装入 webm），请先转 mp4 再打标")

    result = subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode != 0:
        stderr_text = result.stderr.decode("utf-8", errors="replace")
        lowered = stderr_text.lower()
        if any(kw in lowered for kw in _AUDIO_FALLBACK_KEYWORDS):
            # 音轨直拷失败（opus/flac 音轨无法 copy 进目标容器）→ AAC 重编码音轨重试一次
            print("  [提示] 音轨直拷失败（音轨编解码与容器不兼容），改用 AAC 重编码音轨重试一次")
            retry_cmd = list(cmd)
            retry_cmd[retry_cmd.index("-c:a") + 1] = "aac"
            result = subprocess.run(retry_cmd, check=False,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if result.returncode != 0:
                raise RuntimeError(
                    "ffmpeg 合成失败（含 AAC 音轨回退），stderr 尾部: "
                    f"{result.stderr.decode('utf-8', errors='replace')[-500:]}")
        else:
            raise RuntimeError(
                f"ffmpeg 合成失败（exit {result.returncode}），stderr 尾部: {stderr_text[-500:]}")
    print(f"  完成: {out_path.name}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="给已有成品视频叠加品牌水印 logo（避让选角 + 循环弹出动画），"
                    "支持四角占用检测自动选位。翻译管线成片的水印不在本工具职责内。",
        epilog="循环周期 cycle = hold + 2×fade + rest（默认 64 秒）：每周期起点弹出 0.4 秒 "
               "→ 常亮 60 秒 → 淡出 1 秒 → 熄灭 2 秒 → 淡入 1 秒，循环往复。",
    )
    parser.add_argument("videos", nargs="+", metavar="视频",
                        help="待打标视频文件（支持多个，逐个处理，单个失败警告后继续）")
    parser.add_argument("--corner", choices=["auto", "tr", "br", "bl", "tl"], default="auto",
                        help="水印角：auto=服务端视觉选角选最空角（默认，需 --server，"
                             "失败回退统计；统计口径无占用选 tr 品牌默认位）；"
                             "tr/bl/br/tl=手动指定（tr=右上，bl=左下，br=右下，tl=左上）")
    parser.add_argument("--server", default=None,
                        help="视觉选角服务地址（如 http://主机:8000）。不传时自动选角"
                             "直接走四角统计检测，不发起任何网络调用")
    parser.add_argument("--hold", type=float, default=60.0,
                        help="每个循环周期内 logo 常亮时长（秒），默认 60；取超大值（如 9999）即整片常亮")
    parser.add_argument("--fade", type=float, default=1.0,
                        help="淡入/淡出时长（秒），默认 1")
    parser.add_argument("--rest", type=float, default=2.0,
                        help="常亮结束到下次淡入之间的熄灭时长（秒），默认 2")
    parser.add_argument("--pop", action=argparse.BooleanOptionalAction, default=True,
                        help="每个循环起点播放弹出动画（30%%→117.5%%→100%% 过冲回落，"
                             "窗口 --pop-dur 秒）。默认开启；传 --no-pop 关闭。")
    parser.add_argument("--pop-dur", type=float, default=0.4,
                        help="弹出动画时长（秒），默认 0.4")
    parser.add_argument("--logo", type=Path, default=BRAND_LOGO_PATH,
                        help="水印 PNG 路径，默认用品牌默认资产 videotrans_logo_white_shadow.png")
    parser.add_argument("--height-ratio", type=float, default=0.055,
                        help="logo 高度 = 视频高度 × 此比例（默认 0.055，即 5.5%%，与翻译管线一致；"
                             "折算宽度超视频宽 25%% 时等比缩小封顶）")
    parser.add_argument("--min-size", type=int, default=24,
                        help="logo 最小高度（像素），默认 24")
    parser.add_argument("--suffix", default="_logo",
                        help="输出文件名后缀，默认 _logo（输出已存在时追加 _1/_2 避免覆盖）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印四角检测结果与将执行的 ffmpeg 命令，不实际合成")
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    # 参数校验（中文报错）
    if args.fade <= 0:
        parser.error("--fade 必须 > 0（淡入淡出表达式以 fade 为除数）")
    if args.hold < 0 or args.rest < 0:
        parser.error("--hold 与 --rest 不能为负")
    if args.pop and args.pop_dur <= 0:
        parser.error("--pop-dur 必须 > 0（弹出窗口表达式以它为除数）")
    if args.height_ratio <= 0:
        parser.error("--height-ratio 必须 > 0")
    if args.min_size < 1:
        parser.error("--min-size 必须 >= 1")

    logo_path: Path = args.logo
    if not logo_path.is_file():
        print(f"[错误] 水印图不存在: {logo_path}")
        sys.exit(1)
    if not shutil.which("ffmpeg"):
        print("[错误] ffmpeg 未在 PATH 中找到")
        sys.exit(1)

    nvenc_codec = detect_nvenc_encoder()

    videos = [Path(v) for v in args.videos]
    ok_count = 0
    fail_count = 0
    for video in videos:
        if not video.is_file():
            print(f"[警告] 文件不存在，跳过: {video}")
            fail_count += 1
            continue
        print(f"[处理] {video.name}")
        try:
            process_video(video, args, logo_path, nvenc_codec)
            ok_count += 1
        except Exception as exc:
            print(f"[警告] 处理失败，跳过（继续下一个）: {video.name}: {exc}")
            fail_count += 1

    print(f"[汇总] 成功 {ok_count} 个，失败 {fail_count} 个，共 {len(videos)} 个。")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断] 用户取消。")
        sys.exit(130)
