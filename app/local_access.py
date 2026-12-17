"""统一的本机 HTTP 入口守卫（单套真相源）。

负责：
1. 直接回环检测与反代头拦截（与 remote_control / attachments 共用，不再多处复制）；
2. 同源 / Sec-Fetch-Site 防跨站校验（与 plugin_web_gateway 共用）；
3. 覆盖 WebUI 全部敏感写路径（/sessions*、/api/security*、/api/plugins/*、配置与模型写接口等），
   自动跳过已独立走 Bearer / 配对鉴权的路由前缀；
4. 向本机直连的 UI 页面响应自动种下 HttpOnly + SameSite=Strict 本地令牌 Cookie，
   同源浏览器无感携带；开启 MYAGENT_LOCAL_TOKEN_STRICT=1 时，所有本机写操作必须带令牌。
"""
from __future__ import annotations

import ipaddress
import os
import secrets
import threading
from pathlib import Path
from urllib.parse import urlsplit

TOKEN_HEADER = "x-myagent-local-token"
COOKIE_NAME = "myagent_local"
_STRICT_ENV = "MYAGENT_LOCAL_TOKEN_STRICT"
_CACHE: dict[str, str] = {}
_LOCK = threading.Lock()

FORWARDED_HEADERS = frozenset(
    {
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-real-ip",
        "tailscale-user-login",
        "tailscale-user-name",
        "tailscale-user-profile-pic",
    }
)

# 下列前缀拥有独立的 Bearer / 设备配对 / Webhook 鉴权体系，不走本机 UI 守卫。
SELF_AUTHENTICATED_PREFIXES = (
    "/api/control/v1/",
    "/api/remote/v1/",
    "/api/automation/v1/",
    "/api/browser/v1/",
    "/api/attachments/",
    "/api/vision/",
    "/api/lifecycle/",
)

# 本机 UI 敏感写路径前缀（含精确路径或子路径）。
PROTECTED_LOCAL_PREFIXES = (
    "/sessions",
    "/api/security",
    "/api/plugins",
    "/api/extensions",
    "/api/mcp",
    "/api/env",
    "/api/save_config",
    "/api/settings",
    "/api/model_profiles",
    "/api/model_providers",
    "/api/skills",
    "/api/features",
    "/api/setup",
    "/api/upload-chat-files",
    "/api/workspace",
    "/api/pick-path",
)

# 本机 HTML 入口页：GET 返回时自动下发 HttpOnly 本地令牌 Cookie。
_UI_COOKIE_EXACT_PATHS = frozenset({"/", "/setup", "/settings"})
_UI_COOKIE_PREFIXES = ("/setup/", "/plugins/")


def state_dir() -> Path:
    override = os.getenv("MYAGENT_SESSION_CONTROL_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        root = Path(os.getenv("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        return root / "SugarAgent" / "session-control"
    return Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / "sugaragent" / "session-control"


def token_path() -> Path:
    return state_dir() / "local-ui.token"


def local_token() -> str:
    """进程内缓存；文件只给本用户可读，供本机脚本主动带上。"""
    with _LOCK:
        cached = _CACHE.get("token")
        if cached:
            return cached
        path = token_path()
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
        if not value:
            value = secrets.token_urlsafe(32)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value + "\n", encoding="utf-8")
                os.chmod(path, 0o600)
            except OSError:
                pass
        _CACHE["token"] = value
        return value


def reset_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def strict_enabled() -> bool:
    return os.getenv(_STRICT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def is_loopback_host(host: str) -> bool:
    raw = str(host or "").strip()
    if not raw:
        return False
    try:
        return ipaddress.ip_address(raw.split("%", 1)[0]).is_loopback
    except ValueError:
        return raw.lower() in {"localhost"}


def has_forwarded_headers(headers) -> bool:
    if headers is None:
        return False
    return any(str(headers.get(name) or "").strip() for name in FORWARDED_HEADERS)


def is_direct_loopback(client_host: str, headers) -> bool:
    """仅当源地址为真实回环且未携带反代转发头时返回 True。"""
    if not is_loopback_host(client_host):
        return False
    return not has_forwarded_headers(headers)


def is_direct_loopback_request(request) -> bool:
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    return is_direct_loopback(host, getattr(request, "headers", None))


def _path_matches_prefix(path: str, prefix: str) -> bool:
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def is_self_authenticated_path(path: str) -> bool:
    normalized = str(path or "")
    return any(normalized.startswith(prefix) for prefix in SELF_AUTHENTICATED_PREFIXES)


def is_protected_local_path(path: str) -> bool:
    normalized = str(path or "")
    if not normalized or is_self_authenticated_path(normalized):
        return False
    return any(_path_matches_prefix(normalized, prefix) for prefix in PROTECTED_LOCAL_PREFIXES)


def check_write_origin(
    method: str,
    *,
    origin: str = "",
    scheme: str = "",
    host: str = "",
    fetch_site: str = "",
    require_origin: bool = False,
) -> str:
    """统一的写操作同源 / Sec-Fetch-Site 检查。返回空串表示放行。"""
    if str(method or "GET").upper() in {"GET", "HEAD", "OPTIONS"}:
        return ""
    site = str(fetch_site or "").strip().lower()
    if site and site not in {"same-origin", "none"}:
        return "local_cross_site_blocked"
    raw_origin = str(origin or "").strip()
    if not raw_origin:
        if require_origin:
            return "local_origin_required"
        return ""
    if host:
        parsed = urlsplit(raw_origin)
        target_host = str(host or "").strip().lower()
        target_scheme = str(scheme or "").strip().lower()
        if parsed.netloc.lower() != target_host or (target_scheme and parsed.scheme.lower() != target_scheme):
            return "local_cross_origin_blocked"
    return ""


def presented_token(headers, cookies=None) -> str:
    value = str(headers.get(TOKEN_HEADER) or "").strip() if headers is not None else ""
    if value:
        return value
    if cookies:
        try:
            return str(cookies.get(COOKIE_NAME) or "").strip()
        except Exception:
            return ""
    return ""


def check_request(
    method: str,
    path: str,
    headers,
    cookies=None,
    *,
    client_host: str | None = None,
    scheme: str = "",
    host: str = "",
) -> str:
    """统一本机写请求校验；返回空串表示放行，否则返回拒绝码。"""
    if str(method or "").upper() in {"GET", "HEAD", "OPTIONS"}:
        return ""
    if not is_protected_local_path(path):
        return ""

    # 1. 反代头与非回环来源拦截（即使携带合法头也不允许经由反代冒充本机 UI）。
    if has_forwarded_headers(headers):
        return "local_proxy_blocked"
    if client_host is not None:
        raw_host = str(client_host or "").strip()
        # Starlette TestClient 在进程内走 ASGI 传输，不经过 TCP 套接字，其合成 host 为 "testclient"。
        if raw_host != "testclient" and not is_loopback_host(raw_host):
            return "local_non_loopback_blocked"

    # 2. 跨站 / 跨源拦截（始终优先于令牌校验，阻断跨站携带或伪造请求）。
    hdr_origin = str(headers.get("origin") or "").strip() if headers is not None else ""
    hdr_site = str(headers.get("sec-fetch-site") or "").strip() if headers is not None else ""
    effective_host = str(host or (headers.get("host") if headers is not None else "") or "").strip()
    origin_denial = check_write_origin(
        method,
        origin=hdr_origin,
        scheme=scheme,
        host=effective_host,
        fetch_site=hdr_site,
    )
    if origin_denial:
        return origin_denial

    # 3. 本地令牌校验：带了令牌则必须匹配；严格模式下未带令牌一律拒绝。
    token = presented_token(headers, cookies)
    if token:
        return "" if secrets.compare_digest(token, local_token()) else "local_token_mismatch"
    if strict_enabled():
        return "local_token_required"
    return ""


def should_issue_local_cookie(
    method: str,
    path: str,
    *,
    client_host: str | None = None,
    headers=None,
) -> bool:
    if str(method or "").upper() != "GET":
        return False
    p = str(path or "")
    if p not in _UI_COOKIE_EXACT_PATHS and not any(p.startswith(prefix) for prefix in _UI_COOKIE_PREFIXES):
        return False
    if has_forwarded_headers(headers):
        return False
    if client_host is not None:
        raw_host = str(client_host or "").strip()
        if raw_host != "testclient" and not is_loopback_host(raw_host):
            return False
    return True


def attach_local_token_cookie(response, request) -> None:
    """对本机直连的 UI 页面响应自动下发 HttpOnly + SameSite=Strict 本地令牌 Cookie。"""
    if response is None or request is None:
        return
    client = getattr(request, "client", None)
    client_host = getattr(client, "host", None) if client is not None else None
    headers = getattr(request, "headers", None)
    path = getattr(getattr(request, "url", None), "path", "")
    if not should_issue_local_cookie(getattr(request, "method", ""), path, client_host=client_host, headers=headers):
        return
    cookies = getattr(request, "cookies", None)
    expected = local_token()
    current = ""
    if cookies:
        try:
            current = str(cookies.get(COOKIE_NAME) or "").strip()
        except Exception:
            current = ""
    if current and secrets.compare_digest(current, expected):
        return
    try:
        response.set_cookie(
            COOKIE_NAME,
            expected,
            httponly=True,
            samesite="strict",
            path="/",
        )
    except Exception:
        pass
