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
from sugar_assistant.config import ChannelConfig, Config  # noqa: E402
from sugar_assistant.console import ConsoleStore  # noqa: E402
from sugar_assistant.nodebin import node_bin  # noqa: E402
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
_LOGIN: dict = {"phase": "idle", "step": "", "qrUrl": "", "qrDataUrl": "", "message": "", "error": "", "started_at": 0.0}
_LOGIN_PROC: dict = {"proc": None}
_QQ_LOGIN: dict = {"phase": "idle", "step": "", "qrUrl": "", "qrDataUrl": "", "accountId": "", "userOpenid": "", "message": "", "error": "", "started_at": 0.0}
_QQ_LOGIN_PROC: dict = {"proc": None}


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
    # v2 13.1 默认 400ms 常规合并窗 + 13.1.1 默认 10s 纯附件等待窗；看门狗默认 0（不设无输出超时上限）
    # IM 单轮预算默认 120s / 20 次工具调用（可通过环境变量或 config.json 调整，0=不限）
    att_merge_env = os.getenv("SUGAR_ATTACHMENT_MERGE_MS", "").strip()
    att_merge_ms = int(att_merge_env) if att_merge_env.isdigit() else int(config.attachment_merge_window_ms)
    budget_sec_env = os.getenv("SUGAR_TURN_BUDGET_SEC", "").strip()
    try:
        turn_budget_sec = float(budget_sec_env) if budget_sec_env != "" else float(config.turn_budget_sec)
    except ValueError:
        turn_budget_sec = float(config.turn_budget_sec)
    max_tools_env = os.getenv("SUGAR_TURN_MAX_TOOLS", "").strip()
    turn_max_tools = int(max_tools_env) if max_tools_env.isdigit() else int(config.turn_max_tool_calls)
    service = SugarAssistantService(
        runtime,
        relay_timeout=float(os.getenv("SUGAR_WATCHDOG_SEC", "0") or 0),
        turn_budget_sec=turn_budget_sec,
        turn_max_tool_calls=turn_max_tools,
        merge_window_ms=int(os.getenv("SUGAR_MERGE_MS", "400") or 400),
        attachment_merge_window_ms=att_merge_ms,
        auto_reply_attachments=bool(config.auto_reply_attachments),
    )

    def _reconcile() -> None:
        try:
            report = runtime.reconcile_stale_ops(include_all_inactive=True)
            if report:
                logging.getLogger("sugar_assistant").info("启动全量对账：%s", report)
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
    try:
        import json as _json

        port_str = (
            os.getenv("MYAGENT_SERVER_PORT", "").strip()
            or os.getenv("SUGAR_PORT", "").strip()
            or "8192"
        )
        port_val = int(port_str) if port_str.isdigit() else 8192
        api_base = os.getenv("SUGAR_API_BASE", "").strip().rstrip("/") or f"http://127.0.0.1:{port_val}"
        runtime_api_path = os.path.join(_state_dir(), "runtime-api.json")
        with open(runtime_api_path, "w", encoding="utf-8") as _fh:
            _json.dump({"base_url": api_base, "port": port_val, "pid": os.getpid(), "updated_at": time.time()}, _fh)
    except Exception:
        pass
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
    if not adapters:
        console.log("boot_warning", reason="启动时没有已启用的通道，将无法收发 IM 消息", channels=[])
        LOG.warning("小Sugar助手：Core 已装配，但当前没有已启用的 IM 通道（channels=[]）；请在控制台绑定并启用通道")
    else:
        LOG.info("小Sugar助手：Core 已装配（通道 %s）", sorted(adapters))
        try:
            flushed = await asyncio.to_thread(service.runtime.flush_failed_deliveries)
            if flushed:
                console.log("failed_deliveries_flushed", count=flushed)
        except Exception as exc:
            LOG.warning("小Sugar助手：启动补推历史失败消息出错（%s）", exc)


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

    @router.get("/persona/preview")
    async def persona_preview(mode: str = "private", channel: str = "feishu", account: str = "bot"):
        """返回与运行时完全一致的三层 System Prompt 预览（人格层 + IM 通用层 + 应用/通道层）。"""
        eff_mode = mode if mode in {"private", "group", "comment"} else "private"
        eff_kind = "group" if eff_mode == "group" else "p2p"
        service = _svc()
        adapter = None
        if service is not None:
            adapter = service.runtime.adapters.get(channel)
        if adapter is None:
            try:
                if channel == "feishu":
                    from sugar_assistant.apps.feishu import build_app as _b
                    adapter = _b()
                elif channel == "wechat":
                    from sugar_assistant.apps.wechat import build_app as _b
                    adapter = _b()
                elif channel == "qq":
                    from sugar_assistant.apps.qq import build_app as _b
                    adapter = _b()
            except Exception:
                adapter = None
        if service is not None:
            text = service.runtime._persona_text(eff_mode, adapter=adapter, account=account, kind=eff_kind)  # noqa: SLF001
        else:
            from sugar_assistant.runtime import TransportRuntime
            dummy = TransportRuntime.__new__(TransportRuntime)
            dummy.console = console()
            text = dummy._persona_text(eff_mode, adapter=adapter, account=account, kind=eff_kind)  # noqa: SLF001
        return {"ok": True, "mode": eff_mode, "channel": channel, "account": account, "text": text}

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
            "attachment_merge_window_ms": config.attachment_merge_window_ms,
            "auto_reply_attachments": config.auto_reply_attachments,
            "turn_budget_sec": config.turn_budget_sec,
            "turn_max_tool_calls": config.turn_max_tool_calls,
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
                    "bot_enabled": getattr(cfg, "bot_enabled", True),
                    "quota": cfg.quota,
                    "allow": cfg.allow,
                    "allow_groups": cfg.allow_groups,
                    "group_trigger": cfg.group_trigger,
                    "allow_mention_all": cfg.allow_mention_all,
                }
                for name, cfg in {
                    "feishu": config.channels.get("feishu") or ChannelConfig(name="feishu", enabled=False, quota="rate"),
                    "wechat": config.channels.get("wechat") or ChannelConfig(name="wechat", enabled=False, quota="window10"),
                    "qq": config.channels.get("qq") or ChannelConfig(name="qq", enabled=False, quota="rate"),
                    **config.channels,
                }.items()
            },
            "web": await asyncio.to_thread(panel.web_status),
            "web_api": await asyncio.to_thread(panel.web_api_status),
            "wechat": await asyncio.to_thread(lambda: __import__("sugar_assistant.apps.wechat.app", fromlist=["wechat_account_state"]).wechat_account_state()),
            "qq": await asyncio.to_thread(lambda: __import__("sugar_assistant.apps.qq.app", fromlist=["qq_credentials_state"]).qq_credentials_state()),
        }

    @router.get("/credentials")
    async def credentials_get():
        """飞书应用凭据状态：Secret 只返回“是否已配置”，不回显明文。"""
        from sugar_assistant import secrets as secret_store

        try:
            data = secret_store.feishu_credentials()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "app_id": data.get("app_id", ""),
                "has_secret": bool(data.get("app_secret")),
                "path": secret_store._path()}

    @router.put("/credentials")
    async def credentials_put(request: Request):
        """保存飞书 App ID / Secret：Secret 走 DPAPI，落 data/credentials.json。"""
        from sugar_assistant import secrets as secret_store

        payload = await request.json()
        app_id = str(payload.get("app_id") or "").strip()
        app_secret = str(payload.get("app_secret") or "").strip()
        if not app_id or not app_secret:
            return JSONResponse({"ok": False, "error": "App ID 与 App Secret 都必填"}, status_code=400)
        try:
            path = secret_store.save_feishu(app_id, app_secret)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        LOG.info("小Sugar助手：飞书应用凭据已更新（%s）", path)
        return {"ok": True, "app_id": app_id, "has_secret": True, "path": path,
                "note": "已保存；重载插件后新凭据生效"}

    @router.get("/credentials/qq")
    async def qq_credentials_get():
        """QQ 机器人凭据状态：AppSecret 只返回是否已配置，不回显明文。"""
        from sugar_assistant import secrets as secret_store

        try:
            data = secret_store.qq_credentials()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "app_id": data.get("app_id", ""),
            "has_secret": bool(data.get("app_secret")),
            "user_openid": data.get("user_openid", ""),
            "path": secret_store._path(),
        }

    @router.put("/credentials/qq")
    async def qq_credentials_put(request: Request):
        """保存 QQ AppID / AppSecret：Secret 走 DPAPI，落 data/credentials.json。"""
        from sugar_assistant import secrets as secret_store

        payload = await request.json()
        app_id = str(payload.get("app_id") or "").strip()
        app_secret = str(payload.get("app_secret") or "").strip()
        user_openid = str(payload.get("user_openid") or "").strip()
        if not app_id or not app_secret:
            return JSONResponse({"ok": False, "error": "QQ AppID 与 AppSecret 都必填"}, status_code=400)
        try:
            path = secret_store.save_qq(app_id, app_secret, user_openid=user_openid)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        LOG.info("小Sugar助手：QQ 机器人凭据已更新（%s）", path)
        ok_start, detail = await _activate_channel_now("qq", owner_openid=user_openid)
        note = f"已加密保存并自动上线（{detail}）" if ok_start else f"已加密保存；自动连接未就绪：{detail}"
        return {"ok": True, "app_id": app_id, "has_secret": True, "user_openid": user_openid,
                "path": path, "note": note}

    @router.put("/web")
    async def web_put(request: Request):
        """飞书 Web 兜底配置（复用内置 browser-use，不维护独立 profile/CDP）。"""
        from sugar_assistant.apps.feishu.config import save_web_config

        payload = await request.json()
        saved = save_web_config(payload)
        return {"ok": True, "web": saved}

    @router.post("/notify")
    async def notify_status(request: Request):
        """15.2 轻量行为回执与文件发送接口（受 16.4 已绑定目标白名单与敏感路径约束）。"""
        from sugar_assistant.attachments_outbound import is_sensitive_path
        from sugar_assistant.models import Attachment, ChannelId, ConversationRef, Delivery

        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json()
        channel_name = str(payload.get("channel") or "feishu").strip()
        chat_id = str(payload.get("chat_id") or "").strip()
        text = str(payload.get("text") or "").strip()[:2000]
        raw_paths = payload.get("attachments") if isinstance(payload.get("attachments"), list) else []
        if payload.get("path"):
            raw_paths = [*raw_paths, str(payload.get("path"))]
        if not chat_id:
            # 留空时自动解析该通道最近活跃的已绑定对话（对齐 dsh-wechat/dsh-qq 的 notify_* 语义）
            sessions_map = service.runtime.sessions._store.read().get("sessions") or {}  # noqa: SLF001
            best_ts = -1.0
            for skey, srow in sessions_map.items():
                if not isinstance(srow, dict):
                    continue
                if skey.startswith(f"{channel_name}:"):
                    ts = float(srow.get("last_used") or 0)
                    if ts >= best_ts:
                        best_ts = ts
                        chat_id = skey.rsplit(":", 1)[-1]
        if not chat_id or (not text and not raw_paths):
            return JSONResponse({"ok": False, "error": "chat_id 以及 text 或 path 必填"}, status_code=400)
        if not service.runtime.sessions.is_bound_target(channel_name, chat_id) and chat_id != service.runtime.owner_chat_id:
            sessions_map = service.runtime.sessions._store.read().get("sessions") or {}  # noqa: SLF001
            bound_ids = sorted({
                skey.rsplit(":", 1)[-1].split("#", 1)[0]
                for skey in sessions_map
                if str(skey).startswith(f"{channel_name}:")
            })
            if service.runtime.owner_chat_id and channel_name == "feishu":
                bound_ids = sorted(set(bound_ids) | {service.runtime.owner_chat_id})
            hint = f"；当前 {channel_name} 已绑定可用 chat_id：{', '.join(bound_ids[:10])}" if bound_ids else "（当前该通道尚无已绑定会话）"
            return JSONResponse(
                {"ok": False, "error": f"目标 {chat_id} 未绑定，已拒绝发送{hint}", "available_chat_ids": bound_ids[:20]},
                status_code=403,
            )
        if channel_name not in service.runtime.adapters:
            return JSONResponse({"ok": False, "error": f"通道 {channel_name} 未装配"}, status_code=400)

        attachments: list[Attachment] = []
        img_exts = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
        vid_exts = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
        for raw_p in raw_paths:
            p = os.path.abspath(str(raw_p or "").strip())
            if not p or not os.path.isfile(p):
                return JSONResponse({"ok": False, "error": f"文件不存在：{raw_p}"}, status_code=400)
            if is_sensitive_path(p):
                return JSONResponse({"ok": False, "error": f"拒绝发送敏感路径：{os.path.basename(p)}"}, status_code=403)
            ext = os.path.splitext(p)[1].lower()
            akind = "image" if ext in img_exts else ("video" if ext in vid_exts else "file")
            attachments.append(Attachment(
                kind=akind,  # type: ignore[arg-type]
                path=p,
                size=os.path.getsize(p),
                name=os.path.basename(p),
                downloaded=True,
            ))

        binding = service.runtime.sessions.find_by_chat(chat_id, channel=channel_name)
        conv_kind = getattr(binding, "kind", None) or "p2p"
        delivery = await asyncio.to_thread(
            service.runtime.send_notify,
            channel_name=channel_name,
            chat_id=chat_id,
            text=text,
            attachments=attachments,
            conv_kind=conv_kind,
            session_id=getattr(binding, "session_id", "") or "",
        )
        outcome_val = str(delivery.status or "failed")
        via_val = str(delivery.via or "")
        msg_id = str(delivery.message_id or "")
        ok_sent = outcome_val in {"acked", "readback", "sent"}
        if not ok_sent:
            do_not_retry = outcome_val in {"unknown", "blocked_unknown_cooldown"}
            err_msg = str(delivery.last_error or f"发送失败（{outcome_val}）")
            if outcome_val == "unknown" and "严禁" not in err_msg:
                err_msg = f"{err_msg}；消息可能已发出或落到同名窗口，严禁自动重试或改写文案重发，请立即停手向用户确认"
            body = {
                "ok": False,
                "outcome": outcome_val,
                "via": via_val,
                "delivery_path": "delivery_queue",
                "error": err_msg,
            }
            if do_not_retry:
                body["do_not_retry"] = True
            return JSONResponse(body, status_code=502)
        if attachments:
            try:
                import json as _json

                idx_path = os.path.join(_state_dir(), "sent_attachments.json")
                now = time.time()
                items: list[dict] = []
                if os.path.exists(idx_path):
                    with open(idx_path, encoding="utf-8") as _fh:
                        items = [x for x in (_json.load(_fh) or []) if isinstance(x, dict) and now - float(x.get("ts") or 0) < 120]
                for att in attachments:
                    items.append({"chat_id": chat_id, "path": os.path.realpath(att.path), "name": att.name, "ts": now})
                with open(idx_path, "w", encoding="utf-8") as _fh:
                    _json.dump(items[-50:], _fh, ensure_ascii=False)
            except Exception:
                pass
        return {
            "ok": True,
            "outcome": outcome_val,
            "via": via_val,
            "delivery_path": "delivery_queue",
            "message_id": msg_id,
            "chat_id": chat_id,
        }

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
        if "attachment_merge_window_ms" in payload:
            try:
                ms_val = max(0, min(3_600_000, int(payload["attachment_merge_window_ms"])))
            except (TypeError, ValueError):
                ms_val = 10_000
            raw["attachment_merge_window_ms"] = ms_val
            touched.append("attachment_merge_window_ms")
            service = _svc()
            if service is not None:
                service.attachment_merge_window = ms_val / 1000.0
        if "auto_reply_attachments" in payload:
            auto_val = bool(payload["auto_reply_attachments"])
            raw["auto_reply_attachments"] = auto_val
            touched.append("auto_reply_attachments")
            service = _svc()
            if service is not None:
                service.auto_reply_attachments = auto_val
        if "turn_budget_sec" in payload:
            try:
                budget_sec = max(0.0, float(payload["turn_budget_sec"]))
            except (TypeError, ValueError):
                budget_sec = 120.0
            raw["turn_budget_sec"] = budget_sec
            touched.append("turn_budget_sec")
            service = _svc()
            if service is not None:
                service.relay.turn_budget_sec = budget_sec
        if "turn_max_tool_calls" in payload:
            try:
                max_tools = max(0, int(payload["turn_max_tool_calls"]))
            except (TypeError, ValueError):
                max_tools = 20
            raw["turn_max_tool_calls"] = max_tools
            touched.append("turn_max_tool_calls")
            service = _svc()
            if service is not None:
                service.relay.turn_max_tool_calls = max_tools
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
        bot_toggle = None
        for name, change in (payload.get("channels") or {}).items():
            entry = channels.setdefault(name, {})
            if name == "feishu" and "bot_enabled" in change:
                bot_toggle = bool(change["bot_enabled"])
            for key in ("enabled", "bot_enabled", "quota", "group_trigger", "allow_mention_all"):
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
        if bot_toggle is not None:
            service = _svc()
            adapter = service.runtime.adapters.get("feishu") if service is not None else None
            setter = getattr(adapter, "set_bot_enabled", None)
            if callable(setter):
                try:
                    await setter(bot_toggle)
                    touched.append("feishu.bot_applied")
                except Exception as exc:
                    LOG.warning("小Sugar助手：通道 1 热切换失败（%s）", exc)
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
        hot_only_fields = {
            "identity", "push_intermediate", "max_private_progress", "max_group_progress",
            "attachment_merge_window_ms", "auto_reply_attachments",
            "turn_budget_sec", "turn_max_tool_calls",
            "defaults.workspace", "defaults.model", "feishu.bot_enabled", "feishu.bot_applied",
        }
        all_hot = bool(touched) and set(touched) <= hot_only_fields and ("identity" not in touched or hot_switched)
        restart_needed = not all_hot
        return {"ok": True, "restart_required": restart_needed, "hot_switched": hot_switched or all_hot, "changed": touched}

    async def _activate_channel_now(channel_name: str, *, owner_openid: str = "") -> tuple[bool, str]:
        """写入 config.json 启用通道并立即热启动对应适配器（QQ 扫码后必须立刻连网关，手机端才会退出“连接中”）。"""
        raw = _read_config_file()
        channels = raw.setdefault("channels", {})
        entry = channels.setdefault(channel_name, {})
        entry["enabled"] = True
        if not entry.get("quota"):
            entry["quota"] = "window10" if channel_name == "wechat" else "rate"
        if owner_openid:
            allow_list = list(entry.get("allow") or [])
            if owner_openid not in allow_list and f"{channel_name}:{owner_openid}" not in allow_list:
                allow_list.append(owner_openid)
                entry["allow"] = allow_list
            principals = raw.setdefault("principals", {})
            pkey = f"{channel_name}:{owner_openid}"
            if pkey not in principals:
                principals[pkey] = "机主"
        with open(_config_path(), "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False, indent=2)

        service = _svc()
        if service is None:
            return False, "Core 未运行"
        cfg = Config.load()
        ch_cfg = cfg.channels.get(channel_name)
        service.runtime.admission.enabled_channels = cfg.enabled_channels()
        service.runtime.admission.allowed_principals = cfg.allowed_principals()
        service.runtime.owner_principals = cfg.owner_principals()
        service.runtime.approval_principals = cfg.approval_principals()
        service.runtime.channel_configs = cfg.channels
        if ch_cfg is not None and hasattr(service.runtime.quota, "register"):
            from sugar_assistant.quota import quota_for

            service.runtime.quota.register(channel_name, quota_for(ch_cfg.quota))

        old = service.runtime.adapters.get(channel_name)
        if old is not None:
            try:
                await old.stop()
            except Exception:
                pass
        if channel_name == "qq":
            from sugar_assistant.apps.qq import build_app as build_qq

            adapter = build_qq(ch_cfg)
        elif channel_name == "wechat":
            from sugar_assistant.apps.wechat import build_app as build_wechat

            adapter = build_wechat(ch_cfg)
        else:
            return False, f"不支持热启动通道 {channel_name}"

        service.runtime.adapters[channel_name] = adapter
        adapters_ref = globals().get("_adapters")
        if isinstance(adapters_ref, dict):
            adapters_ref[channel_name] = adapter
        shared_adapters = getattr(_shared(), "adapters", None)
        if isinstance(shared_adapters, dict):
            shared_adapters[channel_name] = adapter

        await adapter.start(service.handle)
        for _ in range(30):
            h = adapter.health()
            if h.get("ready"):
                console().log("channel_auto_started", channel=channel_name, ready=True)
                try:
                    flushed = await asyncio.to_thread(service.runtime.flush_failed_deliveries, channel=channel_name)
                    if flushed:
                        console().log("failed_deliveries_flushed", channel=channel_name, count=flushed)
                except Exception:
                    pass
                return True, "已自动启用并连上网关"
            if h.get("last_error") and not h.get("alive"):
                return False, str(h.get("last_error"))
            await asyncio.sleep(0.2)
        h = adapter.health()
        if h.get("alive"):
            console().log("channel_auto_started", channel=channel_name, ready=False)
            return True, "已自动启用，长连接建立中"
        return False, str(h.get("last_error") or "启动未就绪")

    # ------------------------------------------------------------ 微信扫码登录
    @router.post("/login/wechat/start")
    async def wechat_login_start():
        if _LOGIN.get("phase") in {"running", "scanned", "need_code"} and _LOGIN_PROC.get("proc") is not None:
            return _LOGIN
        script = os.path.join(str(_PLUGIN_ROOT), "sidecar", "wechat-login.mjs")
        _LOGIN.update({
            "phase": "running", "step": "requesting", "qrUrl": "", "qrDataUrl": "",
            "message": "正在获取微信登录二维码…", "error": "", "started_at": time.time(),
        })
        try:
            proc = await asyncio.create_subprocess_exec(
                node_bin(), script,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(_PLUGIN_ROOT),
                env={**os.environ, "SUGAR_DATA_DIR": STATE_DIR},
            )
            _LOGIN_PROC["proc"] = proc
        except Exception as exc:
            _LOGIN.update({"phase": "failed", "step": "failed", "message": "", "error": str(exc)})
            return _LOGIN

        async def pump() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", "ignore").strip()
                    if text.startswith("SUGAR_LOGIN_EVENT "):
                        try:
                            ev = json.loads(text[len("SUGAR_LOGIN_EVENT "):])
                            if isinstance(ev, dict):
                                # 拿到 succeeded 先保持 running/connecting，等热启动上线后再切 succeeded
                                if ev.get("phase") == "succeeded":
                                    _LOGIN.update({
                                        **ev,
                                        "phase": "running",
                                        "step": "connecting",
                                        "qrUrl": "",
                                        "qrDataUrl": "",
                                        "message": "微信扫码成功，正在自动上线…",
                                    })
                                else:
                                    _LOGIN.update(ev)
                        except Exception:
                            pass
                    elif text.startswith("http"):
                        _LOGIN.update({"phase": "running", "step": "waiting", "qrUrl": text})
                    elif text.startswith("登录成功"):
                        _LOGIN.update({"phase": "running", "step": "connecting", "qrUrl": "", "qrDataUrl": ""})
                    elif "登录失败" in text or "没有拿到凭据" in text:
                        _LOGIN.update({"phase": "failed", "step": "failed", "message": "", "error": text})
                code = await proc.wait()
                if code == 0 and _LOGIN.get("phase") != "failed":
                    ok_start, detail = await _activate_channel_now("wechat")
                    _LOGIN.update({
                        "phase": "succeeded",
                        "step": "done",
                        "qrUrl": "",
                        "qrDataUrl": "",
                        "message": f"微信登录成功，{detail}！" if ok_start else f"微信凭据已保存，但自动上线失败：{detail}",
                    })
                elif _LOGIN["phase"] in {"running", "starting", "scanned", "need_code"}:
                    _LOGIN.update({
                        "phase": "failed",
                        "step": "failed",
                        "message": "",
                        "error": f"exit {code}",
                    })
            finally:
                if _LOGIN_PROC.get("proc") is proc:
                    _LOGIN_PROC["proc"] = None

        asyncio.create_task(pump())
        return _LOGIN

    @router.post("/login/wechat/verify")
    async def wechat_login_verify(request: Request):
        payload = await request.json()
        code = str(payload.get("code") or "").strip()
        proc = _LOGIN_PROC.get("proc")
        if not code:
            return JSONResponse({"ok": False, "error": "验证码不能为空"}, status_code=400)
        if proc is None or proc.stdin is None:
            return JSONResponse({"ok": False, "error": "当前没有进行中的微信登录"}, status_code=400)
        try:
            proc.stdin.write((json.dumps({"type": "verify", "code": code}) + "\n").encode("utf-8"))
            await proc.stdin.drain()
            return {"ok": True}
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @router.post("/login/wechat/cancel")
    async def wechat_login_cancel():
        proc = _LOGIN_PROC.pop("proc", None)
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b'{"type":"cancel"}\n')
                    await proc.stdin.drain()
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass
        _LOGIN.update({"phase": "idle", "step": "", "qrUrl": "", "qrDataUrl": "", "message": "", "error": ""})
        return {"ok": True, **_LOGIN}

    @router.get("/login/wechat/status")
    async def wechat_login_status():
        from sugar_assistant.apps.wechat.app import wechat_account_state

        acc = wechat_account_state(STATE_DIR)
        return {**_LOGIN, "has_state": bool(acc.get("logged_in")), "account_id": acc.get("account_id", "")}

    # ------------------------------------------------------------ QQ 扫码绑定
    @router.post("/login/qq/start")
    async def qq_login_start():
        if _QQ_LOGIN.get("phase") == "running" and _QQ_LOGIN_PROC.get("proc") is not None:
            return _QQ_LOGIN
        script = os.path.join(str(_PLUGIN_ROOT), "sidecar", "qq-login.mjs")
        _QQ_LOGIN.update({
            "phase": "running", "step": "requesting", "qrUrl": "", "qrDataUrl": "",
            "accountId": "", "userOpenid": "", "message": "正在向 QQ 开放平台申请绑定二维码…",
            "error": "", "started_at": time.time(),
        })
        try:
            proc = await asyncio.create_subprocess_exec(
                node_bin(), script, "--emit-secret",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(_PLUGIN_ROOT),
                env={**os.environ, "SUGAR_DATA_DIR": STATE_DIR},
            )
            _QQ_LOGIN_PROC["proc"] = proc
        except Exception as exc:
            _QQ_LOGIN.update({"phase": "failed", "step": "failed", "message": "", "error": str(exc)})
            return _QQ_LOGIN

        async def pump_qq() -> None:
            from sugar_assistant import secrets as secret_store

            bound_openid = ""
            assert proc.stdout is not None
            try:
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", "ignore").strip()
                    if text.startswith("SUGAR_LOGIN_CREDENTIALS "):
                        try:
                            creds = json.loads(text[len("SUGAR_LOGIN_CREDENTIALS "):])
                            aid = str(creds.get("appId") or "").strip()
                            sec = str(creds.get("appSecret") or "").strip()
                            openid = str(creds.get("userOpenid") or "").strip()
                            bound_openid = openid
                            if aid and sec:
                                secret_store.save_qq(aid, sec, user_openid=openid)
                                LOG.info("小Sugar助手：QQ 扫码绑定凭据已加密保存（app_id=%s）", aid)
                        except Exception as exc:
                            _QQ_LOGIN.update({"phase": "failed", "step": "failed", "message": "", "error": f"保存凭据失败：{exc}"})
                    elif text.startswith("SUGAR_LOGIN_EVENT "):
                        try:
                            ev = json.loads(text[len("SUGAR_LOGIN_EVENT "):])
                            if isinstance(ev, dict):
                                if ev.get("phase") == "succeeded":
                                    _QQ_LOGIN.update({
                                        **ev,
                                        "phase": "running",
                                        "step": "connecting",
                                        "qrUrl": "",
                                        "qrDataUrl": "",
                                        "message": "已拿到凭据，正在连接 QQ 网关（手机端很快会显示连接成功）…",
                                    })
                                else:
                                    _QQ_LOGIN.update(ev)
                        except Exception:
                            pass
                code = await proc.wait()
                if code == 0 and _QQ_LOGIN.get("phase") != "failed":
                    ok_start, detail = await _activate_channel_now("qq", owner_openid=bound_openid)
                    _QQ_LOGIN.update({
                        "phase": "succeeded",
                        "step": "done",
                        "qrUrl": "",
                        "qrDataUrl": "",
                        "message": (
                            f"QQ 机器人已绑定并上线（AppID: {_QQ_LOGIN.get('accountId') or ''}），{detail}！"
                            if ok_start
                            else f"QQ 凭据已保存，但连接网关失败：{detail}"
                        ),
                    })
                elif _QQ_LOGIN["phase"] == "running":
                    _QQ_LOGIN.update({
                        "phase": "failed",
                        "step": "failed",
                        "message": "",
                        "error": f"exit {code}",
                    })
            finally:
                if _QQ_LOGIN_PROC.get("proc") is proc:
                    _QQ_LOGIN_PROC["proc"] = None

        asyncio.create_task(pump_qq())
        return _QQ_LOGIN

    @router.post("/login/qq/cancel")
    async def qq_login_cancel():
        proc = _QQ_LOGIN_PROC.pop("proc", None)
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b'{"type":"cancel"}\n')
                    await proc.stdin.drain()
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass
        _QQ_LOGIN.update({"phase": "idle", "step": "", "qrUrl": "", "qrDataUrl": "", "message": "", "error": ""})
        return {"ok": True, **_QQ_LOGIN}

    @router.get("/login/qq/status")
    async def qq_login_status():
        from sugar_assistant.apps.qq.app import qq_credentials_state

        cstate = qq_credentials_state()
        return {
            **_QQ_LOGIN,
            "has_credentials": bool(cstate.get("has_credentials")),
            "app_id": cstate.get("app_id", ""),
            "user_openid": cstate.get("user_openid", ""),
        }

    @router.post("/selftest")
    async def selftest(request: Request):
        import uuid

        from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal

        service = _svc()
        if service is None:
            return JSONResponse({"ok": False, "error": "Core 未运行"}, status_code=503)
        payload = await request.json()
        channel_name = str(payload.get("channel") or "feishu").strip()
        text = str(payload.get("text") or "自检：在吗")
        chat_id = str(payload.get("chat_id") or "")
        principal_id = str(payload.get("principal") or "")
        if not chat_id or not principal_id:
            raw = service.runtime.sessions._store.read().get("sessions") or {}  # noqa: SLF001
            for key, value in raw.items():
                if key.startswith(f"{channel_name}:"):
                    chat_id = chat_id or key.rsplit(":", 1)[-1]
                    principal_id = principal_id or str(value.get("principal") or "")
        if not chat_id:
            return JSONResponse({"ok": False, "error": f"没有可用的 {channel_name} 对话，请先发一条消息"}, status_code=400)
        inbound = Inbound(
            channel=ChannelId(channel_name, "default"),
            conversation=ConversationRef(chat_id=chat_id, kind="p2p"),
            sender=Principal(channel_name, principal_id.replace(f"{channel_name}:", "") or "selftest"),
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
