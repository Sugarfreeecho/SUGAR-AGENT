"""把各部件装成一台运行时（Core 的唯一装配点）。"""
from __future__ import annotations

import os
from typing import Any

from .admission import Admission
from .config import Config
from .delivery import DeliveryQueue
from .opstore import OpStore
from .prompts import PromptRegistry
from .quota import QuotaManager, quota_for
from .runtime import TransportRuntime
from .sessionmap import HostPort, SessionMap
from .storage import JsonStore


def create_runtime(
    config: Config,
    host: HostPort,
    adapters: dict[str, Any] | None = None,
    *,
    state_dir: str | None = None,
    console: Any = None,
) -> TransportRuntime:
    base = state_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state")
    base = os.path.abspath(base)
    os.makedirs(base, exist_ok=True)

    adapters = adapters or {}
    # 按通道隔离配额，不再全局混用单一 QuotaModel
    quota_by_channel = {name: quota_for(cfg.quota) for name, cfg in config.channels.items()}
    quota = QuotaManager(quota_by_channel)

    admission = Admission(
        enabled_channels=config.enabled_channels(),
        allowed_principals=config.allowed_principals(),
        allowed_groups=config.allowed_groups(),
        group_members=config.group_members(),
    )
    delivery = DeliveryQueue(
        lambda channel: _sender_for(channel, adapters),
        max_attempts=int(config.delivery.get("max_attempts") or 3),
        backoff=config.delivery.get("backoff") or (0.5, 2.0, 8.0),
        sleeper=lambda _seconds: None,
        readback=bool(config.delivery.get("readback", True)),
    )

    def _normalize_account(channel: str, account: str) -> str:
        adapter = adapters.get(channel)
        if adapter is not None and hasattr(adapter, "normalize_account"):
            try:
                return str(adapter.normalize_account(account))
            except Exception:
                pass
        return account or "default"

    session_map = SessionMap(
        JsonStore(os.path.join(base, "sessions.json")),
        host,
        scope=config.session_scope,
        account_normalizer=_normalize_account,
    )
    session_map.defaults = config.defaults
    runtime = TransportRuntime(
        host=host,
        admission=admission,
        sessions=session_map,
        ops=OpStore(JsonStore(os.path.join(base, "ops.json"))),
        prompts=PromptRegistry(),
        quota=quota,
        delivery=delivery,
        adapters=adapters,
        console=console,
        owner_principals=config.owner_principals(),
        approval_principals=config.approval_principals(),
        channel_configs=config.channels,
        assistant_name=config.assistant_name,
    )
    runtime.defaults = config.defaults
    runtime.push_intermediate = bool(config.push_intermediate)
    runtime.max_private_progress = max(0, int(config.max_private_progress))
    runtime.max_group_progress = max(0, int(config.max_group_progress))
    return runtime


def _sender_for(channel: str, adapters: dict[str, Any]) -> Any:
    adapter = adapters.get(channel)
    if adapter is None:
        raise RuntimeError(f"没有注册通道适配器：{channel}")
    return adapter


def build_adapters(config: Config) -> dict[str, Any]:
    """按 config 里启用的通道装配 App/Adapter。"""
    adapters: dict[str, Any] = {}
    feishu_cfg = config.channels.get("feishu")
    if feishu_cfg is not None and feishu_cfg.enabled:
        try:
            from .apps.feishu import build_app as build_feishu

            adapters["feishu"] = build_feishu(feishu_cfg)
        except ImportError:
            from .channels.feishu import build_channel

            adapters["feishu"] = build_channel()
    wechat_cfg = config.channels.get("wechat")
    if wechat_cfg is not None and wechat_cfg.enabled:
        from .channels.sidecar import SidecarChannel, SidecarSpec
        from .models import Capabilities

        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sidecar", "wechat.mjs")
        adapters["wechat"] = SidecarChannel(
            SidecarSpec(
                name="wechat",
                script=os.path.abspath(script),
                capabilities=Capabilities(
                    text=True, markdown=False, threads=False, mentions=False,
                    buttons=False, cards=False,
                    media_in=frozenset({"image", "file", "voice"}), media_out=frozenset({"image", "file"}),
                    proactive=True, group=True, quota="window10",
                ),
            )
        )
    qq_cfg = config.channels.get("qq")
    if qq_cfg is not None and qq_cfg.enabled:
        from .channels.sidecar import SidecarChannel, SidecarSpec
        from .models import Capabilities

        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sidecar", "qq.mjs")
        adapters["qq"] = SidecarChannel(
            SidecarSpec(
                name="qq",
                script=os.path.abspath(script),
                capabilities=Capabilities(
                    text=True, markdown=False, threads=False, mentions=False,
                    buttons=False, cards=False,
                    media_in=frozenset({"image", "file", "voice"}), media_out=frozenset({"image", "file"}),
                    proactive=True, group=False, quota="rate",
                ),
            )
        )
    return adapters
