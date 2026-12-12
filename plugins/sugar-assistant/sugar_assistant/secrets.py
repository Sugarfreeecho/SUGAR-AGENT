"""Windows DPAPI 加密的插件凭据存储。

位置：<插件 data>/credentials.json
结构：
  {"feishu": {"app_id": "cli_xxx", "app_secret_dpapi": "<base64>"}}

DPAPI 用当前 Windows 用户绑定，复制到别的机器/别的用户都解不开。
"""
from __future__ import annotations

import base64
import json
import os

from . import paths


def _path() -> str:
    return os.path.join(paths.data_dir(), "credentials.json")


def _dpapi(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("DPAPI 仅 Windows 可用")
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    blob_in = DATA_BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data), ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise RuntimeError("DPAPI 调用失败")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def load() -> dict:
    try:
        with open(_path(), "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def save(data: dict) -> None:
    target = _path()
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def feishu_credentials() -> dict[str, str]:
    """返回 {'app_id': ..., 'app_secret': ...}，没有就返回空串。"""
    block = (load().get("feishu") or {})
    app_id = str(block.get("app_id") or "")
    secret = ""
    enc = str(block.get("app_secret_dpapi") or "")
    if enc:
        try:
            secret = _dpapi(base64.b64decode(enc), protect=False).decode("utf-8")
        except Exception:
            secret = ""
    if not secret:
        secret = str(block.get("app_secret") or "")
    return {"app_id": app_id, "app_secret": secret}


def save_feishu(app_id: str, app_secret: str) -> str:
    block = {"app_id": app_id}
    try:
        block["app_secret_dpapi"] = base64.b64encode(_dpapi(app_secret.encode("utf-8"), protect=True)).decode("ascii")
    except Exception:
        block["app_secret"] = app_secret
    data = load()
    data["feishu"] = block
    save(data)
    return _path()


def qq_credentials() -> dict[str, str]:
    """返回 {'app_id': ..., 'app_secret': ..., 'user_openid': ...}，优先凭据文件，兜底环境变量。"""
    block = load().get("qq") or {}
    app_id = str(block.get("app_id") or "").strip()
    secret = ""
    enc = str(block.get("app_secret_dpapi") or "")
    if enc:
        try:
            secret = _dpapi(base64.b64decode(enc), protect=False).decode("utf-8")
        except Exception:
            secret = ""
    if not secret:
        secret = str(block.get("app_secret") or "").strip()
    user_openid = str(block.get("user_openid") or "").strip()
    if not app_id:
        app_id = os.getenv("QQBOT_APP_ID", "").strip()
    if not secret:
        secret = os.getenv("QQBOT_APP_SECRET", "").strip()
    return {"app_id": app_id, "app_secret": secret, "user_openid": user_openid}


def save_qq(app_id: str, app_secret: str, *, user_openid: str = "") -> str:
    block: dict[str, str] = {"app_id": app_id.strip()}
    if user_openid.strip():
        block["user_openid"] = user_openid.strip()
    try:
        block["app_secret_dpapi"] = base64.b64encode(_dpapi(app_secret.strip().encode("utf-8"), protect=True)).decode("ascii")
    except Exception:
        block["app_secret"] = app_secret.strip()
    data = load()
    data["qq"] = block
    save(data)
    return _path()


def clear_qq() -> None:
    data = load()
    if "qq" in data:
        data.pop("qq", None)
        save(data)
