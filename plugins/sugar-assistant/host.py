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
    if (
        globals().get("_service") is not None
        or globals().get("_adapters")
        or getattr(_shared(), "service", None) is not None
        or getattr(_shared(), "adapters", None)
    ):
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
    # 14.3 恢复启动前持久化的忙时排队消息
    try:
        resumed = await service.resume_queued()
        if resumed:
            console.log("queue_resumed", sessions=resumed)
    except Exception as exc:
        LOG.warning("小Sugar助手：恢复排队队列失败（%s）", exc)
    # 10.5.4 / 16.7 挂载后台/续跑补推监听（四道闸隔离桌面端）
    try:
        service.attach_background_listener()
    except Exception as exc:
        LOG.warning("小Sugar助手：后台补推监听挂载失败（%s）", exc)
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
    service = globals().pop("_service", None) or getattr(_shared(), "service", None)
    adapters = globals().pop("_adapters", None) or getattr(_shared(), "adapters", None) or {}
    _shared().service = None
    _shared().adapters = {}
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
            "push_intermediate": config.push_intermediate,
            "max_private_progress": config.max_private_progress,
            "max_group_progress": config.max_group_progress,
            "defaults": config.defaults,
            "host_workspace": panel.host_workspace(),
            "models": panel.list_models(),
            "identity": {
                "mode": identity_mode.current(),
                "chats": identity_mode.chats(),
                "prefer_bot_channel": identity_mode.prefer_bot_channel(),
            },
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

    @router.post("/notify")
    async def notify_status(request: Request):
        """15.2 轻量行为回执接口（仅允许向已绑定目标发短状态文案，受 16.4 白名单约束）。"""
        from sugar_assistant.models import ChannelId, ConversationRef, Delivery

        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json()
        channel_name = str(payload.get("channel") or "feishu")
        chat_id = str(payload.get("chat_id") or "").strip()
        text = str(payload.get("text") or "").strip()[:300]
        if not chat_id or not text:
            return JSONResponse({"ok": False, "error": "chat_id 与 text 必填"}, status_code=400)
        if not service.runtime.sessions.is_bound_target(channel_name, chat_id) and chat_id != service.runtime.owner_chat_id:
            return JSONResponse({"ok": False, "error": "目标未绑定，已拒绝发送"}, status_code=403)
        adapter = service.runtime.adapters.get(channel_name)
        if adapter is None:
            return JSONResponse({"ok": False, "error": f"通道 {channel_name} 未装配"}, status_code=400)
        delivery = Delivery(
            id=f"notify-{int(time.time() * 1000)}",
            channel=ChannelId(channel_name, "default"),
            conversation=ConversationRef(chat_id=chat_id, kind="p2p"),
            kind="status",
            text=text,
            idempotency_key=f"notify:{chat_id}:{abs(hash(text)) % 10**6}:{int(time.time())}",
        )
        res = await asyncio.to_thread(adapter.send, delivery)
        return {"ok": True, "outcome": getattr(res.outcome, "value", "sent"), "via": getattr(res, "via", "")}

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
        chat_id = str(payload.get("chat_id") or "")
        target_dir = str(payload.get("target_dir") or "").strip()
        adapter = service.runtime.adapters.get(channel)
        if adapter is None or not hasattr(adapter, "download_attachment"):
            return JSONResponse({"ok": False, "error": f"通道 {channel} 不支持按需下载"}, status_code=400)
        if not target_dir and session_id:
            try:
                state = service.runtime.host.session_state(session_id)
                wd = str(state.get("work_dir") or state.get("cwd") or "").strip()
                if wd:
                    target_dir = os.path.join(wd, "downloads")
            except Exception:
                pass
        try:
            kwargs = {"kind": kind, "file_name": file_name, "target_dir": target_dir}
            if chat_id:
                kwargs["chat_id"] = chat_id
            if payload.get("max_bytes"):
                kwargs["max_bytes"] = int(payload["max_bytes"])
            path = await asyncio.to_thread(adapter.download_attachment, message_id, file_key, **kwargs)
            return {"ok": True, "path": os.path.abspath(path) if path else ""}
        except Exception as exc:
            err_msg = str(exc) or "下载失败"
            is_client_err = any(tok in err_msg for tok in ("234003", "File not in msg", "缺少", "超过", "HTTP 400", "HTTP 403", "HTTP 404"))
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400 if is_client_err else 502)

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
        if "push_intermediate" in payload:
            val = bool(payload["push_intermediate"])
            raw["push_intermediate"] = val
            touched.append("push_intermediate")
            service = _svc()
            if service is not None:
                service.runtime.push_intermediate = val
        for limit_key in ("max_private_progress", "max_group_progress"):
            if limit_key in payload:
                try:
                    n = max(0, int(payload[limit_key]))
                except (TypeError, ValueError):
                    n = 0 if limit_key == "max_private_progress" else 2
                raw[limit_key] = n
                touched.append(limit_key)
                service = _svc()
                if service is not None:
                    setattr(service.runtime, limit_key, n)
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
            service = _svc()
            if service is not None:
                service.runtime.defaults = dict(defaults)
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
        hot_switched = False
        if identity_payload.get("mode") in {"bot", "user"} or "prefer_bot_channel" in identity_payload:
            chats = identity_payload.get("chats")
            if isinstance(chats, str):
                chats = [line.strip() for line in chats.splitlines() if line.strip()]
            mode_val = identity_payload.get("mode") or identity_mode.current()
            prefer_bot = identity_payload.get("prefer_bot_channel")
            identity_mode.set_mode(
                mode_val,
                chats=chats,
                prefer_bot_channel=bool(prefer_bot) if prefer_bot is not None else None,
            )
            touched.append("identity")
            service = _svc()
            feishu_adapter = (service.runtime.adapters.get("feishu") if service is not None else None)
            reconf = getattr(feishu_adapter, "reconfigure_mode", None)
            if callable(reconf):
                try:
                    await reconf()
                    hot_switched = True
                except Exception as exc:
                    LOG.warning("小Sugar助手：热切换飞书模式失败（%s）", exc)
        console().log("config_saved", fields=touched, hot_switched=hot_switched)
        restart_needed = not (hot_switched and set(touched) <= {"identity", "push_intermediate", "max_private_progress", "max_group_progress", "defaults.workspace", "defaults.model"})
        return {"ok": True, "restart_required": restart_needed, "hot_switched": hot_switched, "changed": touched}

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

    @router.post("/selftest/webdom")
    async def selftest_webdom(request: Request):
        """通过已绑定的飞书会话经 browser-use Web DOM 触发真实文本/富媒体/@消息自检（受 16.4 绑定白名单约束）。"""
        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json()
        chat_id = str(payload.get("chat_id") or "").strip()
        if not chat_id or not service.runtime.sessions.is_bound_target("feishu", chat_id):
            return JSONResponse({"ok": False, "error": "仅允许对已绑定飞书会话执行 Web DOM 自检"}, status_code=403)
        binding = service.runtime.sessions.find_by_chat(chat_id, channel="feishu")
        chat_name = str(payload.get("chat_name") or (binding.chat_name if binding else "") or "").strip()
        adapter = service.runtime.adapters.get("feishu")
        dom = getattr(adapter, "_web_dom", None)
        if dom is None:
            return JSONResponse({"ok": False, "error": "飞书 Web DOM 通道未挂载"}, status_code=400)
        action = str(payload.get("action") or "text").lower()
        if action == "snapshot":
            cfg = dom._load_config()
            try:
                res = await dom.open_chat_async(str(cfg.get("tenant") or ""), chat_name)
                snap = (await dom._bus_call("snapshot", {})).get("text", "")
                return {"ok": True, "open": res, "snapshot": snap}
            except Exception as exc:
                snap = ""
                try:
                    snap = (await dom._bus_call("snapshot", {})).get("text", "")
                except Exception:
                    pass
                return {"ok": False, "error": str(exc), "chat_name": chat_name, "snapshot": snap}
        if action == "media":
            res = await dom.send_media_async(chat_id, chat_name, str(payload.get("path") or ""), str(payload.get("kind") or "image"))
        elif action == "mention":
            res = await dom.send_mention_text_async(chat_id, chat_name, str(payload.get("mention") or ""), str(payload.get("text") or ""))
        else:
            res = await dom.send_text_async(chat_id, chat_name, str(payload.get("text") or ""))
        return {"ok": res.outcome.value in {"acked", "readback"}, "outcome": res.outcome.value,
                "detail": res.detail, "via": res.via, "message_id": res.message_id}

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

    @router.post("/selftest/bg-push")
    async def selftest_bg_push(request: Request):
        """10.5.4 / 10.5.5 / 10.5.9 / 16.7 向真实宿主 session_event_bus 发布后台事件验证四道闸补推。"""
        from session_event_bus import publish_session_event  # type: ignore

        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json()
        chat_id = str(payload.get("chat_id") or "").strip()
        if not chat_id or not service.runtime.sessions.is_bound_target("feishu", chat_id):
            return JSONResponse({"ok": False, "error": "仅允许对已绑定飞书会话执行后台补推自检"}, status_code=403)
        binding = service.runtime.sessions.find_by_chat(chat_id, channel="feishu")
        if binding is None:
            return JSONResponse({"ok": False, "error": "未找到绑定会话"}, status_code=404)
        event = dict(payload.get("event") or {})
        listener_attached = bool(service._bg_listener is not None)
        await publish_session_event(binding.session_id, event)
        return {"ok": True, "session_id": binding.session_id, "listener_attached": listener_attached,
                "event_type": event.get("type"), "source": event.get("source")}

    @router.post("/selftest/rich-fallback")
    async def selftest_rich_fallback(request: Request):
        """12.4 真机验证富文本 post 发送失败自动降级纯文本（绝不丢消息）。"""
        from sugar_assistant.models import ChannelId, ConversationRef, Delivery

        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json()
        chat_id = str(payload.get("chat_id") or "").strip()
        text = str(payload.get("text") or "12.4 富文本降纯文本实测消息").strip()
        if not chat_id or not service.runtime.sessions.is_bound_target("feishu", chat_id):
            return JSONResponse({"ok": False, "error": "仅允许对已绑定飞书会话执行富文本降级自检"}, status_code=403)
        adapter = service.runtime.adapters.get("feishu")
        if adapter is None:
            return JSONResponse({"ok": False, "error": "飞书通道未装配"}, status_code=400)
        delivery = Delivery(
            id=f"richfb-{int(time.time() * 1000)}",
            channel=ChannelId("feishu", "default"),
            conversation=ConversationRef(chat_id=chat_id, kind="p2p"),
            kind="final",
            text=text,
            idempotency_key=f"richfb:{chat_id}:{int(time.time() * 1000)}",
            meta={
                "rich_post": True,
                "post_content": payload.get("post_content"),
            },
        )
        res = await asyncio.to_thread(adapter.send, delivery)
        return {"ok": res.outcome.value in {"acked", "readback"}, "outcome": res.outcome.value,
                "via": res.via, "detail": res.detail}

    prefix = "/api/sugar-assistant"
    app.routes[:] = [r for r in app.routes
                     if not ((getattr(r, "path", "") or "").startswith(prefix))]
    app.include_router(router)
    LOG.info("小Sugar助手：设置页接口已挂载 /api/sugar-assistant")
