"""小Sugar助手 · 宿主生命周期与控制台后端。

启用后：校验配置 → 装配 Core → 拿宿主会话服务 → 起通道 → 挂 `/api/sugar-assistant/*`。
飞书 Web DOM 兜底统一经宿主 `plugin_bus` 调用内置 `browser-use` 通用原语，
不再维护独立 Playwright profile 或临时 HTTP 令牌通道。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
import types
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

for _name in [name for name in sys.modules if name == "sugar_assistant" or name.startswith("sugar_assistant.")]:
    del sys.modules[_name]

from sugar_assistant import paths  # noqa: E402
from sugar_assistant.config import Config  # noqa: E402
from sugar_assistant.console import ConsoleStore  # noqa: E402
from sugar_assistant.plugin import build_adapters, create_runtime  # noqa: E402
from sugar_assistant.service import SugarAssistantService, start_channels  # noqa: E402

if str(_PLUGIN_ROOT) in sys.path:
    sys.path.remove(str(_PLUGIN_ROOT))

try:
    from fastapi import APIRouter, Request  # type: ignore
    from fastapi.responses import JSONResponse  # type: ignore
except Exception:  # pragma: no cover
    APIRouter = None  # type: ignore
    Request = None  # type: ignore
    JSONResponse = None  # type: ignore

LOG = logging.getLogger("sugar_assistant")
STATE_DIR = paths.data_dir()
_LOGIN: dict = {"phase": "idle", "qrUrl": "", "error": "", "started_at": 0.0}


def _shared():
    """跨热重载的进程级抽屉。"""
    module = sys.modules.get("sugarstate")
    if module is None:
        module = types.ModuleType("sugarstate")
        sys.modules["sugarstate"] = module
    return module


def _svc():
    service = getattr(_shared(), "service", None)
    return service or globals().get("_service")


def _state_dir() -> str:
    return STATE_DIR


def _load_host():
    try:
        from remote_control.public import transport_context  # type: ignore
        from sugar_assistant.bridge.sugaragent import SugarAgentHost

        ctx = transport_context("sugar-assistant")
        service = getattr(ctx, "gateway_service", None)
        if service is None:
            return None
        factory = lambda: transport_context("sugar-assistant").gateway_service  # noqa: E731
        return SugarAgentHost(service, service_factory=factory)
    except Exception as exc:
        LOG.warning("小Sugar助手：未拿到宿主会话服务（%s），插件以只读状态启动", exc)
        return None


def _boot() -> tuple[SugarAssistantService | None, dict, ConsoleStore]:
    moved = paths.migrate_legacy()
    console: ConsoleStore = globals().get("_console") or ConsoleStore(_state_dir())
    globals()["_console"] = console
    if moved:
        console.log("migrated", files=moved, to=STATE_DIR)
        LOG.info("小Sugar助手：已把旧文件迁到 %s（%s）", STATE_DIR, ", ".join(moved))
    config = Config.load()
    host = _load_host()
    if host is None or not config.enabled:
        return None, {}, console
    bind = getattr(host, "bind_loop", None)
    if callable(bind):
        try:
            bind(asyncio.get_running_loop())
        except RuntimeError:
            pass
    adapters = build_adapters(config)
    runtime = create_runtime(config, host, adapters=adapters, console=console, state_dir=_state_dir())
    runtime.owner_chat_id = os.getenv("SUGAR_OWNER_CHAT_ID", "").strip()
    runtime.ack_enabled = os.getenv("SUGAR_ACK", "0").strip() not in {"", "0", "false", "no"}
    # v2 13.1 默认 400ms 合并窗 + 14.5 900s 无输出看门狗
    service = SugarAssistantService(
        runtime,
        relay_timeout=float(os.getenv("SUGAR_WATCHDOG_SEC", "900") or 900),
        merge_window_ms=int(os.getenv("SUGAR_MERGE_MS", "400") or 400),
    )

    def _reconcile() -> None:
        try:
            report = runtime.reconcile_stale_ops()
            if report:
                logging.getLogger("sugar_assistant").info("启动对账：%s", report)
        except Exception:
            logging.getLogger("sugar_assistant").exception("启动对账失败（不影响消息处理）")

    threading.Thread(target=_reconcile, name="sugar-reconcile", daemon=True).start()
    return service, adapters, console


async def start(context, _plugin):
    if globals().get("_service") is not None or globals().get("_adapters"):
        try:
            await stop(context, _plugin)
        except Exception as exc:
            LOG.warning("小Sugar助手：旧实例清理失败（%s）", exc)
    _reload_plugin_modules()
    service, adapters, console = _boot()
    globals()["_service"] = service
    globals()["_adapters"] = adapters
    globals()["_started_at"] = time.time()
    _shared().service = service
    _shared().adapters = adapters
    console.log("start", pid=os.getpid(), started=int(time.time()))
    if service is None:
        console.log("boot_skipped", reason="没有宿主会话服务或配置关闭")
        LOG.warning("小Sugar助手：Core 未启动（无宿主服务或 enabled=false）")
        return
    failures = await start_channels(adapters, service.handle)
    for name, reason in failures:
        console.log("channel_failed", channel=name, reason=reason)
    console.log("boot", channels=sorted(adapters), failures=[name for name, _ in failures])
    LOG.info("小Sugar助手：Core 已装配（通道 %s）", sorted(adapters) or "无")


def _reload_plugin_modules() -> None:
    import importlib

    names = [name for name in list(sys.modules) if name.startswith("sugar_assistant")]
    for name in sorted(names, key=lambda item: item.count("."), reverse=True):
        module = sys.modules.get(name)
        if module is None:
            continue
        try:
            importlib.reload(module)
        except Exception as exc:  # pragma: no cover
            LOG.warning("小Sugar助手：模块 %s 重载失败（%s）", name, exc)


async def stop(_context, _plugin):
    service = globals().pop("_service", None)
    adapters = globals().pop("_adapters", {}) or {}
    for name, adapter in adapters.items():
        try:
            await adapter.stop()
        except Exception as exc:
            LOG.warning("小Sugar助手：通道 %s 停止失败（%s）", name, exc)
    if service is not None:
        await service.close()


# ---------------------------------------------------------------- 设置页 API
def _config_path() -> str:
    return paths.config_path()


def _read_config_file() -> dict:
    path = _config_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def install(app, context, plugin) -> None:
    if APIRouter is None:  # pragma: no cover
        LOG.warning("小Sugar助手：宿主没有 fastapi，设置页接口未挂载")
        return

    _shared().app = app
    router = APIRouter(prefix="/api/sugar-assistant")

    def console() -> ConsoleStore:
        store = globals().get("_console")
        if store is None:
            store = ConsoleStore(_state_dir())
            globals()["_console"] = store
        return store

    @router.get("/status")
    async def status():
        from sugar_assistant import panel

        service = _svc()
        return await asyncio.to_thread(
            panel.status_payload,
            service,
            console(),
            started_at=globals().get("_started_at") or 0.0,
            fallback_adapters=(globals().get("_adapters") or getattr(_shared(), "adapters", None)),
        )

    @router.get("/conversations")
    async def conversations():
        from sugar_assistant import panel

        return panel.conversations_payload(_svc())

    @router.get("/logs")
    async def logs(limit: int = 100):
        items = console().events(max(1, min(500, limit)))
        items.reverse()
        return {"items": items}

    @router.get("/persona")
    async def persona_get():
        return console().persona()

    @router.put("/persona")
    async def persona_put(request: Request):
        payload = await request.json()
        return console().save_persona(payload)

    @router.get("/persons")
    async def persons_get():
        return {"items": console().persons()}

    @router.post("/persons")
    async def persons_add(request: Request):
        try:
            return console().add_person(await request.json())
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.delete("/persons/{person_id}")
    async def persons_remove(person_id: str):
        return {"removed": console().remove_person(person_id)}

    @router.get("/config")
    async def config_get():
        from sugar_assistant import identity as identity_mode
        from sugar_assistant import panel

        config = Config.load()
        return {
            "enabled": config.enabled,
            "session_scope": config.session_scope,
            "assistant_name": config.assistant_name,
            "defaults": config.defaults,
            "host_workspace": panel.host_workspace(),
            "models": panel.list_models(),
            "identity": {"mode": identity_mode.current(), "chats": identity_mode.chats()},
            "channels": {
                name: {
                    "enabled": cfg.enabled,
                    "quota": cfg.quota,
                    "allow": cfg.allow,
                    "allow_groups": cfg.allow_groups,
                    "group_trigger": cfg.group_trigger,
                    "allow_mention_all": cfg.allow_mention_all,
                }
                for name, cfg in config.channels.items()
            },
            "web": await asyncio.to_thread(panel.web_status),
            "web_api": await asyncio.to_thread(panel.web_api_status),
        }

    @router.put("/web")
    async def web_put(request: Request):
        """飞书 Web 兜底配置（复用内置 browser-use，不维护独立 profile/CDP）。"""
        from sugar_assistant.apps.feishu.config import save_web_config

        payload = await request.json()
        saved = save_web_config(payload)
        return {"ok": True, "web": saved}

    @router.post("/attachments/download")
    async def attachment_download(request: Request):
        """15.1 / 15.4 按需下载附件到本会话工作目录的 downloads/。"""
        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json()
        channel = str(payload.get("channel") or "feishu")
        message_id = str(payload.get("message_id") or "")
        file_key = str(payload.get("file_key") or "")
        kind = str(payload.get("kind") or "file")
        file_name = str(payload.get("file_name") or "")
        session_id = str(payload.get("session_id") or "")
        adapter = service.runtime.adapters.get(channel)
        if adapter is None or not hasattr(adapter, "download_attachment"):
            return JSONResponse({"ok": False, "error": f"通道 {channel} 不支持按需下载"}, status_code=400)
        target_dir = ""
        if session_id:
            try:
                state = service.runtime.host.session_state(session_id)
                wd = str(state.get("work_dir") or state.get("cwd") or "").strip()
                if wd:
                    target_dir = os.path.join(wd, "downloads")
            except Exception:
                pass
        try:
            path = await asyncio.to_thread(
                adapter.download_attachment,
                message_id,
                file_key,
                kind=kind,
                file_name=file_name,
                target_dir=target_dir,
            )
            return {"ok": True, "path": path}
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @router.put("/config")
    async def config_put(request: Request):
        from sugar_assistant import identity as identity_mode

        payload = await request.json()
        raw = _read_config_file()
        touched = []
        if "enabled" in payload:
            raw["enabled"] = bool(payload["enabled"])
            touched.append("enabled")
        if "assistant_name" in payload:
            raw["assistant_name"] = str(payload["assistant_name"] or "").strip()
            touched.append("assistant_name")
        if isinstance(payload.get("defaults"), dict):
            defaults = raw.setdefault("defaults", {})
            for key in ("workspace", "model"):
                change = payload["defaults"].get(key)
                if isinstance(change, dict):
                    entry = defaults.setdefault(key, {})
                    for field in ("mode", "path", "profile_id"):
                        if field in change:
                            entry[field] = str(change[field])
                    if "per_chat" in change:
                        entry["per_chat"] = bool(change["per_chat"])
                    touched.append(f"defaults.{key}")
        if payload.get("session_scope") in {"chat", "thread", "user"}:
            raw["session_scope"] = payload["session_scope"]
            touched.append("session_scope")
        channels = raw.setdefault("channels", {})
        for name, change in (payload.get("channels") or {}).items():
            entry = channels.setdefault(name, {})
            for key in ("enabled", "quota", "group_trigger", "allow_mention_all"):
                if key in change:
                    entry[key] = change[key]
                    touched.append(f"{name}.{key}")
            for key in ("allow", "allow_groups"):
                if key in change:
                    value = change[key]
                    if isinstance(value, str):
                        value = [item.strip() for item in value.replace("，", ",").split(",") if item.strip()]
                    entry[key] = [str(item) for item in (value or [])]
                    touched.append(f"{name}.{key}")
        with open(_config_path(), "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False, indent=2)
        identity_payload = payload.get("identity") or {}
        if identity_payload.get("mode") in {"bot", "user"}:
            chats = identity_payload.get("chats")
            if isinstance(chats, str):
                chats = [line.strip() for line in chats.splitlines() if line.strip()]
            identity_mode.set_mode(identity_payload["mode"], chats=chats)
            touched.append("identity")
        console().log("config_saved", fields=touched)
        return {"ok": True, "restart_required": True, "changed": touched}

    # ------------------------------------------------------------ 微信扫码登录
    @router.post("/login/wechat/start")
    async def wechat_login_start():
        if _LOGIN.get("phase") == "running":
            return _LOGIN
        script = os.path.join(str(_PLUGIN_ROOT), "sidecar", "wechat-login.mjs")
        _LOGIN.update({"phase": "starting", "qrUrl": "", "error": "", "started_at": time.time()})
        try:
            proc = await asyncio.create_subprocess_exec(
                "node", script,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                cwd=str(_PLUGIN_ROOT),
                env={**os.environ, "SUGAR_DATA_DIR": STATE_DIR},
            )
        except Exception as exc:
            _LOGIN.update({"phase": "failed", "error": str(exc)})
            return _LOGIN

        async def pump() -> None:
            assert proc.stdout is not None
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "ignore").strip()
                if text.startswith("http"):
                    _LOGIN.update({"phase": "running", "qrUrl": text})
                elif text.startswith("登录成功"):
                    _LOGIN.update({"phase": "succeeded", "qrUrl": ""})
                elif "登录失败" in text or "没有拿到凭据" in text:
                    _LOGIN.update({"phase": "failed", "error": text})
            code = await proc.wait()
            if _LOGIN["phase"] in {"running", "starting"}:
                _LOGIN.update({"phase": "succeeded" if code == 0 else "failed",
                               "error": "" if code == 0 else f"exit {code}"})

        asyncio.create_task(pump())
        return _LOGIN

    @router.get("/login/wechat/status")
    async def wechat_login_status():
        has_state = os.path.exists(os.path.join(STATE_DIR, "wechat-account.json"))
        return {**_LOGIN, "has_state": has_state}

    @router.post("/selftest")
    async def selftest(request: Request):
        import uuid

        from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal

        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json()
        text = str(payload.get("text") or "自检：在吗")
        chat_id = str(payload.get("chat_id") or "")
        principal_id = str(payload.get("principal") or "")
        if not chat_id or not principal_id:
            raw = service.runtime.sessions._store.read().get("sessions") or {}  # noqa: SLF001
            for key, value in raw.items():
                if key.startswith("feishu:"):
                    chat_id = chat_id or key.rsplit(":", 1)[-1]
                    principal_id = principal_id or str(value.get("principal") or "")
        if not chat_id:
            return JSONResponse({"ok": False, "error": "没有可用的飞书对话，请先发一条消息"}, status_code=400)
        inbound = Inbound(
            channel=ChannelId("feishu", "default"),
            conversation=ConversationRef(chat_id=chat_id, kind="p2p"),
            sender=Principal("feishu", principal_id.replace("feishu:", "") or "selftest"),
            message_id=f"selftest-{uuid.uuid4().hex[:10]}",
            text=text,
        )
        result = await service.handle(inbound)
        return {"ok": result.ok, "status": result.status, "reason": result.reason,
                "session_id": result.session_id, "chat_id": chat_id}

    @router.post("/selftest/ask")
    async def selftest_ask(request: Request):
        import uuid

        from human_interaction import get_human_interaction_service  # type: ignore

        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json() if await request.body() else {}
        want_chat = str((payload or {}).get("chat_id") or "").strip()
        runtime = service.runtime
        raw = runtime.sessions._store.read().get("sessions") or {}  # noqa: SLF001
        if want_chat:
            pick = next(((k, v) for k, v in raw.items() if k.startswith("feishu:") and k.endswith(f":{want_chat}")), None)
        else:
            pick = next(((k, v) for k, v in raw.items() if k.startswith("feishu:")), None)
        if pick is None:
            return JSONResponse({"ok": False, "error": "没有匹配的飞书会话，请先发一条消息"}, status_code=400)
        key, value = pick
        chat_id = key.rsplit(":", 1)[-1]
        session_id = str(value.get("session_id") or "")
        principal_id = str(value.get("principal") or "").replace("feishu:", "") or "selftest"

        iid = uuid.uuid4().hex
        question = {
            "questions": [
                {"question_id": "q1", "header": "自检 1", "question": "第一题：选一个",
                 "options": [{"option_id": "q1o1", "label": "选项一", "description": "自检选项"},
                             {"option_id": "q1o2", "label": "选项二", "description": "自检选项"}]},
                {"question_id": "q2", "header": "自检 2", "question": "第二题：选一个",
                 "options": [{"option_id": "q2o1", "label": "甲", "description": "自检选项"},
                             {"option_id": "q2o2", "label": "乙", "description": "自检选项"}]},
            ],
            "metadata": {},
        }
        record = get_human_interaction_service().create_question(
            session_id, question, run_id="selftest", tool_call_id="selftest", interaction_id=iid)
        event = {"type": "interaction_requested", "session_id": session_id,
                 "payload": {**record, "questions": record.get("questions") or question["questions"]}}
        await asyncio.to_thread(service.relay.handle_event, session_id, event)
        return {"ok": True, "interaction_id": iid, "session_id": session_id, "chat_id": chat_id,
                "principal": principal_id}

    prefix = "/api/sugar-assistant"
    app.routes[:] = [r for r in app.routes
                     if not ((getattr(r, "path", "") or "").startswith(prefix))]
    app.include_router(router)
    LOG.info("小Sugar助手：设置页接口已挂载 /api/sugar-assistant")
