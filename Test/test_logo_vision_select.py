#!/usr/bin/env python3
"""logo_vision_select 离线测试（自包含可直跑，全离线不跑 ffmpeg、不发网络请求）。

覆盖：正常选角落盘字段 / 模型1空内容降级模型2 / ```json fence 容错 /
corner 非法降级 / 全败 None / 未配置网关 None / 统计硬守卫改判 /
pick_corner_from_scores 纯函数四分支。

跑法：
    cd 对外客户端 && PYTHONIOENCODING=utf-8 \
      "D:/ProgramData/miniconda3/envs/videotrans/python.exe" Test/test_logo_vision_select.py
"""
from __future__ import annotations

import base64
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from logo_vision_select import (
    DEFAULT_VISION_MODELS,
    _extract_corner_json,
    pick_corner_from_scores,
    select_logo_corner,
)

# 伪造的小 jpg 字节（内容不影响离线流程——请求体只做 base64 拼装）
FAKE_JPG_B64 = base64.b64encode(b"\xff\xd8\xff\xe0fake-jpeg-bytes").decode("ascii")

# 未配置网关场景必须隔离环境变量
_GATEWAY_ENV_KEYS = ("NEWAPI_BASE_URL", "NEWAPI_API_KEY")


def _isolate_gateway_env() -> dict:
    """暂存并清除网关环境变量，返回备份供恢复。"""
    saved = {}
    for key in _GATEWAY_ENV_KEYS:
        saved[key] = os.environ.pop(key, None)
    return saved


def _restore_gateway_env(saved: dict) -> None:
    for key, value in saved.items():
        if value is not None:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)


def _ok_response(corner: str, reason: str = "画面留白多") -> dict:
    """构造合法 chat/completions 响应。"""
    content = json.dumps({"corner": corner, "reason": reason}, ensure_ascii=False)
    return {"choices": [{"message": {"content": content}}]}


def _record_poster(responses):
    """构造记录调用参数的 post_json mock：按调用次序返回 responses 列表内容。

    返回 (poster, calls)；calls 记录每次 (url, payload, headers, timeout_s)。
    """
    calls = []

    def poster(url, payload, headers, timeout_s):
        calls.append({"url": url, "payload": payload, "headers": headers,
                      "timeout_s": timeout_s})
        return responses[len(calls) - 1]

    return poster, calls


class TestSelectLogoCorner(unittest.TestCase):
    """select_logo_corner 主流程（frames_provider / stat_scores 注入，全离线）。"""

    def setUp(self):
        self._saved_env = _isolate_gateway_env()

    def tearDown(self):
        _restore_gateway_env(self._saved_env)

    def _fake_frames(self, video_path):
        return [FAKE_JPG_B64] * 4

    def test_normal_selection_fields(self):
        """正常选角：返回 dict 落盘全部字段，URL/头/模型/图像条数正确。"""
        poster, calls = _record_poster([_ok_response("br", "右下留白最多")])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test/v1", api_key="sk-test",
            post_json=poster, frames_provider=self._fake_frames,
            stat_scores={"tr": 0.0068, "bl": 0.0047, "br": 0.0002, "tl": 0.0085})
        self.assertIsNotNone(result)
        self.assertEqual(result["corner"], "br")
        self.assertEqual(result["vision_corner"], "br")
        self.assertEqual(result["reason"], "右下留白最多")
        self.assertEqual(result["model"], "qwen3.8-omni-flash")
        self.assertEqual(result["stat_scores"]["tl"], 0.0085)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], "http://gw.test/v1/chat/completions")
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer sk-test")
        self.assertEqual(calls[0]["headers"]["Content-Type"], "application/json")
        self.assertEqual(calls[0]["payload"]["model"], "qwen3.8-omni-flash")
        content = calls[0]["payload"]["messages"][0]["content"]
        self.assertEqual(len(content), 5)          # 4 张 image_url + 1 条 text
        image_items = [item for item in content if item["type"] == "image_url"]
        self.assertEqual(len(image_items), 4)
        for item in image_items:
            self.assertTrue(item["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        text = content[-1]["text"]
        self.assertIn("像素统计参考", text)
        self.assertIn("只输出 JSON", text)

    def test_empty_content_falls_to_second_model(self):
        """模型1 返回空 content → 降级模型2 成功。"""
        poster, calls = _record_poster([
            {"choices": [{"message": {"content": ""}}]},
            _ok_response("tr", "左上无字幕"),
        ])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=poster, frames_provider=self._fake_frames, stat_scores={})
        self.assertIsNotNone(result)
        self.assertEqual(result["model"], "glm-5.3-flash")
        self.assertEqual(result["corner"], "tr")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["payload"]["model"], DEFAULT_VISION_MODELS[1])

    def test_json_fence_tolerated(self):
        """```json fence 与前后杂文字都能解析出选角。"""
        content = "好的，我的选择如下：\n```json\n{\"corner\": \"bl\", \"reason\": \"左下最空\"}\n```\n以上。"
        poster, _ = _record_poster([{"choices": [{"message": {"content": content}}]}])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=poster, frames_provider=self._fake_frames, stat_scores={})
        self.assertIsNotNone(result)
        self.assertEqual(result["corner"], "bl")
        self.assertEqual(result["reason"], "左下最空")

    def test_invalid_corner_falls_to_second_model(self):
        """模型1 corner 非法 → 降级模型2。"""
        bad = json.dumps({"corner": "left", "reason": "非法角"}, ensure_ascii=False)
        poster, calls = _record_poster([
            {"choices": [{"message": {"content": bad}}]},
            _ok_response("tl", "右上被横幅占"),
        ])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=poster, frames_provider=self._fake_frames, stat_scores={})
        self.assertIsNotNone(result)
        self.assertEqual(result["model"], "glm-5.3-flash")
        self.assertEqual(result["corner"], "tl")
        self.assertEqual(len(calls), 2)

    def test_all_models_fail_returns_none(self):
        """两模型全败（请求抛异常 + 解析失败）→ 返回 None 不抛异常。"""
        def boom(url, payload, headers, timeout_s):
            raise OSError("连接失败")

        bad = "我觉得选右下角比较好"          # 无 JSON → 解析失败
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=boom, frames_provider=self._fake_frames, stat_scores={})
        self.assertIsNone(result)
        result2 = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=_record_poster([{"choices": [{"message": {"content": bad}}]}])[0],
            frames_provider=self._fake_frames, stat_scores={})
        self.assertIsNone(result2)

    def test_no_gateway_returns_none(self):
        """未配置网关（无参数、无环境变量）→ None + 回退统计日志。"""
        result = select_logo_corner("fake.mp4", frames_provider=self._fake_frames)
        self.assertIsNone(result)

    def test_env_gateway_used_when_no_explicit(self):
        """显式参数缺省时读环境变量；显式参数优先于环境变量。"""
        os.environ["NEWAPI_BASE_URL"] = "http://env-gw.test/v1/"
        os.environ["NEWAPI_API_KEY"] = "env-key"
        poster, calls = _record_poster([_ok_response("br")])
        result = select_logo_corner(
            "fake.mp4", post_json=poster, frames_provider=self._fake_frames,
            stat_scores={})
        self.assertIsNotNone(result)
        self.assertEqual(calls[0]["url"], "http://env-gw.test/v1/chat/completions")  # rstrip('/')
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer env-key")
        poster2, calls2 = _record_poster([_ok_response("br")])
        result2 = select_logo_corner(
            "fake.mp4", base_url="http://explicit.test", api_key="explicit-key",
            post_json=poster2, frames_provider=self._fake_frames, stat_scores={})
        self.assertIsNotNone(result2)
        self.assertEqual(calls2[0]["headers"]["Authorization"], "Bearer explicit-key")

    def test_stat_guard_overrides_vision(self):
        """守卫改判：视觉选 tl 撞常驻台标（0.05>0.012）→ 统计改判对角 br。"""
        poster, _ = _record_poster([_ok_response("tl", "没注意到台标")])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=poster, frames_provider=self._fake_frames,
            stat_scores={"tr": 0.0068, "bl": 0.0047, "br": 0.0002, "tl": 0.05})
        self.assertIsNotNone(result)
        self.assertEqual(result["vision_corner"], "tl")   # 视觉原始选择保留
        self.assertEqual(result["corner"], "br")          # 统计改判（tl 对角空闲）
        self.assertEqual(result["model"], "qwen3.8-omni-flash")
        self.assertIn("撞常驻台标", result["reason"])

    def test_stat_guard_not_triggered_below_threshold(self):
        """视觉角 score 未超阈值 → 不触发守卫，视觉选择直接生效。"""
        poster, _ = _record_poster([_ok_response("tl", "右上被横幅占")])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=poster, frames_provider=self._fake_frames,
            stat_scores={"tr": 0.0068, "bl": 0.0047, "br": 0.0002, "tl": 0.0085})
        self.assertIsNotNone(result)
        self.assertEqual(result["corner"], "tl")
        self.assertEqual(result["vision_corner"], "tl")

    def test_stat_guard_keeps_vision_least_corner_when_all_occupied(self):
        """四角全占且视觉已选最空角 → 守卫不否决，保留视觉选择与模型理由。"""
        poster, _ = _record_poster([_ok_response("tr", "四角均有内容，右上细节最少")])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=poster, frames_provider=self._fake_frames,
            stat_scores={"tr": 0.0474, "tl": 0.0763, "bl": 0.2445, "br": 0.3367})
        self.assertIsNotNone(result)
        self.assertEqual(result["corner"], "tr")
        self.assertEqual(result["vision_corner"], "tr")
        self.assertEqual(result["reason"], "四角均有内容，右上细节最少")

    def test_stat_guard_overrides_to_least_corner_when_all_occupied(self):
        """四角全占但视觉选了非最空角 → 守卫改判占用最低角（最空角）。"""
        poster, _ = _record_poster([_ok_response("br", "右下")])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            post_json=poster, frames_provider=self._fake_frames,
            stat_scores={"tr": 0.0474, "tl": 0.0763, "bl": 0.2445, "br": 0.3367})
        self.assertIsNotNone(result)
        self.assertEqual(result["corner"], "tr")
        self.assertEqual(result["vision_corner"], "br")
        self.assertIn("撞常驻台标", result["reason"])

    def test_custom_models_order(self):
        """显式 models 列表按顺序使用（默认列表不受污染）。"""
        poster, calls = _record_poster([_ok_response("br")])
        result = select_logo_corner(
            "fake.mp4", base_url="http://gw.test", api_key="k",
            models=["custom-model"], post_json=poster,
            frames_provider=self._fake_frames, stat_scores={})
        self.assertIsNotNone(result)
        self.assertEqual(result["model"], "custom-model")
        self.assertEqual(DEFAULT_VISION_MODELS, ["qwen3.8-omni-flash", "glm-5.3-flash"])


class TestExtractCornerJson(unittest.TestCase):
    """_extract_corner_json 纯函数。"""

    def test_plain_json(self):
        parsed = _extract_corner_json('{"corner": "br", "reason": "右下留白"}')
        self.assertEqual(parsed, {"corner": "br", "reason": "右下留白"})

    def test_fenced_and_surrounding_text(self):
        text = '前置说明\n```json\n{"corner": "tl", "reason": "左上干净"}\n```\n后缀'
        parsed = _extract_corner_json(text)
        self.assertEqual(parsed["corner"], "tl")

    def test_empty_and_none_content(self):
        self.assertIsNone(_extract_corner_json(""))
        self.assertIsNone(_extract_corner_json(None))
        self.assertIsNone(_extract_corner_json("没有任何大括号的文字"))

    def test_invalid_corner_and_bad_json(self):
        self.assertIsNone(_extract_corner_json('{"corner": "center"}'))
        self.assertIsNone(_extract_corner_json('{"corner": "br", "reason":'))  # 截断 JSON


class TestPickCornerFromScores(unittest.TestCase):
    """pick_corner_from_scores 纯函数四分支（阈值 0.012）。"""

    def test_no_occupied_returns_tr(self):
        """无占用（全低于阈值）→ tr 品牌默认位（2026-12-08 拍板）。"""
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0068, "bl": 0.0047, "br": 0.0002, "tl": 0.0085}),
            "tr")
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0, "bl": 0.0, "br": 0.0, "tl": 0.0}),
            "tr")

    def test_tl_occupied_returns_diagonal_br(self):
        """tl 占用 → 对角 br。"""
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0068, "bl": 0.0047, "br": 0.0002, "tl": 0.0386}),
            "br")

    def test_tr_occupied_returns_diagonal_bl(self):
        """tr 占用（score 最高）→ 对角 bl。"""
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.03, "bl": 0.0047, "br": 0.0002, "tl": 0.0085}),
            "bl")

    def test_diagonal_both_occupied_falls_to_priority(self):
        """tl 与 br 对角全占 → 优先级 [tr, br, bl, tl] 首个空角 tr（2026-12-08 拍板）。"""
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0068, "bl": 0.0047, "br": 0.03, "tl": 0.02}),
            "tr")

    def test_all_occupied_returns_least_occupied(self):
        """四角全占 → 回退占用最低角（最空角），不落默认位。"""
        self.assertEqual(
            pick_corner_from_scores({"tr": 0.0474, "tl": 0.0763, "bl": 0.2445, "br": 0.3367}),
            "tr")


if __name__ == "__main__":
    unittest.main(verbosity=2)
