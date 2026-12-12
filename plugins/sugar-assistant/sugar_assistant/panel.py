"""控制台接口的纯数据层：汇总 Core、多应用及飞书四子通道状态矩阵。"""
from __future__ import annotations

import time
from typing import Any

from .apps.feishu.channels import web_api as feishu_web_api
from .apps.feishu.channels.web_dom import FeishuWebDomChannel
from .apps.feishu.config import load_web_config
from .apps.qq.app import qq_credentials_state
from .apps.wechat.app import wechat_account_state
from .config import Config


def status_payload(service: Any, console: Any, *, started_at: float = 0.0,
                   fallback_adapters: dict | None = None) -> dict:
    runtime_adapters = getattr(getattr(service, "runtime", None), "adapters", None)
    if isinstance(runtime_adapters, dict):
        adapters = runtime_adapters
    elif isinstance(fallback_adapters, dict):
        adapters = fallback_adapters
    else:
        adapters = {}
    config = Config.load()
    channels = []
    for name, cfg in sorted(config.channels.items()):
        adapter = adapters.get(name)
        health: dict[str, Any] = {}
        if adapter is not None and hasattr(adapter, "health"):
            try:
                health = adapter.health()
            except Exception as exc:
                health = {"error": str(exc)}
        channels.append({
            "name": name,
            "enabled": cfg.enabled,
            "quota": cfg.quota,
            "group_trigger": cfg.group_trigger,
            "allow_mention_all": cfg.allow_mention_all,
            "running": adapter is not None,
            "health": health,
        })
    sessions: list[str] = []
    if service is not None:
        store = service.runtime.sessions._store.read()  # noqa: SLF001
        sessions = list((store.get("sessions") or {}).keys())
    return {
        "ok": True,
        "plugin": "sugar-assistant",
        "core": service is not None,
        "uptime": round(time.time() - float(started_at or time.time())),
        "channels": channels,
        "web": web_status(),
        "web_api": web_api_status(),
        "wechat": wechat_account_state(),
        "qq": qq_credentials_state(),
        "warnings": config_warnings(adapters),
        "conversations": len(sessions),
        "persona": console.persona(),
    }


def web_api_status() -> dict:
    try:
        return feishu_web_api.status()
    except Exception as exc:
        return {"ready": False, "cookies": 0, "chats": 0, "error": str(exc)}


def web_status() -> dict:
    """飞书 Web DOM 兜底通道状态（底层复用宿主内置 browser-use）。"""
    try:
        dom = FeishuWebDomChannel(config_loader=load_web_config)
        return dom.health()
    except Exception as exc:
        return {"enabled": False, "available": False, "backend": "browser-use",
                "reason": f"读取失败：{exc}", "last": []}


def config_warnings(adapters: dict[str, Any] | None = None) -> list[str]:
    """汇总各应用配置告警；无运行态适配器时同时提示未启用通道并兜底读取飞书静态状态。"""
    warns: list[str] = []
    if adapters:
        for adapter in adapters.values():
            fn = getattr(adapter, "config_warnings", None)
            if callable(fn):
                try:
                    warns.extend(fn())
                except Exception:
                    pass
        return warns

    if adapters is not None:
        warns.append("当前没有已启用的 IM 通道，助手处于待机状态（无法收发消息）；请在下方绑定并启用至少一个通道")

    from . import identity

    web = web_status()
    api = web_api_status()
    mode = identity.current()
    if mode == "user" and not api.get("ready"):
        warns.append("当前是我的账号（User）模式，通道 3 飞书 Web 接口缺少登录 Cookie（web-cookies.json），将无法收发消息")
    if web.get("enabled") and not web.get("available"):
        warns.append(f"飞书浏览器兜底已启用但不可用：{web.get('reason') or '请先配对内置浏览器插件'}")
    return warns


def conversations_payload(service: Any) -> dict:
    if service is None:
        return {"items": []}
    raw = service.runtime.sessions._store.read().get("sessions") or {}  # noqa: SLF001
    items = [
        {
            "key": key,
            "session_id": value.get("session_id"),
            "title": value.get("title"),
            "principal": value.get("principal"),
            "last_used": value.get("last_used"),
            "kind": value.get("kind") or "p2p",
            "chat_id": key.rsplit(":", 1)[-1] if key.count(":") >= 2 else "",
            "identity": "user" if ":user:" in key else "bot",
            "chat_name": value.get("chat_name") or "",
            "work_dir": value.get("work_dir") or "",
        }
        for key, value in raw.items() if isinstance(value, dict)
    ]
    items.sort(key=lambda item: item.get("last_used") or 0, reverse=True)
    return {"items": items[:50]}


def list_models() -> list[dict]:
    import json
    from pathlib import Path

    from . import paths

    path = Path(paths.PROJECT_ROOT) / ".config" / "model_profiles.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = raw if isinstance(raw, list) else (raw.get("profiles") or list(raw.values()))
    rows = []
    for item in items:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        if item.get("enabled") is False:
            continue
        rows.append({"id": str(item["id"]), "name": str(item.get("name") or item.get("model") or item["id"])})
    return rows


def host_workspace() -> str:
    try:
        from agent_harness import WORK_DIR  # type: ignore

        return str(WORK_DIR)
    except Exception:
        return ""
