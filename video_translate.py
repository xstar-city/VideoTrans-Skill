#!/usr/bin/env python3
"""开源版视频翻译入口：本地提取音频 -> 远程翻译 -> 本地视频音轨替换。

与 audio_translate.py 的纯远程调用模式不同，视频翻译采用
"本地视频操作 + 远程音频翻译" 的混合架构，避免上传大视频文件。

调用链：
    video_translate.py
      ├── Step 1: extract_audio_ffmpeg()         # 本地 ffmpeg
      │           # -v / --lipsync / --subtitle-mode 任一开启：compress_video_for_upload() 压缩上传
      ├── Step 1.5: 字幕预分析（--subtitle-mode 任一模式；默认关）——压缩视频远程 analyze →
      │           segments/subtitle/ 计划/源 SRT/风格元数据（显式 --subtitle-mode
      │           失约即硬中断不降级；零检出仍降级）
      ├── Step 2: audio_translate.main()         # 直接调用（同进程，非 subprocess；
      │           经 resolve_server 解析服务端地址，云端调度器/--local 均在此解析）
      ├── Step 3: mux_audio_into_video()         # 本地 ffmpeg（视频画面不做任何伸缩）
      │           # 默认打品牌水印：避让选角 + 60s 循环 + 弹出动画；--no-burn-logo 关闭、
      │           # --burn-logo-corner 指定/避让选角、--burn-logo-static 旧行为整片常亮、--burn-logo-image 自定义图
      ├── Step 3.5: 字幕替换（--subtitle-mode erase-replace / replace 单开；双开由 Step 4 承载）——
      │           erase-replace：源网格直切字幕段 → 远程擦除原字幕 → 逐语言三段式装配
      │           （concat 基底+擦除段替换 → 贴字 → 混音）→ `_sub` 成片；
      │           replace：跳过擦除，基底直接贴字 → `_sub` 成片（原字幕不擦除）
      └── Step 4: lipsync（可选）—— 压缩视频远程分析（归属计划）→
                  逐 span HD 片段远程生成口型片段 → 本地装配 _lipsync 成片
                  （--subtitle-mode 为 replace/erase-replace 且字幕计划有效时走
                  并集容器：切容器→容器级擦除→逐容器逐语言生成→装配；否则
                  现行 span 路径）

    recognize 模式只到 Step 2 为止（source.srt 供服务端 ASR 联合校准），
    不产出字幕成片、不擦除原字幕。

    并行编排（用户 2026-12-09 拍板）：Step 2 完成后，Step 3 成片烧录（本地
    CPU 旁路）与 Step 4 口型分析（远程 GPU 串行队列）并行墙钟交错，产物与
    串行版等价；详见 process_video_pipeline / _run_lipsync_parallel 与
    服务端/Docs/后期链并行编排说明.md。远程阶段仍严格串行（服务端 409 一对一）。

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
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path


from Common.asr_languages import ALL_ASR_LANGUAGE_CODES
from Common.config import (
    ASR_DIRNAME,
    CLIENT_VISIBLE_LOG_PREFIX,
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
    detect_nvenc_encoder,
    extract_audio_ffmpeg,
    mux_audio_into_video,
)
import lipsync_units as lsu
import subtitle_union as subu
from logo_vision_select import select_logo_corner
from remote_client import resolve_server
import scheduler_client


# 品牌水印 logo 资产路径（默认水印图：透明底白标 + 描边 + 投影）
BRAND_LOGO_PATH = Path(__file__).resolve().parent / "assets" / "brand" / "videotrans_logo_white_shadow.png"

# 客户端本地字幕字体目录（贴字渲染用；字体包不入库，部署方放置——缺失时
# 本语言跳过贴字并告警，装配照常出片）
FONTS_DIR = Path(__file__).resolve().parent / "fonts"

# 双开并集阶段命名族（与服务端 subtitle_stage.py / B 链产物对齐；客户端本地
# 定义，不 import 服务端常量）
_RENDER_READY_SRT_FILENAME = "render_ready.srt"
_SUBTITLE_ERASE_RESULT_FILENAME = "subtitle-erase-result.json"
_SUBTITLE_CLIPS_MAP_FILENAME = "subtitle-clips-map.json"
# 生成输入类别凭据（纯客户端 sidecar，不上传不同步）：记录每个口型版容器
# 上次生成所用输入是「erased（擦除成功容器）」还是「original（原容器）」
_UNION_INPUTS_FILENAME = "union-inputs.json"
# 服务端上传容器文件名形态（{video}_u{NN}_hd.<容器后缀>）：清理旧任务残留
_UNION_CONTAINER_NAME_RE = re.compile(r"_u\d{2,}_hd\.[^.]+$")

# 字幕模式枚举（--subtitle-mode 三语义）：replace=预分析+贴字（不擦除原字幕）、
# erase-replace=预分析+擦除原字幕+贴字、recognize=仅预分析产出 source.srt 供
# ASR 联合校准。判定统一收口，避免散落字符串比较。
_SUBTITLE_MODE_CHOICES = ('replace', 'erase-replace', 'recognize')
_SUBTITLE_MODE_REPLACES = ('replace', 'erase-replace')


def _sub_mode_active(mode: str | None) -> bool:
    """任一字幕模式显式开启（三模式均跑 OCR 预分析）。"""
    return mode is not None


def _sub_mode_replaces(mode: str | None) -> bool:
    """进入字幕替换链（贴字）的模式：replace / erase-replace。"""
    return mode in _SUBTITLE_MODE_REPLACES


def _sub_mode_erases(mode: str | None) -> bool:
    """需远程擦除原字幕的模式：仅 erase-replace。"""
    return mode == 'erase-replace'


def _lipsync_compress_short_side(compress_target_short_side: int,
                                 subtitle_mode: str | None) -> int:
    """口型分析压缩件有效短边：镜像 Step 1 压缩口径矩阵（--subtitle-mode
    激活时 720 优先，否则入口传入值：正常/完整 480、Basic 256）。"""
    return 720 if _sub_mode_active(subtitle_mode) else compress_target_short_side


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


# ============================================================
# 后期链并行协调（Step 3 成片烧录与 Step 4 口型分析/字幕擦除重叠）
# ============================================================
# 用户 2026-12-09 拍板：Step 2 完成后，本地 CPU 旁路（Step 3 mux 烧录 +
# 字幕段本地切分/装配）与远程 GPU 串行队列（口型分析 → 字幕擦除 → 逐 span
# 生成）并行墙钟交错，产物与串行版逐字节等价，总墙钟缩短≈重叠量。远程阶段
# 仍严格串行（服务端 max_concurrent_tasks=1，第二并发 409 天然充当 GPU 队列）。

# 分支执行成功返回本占位常量；失败返回 _BranchError（见下）——
# KeyboardInterrupt 除外，一律交 future 原样上抛（取消链路不在此层改写）。
_BRANCH_OK = None


class _BranchError:
    """并行分支失败的聚合载体：保留原异常与堆栈串，供主线程在 join 后
    按原失败语义（警告并继续 / ClientFatalError 硬中断 / 其它上抛）统一处置。

    在工作线程里不裸抛非取消异常——异常只停在裸 future 里会被静默丢弃，
    等价于「分支失败被误判成功」，违反「失败不静默」纪律。故非取消异常
    全部收回本对象，主线程 join 时按 except 原来的分支顺序重放语义。
    """

    __slots__ = ("exc", "traceback_text")

    def __init__(self, exc: BaseException, traceback_text: str):
        self.exc = exc
        self.traceback_text = traceback_text

    def __repr__(self) -> str:  # 日志友好
        return f"_BranchError({type(self.exc).__name__}: {self.exc})"


def _run_branch_capturing(body):
    """在线程里跑 body()，把结果归一为 None / _BranchError。

    KeyboardInterrupt 不在本层吞：交 ThreadPoolExecutor 的 future 原样上抛，
    主线程 _join_branch 时即按取消链路处理（本地 ffmpeg 子进程随进程退出
    终止、远程取消由阶段内部 _wait_remote_task / _run_remote_script 的
    Ctrl+C 处理器补发）。
    """
    import traceback as _tb
    try:
        body()
        return _BRANCH_OK
    except KeyboardInterrupt:
        raise
    except BaseException as e:  # noqa: BLE001 - 收全部非取消异常，join 后重放
        return _BranchError(e, _tb.format_exc())


def _join_branch(future):
    """等待单个并行分支结束并归一结果：成功/失败返回 None / _BranchError；
    KeyboardInterrupt 原样上抛。"""
    return future.result()


# ============================================================
# 客户端致命错误（显式开关失约 = 中断，不降级）
# ============================================================
# 用户 2026-12-08 拍板：显式 --subtitle-mode 的字幕链前置失约（服务不可达 /
# 分析失败 / 计划缺失或陈旧）必须硬中断整条管线，不得「警告并继续、翻译照
# 常进行」——当晚本机测试字幕服务容器被停，管线静默降级跑完才被看出成片没
# 换字幕。抛本异常后由入口统一走「>>> ERROR + 非零退出」，与 audio_translate
# 的服务端错误码体系同一出口形态。零检出（视频本无烧录字幕）属内容事实，
# 不在此列，仍降级。
CLIENT_ERROR_CODES = {
    'E_SUBTITLE': '字幕链前置失约（服务不可达 / 分析失败 / 计划缺失或陈旧），已中断不降级',
}


class ClientFatalError(RuntimeError):
    """客户端致命错误：携带错误代码，入口打印 `>>> ERROR: {code} | {msg}`
    后以非零码退出（复用 audio_translate 的客户端可见错误码口径）。"""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        self.message = message or CLIENT_ERROR_CODES.get(code, '')
        super().__init__(f"[{code}] {self.message}")


def _raise_subtitle_contract_error(detail: str):
    """显式 --subtitle-mode 字幕链前置失约 → 抛 ClientFatalError 中断管线。

    detail 须带底层异常原文（如 `Errno 101` / `NameResolutionError` / 服务端
    return_code），让用户一眼看出是哪个服务没起。
    """
    raise ClientFatalError(
        'E_SUBTITLE',
        f"显式 --subtitle-mode 的字幕链前置失败，已中断（不降级）：{detail}")


def _delete_task_id_marker(input_paths: list[Path], task_id_dir: Path | None) -> None:
    """删除失效（毒）task_id 标记文件，让后续上传自动新建任务。

    批量模式（task_id_dir 不为 None）只删 task_id_dir/.vt_task_id 一个；
    否则删各输入目录 .vt_task_id（去重，避免同目录重复删）。
    """
    from audio_translate import _get_task_id_marker
    targets = [input_paths[0]] if task_id_dir is not None else input_paths
    seen: set[Path] = set()
    for path in targets:
        marker = _get_task_id_marker(path, task_id_dir)
        if marker in seen:
            continue
        seen.add(marker)
        try:
            if marker.exists():
                marker.unlink()
        except OSError as e:
            print(f"[警告] 无法删除失效任务标记 {marker}: {e}")


def build_lipsync_output_path(out_video: Path) -> Path:
    """构建口型成片路径：在翻译成片 stem 后追加 `_lipsync`，恒为 `.mp4`。

    宪法原则 4 定名 `{stem}_translated_{lang}_lipsync.mp4`：装配成片由
    本地 ffmpeg 按 `.mp4` 写出，非 mp4 源（.mkv / .mov）不再沿用源后缀。
    批量扫描无需新增排除标记——stem 已含 `_translated_`
    （Common.config.PIPELINE_DERIVED_STEM_MARKERS 覆盖）。
    """
    return out_video.with_name(out_video.stem + "_lipsync.mp4")


def _lipsync_auto_refresh_outputs(video_data, target_codes) -> list:
    """编辑重跑的口型成片自动刷新清单（2026-12-12 用户裁决：长久机制）。

    编辑重跑时已存在的口型成片必须与最新音频保持同步（不留滞后交付物）：
    返回各视频×语言中实际存在的口型成片路径列表（空 = 无需自动刷新）。
    精准性由口型阶段内部既有幂等闸保证——归属计划复用、容器 mtime/输入
    凭据复用、装配幂等——无句级变更近零成本，有变更仅失效容器重生成。
    """
    outputs = []
    for video_path in video_data:
        for lang in target_codes:
            lipsync_out = build_lipsync_output_path(
                build_translated_output_path(video_path, video_path, lang))
            if lipsync_out.exists():
                outputs.append(lipsync_out)
    return outputs


def _lipsync_should_auto_refresh(lipsync: bool, edit_rerun: bool,
                                 outputs: list) -> bool:
    """是否隐式续开口型阶段（门控真值，纯函数便于离线测试）。

    三个条件同时成立才自动续开：编辑重跑（edit_rerun）、未显式 -l
    （lipsync=False；显式开启照常走原路径）、口型成片已存在（outputs 非空，
    口型成片不存在则不自动开口型，维持现状）。
    """
    return bool(outputs) and edit_rerun and not lipsync


def build_subtitle_output_path(out_video: Path) -> Path:
    """构建字幕替换成片路径：在翻译成片 stem 后追加 `_sub`，恒为 `.mp4`。

    产物与翻译成片并存（`{stem}_translated_{lang}_sub.mp4`），装配由本地
    ffmpeg 按 `.mp4` 写出；stem 已含 `_translated_`，批量扫描无需新增
    排除标记（PIPELINE_DERIVED_STEM_MARKERS 覆盖）。
    """
    return out_video.with_name(out_video.stem + "_sub.mp4")


# 静默心跳阈值（秒）：服务端连续无新输出达到该时长，客户端打一行心跳。
_SILENT_HEARTBEAT_SECONDS = 60.0
# 非「正在运行的阶段」的 >>> 行关键字：状态/收尾行不当作阶段名。
_HEARTBEAT_STAGE_EXCLUDE_KW = (
    '取消', '跳过', 'ERROR', 'WARN', '编辑重跑', '任务已', '完成')


def _heartbeat_stage_name(line: str) -> str | None:
    """从一行服务端输出中解析阶段名（`>>> <阶段名>`）；非阶段行返回 None。

    只认 `>>> ` 前缀的行，排除取消/跳过/ERROR/WARN/编辑重跑/任务已/完成
    等状态或收尾行（它们不是「正在运行」的阶段）；`|` 之后的技术明细剥掉，
    只留阶段名（如 `>>> 响度标准化 | 语言=en` → `响度标准化`）。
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
    计时并重新开放心跳，故下一段静默会再打。与 print、网络、看门狗完全解耦
    ——只读本地时钟，从不访问 total_lines/raw_total_lines，不影响 wait() 的
    活跃度超时判定。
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


def _wait_remote_task(client, task_id: str) -> dict:
    """等待远程任务完成；Ctrl+C 通知服务端取消后原样上抛（130 链路）。"""
    last_line = 0
    heartbeat = _SilentHeartbeat(task_id)

    def on_progress(status_info):
        """增量日志回调：照抄 audio_translate.py 的 stdout 打印口径 + 静默心跳。"""
        nonlocal last_line
        stdout = status_info.get("stdout", "")
        if stdout:
            print(stdout, end='', flush=True)
            heartbeat.feed(stdout)
        last_line = status_info.get("total_lines", last_line)
        # 静默心跳：服务端连续无新输出时的展示层提示。纯本地打印，不参与
        # wait() 的活跃度看门狗（后者只认服务端 raw_total_lines 增长）。
        hb_line = heartbeat.heartbeat_line()
        if hb_line:
            print("\n" + hb_line, flush=True)

    try:
        return client.wait(task_id, poll_interval=2.0, on_progress=on_progress)
    except KeyboardInterrupt:
        # 通知服务端取消（尽力），否则节点上留占 GPU 的孤儿任务
        print(f"\n中断信号收到，正在取消服务端远程阶段任务 {task_id}...")
        try:
            client.cancel(task_id)
            print("  服务端任务已请求取消")
        except Exception as e:
            print(f"  [警告] 取消请求失败: {e}")
        # 调度器侧任务取消（排队撤销需求/已分配转取消中）；无调度会话（--local）静默
        try:
            scheduler_client.cancel_active_job()
        except Exception:
            pass
        print(f"  task_id={task_id} 已保存，重跑可恢复。")
        raise


def _run_remote_script(client, script_name: str, script_args: list[str],
                       task_id: str, label: str, *,
                       ok_codes: tuple[int, ...] = (0,)) -> None:
    """执行远程阶段脚本（如 lipsync_stage.py / subtitle_stage.py）并等待成功；
    失败抛 RuntimeError（由调用方重试/告警）。

    ok_codes：视为成功的返回码集合。默认仅 0；部分成功有独立返回码的阶段
    （如字幕容器批量抹除的 8 = 部分容器失败）可用它避免整命令判失败，
    失败明细由调用方读对账文件处理。

    Ctrl+C 在 run 与 wait 两个阶段都通知服务端取消：run 已在服务端启动
    脚本、客户端尚未进入 wait 的窗口内中断时，同样要取消服务端任务，
    否则节点上留孤儿任务占 GPU（409 一对一约束还会阻塞后续请求）。
    """
    try:
        client.run(script_name, script_args, task_id=task_id)
    except KeyboardInterrupt:
        print(f"\n中断信号收到，正在取消服务端任务 {task_id}...")
        try:
            client.cancel(task_id)
            print("  服务端任务已请求取消")
        except Exception as e:
            print(f"  [警告] 取消请求失败: {e}")
        # 调度器侧任务取消（排队撤销需求/已分配转取消中）；无调度会话（--local）静默
        try:
            scheduler_client.cancel_active_job()
        except Exception:
            pass
        raise
    final_status = _wait_remote_task(client, task_id)
    return_code = final_status.get("return_code")
    if final_status.get("status") != "done" or \
            (return_code is not None and return_code not in ok_codes):
        raise RuntimeError(
            f"{label}未成功（status={final_status.get('status')}, "
            f"return_code={return_code}）"
        )


def _lipsync_try_download(client, task_id: str, remote_path: str,
                          local_path: Path) -> bool:
    """尽力下载报告类文件；成功返回 True，失败仅告警（不影响产物交付与失败归类）。

    成功与失败分支都调用：口型服务判「无合格说话区间」等情形只有报告里的拒因。
    分析执行整体失败时远端无报告（404 走提示分支，不算警告）。
    返回值供失败路径清理决策：报告已下载到本地才允许删远端份。
    """
    try:
        client.download(task_id, remote_path, local_path=local_path)
        print(f"  质量报告已保存: {local_path.name}")
        return True
    except Exception as e:
        status_code = getattr(getattr(e, "response", None), "status_code", None)
        if status_code == 404:
            # 分析执行整体失败时远端无报告（脚本崩溃/服务不可达都到不了写报告那步），
            # 属预期缺失，提示即可；「无合格说话区间」拒因场景脚本正常收尾、报告存在，不走本分支
            print("  [提示] 质量报告不存在（分析未产出报告，不影响口型产物）")
        else:
            print(f"  [警告] 质量报告下载失败（不影响口型产物）: {e}")
        return False


def _atomic_download(client, task_id: str, remote_path: str,
                     local_path: Path) -> None:
    """产物原子下载：先落 `.part` 临时名，成功后 rename 到最终路径。

    remote_client.download 直写最终路径，流中断会留半截文件——片段/计划/
    字幕产物的幂等体系只看 mtime，半截文件会被误判已生成，因此各阶段
    产物类下载（plan / 口型片段 / 字幕计划与源字幕）统一走本包装；
    报告类尽力下载不在此列。
    """
    part_path = local_path.with_name(local_path.name + '.part')
    try:
        client.download(task_id, remote_path, local_path=part_path)
        part_path.replace(local_path)
    finally:
        # replace 成功后 part 已不存在；失败/中断时清掉半截临时件
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass


def _lipsync_remote_rel(dest_dir: str, *parts: str) -> str:
    """服务端 workspace 相对路径：{dest_dir}/segments/... 拼接。"""
    return "/".join([dest_dir, "segments", *parts])


def _lipsync_prepare_plan(client, task_id: str, dest_dir: str,
                          video_path: Path, segments_dir: Path,
                          use_gpu: bool, *,
                          force_reanalyze: bool = False,
                          lipsync_face_ratio: float = 0.12,
                          compress_target_short_side: int = 480) -> tuple[dict, list[dict]]:
    """4a：归属计划就绪（合法复用 / 陈旧重分析），返回 (plan, spans)。

    plan 陈旧判定（由本侧判定，口型服务不负责）：压缩视频 md5 +
    ASR 句窗指纹 + 分析口径版本 + 脸高占比门覆盖值 与存档 sidecar 比对，
    任一不符即重跑 analyze；重分析后 span 序号全部重派生，旧切片与片段
    全量作废。force_reanalyze=True（--lipsync-reanalyze）跳过复用判定强制
    重分析。lipsync_face_ratio = 本次分析发送且入档的脸高占比门覆盖值；
    compress_target_short_side = 现场重压回退的短边（调用方按压缩口径矩阵
    裁决后的有效值）。
    """
    windows, warnings = lsu.parse_asr_windows(segments_dir / ASR_DIRNAME)
    for w in warnings:
        print(f"  [警告] ASR 句窗解析: {w}")
    if not windows:
        raise RuntimeError("ASR 句窗为空（segments/ASR 无有效 txt），无法口型分析")

    plan_file = lsu.plan_path(segments_dir)
    plan, plan_err = lsu.load_plan(plan_file)
    if plan is None:
        print(f"  归属计划不可用: {plan_err}")
    meta = lsu.load_plan_meta(lsu.plan_meta_path(segments_dir))

    compressed_path = build_compressed_upload_path(video_path)
    if not compressed_path.exists() or \
            compressed_path.stat().st_mtime < video_path.stat().st_mtime:
        # 原视频同名替换后压缩件重生成（mtime 口径与 HD 切片一致）——
        # 旧压缩件贴新视频会让 md5 陈旧判据失真
        print(f"压缩视频缺失或旧于原视频，现场压缩: {compressed_path.name}...")
        compress_video_for_upload(
            video_path, compressed_path,
            target_short_side=compress_target_short_side, use_gpu=use_gpu)
    compressed_md5 = lsu.compute_file_md5(compressed_path)

    if force_reanalyze:
        reason = '--lipsync-reanalyze 手动重分析'
    else:
        reason = lsu.plan_staleness_reason(
            plan, meta, compressed_md5, lsu.asr_windows_fingerprint(windows),
            face_height_ratio=lipsync_face_ratio)
    if reason is None:
        # plan 合法复用（原声未变 ⇒ 归属不重算）：
        # 刷新服务端 plan 副本供 generate 使用（幂等，同内容覆盖）
        client.upload(plan_file, task_id=task_id,
                      dest_path=_lipsync_remote_rel(
                          dest_dir, lsu.LIPSYNC_DIRNAME, lsu.PLAN_FILENAME))
        return plan, plan["spans"]

    print(f"归属计划需重新分析（{reason}）: {video_path.name}")
    remote_video = f"{dest_dir}/{video_path.name}"
    remote_report = _lipsync_remote_rel(
        dest_dir, lsu.LIPSYNC_DIRNAME, lsu.PLAN_REPORT_FILENAME)
    print(f"上传压缩视频做口型分析: {compressed_path.name}...")
    client.upload(compressed_path, task_id=task_id, dest_path=remote_video)
    print(f"远程口型分析: {video_path.name}（归属链，GPU，约 1× 视频时长）...")
    try:
        _run_remote_script(
            client, "lipsync_stage.py",
            ["analyze", remote_video,
             "--face-height-ratio", str(lipsync_face_ratio)],
            task_id, "口型分析")
    except Exception:
        _lipsync_try_download(client, task_id, remote_report,
                              lsu.plan_report_path(segments_dir))
        raise
    # 先删旧 span 产物、全部删净才落新 plan/meta（顺序不能倒置）：任一
    # 删除失败按分析失败上抛、meta 不落——本地仍保持旧 plan + 旧 sidecar，
    # 原始失效原因继续成立，下轮自动重删重分析，杜绝「plan/meta 已更新而
    # 旧片段残留」被片段级幂等静默复用错位旧片段。成片覆盖记录 sidecar
    # 随批作废（计划失效全删语义，01/02；glob 视频目录全语言存量记录，
    # 不限本次 target_codes——历史语言成片同样不得带旧覆盖记录复用）
    coverage_sidecars = sorted(
        video_path.parent.glob("*_lipsync_coverage.json"))
    deleted, undeleted = lsu.delete_all_span_artifacts(
        segments_dir, coverage_sidecars=coverage_sidecars)
    if deleted:
        print(f"  旧口型切片/片段已作废 {len(deleted)} 个（plan 重分析，span 重派生）")
    if undeleted:
        preview = "、".join(f.name for f in undeleted[:10])
        if len(undeleted) > 10:
            preview = f"{preview} 等 {len(undeleted)} 个"
        raise RuntimeError(
            f"旧口型切片/片段删除失败 {len(undeleted)} 个"
            f"（本轮跳过、meta 未写入，下轮重删）: {preview}")

    _atomic_download(client, task_id, _lipsync_remote_rel(
        dest_dir, lsu.LIPSYNC_DIRNAME, lsu.PLAN_FILENAME), local_path=plan_file)
    print(f"  归属计划已保存: {plan_file}")
    _lipsync_try_download(client, task_id, remote_report,
                          lsu.plan_report_path(segments_dir))
    lsu.write_plan_meta(lsu.plan_meta_path(segments_dir), compressed_path,
                        windows, face_height_ratio=lipsync_face_ratio)

    plan, plan_err = lsu.load_plan(plan_file)
    if plan is None:
        raise RuntimeError(f"重新分析后 plan 仍不可读: {plan_err}")
    return plan, plan["spans"]


def _lipsync_cleanup_server_span(client, task_id: str, dest_dir: str,
                                 lang_dir_name: str, hd_slice: Path,
                                 clip_path: Path, *,
                                 keep_report: bool = False) -> None:
    """尽力删除服务端 span 临时件（归档瘦身；失败仅告警）。

    keep_report=True 时保留远端生成报告——本地未下载到拒因时不清除
    （失败路径的拒因不能被清理动作抹掉）。
    """
    remote_files = [
        _lipsync_remote_rel(dest_dir, lsu.LIPSYNC_DIRNAME, hd_slice.name),
        _lipsync_remote_rel(dest_dir, lang_dir_name, lsu.LIPSYNC_DIRNAME,
                            clip_path.name),
    ]
    if not keep_report:
        remote_files.append(_lipsync_remote_rel(
            dest_dir, lang_dir_name, lsu.LIPSYNC_DIRNAME,
            clip_path.name + ".report.md"))
    try:
        client.delete_files(task_id, remote_files)
    except Exception as e:
        print(f"  [警告] 服务端临时文件删除失败: {e}")


def _lipsync_upload_tts_files(client, task_id: str, dest_dir: str,
                              lang_dir_name: str,
                              tts_files: list[Path]) -> None:
    """幂等补传 TTS 分句到服务端语言目录（同内容覆盖保在场）。

    generate / generate_container 都从任务 workspace 的
    `segments/<语言>/<stem>.mp3` 取 TTS 分句，重跑形态下这些文件可能已被
    服务端 workspace 生命周期清掉（2026-12-09 E2E 实锤），故生成前逐个补传。
    本地缺失的句跳过上传不报错——「缺句显式报错」由服务端兜底（错误信息
    含缺失句的完整远端路径，客户端无需重复判）。列表按路径去重（容器形态
    相邻 span 常共用同一句，重复上传无意义）。
    """
    seen: set[str] = set()
    for tts in tts_files:
        key = str(tts)
        if key in seen:
            continue
        seen.add(key)
        if not tts.exists():
            continue
        client.upload(tts, task_id=task_id,
                      dest_path=f"{dest_dir}/segments/{lang_dir_name}/{tts.name}")


def _lipsync_generate_span(client, task_id: str, dest_dir: str, span: dict,
                           lang_dir_name: str, hd_slice: Path, clip_path: Path,
                           tts_files: list[Path], *,
                           keep_server_files: bool) -> None:
    """单次 span 生成：上传 HD 片段 + TTS 分句 → 远程 generate → 下载片段
    与报告 → 瘦身。

    TTS 分句幂等补传保在场（音频零上传的旧假设 2026-12-09 退役）：服务端
    语言目录音频在重跑形态下可能已被清，generate 从 workspace 自取会缺句
    报错，故逐个上传该 span 的本地 TTS 分句（同内容覆盖）。本地缺失的句
    跳过上传不报错，由服务端「缺句显式报错」兜底。出口帧数复核是口型服务
    段级帧账的客户端侧保险。
    """
    idx = span["index"]
    remote_hd = _lipsync_remote_rel(dest_dir, lsu.LIPSYNC_DIRNAME, hd_slice.name)
    remote_plan = _lipsync_remote_rel(dest_dir, lsu.LIPSYNC_DIRNAME,
                                      lsu.PLAN_FILENAME)
    remote_clip = _lipsync_remote_rel(dest_dir, lang_dir_name, lsu.LIPSYNC_DIRNAME,
                                      clip_path.name)

    client.upload(hd_slice, task_id=task_id, dest_path=remote_hd)
    _lipsync_upload_tts_files(
        client, task_id, dest_dir, lang_dir_name, tts_files)
    print(f"  远程生成口型片段 span{idx:02d}（GPU 串行）...")
    _run_remote_script(
        client, "lipsync_stage.py",
        ["generate", remote_hd, remote_plan, str(idx), lang_dir_name, remote_clip],
        task_id, f"口型片段 span{idx:02d} ")
    _atomic_download(client, task_id, remote_clip, local_path=clip_path)
    report_ok = _lipsync_try_download(client, task_id, remote_clip + ".report.md",
                                      lsu.span_report_path(clip_path))

    n_frames = lsu.count_video_frames(clip_path)
    if n_frames != span["n_frames"]:
        try:
            clip_path.unlink()
        except OSError:
            pass
        raise RuntimeError(
            f"口型片段帧数 {n_frames} != plan 声明 {span['n_frames']}")
    print(f"  口型片段已保存: {clip_path.name}（{n_frames} 帧）")

    # 归档瘦身：删服务端 HD 片段与产物；plan 与分析报告留档（供后续 span 与
    # 追溯）；生成报告已下载到本地才删远端份，未下载到则保留（拒因排查依据）
    if not keep_server_files:
        remote_files = [remote_hd, remote_clip]
        if report_ok:
            remote_files.append(remote_clip + ".report.md")
        try:
            client.delete_files(task_id, remote_files)
        except Exception as e:
            print(f"  [警告] 服务端临时文件删除失败: {e}")


def _span_slice_stale(hd_slice: Path, span: dict, video_path: Path,
                      target_wh: tuple[int, int]) -> bool:
    """HD 切片是否需重切：缺失 / 旧于原片 / 分辨率不符 / 帧数 != plan 声明。

    帧账契约要求 HD 切片帧数 == span 声明的 n_frames（与口型片段缓存判据
    一致），防不合规旧切片被复用、绕过 cut_hd_slice 的补帧复核。探测失败/
    帧数读不出视同不符重切。
    """
    if not hd_slice.exists() or hd_slice.stat().st_mtime < video_path.stat().st_mtime:
        return True
    try:
        hd_info = lsu.probe_video_stream(hd_slice)
        dims_ok = (hd_info['width'], hd_info['height']) == target_wh
        if hd_info['nb_frames'] > 0:
            frames = hd_info['nb_frames']
        else:
            frames = lsu.count_video_frames(hd_slice)
        return not (dims_ok and frames == span["n_frames"])
    except Exception:
        return True


def _span_clip_fresh(clip: Path, hd_slice: Path, tts_files: list[Path],
                     span: dict, target_wh: tuple[int, int]) -> bool:
    """片段级幂等：片段存在且新于 HD 切片与该 span 全部 TTS 分句、实际帧数
    与 plan 声明一致且分辨率 == 交付分辨率（防半截/损坏/异分辨率缓存被
    mtime 误判）即可跳过；探测失败视为不新鲜。"""
    if not (clip.exists() and hd_slice.exists()):
        return False
    if not (tts_files and all(t.exists() for t in tts_files)):
        return False
    if not (clip.stat().st_mtime > hd_slice.stat().st_mtime and
            clip.stat().st_mtime > max(t.stat().st_mtime for t in tts_files)):
        return False
    try:
        clip_info = lsu.probe_video_stream(clip)
        if clip_info['nb_frames'] > 0:
            frames = clip_info['nb_frames']
        else:
            frames = lsu.count_video_frames(clip)
        dims_ok = (clip_info['width'], clip_info['height']) == target_wh
        return frames == span["n_frames"] and dims_ok
    except Exception:
        return False


def _lipsync_process_language(client, task_id: str, dest_dir: str,
                              video_path: Path, segments_dir: Path,
                              plan: dict, spans: list[dict], code: str,
                              lang_dir_name: str, out_video: Path,
                              lipsync_out: Path, final_audio: Path, *,
                              target_wh: tuple[int, int],
                              logo_png: Path | None, logo_corner: str,
                              logo_hold: float, logo_fade: float,
                              logo_rest: float, logo_pop: bool,
                              keep_server_files: bool,
                              use_gpu: bool,
                              fullscreen_dropped: list | None = None
                              ) -> tuple[int, int, int]:
    """4b 逐 span 生成 + 4c 装配，返回 (生成数, 幂等跳过数, 失败数)。

    失败 span 重试一次后仍失败 → 该 span 保留原画面（装配按未覆盖区处理）；
    Ctrl+C 原样上抛。fullscreen_dropped 非 None（Basic 全屏过滤剔了窗，
    宪法原则 22）→ 成片级装配新鲜度复用旁路，按当前驱动窗强制重装
    （生成级切片/片段幂等不受影响）。
    """
    lang_segments = segments_dir / lang_dir_name
    gen = skipped_n = failed_n = 0
    covered: list[tuple[dict, Path]] = []

    # 原片尺寸探测一次：切片缩放仅当交付分辨率 != 原片尺寸时注入
    try:
        orig_info = lsu.probe_video_stream(video_path)
        orig_dims = (orig_info['width'], orig_info['height'])
    except Exception as e:
        print(f"[警告] 原片尺寸探测失败，HD 切片按交付分辨率缩放: {e}")
        orig_dims = None
    slice_scale_wh = target_wh if orig_dims != target_wh else None

    def _cut_span_slice(span: dict, hd_slice: Path) -> None:
        """按需切 HD 片段（先按 staleness 判据判定是否需要）。"""
        if _span_slice_stale(hd_slice, span, video_path, target_wh):
            print(f"  切 HD 片段 {hd_slice.name}"
                  f"（{span['n_frames']} 帧钉死）...")
            lsu.cut_hd_slice(video_path, span["t0"], span["n_frames"],
                             hd_slice, scale_wh=slice_scale_wh)

    def _slice_needed(next_span: dict, next_clip: Path,
                      next_tts: list[Path]) -> bool:
        """下一个 span 是否「会进非跳过路径且切片需切」——仅此时值得预切。

        若其片段在幂等闸会被跳过（_span_clip_fresh），或切片本就新鲜
        （_span_slice_stale 为假），预切无意义（前者还会扰动幂等 mtime 判定），
        直接跳过。
        """
        next_hd = lsu.hd_slice_path(
            segments_dir, video_path.stem, next_span["index"])
        if _span_clip_fresh(next_clip, next_hd, next_tts, next_span, target_wh):
            return False
        return _span_slice_stale(next_hd, next_span, video_path, target_wh)

    # 重叠点 3：span 流水线化——span N 在远程 generate（阻塞 GPU）时，本地
    # 用独立单线程工作池预切 span N+1 的 HD 切片，与远程期墙钟重叠。首个
    # span 的切片仍先行（进 generate 前同步切）；此后每个 span 进 generate 前
    # 先登记 N+1 的预切、generate 返回后 join 预切结果再用。预切失败只告警，
    # 该 span 进自身循环时按原 staleness 判据重切（失败不静默、不错跳）。
    prefetch_pool = ThreadPoolExecutor(max_workers=1,
                                       thread_name_prefix="span-prefetch")
    prefetch_future = None

    def _join_prefetch() -> None:
        """等待在飞行的预切结束（吞掉其异常——预切失败由后续按需重切兜底）。"""
        nonlocal prefetch_future
        if prefetch_future is not None:
            try:
                prefetch_future.result()
            except KeyboardInterrupt:
                raise
            except Exception as e:
                print(f"  [提示] 预切 HD 片段失败（本 span 将按需重切）: {e}")
            prefetch_future = None

    def _schedule_prefetch(next_span: dict, next_clip: Path,
                           next_tts: list[Path]) -> None:
        """登记下一个 span 的切片预切（若确有需要）；清掉上一轮残留。"""
        nonlocal prefetch_future
        _join_prefetch()
        if not _slice_needed(next_span, next_clip, next_tts):
            return
        next_hd = lsu.hd_slice_path(
            segments_dir, video_path.stem, next_span["index"])

        def _do_cut():
            if _span_slice_stale(next_hd, next_span, video_path, target_wh):
                print(f"  [预切] HD 片段 {next_hd.name} 与远程生成并行...")
                lsu.cut_hd_slice(video_path, next_span["t0"],
                                 next_span["n_frames"], next_hd,
                                 scale_wh=slice_scale_wh)

        prefetch_future = prefetch_pool.submit(_do_cut)

    try:
        for pos, span in enumerate(spans):
            idx = span["index"]
            hd_slice = lsu.hd_slice_path(segments_dir, video_path.stem, idx)
            clip = lsu.span_clip_path(segments_dir, lang_dir_name, out_video.stem, idx)
            tts_files = [lang_segments / f"{s}.mp3" for s in span["stems"]]

            # 本 span 若用得上自己的切片，先确保预切（上一轮为它登记的）已
            # 落地；随即把在飞行预切收掉，再判定幂等（用最终切片状态）。
            _join_prefetch()

            # 片段级幂等：片段新于其 HD 切片与该 span 全部 TTS 分句、且实际
            # 帧数与 plan 声明一致且分辨率 == 交付分辨率即跳过；缺失/过期/
            # 帧数或分辨率不符 → 重做（判据见 _span_clip_fresh）
            if _span_clip_fresh(clip, hd_slice, tts_files, span, target_wh):
                skipped_n += 1
                covered.append((span, clip))
                # 幂等跳过、不进远程生成：登记下一个 span 的预切（无重叠可蹭，
                # 但预切本身仍减少后续等待；如无需预切则内部直接返回）
                if pos + 1 < len(spans):
                    nxt = spans[pos + 1]
                    _schedule_prefetch(
                        nxt,
                        lsu.span_clip_path(segments_dir, lang_dir_name,
                                           out_video.stem, nxt["index"]),
                        [lang_segments / f"{s}.mp3" for s in nxt["stems"]])
                continue
            if clip.exists() and hd_slice.exists():
                print(f"  [提示] 缓存片段帧数/分辨率与 plan/交付分辨率不符，"
                      f"重新生成: {clip.name}")

            for attempt in (1, 2):  # 失败重试一次
                try:
                    _cut_span_slice(span, hd_slice)
                    if attempt == 2:
                        print(f"  [重试] span{idx:02d} 第 2 次尝试...")
                    # 重叠点 3：进远程 generate 前登记下一个 span 的预切——
                    # generate 阻塞在 GPU 期时，预切线程在本机并行切下一个切片
                    if pos + 1 < len(spans) and attempt == 1:
                        nxt = spans[pos + 1]
                        _schedule_prefetch(
                            nxt,
                            lsu.span_clip_path(segments_dir, lang_dir_name,
                                               out_video.stem, nxt["index"]),
                            [lang_segments / f"{s}.mp3" for s in nxt["stems"]])
                    _lipsync_generate_span(
                        client, task_id, dest_dir, span, lang_dir_name, hd_slice,
                        clip, tts_files, keep_server_files=keep_server_files)
                    gen += 1
                    covered.append((span, clip))
                    # generate 结束，join 本轮预切（下一个 span 用的切片落地）
                    _join_prefetch()
                    break
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    if attempt == 2:
                        print(f"[警告] 口型片段失败 span{idx:02d}（{e}）"
                              f"——装配时保留原画面")
                        failed_n += 1
                        if not keep_server_files:
                            # 失败路径先尽力下载生成报告（显式失败必须可见，
                            # 拒因只在报告里）：下载成功才允许清理远端
                            # 报告，未下载到则保留
                            report_ok = _lipsync_try_download(
                                client, task_id,
                                _lipsync_remote_rel(
                                    dest_dir, lang_dir_name, lsu.LIPSYNC_DIRNAME,
                                    clip.name + ".report.md"),
                                lsu.span_report_path(clip))
                            _lipsync_cleanup_server_span(
                                client, task_id, dest_dir, lang_dir_name,
                                hd_slice, clip, keep_report=not report_ok)
                    else:
                        print(f"  [提示] span{idx:02d} 第 1 次尝试失败（{e}），重试一次")
    except KeyboardInterrupt:
        raise
    finally:
        # 收尾：任何退出路径（正常/异常/Ctrl+C）都收掉在飞行预切，避免线程
        # 残留跑本地 ffmpeg。取消时本地 ffmpeg 子进程随进程中断终止。
        try:
            prefetch_pool.shutdown(wait=True)
        except KeyboardInterrupt:
            pass

    # ── 4c 装配（客户端装配，音轨永不拼接）─────────
    # 空覆盖边界：全屏过滤剔窗后全部驱动窗生成失败时照常装配（零口型片段
    # = 全片原画面基底 + 配音整轨，原则 18 无产物兜底同语义）并落空覆盖
    # 记录；与过滤无关的空覆盖维持既有「跳过装配保留旧产物」行为。
    if not covered and not fullscreen_dropped:
        if failed_n:
            print(f"[警告] 全部口型片段生成失败，跳过装配（保留旧产物/原画面）")
        return gen, skipped_n, failed_n

    n_total = (plan.get("analysis") or {}).get("n_total_frames")
    if not isinstance(n_total, int) or n_total <= 0:
        print("[警告] plan 缺少总帧数（analysis.n_total_frames），跳过装配")
        return gen, skipped_n, failed_n

    span_clips = [c for _, c in covered]
    span_frames = [(s["f0"], s["f1"]) for s, _ in covered]
    if not covered:
        print(f"  [警告] 全屏过滤后无可用口型片段，按纯原画面装配: "
              f"{lipsync_out.name}")

    # 装配幂等：产物新于 plan + 全部片段 + final.mp3 + 原视频（+ logo 资产
    # 文件）且分辨率 == 交付分辨率且覆盖记录与本次覆盖集一致才跳过（原则
    # 15 同源：覆盖记录缺失或不一致一律重装，旧版无记录产物自然重装一次）
    if lipsync_out.exists():
        ref_files = [lsu.plan_path(segments_dir), video_path, final_audio,
                     logo_png] + span_clips
        ref_files = [f for f in ref_files if f is not None and f.exists()]
        if lipsync_out.stat().st_mtime > max(
                f.stat().st_mtime for f in ref_files):
            try:
                out_info = lsu.probe_video_stream(lipsync_out)
                dims_ok = (out_info['width'], out_info['height']) == target_wh
            except Exception:
                dims_ok = False  # 探测失败视同不符重装配
            if dims_ok:
                if lsu.coverage_record_matches(lipsync_out, span_frames):
                    print(f"  装配产物已新于全部输入且分辨率一致，跳过: "
                          f"{lipsync_out.name}")
                    return gen, skipped_n, failed_n
                if fullscreen_dropped:
                    print(f"  [提示] 全屏过滤使覆盖范围变化，成片按当前驱动窗"
                          f"强制重装: {lipsync_out.name}")
                else:
                    print(f"  [提示] 成片覆盖记录缺失或不一致，重装: "
                          f"{lipsync_out.name}")
            else:
                print(f"  [提示] 装配产物分辨率与交付分辨率不符，重新装配: "
                      f"{lipsync_out.name}")

    for attempt in (1, 2):  # 装配失败重试一次，仍失败保留旧产物
        print(f"  装配口型成片: {lipsync_out.name}"
              f"（{len(span_clips)}/{len(spans)} span 覆盖，单次 ffmpeg）...")
        reason = lsu.assemble_lipsync_video(
            video_path, final_audio, span_clips, span_frames, n_total,
            lipsync_out,
            target_wh=target_wh,
            logo_png=logo_png, logo_corner=logo_corner, logo_hold=logo_hold,
            logo_fade=logo_fade, logo_rest=logo_rest, logo_pop=logo_pop,
            use_gpu=use_gpu)
        if reason is None:
            print(f"  口型成片已保存: {lipsync_out}")
            try:
                lsu.write_assembly_coverage(lipsync_out, span_frames)
            except Exception as e:
                print(f"  [警告] 覆盖记录落盘失败（下轮将重装）: {e}")
            return gen, skipped_n, failed_n
        print(f"  [装配失败·第 {attempt} 次] {reason}")
    print(f"[警告] 装配两次失败，保留旧产物: {lipsync_out.name}")
    return gen, skipped_n, failed_n + 1


# ── 双开并集（字幕∪口型，容器进出）────────────────────────────
# 模式判断只在本层（客户端编排）：两服务薄壳按自身契约收容器/窗，互不感知
# 「双开」。装配 = 三件现有函数组合（build_cover_pieces/build_concat_filter
# → burn_subtitles → mux_audio_into_video），不写新滤镜链。

def _union_container_reuse_ok(container: Path, component: dict,
                              video_path: Path,
                              target_wh: tuple[int, int]) -> bool:
    """本地并集容器可复用判据：存在、不旧于原片、帧数==分量声明、分辨率==交付。"""
    if not container.is_file() or \
            container.stat().st_mtime < video_path.stat().st_mtime:
        return False
    try:
        info = lsu.probe_video_stream(container)
    except Exception:
        return False
    frames = info['nb_frames'] or lsu.count_video_frames(container)
    return frames == component['n_frames'] and \
        (info['width'], info['height']) == target_wh


def _union_clear_remote_containers(client, task_id: str,
                                   remote_sub_dir: str) -> None:
    """清理服务端旧上传容器（上次中断/改计划残留）。

    erase_batch_containers 对「容器目录 vs 容器清单」严格一一对应，旧残留
    会被显式拒单；这里先尽力删除同名族视频文件（仅 `*_u{NN}_hd.*`）。
    """
    try:
        listing = client.list_files(task_id, sub_dir=remote_sub_dir)
    except Exception as e:
        print(f"  [警告] 服务端容器目录列举失败（跳过清理）: {e}")
        return
    stale = [f"{remote_sub_dir}/{item['name']}"
             for item in listing.get('items', [])
             if item.get('type') != 'dir'
             and _UNION_CONTAINER_NAME_RE.search(item.get('name', ''))]
    if not stale:
        return
    try:
        client.delete_files(task_id, stale)
        print(f"  已清理服务端旧上传容器 {len(stale)} 个")
    except Exception as e:
        print(f"  [警告] 服务端旧上传容器清理失败: {e}")


def _union_erase_all_done(segments_dir: Path, video_stem: str) -> bool:
    """上次容器级擦除是否全部成功（擦除结果凭据）。

    期望容器 = 并集清单（union-manifest.json）中 has_segments 分量的上传
    容器 `{stem}_u{NN:02d}_hd`（与 subu.container_hd_path 生成端一致）。
    对账 json（subtitle-erase-result.json）按 clip_file 去后缀比对容器名：
    全部期望容器 state=='done' 且 output 非空才判就绪；清单缺失 / 对账
    缺失 / 解析失败 / 期望容器缺失或非 done / 对账里任一条目非 done →
    False。空期望集（纯口型容器无擦除）→ True。
    """
    try:
        manifest = json.loads(subu.union_manifest_path(segments_dir)
                              .read_text(encoding='utf-8'))
        if not isinstance(manifest, dict):
            return False  # 清单顶层非对象：按损坏处理
        expected: set[str] = set()
        for comp in manifest.get('components') or []:
            if not comp.get('has_segments'):
                continue
            idx = comp.get('index')
            if not isinstance(idx, int):
                return False
            expected.add(subu.container_hd_path(
                segments_dir, video_stem, idx).stem)
    except Exception:
        return False  # 清单缺失/损坏：无「已擦除」凭据
    if not expected:
        return True  # 纯口型容器：无擦除环节
    result_path = (segments_dir / subu.SUBTITLE_DIRNAME /
                   _SUBTITLE_ERASE_RESULT_FILENAME)
    try:
        payload = json.loads(result_path.read_text(encoding='utf-8'))
        if not isinstance(payload, dict):
            return False  # 对账顶层非对象：按解析失败处理
        done: set[str] = set()
        for entry in payload.get('containers') or []:
            if not isinstance(entry, dict):
                return False  # 条目非对象：按解析失败处理
            clip_file = entry.get('clip_file')
            if not clip_file:
                return False  # 条目缺 clip_file：视同解析失败
            # 对账里任一非 done 条目（含不在期望集的）即判未就绪
            if entry.get('state') != 'done' or not entry.get('output'):
                return False
            done.add(Path(clip_file).stem)
    except Exception:
        return False  # 对账缺失/解析失败：判未就绪
    return expected.issubset(done)


def _union_products_ready(video_path: Path, segments_dir: Path, plan: dict,
                          spans: list[dict], target_codes: list[str],
                          target_wh: tuple[int, int],
                          logo_png: Path | None) -> bool:
    """全部目标语言的并集成片是否已就绪（免重复切容器/擦除/生成）。

    判定：该语言翻译成片存在且并集成片存在、mtime 新于计划/字幕计划/
    风格元数据/渲染就绪 SRT/原片/final.mp3/logo 与现存容器、分辨率与总
    帧数符合交付口径、覆盖记录与预期覆盖一致，且上次容器级擦除全部成功
    （擦除结果凭据，防「某容器擦除失败 → 这次成功」被 mtime 闸误判已就
    绪永远跳过）。预期覆盖 = 字幕段 ∪ 当前驱动窗推导的全部并集分量帧域
    （compute_union_components 纯本地计算，不先走 _union_prepare 的切容
    器/上传/擦除重活）；覆盖记录缺失或不一致（Basic 全屏过滤剔窗、旧版
    无记录产物等覆盖变化场景）一律视为未就绪，宁重算不错跳（原则 15 同
    源）。翻译成片缺失的语言本次无工作，不计为「未就绪」。
    """
    n_total = (plan.get('analysis') or {}).get('n_total_frames')
    if not isinstance(n_total, int) or n_total <= 0:
        return False
    # 预期覆盖推导失败（sub_plan 缺失/零检出/帧域闸异常等）不在此裁决：
    # 返回 False 交 _union_prepare 走既有退化/失约路径
    try:
        sub_plan, _err = subu.load_subtitle_plan(subu.plan_path(segments_dir))
        if not (sub_plan.get('segments') or []):
            return False
        expected = sorted(
            [int(c['f0']), int(c['f1'])]
            for c in subu.compute_union_components(sub_plan, spans, n_total))
    except Exception:
        return False
    erase_done = _union_erase_all_done(segments_dir, video_path.stem)
    if not erase_done:
        # 首轮无任何凭据时不提示（避免误导）；有上一轮痕迹才提示重试
        if subu.union_manifest_path(segments_dir).is_file() or \
                (segments_dir / subu.SUBTITLE_DIRNAME /
                 _SUBTITLE_ERASE_RESULT_FILENAME).is_file():
            print("[提示] 上次擦除未全部成功，本次重试")
    plan_file = lsu.plan_path(segments_dir)
    sub_plan_file = subu.plan_path(segments_dir)
    style_meta = subu.style_meta_path(segments_dir)
    containers = sorted(subu.subtitle_dir(segments_dir).glob('*_u*_hd.*'))
    any_work = not erase_done
    for code in target_codes:
        out_video = build_translated_output_path(video_path, video_path, code)
        if not out_video.exists():
            continue  # 该语言本次不产出
        lang_dir_name = get_language_dir_name(code)
        final_audio = segments_dir / lang_dir_name / FINAL_AUDIO_FILENAME
        product = build_lipsync_output_path(out_video)
        # 并集模式标记：该语言存在口型版容器（纯口型 span 路径不产此族），
        # 防「先纯口型、后开替换字幕」时把旧 span 成片误判为已就绪
        lang_clips = list(
            (segments_dir / lang_dir_name / lsu.LIPSYNC_DIRNAME)
            .glob('*_u[0-9]*.mp4'))
        if not product.exists() or not final_audio.exists() or not lang_clips:
            any_work = True
            continue
        refs = [plan_file, sub_plan_file, style_meta,
                segments_dir / lang_dir_name / _RENDER_READY_SRT_FILENAME,
                video_path, final_audio, logo_png, *containers]
        refs = [f for f in refs if f is not None and f.exists()]
        if not refs or product.stat().st_mtime <= max(
                f.stat().st_mtime for f in refs):
            any_work = True
            continue
        try:
            info = lsu.probe_video_stream(product)
            frames = info['nb_frames'] or lsu.count_video_frames(product)
        except Exception:
            any_work = True
            continue
        if (info['width'], info['height']) != target_wh or \
                abs(frames - n_total) > 1:
            any_work = True
            continue
        if not lsu.coverage_record_matches(product, expected):
            any_work = True
    return not any_work


def _union_prepare(client, task_id: str, dest_dir: str, video_path: Path,
                   segments_dir: Path, plan: dict, spans: list[dict],
                   target_wh: tuple[int, int],
                   orig_dims: tuple[int, int] | None) -> dict | None:
    """双开并集：算分量 → 切容器 → 上传 → 容器级擦除 → 返回编排上下文。

    字幕 plan 零检出 → 告警返回 None（调用方退化现行 span 精确路径）；
    plan 缺失/不可读/陈旧、计划补传失败、并集容器上传失败 → 抛
    ClientFatalError 硬中断（显式 --subtitle-mode 失约不降级，2026-12-08
    拍板）。帧域闸异常 → 告警返回 None。容器级擦除失败不退化——按设计稿
    §4.5：生成输入回退已上传原容器（字幕残留可见、入告警），维持降级。
    """
    sub_plan_file = subu.plan_path(segments_dir)
    sub_plan, plan_err = subu.load_subtitle_plan(sub_plan_file)
    if sub_plan is None:
        # 失约（计划缺失/不可读）→ 硬中断，不退化纯口型路径
        _raise_subtitle_contract_error(
            f"字幕计划不可用（{plan_err}），伪双开并集缺前置，"
            f"替换原字幕无法执行")
    if not (sub_plan.get('segments') or []):
        # 零检出 = 内容事实（视频本无烧录字幕），非失约，维持降级
        print("[提示] 字幕计划零检出（空 segments），退化为纯口型路径")
        return None
    # 预分析有效性：sidecar 口径/版本不符（Step 1.5 失败等）→ 不消费该计划
    stale = subu.plan_staleness_reason(
        sub_plan, subu.load_plan_meta(subu.plan_meta_path(segments_dir)), None)
    if stale is not None:
        # 计划陈旧 = 前置失约（分析未按当前口径产出）→ 硬中断，不退化
        _raise_subtitle_contract_error(
            f"字幕计划陈旧（{stale}），替换原字幕无法执行")
    try:
        n_total = plan['analysis']['n_total_frames']
        components = subu.compute_union_components(sub_plan, spans, n_total)
    except Exception as e:
        # 帧域闸 ValueError / plan 缺 n_total_frames 的 TypeError 等一律退化
        print(f"[警告] 并集分量计算失败（{e}），退化为纯口型路径")
        return None
    if not components:
        print("[提示] 并集分量为空，退化为纯口型路径")
        return None

    scale_wh = target_wh if orig_dims != target_wh else None
    try:
        # 容器内容有效性：仅当上一次并集清单的计划指纹与全部分量帧域与本次
        # 完全一致才允许按文件复用（subtitle plan 重析/分量边界变化 = 旧容器
        # 内容错位，一律重切；「旧数据零兼容」）
        plan_fp = str(sub_plan.get('video_fingerprint') or '')
        grid_ok = False
        try:
            prev_manifest = json.loads(
                subu.union_manifest_path(segments_dir).read_text(encoding='utf-8'))
            prev_comps = prev_manifest.get('components') or []
            grid_ok = (
                prev_manifest.get('subtitle_plan_fingerprint') == plan_fp
                and len(prev_comps) == len(components)
                and all(int(pc.get('f0', -1)) == c['f0']
                        and int(pc.get('f1', -2)) == c['f1']
                        for pc, c in zip(prev_comps, components)))
        except Exception:
            grid_ok = False
        stale = [
            comp for comp in components
            if not grid_ok or not _union_container_reuse_ok(
                subu.container_hd_path(segments_dir, video_path.stem,
                                       comp['index']),
                comp, video_path, target_wh)
        ]
        if stale:
            print(f"  切并集容器 {len(stale)} 个（{video_path.name}，"
                  f"25fps 交付分辨率，帧数钉死）...")
            subu.cut_union_containers(video_path, stale, segments_dir,
                                      video_path.stem, scale_wh=scale_wh)
        containers = [
            subu.container_hd_path(segments_dir, video_path.stem, comp['index'])
            for comp in components
        ]
    except Exception as e:
        print(f"[警告] 并集容器切割失败（{e}），退化为纯口型路径")
        return None

    # 并集清单（纯客户端产物，服务端零消费；同时充当容器内容有效性凭据，
    # 须在容器切割成功之后写——失败不留「已就绪」假象）
    try:
        union_manifest = subu.build_union_manifest(
            components, plan_fp, str(plan.get('payload_fingerprint') or ''))
        subu.union_manifest_path(segments_dir).write_text(
            json.dumps(union_manifest, ensure_ascii=False, indent=2),
            encoding='utf-8')
    except Exception as e:
        print(f"  [警告] 并集清单落盘失败（不影响主流程）: {e}")

    remote_sub_dir = _lipsync_remote_rel(dest_dir, subu.SUBTITLE_DIRNAME)
    remote_plan = f"{remote_sub_dir}/{subu.SUBTITLE_PLAN_FILENAME}"
    remote_out_dir = f"{remote_sub_dir}/erased"
    remote_clips_map = f"{remote_sub_dir}/{_SUBTITLE_CLIPS_MAP_FILENAME}"
    # 擦除前置：plan 幂等补传（计划复用/任务重建时服务端 workspace 可能缺 plan）
    try:
        client.upload(sub_plan_file, task_id=task_id, dest_path=remote_plan)
    except Exception as e:
        # 计划补传失败 = 字幕服务不可达/契约失约 → 硬中断（不退化纯口型，
        # 显式 --subtitle-mode 失约不降级，2026-12-08 拍板）
        _raise_subtitle_contract_error(
            f"字幕计划补传失败（{e}）——字幕服务不可达，"
            f"替换原字幕无法执行")

    # 含字幕段的容器才提交擦除（无字幕段的容器由调用方不提交，服务契约
    # 拒空清单）
    erase_components = [c for c in components if c['has_segments']]
    clips_map = {"clips": [
        {"clip_file": containers[c['index']].name,
         "clip_start_frame": c['clip_start_frame']}
        for c in erase_components]}
    clips_map_file = (segments_dir / subu.SUBTITLE_DIRNAME /
                      _SUBTITLE_CLIPS_MAP_FILENAME)
    clips_map_file.write_text(
        json.dumps(clips_map, ensure_ascii=False, indent=2), encoding='utf-8')

    _union_clear_remote_containers(client, task_id, remote_sub_dir)
    uploaded: dict[int, str] = {}
    erase_failed = False
    if erase_components:
        # 上传失败重试一次（镜像 span 路径重试环）；两次仍失败 = 服务不可达
        # /契约失约 → 硬中断（不退化纯口型）
        for attempt in (1, 2):
            try:
                for comp in erase_components:
                    container = containers[comp['index']]
                    rel = f"{remote_sub_dir}/{container.name}"
                    client.upload(container, task_id=task_id, dest_path=rel)
                    uploaded[comp['index']] = rel
                client.upload(clips_map_file, task_id=task_id,
                              dest_path=remote_clips_map)
                break
            except Exception as e:
                if attempt == 2:
                    # 并集容器上传失败 = 字幕服务不可达/契约失约 → 硬中断
                    # （不退化纯口型；显式 --subtitle-mode 失约不降级）
                    _raise_subtitle_contract_error(
                        f"并集容器上传失败（{e}）——字幕服务不可达，"
                        f"替换原字幕无法执行")
                print(f"  [提示] 并集容器上传第 1 次失败（{e}），重试一次")

        # 容器级擦除：部分失败（返回码 8）不中断；命令级失败也继续（回退原容器）
        # —— 属设计稿 §4.5 段级擦除容错，维持降级（残留字幕可见），不中断
        print(f"远程字幕擦除: {video_path.name}"
              f"（{len(erase_components)} 个含字幕容器）...")
        try:
            _run_remote_script(
                client, "subtitle_stage.py",
                ["erase_batch_containers", remote_sub_dir, remote_plan,
                 remote_out_dir, remote_clips_map],
                task_id, "字幕擦除", ok_codes=(0, 8))
        except KeyboardInterrupt:
            raise
        except Exception as e:
            erase_failed = True
            print(f"[警告] 字幕容器擦除失败（{e}）——生成输入回退原容器，"
                  f"残留字幕可见")

    # 对账文件（命令失败时也可能留下部分结果：尽力取）。先删旧本地对账，
    # 防下载失败时误读上一轮结果（旧数据零兼容）
    result_path = (segments_dir / subu.SUBTITLE_DIRNAME /
                   _SUBTITLE_ERASE_RESULT_FILENAME)
    try:
        result_path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        _atomic_download(client, task_id,
                         f"{remote_out_dir}/{_SUBTITLE_ERASE_RESULT_FILENAME}",
                         result_path)
    except Exception as e:
        if not erase_failed:
            print(f"  [警告] 擦除对账文件下载失败（按原容器回退）: {e}")

    erased: dict[int, str] = {}
    if result_path.is_file():
        try:
            payload = json.loads(result_path.read_text(encoding='utf-8'))
            name_to_index = {containers[c['index']].name: c['index']
                             for c in components}
            for entry in payload.get('containers') or []:
                clip_file = entry.get('clip_file')
                idx = name_to_index.get(clip_file)
                if idx is None:
                    continue
                if entry.get('state') == 'done' and entry.get('output'):
                    erased[idx] = f"{remote_out_dir}/{entry['output']}"
                else:
                    print(f"  [警告] 容器 {clip_file} 擦除未成功"
                          f"（{entry.get('reason') or '无原因'}）——"
                          f"生成输入回退原容器")
        except Exception as e:
            print(f"  [警告] 擦除对账文件解析失败（按原容器回退）: {e}")

    gen_input: dict[int, str] = {}
    for comp in components:
        idx = comp['index']
        if idx in erased:
            gen_input[idx] = erased[idx]
        elif idx in uploaded:
            gen_input[idx] = uploaded[idx]  # 擦除失败/被跳过 → 原容器
    return {
        'components': components,
        'containers': containers,
        'n_total': int(n_total),
        'orig_dims': orig_dims,
        'remote_sub_dir': remote_sub_dir,
        'remote_out_dir': remote_out_dir,
        'erased': erased,
        'gen_input': gen_input,
        'uploaded': uploaded,        # 擦除用上传件（供清理）
        'uploaded_extra': {},        # 纯口型容器按需上传件（供清理）
        'extra_files': [remote_clips_map],
    }


def _union_cleanup_server(client, task_id: str, ctx: dict) -> None:
    """归档瘦身：删上传容器/擦除容器/容器清单远端件（尽力而为，失败仅告警）。"""
    remote_files = list(ctx['uploaded'].values()) + \
        list(ctx['uploaded_extra'].values()) + \
        list(ctx['erased'].values()) + list(ctx.get('extra_files') or [])
    if not remote_files:
        return
    try:
        client.delete_files(task_id, remote_files)
    except Exception as e:
        print(f"  [警告] 服务端并集容器临时文件删除失败: {e}")


def _validate_union_output(path: Path, n_total_frames: int,
                           target_wh: tuple[int, int]) -> str | None:
    """并集成片验收（沿用现行口径）：音轨 / 帧率 / 分辨率 / 总帧数。"""
    try:
        info = lsu.probe_video_stream(path)
    except RuntimeError as exc:
        return str(exc)
    if not lsu.probe_has_audio(path):
        return "产物缺音轨"
    if abs(info['fps'] - lsu.WORK_FPS) > 0.01:
        return f"帧率 {info['fps']:.3f} != {lsu.WORK_FPS}"
    if (info['width'], info['height']) != (target_wh[0], target_wh[1]):
        return (f"分辨率 {info['width']}x{info['height']} != 交付分辨率 "
                f"{target_wh[0]}x{target_wh[1]}")
    frames = info['nb_frames'] or lsu.count_video_frames(path)
    if abs(frames - n_total_frames) > 1:
        return f"总帧数 {frames} != plan 声明 {n_total_frames}（±1 容差）"
    return None


def _run_ffmpeg(args: list[str]) -> None:
    """执行 ffmpeg，失败抛 RuntimeError（带 stderr 尾部）。"""
    result = subprocess.run(
        ['ffmpeg', '-y', *args],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', errors='ignore',
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {(result.stderr or '')[-300:]}")


def _assemble_union_video(original_video: Path, final_audio: Path,
                          clip_paths: list[Path], clip_frames: list[tuple[int, int]],
                          n_total_frames: int, out_path: Path, *,
                          target_wh: tuple[int, int],
                          orig_dims: tuple[int, int] | None, use_gpu: bool,
                          render_ready_srt: Path, style_meta_src: Path,
                          fonts_dir: Path, logo_png: Path | None,
                          logo_corner: str, logo_hold: float, logo_fade: float,
                          logo_rest: float, logo_pop: bool) -> str | None:
    """双开三段式装配：concat（原片基底+口型版容器替换）→ 贴字 → mux。

    成功返回 None；失败返回原因文本（产物同目录临时件装配→验收→原子替换，
    失败清理残件并保留旧产物）。口型版容器缺失的分量不传入（按未覆盖区
    处理，保留原画面）。
    """
    if len(clip_paths) != len(clip_frames):
        return (f"容器与帧区间数量不一致（{len(clip_paths)} vs "
                f"{len(clip_frames)}）")
    for clip in clip_paths:
        if not clip.is_file():
            return f"口型版容器缺失: {clip}"
    if not final_audio.is_file():
        return f"最终音频缺失: {final_audio}"

    try:
        pieces = lsu.build_cover_pieces(n_total_frames, list(clip_frames))
    except ValueError as exc:
        return f"覆盖区帧域非法: {exc}"
    base_scale_wh = (target_wh
                     if orig_dims is None or target_wh != orig_dims else None)
    concat_flt = lsu.build_concat_filter(
        pieces, base_index=0, clip_input_base=1, out_label='[vcat]',
        base_scale_wh=base_scale_wh)

    nvenc_codec = detect_nvenc_encoder()
    if nvenc_codec is not None:
        vcodec_args = ['-c:v', nvenc_codec, '-preset', 'p5', '-cq', '19']
    else:
        vcodec_args = ['-c:v', 'libx264', '-preset', 'medium', '-crf', '18']

    # 落盘临时件与正式产物同目录（跨盘 os.replace 会失败，不用 tempfile 目录）
    tmp_path = out_path.with_name(out_path.stem + '.tmp' + out_path.suffix)
    try:
        with tempfile.TemporaryDirectory(prefix='unionasm_') as td:
            tdir = Path(td)
            concat_tmp = tdir / 'concat.mp4'
            burned_tmp = tdir / 'burned.mp4'
            # 1) concat：原片基底（按帧号 trim）+ 口型版容器 → 纯视频临时件
            flt_file = tdir / 'concat.txt'
            flt_file.write_text(concat_flt, encoding='utf-8')
            args = ['-i', str(original_video)]
            for clip in clip_paths:
                args += ['-i', str(clip)]
            args += ['-filter_complex_script', str(flt_file),
                     '-map', '[vcat]', *vcodec_args,
                     '-t', f"{n_total_frames / lsu.WORK_FPS:.3f}",
                     str(concat_tmp)]
            _run_ffmpeg(args)

            # 2) 贴字：render_ready.srt + style_meta + 本地字体目录；缺任一项跳过
            video_for_mux = concat_tmp
            if not render_ready_srt.is_file():
                print(f"  [警告] 渲染就绪 SRT 缺失，本语言不贴字: "
                      f"{render_ready_srt.name}")
            elif not style_meta_src.is_file():
                print(f"  [警告] 字幕风格元数据缺失，本语言不贴字: "
                      f"{style_meta_src.name}")
            elif not fonts_dir.is_dir():
                print(f"  [警告] 字幕字体目录缺失，本语言不贴字（请放置字体到 "
                      f"{fonts_dir}）")
            else:
                from subtitle_render import burn_subtitles  # 惰性导入（PIL/wheel）
                warnings = burn_subtitles(concat_tmp, render_ready_srt,
                                          style_meta_src, fonts_dir, burned_tmp)
                for w in warnings:
                    print(f"  [贴字告警] {w}")
                video_for_mux = burned_tmp

            # 3) mux：final.mp3 整轨 + logo（与 Step 3 同款）。先写产物同目录
            #    临时件，验收通过才原子替换正式产物；失败保留旧产物。
            try:
                mux_audio_into_video(
                    video_for_mux, final_audio, tmp_path,
                    logo_png=logo_png, logo_corner=logo_corner,
                    logo_hold=logo_hold, logo_fade=logo_fade,
                    logo_rest=logo_rest, logo_pop=logo_pop)
            except Exception as exc:
                return f"混音失败: {exc}"
            reason = _validate_union_output(tmp_path, n_total_frames, target_wh)
            if reason is not None:
                return reason
            try:
                tmp_path.replace(out_path)
            except OSError as exc:
                # 归入 reason 协议走调用方既有重试环（如 Windows 目标文件被
                # 占用）；临时件残留由 finally 尽力清理，下轮 -y 覆盖可接受
                return f"装配产物落盘替换失败: {exc}"
            return None
    except RuntimeError as exc:
        return str(exc)
    except Exception as exc:
        return f"并集装配失败: {exc}"
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _container_driving_spans(spans: list[dict], clip_start: int,
                             n_frames: int) -> list[dict]:
    """返回完整落在容器帧域内的口型驱动窗（与 TBDub 容器入参同口径）。

    镜像服务端 lipsync_stage.py generate_container 的容器窗过滤：窗全在
    容器前/后 → 不归本容器；与容器边界半重叠 → 计划/容器不匹配，不算本
    容器完整窗。返回空 = 容器无驱动窗（TBDub 会整容器显式拒，属误报）。
    span 字段缺/坏抛异常，由调用方按「不跳过」处理（交服务端显式拒）。
    """
    clip_end = clip_start + n_frames - 1
    result: list[dict] = []
    for span in spans or []:
        f0 = int(span['f0'])
        n = int(span.get('n_frames') or (int(span['f1']) - f0 + 1))
        if f0 + n - 1 < clip_start or f0 > clip_end:
            continue
        if f0 < clip_start or n_frames < (f0 - clip_start) + n:
            continue
        result.append(span)
    return result


def _union_fallback_erased_base(client, task_id: str, segments_dir: Path,
                                ctx: dict, idx: int, comp: dict) -> Path | None:
    """装配基底回退到已擦除容器（无口型容器时的共用路径）。

    下载该分量已擦除容器 → 帧数复核；成功返回本地路径（调用方进 covered
    并打自己的降级日志），失败（无擦除产物/下载失败/帧数不符）返回 None
    （该容器保留原画面）。成功日志由调用方打——失败生成与无驱动窗跳过
    两种语义的措辞不同。
    """
    erased_rel = ctx['erased'].get(idx)
    if not erased_rel:
        return None
    fallback = (segments_dir / subu.SUBTITLE_DIRNAME / 'erased' /
                Path(erased_rel).name)
    try:
        _atomic_download(client, task_id, erased_rel, local_path=fallback)
        frames = lsu.count_video_frames(fallback)
        if frames != comp['n_frames']:
            raise RuntimeError(f"帧数 {frames} != {comp['n_frames']}")
    except Exception as e:
        print(f"  [警告] 兜底下载擦除容器失败（{e}）"
              f"——该容器保留原画面")
        try:
            fallback.unlink()
        except OSError:
            pass
        return None
    return fallback


def _lipsync_process_language_union(
        client, task_id: str, dest_dir: str, video_path: Path,
        segments_dir: Path, plan: dict, ctx: dict, code: str,
        lang_dir_name: str, out_video: Path, lipsync_out: Path,
        final_audio: Path, *, target_wh: tuple[int, int],
        logo_png: Path | None, logo_corner: str, logo_hold: float,
        logo_fade: float, logo_rest: float, logo_pop: bool,
        keep_server_files: bool, use_gpu: bool,
        fullscreen_dropped: list | None = None) -> tuple[int, int, int]:
    """双开 4b/4c：逐容器逐语言生成口型版容器 + 三段式装配。

    返回 (生成数, 跳过数, 失败数)。跳过 = 幂等复用 + 无驱动窗容器 + 含被
    全屏过滤剔除驱动窗的容器（后两者不调 TBDub，装配同失败降级回退已擦
    除容器）。整容器生成失败 → 装配基底回退已擦除容器（宪法原则 18 无产
    物兜底）；擦除产物也无 → 原片基底（未覆盖处理）并计入失败表。口型版
    容器幂等复用另需生成输入类别凭据（segments/<lang>/lipsync/
    union-inputs.json）与本次一致。fullscreen_dropped 非 None（Basic 全屏
    过滤剔了窗，宪法原则 22）→ 含被剔窗的容器整容器跳过生成（服务端从
    原始计划选窗会把被剔窗重新送进生成；同容器大脸窗一并降级，可接受）。
    """
    lang_segments = segments_dir / lang_dir_name
    plan_file = lsu.plan_path(segments_dir)
    sub_plan_file = subu.plan_path(segments_dir)
    style_meta_src = subu.style_meta_path(segments_dir)
    render_ready_srt = lang_segments / _RENDER_READY_SRT_FILENAME
    # 擦除在服务端完成、客户端最后一次文件同步发生在擦除之前：字幕模式 + -l 续跑
    # 到装配期时本地可能尚未拉到 render_ready.srt（服务端擦除入口守卫已
    # 生成）。本地缺失则向服务端补拉一次；服务端也没有时静默放弃，仍走
    # 下游既有「缺失不贴字」警告，不新增失败路径。产物类下载走原子包装
    # （直写留半截文件会被装配幂等 mtime 闸误判已生成）。
    if not render_ready_srt.is_file():
        try:
            _atomic_download(
                client, task_id,
                _lipsync_remote_rel(dest_dir, lang_dir_name,
                                    _RENDER_READY_SRT_FILENAME),
                local_path=render_ready_srt)
            print(f"  [贴字] 渲染就绪 SRT 本地缺失，已从服务端补拉: "
                  f"{render_ready_srt.name}")
        except Exception:
            pass
    components = ctx['components']
    containers = ctx['containers']
    span_by_index = {s.get('index'): s for s in plan.get('spans') or []}
    # 生成输入类别凭据（纯客户端 sidecar）：口型版容器复用须「上次生成所用
    # 输入类别 == 本次类别」，防擦除失败轮生成的原容器口型版在后续擦除成功
    # 轮被 mtime 闸误判复用（残留字幕留到 --lipsync-clear-cache）
    inputs_sidecar = lang_segments / lsu.LIPSYNC_DIRNAME / _UNION_INPUTS_FILENAME
    try:
        recorded_inputs: dict[str, str] = json.loads(
            inputs_sidecar.read_text(encoding='utf-8'))
        if not isinstance(recorded_inputs, dict):
            recorded_inputs = {}
    except Exception:
        recorded_inputs = {}
    gen = skipped_n = failed_n = 0
    covered: list[tuple[dict, Path]] = []

    for comp in components:
        idx = comp['index']
        clip = subu.container_clip_path(
            segments_dir, lang_dir_name, out_video.stem, idx)
        # 本容器涉及句的 TTS 分句（容器内全部驱动窗 stems 并集）
        tts_files: list[Path] = []
        for span_idx in comp['span_indices']:
            span = span_by_index.get(span_idx) or {}
            tts_files.extend(lang_segments / f"{stem}.mp3"
                             for stem in span.get('stems') or [])

        # 无驱动窗容器（纯字幕段并集分量，或口型窗被相邻分量吸收）：
        # TBDub 整容器显式拒「容器内无任何完整驱动窗」= 内容事实非失败，
        # 不调 TBDub、不进重试、不计失败；装配同失败降级回退已擦除容器。
        try:
            driving_spans = _container_driving_spans(
                plan.get('spans') or [], comp['f0'], comp['n_frames'])
        except (KeyError, TypeError, ValueError):
            driving_spans = None  # span 字段坏：不跳过，交服务端显式拒
        if driving_spans is not None and not driving_spans:
            skipped_n += 1
            name = containers[idx].name
            fallback = _union_fallback_erased_base(
                client, task_id, segments_dir, ctx, idx, comp)
            # 兜底结果决定装配基底：擦除产物可用 → 已擦除容器；否则保留
            # 原画面——只在其后打对应措辞，不预告未落地的基底
            if fallback is not None:
                print(f"  容器 {name} 无驱动窗，跳过口型生成"
                      f"（装配用已擦除容器）")
                covered.append((comp, fallback))
            else:
                print(f"  容器 {name} 无驱动窗且无可用擦除产物，跳过口型生成"
                      f"（装配保留原画面）")
            continue

        # Basic 全屏过滤联动（宪法原则 22）：容器含被全屏过滤剔除的驱动窗
        # → 整容器跳过生成（服务端 generate_container 从原始计划选窗，被剔
        # 窗会绕过过滤重新进生成）。同容器内的大脸窗一并跳过，属可接受降
        # 级；装配基底同无驱动窗分支（擦除基底/原画面），复用判定之前拦截
        # （旧口型版容器可能含被剔窗口型，不得复用）。
        if fullscreen_dropped and driving_spans and any(
                s["index"] in fullscreen_dropped for s in driving_spans):
            dropped_n = sum(1 for s in driving_spans
                            if s["index"] in fullscreen_dropped)
            skipped_n += 1
            name = containers[idx].name
            print(f"  [警告] 容器 {name} 含 {dropped_n} 个被全屏过滤剔除的"
                  f"驱动窗，整容器跳过口型生成（装配保留原画面/擦除基底）")
            fallback = _union_fallback_erased_base(
                client, task_id, segments_dir, ctx, idx, comp)
            if fallback is not None:
                covered.append((comp, fallback))
            continue

        # 本次生成输入类别：擦除成功容器 → "erased"，否则原容器 → "original"
        input_category = 'erased' if idx in ctx['erased'] else 'original'

        # 幂等：产物新于计划/字幕计划/容器/全部 TTS 分句，帧数与分辨率相符，
        # 且生成输入类别与上次一致（类别凭据）
        if clip.exists():
            try:
                info = lsu.probe_video_stream(clip)
                frames = info['nb_frames'] or lsu.count_video_frames(clip)
                refs = [f for f in (plan_file, sub_plan_file,
                                    containers[idx], *tts_files)
                        if f.exists()]
                fresh = (frames == comp['n_frames'] and
                         (info['width'], info['height']) == target_wh and
                         recorded_inputs.get(str(idx)) == input_category and
                         (not refs or clip.stat().st_mtime > max(
                             f.stat().st_mtime for f in refs)))
            except Exception:
                fresh = False
            if fresh:
                skipped_n += 1
                covered.append((comp, clip))
                continue
            recorded_cat = recorded_inputs.get(str(idx))
            if recorded_cat is None:
                print(f"  [提示] 口型版容器缺生成输入类别记录，重新生成: "
                      f"{clip.name}")
            elif recorded_cat != input_category:
                print(f"  [提示] 口型版容器输入类别已变（{recorded_cat}→"
                      f"{input_category}），重新生成: {clip.name}")
            else:
                print(f"  [提示] 口型版容器帧数/分辨率不符或已过期，重新生成: "
                      f"{clip.name}")

        # generate 输入：erased 容器（擦除成功）→ 已上传原容器 →
        # 纯口型容器按需上传（懒上传失败重试一次，镜像 span 路径重试环）
        input_rel = ctx['gen_input'].get(idx)
        if input_rel is None:
            container = containers[idx]
            input_rel = f"{ctx['remote_sub_dir']}/{container.name}"
            upload_ok = False
            for attempt in (1, 2):
                try:
                    client.upload(container, task_id=task_id,
                                  dest_path=input_rel)
                    upload_ok = True
                    break
                except Exception as e:
                    if attempt == 2:
                        print(f"[警告] 纯口型容器上传失败 {container.name}"
                              f"（{e}）")
                    else:
                        print(f"  [提示] 纯口型容器 {container.name} 第 1 次"
                              f"上传失败（{e}），重试一次")
            if not upload_ok:
                failed_n += 1
                continue
            ctx['gen_input'][idx] = input_rel
            ctx['uploaded_extra'][idx] = input_rel

        remote_plan = _lipsync_remote_rel(dest_dir, lsu.LIPSYNC_DIRNAME,
                                          lsu.PLAN_FILENAME)
        out_rel = (f"{dest_dir}/segments/{lang_dir_name}/"
                   f"{lsu.LIPSYNC_DIRNAME}/{clip.name}")
        remote_report = out_rel + '.report.md'
        ok = False
        for attempt in (1, 2):
            try:
                if attempt == 2:
                    print(f"  [重试] 容器 {containers[idx].name} 第 2 次尝试...")
                print(f"  远程生成口型版容器 {containers[idx].name}"
                      f"（{lang_dir_name}，GPU 串行）...")
                # TTS 分句幂等补传保在场：服务端语言目录音频在重跑形态下
                # 可能已被清，generate_container 从 workspace 自取会缺句报错
                _lipsync_upload_tts_files(
                    client, task_id, dest_dir, lang_dir_name, tts_files)
                # clip_start_frame 传 0-based 分量起点（与 plan span.f0 同基）
                _run_remote_script(
                    client, "lipsync_stage.py",
                    ["generate_container", input_rel, remote_plan,
                     str(comp['f0']), lang_dir_name, out_rel],
                    task_id, f"口型版容器 {containers[idx].name} ")
                _atomic_download(client, task_id, out_rel, local_path=clip)
                frames = lsu.count_video_frames(clip)
                if frames != comp['n_frames']:
                    try:
                        clip.unlink()
                    except OSError:
                        pass
                    raise RuntimeError(
                        f"口型版容器帧数 {frames} != 容器声明 "
                        f"{comp['n_frames']}")
                report_ok = _lipsync_try_download(
                    client, task_id, remote_report,
                    lsu.span_report_path(clip))
                # 服务端瘦身：删口型版容器远端件（报告已下载才删报告）
                remote_files = [out_rel]
                if report_ok:
                    remote_files.append(remote_report)
                try:
                    client.delete_files(task_id, remote_files)
                except Exception as e:
                    print(f"  [警告] 服务端口型版容器清理失败: {e}")
                print(f"  口型版容器已保存: {clip.name}（{frames} 帧）")
                gen += 1
                covered.append((comp, clip))
                # 生成成功才回写输入类别（失败不动旧记录，与滞留旧 clip 一致）
                recorded_inputs[str(idx)] = input_category
                try:
                    inputs_sidecar.write_text(
                        json.dumps(recorded_inputs, ensure_ascii=False,
                                   indent=2), encoding='utf-8')
                except Exception as e:
                    print(f"  [警告] 生成输入类别记录落盘失败（不影响主流程）: "
                          f"{e}")
                ok = True
                break
            except KeyboardInterrupt:
                raise
            except Exception as e:
                if attempt == 2:
                    print(f"[警告] 口型版容器生成失败 {containers[idx].name}"
                          f"（{e}）——装配基底回退")
                else:
                    print(f"  [提示] 容器 {containers[idx].name} 第 1 次尝试"
                          f"失败（{e}），重试一次")
        if ok:
            continue

        failed_n += 1
        # 无产物兜底：已擦除容器作装配基底；无则原片基底（未覆盖处理）
        fallback = _union_fallback_erased_base(
            client, task_id, segments_dir, ctx, idx, comp)
        if fallback is not None:
            covered.append((comp, fallback))
            print(f"  [降级] 容器 {containers[idx].name} 生成失败，"
                  f"装配基底回退已擦除容器 {fallback.name}")

    # 空覆盖边界：全屏过滤剔窗后全部分量无可用口型容器时照常装配（零口型
    # 容器 = 全片原画面基底，原则 18 同语义）并落空覆盖记录；与过滤无关
    # 的空覆盖维持既有「跳过装配保留旧产物」行为。
    if not covered and not fullscreen_dropped:
        if failed_n:
            print("[警告] 全部分量均无可用口型容器，跳过装配（保留旧产物/原画面）")
        return gen, skipped_n, failed_n

    covered_clips = [c for _, c in covered]
    covered_frames = [(comp['f0'], comp['f1']) for comp, _ in covered]
    if not covered:
        print(f"  [警告] 全屏过滤后无可用口型容器，按纯原画面装配: "
              f"{lipsync_out.name}")

    # 装配幂等：产物新于计划/字幕计划/风格元数据/渲染就绪 SRT/原片/
    # final.mp3/logo 与全部装配片段，且分辨率 == 交付分辨率且覆盖记录与
    # 本次分量覆盖集一致才跳过（原则 15 同源：缺失或不一致一律重装）
    if lipsync_out.exists():
        refs = [plan_file, sub_plan_file, style_meta_src, render_ready_srt,
                video_path, final_audio, logo_png] + covered_clips
        refs = [f for f in refs if f is not None and f.exists()]
        if refs and lipsync_out.stat().st_mtime > max(
                f.stat().st_mtime for f in refs):
            try:
                out_info = lsu.probe_video_stream(lipsync_out)
                dims_ok = (out_info['width'], out_info['height']) == target_wh
            except Exception:
                dims_ok = False
            if dims_ok:
                if lsu.coverage_record_matches(lipsync_out, covered_frames):
                    print(f"  并集装配产物已新于全部输入且分辨率一致，跳过: "
                          f"{lipsync_out.name}")
                    return gen, skipped_n, failed_n
                if fullscreen_dropped:
                    print(f"  [提示] 全屏过滤使覆盖范围变化，并集成片强制重装: "
                          f"{lipsync_out.name}")
                else:
                    print(f"  [提示] 并集成片覆盖记录缺失或不一致，重装: "
                          f"{lipsync_out.name}")
            else:
                print(f"  [提示] 并集装配产物分辨率与交付分辨率不符，重新装配: "
                      f"{lipsync_out.name}")

    for attempt in (1, 2):
        print(f"  装配并集口型成片: {lipsync_out.name}"
              f"（{len(covered_clips)}/{len(components)} 容器覆盖，三段式）...")
        reason = _assemble_union_video(
            video_path, final_audio, covered_clips, covered_frames,
            ctx['n_total'], lipsync_out,
            target_wh=target_wh, orig_dims=ctx['orig_dims'], use_gpu=use_gpu,
            render_ready_srt=render_ready_srt, style_meta_src=style_meta_src,
            fonts_dir=FONTS_DIR, logo_png=logo_png, logo_corner=logo_corner,
            logo_hold=logo_hold, logo_fade=logo_fade, logo_rest=logo_rest,
            logo_pop=logo_pop)
        if reason is None:
            print(f"  并集口型成片已保存: {lipsync_out}")
            try:
                lsu.write_assembly_coverage(lipsync_out, covered_frames)
            except Exception as e:
                print(f"  [警告] 覆盖记录落盘失败（下轮将重装）: {e}")
            return gen, skipped_n, failed_n
        print(f"  [装配失败·第 {attempt} 次] {reason}")
    print(f"[警告] 并集装配两次失败，保留旧产物: {lipsync_out.name}")
    return gen, skipped_n, failed_n + 1


def _print_lipsync_summary(succeeded: list[str],
                           failures: list[tuple[str, str]],
                           skipped: int) -> None:
    """口型对齐阶段汇总（成功/跳过/失败 + 失败明细）。"""
    print(f"--- 口型对齐汇总: 成功 {len(succeeded)} / 跳过 {skipped} / "
          f"失败 {len(failures)} ---")
    for name, reason in failures:
        print(f"  失败: {name} —— {reason}")


def _lipsync_analyze(
    video_data: dict[Path, dict],
    skipped_videos: list[Path],
    target_codes: list[str],
    server_url: str,
    *,
    task_id_dir: Path | None = None,
    lipsync_reanalyze: bool = False,
    lipsync_face_ratio: float = 0.12,
    compress_target_short_side: int = 480,
    use_gpu: bool = False,
    fullscreen_filter: bool = False,
) -> tuple[list[dict], list[tuple[str, str]], int]:
    """Step 4a：逐视频归属计划就绪（GPU 分析串行，语言无关）。

    只做分析——不依赖翻译成片 out_video（只需要压缩视频 + ASR 句窗），
    故可与 Step 3 成片烧录（本地 CPU 旁路）并行墙钟交错。返回
    (prepared, failures, skipped)：
      prepared = [{'video_path','task_id','dest_dir','segments_dir','label',
                   'plan','spans','target_wh','orig_dims'}]
      failures / skipped = 4a 已处置的失败与跳过记录，供最终汇总合流。
    4a 逐视频失败一律「警告并继续」（RuntimeError 在此消化，不上抛）；
    ClientFatalError 不由本阶段产生；KeyboardInterrupt 原样上抛（取消链路）。
    fullscreen_filter=True（Basic 单人入口，宪法原则 22）在计划就绪后按
    脸尺寸倍隙自适应过滤显著偏小的驱动窗（lsu.fullscreen_span_filter）。
    """
    from audio_translate import _compute_dest_dir, _load_task_id
    from remote_client import RemoteScriptClient

    all_entries = list(video_data.items()) + [
        (v, {"upload": v.with_suffix(".mp3")}) for v in skipped_videos
    ]
    client = RemoteScriptClient(server_url)
    prepared: list[dict] = []
    failures: list[tuple[str, str]] = []
    skipped = 0

    for video_path, _data in all_entries:
        task_id = _load_task_id(video_path, task_id_dir=task_id_dir)
        if not task_id:
            print(f"[警告] 未找到 task_id，跳过口型对齐: {video_path.name}")
            skipped += 1
            continue
        dest_dir = _compute_dest_dir(video_path)
        segments_dir = build_segments_dir(video_path)
        label = video_path.name

        # 交付分辨率（宪法原则 2）：每视频探测原片尺寸一次 → 目标交付尺寸
        try:
            dims_info = lsu.probe_video_stream(video_path)
            orig_dims = (dims_info['width'], dims_info['height'])
        except Exception as e:
            print(f"[警告] 原片尺寸探测失败，跳过口型对齐 {label}: {e}")
            skipped += 1
            continue
        target_wh = lsu.resolve_lipsync_dims(*orig_dims)
        if target_wh != orig_dims:
            print(f"[lipsync] 交付分辨率 {target_wh[0]}x{target_wh[1]}"
                  f"（原 {orig_dims[0]}x{orig_dims[1]}，长边 ≤1920）")

        # ── 4a 归属计划（语言无关）─────────────────────────
        try:
            plan, spans = _lipsync_prepare_plan(
                client, task_id, dest_dir, video_path, segments_dir, use_gpu,
                force_reanalyze=lipsync_reanalyze,
                lipsync_face_ratio=lipsync_face_ratio,
                compress_target_short_side=compress_target_short_side)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            # 文案覆盖 4a 全过程（远程分析 / 旧 span 产物删净 / plan 存档），
            # 不只「分析」本身（删除失败也走本分支）
            print(f"[警告] 口型计划就绪失败（分析/旧产物清理）{label}，跳过并继续：{e}")
            failures.append((label, f"prepare_plan: {e}"))
            continue

        # Basic 全屏脸过滤（宪法原则 22）：生成前按驱动窗脸尺寸倍隙自适应
        # 找线，显著小于线的窗不请求生成（装配保留原画面）；无尺寸值的窗
        # fail-open 照常生成。全滤时按「口型阶段未执行」显式失败。
        dropped_indices: set[int] | None = None
        line_px: float | None = None
        if fullscreen_filter and spans:
            line_px, sizes = lsu.fullscreen_span_filter(plan, spans, target_wh)
            if line_px is not None:
                kept = [s for s in spans if sizes.get(s["index"], float("inf")) >= line_px]
                n_drop = len(spans) - len(kept)
                if kept and n_drop:
                    dropped_indices = ({s["index"] for s in spans}
                                       - {s["index"] for s in kept})
                    spans = kept
                    print(f"[警告] {label}: Basic 全屏过滤：{n_drop}/{len(spans) + n_drop} "
                          f"个驱动窗脸尺寸显著偏小（线 {line_px:.0f}px），不请求口型生成"
                          f"（装配保留原画面）")
                elif not kept:
                    print(f"[警告] {label}: 全部 {len(spans)} 个驱动窗未达全屏脸线"
                          f"（{line_px:.0f}px），口型阶段未执行——翻译成片原样交付")
                    # 旧 _lipsync 成片滞留显式警示（同空 span 分支：口型阶段
                    # 不删任何成片，仅提示陈旧；清理走手动删除或 -n 新任务）
                    for code in target_codes:
                        out_video = build_translated_output_path(video_path, video_path, code)
                        stale = build_lipsync_output_path(out_video)
                        if stale.exists():
                            print(f"[警告] 旧口型成片已陈旧（全部驱动窗被全屏过滤）: "
                                  f"{stale.name}——可用 --lipsync-reanalyze 重新分析，"
                                  f"或手动删除 / 用 -n 新任务清理")
                    failures.append((label, f"全部驱动窗未达全屏脸线，口型阶段未执行"))
                    continue

        if not spans:
            # 整个口型阶段未执行 = 显式失败：警告 + 指向分析报告 + 计入失败清单
            report_rel = f"segments/{lsu.LIPSYNC_DIRNAME}/{lsu.PLAN_REPORT_FILENAME}"
            print(f"[警告] {label}: 分析未得到任何驱动区间（全部句未归属或无"
                  f"可生成区间），口型阶段未执行——翻译成片原样交付；"
                  f"原因见 {report_rel}")
            # 旧 _lipsync 成片滞留显式警示（口型阶段不删任何成片，仅提示
            # 陈旧；清理走手动删除或 -n 新任务）
            for code in target_codes:
                out_video = build_translated_output_path(video_path, video_path, code)
                stale = build_lipsync_output_path(out_video)
                if stale.exists():
                    print(f"[警告] 旧口型成片已陈旧（本次分析未得到驱动区间）: "
                          f"{stale.name}——可用 --lipsync-reanalyze 重新分析，"
                          f"或手动删除 / 用 -n 新任务清理")
            failures.append((label, f"分析未得到驱动区间，口型阶段未执行"
                                    f"（见 {report_rel}）"))
            continue

        prepared.append({
            'video_path': video_path,
            'task_id': task_id,
            'dest_dir': dest_dir,
            'segments_dir': segments_dir,
            'label': label,
            'plan': plan,
            'spans': spans,
            'target_wh': target_wh,
            'orig_dims': orig_dims,
            # Basic 全屏过滤被剔窗记录（原则 22）：被剔 span index 升序列表；
            # None = 未启用/无被剔窗。供下游并集容器整跳判定与成片级覆盖
            # 记录判据的提示措辞分支（不落盘、不写计划；过滤线值已在 4a
            # 警告打印，不再随行携带）。
            'fullscreen_dropped': sorted(dropped_indices) if dropped_indices else None,
        })
    return prepared, failures, skipped


def _lipsync_generate(
    prepared: list[dict],
    target_codes: list[str],
    server_url: str,
    *,
    keep_server_files: bool = False,
    lipsync_clear_cache: bool = False,
    subtitle_mode: str | None = None,
    logo_png: Path | None = None,
    logo_corner: str = "auto",
    logo_hold: float = 60.0,
    logo_fade: float = 1.0,
    logo_rest: float = 2.0,
    logo_pop: bool = True,
    use_gpu: bool = False,
    failures: list[tuple[str, str]] | None = None,
    skipped: int = 0,
) -> tuple[list[str], list[tuple[str, str]], int]:
    """Step 4b/4c：对已就绪计划的视频逐语言生成与装配（GPU 串行 + 本地切/装配）。

    需翻译成片 out_video 与 final.mp3 就绪（Step 3 成片烧录完成后才可调）。
    承接 4a 的 failures/skipped 并打印合流汇总。双开并集的字幕链前置失约
    （ClientFatalError）原样上抛；其余失败「警告并继续」。返回
    (succeeded, failures, skipped)。
    """
    from remote_client import RemoteScriptClient

    client = RemoteScriptClient(server_url)
    failures = list(failures) if failures else []
    succeeded: list[str] = []

    for prep in prepared:
        video_path = prep['video_path']
        task_id = prep['task_id']
        dest_dir = prep['dest_dir']
        segments_dir = prep['segments_dir']
        label = prep['label']
        plan = prep['plan']
        spans = prep['spans']
        target_wh = prep['target_wh']
        orig_dims = prep['orig_dims']
        # Basic 全屏过滤被剔窗（原则 22）：并集容器整跳判定与成片级覆盖
        # 记录判据的提示措辞分支输入（None = 未启用过滤或无被剔窗，行为与
        # 非 Basic 一致；覆盖变化本身由覆盖记录判据承载，无需专用旁路）
        fullscreen_dropped = prep.get('fullscreen_dropped') or None

        # 手动全量重做出口：删全部切片/片段/装配产物强制重做
        # （plan 合法则复用，不重跑分析；成片覆盖记录随切片/片段一并作废）
        if lipsync_clear_cache:
            coverage_sidecars = [
                lsu.assembly_coverage_path(build_lipsync_output_path(
                    build_translated_output_path(video_path, video_path, code)))
                for code in target_codes]
            deleted, undeleted = lsu.delete_all_span_artifacts(
                segments_dir, coverage_sidecars=coverage_sidecars)
            if deleted:
                print(f"[lipsync-clear-cache] 已删除 {len(deleted)} 个"
                      f"口型切片/片段")
            if undeleted:
                print(f"[警告] [lipsync-clear-cache] {len(undeleted)} 个口型切片/"
                      f"片段未能删除（如被占用），其中 HD 切片缺失的 span "
                      f"将按需重切重生成: "
                      + "、".join(f.name for f in undeleted[:10]))
            # 双开并集缓存同属「口型产物」：上传容器与口型版容器一并作废
            if _sub_mode_replaces(subtitle_mode):
                union_files = list(
                    subu.subtitle_dir(segments_dir).glob('*_u[0-9]*_hd.*'))
                for code in target_codes:
                    lang_name = get_language_dir_name(code)
                    union_files += list(
                        (segments_dir / lang_name / lsu.LIPSYNC_DIRNAME)
                        .glob('*_u[0-9]*.mp4'))
                removed = 0
                for f in union_files:
                    try:
                        f.unlink()
                        removed += 1
                    except OSError as e:
                        print(f"[警告] [lipsync-clear-cache] 无法删除 "
                              f"{f.name}: {e}")
                if removed:
                    print(f"[lipsync-clear-cache] 已删除 {removed} 个"
                          f"并集容器/口型版容器")
            for code in target_codes:
                out_video = build_translated_output_path(video_path, video_path,
                                                         code)
                product = build_lipsync_output_path(out_video)
                if product.exists():
                    try:
                        product.unlink()
                        print(f"[lipsync-clear-cache] 已删除装配产物: {product.name}")
                    except OSError as e:
                        print(f"[警告] 无法删除 {product.name}: {e}")

        # ── 双开并集（--subtitle-mode replace/erase-replace 同开）────────
        # 字幕计划有效且非空才启用；否则 _union_prepare 返回 None，逐语言
        # 循环走现行 span 精确路径（纯口型退化，行为零变化）。外层就绪闸
        # 内含覆盖记录判据（预期覆盖按当前 kept 驱动窗纯本地推导）：全屏
        # 过滤剔窗等覆盖变化场景自动不走外层跳过，无专用旁路。
        union_ctx = None
        if _sub_mode_replaces(subtitle_mode):
            if _union_products_ready(video_path, segments_dir, plan, spans,
                                     target_codes, target_wh, logo_png):
                print(f"  并集口型成片已全部就绪，跳过（{label}）")
                continue
            union_ctx = _union_prepare(
                client, task_id, dest_dir, video_path, segments_dir, plan,
                spans, target_wh, orig_dims)

        # ── 4b/4c 逐语言（分析一次，逐语言生成与装配）───────
        for code in target_codes:
            out_video = build_translated_output_path(video_path, video_path, code)
            if not out_video.exists():
                print(f"[警告] 翻译成片不存在，跳过该语言口型: {out_video.name}")
                skipped += 1
                continue
            lang_dir_name = get_language_dir_name(code)
            final_audio = segments_dir / lang_dir_name / FINAL_AUDIO_FILENAME
            if not final_audio.exists():
                print(f"[警告] 最终音频缺失，跳过该语言口型: {final_audio}")
                failures.append((f"{label} ({code})", "final.mp3 缺失"))
                continue
            lipsync_out = build_lipsync_output_path(out_video)

            try:
                if union_ctx is not None:
                    gen, skip_n, fail_n = _lipsync_process_language_union(
                        client, task_id, dest_dir, video_path, segments_dir,
                        plan, union_ctx, code, lang_dir_name, out_video,
                        lipsync_out, final_audio, target_wh=target_wh,
                        logo_png=logo_png, logo_corner=logo_corner,
                        logo_hold=logo_hold, logo_fade=logo_fade,
                        logo_rest=logo_rest, logo_pop=logo_pop,
                        keep_server_files=keep_server_files, use_gpu=use_gpu,
                        fullscreen_dropped=fullscreen_dropped)
                else:
                    gen, skip_n, fail_n = _lipsync_process_language(
                        client, task_id, dest_dir, video_path, segments_dir,
                        plan, spans, code, lang_dir_name, out_video,
                        lipsync_out, final_audio, target_wh=target_wh,
                        logo_png=logo_png, logo_corner=logo_corner,
                        logo_hold=logo_hold, logo_fade=logo_fade,
                        logo_rest=logo_rest, logo_pop=logo_pop,
                        keep_server_files=keep_server_files, use_gpu=use_gpu,
                        fullscreen_dropped=fullscreen_dropped)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                print(f"[警告] 对口型失败 {label} ({code})，跳过并继续：{e}")
                failures.append((f"{label} ({code})", str(e)))
                continue

            if union_ctx is not None:
                # 并集跳过 = 幂等复用 + 无驱动窗容器（TBDub 整容器显式拒属
                # 内容事实非失败，不再计失败，汇总归「跳过」）
                entry = (f"{label} ({code}): 生成 {gen} / 跳过 {skip_n} / "
                         f"失败 {fail_n}")
            else:
                entry = (f"{label} ({code}): 生成 {gen} / 幂等跳过 {skip_n} / "
                         f"失败 {fail_n}")
            if fail_n:
                unit = "容器" if union_ctx is not None else "span"
                failures.append((f"{label} ({code})",
                                 f"{fail_n} 个 {unit}/装配失败（失败 {unit} 保留原画面）"))
            else:
                succeeded.append(entry)
            print(f"  [{entry}]")

        # 并集远端临时件清理（上传容器/擦除容器/容器清单；调试模式保留）
        if union_ctx is not None and not keep_server_files:
            _union_cleanup_server(client, task_id, union_ctx)

    _print_lipsync_summary(succeeded, failures, skipped)
    return succeeded, failures, skipped


def _run_lipsync_stage(
    video_data: dict[Path, dict],
    skipped_videos: list[Path],
    target_codes: list[str],
    server_url: str,
    *,
    task_id_dir: Path | None = None,
    keep_server_files: bool = False,
    lipsync_clear_cache: bool = False,
    lipsync_reanalyze: bool = False,
    lipsync_face_ratio: float = 0.12,
    compress_target_short_side: int = 480,
    subtitle_mode: str | None = None,
    logo_png: Path | None = None,
    logo_corner: str = "auto",
    logo_hold: float = 60.0,
    logo_fade: float = 1.0,
    logo_rest: float = 2.0,
    logo_pop: bool = True,
    use_gpu: bool = False,
) -> None:
    """Step 4：两阶段口型对齐编排（串行组合入口）。

    4a 分析（语言无关，一次/任务）→ 4b 逐 span 逐语言生成（GPU 串行）→
    4c 客户端装配。lipsync_reanalyze=True 时 4a 跳过计划复用判定强制重分析。
    subtitle_mode 为 replace/erase-replace 且字幕计划有效非空时走双开并集路径
    （字幕段∪口型窗容器进出：切容器→容器级擦除→逐容器逐语言生成→三段式
    装配）；字幕计划零检出/帧域闸异常时告警退化为现行 span 精确路径；字幕
    计划缺失/陈旧 → 抛 ClientFatalError 硬中断（显式 --subtitle-mode 失约
    不降级，2026-12-08 拍板）。其余失败一律「警告并继续」，结束时打印成功/
    跳过/失败汇总；Ctrl+C 例外：通知服务端取消后原样上抛（外层走 130 退出链路）。

    本函数 = _lipsync_analyze + _lipsync_generate 的串行组合，供
    cloud_lipsync_runner 等独立消费方与既有测试复用；process_video_pipeline
    在 --lipsync 并行形态下直接调这两个阶段，以让分析（GPU）与 Step 3 成片
    烧录（CPU 旁路）重叠。
    """
    prepared, failures, skipped = _lipsync_analyze(
        video_data, skipped_videos, target_codes, server_url,
        task_id_dir=task_id_dir, lipsync_reanalyze=lipsync_reanalyze,
        use_gpu=use_gpu, lipsync_face_ratio=lipsync_face_ratio,
        compress_target_short_side=_lipsync_compress_short_side(
            compress_target_short_side, subtitle_mode))
    _lipsync_generate(
        prepared, target_codes, server_url,
        keep_server_files=keep_server_files,
        lipsync_clear_cache=lipsync_clear_cache, subtitle_mode=subtitle_mode,
        logo_png=logo_png, logo_corner=logo_corner, logo_hold=logo_hold,
        logo_fade=logo_fade, logo_rest=logo_rest, logo_pop=logo_pop,
        use_gpu=use_gpu, failures=failures, skipped=skipped)


def _archive_task_after_pipeline(
    video_data: dict[Path, dict],
    server_url: str,
    task_id_dir: Path | None = None,
) -> dict:
    """在视频翻译流水线全部完成后，归档服务端任务到 US3。

    P12/06 §71：missing 为空时声明完整去重集合一次；**每个不同 task_id
    各归档一次**，不漏后续。存在 missing（任一视频读不到 task_id）时
    完全不声明（残缺集合禁止声明），已知 ID 照旧逐个安全归档。
    返回归档结果 dict：
      {"declared": int, "archived": [id...], "failed": [id...],
       "missing": [视频路径...], "declare_ok": bool}
    missing = 读不到 task_id 的视频；declare_ok = 批次声明是否已上报
    （无活动会话视为 True；有 missing 时跳声明为 False）；declared =
    已声明的去重 ID 数（missing 或声明失败时为 0）。调用方据返回值决定
    是否交付确认（部分失败/缺 ID/声明失败不得误确认）。
    归档失败不影响已下载的翻译结果。
    """
    summary = {
        "declared": 0,
        "archived": [],
        "failed": [],
        "missing": [],
        "declare_ok": True,
    }
    if not video_data:
        return summary
    collected: list[str] = []
    try:
        from audio_translate import _load_task_id
        from remote_client import RemoteScriptClient

        seen_ids: set[str] = set()
        for video_path in video_data:
            try:
                tid = _load_task_id(video_path, task_id_dir=task_id_dir)
            except Exception as e:
                print(f"[警告] 读取 task_id 失败（{video_path}）：{e}")
                tid = None
            if not tid:
                summary["missing"].append(video_path)
                continue
            if tid not in seen_ids:
                seen_ids.add(tid)
                collected.append(tid)
    except Exception as e:
        print(f"[警告] 归档请求失败：{e}")
        print("服务端本地文件已保留，不影响已下载的翻译结果。")
        summary["missing"].extend(video_data.keys())
        # 全部视频记入 missing = 残缺集合：声明必然未上报（契约一致性，
        # 复审 P1——防御路径亦不得返回 declare_ok=True）
        summary["declare_ok"] = False
        return summary

    if summary["missing"]:
        print("[警告] 以下视频缺少 .vt_task_id，无法归档其服务端工作区：")
        for video_path in summary["missing"]:
            print(f"  - {video_path}")
        # 残缺集合禁止声明：子集声明会让调度端误把残缺集合当完整批次，
        # 比不声明更危险；已知 ID 仍继续逐个安全归档
        summary["declare_ok"] = False
        summary["declared"] = 0
    if not collected:
        print("[警告] 未找到 task_id，跳过归档")
        return summary

    _log("--- 归档任务到 US3 ---")
    # missing 为空时一次性声明本批完整 task_id 集合（服务端凭完整集合区分
    # 「首个子任务归档」与「整批交付」；无调度会话静默跳过视为已上报）
    if not summary["missing"]:
        try:
            summary["declare_ok"] = bool(
                scheduler_client.declare_batch_task_ids(collected))
        except Exception as e:
            summary["declare_ok"] = False
            print(f"[警告] 批量归属上报失败（不阻断归档）: {e}")
        summary["declared"] = len(collected) if summary["declare_ok"] else 0

    try:
        client = RemoteScriptClient(server_url)
    except Exception as e:
        print(f"[警告] 归档请求失败：{e}")
        print("服务端本地文件已保留，不影响已下载的翻译结果。")
        summary["failed"].extend(collected)
        return summary

    # 每个不同 task_id 各归档一次；单个失败记录后继续下一个，不漏后续
    for task_id in collected:
        try:
            _log(f"正在归档历史任务 (task_id={task_id})...")
            result = client.archive_task(task_id)
            if not isinstance(result, dict):
                result = {}
            status = result.get("status", "unknown")
            if status == "archived":
                uploaded = result.get("uploaded", 0)
                skipped = result.get("skipped", 0)
                _log(f"归档完成（task_id={task_id}）：上传 {uploaded} 个文件，"
                     f"跳过 {skipped} 个已存在文件。")
                _log("服务端本地文件已清理。")
                summary["archived"].append(task_id)
            elif status == "failed":
                error_msg = result.get("error", "未知错误")
                print(f"[警告] 归档失败（task_id={task_id}）：{error_msg}")
                print("服务端本地文件已保留，后续可手动重试归档。")
                summary["failed"].append(task_id)
            else:
                _log(f"归档结果（task_id={task_id}）：{status}")
                summary["failed"].append(task_id)
        except Exception as e:
            print(f"[警告] 归档请求失败（task_id={task_id}）：{e}")
            print("服务端本地文件已保留，不影响已下载的翻译结果。")
            summary["failed"].append(task_id)
    return summary


def _should_delete_translated_video(detail: dict | None,
                                    lang_dir_name: str) -> bool:
    """Step 2 编辑重跑成片删除判定（语言感知）。

    detail 缺失（仅有上传/删除动作、无句级变更日志，如改翻译字幕只动时间戳）
    按「无句级变更」处理——不删成片，final.mp3 重混后由 Step 3 的 mtime
    检查自动重合成。
    """
    detail = detail or {}
    if detail.get('asr_level'):
        return True  # ASR 级变更 = 全语言
    return bool(detail.get('lang_changed_stems', {}).get(lang_dir_name))


def _need_compressed_upload(enable_visual_diarization: bool,
                            lipsync: bool,
                            subtitle_mode: str | None = None,
                            lipsync_auto_outputs: list | None = None) -> bool:
    """Step 1 是否走压缩视频上传路径：-v / --lipsync / --subtitle-mode 任一
    开启即上传压缩视频（任一字幕模式都需要压缩视频做字幕分析）。

    编辑重跑且口型成片已在（lipsync_auto_outputs 非空）= 隐式续开口型阶段：
    该形态同样归入「需要压缩视频」口径（4a 计划若陈旧需重分析，分析源即
    压缩视频；压缩件缺失/旧于原片时由 _lipsync_prepare_plan 现场压缩）。
    """
    return (enable_visual_diarization or lipsync or _sub_mode_active(subtitle_mode)
            or bool(lipsync_auto_outputs))


def _subtitle_analyze_source(data: dict, video_path: Path) -> Path:
    """字幕分析的源文件：video_data 上传件优先；skipped 视频（成片已存在、
    本次翻译跳过，data 为空）用其目录下的压缩件——预分析曾失败的任务普通
    续跑时须就地补跑分析（2026-12-08 恢复路径）。压缩件缺失时返回该路径，
    由调用方 is_file 判定缺失即跳过（不退回原片，避免音频形态误传）。"""
    upload = data.get("upload")
    if upload:
        return Path(upload)
    return build_compressed_upload_path(video_path)


def _subtitle_prepare_stage(video_data: dict[Path, dict],
                            skipped_videos: list[Path],
                            server_url: str, *,
                            task_id_dir: Path | None = None,
                            use_gpu: bool = False,
                            edit_rerun: bool = False) -> dict[Path, bool]:
    """Step 1.5：字幕预分析（--subtitle-mode 任一模式，翻译前一次/任务）。

    逐视频（video_data 内有 upload 的；已存在成片且字幕计划在位的
    skipped_videos 跳过）：
    - 计划可复用（sidecar 口径版本 + 压缩件 md5 一致）→ 仅刷新服务端
      source.srt 副本（幂等同内容覆盖），打印「字幕计划复用」；
    - 需重析 → 压缩视频上传建任务（回传 task_id；一次运行共用一个任务，
      task_id 回写全部输入目录的 .vt_task_id，Step 2 读到同一任务复用，
      同名 dest 由服务端 size 比对跳过重复上传）→
      远程 subtitle_stage.py analyze → 计划/源 SRT/风格元数据原子下载 →
      写客户端陈旧判定 sidecar（subtitle-plan.meta.json）。
    失约即中断：客户端初始化失败 / 逐视频分析失败 → 抛 ClientFatalError
    硬中断（显式 --subtitle-mode 不降级，2026-12-08 拍板）。
    返回 {video_path: 是否生效}（诊断用；硬中断后分支不再到达）。
    edit_rerun=True 直接返回（本地/服务端产物已在，Step 2 照常消费）。
    """
    from audio_translate import (_compute_dest_dir, _load_task_id,
                                 _save_task_id_all)
    from remote_client import RemoteScriptClient

    effective: dict[Path, bool] = {}
    if edit_rerun:
        # 编辑重跑：服务端任务目录已有 source.srt，Step 2 照常消费
        return effective

    all_input_paths = list(video_data.keys())
    # skipped_videos（成片已存在、本次翻译跳过）也纳入：字幕计划缺失/不可读
    # 时须补跑预分析（普通续跑补不上计划），计划在位者循环内跳过。
    entries: list[tuple[Path, dict, bool]] = [
        (vp, data, False) for vp, data in video_data.items()]
    entries += [(vp, {}, True) for vp in skipped_videos if vp not in video_data]
    # 运行级 task_id 判定范围只含翻译视频（skipped 视频无上传件，不参与
    # 「多输入共用任务」一致性判定）
    if not all_input_paths and not entries:
        return effective
    # 运行级 task_id（对齐 audio_translate：一次运行共用一个任务）。
    # 批量模式读统一标记文件；非批量模式要求各视频目录标记一致（全缺 =
    # 新任务，全同 = 复用）。不一致/部分缺失时不介入，交由 Step 2
    # audio_translate 显式报错，避免跨任务混写。
    if task_id_dir is not None:
        run_task_id = _load_task_id(
            all_input_paths[0] if all_input_paths else entries[0][0],
            task_id_dir=task_id_dir)
    elif all_input_paths:
        ids = [_load_task_id(p) for p in all_input_paths]
        non_null = {i for i in ids if i}
        if len(non_null) > 1 or (non_null and any(i is None for i in ids)):
            print("[警告] .vt_task_id 不一致或部分缺失，跳过字幕预分析"
                  "（翻译阶段会显式报错）")
            return {p: False for p in all_input_paths}
        run_task_id = non_null.pop() if non_null else None
    else:
        run_task_id = _load_task_id(entries[0][0])

    try:
        client = RemoteScriptClient(server_url)
    except Exception as e:
        # 初始化失败 = 字幕链前置失约：显式 --subtitle-mode 硬中断，不降级
        _raise_subtitle_contract_error(
            f"字幕预分析客户端初始化失败: {e}")

    # ── 复用 task_id 的断点续跑接线（字幕预分析阶段）──
    # 症状：分配到的节点本地无该任务目录（US3 归档清场 / 换了节点），
    # 直接用该 task_id 上传 → 服务端 _validate_reuse_task_id 404。
    # 修法（对齐 audio_translate.py 既有用法）：
    #   1) task_exists 真 → 正常复用；
    #   2) task_exists 假 → restore_task 从 US3 归档拉回（工作区回来，服务端
    #      阶段缓存命中，直进后期链）；恢复后仍不存在 → 记毒 id；
    #   3) restore 也失败（双 404）→ 删毒 id 铸新任务（删除本地标记，
    #      后续自动建新任务）。
    if run_task_id and not client.task_exists(run_task_id):
        print(f"本地节点未找到任务 task_id={run_task_id}，正在从 US3 归档恢复...")
        restore_result = client.restore_task(run_task_id)
        if restore_result is not None and client.task_exists(run_task_id):
            if restore_result.get("status") == "restored":
                print(f"  US3 归档恢复完成：下载 {restore_result.get('downloaded', 0)} 个文件，"
                      f"跳过 {restore_result.get('skipped', 0)} 个已存在文件")
            print(f"发现已保存的 task_id={run_task_id}，复用该任务继续跑...")
        else:
            # 双 404：本地无、US3 无归档 → 该 id 已不可用，删除毒 id 重建
            print(f"[警告] task_id={run_task_id} 在节点与 US3 归档均不存在，"
                  f"删除失效任务标记并新建任务")
            _delete_task_id_marker(all_input_paths or [entries[0][0]],
                                    task_id_dir=task_id_dir)
            run_task_id = None
    for video_path, data, is_skipped in entries:
        if is_skipped:
            # 成片已存在故翻译跳过，但字幕计划若「缺失/不可读」（plan is
            # None）或「陈旧」（plan_staleness_reason 非 None，如分析口径
            # 版本变更/sidecar 缺失）则预分析曾失败或已过期，普通续跑须
            # 补跑分析（否则只能删成片才能补上计划）；计划在位且有效才维持
            # 跳过（现行为不变）。
            prev_segments = build_segments_dir(video_path)
            prev_plan, _prev_err = subu.load_subtitle_plan(
                subu.plan_path(prev_segments))
            prev_stale = subu.plan_staleness_reason(
                prev_plan,
                subu.load_plan_meta(subu.plan_meta_path(prev_segments)),
                None)
            if prev_plan is not None and prev_stale is None:
                continue
        analyze_source = _subtitle_analyze_source(data, video_path)
        if not analyze_source.is_file():
            if is_skipped:
                # 恢复路径无分析源（压缩件缺失且无法本地压缩）→ 计划补不上
                # = 字幕链前置失约，硬中断（不降级跑完没换字幕）
                _raise_subtitle_contract_error(
                    f"{video_path.name} 字幕计划缺失/陈旧且分析源缺失"
                    f"（{analyze_source.name}），无法补跑字幕分析")
            continue  # Step 1 抽取/压缩失败的视频已不在 video_data
        try:
            segments_dir = build_segments_dir(video_path)
            plan_file = subu.plan_path(segments_dir)
            plan, plan_err = subu.load_subtitle_plan(plan_file)
            if plan is None:
                print(f"  字幕计划不可用: {plan_err}")
            meta = subu.load_plan_meta(subu.plan_meta_path(segments_dir))
            source_md5 = lsu.compute_file_md5(analyze_source)
            task_id = run_task_id
            reason = subu.plan_staleness_reason(plan, meta, source_md5)
            if reason is None and not task_id:
                # 计划可复用但本地任务缺失：无任务可刷新 source.srt，须重建
                reason = '本地任务 ID 缺失，需重建服务端任务'
            dest_dir = _compute_dest_dir(video_path)
            remote_sub_dir = f"{dest_dir}/segments/{subu.SUBTITLE_DIRNAME}"

            if reason is None:
                # 复用：刷新服务端 source.srt（B 链翻译输入；幂等同内容覆盖）
                source_local = subu.source_srt_path(segments_dir)
                if not source_local.is_file():
                    raise RuntimeError(f"本地源字幕缺失: {source_local}")
                client.upload(
                    source_local, task_id=task_id,
                    dest_path=f"{remote_sub_dir}/"
                              f"{subu.SUBTITLE_SOURCE_SRT_FILENAME}")
                print(f"  字幕计划复用: {video_path.name}")
                effective[video_path] = True
                continue

            print(f"字幕计划需重新分析（{reason}）: {video_path.name}")
            remote_video = f"{dest_dir}/{video_path.name}"
            print(f"上传压缩视频做字幕分析: {analyze_source.name}...")
            result = client.upload(analyze_source, task_id=task_id,
                                   dest_path=remote_video)
            task_id = result["task_id"]
            # 注意：此处不回写 .vt_task_id——回写前必须完成「字幕分析 +
            # 必需产物下载」，否则分析/下载失败会留下毒 id（下一轮复用必 404）。
            # 内存里先记住，成功收尾（下方）才落盘。
            id_targets = list(dict.fromkeys([*all_input_paths, video_path]))
            print(f"远程字幕分析: {video_path.name}（GPU）...")
            _run_remote_script(client, "subtitle_stage.py",
                               ["analyze", remote_video], task_id, "字幕分析")
            # 计划 + 源字幕为必需产物；风格元数据缺失是服务端合法态
            # （analyze 已 WARN），贴字降级，不拖垮整步
            _atomic_download(
                client, task_id,
                f"{remote_sub_dir}/{subu.SUBTITLE_PLAN_FILENAME}",
                subu.plan_path(segments_dir))
            _atomic_download(
                client, task_id,
                f"{remote_sub_dir}/{subu.SUBTITLE_SOURCE_SRT_FILENAME}",
                subu.source_srt_path(segments_dir))
            try:
                _atomic_download(
                    client, task_id,
                    f"{remote_sub_dir}/{subu.SUBTITLE_STYLE_META_FILENAME}",
                    subu.style_meta_path(segments_dir))
            except Exception as e:
                print(f"  [警告] 风格元数据下载失败（贴字将降级）: {e}")
            plan_saved, _ = subu.load_subtitle_plan(
                subu.plan_path(segments_dir))
            subu.write_plan_meta(subu.plan_meta_path(segments_dir),
                                 analyze_source,
                                 analyzer_fp=(plan_saved or {})
                                 .get('analyzer_fp'))
            print(f"  字幕计划已保存: {plan_file}")
            # 分析 + 必需产物全部落地：此刻任务确定可用，才回写 task_id
            run_task_id = task_id
            _save_task_id_all(id_targets, task_id, task_id_dir=task_id_dir)
            effective[video_path] = True
        except KeyboardInterrupt:
            raise
        except ClientFatalError:
            raise
        except Exception as e:
            # 分析失败 = 字幕链前置失约：显式 --subtitle-mode 硬中断，不降级；
            # 错误信息带底层异常全文，让用户看出是哪个服务没起
            _raise_subtitle_contract_error(
                f"字幕分析失败 {video_path.name}: {e}")
    if effective:
        ok = sum(1 for v in effective.values() if v)
        print(f"--- 字幕预分析: 生效 {ok} / 失效 {len(effective) - ok} ---")
    return effective


# ============================================================
# Step 3.5：字幕替换装配（--subtitle-mode erase-replace：擦除原字幕 + 客户端贴字；
# replace：跳过擦除，基底直接贴字）
# ============================================================

def _subtitle_erase_all_done(segments_dir: Path,
                             expected_ids: set[str]) -> bool:
    """上次段级擦除是否全部成功（擦除结果凭据，防御式解析）。

    期望段 = 字幕计划的全部 segment_id；对账 json
    （subtitle-erase-result.json）的 segments 条目须全部 state=='done' 且
    output 非空。文件缺失 / 解析失败 / 任一条目非 done / 缺 segment_id →
    False（不跳过整段，重走擦除）。空期望集 → True。
    """
    if not expected_ids:
        return True
    result_path = (segments_dir / subu.SUBTITLE_DIRNAME /
                   _SUBTITLE_ERASE_RESULT_FILENAME)
    try:
        payload = json.loads(result_path.read_text(encoding='utf-8'))
        if not isinstance(payload, dict):
            return False  # 对账顶层非对象：按解析失败处理
        entries = payload.get('segments')
        if not isinstance(entries, list):
            return False
        done: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                return False  # 条目非对象：按解析失败处理
            sid = entry.get('segment_id')
            if not sid:
                return False  # 条目缺 segment_id：视同解析失败
            if entry.get('state') != 'done' or not entry.get('output'):
                return False
            done.add(str(sid))
    except Exception:
        return False  # 对账缺失/解析失败：判未就绪
    return expected_ids.issubset(done)


def _subtitle_products_ready(video_path: Path, base_video: Path,
                             segments_dir: Path, sub_plan: dict,
                             target_codes: list[str],
                             base_dims: tuple[int, int],
                             n_total_frames: int,
                             logo_png: Path | None,
                             *, require_erase: bool = True) -> bool:
    """全部目标语言的字幕替换成片是否已就绪（免重复切段/擦除/装配）。

    判定：该语言翻译成片存在且 `_sub` 成片存在、mtime 新于字幕计划/风格
    元数据/渲染就绪 SRT/基底视频/final.mp3/logo（erase-replace 模式另含
    现存段切片/擦除段）、分辨率==基底、总帧数==基底帧数；require_erase=True
    时另须上次段级擦除全部成功（凭据防「某段擦除失败 → 这次成功」被 mtime
    闸误判已就绪永远跳过）。翻译成片缺失的语言本次无工作，不计为
    「未就绪」。replace 模式（无擦除）传 require_erase=False。
    """
    clips: list[Path] = []
    erase_done = True
    if require_erase:
        expected_ids = {str(seg.get('segment_id'))
                        for seg in sub_plan.get('segments') or []
                        if seg.get('segment_id')}
        erase_done = _subtitle_erase_all_done(segments_dir, expected_ids)
        if not erase_done:
            # 首轮无任何凭据时不提示（避免误导）；有上一轮痕迹才提示重试
            if subu.erased_dir(segments_dir).is_dir() or \
                    (segments_dir / subu.SUBTITLE_DIRNAME /
                     _SUBTITLE_ERASE_RESULT_FILENAME).is_file():
                print("[提示] 上次字幕擦除未全部成功，本次重试")
        clips = sorted(subu.subtitle_dir(segments_dir).glob('*.mp4'))
        erased_dir = subu.erased_dir(segments_dir)
        if erased_dir.is_dir():
            clips += sorted(erased_dir.glob('*.mp4'))
    plan_file = subu.plan_path(segments_dir)
    style_meta = subu.style_meta_path(segments_dir)
    any_work = not erase_done
    for code in target_codes:
        out_video = build_translated_output_path(video_path, video_path, code)
        if not out_video.exists():
            continue  # 该语言本次不产出
        lang_dir_name = get_language_dir_name(code)
        final_audio = segments_dir / lang_dir_name / FINAL_AUDIO_FILENAME
        product = build_subtitle_output_path(out_video)
        render_ready = segments_dir / lang_dir_name / _RENDER_READY_SRT_FILENAME
        if not product.exists() or not final_audio.exists():
            any_work = True
            continue
        refs = [plan_file, style_meta, render_ready, base_video, final_audio,
                logo_png, *clips]
        refs = [f for f in refs if f is not None and f.exists()]
        if not refs or product.stat().st_mtime <= max(
                f.stat().st_mtime for f in refs):
            any_work = True
            continue
        try:
            info = lsu.probe_video_stream(product)
            frames = info['nb_frames'] or lsu.count_video_frames(product)
        except Exception:
            any_work = True
            continue
        if (info['width'], info['height']) != base_dims or \
                abs(frames - n_total_frames) > 1:
            any_work = True
    return not any_work


def _download_subtitle_erased(client, task_id: str, segments_dir: Path,
                              remote_out_dir: str, result_path: Path,
                              segments: list[dict], plan_file: Path,
                              base_dims: tuple[int, int]) -> tuple[
                                  dict[str, Path], list[str]]:
    """解析擦除对账并下载段级擦除产物。

    返回 ({segment_id: 本地路径}, 远端擦除文件相对路径列表)。
    本地已有同帧数/同分辨率产物且新于字幕计划时复用（不重复下载）；帧数
    复核不符不采用（该段保留原画面）。对账缺失/解析失败 → 空映射（全部
    段按原画面装配，擦除残留可见入告警）。
    """
    seg_info: dict[str, tuple[int, int]] = {}  # sid -> (start_1based, n_frames)
    for seg in segments:
        sid = seg.get('segment_id')
        if not sid:
            continue
        try:
            f0, f1 = subu.segment_frame_range(seg)
        except ValueError:
            continue
        seg_info[str(sid)] = (f0, f1 - f0 + 1)
    erased: dict[str, Path] = {}
    remote_files: list[str] = []
    try:
        payload = json.loads(result_path.read_text(encoding='utf-8'))
        entries = payload.get('segments') if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            entries = []
    except Exception as e:
        print(f"  [警告] 擦除对账文件不可读（按原画面装配）: {e}")
        entries = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sid = str(entry.get('segment_id') or '')
        info = seg_info.get(sid)
        if info is None:
            continue
        n_frames = info[1]
        if entry.get('state') != 'done' or not entry.get('output'):
            print(f"  [警告] 段 {sid} 擦除未成功"
                  f"（{entry.get('reason') or '无原因'}）——该段保留原画面")
            continue
        name = Path(str(entry['output'])).name
        remote_rel = f"{remote_out_dir}/{name}"
        remote_files.append(remote_rel)
        local = subu.erased_segment_path(segments_dir, name)
        reuse = False
        try:
            if local.is_file() and \
                    local.stat().st_mtime > plan_file.stat().st_mtime:
                info_local = lsu.probe_video_stream(local)
                frames = info_local['nb_frames'] or \
                    lsu.count_video_frames(local)
                reuse = (frames == n_frames and
                         (info_local['width'],
                          info_local['height']) == base_dims)
        except Exception:
            reuse = False
        if not reuse:
            try:
                _atomic_download(client, task_id, remote_rel, local_path=local)
                info_local = lsu.probe_video_stream(local)
                frames = info_local['nb_frames'] or \
                    lsu.count_video_frames(local)
                if frames != n_frames:
                    raise RuntimeError(f"帧数 {frames} != 段声明 {n_frames}")
                if (info_local['width'], info_local['height']) != base_dims:
                    raise RuntimeError("分辨率与基底视频不符")
            except Exception as e:
                print(f"  [警告] 段 {sid} 擦除产物下载/校验失败（{e}）"
                      f"——该段保留原画面")
                try:
                    local.unlink()
                except OSError:
                    pass
                continue
        erased[sid] = local
    return erased, remote_files


def _validate_subtitle_output(path: Path, n_total_frames: int,
                              base_dims: tuple[int, int],
                              base_fps: float) -> str | None:
    """字幕替换成片验收：音轨 / 帧率==基底 / 分辨率==基底 / 总帧数。"""
    try:
        info = lsu.probe_video_stream(path)
    except RuntimeError as exc:
        return str(exc)
    if not lsu.probe_has_audio(path):
        return "产物缺音轨"
    if abs(info['fps'] - base_fps) > 0.05:
        return f"帧率 {info['fps']:.3f} != 基底 {base_fps:.3f}"
    if (info['width'], info['height']) != base_dims:
        return (f"分辨率 {info['width']}x{info['height']} != 基底 "
                f"{base_dims[0]}x{base_dims[1]}")
    frames = info['nb_frames'] or lsu.count_video_frames(path)
    if abs(frames - n_total_frames) > 1:
        return f"总帧数 {frames} != 基底 {n_total_frames}（±1 容差）"
    return None


def _assemble_subtitle_video(base_video: Path, final_audio: Path,
                             clip_paths: list[Path],
                             clip_frames: list[tuple[int, int]],
                             n_total_frames: int, fps: float, out_path: Path,
                             *, base_dims: tuple[int, int], use_gpu: bool,
                             render_ready_srt: Path, style_meta_src: Path,
                             fonts_dir: Path, logo_png: Path | None,
                             logo_corner: str, logo_hold: float,
                             logo_fade: float, logo_rest: float,
                             logo_pop: bool) -> str | None:
    """字幕替换三段式装配：concat（基底+擦除段替换）→ 贴字 → mux。

    基底 = 字幕计划帧域所属视频（纯单开=原片 / -v 同开=压缩件），帧号取
    基底实测帧域（fps 由调用方 probe 传入，装配不做帧率转换）。擦除段缺失
    的段不传入（按未覆盖区处理，保留原画面/残留字幕）。成功返回 None；
    失败返回原因文本（产物同目录临时件装配→验收→原子替换，失败清理残件
    并保留旧产物）。
    """
    if len(clip_paths) != len(clip_frames):
        return (f"擦除段与帧区间数量不一致（{len(clip_paths)} vs "
                f"{len(clip_frames)}）")
    for clip in clip_paths:
        if not clip.is_file():
            return f"擦除段缺失: {clip}"
    if not final_audio.is_file():
        return f"最终音频缺失: {final_audio}"

    try:
        pieces = lsu.build_cover_pieces(n_total_frames, list(clip_frames),
                                        fps=fps)
    except ValueError as exc:
        return f"覆盖区帧域非法: {exc}"
    concat_flt = lsu.build_concat_filter(
        pieces, base_index=0, clip_input_base=1, out_label='[vcat]', fps=fps)

    nvenc_codec = detect_nvenc_encoder()
    if nvenc_codec is not None:
        vcodec_args = ['-c:v', nvenc_codec, '-preset', 'p5', '-cq', '19']
    else:
        vcodec_args = ['-c:v', 'libx264', '-preset', 'medium', '-crf', '18']

    # 落盘临时件与正式产物同目录（跨盘 os.replace 会失败，不用 tempfile 目录）
    tmp_path = out_path.with_name(out_path.stem + '.tmp' + out_path.suffix)
    try:
        with tempfile.TemporaryDirectory(prefix='subasm_') as td:
            tdir = Path(td)
            concat_tmp = tdir / 'concat.mp4'
            burned_tmp = tdir / 'burned.mp4'
            # 1) concat：基底（按帧号 trim，源网格）+ 擦除段 → 纯视频临时件
            flt_file = tdir / 'concat.txt'
            flt_file.write_text(concat_flt, encoding='utf-8')
            args = ['-i', str(base_video)]
            for clip in clip_paths:
                args += ['-i', str(clip)]
            args += ['-filter_complex_script', str(flt_file),
                     '-map', '[vcat]', *vcodec_args,
                     '-t', f"{n_total_frames / fps:.3f}",
                     str(concat_tmp)]
            _run_ffmpeg(args)

            # 2) 贴字：render_ready.srt + style_meta + 本地字体目录；缺任一项跳过
            video_for_mux = concat_tmp
            if not render_ready_srt.is_file():
                print(f"  [警告] 渲染就绪 SRT 缺失，本语言不贴字: "
                      f"{render_ready_srt.name}")
            elif not style_meta_src.is_file():
                print(f"  [警告] 字幕风格元数据缺失，本语言不贴字: "
                      f"{style_meta_src.name}")
            elif not fonts_dir.is_dir():
                print(f"  [警告] 字幕字体目录缺失，本语言不贴字（请放置字体到 "
                      f"{fonts_dir}）")
            else:
                from subtitle_render import burn_subtitles  # 惰性导入（PIL/wheel）
                warnings = burn_subtitles(concat_tmp, render_ready_srt,
                                          style_meta_src, fonts_dir, burned_tmp)
                for w in warnings:
                    print(f"  [贴字告警] {w}")
                video_for_mux = burned_tmp

            # 3) mux：final.mp3 整轨 + logo（与 Step 3 同款）。先写产物同目录
            #    临时件，验收通过才原子替换正式产物；失败保留旧产物。
            try:
                mux_audio_into_video(
                    video_for_mux, final_audio, tmp_path,
                    logo_png=logo_png, logo_corner=logo_corner,
                    logo_hold=logo_hold, logo_fade=logo_fade,
                    logo_rest=logo_rest, logo_pop=logo_pop)
            except Exception as exc:
                return f"混音失败: {exc}"
            reason = _validate_subtitle_output(tmp_path, n_total_frames,
                                               base_dims, fps)
            if reason is not None:
                return reason
            try:
                tmp_path.replace(out_path)
            except OSError as exc:
                # 归入 reason 协议走调用方既有重试环（如 Windows 目标文件被
                # 占用）；临时件残留由 finally 尽力清理，下轮 -y 覆盖可接受
                return f"装配产物落盘替换失败: {exc}"
            return None
    except RuntimeError as exc:
        return str(exc)
    except Exception as exc:
        return f"字幕替换装配失败: {exc}"
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _subtitle_cleanup_server(client, task_id: str,
                             remote_files: list[str]) -> None:
    """归档瘦身：删上传段切片/擦除段/对账文件远端件（尽力而为，失败仅告警）。"""
    if not remote_files:
        return
    try:
        client.delete_files(task_id, remote_files)
    except Exception as e:
        print(f"  [警告] 服务端字幕擦除临时文件删除失败: {e}")


def _run_subtitle_stage(
    video_data: dict[Path, dict],
    skipped_videos: list[Path],
    target_codes: list[str],
    server_url: str,
    *,
    task_id_dir: Path | None = None,
    enable_visual_diarization: bool = False,
    keep_server_files: bool = False,
    subtitle_mode: str = 'erase-replace',
    logo_png: Path | None = None,
    logo_corner: str = "auto",
    logo_hold: float = 60.0,
    logo_fade: float = 1.0,
    logo_rest: float = 2.0,
    logo_pop: bool = True,
    use_gpu: bool = False,
) -> None:
    """Step 3.5：字幕替换（--subtitle-mode replace/erase-replace 单开；双开由
    Step 4 承载）。recognize 模式不进入本阶段（只到 Step 2）。

    erase-replace（默认）：字幕计划可用性校验（复用序：加载 → 计划缺失/陈旧
    硬中断 → 空段告警跳过 → 帧域与基底差 >1 告警）→ 源网格直切段（帧数钉死）
    → 上传 → 现有 1:1 erase_batch 原样执行 → 下载段级擦除产物 → 逐语言三段式
    装配（concat 基底+擦除段替换 → 贴字 → 混音）→ `{stem}_translated_{lang}_sub.mp4`。
    replace：跳过切段/上传/远程擦除（原字幕不擦除），render_ready.srt 由
    Step 2 翻译链按 Step 1.5 的 source.srt 生成并经合成前同步落地 → 基底直接
    贴字 → 同款装配（覆盖区为空，concat 仅基底）→ 同产物名。

    基底裁定（总控 2026-12-03）：纯单开（无 -v 无 --lipsync）= 原片（压缩
    件源帧率保域 → 原片基底、原分辨率）；-v 同开 = Step 1 压缩件（720/25
    域，与并集链交付口径一致）。基底帧率与 plan 的 analyze_fps 非同一帧域
    （容差 0.01，只吸收记法噪声）时：纯单开回退压缩件（域恒匹配，720p
    交付），压缩件也缺/不符 → 跳过该视频（帧域无法对齐不错位出片）。n_total 与装配 fps 均取基底 probe 实测。

    前置失约（计划缺失/不可读/陈旧、客户端构造失败；erase-replace 另含计划/
    切片上传失败、远程擦除任务未成功）→ 抛 ClientFatalError 硬中断（显式
    --subtitle-mode 不降级，2026-12-08 拍板）；零检出（视频本无烧录字幕）
    属内容事实仍降级跳过。其余失败「警告并继续」（翻译成片照常交付）：单段
    擦除失败/产物不可用 → 该段保留原画面（残留字幕可见，§4.5 段级容错）；
    装配失败重试一次，仍失败保留旧产物；Ctrl+C 通知服务端取消后原样上抛
    （外层走 130 退出链路）。
    """
    from audio_translate import _compute_dest_dir, _load_task_id
    from remote_client import RemoteScriptClient

    all_entries = list(video_data.items()) + [
        (v, {"upload": v.with_suffix(".mp3")}) for v in skipped_videos
    ]

    try:
        client = RemoteScriptClient(server_url)
    except Exception as e:
        # 客户端构造失败 = 字幕链前置失约：显式 --subtitle-mode 硬中断
        _raise_subtitle_contract_error(
            f"字幕替换客户端初始化失败: {e}")
    succeeded: list[str] = []
    failures: list[tuple[str, str]] = []
    skipped = 0
    do_erase = _sub_mode_erases(subtitle_mode)

    # 重叠点 2：字幕段本地切分（CPU）与远程字幕擦除（GPU 串行）重叠。
    # 同一视频的擦除需要其段切片先上传（cut→upload→erase），无法自重叠；
    # 真正的重叠在跨视频：当前视频的远程擦除在飞时，本地单线程预切下一个
    # 视频的字幕段。预切是纯本地 ffmpeg（subu.cut_segment_clips 无网络/无
    # GPU），失败仅告警、由下一个视频进入主循环时按原副判据重切（失败不静默、
    # 不降级）。已切结果按 video_path 缓存，避免预切与主循环重复切同一批。
    prefetch_pool = ThreadPoolExecutor(max_workers=1,
                                       thread_name_prefix="subtitle-cut")
    cut_cache: dict[Path, list[Path]] = {}
    precut_future: dict | None = None  # {video_path, future}

    def _resolve_cut_inputs(entry_video: Path):
        """解析某视频「可安全预切」的切分输入（base_video / sub_plan / fps /
        segments_dir）；任何前置不满足（缺 task/计划不可读/零检出/陈旧/基底
        探测失败/帧域不符/帧率非法/成片已就绪）→ 返回 None（预切跳过，由主
        循环进入该视频时按原硬中断/跳过语义正式处置）。不抛致命错误——预切
        阶段不做 ClientFatalError 判定，避免在后台线程抛硬中断。"""
        seg_dir = build_segments_dir(entry_video)
        plan_file = subu.plan_path(seg_dir)
        s_plan, _err = subu.load_subtitle_plan(plan_file)
        if s_plan is None or not (s_plan.get('segments') or []):
            return None
        if subu.plan_staleness_reason(
                s_plan, subu.load_plan_meta(subu.plan_meta_path(seg_dir)),
                None) is not None:
            return None
        comp = build_compressed_upload_path(entry_video)
        s_base = (comp if (enable_visual_diarization and comp.is_file())
                  else entry_video)
        try:
            s_info = lsu.probe_video_stream(s_base)
        except Exception:
            return None
        try:
            s_fps = float(s_info['fps'] or 0)
        except (TypeError, ValueError):
            return None
        if s_fps <= 0:
            return None
        try:
            s_an_fps = float(s_plan.get('analyze_fps') or 0)
        except (TypeError, ValueError):
            s_an_fps = 0.0
        if not (s_an_fps > 0 and abs(s_an_fps - s_fps) <= 0.01):
            # 主循环此情形会回退压缩件或跳过；预切不抢跑，交给主循环裁定
            return None
        # 就绪免预切（镜像 span 侧 _slice_needed）：字幕替换成片已全部就绪的
        # 视频，主循环进该视频即整视频跳过、零动作；此处置若照常预切，段切片
        # 被 `-y` 重写翻新 mtime（subu.cut_segment_clips / lsu._run_ffmpeg 前置
        # -y），而 _subtitle_products_ready 的 refs 含原始段切片，就绪判定随之
        # 翻转 → 串行版应整视频跳过的视频被重新上传/擦除/装配，编辑重跑场景与
        # 串行版分叉。已就绪则不登记预切（不 submit、不写 cut_cache）。
        s_dims = (s_info['width'], s_info['height'])
        s_total = s_info['nb_frames'] or lsu.count_video_frames(s_base)
        try:
            if _subtitle_products_ready(entry_video, s_base, seg_dir, s_plan,
                                        target_codes, s_dims, s_total,
                                        logo_png):
                return None
        except Exception:
            # 就绪判定自身异常：不据此断言已就绪，交给主循环正式裁定
            pass
        return s_base, s_plan, s_fps, seg_dir

    def _schedule_precut(next_video: Path) -> None:
        nonlocal precut_future
        if next_video in cut_cache:
            return
        inputs = _resolve_cut_inputs(next_video)
        if inputs is None:
            return
        s_base, s_plan, s_fps, s_seg = inputs

        def _do_cut():
            return subu.cut_segment_clips(s_base, s_plan, s_seg,
                                          next_video.stem, fps=s_fps)

        precut_future = {'video_path': next_video,
                         'future': prefetch_pool.submit(_do_cut)}

    def _take_precut(video_path: Path) -> None:
        """若在飞行预切正对本视频，join 并把结果放入 cut_cache（失败仅告警，
        主循环随后按原判据正式切）。预切指向别的视频时，把它的结果也收进
        cut_cache（后续仍可用），失败吞掉。"""
        nonlocal precut_future
        if precut_future is None:
            return
        owner = precut_future['video_path']
        fut = precut_future['future']
        precut_future = None
        try:
            cut_cache[owner] = fut.result()
        except KeyboardInterrupt:
            raise
        except Exception as e:
            if owner == video_path:
                print(f"  [提示] 预切字幕段失败（进入该视频时重切）: {e}")

    # 有效条目列表（供预取下一条用）
    try:
        for entry_pos, (video_path, _data) in enumerate(all_entries):
            task_id = _load_task_id(video_path, task_id_dir=task_id_dir)
            if not task_id:
                print(f"[警告] 未找到 task_id，跳过字幕替换: {video_path.name}")
                skipped += 1
                continue
            dest_dir = _compute_dest_dir(video_path)
            segments_dir = build_segments_dir(video_path)
            label = video_path.name
            sub_plan_file = subu.plan_path(segments_dir)
            sub_plan, plan_err = subu.load_subtitle_plan(sub_plan_file)
            if sub_plan is None:
                # 失约（计划缺失/不可读）→ 硬中断，不跳过（显式 --subtitle-mode）
                _raise_subtitle_contract_error(
                    f"字幕计划不可用（{plan_err}），跳过即替换原字幕不生效: {label}")
            segments = sub_plan.get('segments') or []
            if not segments:
                # 零检出 = 内容事实（视频本无烧录字幕），非失约，维持降级跳过
                print(f"[提示] 字幕计划零检出（空 segments），跳过字幕替换: {label}")
                skipped += 1
                continue
            stale = subu.plan_staleness_reason(
                sub_plan, subu.load_plan_meta(subu.plan_meta_path(segments_dir)),
                None)
            if stale is not None:
                # 计划陈旧 = 前置失约（分析未按当前口径产出）→ 硬中断
                _raise_subtitle_contract_error(
                    f"字幕计划陈旧（{stale}），跳过即替换原字幕不生效: {label}")

            # 基底裁定：纯单开=原片；-v 同开=Step 1 压缩件（压缩失败回退原片）
            compressed = build_compressed_upload_path(video_path)
            base_video = (compressed
                          if (enable_visual_diarization and compressed.is_file())
                          else video_path)
            try:
                base_info = lsu.probe_video_stream(base_video)
            except Exception as e:
                print(f"[警告] 基底视频探测失败，跳过字幕替换 {label}: {e}")
                skipped += 1
                continue

            # 帧率域闸：字幕 plan 在分析件（Step 1 压缩件）帧域生成。纯单开以
            # 原片作基底仅当帧率域匹配；不匹配（NTSC 29.97 源被取整压缩成
            # 30fps 网格后 plan=30、原片=29.97，帧号换算随时长渐进漂移）→ 基底
            # 回退压缩件（域恒匹配，720p 交付）；压缩件也缺/不符 → 跳过该视频
            # （不错位出片，翻译照常）。analyze_fps 缺失按不匹配处理（防御）。
            try:
                analyze_fps = float(sub_plan.get('analyze_fps') or 0)
            except (TypeError, ValueError):
                analyze_fps = 0.0

            def _fps_domain_ok(info: dict) -> bool:
                # 容差只吸收浮点/记法噪声（如 29.97002997 vs 29.97），必须远小于
                # 整数帧率网格差：NTSC 29.97 与取整压缩的 30 网格相差 0.03，若
                # 用 0.5 容差会把本闸要防的帧域错位判成匹配
                cand_fps = float(info['fps'] or 0)
                return (cand_fps > 0 and analyze_fps > 0
                        and abs(analyze_fps - cand_fps) <= 0.01)

            if not _fps_domain_ok(base_info):
                fallback_info = None
                if base_video == video_path and compressed.is_file():
                    try:
                        fallback_info = lsu.probe_video_stream(compressed)
                    except Exception:
                        fallback_info = None
                if fallback_info is not None and _fps_domain_ok(fallback_info):
                    print(f"[警告] 源帧率与字幕计划帧域不符（原片 "
                          f"{float(base_info['fps'] or 0):g}fps vs 计划 "
                          f"{analyze_fps:g}fps），以压缩件为基底（720p 交付）"
                          f"防帧域错位")
                    base_video, base_info = compressed, fallback_info
                else:
                    print(f"[警告] 源帧率与字幕计划帧域不符（基底 "
                          f"{float(base_info['fps'] or 0):g}fps vs 计划 "
                          f"{analyze_fps:g}fps），字幕替换不生效（帧域无法对齐），"
                          f"跳过该视频: {label}")
                    skipped += 1
                    continue

            base_dims = (base_info['width'], base_info['height'])
            fps = float(base_info['fps'] or 0)
            if fps <= 0:
                print(f"[警告] 基底视频帧率不可用，跳过字幕替换: {label}")
                skipped += 1
                continue
            n_total = base_info['nb_frames'] or lsu.count_video_frames(base_video)
            try:
                plan_frames = int(sub_plan['analyze_frame_count'])
            except (KeyError, TypeError, ValueError):
                plan_frames = n_total
            if abs(plan_frames - n_total) > 1:
                print(f"  [警告] 字幕计划帧数 {plan_frames} 与基底视频 {n_total} "
                      f"相差 >1（装配以基底实测为准）")

            if _subtitle_products_ready(video_path, base_video, segments_dir,
                                        sub_plan, target_codes, base_dims,
                                        n_total, logo_png,
                                        require_erase=do_erase):
                print(f"  字幕替换成片已全部就绪，跳过（{label}）")
                continue

            remote_files: list[str] = []
            covered: list[tuple[str, tuple[int, int]]] = []
            if do_erase:
                # 1) 切段（源网格直切：无 fps 滤镜、无 scale，帧数钉死）
                #    优先取本视频的在飞/已完成预切结果（重叠点 2：上一视频擦除期已
                #    并切）；缺失或预切失败则按原判据正式切。
                _take_precut(video_path)
                clips = cut_cache.pop(video_path, None)
                if clips is None:
                    try:
                        print(f"  切字幕段 {len(segments)} 个（{label}，源帧率 "
                              f"{fps:g}fps、原分辨率，帧数钉死）...")
                        clips = subu.cut_segment_clips(base_video, sub_plan, segments_dir,
                                                       video_path.stem, fps=fps)
                    except KeyboardInterrupt:
                        raise
                    except Exception as e:
                        print(f"[警告] 字幕段切片失败 {label}: {e}，跳过字幕替换")
                        failures.append((label, f"cut_segments: {e}"))
                        continue

                remote_sub_dir = f"{dest_dir}/segments/{subu.SUBTITLE_DIRNAME}"
                remote_plan = f"{remote_sub_dir}/{subu.SUBTITLE_PLAN_FILENAME}"
                remote_out_dir = f"{remote_sub_dir}/{subu.SUBTITLE_ERASED_DIRNAME}"

                # 2) 上传 plan + 段切片（上传失败 = 服务不可达/契约失约 → 硬中断）
                try:
                    client.upload(sub_plan_file, task_id=task_id, dest_path=remote_plan)
                except Exception as e:
                    _raise_subtitle_contract_error(
                        f"字幕计划上传失败（{e}）——字幕服务不可达，"
                        f"替换原字幕无法执行")
                for attempt in (1, 2):
                    try:
                        for clip in clips:
                            rel = f"{remote_sub_dir}/{clip.name}"
                            client.upload(clip, task_id=task_id, dest_path=rel)
                            if rel not in remote_files:
                                remote_files.append(rel)
                        break
                    except Exception as e:
                        if attempt == 2:
                            _raise_subtitle_contract_error(
                                f"字幕段切片上传失败（{e}）——字幕服务不可达，"
                                f"替换原字幕无法执行")
                        print(f"  [提示] 字幕段切片上传第 1 次失败（{e}），"
                              f"重试一次")

                # 3) 段级擦除（现有 1:1 erase_batch 原样用）→ 下载擦除段
                #    重叠点 2：远程擦除前，登记下一个视频的字幕段本地预切——擦除在
                #    远程 GPU 队列阻塞期间，本地预切线程并行切下一视频的段。
                if entry_pos + 1 < len(all_entries):
                    _schedule_precut(all_entries[entry_pos + 1][0])
                result_path = (segments_dir / subu.SUBTITLE_DIRNAME /
                               _SUBTITLE_ERASE_RESULT_FILENAME)
                erased: dict[str, Path] = {}
                print(f"远程字幕擦除: {label}（{len(segments)} 段）...")
                try:
                    _run_remote_script(
                        client, "subtitle_stage.py",
                        ["erase_batch", remote_sub_dir, remote_plan,
                         remote_out_dir],
                        task_id, "字幕擦除", ok_codes=(0, 8))
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    # 远程擦除任务未成功 = 字幕服务不可达/契约失约 → 硬中断（不降级
                    # 出「原字幕+新贴字」错片）；单段擦除失败由对账结果按段保留原画面
                    _raise_subtitle_contract_error(
                        f"字幕擦除任务未成功（{e}）——字幕服务不可达，"
                        f"替换原字幕无法执行")
                # 对账文件：先删旧本地副本，防下载失败误读上一轮结果
                try:
                    result_path.unlink(missing_ok=True)
                except OSError:
                    pass
                result_rel = f"{remote_out_dir}/{_SUBTITLE_ERASE_RESULT_FILENAME}"
                try:
                    _atomic_download(client, task_id, result_rel, result_path)
                    remote_files.append(result_rel)
                except Exception as e:
                    print(f"  [警告] 擦除对账文件下载失败（按原画面装配）: {e}")
                erased, erased_remote = _download_subtitle_erased(
                    client, task_id, segments_dir, remote_out_dir, result_path,
                    segments, sub_plan_file, base_dims)
                remote_files.extend(erased_remote)

                # 可用擦除段 → (segment_id, 0-based 含端帧区间)，逐语言共用
                for seg in segments:
                    sid = seg.get('segment_id')
                    if not isinstance(sid, str) or sid not in erased:
                        continue
                    try:
                        f0, f1 = subu.segment_frame_range(seg)
                    except ValueError:
                        continue
                    if f0 < 0 or f1 >= n_total:
                        # 计划帧域与基底差 ±1 的边界段：超出基底即该段保留原画面，
                        # 防装配覆盖区越界（装配仍以基底实测帧域为准）
                        print(f"  [警告] 段 {sid} 帧域 [{f0},{f1}] 超出基底帧域 "
                              f"0..{n_total - 1}——该段保留原画面")
                        continue
                    covered.append((sid, (f0, f1)))
            # replace：跳过切段/上传/远程擦除（原字幕不擦除），covered 为空，
            # 装配时 concat 仅基底 → 直接贴字。

            # 4) 逐语言三段式装配
            for code in target_codes:
                out_video = build_translated_output_path(video_path, video_path,
                                                         code)
                if not out_video.exists():
                    print(f"[警告] 翻译成片不存在，跳过该语言字幕替换: "
                          f"{out_video.name}")
                    skipped += 1
                    continue
                lang_dir_name = get_language_dir_name(code)
                final_audio = segments_dir / lang_dir_name / FINAL_AUDIO_FILENAME
                if not final_audio.exists():
                    print(f"[警告] 最终音频缺失，跳过该语言字幕替换: {final_audio}")
                    failures.append((f"{label} ({code})", "final.mp3 缺失"))
                    continue
                product = build_subtitle_output_path(out_video)
                render_ready = (segments_dir / lang_dir_name /
                                _RENDER_READY_SRT_FILENAME)
                clip_paths = [erased[sid] for sid, _ in covered]
                clip_frames = [rng for _, rng in covered]

                # 装配幂等：产物新于全部输入且帧数/分辨率一致 → 跳过
                if product.exists():
                    refs = [sub_plan_file, subu.style_meta_path(segments_dir),
                            render_ready, base_video, final_audio, logo_png,
                            *clip_paths]
                    refs = [f for f in refs if f is not None and f.exists()]
                    if refs and product.stat().st_mtime > max(
                            f.stat().st_mtime for f in refs):
                        try:
                            info = lsu.probe_video_stream(product)
                            frames = info['nb_frames'] or \
                                lsu.count_video_frames(product)
                            fresh = ((info['width'], info['height']) == base_dims
                                     and abs(frames - n_total) <= 1)
                        except Exception:
                            fresh = False
                        if fresh:
                            print(f"  字幕替换成片已就绪，跳过: {product.name}")
                            succeeded.append(
                                f"{label} ({code}): 跳过（已就绪）")
                            continue

                for attempt in (1, 2):
                    if do_erase:
                        cover_note = (f"覆盖 {len(clip_paths)}/{len(segments)} 段："
                                      f"擦除段替换+贴字+混音")
                    else:
                        cover_note = "基底直接贴字+混音"
                    print(f"  装配字幕替换成片: {product.name}（{cover_note}）...")
                    reason = _assemble_subtitle_video(
                        base_video, final_audio, clip_paths, clip_frames,
                        n_total, fps, product, base_dims=base_dims,
                        use_gpu=use_gpu, render_ready_srt=render_ready,
                        style_meta_src=subu.style_meta_path(segments_dir),
                        fonts_dir=FONTS_DIR, logo_png=logo_png,
                        logo_corner=logo_corner, logo_hold=logo_hold,
                        logo_fade=logo_fade, logo_rest=logo_rest,
                        logo_pop=logo_pop)
                    if reason is None:
                        print(f"  字幕替换成片已保存: {product}")
                        break
                    print(f"  [装配失败·第 {attempt} 次] {reason}")
                else:
                    print(f"[警告] 字幕替换装配两次失败，保留旧产物: "
                          f"{product.name}")
                    failures.append((f"{label} ({code})", "装配两次失败"))
                    continue

                if do_erase:
                    missing = len(segments) - len(clip_paths)
                    if missing:
                        failures.append((f"{label} ({code})",
                                         f"{missing} 段擦除失败/不可用"
                                         f"（该段保留原画面）"))
                    else:
                        succeeded.append(f"{label} ({code}): 覆盖 "
                                         f"{len(clip_paths)}/{len(segments)} 段")
                else:
                    succeeded.append(f"{label} ({code}): 基底贴字")

            # 远端临时件清理（上传段切片/擦除段/对账；调试模式保留）
            if not keep_server_files:
                _subtitle_cleanup_server(client, task_id, remote_files)

    finally:
        # 收尾：任何退出路径（正常/致命/取消）都收掉在飞行预切线程，
        # 避免非守护线程阻塞进程退出（取消时本地 ffmpeg 随进程中断终止）。
        try:
            prefetch_pool.shutdown(wait=True)
        except KeyboardInterrupt:
            pass
    print(f"--- 字幕替换汇总: 成功 {len(succeeded)} / 跳过 {skipped} / "
          f"失败 {len(failures)} ---")
    for name, reason in failures:
        print(f"  失败: {name} —— {reason}")


# ============================================================
# 主流程
# ============================================================

def _sync_before_mux(video_data: dict[Path, dict],
                     skipped_videos: list[Path],
                     server_url: str,
                     task_id_dir: Path | None) -> None:
    """合成前文件同步检查：确保本地 segments 与服务端一致（所有模式统一执行）。

    防止服务端重新生成的文件（如 combined.mp3/final.mp3）未被下载到本地；
    批量模式下跳过的视频也同步（否则后续编辑重跑误判）。失败仅告警。
    """
    _log("合成前文件同步检查...")
    try:
        from remote_client import RemoteScriptClient
        from audio_translate import _sync_files, _compute_dest_dir, _load_task_id
        sync_client = RemoteScriptClient(server_url)
        all_videos = list(video_data.keys()) + list(skipped_videos)
        for video_path in all_videos:
            task_id = _load_task_id(video_path, task_id_dir=task_id_dir)
            if task_id:
                dest_dir = _compute_dest_dir(video_path)
                _sync_files(sync_client, task_id, video_path.parent,
                            sub_dir=dest_dir, since=0)
    except Exception as e:
        print(f"  [警告] 合成前文件同步检查失败: {e}")


def _precompute_logo_corners(video_data: dict[Path, dict],
                             skipped_videos: list[Path],
                             server_url: str,
                             logo_png: Path | None,
                             burn_logo_corner: str) -> dict:
    """mux 前批量预取视觉选角（逐视频一次服务端选角）。

    选角自带独立任务，与主任务解耦（主任务不存在也能选角）。必须在任何远程
    任务（口型分析等）开始前调用——服务端串行红线：客户端绝不同时发两个远程
    任务，mux 在 Thread B 与口型分析并行，本函数若晚于 4a 会在 /run 上撞 409。
    打标关闭或显式指定角时直接返回空 dict（零开销）。逐视频失败仅记 None
    （该视频回退统计选角），绝不抛异常、不阻断管线。
    """
    picks: dict = {}
    if logo_png is None or burn_logo_corner != "auto":
        return picks
    from remote_client import RemoteScriptClient
    client = RemoteScriptClient(server_url)
    for video_path in list(video_data.keys()) + list(skipped_videos):
        try:
            picks[video_path] = select_logo_corner(video_path, client=client)
        except Exception as exc:
            print(f"  [logo选角] {video_path.name} 视觉选角不可用，回退统计选角"
                  f"（{type(exc).__name__}）")
            picks[video_path] = None
    return picks


def _burn_translated_videos(video_data: dict[Path, dict],
                            skipped_videos: list[Path],
                            target_codes: list[str],
                            logo_png: Path | None,
                            burn_logo_corner: str,
                            burn_logo_hold: float,
                            burn_logo_fade: float,
                            burn_logo_rest: float,
                            burn_logo_pop: bool,
                            corner_picks: dict | None = None) -> None:
    """Step 3：逐语言逐视频把 final.mp3 合入画面产出翻译成片（本地 mux）。

    纯本地 CPU/ffmpeg 旁路：默认 `-c:v copy` 直拷（零 GPU），带 logo 时
    h264_nvenc 走专用编码块（不占 CUDA SM）——故可与 GPU 串行队列的远程
    阶段墙钟重叠（并行编排见 process_video_pipeline）。逐项失败仅告警并
    继续（该条翻译成片缺失，下游跳过该语言口型/字幕）。
    """
    # 视觉选角在 mux 前批量预取（_precompute_logo_corners，见 process_video_pipeline）：
    # 远程调用不能发生在本函数——它运行在 Thread B，与口型分析远程任务并行（服务端串行红线）

    for code in target_codes:
        _log(f"处理语言: {code}")
        # Step 1 因"目标视频已存在"被跳过的视频也参与合成检查：
        # 其 final.mp3 若在视频合成后被更新（如响度参数调整触发重新归一化），
        # 需重新合成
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
                # 视觉选角：打标开启且 corner=auto 时用 mux 前预取的服务端选角结果；
                # 无预取结果（未预取/服务端失败）维持 auto（mux 内部再走本地统计），
                # 显式指定角完全绕过视觉
                mux_corner = burn_logo_corner
                if logo_png is not None and burn_logo_corner == "auto":
                    picked = (corner_picks or {}).get(video_path)
                    if picked:
                        mux_corner = picked["corner"]
                        print(f"  [logo选角] 视觉选角生效: {mux_corner}")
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


def _run_lipsync_parallel(
    video_data: dict[Path, dict],
    skipped_videos: list[Path],
    target_codes: list[str],
    server_url: str,
    *,
    logo_png: Path | None,
    burn_logo_corner: str,
    burn_logo_hold: float,
    burn_logo_fade: float,
    burn_logo_rest: float,
    burn_logo_pop: bool,
    task_id_dir: Path | None,
    keep_server_files: bool,
    lipsync_clear_cache: bool,
    lipsync_reanalyze: bool,
    subtitle_mode: str | None = None,
    fullscreen_filter: bool = False,
    lipsync_face_ratio: float = 0.12,
    compress_target_short_side: int = 480,
    use_gpu: bool,
    corner_picks: dict | None = None,
) -> None:
    """Step 3 成片烧录（本地 CPU 旁路）∥ Step 4 口型分析（远程 GPU 队列）并行编排。

    时间线（用户 2026-12-09 拍板，GPU 串行红线已并入）：
      T0  Step 2 完成，一切分析材料就绪（VD 档案/句窗/原声分句/final.mp3）
      ├─ Thread B：Step 3 mux 烧录（本地 CPU/ffmpeg；copy 直拷零 GPU / nvenc
      │           走专用编码块不占 CUDA SM）——重叠点 1
      └─ 主线程：Step 4a 口型分析（远程 GPU，经 409 一对一队列串行）
      Step 4a 完成且 Thread B join（翻译成片齐备）后：Step 4b/4c 生成 + 装配
      （gate 在翻译成片就绪，依赖序不变；-v + 字幕模式双开的容器擦除仍在
      4b 内按 GPU 队列序串行：擦除先于生成）。

    并发形态 = 最小线程化：ThreadPoolExecutor(max_workers=1) 跑 Thread B，
    主线程驱动远程队列；两分支结果各自 _BranchError 聚合，join 后统一按
    原失败语义处置（不静默、不误判成功）：
      - Thread B（mux）失败：逐项 mux 内部已「警告并继续」，线程体本身不抛；
        兜底线程级异常仅告警（该阶段既有失败语义：翻译成片缺失，下游跳过）。
      - 主线程 4a 失败：analyze 内部已「警告并继续」，不外抛。
      - 4b/4c ClientFatalError（双开字幕链前置失约）：join Thread B 后上抛，
        干净整体失败（不留半途被误读为成功）。
      - Ctrl+C：两分支各自的取消链路（本地 ffmpeg 子进程随中断、远程
        client.cancel）生效；主线程 join Thread B 后原样上抛（外层 130 退出）。

    远程串行红线：客户端绝不同时发两个远程任务——4a 与 Thread B 的本地
    mux 并行，远程调用只在主线程一路推进（分析 → 擦除 → 生成），由服务端
    max_concurrent_tasks=1 + 409 天然兜底（服务端零改动）。
    """
    step_start = time.perf_counter()
    _log("--- 后期链并行: Step 3 成片烧录 ∥ Step 4a 口型分析 ---")

    def _burn_body():
        _log("--- Step 3: 合并音轨（本地 CPU 旁路，与口型分析并行）---")
        _burn_translated_videos(
            video_data, skipped_videos, target_codes, logo_png=logo_png,
            burn_logo_corner=burn_logo_corner, burn_logo_hold=burn_logo_hold,
            burn_logo_fade=burn_logo_fade, burn_logo_rest=burn_logo_rest,
            burn_logo_pop=burn_logo_pop, corner_picks=corner_picks)
        _log(f"Step 3 完成，耗时 "
             f"{_format_duration(time.perf_counter() - step_start)}")

    executor = ThreadPoolExecutor(max_workers=1,
                                  thread_name_prefix="step3-mux")
    prepared: list[dict] = []
    failures: list[tuple[str, str]] = []
    skipped = 0
    analyze_fatal: BaseException | None = None
    analyze_error: Exception | None = None
    burn_future = None
    try:
        # Thread B：本地 CPU 旁路（成片烧录）
        burn_future = executor.submit(_run_branch_capturing, _burn_body)

        # 主线程：远程 GPU 串行队列首段——4a 口型分析（与烧录重叠）
        _log("--- Step 4a: 口型分析（远程 GPU 串行队列）---")
        effective_short_side = _lipsync_compress_short_side(
            compress_target_short_side, subtitle_mode)
        try:
            prepared, failures, skipped = _lipsync_analyze(
                video_data, skipped_videos, target_codes, server_url,
                task_id_dir=task_id_dir, lipsync_reanalyze=lipsync_reanalyze,
                use_gpu=use_gpu, fullscreen_filter=fullscreen_filter,
                lipsync_face_ratio=lipsync_face_ratio,
                compress_target_short_side=effective_short_side)
        except ClientFatalError as e:
            # 双开字幕链前置失约（4a 不产生，防御未来）：join Thread B 后上抛
            analyze_fatal = e
        except KeyboardInterrupt:
            raise
        except Exception as e:
            # 阶段级异常（如客户端构造失败）沿用「口型失败不阻断」：记下，
            # join Thread B 后按告警收尾，不中断翻译成片交付
            analyze_error = e
        _log(f"Step 4a 完成，耗时 "
             f"{_format_duration(time.perf_counter() - step_start)}")

        # join Thread B（成片烧录）：成片就绪方可进入逐语言生成/装配（gate）。
        burn_result = _join_branch(burn_future)
        if burn_result is not None:
            # 线程级异常：mux 逐项失败本已「警告并继续」，此处仅兜底告警，
            # 不阻断口型链（口径：口型失败不阻断，翻译成片照常/已尽量交付）
            print(f"[警告] 成片烧录线程异常（不影响口型阶段）: "
                  f"{burn_result.exc}")
    except KeyboardInterrupt:
        # Ctrl+C：两分支各自的取消链路已生效；等 Thread B 收尾（本地 ffmpeg
        # 子进程随进程中断）后原样上抛，由外层统一走 130 退出。
        if burn_future is not None:
            try:
                _join_branch(burn_future)
            except KeyboardInterrupt:
                pass
        raise
    finally:
        executor.shutdown(wait=True)

    if analyze_fatal is not None:
        # 干净整体失败：Thread B 已 join（不留半途被误读为成功）
        raise analyze_fatal
    if analyze_error is not None:
        # 分析阶段级异常：口型链跳过，翻译成片照常交付（既有失败语义）
        print(f"[警告] 口型对齐阶段异常，已跳过: {analyze_error}")
        return

    # ── Step 4b/4c：逐 span/容器生成（远程 GPU 串行）+ 本地切/装配 ──
    step_gen_start = time.perf_counter()
    _log("--- Step 4b/4c: 口型生成与装配 ---")
    try:
        _lipsync_generate(
            prepared, target_codes, server_url,
            keep_server_files=keep_server_files,
            lipsync_clear_cache=lipsync_clear_cache, subtitle_mode=subtitle_mode,
            logo_png=logo_png, logo_corner=burn_logo_corner,
            logo_hold=burn_logo_hold, logo_fade=burn_logo_fade,
            logo_rest=burn_logo_rest, logo_pop=burn_logo_pop,
            use_gpu=use_gpu, failures=failures, skipped=skipped)
    except KeyboardInterrupt:
        raise
    except ClientFatalError:
        # 双开并集：显式 --subtitle-mode 字幕链前置失约 = 硬中断，不兜底降级。
        # Thread B 已 join（上方），此处上抛即干净整体失败，不留半途被误读。
        raise
    except Exception as e:
        # 兜底：阶段级异常也不中断已完成的翻译成片交付
        print(f"[警告] 口型对齐阶段异常，已跳过: {e}")
    _log(f"Step 4 完成，耗时 "
         f"{_format_duration(time.perf_counter() - step_gen_start)}")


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
    tts_speaker_mode: str = "multi",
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
    subtitle_mode: str | None = None,
    lipsync_clear_cache: bool = False,
    lipsync_reanalyze: bool = False,
    lipsync_face_ratio: float = 0.12,
    compress_target_short_side: int = 480,
    burn_logo: bool = True,
    burn_logo_image: Path | None = None,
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
        - enable_visual_diarization=False、lipsync=False、subtitle_mode=None：
          本地 ffmpeg 抽 mp3 -> 上传 mp3 给服务端，节省上传带宽
          （mp3 体积 ~ mp4 视频流的 1/10）。
        - 任一开关开启：本地压缩视频 -> 上传压缩版给服务端（原名上传，
          保持 stem 一致）。压缩口径按模式（--subtitle-mode 默认关）：
          · 纯 -v / 纯 --lipsync（无 --subtitle-mode）：compress_target_short_side
            （默认 480p，Basic 单人入口传 256）/25fps；
          · --subtitle-mode 单开（任一模式）：720p/源帧率（字幕坐标契约：
            不改帧率帧数）；
          · --subtitle-mode 与 -v/--lipsync 同开：720p/25fps（一份件两 analyze 共用）。
          -v 时供服务端在 diarization 阶段结合视觉信号辅助说话人切分；
          --lipsync 时作音源 + 口型分析源（口型服务归属链在压缩原始视频上跑）；
          --subtitle-mode 时作字幕分析源（翻译前预分析拿源 SRT）。
          最终合成视频仍使用本地高清原版。
    """
    if burn_logo_image is not None and not burn_logo_image.is_file():
        raise ValueError(f"--burn-logo-image 水印图不存在: {burn_logo_image}")
    use_gpu = detect_gpu_available()
    gpu_status = "GPU 加速" if use_gpu else "CPU 模式"

    target_codes = normalize_target_language_codes(targets)

    # 编辑重跑的口型成片自动刷新清单（隐式续开口型阶段，2026-12-12 用户
    # 裁决）：各视频×语言中已存在的口型成片；显式 -l 时置空（照常走原
    # 路径，下方门控不重复触发）。
    lipsync_auto_outputs = (
        [] if lipsync or not edit_rerun
        else _lipsync_auto_refresh_outputs(video_paths, target_codes))

    # 上传路径选择：-v / --lipsync / --subtitle-mode 任一开启 → 上传压缩视频；
    # 编辑重跑且口型成片已在（隐式续开口型）同样按「需压缩视频」口径计入
    # （4a 计划若陈旧需重分析，分析源即压缩视频）；全都不开 → 只传 mp3
    upload_compressed_video = _need_compressed_upload(
        enable_visual_diarization, lipsync, subtitle_mode, lipsync_auto_outputs)
    upload_mode = "上传视频" if upload_compressed_video else "上传音频"
    _log(f"处理 {len(video_paths)} 个视频文件... ({upload_mode}; 音轨合并: {gpu_status})")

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

            # 口型产物一并删除（-n 新任务整体重来时连
            # `_lipsync` 成片与计划一并删除；segments/ 内的口型工作目录
            # （segments/lipsync/ 与各语言 segments/<lang>/lipsync/）随下方
            # segments 整体删除覆盖，此处只清视频同目录的装配成片）
            for f in lsu.delete_lipsync_products(
                    video_path, target_codes,
                    build_translated_output_path, build_lipsync_output_path):
                print(f"[新任务] 删除口型产物: {f.name}")

            # 字幕替换成片（`_sub`）一并删除；segments/subtitle/ 随下方
            # segments 整体删除覆盖
            for f in subu.delete_subtitle_products(
                    video_path, target_codes,
                    build_translated_output_path, build_subtitle_output_path):
                print(f"[新任务] 删除字幕替换产物: {f.name}")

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
            if _sub_mode_active(subtitle_mode):
                # 字幕分析源压缩件按需生成（R4/R5）：仅当字幕计划「缺失/不可读
                # 或陈旧」时补跑分析才需要分析源——计划在位且有效则无人消费，
                # 跳过压缩（R5）。需要时镜像主路径三重复用校验（mtime 新于原片
                # + 短边相符 + 帧率相符），不符即重压（老任务遗留不同口径压缩
                # 件必须重压，防字幕 plan 帧域与切片帧域错位，R4）。
                segments_dir = build_segments_dir(video_path)
                prev_plan, _perr = subu.load_subtitle_plan(
                    subu.plan_path(segments_dir))
                prev_stale = subu.plan_staleness_reason(
                    prev_plan,
                    subu.load_plan_meta(subu.plan_meta_path(segments_dir)),
                    None)
                if prev_plan is None or prev_stale is not None:
                    compressed_path = build_compressed_upload_path(video_path)
                    try:
                        source_info = lsu.probe_video_stream(video_path)
                    except Exception as e:
                        source_info = None
                        print(f"[警告] 原视频探测失败，压缩件复用按目标短边"
                              f"判定: {e}")
                    target_short_side, target_fps = 720, 25
                    if not (enable_visual_diarization or lipsync):
                        source_fps = (int(round(source_info['fps']))
                                      if source_info is not None else 0)
                        if source_fps > 0:
                            target_fps = source_fps
                    source_short = (min(source_info['width'],
                                       source_info['height'])
                                    if source_info is not None else 0)
                    expected_short = (min(target_short_side, source_short)
                                      if source_short > 0
                                      else target_short_side)
                    reuse_compressed = False
                    if compressed_path.exists() and \
                            compressed_path.stat().st_mtime >= \
                            video_path.stat().st_mtime:
                        try:
                            comp_info = lsu.probe_video_stream(compressed_path)
                            actual_short = min(comp_info['width'],
                                               comp_info['height'])
                            actual_fps = comp_info['fps']
                            if actual_short == expected_short and \
                                    abs(actual_fps - target_fps) <= 0.5:
                                reuse_compressed = True
                            else:
                                print(f"[压缩件口径不符：实际 {actual_short}p/"
                                      f"{actual_fps:g}fps，期望 {expected_short}p/"
                                      f"{target_fps}fps，重新压缩]")
                        except Exception as e:
                            print(f"[压缩件探测失败：{e}，重新压缩]")
                    if reuse_compressed:
                        print(f"压缩视频已存在: {compressed_path.name}，"
                              f"跳过压缩。")
                    else:
                        try:
                            compress_video_for_upload(
                                video_path, compressed_path,
                                target_short_side=target_short_side,
                                target_fps=target_fps, use_gpu=use_gpu)
                            print(f"压缩视频（字幕预分析恢复源）: "
                                  f"{compressed_path.name}")
                        except Exception as e:
                            print(f"[警告] 压缩视频失败 {video_path}: {e}")
            continue

        if edit_rerun:
            # 编辑重跑模式：跳过音频提取/视频压缩，服务端文件已存在
            mp3_path = video_path.with_suffix(".mp3")
            video_data[video_path] = {"upload": mp3_path}
            continue

        if upload_compressed_video:
            # 压缩视频后上传，节省上传带宽。压缩口径矩阵（--subtitle-mode 默认关）：
            #   纯 -v / 纯 --lipsync（默认，无 --subtitle-mode）：
            #     compress_target_short_side/25fps（默认 480p，Basic 单人入口 256p）
            #   --subtitle-mode 单开（任一模式）：720p/源帧率（字幕坐标契约：不改帧率帧数）
            #   --subtitle-mode 与 -v/--lipsync 同开：720p/25fps（一份件两 analyze 共用）
            # -v：服务端 diarization 阶段结合视觉信号切分说话人；
            # --lipsync：压缩视频作音源 + 口型分析源；
            # --subtitle-mode：压缩视频作字幕分析源（翻译前预分析拿源 SRT）。
            # 最终合成视频仍使用本地高清原版（Step 3/4 中 mux/装配使用 video_path）
            compressed_path = build_compressed_upload_path(video_path)
            # 原视频视频流探测一次：短边供「不放大」期望口径，单开模式复用
            # 同一结果取源帧率（避免重复 ffprobe）
            try:
                source_info = lsu.probe_video_stream(video_path)
            except Exception as e:
                source_info = None
                print(f"[警告] 原视频探测失败，压缩件复用按目标短边判定: {e}")

            # 本任务期望的压缩口径（按模式矩阵；复用判断与压缩共用同一组值）
            target_short_side, target_fps, fps_note = compress_target_short_side, 25, "25fps"
            if _sub_mode_active(subtitle_mode):
                target_short_side = 720
                if not (enable_visual_diarization or lipsync):
                    # 字幕单开：口径 = 源帧率（坐标基准 = 分析视频自身帧域）
                    source_fps = (int(round(source_info['fps']))
                                  if source_info is not None else 0)
                    if source_fps > 0:
                        target_fps = source_fps
                        fps_note = f"源帧率 {source_fps}fps"
                    else:
                        print("[警告] 源帧率不可用，按 25fps 压缩")

            # 期望短边：镜像 compress_video_for_upload 的「不放大」语义——源
            # 短边小于目标时产物保持原分辨率。原视频探测失败（罕见）维持
            # 目标短边，复用判断会判不符并重压一次（可接受）。
            source_short = (min(source_info['width'], source_info['height'])
                            if source_info is not None else 0)
            expected_short = (min(target_short_side, source_short)
                              if source_short > 0 else target_short_side)
            short_note = ("（短边不放大）"
                          if expected_short < target_short_side else "")

            # 复用判断：mtime 新于原视频且口径一致才复用。老任务遗留不同口径
            # 的压缩件（如 480p/25）被换模式复用，会让字幕 plan 帧域与切片
            # 帧域错位，必须重压。帧率容差 0.5 吸收编码器帧率记法差：源
            # 29.97fps round 成 30 传入压缩，产物 r_frame_rate 常为
            # 30000/1001=29.97。
            reuse_compressed = False
            if compressed_path.exists() and \
                    compressed_path.stat().st_mtime >= video_path.stat().st_mtime:
                try:
                    comp_info = lsu.probe_video_stream(compressed_path)
                    actual_short = min(comp_info['width'],
                                       comp_info['height'])
                    actual_fps = comp_info['fps']
                    if actual_short == expected_short and \
                            abs(actual_fps - target_fps) <= 0.5:
                        reuse_compressed = True
                    else:
                        print(f"[压缩件口径不符：实际 {actual_short}p/"
                              f"{actual_fps:g}fps，期望 {expected_short}p/"
                              f"{target_fps}fps，重新压缩]")
                except Exception as e:
                    print(f"[压缩件探测失败：{e}，重新压缩]")
            if reuse_compressed:
                print(f"压缩视频已存在: {compressed_path.name}，跳过压缩。")
            else:
                # 先打印压缩口径（两种收尾共用），再按模式分流失败语义
                print(f"压缩视频到 {expected_short}p/{fps_note}{short_note}: "
                      f"{video_path.name}...")
                try:
                    # 传入目标短边（「短边不放大」由函数内部按源短边处理）
                    compress_video_for_upload(
                        video_path, compressed_path,
                        target_short_side=target_short_side,
                        target_fps=target_fps,
                        use_gpu=use_gpu,
                    )
                    orig_size = video_path.stat().st_size / (1024 * 1024)
                    comp_size = compressed_path.stat().st_size / (1024 * 1024)
                    print(f"压缩完成: {orig_size:.1f}MB -> {comp_size:.1f}MB")
                except Exception as e:
                    if _sub_mode_active(subtitle_mode) and not lipsync:
                        # --subtitle-mode 非 --lipsync 形态（含单开与 -vd 同开）：本压缩件即
                        # 字幕分析源，显式开关失约 = 硬中断——不得退回原片降级
                        # （否则分析跑原片、下游硬中断，错误源被掩盖）
                        _raise_subtitle_contract_error(
                            f"字幕分析源压缩失败 {video_path.name}: {e}")
                    print(f"压缩视频失败 {video_path}: {e}，回退到上传原视频")
                    compressed_path = video_path
            video_data[video_path] = {"upload": compressed_path}
            if enable_visual_diarization:
                print(f"视觉 diarization 已启用，将上传压缩视频: {compressed_path.name}")
            elif lipsync:
                print(f"口型对齐已启用，将上传压缩视频（音源 + 口型分析源）: {compressed_path.name}")
            else:
                print(f"字幕模式 {subtitle_mode} 已启用，将上传压缩视频（字幕分析源）: {compressed_path.name}")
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

    # ── Step 1.5: 字幕预分析（--subtitle-mode 任一模式）────────
    # 翻译前：压缩视频上传建任务 → subtitle analyze → 计划/源 SRT/风格元数据
    # 落本地；Step 2 服务端翻译链消费 source.srt（翻译尾按 source.srt 生成
    # render_ready.srt，replace 贴字亦依赖本步产出）。显式 --subtitle-mode
    # 前置失约（服务不可达/分析失败/计划缺失或陈旧）→ 抛 ClientFatalError
    # 硬中断，不降级继续（2026-12-08 拍板）。recognize 模式只到 Step 2 为止。
    if _sub_mode_active(subtitle_mode):
        _subtitle_prepare_stage(
            video_data, skipped_videos, server_url,
            task_id_dir=task_id_dir, use_gpu=use_gpu, edit_rerun=edit_rerun)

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
        audio_argv.extend(["--tts-speaker-mode", tts_speaker_mode])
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

        if upload_compressed_video and not edit_rerun:
            # -v：服务端开视觉 diarization；仅 --lipsync（未带 -v）：不开视觉
            # diarization，压缩视频只作音源 + 口型分析源
            if enable_visual_diarization:
                audio_argv.append("--enable-visual-diarization")
            # 构建上传文件名映射：压缩视频用原文件名上传，保持服务端 stem 一致
            # -e 跳过上传，upload_as_map 无意义且会把 -e 校验名错映射成视频原
            # 名（视频原名对服务端不可见，-e 校验必挂——basic 入口 + 音频形态
            # 任务死锁根因，2026-12-04）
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

        _log(f"调用 audio_translate.py 执行翻译管线...")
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
        # 成片删除语言感知：ASR 级变更 = 全语言；语言级句变更 =
        # 只删该语言成片；纯混音变更（无句级变更）不删——final.mp3 重混后由
        # Step 3 的 mtime 检查自动重合成
        if edit_rerun:
            import audio_translate as _at_module
            changed_dirs = _at_module.edit_rerun_had_changes
            if changed_dirs:
                change_details = _at_module.edit_rerun_change_details
                for video_path in video_data:
                    # dest_dir 与 audio_translate._compute_dest_dir 一致：父目录名
                    dest_dir = video_path.resolve().parent.name
                    if dest_dir not in changed_dirs:
                        continue
                    detail = change_details.get(dest_dir)
                    for code in target_codes:
                        if not _should_delete_translated_video(
                                detail, get_language_dir_name(code)):
                            continue  # 该语言无句级变更，成片不删（含 detail 缺失）
                        out_video = build_translated_output_path(video_path, video_path, code)
                        if out_video.exists():
                            try:
                                out_video.unlink()
                                print(f"[编辑重跑] 检测到句级变更，删除已翻译视频: {out_video.name}")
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

    # 品牌水印：默认打标；--burn-logo-image 指定自定义图（存在性已在入口校验）；
    # 用品牌默认图时资产缺失警告一次并降级为不打标，不阻断合成
    logo_png: Path | None = None
    if burn_logo:
        if burn_logo_image is not None:
            logo_png = burn_logo_image
        elif BRAND_LOGO_PATH.exists():
            logo_png = BRAND_LOGO_PATH
        else:
            print(f"[警告] 品牌水印 logo 资产缺失，本次合成不打标: {BRAND_LOGO_PATH}")

    # 合成前同步检查：Step 3（mux 需本地 final.mp3）与 Step 4（口型需本地
    # 压缩视频/ASR 句窗）都会消费本地 segments，串行版此处单次同步覆盖两者；
    # 并行版同样在重叠开始前一次性同步，两分支都读到一致本地状态。
    _sync_before_mux(video_data, skipped_videos, server_url, task_id_dir)

    # 视觉选角批量预取（选角自带独立任务；必须早于口型分析——服务端串行红线）
    corner_picks = _precompute_logo_corners(
        video_data, skipped_videos, server_url,
        logo_png, burn_logo_corner)

    # 编辑重跑 × 口型成片已在：隐式续开口型阶段（2026-12-12 用户裁决，
    # 长久机制——口型交付物必须与最新音频同步，不留滞后成片）。精准性由
    # 阶段内部既有幂等闸保证（plan 复用/容器复用/装配幂等）；口型成片
    # 不存在则不自动开口型，维持现状。
    if _lipsync_should_auto_refresh(lipsync, edit_rerun,
                                    lipsync_auto_outputs):
        _log("[编辑重跑] 检测到口型成片 "
             + '、'.join(p.name for p in lipsync_auto_outputs)
             + "，自动续开口型阶段精准刷新（幂等复用未变部分，仅重做失效容器）")
    if lipsync or _lipsync_should_auto_refresh(lipsync, edit_rerun,
                                               lipsync_auto_outputs):
        # ── 并行编排：Thread B（本地 CPU 旁路，Step 3 成片烧录）∥ 主线程
        #    （远程 GPU 串行队列，Step 4a 口型分析）——重叠点 1。
        #    分析完成且 Thread B join（成片就绪）后再驱动 4b/4c 生成与装配。
        _run_lipsync_parallel(
            video_data, skipped_videos, target_codes, server_url,
            logo_png=logo_png,
            burn_logo_corner=burn_logo_corner,
            burn_logo_hold=burn_logo_hold,
            burn_logo_fade=burn_logo_fade,
            burn_logo_rest=burn_logo_rest,
            burn_logo_pop=burn_logo_pop,
            task_id_dir=task_id_dir,
            keep_server_files=keep_server_files,
            lipsync_clear_cache=lipsync_clear_cache,
            lipsync_reanalyze=lipsync_reanalyze,
            subtitle_mode=subtitle_mode,
            fullscreen_filter=(asr_mode == "basic"),
            lipsync_face_ratio=lipsync_face_ratio,
            compress_target_short_side=compress_target_short_side,
            use_gpu=use_gpu,
            corner_picks=corner_picks,
        )
    else:
        # ── 串行：Step 3 成片烧录 → （--subtitle-mode 替换模式单开）Step 3.5 字幕替换 ──
        # Step 3 本地 CPU 旁路（mux），无 GPU 阶段可重叠，保持串行。
        _log("--- Step 3: 合并音轨 ---")
        _burn_translated_videos(
            video_data, skipped_videos, target_codes, logo_png=logo_png,
            burn_logo_corner=burn_logo_corner, burn_logo_hold=burn_logo_hold,
            burn_logo_fade=burn_logo_fade, burn_logo_rest=burn_logo_rest,
            burn_logo_pop=burn_logo_pop, corner_picks=corner_picks)
        _log(f"Step 3 完成，耗时 "
             f"{_format_duration(time.perf_counter() - step_start)}")

        # ── Step 3.5: 字幕替换（--subtitle-mode replace/erase-replace 单开；
        # 双开由 Step 4 承载）──
        # 条件：替换模式且未开 --lipsync（-v + 字幕模式无 --lipsync 也走本步；
        # recognize 只到 Step 2，不进本步）。erase-replace 擦除原字幕+贴字，
        # replace 仅贴字不擦除；翻译成片照常交付，失败一律警告并继续。必须
        # 早于 US3 归档（erase-replace 复用服务端任务目录做擦除）。
        if _sub_mode_replaces(subtitle_mode):
            step_start = time.perf_counter()
            _log("--- Step 3.5: 字幕替换 ---")
            try:
                _run_subtitle_stage(
                    video_data, skipped_videos, target_codes, server_url,
                    task_id_dir=task_id_dir,
                    enable_visual_diarization=enable_visual_diarization,
                    keep_server_files=keep_server_files,
                    subtitle_mode=subtitle_mode,
                    logo_png=logo_png,
                    logo_corner=burn_logo_corner,
                    logo_hold=burn_logo_hold,
                    logo_fade=burn_logo_fade,
                    logo_rest=burn_logo_rest,
                    logo_pop=burn_logo_pop,
                    use_gpu=use_gpu)
            except KeyboardInterrupt:
                raise
            except ClientFatalError:
                # 显式 --subtitle-mode 字幕链前置失约 = 硬中断（2026-12-08 拍板），
                # 不再兜底降级——原样上抛由入口 >>> ERROR + 非零退出
                raise
            except Exception as e:
                # 兜底：阶段级异常也不中断已完成的翻译成片交付
                print(f"[警告] 字幕替换阶段异常，已跳过: {e}")
            _log(f"Step 3.5 完成，耗时 "
                 f"{_format_duration(time.perf_counter() - step_start)}")

    # 交付确认（调度器）：整批最终交付成功且批次声明已上报才确认——归档
    # 存在部分失败、缺 task_id 或声明未上报时服务端持久副本不完整，不得
    # 误确认（任务状态以服务端为准）；-k 调试模式有意保留服务端文件，
    # 同样跳过确认并如实提示。
    _archive_ok = True
    if not keep_server_files:
        _archive_result = _archive_task_after_pipeline(
            video_data, server_url, task_id_dir=task_id_dir)
        _archived_n = len(_archive_result["archived"])
        _total_n = _archived_n + len(_archive_result["failed"])
        if _archive_result["failed"]:
            print(f"[说明] 存在归档失败的视频（{_archived_n}/{_total_n} 成功），"
                  f"交付确认未执行，任务状态以服务端为准。")
        if _archive_result["missing"]:
            print("[说明] 以下视频缺少 .vt_task_id，交付确认未执行，任务状态以服务端为准：")
            for _video_path in _archive_result["missing"]:
                print(f"  - {_video_path}")
        if (not _archive_result.get("declare_ok", True)
                and not _archive_result["missing"]):
            print("[说明] 批次声明未上报，交付确认未执行，任务状态以服务端为准。")
        _archive_ok = (not _archive_result["failed"]
                       and not _archive_result["missing"]
                       and _archive_result.get("declare_ok", True)
                       and bool(_archive_result["archived"]))
    else:
        _log("[调试模式] 保留服务端任务文件，跳过归档。")
        _archive_ok = False
        print("[说明] -k 调试模式：服务端文件保留，交付确认未执行，任务状态以服务端为准。")
    if _archive_ok:
        try:
            scheduler_client.confirm_active_delivery()
        except Exception as e:
            print(f"[警告] 交付确认失败（不影响已交付成片）: {e}")

    _log(f"流水线总耗时: {_format_duration(time.perf_counter() - pipeline_start)}")


# ============================================================
# 命令行入口
# ============================================================

# video pipeline
# 翻译模型 fallback 链：按顺序依次尝试，前一模型请求失败/译文验证不通过时切换下一个。
# 同一模型名可重复出现（如 deepseek-v4.1-flash 三次）：重复 N 次 = 占 N 个槽位、获得 N 次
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
    p = _LangArgParser(description="视频翻译：提取音频 -> 远程翻译 -> 本地视频同步")
    p.add_argument("inputs", nargs="+", help="本地视频文件路径列表（如 一个或者多个mp4）。")
    p.add_argument('--target', '-t', dest='targets', nargs='+', default=['en'], choices=ALL_TTS_LANGUAGE_CODES, help='要翻译输出的目标语言代码，默认：en（English）')
    p.add_argument('--source', '-s', required=True, choices=ALL_ASR_LANGUAGE_CODES, help='输入音频的源语言代码（必填，例如 en, zh）。源语言路由 ASR 引擎与识别模式，缺失即报错，不设默认值')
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
    p.add_argument('--tts-speaker-mode', choices=['single', 'multi'], default='multi', help='TTS 说话人模式: single=单人（TTS 克隆参考取上一句续写，00 原则 46）；multi=简单多人（两人对话不重叠，克隆参考恒用本句，默认）')
    p.add_argument('--enable-visual-diarization', '-vd', action=argparse.BooleanOptionalAction, default=False,
                   help='是否启用视觉辅助说话人切分（视觉 diarization）。默认关闭。'
                        '默认（未指定 --subtitle-mode 且不开 --lipsync）本地抽 mp3 上传服务端（带宽友好）；'
                        '开启时压缩视频后上传（--subtitle-mode 指定时 720p/25fps，'
                        '默认 480p/25fps），由服务端在 diarization 阶段结合人脸跟踪/嘴部运动等'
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
                        '核心用途：翻译文本后人工介入检查，核查字幕内容和翻译指南，确认无误后再继续后续流程。')
    p.add_argument('--new-task', '-n', action='store_true',
                   help='强制从头重新翻译：删除本地已翻译视频、segments 目录和 .vt_task_id 文件，'
                        '在服务端创建全新任务。用于需要完全重跑的场景。')

    
    return p


def main():
    p = build_arg_parser()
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

    # 解析服务端地址：--local 直连本机（调试用，不经调度器不计费）；
    # 云端走调度器任务流程：先登记任务（幂等键持久化于排序后首个输入目录
    # .vt_job.json，与 .vt_task_id 同目录约定），再排队分配节点
    if args.local:
        server_url = resolve_server(local=True)
    else:
        # 多输入续跑不受参数顺序影响（同批输入集合 → 同一状态目录）
        _job_state_dir = Path(min(str(vp.resolve()) for vp in video_paths)).parent
        if args.new_task:
            # -n 新任务：入池前清上次提交键，强制登记新任务
            scheduler_client.clear_submission_state(_job_state_dir)
        try:
            _session = scheduler_client.JobSession.ensure(
                state_dir=_job_state_dir, input_files=video_paths,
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
            tts_speaker_mode=args.tts_speaker_mode,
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
            keep_server_files=os.environ.get('VT_KEEP_SERVER_FILES') == '1',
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
        print("\n\n用户取消，视频翻译流程已中断。")
        sys.exit(130)
    except ClientFatalError as e:
        # 显式开关失约 = 硬中断：复用 audio_translate 的客户端可见错误码形态
        # （>>> ERROR: {code} | {message} + 非零退出），不降级继续
        print(f"{CLIENT_VISIBLE_LOG_PREFIX} ERROR: {e.code} | {e.message}")
        print("错误代码说明请参考: 错误代码说明.md")
        sys.exit(1)
    except Exception as e:
        print(f"错误: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
