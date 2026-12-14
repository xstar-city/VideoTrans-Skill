#!/usr/bin/env python3
"""品牌水印视觉选角（服务端化）：客户端抽帧上传，视觉模型调用在服务端执行。

视觉模型调用与统计硬守卫改判在服务端阶段执行（2026-12-13 起），客户端只做
低清抽帧、逐帧上传与结果映射，无需任何网关凭据。

职责分工：
- 客户端（本模块）：ffmpeg 低清抽帧 → 逐帧上传独立选角任务的 logo_frames/ →
  远程执行 logo_corner_stage.py → 下载 segments/logo-corner.json → 映射为
  选角结果或 None；下载后尽力清理帧目录与结果文件。选角使用独立任务（首帧
  上传自动建任务），不复用调用方主任务 id：不覆盖主任务元数据、不随主任务
  归档/恢复。
- 服务端（logo_corner_stage.py）：视觉模型选角 + 统计硬守卫改判；帧缺失/
  网关失败/超时/解析失败一律 status=fallback。

统计兜底不变：本模块任何失败返回 None，调用方维持 auto 由 mux 内部本地
统计兜底（detect_corner / pick_corner_from_scores）。客户端不持有任何
模型清单——模型优选序在服务端 stage 维护。

视觉抽帧时点（与 Common 统计侧 SAMPLE_FRACTIONS 解耦）：首帧取接近片头
（0.01），因为审核编号/台标横幅类占用常只出现在片头数秒——纯中段抽帧会
整段漏判。

入口 select_logo_corner 任何失败都不抛异常（返回 None）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from Common.video_utils.logo_overlay import compute_corner_scores
from Common.video_utils.probe import get_video_duration

# 视觉抽帧时点（0.01 片头帧理由见模块 docstring）
VISION_SAMPLE_FRACTIONS = (0.01, 0.3, 0.6, 0.85)

_FRAMES_DIRNAME = "logo_frames"
_RESULT_FILENAME = "logo-corner.json"

_VALID_CORNERS = ("tr", "br", "bl", "tl")

# 远程阶段脚本名（服务端目录内文件名即调用白名单）
_STAGE_SCRIPT = "logo_corner_stage.py"


def _extract_frames_to_dir(video_path, out_dir) -> list[Path]:
    """按 VISION_SAMPLE_FRACTIONS 时点抽 4 帧（720 宽 jpg，-q:v 3），落盘返回。

    低清抽帧只为视觉选角看构图，明确不用高清。ffmpeg 缺失/抽帧失败抛异常
    （由 select_logo_corner 兜底）；frames_provider 注入缝的默认实现。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    duration = get_video_duration(video_path)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg 未在 PATH 中找到")
    frames: list[Path] = []
    for i, frac in enumerate(VISION_SAMPLE_FRACTIONS, 1):
        out_path = out_dir / f"frame_{i:02d}.jpg"
        t = duration * frac
        cmd = [
            ffmpeg, "-y",
            "-ss", f"{t:.3f}", "-i", str(video_path),
            "-frames:v", "1",
            "-vf", "scale=720:-2",
            "-q:v", "3",
            "-f", "image2",
            str(out_path),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE)
        frames.append(out_path)
    missing = [p for p in frames if not p.exists()]
    if missing:
        raise RuntimeError(f"抽帧不完整，缺 {len(missing)} 帧")
    return frames


def _response_detail(exc, limit: int = 160) -> str:
    """提取 HTTP 错误响应体的 detail 字段（现场分辨白名单/可见性/占用闸门）。

    FastAPI HTTPException 的 body 形如 {"detail": "..."}；截断到 limit 字符、
    压平换行；响应缺失/解析失败/detail 非字符串返回空串。
    """
    resp = getattr(exc, "response", None)
    if resp is None:
        return ""
    try:
        payload = resp.json()
    except Exception:
        return ""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, str):
        return ""
    return " ".join(detail.split())[:limit]


def select_logo_corner(video_path, *, client, stat_scores=None,
                       frames_provider=None,
                       wait_timeout=600.0) -> dict | None:
    """视觉选角（服务端执行）：返回 {"corner", "reason", "model",
    "vision_corner", "detected", "stat_scores"} 或 None（任何失败不抛异常）。

    参数：
        client: RemoteScriptClient（调用方已 resolve 的服务端客户端）。
        stat_scores: 四角统计 score；None 时本地 compute_corner_scores 现算
            （失败得空 dict，不阻断视觉——守卫在服务端按空跳过）。
        frames_provider / wait_timeout: 测试注入缝与等待上限。

    选角使用独立任务（首帧上传自动建任务），不复用调用方主任务 id：不覆盖
    主任务元数据、不随主任务归档/恢复；节点被其他任务占用时 /run 返回 409，
    本函数按失败回退统计选角。

    返回字段与服务端 logo-corner.json 的 ok 终态一一对应；fallback/任何
    异常返回 None（调用方回退统计选角）。打印不出现模型名。
    """
    if client is None:
        return None
    resolved_task = None
    # 结果文件相对路径恒定；在 try 前赋值使任何已建任务的失败路径都能触发 finally 清理
    result_rel = f"segments/{_RESULT_FILENAME}"
    try:
        # 统计 score：失败得空 dict，不阻断视觉（守卫在服务端按空跳过）
        if stat_scores is None:
            try:
                stat_scores = compute_corner_scores(video_path) or {}
            except Exception:
                stat_scores = {}

        with tempfile.TemporaryDirectory(prefix="logo_vision_") as tmp:
            tmp_path = Path(tmp)
            # 低清抽帧（注入缝：测试传 frames_provider 免跑 ffmpeg）
            if frames_provider is not None:
                frames = frames_provider(video_path)
            else:
                frames = _extract_frames_to_dir(video_path, tmp_path / _FRAMES_DIRNAME)
            if not frames:
                print("[logo选角] 抽帧为空，回退统计选角")
                return None

            # 逐帧上传独立选角任务 logo_frames/（首帧自动建任务，后续帧链式复用）
            for i, frame in enumerate(frames, 1):
                info = client.upload(
                    frame, task_id=resolved_task,
                    dest_path=f"{_FRAMES_DIRNAME}/frame_{i:02d}.jpg")
                if isinstance(info, dict):
                    resolved_task = info.get("task_id") or resolved_task
            if not resolved_task:
                return None

            # 远程执行服务端选角 stage（视觉调用 + 统计硬守卫在服务端）
            client.run(_STAGE_SCRIPT,
                       ["--frames-dir", _FRAMES_DIRNAME,
                        "--stat-scores", json.dumps(stat_scores or {}, ensure_ascii=False),
                        "--out", result_rel],
                       task_id=resolved_task)
            client.wait(resolved_task, timeout=wait_timeout)

            # 下载解析
            tmp_out = tmp_path / _RESULT_FILENAME
            client.download(resolved_task, result_rel, tmp_out)
            payload = json.loads(tmp_out.read_text(encoding="utf-8"))

        if (isinstance(payload, dict) and payload.get("status") == "ok"
                and payload.get("corner") in _VALID_CORNERS):
            corner = payload["corner"]
            print(f"[logo选角] 服务端视觉选角生效: {corner}")
            return {
                "corner": corner,
                "reason": payload.get("reason") or "",
                "model": payload.get("model") or "",
                "vision_corner": payload.get("vision_corner") or corner,
                "detected": payload.get("detected") or {},
                "stat_scores": payload.get("stat_scores") or stat_scores or {},
            }
        print("[logo选角] 服务端视觉选角未生效（fallback），回退统计选角")
        return None
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        head = f"{type(exc).__name__}({status})" if status else type(exc).__name__
        body = _response_detail(exc)
        tail = f"：{body}" if body else ""
        print(f"[logo选角] 视觉选角失败（{head}{tail}），回退统计选角")
        return None
    finally:
        # 尽力清理服务端临时件（帧目录 + 结果文件）；清理失败不影响结论
        if resolved_task and result_rel:
            try:
                client.delete_files(resolved_task, files=[result_rel],
                                    dirs=[_FRAMES_DIRNAME])
            except Exception:
                pass
