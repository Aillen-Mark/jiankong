#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""凭据读取小工具：环境变量优先，其次仓库根的 local_secrets.json。

local_secrets.json 已被 .gitignore 排除。示例见 local_secrets.example.json。
"""
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CACHE = None


def _load():
    global _CACHE
    if _CACHE is None:
        try:
            with open(os.path.join(_ROOT, "local_secrets.json"), encoding="utf-8") as f:
                _CACHE = json.load(f)
        except (FileNotFoundError, ValueError):
            _CACHE = {}
    return _CACHE


def secret(key, default=""):
    val = os.environ.get(key)
    if val:
        return val
    val = _load().get(key)
    return default if val in (None, "") else val


def headers(prefix):
    """按前缀（ROSTER_ / CARD_）生成请求头。"""
    return {
        "applyId": secret(prefix + "APPLY_ID"),
        "secretKey": secret(prefix + "SECRET_KEY"),
        "Content-Type": "application/json",
    }
