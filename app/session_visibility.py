"""Who may read which session's durable history.

The control plane (``session.list/get/history/search``) enforced the scope
axis, while the in-process read tools (``history_context`` and the raw
``ls``/``read_file``/``grep`` file tools) did not: a ``group`` or ``stranger``
turn could search every session on the machine. Both paths now ask the same
predicate, so the two rule sets cannot drift apart again.

Scope axis (``session_permissions.MATRIX``):

* ``4`` — every session on the machine
* ``3`` — all sessions created by the same system/app channel (``metadata.origin``),
  across all of that channel's session directories; capped to tier 2 inside a
  shared group session
* ``2`` — own sessions, sessions flagged ``shared``, and (for ``group``)
  sessions created by the same channel (``metadata.origin``)
* ``1`` — the current session only

An unregistered session resolves to ``owner`` in ``get_turn_actor`` (local UI
has no identity), which keeps local behaviour unchanged; every IM/session
control turn registers its actor before tools run.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from session_permissions import axes_for, get_turn_actor, normalize_level


def turn_actor(current_session_id: str, level: str | None = None) -> dict[str, str]:
    """Actor of the current turn; ``level`` overrides the registered level."""
    actor = dict(get_turn_actor(str(current_session_id or "")))
    if level:
        # Unknown labels must fail closed: normalize_level defaults to stranger,
        # never to the (possibly owner) level registered for this session.
        actor["level"] = normalize_level(level)
    return {
        "level": str(actor.get("level") or "stranger"),
        "subject": str(actor.get("subject") or ""),
        "channel": str(actor.get("channel") or ""),
    }


def session_meta(session_manager: Any, session_id: str) -> dict[str, Any]:
    """Session metadata, tolerating managers and test doubles alike."""
    sid = str(session_id or "")
    if not sid:
        return {}
    loader = getattr(session_manager, "_load_metadata", None)
    if callable(loader):
        try:
            meta = loader(sid)
            if isinstance(meta, dict):
                return meta
        except Exception:
            pass
    try:
        path = Path(session_manager._resolve_session_path(sid)) / "metadata.json"
        raw = path.read_text(encoding="utf-8")
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def can_see_session(
    session_manager: Any,
    current_session_id: str,
    session_id: str,
    *,
    level: str | None = None,
    subject: str | None = None,
    channel: str | None = None,
    meta: dict | None = None,
) -> bool:
    """May the current turn read ``session_id``'s durable history?"""
    sid = str(session_id or "")
    current = str(current_session_id or "")
    if not sid:
        return False
    if sid == current:
        # You are already inside this conversation; reading it leaks nothing new.
        return True
    actor = turn_actor(current, level)
    axis = axes_for(actor["level"]).scope
    if axis >= 4:
        return True
    data = meta if isinstance(meta, dict) else session_meta(session_manager, sid)
    if axis == 3:
        current_meta = session_meta(session_manager, current) if current else {}
        if bool(current_meta.get("shared")):
            # 大群共享会话里的白名单用户作用域按 2 档收束，避免把私聊历史带进公共群。
            axis = 2
        else:
            source = str(channel if channel is not None else actor.get("channel") or current_meta.get("origin") or "").strip()
            target_origin = str(data.get("origin") or "").strip()
            if source:
                return bool(target_origin) and target_origin == source
            return not target_origin
    if axis <= 1:
        # Strangers only ever see the conversation they are already inside;
        # no shared/own-session lookups leak the owner's other histories.
        return False
    owner = str(data.get("created_by") or "")
    who = str(subject if subject is not None else actor.get("subject") or "")
    source = str(channel if channel is not None else actor.get("channel") or "")
    allowed = bool(owner) and bool(who) and owner == who
    if not allowed and bool(data.get("shared")):
        # IM group sessions are explicitly shared by their creator.
        allowed = True
    if not allowed and actor["level"] == "group":
        # Same plugin/channel group members share one session.
        allowed = bool(source) and source == str(data.get("origin") or "")
    return allowed


def visible_session_ids(
    session_manager: Any,
    current_session_id: str,
    session_ids: Iterable[str] | None = None,
    *,
    level: str | None = None,
) -> set[str]:
    """The subset of ``session_ids`` the current turn may read.

    ``None`` means "every session directory under the sessions root".
    """
    if session_ids is None:
        try:
            entries = Path(session_manager.sessions_dir).iterdir()
        except OSError:
            entries = ()
        session_ids = [entry.name for entry in entries if entry.is_dir()]
    current = str(current_session_id or "")
    wanted = {str(sid) for sid in session_ids if str(sid or "")}
    wanted.add(current)
    actor = turn_actor(current, level)
    if axes_for(actor["level"]).scope >= 4:
        return wanted
    return {
        sid
        for sid in wanted
        if can_see_session(session_manager, current, sid, level=actor["level"])
    }


__all__ = ["can_see_session", "session_meta", "turn_actor", "visible_session_ids"]
