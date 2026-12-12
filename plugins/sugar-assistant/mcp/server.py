"""小Sugar助手 MCP 工具：把常用查询/操作注入 agent。

只做两件事：读插件自己落盘的状态、调已经存在的 CLI 函数。
**权限第一道在宿主**（四轴工具集，越档调用直接拒绝）；这里是第二道，
按 `SUGAR_ACTOR_LEVEL`（默认 4=本机机主）再挡一次明显的越档。

工具档位（沿用手册「会话控制」轴）：
    1 只读   sugar_status / sugar_channels / sugar_conversations / sugar_history
             / sugar_person_lookup / sugar_persona_show / feishu_info / feishu_history_fetch / feishu_file_download
    2 可逆写 sugar_persona_set / sugar_person_add / sugar_person_remove / sugar_channel_set
    3 不可逆 sugar_wechat_login
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp.server.fastmcp import FastMCP  # noqa: E402

from sugar_assistant import cli  # noqa: E402

mcp = FastMCP("sugar-assistant")


def _level() -> int:
    try:
        return max(1, min(4, int(os.getenv("SUGAR_ACTOR_LEVEL", "4"))))
    except ValueError:
        return 4


def _guard(command: str) -> dict | None:
    try:
        cli.require(command, _level())
    except cli.PermissionDenied as exc:
        return {"ok": False, "error": str(exc), "need_level": exc.need, "have_level": exc.have}
    return None


@mcp.tool()
def sugar_status() -> dict:
    """桥接状态：Core 是否配置启用、三个通道的开关与配额、会话数、微信是否已登录。需要 1 档（只读）。"""
    return {"ok": True, **cli.status()}


@mcp.tool()
def sugar_channels() -> dict:
    """通道清单：名字、是否启用、配额模型、白名单数量。需要 1 档。"""
    return {"ok": True, "items": cli.status()["channels"]}


@mcp.tool()
def sugar_conversations() -> dict:
    """对话映射：通道里的哪个对话对应宿主哪个会话（不含聊天正文）。需要 1 档。"""
    return {"ok": True, "items": cli.conversations()}


@mcp.tool()
def sugar_history(session_id: str = "", limit: int = 20) -> dict:
    """最近运行事件（准入/起一轮/投递/失败）；给 session_id 时只看那个会话。不含消息正文。需要 1 档。"""
    denied = _guard("logs")
    if denied:
        return denied
    return {"ok": True, "items": cli.history(session_id, max(1, min(100, limit)))}


@mcp.tool()
def sugar_person_lookup(name: str = "") -> dict:
    """查人物卡片：按名字或别名模糊匹配；不传 name 返回全部。需要 1 档。"""
    denied = _guard("person.list")
    if denied:
        return denied
    return {"ok": True, "items": cli.person_lookup(name)}


@mcp.tool()
def sugar_persona_show() -> dict:
    """当前人设：名字、说话风格、硬规则。需要 1 档。"""
    denied = _guard("persona.show")
    if denied:
        return denied
    return {"ok": True, **cli.store().persona()}


@mcp.tool()
def sugar_persona_set(name: str = "", tone: str = "", rules: str = "") -> dict:
    """修改人设（留空的字段保持不变）。需要 2 档（可逆写）。"""
    denied = _guard("persona.set")
    if denied:
        return denied
    return {"ok": True, **cli.persona_set(name, tone, rules)}


@mcp.tool()
def sugar_person_add(name: str, relation: str = "朋友", alias: str = "", note: str = "") -> dict:
    """新增人物卡片。需要 2 档。"""
    denied = _guard("person.add")
    if denied:
        return denied
    try:
        return {"ok": True, **cli.person_add(name, relation, alias, note)}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def sugar_person_remove(person_id: str) -> dict:
    """按 id 删除人物卡片。需要 2 档。"""
    denied = _guard("person.remove")
    if denied:
        return denied
    return {"ok": True, "removed": cli.person_remove(person_id)}


@mcp.tool()
def sugar_channel_set(name: str, enabled: bool) -> dict:
    """开关某个通道（feishu/wechat/qq）；写 config.json，重启宿主后生效。需要 2 档。"""
    denied = _guard("channel.enable")
    if denied:
        return denied
    return {"ok": True, **cli.channel_set(name, enabled)}


@mcp.tool()
def sugar_wechat_login() -> dict:
    """启动微信扫码登录（会另起 sidecar/wechat-login.mjs）。需要 3 档（不可逆）。"""
    denied = _guard("wechat.login")
    if denied:
        return denied
    return {"ok": True, **cli.wechat_login_start()}


@mcp.tool()
def sugar_qq_login() -> dict:
    """启动 QQ 机器人扫码绑定（走腾讯官方 qqbot-connector）。需要 3 档（不可逆）。"""
    denied = _guard("qq.login")
    if denied:
        return denied
    return {"ok": True, **cli.qq_login_start()}


def _api_base() -> str:
    """自动解析宿主 SugarAgent HTTP 地址：优先 SUGAR_API_BASE → MYAGENT_SERVER_PORT/SUGAR_PORT → runtime-api.json → 8192。"""
    explicit = os.getenv("SUGAR_API_BASE", "").strip().rstrip("/")
    if explicit:
        return explicit
    for env_key in ("MYAGENT_SERVER_PORT", "SUGAR_PORT"):
        val = os.getenv(env_key, "").strip()
        if val.isdigit():
            return f"http://127.0.0.1:{val}"
    try:
        import json as _json
        from sugar_assistant import paths as _paths

        rt_file = Path(_paths.data_dir(create=False)) / "runtime-api.json"
        if rt_file.is_file():
            info = _json.loads(rt_file.read_text(encoding="utf-8"))
            base = str((info or {}).get("base_url") or "").strip().rstrip("/")
            if base:
                return base
            port = (info or {}).get("port")
            if isinstance(port, int) and port > 0:
                return f"http://127.0.0.1:{port}"
    except Exception:
        pass
    return "http://127.0.0.1:8192"


def _post_notify(payload: dict) -> dict:
    import json
    import urllib.error
    import urllib.request

    base = _api_base()
    req = urllib.request.Request(
        f"{base}/api/sugar-assistant/notify",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except ValueError:
            return {"ok": False, "error": f"HTTP {exc.code}: {raw[:200]}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def sugar_send_file(path: str, channel: str = "feishu", chat_id: str = "", caption: str = "") -> dict:
    """主动向已绑定的飞书 / 微信 / QQ 对话发送本机图片、视频或文件（受目标白名单与敏感路径约束）。需要 2 档。

    path: 本机文件绝对路径（必填）
    channel: feishu | wechat | qq（默认 feishu）
    chat_id: 目标对话 ID；留空时自动发往该通道最近活跃的已绑定对话
    caption: 可选说明文字，随文件一并发送

    铁律：若返回 `outcome == "unknown"` 或 `do_not_retry: true`，严禁重试（包括改写说明文字重试），必须立即停手向用户确认。
    """
    denied = _guard("channel.enable")
    if denied:
        return denied
    if not path or not os.path.isabs(path):
        return {"ok": False, "error": "path 必须是本机绝对路径"}
    return _post_notify({
        "channel": channel or "feishu",
        "chat_id": chat_id or "",
        "text": caption or "",
        "path": path,
    })


@mcp.tool()
def sugar_notify(text: str, channel: str = "feishu", chat_id: str = "", path: str = "") -> dict:
    """从任意会话主动向已绑定的飞书 / 微信 / QQ 对话推送一条消息（可附带本机文件）。需要 2 档。

    text: 要推送的简短正文（必填）
    channel: feishu | wechat | qq（默认 feishu）
    chat_id: 目标对话 ID；留空时自动发往该通道最近活跃的已绑定对话
    path: 可选本机文件绝对路径

    铁律：若返回 `outcome == "unknown"` 或 `do_not_retry: true`，说明消息可能已实际发出，严禁重试（哪怕翻历史未看见或删改文案），必须立即停手向用户确认。
    """
    denied = _guard("channel.enable")
    if denied:
        return denied
    if not str(text or "").strip():
        return {"ok": False, "error": "text 必填"}
    payload: dict = {
        "channel": channel or "feishu",
        "chat_id": chat_id or "",
        "text": text,
    }
    if path:
        if not os.path.isabs(path):
            return {"ok": False, "error": "path 必须是本机绝对路径"}
        payload["path"] = path
    return _post_notify(payload)


_BATCH_DOWNLOAD_BYTES = 0
_BATCH_DOWNLOAD_LIMIT = 500 * 1024 * 1024  # 15.6 单次累计下载上限 500MB


def _send_download_receipt(chat_id: str, text: str) -> None:
    """15.2 下载开始/结束行为回执（非阻塞，宿主不可达时静默跳过）。"""
    if not chat_id or not text:
        return
    import json
    import urllib.request

    url = f"{_api_base()}/api/sugar-assistant/notify"
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"channel": "feishu", "chat_id": chat_id, "text": text}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3):
            pass
    except Exception:
        pass


@mcp.tool()
def feishu_file_download(
    file_key: str,
    message_id: str = "",
    kind: str = "file",
    chat_id: str = "",
    file_name: str = "",
    dest_dir: str = "",
    notify: bool = True,
) -> dict:
    """按需下载飞书消息里的图片/文件到本地（15.1-15.6），返回绝对路径，含下载前/后回执与去重。需要 1 档（只读）。

    file_key: 消息体里的 image_key 或 file_key（必填）
    message_id: om_ 开头或数字消息 ID（留空时自动从待下载索引补齐）
    kind: image | file
    chat_id: 可选；给定时用于身份判定、会话目录匹配与下载前/后行为回执
    file_name: 可选；原始文件名
    dest_dir: 可选；保存目录（默认落盘到当前会话 work_dir/downloads/，始终返回绝对路径）
    notify: 是否在提供 chat_id 时向飞书发送下载开始/结束行为回执（默认 True）
    """
    global _BATCH_DOWNLOAD_BYTES
    import json
    import time
    import urllib.error
    import urllib.request
    from sugar_assistant import panel as _panel, paths
    from sugar_assistant.apps.feishu import openapi as feishu_openapi
    from sugar_assistant.apps.feishu.channels import web_api as feishu_web_api

    denied = _guard("logs")
    if denied:
        return denied
    if not file_key:
        return {"ok": False, "error": "file_key 必填"}
    if _BATCH_DOWNLOAD_BYTES >= _BATCH_DOWNLOAD_LIMIT:
        msg = f"本轮累计下载已达上限（{_BATCH_DOWNLOAD_LIMIT // (1024 * 1024)}MB），已停止继续下载。"
        if notify and chat_id:
            _send_download_receipt(chat_id, msg)
        return {"ok": False, "error": msg}

    try:
        from sugar_assistant.paths import data_dir as _data_dir
        data_root = Path(_data_dir())
    except Exception:
        data_root = Path(os.getenv("SUGAR_DATA_DIR") or (ROOT / "data"))

    # 1) 自动从 pending_attachments.json 补齐缺失的 message_id / chat_id / file_name / kind
    pending_path = data_root / "pending_attachments.json"
    if pending_path.exists():
        try:
            pending_map = json.loads(pending_path.read_text(encoding="utf-8"))
            meta = pending_map.get(file_key) if isinstance(pending_map, dict) else None
            if isinstance(meta, dict):
                message_id = message_id or str(meta.get("message_id") or "")
                chat_id = chat_id or str(meta.get("chat_id") or "")
                file_name = file_name or str(meta.get("file_name") or "")
                if kind == "file" and meta.get("kind"):
                    kind = str(meta.get("kind"))
        except Exception:
            pass

    # 2) 跨消息去重索引：按 message_id:file_key 或纯 file_key 查找已存在的本地文件（即使未传 message_id 也能秒复用）
    index_path = data_root / "downloads_index.json"
    try:
        index_data = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
    except Exception:
        index_data = {}
    if not isinstance(index_data, dict):
        index_data = {}

    def _hit_cache(entry: Any) -> dict | None:
        if not isinstance(entry, dict) or not entry.get("path"):
            return None
        cpath = Path(str(entry["path"]))
        if not cpath.is_absolute():
            cpath = (ROOT / cpath).resolve()
        if cpath.is_file() and cpath.stat().st_size > 0:
            return {
                "ok": True,
                "path": str(cpath.resolve()),
                "bytes": cpath.stat().st_size,
                "reused": True,
                "via": "dedupe_cache",
            }
        return None

    if message_id:
        hit = _hit_cache(index_data.get(f"{message_id}:{file_key}"))
        if hit:
            return hit
    for k, v in index_data.items():
        if k == file_key or str(k).endswith(f":{file_key}"):
            hit = _hit_cache(v)
            if hit:
                return hit

    # 3) 若仍缺 message_id 但给了 chat_id，自动扫描当前会话最近消息反查 message_id
    if not message_id and chat_id:
        try:
            found = (
                feishu_web_api.find_message_by_file_key(chat_id, file_key)
                if str(chat_id).isdigit()
                else feishu_openapi.find_message_by_file_key(chat_id, file_key)
            )
            if isinstance(found, dict) and found.get("message_id"):
                message_id = str(found["message_id"])
                file_name = file_name or str(found.get("file_name") or "")
                if kind == "file" and found.get("kind"):
                    kind = str(found["kind"])
        except Exception:
            pass

    if not message_id:
        return {"ok": False, "error": "缺少 message_id（请提供 chat_id 以便自动反查，或从入站/引用消息元数据中传入 message_id）"}

    kind = "image" if (str(kind).lower() == "image" or (str(kind).lower() == "file" and file_key.startswith("img_"))) else "file"
    dedupe_key = f"{message_id}:{file_key}"

    # 15.4 定位会话工作目录：相对 dest_dir 严禁落进 plugins/sugar-assistant/，统一锚定在会话 work_dir 或宿主工作区
    base_ws: Path | None = None
    if chat_id:
        try:
            sess_raw = json.loads((data_root / "sessions.json").read_text(encoding="utf-8")).get("sessions") or {}
            for k, v in sess_raw.items():
                if k.endswith(f":{chat_id}") and isinstance(v, dict) and v.get("work_dir"):
                    base_ws = Path(str(v["work_dir"]))
                    break
        except Exception:
            base_ws = None
    if base_ws is None:
        default_ws = Path(paths.PROJECT_ROOT) / "workspace"
        if default_ws.is_dir():
            base_ws = default_ws
        else:
            hw = _panel.host_workspace()
            base_ws = Path(hw) if hw else (data_root / "inbound")

    if dest_dir:
        dpath = Path(dest_dir)
        out_dir = dpath if dpath.is_absolute() else (base_ws / dpath)
    else:
        out_dir = base_ws / "downloads"
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    safe_name = "".join(c if c not in '<>:"/\\|?*' else "_" for c in (file_name or "")).strip()
    if not safe_name:
        safe_name = f"{message_id}.{'jpg' if kind == 'image' else 'bin'}"
    target = (out_dir / safe_name).resolve()
    if target.exists():
        stem, ext = os.path.splitext(safe_name)
        for idx in range(2, 1000):
            cand = (out_dir / f"{stem} ({idx}){ext}").resolve()
            if not cand.exists():
                target = cand
                break

    # 15.2 开始下载行为回执
    if notify and chat_id:
        _send_download_receipt(chat_id, f"正在下载文件：{safe_name}…")

    def _finish(abs_path: str, via: str, identity: str) -> dict:
        global _BATCH_DOWNLOAD_BYTES
        p = Path(abs_path).resolve()
        size = p.stat().st_size
        _BATCH_DOWNLOAD_BYTES += size
        try:
            index_data[dedupe_key] = {"path": str(p), "ts": time.time(), "bytes": size}
            index_path.write_text(json.dumps(index_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        if notify and chat_id:
            size_label = f"{round(size / (1024 * 1024), 2)}MB" if size >= 1024 * 1024 else f"{size}B"
            _send_download_receipt(chat_id, f"文件已下载完成：{safe_name}（{size_label}）")
        return {"ok": True, "path": str(p), "bytes": size, "via": via, "identity": identity, "reused": False}

    errors: list[str] = []

    # 1) 数字 chat_id 或数字 message_id 优先走通道 3 Web API 直连
    is_numeric = str(chat_id).isdigit() or str(message_id).isdigit()
    if is_numeric and chat_id:
        try:
            dl = feishu_web_api.download_resource(
                message_id, file_key, chat_id, kind=kind, file_name=safe_name, target_dir=str(out_dir)
            )
            if dl and os.path.isfile(dl):
                return _finish(dl, "web_api", "user")
        except Exception as exc:
            errors.append(f"web_api: {exc}")

    # 2) 优先走 Bot OpenAPI 直连（~0.3s，无路径空格问题）
    res = feishu_openapi.download_resource(message_id, file_key, kind=kind, dest_path=str(target))
    if res.get("ok") and os.path.isfile(str(res.get("path") or target)):
        return _finish(str(res.get("path") or target), "bot_openapi", "bot")
    if res.get("error"):
        errors.append(f"bot_openapi: {res['error']}")

    # 3) 调运行中宿主的 /api/sugar-assistant/attachments/download（共享宿主完整环境变量与双通道）
    try:
        base = _api_base()
        payload = json.dumps({
            "channel": "feishu",
            "message_id": message_id,
            "file_key": file_key,
            "kind": kind,
            "file_name": safe_name,
            "chat_id": chat_id,
            "target_dir": str(out_dir),
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/sugar-assistant/attachments/download",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            hdata = json.loads(resp.read().decode("utf-8", "replace"))
        if hdata.get("ok") and hdata.get("path") and os.path.isfile(str(hdata["path"])):
            return _finish(str(hdata["path"]), "host_adapter", "bot")
        if hdata.get("error"):
            errors.append(f"host_adapter: {hdata['error']}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        detail = ""
        try:
            detail = str((json.loads(body) or {}).get("error") or "")
        except ValueError:
            detail = body[:200]
        errors.append(f"host_adapter: {detail or exc}")
    except Exception as exc:
        errors.append(f"host_adapter: {exc}")

    # 4) 兜底通道 3 Web API（Cookie 文件主机）
    if not is_numeric and chat_id:
        try:
            dl = feishu_web_api.download_resource(
                message_id, file_key, chat_id, kind=kind, file_name=safe_name, target_dir=str(out_dir)
            )
            if dl and os.path.isfile(dl):
                return _finish(dl, "web_api", "user")
        except Exception as exc:
            errors.append(f"web_api: {exc}")

    err = " | ".join(errors)[:240] or "下载失败"
    if notify and chat_id:
        _send_download_receipt(chat_id, f"文件下载失败：{safe_name}（{err[:80]}）")
    return {"ok": False, "error": err}


@mcp.tool()
def feishu_history_fetch(
    chat_id: str,
    page_size: int = 20,
    page_token: str = "",
    max_pages: int = 1,
) -> dict:
    """按时间正序分页拉取飞书会话历史消息（oc_ 走 Bot OpenAPI 支持 page_token 续翻；19 位数字 ID 自动走通道 3 Web API）。需要 1 档。"""
    from sugar_assistant.apps.feishu import history as feishu_history
    from sugar_assistant.apps.feishu.channels import web_api as feishu_web_api

    denied = _guard("logs")
    if denied:
        return denied
    if str(chat_id or "").strip().isdigit():
        items = feishu_web_api.fetch_recent_messages(str(chat_id).strip(), limit=max(1, min(50, int(page_size))))
        return {
            "ok": True,
            "items": items,
            "text": "\n".join(str(it.get("line") or "") for it in items if it.get("line")),
            "count": len(items),
            "via": "web_api",
        }
    return feishu_history.fetch_pages(
        chat_id,
        page_size=page_size,
        page_token=page_token,
        max_pages=max_pages,
    )


@mcp.tool()
def feishu_info(
    scope: str = "self",
    chat_id: str = "",
    user_id: str = "",
    channel: str = "auto",
    limit: int = 50,
) -> dict:
    """统一查询飞书基础信息（同时覆盖通道 1 Bot 开放平台与通道 3 User 网页接口，无需到处翻配置或写脚本）。需要 1 档（只读）。

    scope:
      - self    : 自身账号信息（Bot 显示名/open_id + 个人号 user_name/数字 user_id + 当前身份模式）
      - chats   : 会话/群列表（通道 1 oc_xxx 列表 + 通道 3 全部数字 chatId 列表及已知映射）
      - chat    : 单个会话/群详情（需传 chat_id：群名、类型、人数、是否跨租户）
      - members : 群成员清单（需传 chat_id：成员 ID、姓名、是否机器人/租户）
      - user    : 发言人/用户基础信息（需传 user_id：支持 ou_/on_ 查通道 1 通讯录，支持 19 位数字 ID 查通道 3）
    chat_id: oc_xxx 或 19 位数字 chatId（scope=chat / members 时必填）
    user_id: ou_xxx / on_xxx / 19 位数字 user_id（scope=user 时必填）
    channel: auto（默认自动按 ID 形态与可用通道选择）| bot | user
    limit: 列表最大条数（默认 50，上限 100）
    """
    from sugar_assistant import identity as identity_mode
    from sugar_assistant.apps.feishu import openapi as feishu_openapi
    from sugar_assistant.apps.feishu.channels import web_api as feishu_web_api

    denied = _guard("logs")
    if denied:
        return denied

    sc = str(scope or "self").strip().lower()
    ch = str(channel or "auto").strip().lower()
    cap = max(1, min(100, int(limit or 50)))

    if sc == "self":
        bot_info = feishu_openapi.get_bot_info() if ch in {"auto", "bot"} else {}
        web_user = feishu_web_api.get_web_user() if ch in {"auto", "user"} else {}
        web_st = feishu_web_api.status()
        return {
            "ok": True,
            "scope": "self",
            "identity_mode": identity_mode.current(),
            "prefer_bot_channel": identity_mode.prefer_bot_channel(),
            "bot": {
                "name": str(bot_info.get("app_name") or ""),
                "open_id": str(bot_info.get("open_id") or ""),
                "avatar_url": str(bot_info.get("avatar_url") or ""),
            },
            "user": {
                "user_id": str(web_user.get("id") or web_st.get("user_id") or ""),
                "name": str(web_user.get("name") or web_st.get("user_name") or ""),
                "cookie_ready": bool(web_st.get("ready")),
            },
        }

    if sc == "chats":
        out: dict = {"ok": True, "scope": "chats"}
        if ch in {"auto", "bot"}:
            out["bot_chats"] = feishu_openapi.list_chats(page_size=cap)
        if ch in {"auto", "user"}:
            try:
                user_chats = feishu_web_api.discover_chats(count=cap)
                out["user_chats"] = {"ok": True, "count": len(user_chats), "items": user_chats}
            except Exception as exc:
                out["user_chats"] = {"ok": False, "items": [], "error": str(exc)}
        out["id_map"] = feishu_web_api.load_map()
        return out

    if sc == "chat":
        cid = str(chat_id or "").strip()
        if not cid:
            return {"ok": False, "error": "scope=chat 时必须传入 chat_id"}
        want_user = (ch == "user") or (ch == "auto" and cid.isdigit())
        if not want_user:
            res = feishu_openapi.get_chat_info(cid)
            if res.get("ok"):
                return {**res, "scope": "chat", "via": "bot_openapi"}
            if ch == "bot":
                return {**res, "scope": "chat", "via": "bot_openapi"}
        info = feishu_web_api.pull_chat_info(cid, use_cache=False)
        if info:
            return {"ok": True, "scope": "chat", "via": "web_api", **info}
        return {"ok": False, "scope": "chat", "error": f"未查到会话 {cid} 的详情"}

    if sc == "members":
        cid = str(chat_id or "").strip()
        if not cid:
            return {"ok": False, "error": "scope=members 时必须传入 chat_id"}
        want_user = (ch == "user") or (ch == "auto" and cid.isdigit())
        if not want_user:
            res = feishu_openapi.list_chat_members(cid, page_size=cap)
            if res.get("ok"):
                return {**res, "scope": "members", "chat_id": cid, "via": "bot_openapi"}
            if ch == "bot":
                return {**res, "scope": "members", "chat_id": cid, "via": "bot_openapi"}
        members = feishu_web_api.pull_chat_members(cid, limit=cap)
        if members:
            return {"ok": True, "scope": "members", "chat_id": cid, "count": len(members), "members": members, "via": "web_api"}
        return {"ok": False, "scope": "members", "chat_id": cid, "members": [], "error": f"未能拉取会话 {cid} 的成员列表"}

    if sc == "user":
        uid = str(user_id or "").strip()
        if not uid:
            return {"ok": False, "error": "scope=user 时必须传入 user_id（ou_xxx / on_xxx / 数字 ID）"}
        want_user_ch = (ch == "user") or (ch == "auto" and uid.isdigit())
        if not want_user_ch and uid.startswith(("ou_", "on_")):
            profile = feishu_openapi.get_user_profile(uid)
            if profile:
                return {"ok": True, "scope": "user", "user_id": uid, "via": "bot_openapi", "profile": profile}
            return {"ok": False, "scope": "user", "user_id": uid, "via": "bot_openapi", "error": "未查到该用户资料或无通讯录字段权限"}
        chatters = feishu_web_api.pull_chatters_by_ids([uid])
        info = chatters.get(uid)
        if info:
            return {"ok": True, "scope": "user", "user_id": uid, "via": "web_api", "profile": info}
        return {"ok": False, "scope": "user", "user_id": uid, "error": f"未查到用户 {uid} 的信息"}

    return {"ok": False, "error": f"不支持的 scope={sc!r}，可选：self | chats | chat | members | user"}


@mcp.tool()
def sugar_session_identity(session_id: str = "", chat_id: str = "") -> dict:
    """6.4 身份与通道自证：查询当前真实机器人显示名、已启用通道、飞书子通道状态与绑定映射（不编造）。需要 1 档。"""
    from sugar_assistant.apps.feishu import openapi as feishu_openapi
    from sugar_assistant.apps.feishu.channels import web_api as feishu_web_api

    status_info = cli.status()
    bot_info = feishu_openapi.get_bot_info()
    convs = cli.conversations()
    matched = None
    for row in convs:
        if (session_id and row.get("session_id") == session_id) or (chat_id and str(row.get("key") or "").endswith(f":{chat_id}")):
            matched = row
            break
    return {
        "ok": True,
        "bot_name": bot_info.get("app_name") or status_info.get("assistant_name") or "小Sugar",
        "bot_open_id": bot_info.get("open_id") or "",
        "actor_level": _level(),
        "channels": status_info.get("channels") or [],
        "feishu_web_api": feishu_web_api.status(),
        "binding": matched,
    }


if __name__ == "__main__":
    mcp.run()
