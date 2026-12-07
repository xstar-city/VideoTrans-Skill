#!/usr/bin/env python3
"""品牌水印视觉选角：视觉模型看低清抽帧挑最空角，失败回退统计选角。

背景（2026-11-20 拍板）：四角统计检测只认常驻台标，对标题横幅类视频失灵
（全宽黑底横幅静态无细节、文字逐段变化非静态，四角交集≈空 → 全判无占用），
新增视觉模型选角放客户端。模型列表按 2026-11-20 同图实测计费 quota 排序：
qwen3.8-omni-flash（最便宜首选）→ glm-5.3-flash（备选）。

网关配置：本模块不建任何配置文件。网关接入由另一窗口的客户端网关配置
落地后由调用方改传（或经环境变量 NEWAPI_BASE_URL / NEWAPI_API_KEY 注入）；
均未配置时打日志回退统计选角（返回 None，调用方维持 auto 由 mux 内部
本地统计兜底）。

统计硬守卫：视觉所选角的统计 score > 0.012（实测有常驻台标，模型可能
看漏）且该角不是最空角 → 弃视觉选择，改用 pick_corner_from_scores 统计
改判；视觉已选最空角时保留视觉选择（四角全占时每个角都超阈值，不再一律
否决视觉的最空选择）。vision_corner 字段保留视觉原始选择。

入口 select_logo_corner 任何失败都不抛异常（返回 None）。
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from Common.video_utils.logo_overlay import (
    CORNER_OCCUPY_SCORE,
    SAMPLE_FRACTIONS,
    compute_corner_scores,
    pick_corner_from_scores,
)
from Common.video_utils.probe import get_video_duration

# 按 2026-11-20 同图实测计费 quota 排序（qwen3.8-omni-flash=36 最便宜首选，
# glm-5.3-flash=64 备选；deepseek-flash 空内容、gemini-3.5-flash-lite 213 不采用）
DEFAULT_VISION_MODELS = ["qwen3.8-omni-flash", "glm-5.3-flash"]

_VALID_CORNERS = ("tr", "br", "bl", "tl")

_PROMPT_HEADER = (
    "你在为品牌水印挑选叠加角。下面四张图取自同一视频的四个不同时间点，"
    "候选角为 tr（右上）/br（右下）/bl（左下）/tl（左上）。"
    "约束：不得遮挡标题横幅或文字、人脸或主体人物、底部字幕区、已有台标水印；"
    "在满足约束的角里选画面元素最少、留白最多的角；若四角均无占用默认 tr（2026-12-08 拍板）。"
    "若四角均有内容（无完全空闲角），选文字/图案细节最少、最不遮挡主体人物的角；"
    "底部全宽横幅通常最拥挤，优先避开底部两角。"
)


def _post_json_urllib(url: str, payload: dict, headers: dict, timeout_s: float) -> dict:
    """内置 HTTP 实现：urllib POST JSON，返回解析后的 JSON 响应（失败抛异常）。"""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_frames_b64(video_path: Path) -> list[str]:
    """按 SAMPLE_FRACTIONS 时点抽 4 帧（480 宽 jpg，-q:v 5 ≈ 质量 75），返回 base64。

    低清抽帧只为视觉选角看构图，明确不用高清；临时文件用完即删。
    供 frames_provider 注入缝的默认实现（测试注入伪造帧、不跑 ffmpeg）。
    """
    duration = get_video_duration(video_path)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg 未在 PATH 中找到")
    frames: list[str] = []
    tmp_paths: list[Path] = []
    try:
        for frac in SAMPLE_FRACTIONS:
            fd, tmp_name = tempfile.mkstemp(prefix="logo_vision_", suffix=".jpg")
            os.close(fd)
            tmp = Path(tmp_name)
            tmp_paths.append(tmp)
            t = duration * frac
            cmd = [
                ffmpeg, "-y",
                "-ss", f"{t:.3f}", "-i", str(video_path),
                "-frames:v", "1",
                "-vf", "scale=480:-2",
                "-q:v", "5",
                "-f", "image2",
                str(tmp),
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            frames.append(base64.b64encode(tmp.read_bytes()).decode("ascii"))
    finally:
        for tmp in tmp_paths:
            try:
                tmp.unlink()
            except OSError:
                pass
    return frames


def _extract_corner_json(content) -> dict | None:
    """从模型输出提取选角 JSON（容忍 ```json fence 与前后杂文字）。

    解析失败 / corner 非法 / 内容为空返回 None（调用方降级下一模型）。
    """
    if not content or not isinstance(content, str):
        return None
    text = content.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    corner = obj.get("corner")
    if corner not in _VALID_CORNERS:
        return None
    reason = obj.get("reason")
    return {"corner": corner, "reason": reason if isinstance(reason, str) else ""}


def _content_of_response(resp: dict) -> str:
    """提取 chat/completions 响应的首选 message.content（结构异常返回空串）。"""
    try:
        content = resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return ""
    return content if isinstance(content, str) else ""


def select_logo_corner(video_path, *, base_url=None, api_key=None, models=None,
                       timeout_s=90, post_json=None,
                       frames_provider=None, stat_scores=None) -> dict | None:
    """视觉模型选水印角，返回 {"corner", "reason", "model", "vision_corner",
    "stat_scores"} 或 None（任何失败都不抛异常）。

    网关配置解析顺序：显式参数 → 环境变量 NEWAPI_BASE_URL / NEWAPI_API_KEY
    → 均无则打日志回退统计选角返回 None。frames_provider / stat_scores 是
    测试注入缝：默认分别走 ffmpeg 低清抽帧与 Common 统计检测。

    返回字段：corner=最终选角（视觉选择或守卫改判）；reason=模型给出的理由
    （守卫改判时为改判说明）；model=产出视觉选择的模型名；vision_corner=视觉
    原始选择（守卫改判时与 corner 不同）；stat_scores=四角统计 score（统计
    检测失败时为空 dict，不阻断视觉）。
    """
    try:
        # 网关配置解析：显式参数 → 环境变量 → 均无回退统计
        base_url = base_url or os.environ.get("NEWAPI_BASE_URL")
        api_key = api_key or os.environ.get("NEWAPI_API_KEY")
        if not base_url or not api_key:
            print("[logo选角] 未配置网关，回退统计选角")
            return None

        # 统计 score：失败得空 dict，不阻断视觉
        if stat_scores is None:
            stat_scores = compute_corner_scores(video_path) or {}

        # 低清抽帧（注入缝：测试传 frames_provider 免跑 ffmpeg）
        if frames_provider is not None:
            frames = frames_provider(video_path)
        else:
            frames = _extract_frames_b64(Path(video_path))
        if not frames:
            print("[logo选角] 抽帧为空，回退统计选角")
            return None

        stat_line = ""
        if stat_scores:
            stat_line = (f"像素统计参考：tr={stat_scores.get('tr', 0.0):.4f} "
                         f"bl={stat_scores.get('bl', 0.0):.4f} "
                         f"br={stat_scores.get('br', 0.0):.4f} "
                         f"tl={stat_scores.get('tl', 0.0):.4f}"
                         f"（>{CORNER_OCCUPY_SCORE:g} 表示有常驻台标）")
        prompt = _PROMPT_HEADER
        if stat_line:
            prompt += "\n" + stat_line
        prompt += '\n只输出 JSON：{"corner": "tr|br|bl|tl", "reason": "≤40字"}'

        url = base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        poster = post_json if post_json is not None else _post_json_urllib
        if models is None:
            models = list(DEFAULT_VISION_MODELS)

        last_err = ""
        for model in models:
            payload = {
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image_url",
                         "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                        for b64 in frames
                    ] + [{"type": "text", "text": prompt}],
                }],
            }
            try:
                resp = poster(url, payload, headers, timeout_s)
            except Exception as exc:
                last_err = f"{model}: 请求失败（{exc}）"
                continue
            parsed = _extract_corner_json(_content_of_response(resp))
            if parsed is None:
                last_err = f"{model}: 输出解析失败或 corner 非法"
                continue
            vision_corner = parsed["corner"]
            # 统计硬守卫：视觉所选角实测有常驻台标、且并非最空角 → 弃视觉，统计改判
            # （四角全占时每个角都超阈值，视觉已选最空角则保留视觉选择）
            if stat_scores:
                least_corner = min(stat_scores, key=stat_scores.get)
                if (stat_scores.get(vision_corner, 0.0) > CORNER_OCCUPY_SCORE
                        and vision_corner != least_corner):
                    corner = pick_corner_from_scores(stat_scores)
                    print(f"[logo选角] 视觉选 {vision_corner} 撞台标且非最空角，统计改判 {corner}")
                    return {
                        "corner": corner,
                        "reason": f"视觉选 {vision_corner} 撞常驻台标，按像素统计改判",
                        "model": model,
                        "vision_corner": vision_corner,
                        "stat_scores": stat_scores,
                    }
            print(f"[logo选角] 来源={model} corner={vision_corner} reason={parsed['reason']}")
            return {
                "corner": vision_corner,
                "reason": parsed["reason"],
                "model": model,
                "vision_corner": vision_corner,
                "stat_scores": stat_scores,
            }
        print(f"[logo选角] 视觉选角失败（{last_err}），回退统计选角")
        return None
    except Exception as exc:
        print(f"[logo选角] 视觉选角异常（{exc}），回退统计选角")
        return None
