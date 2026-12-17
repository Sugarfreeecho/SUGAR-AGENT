"""Identity scope for history reads: one predicate, two enforcement points.

Covers the built-in history tool (`history_context`) and the raw file tools
(`ls` / `read_file` / `grep`), which previously read every session on the
machine regardless of the turn's identity.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import history_context as history
from session_permissions import clear_turn_actor, set_turn_actor
from session_visibility import can_see_session, visible_session_ids

A = "11111111-1111-4111-8111-111111111111"  # current session, created by alice
B = "22222222-2222-4222-8222-222222222222"  # alice's other session
C = "33333333-3333-4333-8333-333333333333"  # shared group session (bob)
D = "44444444-4444-4444-8444-444444444444"  # same origin as plugin-x (bob)
E = "55555555-5555-4555-8555-555555555555"  # someone else's private session

SPECS = {
    A: {"created_by": "alice"},
    B: {"created_by": "alice"},
    C: {"created_by": "bob", "shared": True},
    D: {"created_by": "bob", "origin": "plugin-x"},
    E: {"created_by": "bob"},
}


class _Manager:
    def __init__(self, root: Path):
        self.sessions_dir = root

    def _resolve_session_path(self, sid: str):
        return self.sessions_dir / sid

    def _normalize_session_id(self, sid: str):
        return sid


@pytest.fixture()
def root():
    """Short temp root: pytest's basetemp plus 36-char session ids hits MAX_PATH."""
    path = Path(tempfile.mkdtemp(prefix="sv-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture()
def manager(root):
    sessions = root / "sessions"
    sessions.mkdir()
    for sid, meta in SPECS.items():
        directory = sessions / sid
        directory.mkdir()
        (directory / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        (directory / "events.jsonl").write_text(
            json.dumps({"seq": 1, "type": "model_user", "payload": {"content": f"unique-{sid}"}}) + "\n",
            encoding="utf-8",
        )
    return _Manager(sessions)


@pytest.fixture(autouse=True)
def _clean_actors():
    yield
    for sid in SPECS:
        clear_turn_actor(sid)


def test_visible_sessions_per_level(manager):
    every = set(SPECS)

    def visible(level):
        set_turn_actor(A, level=level, subject="alice", channel="plugin-x")
        return visible_session_ids(manager, A, list(SPECS))

    assert visible("owner") == every
    # Tier 3: current conversation + every session created by the same app/channel origin ("plugin-x").
    assert visible("whitelist") == {A, D}
    # Tier 2: own + explicitly shared, and (group only) same-origin sessions.
    assert visible("private") == {A, B, C}
    assert visible("group") == {A, B, C, D}
    # Tier 1: the conversation you are already inside, nothing else.
    assert visible("stranger") == {A}


def test_unknown_level_falls_closed(manager):
    # A registered owner turn must not survive a bogus override.
    set_turn_actor(A, level="owner", subject="alice", channel="plugin-x")
    assert visible_session_ids(manager, A, list(SPECS), level="not-a-level") == {A}


def test_registered_turn_actor_drives_the_filter(manager):
    set_turn_actor(A, level="group", subject="alice", channel="plugin-x")
    assert visible_session_ids(manager, A, list(SPECS)) == {A, B, C, D}

    set_turn_actor(A, level="stranger", subject="alice", channel="plugin-x")
    assert visible_session_ids(manager, A, list(SPECS)) == {A}


def test_global_search_respects_identity(manager):
    query = f"unique-{E}"
    assert history.history_context(manager, A, scope="global", query=query, level="group")["results"] == []
    assert history.history_context(manager, A, scope="global", query=query, level="stranger")["results"] == []

    hit = history.history_context(manager, A, scope="global", query=query, level="owner")["results"]
    assert [row["session_id"] for row in hit] == [E]


def test_read_ref_respects_identity(manager):
    ref = f"history:{E}:event:1"
    with pytest.raises(ValueError):
        history.history_context(manager, A, action="read", scope="global", ref=ref, level="group")
    with pytest.raises(ValueError):
        history.history_context(manager, A, action="read", scope="global", ref=ref, level="stranger")

    got = history.history_context(manager, A, action="read", scope="global", ref=ref, level="owner")
    assert f"unique-{E}" in got["content"]


def test_shared_session_stays_readable_for_group_members(manager):
    ref = f"history:{C}:event:1"
    got = history.history_context(manager, A, action="read", scope="global", ref=ref, level="group")
    assert f"unique-{C}" in got["content"]


def test_can_see_session_tolerates_missing_metadata(root):
    sessions = root / "sessions"
    sessions.mkdir()
    manager = _Manager(sessions)
    (sessions / E).mkdir()
    assert can_see_session(manager, A, E, level="group") is False
    assert can_see_session(manager, A, A, level="stranger") is True


def _request(path: Path, tool: str):
    from security.models import CapabilityRequest

    return CapabilityRequest.create(
        action="fs.read",
        resource=str(path),
        effect="read",
        metadata={"tool": tool, "paths": [str(path)]},
    )


@pytest.fixture()
def fake_sessions_dir(root, monkeypatch):
    sessions = root / "runtime" / "sessions"
    sessions.mkdir(parents=True)
    module = types.ModuleType("agent_harness")
    module.SESSIONS_DIR = sessions
    monkeypatch.setitem(sys.modules, "agent_harness", module)
    return sessions


def test_directory_axis_blocks_session_reads_below_tier_three(fake_sessions_dir):
    from security.runtime import _directory_denial

    decision = SimpleNamespace(rule_id="")
    target = fake_sessions_dir / E / "events.jsonl"

    for axis in (1, 2):
        assert "会话目录" in _directory_denial(axis, decision, _request(target, "read_file"))
        assert "grep" in _directory_denial(axis, decision, _request(fake_sessions_dir.parent, "grep"))
    # Owner/whitelist keep the raw tools.
    assert _directory_denial(3, decision, _request(target, "read_file")) == ""
    assert _directory_denial(4, decision, _request(fake_sessions_dir.parent, "grep")) == ""


def test_directory_axis_leaves_normal_reads_alone(fake_sessions_dir):
    from security.runtime import _directory_denial

    decision = SimpleNamespace(rule_id="")
    other = fake_sessions_dir.parent / "notes.txt"
    other.write_text("hello", encoding="utf-8")

    assert _directory_denial(2, decision, _request(other, "read_file")) == ""
    # Listing the parent still works; only recursive reads are pinned down.
    assert _directory_denial(2, decision, _request(fake_sessions_dir.parent, "ls")) == ""


def test_whitelist_scope_is_app_channel_only_and_capped_in_shared_group(root):
    sessions = root / "sessions"
    sessions.mkdir()
    ws1 = root / "ws1"
    ws2 = root / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    s_feishu_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    s_feishu_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    s_wechat = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    s_webui = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    s_feishu_shared = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    s_feishu_other_priv = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    specs = {
        s_feishu_a: {"created_by": "alice", "origin": "sugar-assistant:feishu", "work_dir": str(ws1)},
        s_feishu_b: {"created_by": "bob", "origin": "sugar-assistant:feishu", "work_dir": str(ws2)},
        s_wechat: {"created_by": "alice", "origin": "sugar-assistant:wechat", "work_dir": str(ws1)},
        s_webui: {"created_by": "owner", "work_dir": str(ws1)},
        s_feishu_shared: {"created_by": "bob", "origin": "sugar-assistant:feishu", "shared": True, "work_dir": str(ws1)},
        s_feishu_other_priv: {"created_by": "bob", "origin": "sugar-assistant:feishu", "work_dir": str(ws1)},
    }
    for sid, meta in specs.items():
        d = sessions / sid
        d.mkdir()
        (d / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    mgr = _Manager(sessions)
    try:
        # 1. 白名单（作用域 3）：可见同一应用通道（sugar-assistant:feishu）下所有会话目录的会话，
        #    跨对话目录（ws1/ws2）可见，但看不到微信（sugar-assistant:wechat）和本机 WebUI 会话；
        #    机主（作用域 4）全可见。
        set_turn_actor(s_feishu_a, level="whitelist", subject="alice", channel="sugar-assistant:feishu")
        assert visible_session_ids(mgr, s_feishu_a, list(specs)) == {
            s_feishu_a, s_feishu_b, s_feishu_shared, s_feishu_other_priv,
        }
        assert can_see_session(mgr, s_feishu_a, s_feishu_b) is True
        assert can_see_session(mgr, s_feishu_a, s_wechat) is False
        assert can_see_session(mgr, s_feishu_a, s_webui) is False
        assert can_see_session(mgr, s_feishu_a, s_wechat, level="owner") is True
        assert can_see_session(mgr, s_feishu_a, s_webui, level="owner") is True

        # 2. 大群共享会话里的白名单用户作用域收束为 2：看不到他人在飞书里的私聊会话
        set_turn_actor(s_feishu_shared, level="whitelist", subject="alice", channel="sugar-assistant:feishu")
        assert can_see_session(mgr, s_feishu_shared, s_feishu_other_priv) is False
        assert can_see_session(mgr, s_feishu_shared, s_feishu_a) is True  # 本人创建的仍可见
    finally:
        for sid in specs:
            clear_turn_actor(sid)
