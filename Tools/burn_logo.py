#!/usr/bin/env python3
"""给已有成品视频叠加品牌水印 logo（循环闪烁），独立 CLI 工具。

面向已有成品视频（第三方素材、历史成片等未经翻译管线的视频）。
翻译管线的成片默认在右上角打**常亮**水印（Common.video_utils.ffmpeg_ops
的 mux_audio_into_video logo_png 分支），本工具不改动那条管线，只用于
给成品视频补打/重打水印。

设计拍板 2026-11-14：
- 选角优先级 tr > bl > br > tl：tr 为品牌默认位，被占用时走对角 bl；
  四角均被占用时仍用 tr 并提示；
- 闪烁周期 cycle = hold + 2*fade + rest（默认 3 + 2*0.5 + 1 = 5 秒）：
  常亮 hold → 淡出 fade → 熄灭 rest → 淡入 fade，循环往复；
  闪烁既避让画面角落的既有元素（选角检测），又靠曝光节奏降低视觉侵扰。

用法示例：
    python Tools/burn_logo.py "1.mp4"                        # 自动选角 + 默认闪烁
    python Tools/burn_logo.py "1.mp4" "2.mp4" --corner tr    # 指定角，多文件
    python Tools/burn_logo.py "1.mp4" --dry-run              # 只看检测结果与命令

依赖：videotrans conda 环境（Common 已随环境安装，import 与 cwd 无关）；numpy、PIL；ffmpeg/ffprobe 在 PATH。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import numpy as np
    from PIL import Image
except ImportError as exc:
    print(f"[错误] 缺少依赖库（{exc.name}），请在 videotrans conda 环境中运行: "
          f"D:\\ProgramData\\miniconda3\\envs\\videotrans\\python.exe Tools/burn_logo.py ...")
    sys.exit(1)

from Common.video_utils.probe import (
    detect_gpu_available,
    get_video_dimensions,
    get_video_duration,
)

# 品牌默认水印资产（与 video_translate.py 的 BRAND_LOGO_PATH 同源，Tools/ 下多一级目录）
BRAND_LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "brand" / "videotrans_logo_white_shadow.png"

# ---- 选角检测参数（设计拍板 2026-11-14）----
CORNER_PRIORITY = ["tr", "bl", "br", "tl"]     # tr 为品牌默认位，被占走对角 bl
SAMPLE_FRACTIONS = (0.12, 0.38, 0.64, 0.88)    # 抽帧时点（占时长的比例）
STATIC_STD_THRESHOLD = 4.0                     # 时序灰度 std < 4.0 视为静态像素
DETAIL_GRAD_THRESHOLD = 18.0                   # 梯度幅值 > 18 视为细节像素
CORNER_OCCUPY_SCORE = 0.012                    # 角区 logo_mask 占比 > 0.012 判占用
CORNER_REGION_W = 0.30                         # 角区宽 = 30% 视频宽
CORNER_REGION_H = 0.24                         # 角区高 = 24% 视频高

# ---- overlay 位置参数（与翻译管线 mux 打标分支同规格）----
MARGIN_RIGHT = 0.04                            # 右边距 = 4% 视频宽（trunc）
MARGIN_TOP = 0.035                             # 上边距 = 3.5% 视频高（trunc）
# overlay 表达式模板：W/H=主视频宽高，w/h=水印宽高，全部 trunc 向下取整
_OVERLAY_POS = {
    "tr": ("W-w-trunc(W*{mr})", "trunc(H*{mt})"),
    "bl": ("trunc(W*{mr})", "H-h-trunc(H*{mt})"),
    "br": ("W-w-trunc(W*{mr})", "H-h-trunc(H*{mt})"),
    "tl": ("trunc(W*{mr})", "trunc(H*{mt})"),
}

# 音轨直拷失败的关键词（stderr 小写匹配）：命中则改用 AAC 重编码音轨重试一次。
# webm 容器（只收 VP8/VP9/AV1 + Vorbis/Opus，装不下 h264/aac）在 process_video 前置拦截。
_AUDIO_FALLBACK_KEYWORDS = (
    "opus", "vorbis", "flac",
    "could not find tag",
    "only vp8",
    "codec not currently supported in container",
    "automatic codec selection",
)


def _fmt_num(v: float) -> str:
    """数值格式化进 ffmpeg 表达式（去掉多余的尾零）。"""
    return f"{v:g}"


def _build_alpha_expr(hold: float, fade: float, rest: float) -> str:
    """构建 geq 的 alpha 表达式（0-255），保证首帧（T=0）alpha=255。

    周期 cycle = hold + 2*fade + rest，u = mod(T, cycle)：
    u < hold                → 255（常亮）
    u < hold + fade         → 线性淡出 255*(1-(u-hold)/fade)
    u < hold + fade + rest  → 0（熄灭）
    其余                    → 线性淡入 255*(u-hold-fade-rest)/fade

    时间函数必须乘原图 alpha 平面（alpha(X,Y)）再除以 255 归一：
    透明底 logo 的字形外像素 RGB 仍在但 alpha=0，若 alpha 平面被时间
    函数整体替换，透明区会被点亮成不透明矩形。
    ffmpeg 表达式无变量赋值，用 st(0, mod(T,cycle)) 定义 u、ld(0) 读取
    （st 返回所存值，首个比较即完成定义）。数值全部由 Python 算好
    格式化进字符串，表达式内不做除法常量推导。
    """
    t_fade_out_end = hold + fade
    t_rest_end = hold + fade + rest
    return (
        f"alpha(X,Y)*(if(lt(st(0,mod(T,{_fmt_num(hold + 2 * fade + rest)})),{_fmt_num(hold)}),255,"
        f"if(lt(ld(0),{_fmt_num(t_fade_out_end)}),255*(1-(ld(0)-{_fmt_num(hold)})/{_fmt_num(fade)}),"
        f"if(lt(ld(0),{_fmt_num(t_rest_end)}),0,"
        f"255*(ld(0)-{_fmt_num(t_rest_end)})/{_fmt_num(fade)}))))/255"
    )


def _build_filter_complex(corner: str, video_w: int, video_h: int, logo_h: int,
                          hold: float, fade: float, rest: float) -> tuple[str, float]:
    """构建 filter_complex：缩放 logo → geq 闪烁 alpha → overlay 到指定角。

    返回 (filter_complex 字符串, 闪烁周期 cycle 秒数)。
    """
    x_expr, y_expr = _OVERLAY_POS[corner]
    x = x_expr.format(mr=_fmt_num(MARGIN_RIGHT))
    y = y_expr.format(mt=_fmt_num(MARGIN_TOP))
    cycle = hold + 2 * fade + rest
    alpha = _build_alpha_expr(hold, fade, rest)
    return (
        f"[1:v]scale=-2:{logo_h},format=rgba,"
        f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='{alpha}'[lg];"
        f"[0:v][lg]overlay=x={x}:y={y}:eof_action=pass[v]"
    ), cycle


def _build_ffmpeg_cmd(video: Path, logo: Path, out_path: Path, duration: float,
                      filter_complex: str, use_gpu: bool) -> list[str]:
    """构建单视频 overlay 合成命令。"""
    if use_gpu:
        vcodec_args = ["-c:v", "h264_nvenc", "-preset", "p5", "-cq", "19"]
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


def _unique_output_path(video: Path, suffix: str) -> Path:
    """输出 = <stem>{suffix}<ext>；已存在时追加 _1/_2 避免覆盖（绝不静默覆盖）。"""
    out = video.with_name(f"{video.stem}{suffix}{video.suffix}")
    n = 1
    while out.exists():
        out = video.with_name(f"{video.stem}{suffix}_{n}{video.suffix}")
        n += 1
    return out


def _extract_probe_frames(video: Path, duration: float) -> list[np.ndarray]:
    """在四个时点抽帧（scale=480:-2），返回灰度 float 数组列表（0-255）。

    临时 png 放系统 temp，用完即删。
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg 未在 PATH 中找到")
    frames: list[np.ndarray] = []
    tmp_paths: list[Path] = []
    try:
        for i, frac in enumerate(SAMPLE_FRACTIONS):
            fd, tmp_name = tempfile.mkstemp(prefix="burn_logo_probe_", suffix=".png")
            os.close(fd)
            tmp = Path(tmp_name)
            tmp_paths.append(tmp)
            t = duration * frac
            cmd = [
                ffmpeg, "-y",
                "-ss", f"{t:.3f}", "-i", str(video),
                "-frames:v", "1",
                "-vf", "scale=480:-2",
                "-f", "image2",
                str(tmp),
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            with Image.open(tmp) as img:
                frames.append(np.asarray(img.convert("L"), dtype=np.float64))
    finally:
        for tmp in tmp_paths:
            try:
                tmp.unlink()
            except OSError:
                pass
    return frames


def _corner_scores(logo_mask: np.ndarray) -> dict[str, float]:
    """计算四角区域（宽 30% × 高 24%，锚定各自角）内 logo_mask 的像素占比。"""
    h, w = logo_mask.shape
    cw = int(w * CORNER_REGION_W)
    ch = int(h * CORNER_REGION_H)
    regions = {
        "tl": logo_mask[:ch, :cw],
        "tr": logo_mask[:ch, w - cw:],
        "bl": logo_mask[h - ch:, :cw],
        "br": logo_mask[h - ch:, w - cw:],
    }
    return {name: float(region.mean()) for name, region in regions.items()}


def detect_corner(video: Path) -> str:
    """检测四角占用，按优先级 [tr, bl, br, tl] 选第一个空角；异常回退 tr。

    算法（设计拍板 2026-11-14）：四时点抽帧堆叠，逐像素时序 std < 4.0
    判静态；平均图梯度幅值 > 18 判细节；静态 ∧ 细节 = 疑似水印/台标像素。
    角区占比 > 0.012 判占用。
    """
    try:
        duration = get_video_duration(video)
        frames = _extract_probe_frames(video, duration)
        stack = np.stack(frames)                       # (4, H, W)
        std = stack.std(axis=0)                        # 逐像素时序 std
        static = std < STATIC_STD_THRESHOLD
        avg = stack.mean(axis=0)
        gy, gx = np.gradient(avg)
        grad = np.sqrt(gx * gx + gy * gy)              # 梯度幅值
        detail = grad > DETAIL_GRAD_THRESHOLD
        logo_mask = static & detail
        scores = _corner_scores(logo_mask)
        print(f"  四角占用 score（4 位小数）: "
              f"tr={scores['tr']:.4f}  bl={scores['bl']:.4f}  "
              f"br={scores['br']:.4f}  tl={scores['tl']:.4f}")
        for corner in CORNER_PRIORITY:
            if scores[corner] <= CORNER_OCCUPY_SCORE:
                print(f"  选定水印角: {corner}")
                return corner
        print(f"  [提示] 四角均疑似占用（score > {CORNER_OCCUPY_SCORE}），使用品牌默认位 tr")
        return "tr"
    except Exception as exc:
        print(f"  [警告] 四角检测失败（{exc}），回退品牌默认位 tr")
        return "tr"


def process_video(video: Path, args: argparse.Namespace, logo_path: Path, use_gpu: bool) -> None:
    """处理单个视频：探测 → 选角 → 构建命令 → 合成（--dry-run 只打印）。"""
    duration = get_video_duration(video)
    video_w, video_h = get_video_dimensions(video)

    if args.corner == "auto":
        print(f"  分辨率 {video_w}x{video_h}，时长 {duration:.3f}s，自动选角：")
        corner = detect_corner(video)
    else:
        corner = args.corner
        print(f"  分辨率 {video_w}x{video_h}，时长 {duration:.3f}s，指定水印角: {corner}")

    logo_h = max(args.min_size, round(video_h * args.height_ratio))
    filter_complex, cycle = _build_filter_complex(corner, video_w, video_h, logo_h,
                                                  args.hold, args.fade, args.rest)
    print(f"  logo 高 {logo_h}px，闪烁周期 {cycle:g}s（常亮 {args.hold:g}s → 淡出 {args.fade:g}s "
          f"→ 熄灭 {args.rest:g}s → 淡入 {args.fade:g}s）")

    out_path = _unique_output_path(video, args.suffix)
    cmd = _build_ffmpeg_cmd(video, logo_path, out_path, duration, filter_complex, use_gpu)

    if args.dry_run:
        print(f"  [dry-run] 将输出: {out_path}")
        print(f"  [dry-run] ffmpeg 命令:\n    {' '.join(str(part) for part in cmd)}")
        return

    gpu_status = "GPU 加速 (h264_nvenc p5/cq19)" if use_gpu else "CPU 编码 (libx264 medium/crf18)"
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
        description="给已有成品视频叠加品牌水印 logo（循环闪烁），支持四角占用检测自动选位。"
                    "翻译管线成片的常亮水印不在本工具职责内。",
        epilog="闪烁周期 cycle = hold + 2×fade + rest（默认 5 秒）：常亮 3 秒 → 淡出 0.5 秒 "
               "→ 熄灭 1 秒 → 淡入 0.5 秒，循环往复。",
    )
    parser.add_argument("videos", nargs="+", metavar="视频",
                        help="待打标视频文件（支持多个，逐个处理，单个失败警告后继续）")
    parser.add_argument("--corner", choices=["auto", "tr", "br", "bl", "tl"], default="auto",
                        help="水印角：auto=抽帧检测四角占用自动选位（默认，优先级 tr>bl>br>tl）；"
                             "tr/bl/br/tl=手动指定（tr=右上，bl=左下，br=右下，tl=左上）")
    parser.add_argument("--hold", type=float, default=3.0,
                        help="每个闪烁周期内 logo 常亮时长（秒），默认 3")
    parser.add_argument("--fade", type=float, default=0.5,
                        help="淡入/淡出时长（秒），默认 0.5")
    parser.add_argument("--rest", type=float, default=1.0,
                        help="常亮结束到下次淡入之间的熄灭时长（秒），默认 1")
    parser.add_argument("--logo", type=Path, default=BRAND_LOGO_PATH,
                        help="水印 PNG 路径，默认用品牌默认资产 videotrans_logo_white_shadow.png")
    parser.add_argument("--height-ratio", type=float, default=0.037,
                        help="logo 高度 = 视频高度 × 此比例（默认 0.037，即 3.7%%，与翻译管线一致）")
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

    use_gpu = detect_gpu_available()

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
            process_video(video, args, logo_path, use_gpu)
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
