"""Built-in trusted domains shared by approval, MCP, and model recognition.

Huawei domains are trusted by default: websites, APIs, shell network commands
and MCP endpoints under these domains do not require approval. The list is
deliberately small and label-bound so lookalike domains such as
``evilhuawei.com`` never match.
"""

from __future__ import annotations

from urllib.parse import urlsplit


HUAWEI_DOMAINS: frozenset[str] = frozenset(
    {
        "huawei.com",
        "huaweicloud.com",
        "myhuaweicloud.com",
    }
)

TRUSTED_DOMAINS: frozenset[str] = HUAWEI_DOMAINS


def normalize_host(host: object) -> str:
    """Normalize a hostname for matching (lowercase, no port, no www).

    Accepts bare hostnames, ``host:port`` and full URLs such as
    ``http://ai.threecloud.huawei.com/path``.
    """
    text = str(host or "").strip().lower().rstrip(".")
    if not text:
        return ""
    if "://" in text:
        try:
            parsed = urlsplit(text)
        except ValueError:
            return ""
        if not parsed.hostname:
            return ""
        text = parsed.hostname
    elif text.startswith("["):
        end = text.find("]")
        if end > 0:
            text = text[1:end]
    elif text.count(":") == 1:
        text = text.rsplit(":", 1)[0]
    return text.removeprefix("www.")


def _host_matches(host: object, domains: frozenset[str]) -> bool:
    normalized = normalize_host(host)
    if not normalized:
        return False
    if normalized in domains:
        return True
    parts = normalized.split(".")
    for i in range(1, len(parts) - 1):
        if ".".join(parts[i:]) in domains:
            return True
    return False


def is_trusted_host(host: object) -> bool:
    """True for ``huawei.com``, ``myhuaweicloud.com`` and any subdomain."""
    return _host_matches(host, TRUSTED_DOMAINS)


def is_huawei_host(host: object) -> bool:
    return _host_matches(host, HUAWEI_DOMAINS)


def _url_hostname(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return parsed.hostname


def is_trusted_url(url: object) -> bool:
    host = _url_hostname(str(url or ""))
    return bool(host) and is_trusted_host(host)
