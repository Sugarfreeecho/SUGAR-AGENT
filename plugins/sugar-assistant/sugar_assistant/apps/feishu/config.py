"""飞书 Web 兜底配置（统一服务 Web API 可选加速 + browser-use Web DOM 兜底）。

不再需要独立的 Playwright profile 或 CDP 端口配置：
Web DOM 直接复用宿主内置 `browser-use` 已配对的浏览器。
"""
from __future__ import annotations

import json
import os
from typing import Any

from ... import paths


def web_config_path() -> str:
    return os.path.join(os.path.dirname(paths.config_path()), "web.json")


def load_web_config() -> dict[str, Any]:
    try:
        with open(web_config_path(), "r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
    except Exception:
        raw = {}
    return {
        "enabled": bool(raw.get("enabled", False)),
        "tenant": str(raw.get("tenant") or os.environ.get("SUGAR_WEB_TENANT") or "").strip(),
        "timeout_ms": int(raw.get("timeout_ms", 15000)),
        "allow": [str(x) for x in (raw.get("allow") or []) if str(x).strip()],
    }


def save_web_config(patch: dict[str, Any]) -> dict[str, Any]:
    current = load_web_config()
    if "enabled" in patch:
        current["enabled"] = bool(patch["enabled"])
    if "tenant" in patch:
        current["tenant"] = str(patch["tenant"] or "").strip()
    if "timeout_ms" in patch:
        current["timeout_ms"] = max(3000, int(patch["timeout_ms"] or 15000))
    if "allow" in patch:
        raw_allow = patch["allow"]
        if isinstance(raw_allow, str):
            raw_allow = [item.strip() for item in raw_allow.replace("，", ",").split(",") if item.strip()]
        current["allow"] = [str(x).strip() for x in (raw_allow or []) if str(x).strip()]
    target = web_config_path()
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as fh:
        json.dump(current, fh, ensure_ascii=False, indent=2)
    return current
