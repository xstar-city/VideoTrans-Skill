#!/usr/bin/env python3
"""基本模式视频翻译快捷脚本。

预置最优参数，适合单人视频（无需复杂 diarization）：
- ASR 模式：basic（ASR 自带说话人切分）
- 翻译模式：tts_aware（TTS 时长感知翻译，确保合成语音贴合原段时长）
- 非语言人声/唱歌检测：关闭（单人场景默认不需要）
- 口型对齐：默认关闭（`-l/--lipsync` 显式开启；开启时压缩视频上传随之发生，供远程归属分析）
- 字幕处理：默认关闭（--subtitle-mode 指定 replace/erase-replace/recognize 启用；默认不做字幕分析）

视频画面/背景音轨保持原样，不做任何伸缩。

口型对齐（显式加 -l/--lipsync 才启用，默认关）走分轨两阶段（压缩视频远程分析归属 → 逐驱动窗切高清片段远程生成 →
本地装配），单人视频同样适用。

使用方式：
    python video_translate_basic.py "video.mp4" -t en
    python video_translate_basic.py "a.mp4" "b.mp4" -t en ja

与 video_translate.py 的区别在默认参数：ASR 模式 basic（ASR 自带说话人切分，不做二次精细
切分）、非语言人声/唱歌检测关闭、残差噪音提取关闭；视觉 diarization 不提供开关（固定关闭）；
口型对齐与字幕处理均默认关闭（与完整版/批量一致），显式传 -l / --subtitle-mode 启用。
翻译模型列表（--translation-models）、降噪级别（--denoise）等常用参数可在命令行覆盖；未提供
开关的高级参数（TTS 重试次数、语速偏好、审查链、ASR 候选重选等）沿用高级模式的默认值，
可覆盖范围以 --help 为准。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


from Common.asr_languages import ALL_ASR_LANGUAGE_CODES
from Common.tts_languages import ALL_TTS_LANGUAGE_CODES
from Common.config import CLIENT_VISIBLE_LOG_PREFIX, FINAL_AUDIO_LUFS
from remote_client import resolve_server
from video_translate import (
    DEFAULT_MODELS,
    ClientFatalError,
    process_video_pipeline,
    _SUBTITLE_MODE_CHOICES,
)


def main():
    p = argparse.ArgumentParser(description="基本模式视频翻译（预置最优参数：basic ASR + tts_aware 翻译，适合单人视频）")
    # ── 用户常用参数 ──
    p.add_argument("inputs", nargs="+", help="本地视频文件路径")
    p.add_argument("--target", "-t", dest="targets", nargs="+", default=["en"],
                   choices=ALL_TTS_LANGUAGE_CODES, help="目标语言代码，默认：en")
    p.add_argument("--source", "-s", required=True,
                   choices=ALL_ASR_LANGUAGE_CODES, help="源语言代码（必填，如 en/zh）。源语言路由 ASR 引擎与识别模式，缺失即报错，不设默认值")
    p.add_argument('--separate', action=argparse.BooleanOptionalAction, default=True,
                   help='是否运行人声分离以去除背景音。默认开启；传 --no-separate 关闭，跳过分离直接使用原始音频。')
    p.add_argument('--detect-nonverbal-and-singing', action=argparse.BooleanOptionalAction, default=False,
                   help='检测「非语言人声」（笑/咳/喷嚏/掌声/叹息）与「唱歌」段，从 vocals 分流到背景音轨道以保留在最终输出中。'
                        '这些虽是人声但无需翻译，适用于短剧、电影等场景。默认关闭；'
                        '传 --detect-nonverbal-and-singing 开启。')
    p.add_argument('--extract-residual-noise', action=argparse.BooleanOptionalAction, default=False,
                   help='提取 ASR 未识别区间的背景噪音片段（写字、摩擦、开门等），在最终混音时叠加到背景音轨道。'
                        '需要启用人声分离。默认关闭；传 --extract-residual-noise 开启。')
    # 连接目标：--local 直连本机服务端（调试用）；默认走云端调度器自动分配
    p.add_argument("--local", action="store_true",
                   help="连接本机服务端 http://localhost:8000/video-translate（调试用）；"
                        "不指定则报迁移指引（本入口调度对接未完成，云端暂用 video_translate.py）")
    # ── 可覆盖的预置参数 ──
    p.add_argument("--denoise", choices=["none", "normal", "aggressive"], default="aggressive", help="音频降噪类型，默认：aggressive")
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
    p.add_argument("--translation-models", default=",".join(DEFAULT_MODELS), help="翻译模型列表，以逗号分隔，按顺序依次尝试。同一模型可重复出现，重复=失败后用该模型再采样一次。默认使用与完整版相同的模型列表。")
    p.add_argument("--extra-translation-guideline", default=None, help="额外翻译指南文本文件路径")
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
    # ── 工作流参数 ──
    p.add_argument('--tts-speaker-mode', choices=['single', 'multi'], default='multi',
                   help='TTS 说话人模式：single=单人（TTS 克隆参考取上一句续写，00 原则 46）；'
                        'multi=简单多人（两人对话不重叠，克隆参考恒用本句，默认）。'
                        '确认真单说话人时才传 single。')
    p.add_argument('--stop-after-translation', action='store_true',
                   help='翻译完成后停止流水线，跳过 TTS / 音频合并 / 最终混音。'
                        '翻译完成后始终生成 full_translation.srt 字幕文件。'
                        '核心用途：翻译文本后人工介入检查，确认无误后再继续后续流程。')
    p.add_argument('--new-task', '-n', action='store_true',
                   help='强制从头重新翻译：删除本地已翻译视频、segments 目录和 .vt_task_id 文件，'
                        '在服务端创建全新任务。用于需要完全重跑的场景。')
    p.add_argument('--edit-rerun', '-e', action='store_true',
                   help='编辑重跑模式：检测本地编辑（改ASR/改翻译/替换合成音频/删语种/删mp3/删txt），'
                        '上传修改的文件并删除服务端对应的下游产物，服务端跳过ASR直接从翻译开始。'
                        '要求服务端已有该任务的运行记录。')

    args = p.parse_args()

    # 解析输入路径
    video_paths = [Path(p) for p in args.inputs]
    video_paths = [p for p in video_paths if p.exists()]
    if not video_paths:
        print("未找到有效的输入文件")
        sys.exit(1)

    # 检查每个视频是否在独立目录中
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
        print('请将每个视频移到独立的子目录中，避免翻译中间文件互相覆盖。')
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
            # ── 基本模式预置参数 ──
            detect_nonverbal_and_singing=args.detect_nonverbal_and_singing,
            extract_residual_noise=args.extract_residual_noise,
            denoise=args.denoise,
            asr_mode="basic",               # 基本模式使用 ASR 自带说话人切分
            tts_speaker_mode=args.tts_speaker_mode,
            translation_models=args.translation_models,
            extra_translation_guideline=args.extra_translation_guideline,
            # ── 工作流参数 ──
            stop_after_translation=args.stop_after_translation,
            new_task=args.new_task,
            edit_rerun=args.edit_rerun,
            keep_server_files=os.environ.get('VT_KEEP_SERVER_FILES') == '1',
            final_lufs=args.final_lufs,
            lipsync=args.lipsync,
            subtitle_mode=args.subtitle_mode,
            lipsync_clear_cache=args.lipsync_clear_cache,
            lipsync_reanalyze=args.lipsync_reanalyze,
            lipsync_face_ratio=args.lipsync_face_ratio,
            # Basic 单人入口分析压缩短边 256（正常/完整入口维持默认 480）
            compress_target_short_side=256,
            burn_logo=args.burn_logo,
            burn_logo_image=args.burn_logo_image,
            burn_logo_corner=args.burn_logo_corner,
            burn_logo_hold=999999.0 if args.burn_logo_static else 60.0,
            burn_logo_pop=not args.burn_logo_static,
        )
    except KeyboardInterrupt:
        print("\n\n用户取消，视频翻译流程已中断。")
        sys.exit(130)
    except ClientFatalError as e:
        # 显式开关失约 = 硬中断：与 video_translate.main 同形态
        # （>>> ERROR: {code} | {message} + 非零退出），不降级继续
        print(f"{CLIENT_VISIBLE_LOG_PREFIX} ERROR: {e.code} | {e.message}")
        print("错误代码说明请参考: 错误代码说明.md")
        sys.exit(1)
    except Exception as e:
        print(f"错误: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
