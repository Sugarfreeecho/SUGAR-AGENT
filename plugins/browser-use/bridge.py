"""宿主内通用浏览器服务桥（应用无关原语层）。

只向经 `plugin_bus` 声明 `permissions.services=["browser"]` 的插件开放通用浏览器原语：
  status / tabs / navigate / find / snapshot / click / type / press_key
  file_upload / wait_for / capture_start / capture_stop

重要边界：
  * 本模块不包含任何具体网站/IM 的页面选择器或业务逻辑（如飞书/微信）；
  * 每次调用按 `run_id = f"plugin:{caller}:{scope}"` 绑定独立任务页，复用 `engine.mjs` 的 `runPages`；
  * 调用方权限与方法白名单由 `plugin_bus` 统一校验与审计。
"""
from __future__ import annotations

import asyncio
import os
from typing import Any

# 通用浏览器原语白名单（供 plugin_bus.register 复用）
PRIMITIVE_METHODS = frozenset({
    "status",
    "tabs",
    "navigate",
    "find",
    "snapshot",
    "click",
    "type",
    "press_key",
    "file_upload",
    "wait_for",
    "capture_start",
    "capture_stop",
})

_METHOD_TO_TOOL: dict[str, str] = {
    "tabs": "browser_tabs",
    "navigate": "browser_navigate",
    "find": "browser_find",
    "snapshot": "browser_snapshot",
    "click": "browser_click",
    "type": "browser_type",
    "press_key": "browser_press_key",
    "file_upload": "browser_file_upload",
    "wait_for": "browser_wait_for",
}

_LOOP: asyncio.AbstractEventLoop | None = None
_MANAGER: Any = None


def set_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _LOOP
    _LOOP = loop


def set_manager(manager: Any) -> None:
    global _MANAGER
    _MANAGER = manager


def _manager():
    return _MANAGER


def _runtime():
    manager = _manager()
    if not manager or not manager.active:
        raise RuntimeError("浏览器插件未启用")
    browser_id = manager.default_browser
    runtime = manager.runtimes.get(browser_id) if browser_id else None
    if runtime is None:
        raise RuntimeError("没有已配对的浏览器，请先在设置里连接")
    return runtime


def status() -> dict[str, Any]:
    """查询浏览器插件及默认配对浏览器的实时可用状态（不触碰页面）。"""
    manager = _manager()
    if not manager:
        return {"ok": False, "enabled": False, "paired": False, "reason": "浏览器插件未初始化"}
    if not manager.active:
        return {"ok": False, "enabled": False, "paired": False, "reason": "浏览器插件未启用"}
    browser_id = manager.default_browser
    runtime = manager.runtimes.get(browser_id) if browser_id else None
    if runtime is None:
        return {"ok": False, "enabled": True, "paired": False, "reason": "没有已配对的浏览器，请先在设置里连接"}
    connected = bool((getattr(runtime, "state", None) or {}).get("connected", True))
    return {
        "ok": connected,
        "enabled": True,
        "paired": True,
        "connected": connected,
        "browser_id": str(browser_id),
        "reason": "" if connected else "已配对浏览器当前未连接",
    }


def _scope_id(caller: str, params: dict[str, Any]) -> str:
    scope = str(params.get("scope") or "default").strip() or "default"
    return f"plugin:{caller}:{scope}"


async def _call_tool(caller: str, tool: str, arguments: dict[str, Any], *,
                     scope_id: str, timeout: int = 90) -> str:
    runtime = _runtime()
    payload = {
        "session_id": scope_id,
        "run_id": scope_id,
        "tool": tool,
        "arguments": arguments,
        "workspace": str(arguments.pop("_workspace", "") or os.getcwd()),
        "browser_context": None,
    }
    async with runtime.tool_gate:
        raw = await runtime.request("call", payload, timeout=timeout)
    if isinstance(raw, dict) and raw.get("isError"):
        raise RuntimeError(str(raw)[:300])
    content = raw.get("content") if isinstance(raw, dict) else raw
    if isinstance(content, list):
        parts = [str(item.get("text") or "") for item in content
                 if isinstance(item, dict) and item.get("type") == "text"]
        content = "\n".join(parts)
    return str(content or "")


def call_sync(caller: str, method: str, params: dict, timeout: int = 120) -> Any:
    """给非事件循环线程用的同步入口。"""
    if _LOOP is None:
        raise RuntimeError("浏览器桥尚未就绪（宿主循环未绑定）")
    future = asyncio.run_coroutine_threadsafe(execute(caller, method, params), _LOOP)
    return future.result(timeout)


async def execute(caller: str, method: str, params: dict | None = None) -> dict[str, Any]:
    if not caller:
        raise PermissionError("缺少调用方插件标识")
    if method not in PRIMITIVE_METHODS:
        raise PermissionError(f"方法 {method} 不在浏览器服务白名单")
    body = dict(params or {})
    if method == "status":
        return status()

    scope_id = _scope_id(caller, body)
    body.pop("scope", None)
    timeout = int(body.pop("timeout", 90) or 90)

    if method == "capture_start":
        runtime = _runtime()
        run_id = str(body.get("run_id") or scope_id)
        await runtime.request("capture_start", {"run_id": run_id}, timeout=30)
        return {"ok": True, "run_id": run_id}
    if method == "capture_stop":
        runtime = _runtime()
        run_id = str(body.get("run_id") or scope_id)
        records = await runtime.request("capture_stop", {"run_id": run_id}, timeout=30)
        return {"ok": True, "run_id": run_id, "capture": records}

    tool = _METHOD_TO_TOOL[method]
    text = await _call_tool(caller, tool, body, scope_id=scope_id, timeout=timeout)
    return {"ok": True, "tool": tool, "text": text}
