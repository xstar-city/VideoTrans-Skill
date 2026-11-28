#!/usr/bin/env python3
"""客户端本地配置注入：把客户端根目录 .env 中的 KEY=VALUE 写入环境变量。

用途：logo 视觉选角等模块经 NEWAPI_BASE_URL / NEWAPI_API_KEY 环境变量访问
new-api 网关，.env 提供本机默认配置；未配置时相应功能自动回退（如统计选角）。

语义要点：
- 一律 os.environ.setdefault：真实环境变量优先，绝不覆盖（支持临时覆盖与 CI）；
- .env 已被 .gitignore 排除，密钥不入库；
- 逐行解析 KEY=VALUE，跳过空行与 # 注释行，不做变量展开；重复调用幂等；
- 文件缺失/不可读/编码异常一律静默或警告降级返回 False，绝不抛异常
  （本函数被入口模块在 import 期调用，抛异常会炸翻全部翻译入口）。

适用范围：注入仅对「运行时读取」的环境变量生效（如 NEWAPI_BASE_URL /
NEWAPI_API_KEY）；import 期求值的键（VT_SCHEDULER_URL / VT_SCHEDULER_TOKEN，
remote_client 模块级常量，注入发生在其首次 import 之后）不适用，勿写入
.env 期待生效。

来源：2026-11-20 客户端网关配置拍板。
"""
from __future__ import annotations

import os
from pathlib import Path


def load_client_env(env_path=None) -> bool:
    """读取 .env 并以 setdefault 注入环境变量，返回是否成功加载了文件。

    文件不存在静默返回 False；不可读或编码异常（非 UTF-8）打印一行中文警告
    后返回 False——任何情况绝不抛异常。整行与等号两侧 strip，
    值不剥离内部内容；无等号的行跳过。
    """
    path = Path(env_path) if env_path is not None else Path(__file__).resolve().parent / ".env"
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError) as exc:
        print(f"[client_env] .env 读取失败，本次跳过 .env 注入（路径: {path}，原因: {exc}）")
        return False
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        os.environ.setdefault(key, value)
    return True
