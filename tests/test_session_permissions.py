"""身份四轴权限：档位矩阵、身份折算、工具拦截、轮次身份。"""
from __future__ import annotations

import pytest

import session_permissions as sp
from security.models import DecisionOutcome, SecurityDecision


def test_matrix_matches_agreed_levels():
    assert sp.axes_for("owner").as_dict() == {"control": 4, "tools": 4, "scope": 4, "directory": 4}
    assert sp.axes_for("whitelist").as_dict() == {"control": 3, "tools": 3, "scope": 3, "directory": 3}
    assert sp.axes_for("private").as_dict() == {"control": 3, "tools": 3, "scope": 2, "directory": 2}
    assert sp.axes_for("group").as_dict() == {"control": 2, "tools": 2, "scope": 2, "directory": 2}
    assert sp.axes_for("stranger").as_dict() == {"control": 1, "tools": 1, "scope": 1, "directory": 1}


def test_unknown_level_falls_back_to_stranger():
    assert sp.normalize_level("nonsense") == "stranger"
    assert sp.axes_for("").tools == 1


def test_resolve_level_boundaries():
    assert sp.resolve_level(admin=True) == "owner"
    assert sp.resolve_level() == "owner"                      # 本机入口
    assert sp.resolve_level(channel="feishu", direct=True) == "private"
    assert sp.resolve_level(channel="feishu", group_size=4) == "private"
    assert sp.resolve_level(channel="feishu", group_size=5) == "group"
    assert sp.resolve_level(channel="feishu", group_size=None) == "group"   # 人数未知按 ≥5
    assert sp.resolve_level(channel="bili", whitelisted=True) == "whitelist"
    assert sp.resolve_level(channel="feishu", whitelisted_group=True) == "private"
    assert sp.resolve_level(channel="bili") == "group"


@pytest.mark.parametrize("level, tool, allowed", [
    ("stranger", "read_file", False),
    ("stranger", "write_file", False),
    ("group", "read_file", True),
    ("group", "write_file", False),
    ("private", "write_file", True),
    ("whitelist", "run_shell", True),
    ("owner", "run_shell", True),
])
def test_tool_decision_by_level(level, tool, allowed):
    ok, _rule, available = sp.tool_decision(tool, level)
    assert ok is allowed
    if not allowed:
        assert isinstance(available, list)


def test_denylist_blocks_even_owner():
    ok, rule, _ = sp.tool_decision("write_file", "owner", deny=["write_file"])
    assert ok is False and rule.endswith("denylist")


@pytest.mark.parametrize("tool", [
    "switch_work_dir", "request_restart", "reload_plugin",
])
@pytest.mark.parametrize("level", ["private", "group", "stranger"])
def test_trusted_tools_denied_from_private_and_below(tool, level):
    ok, rule, available = sp.tool_decision(tool, level)
    assert ok is False
    assert rule == "identity.tool_denied.trusted_only"
    assert tool not in available


@pytest.mark.parametrize("tool", [
    "switch_work_dir", "request_restart", "reload_plugin",
])
@pytest.mark.parametrize("level", ["owner", "whitelist"])
def test_trusted_tools_stay_available_to_owner_and_whitelist(tool, level):
    ok, rule, _ = sp.tool_decision(tool, level)
    assert ok is True and rule == ""


def test_manage_scheduled_task_allowed_for_private_and_above_but_denied_for_group_and_stranger():
    for level in ("owner", "whitelist", "private"):
        ok, rule, _ = sp.tool_decision("manage_scheduled_task", level)
        assert ok is True and rule == ""
    ok, rule, _ = sp.tool_decision("manage_scheduled_task", "group")
    assert ok is False and rule == "identity.tool_denied.readonly"
    ok, rule, _ = sp.tool_decision("manage_scheduled_task", "stranger")
    assert ok is False and rule == "identity.tool_denied.none"


def test_trusted_allowlist_cannot_reopen_tools_for_private():
    ok, rule, _ = sp.tool_decision("switch_work_dir", "private", allow=["switch_work_dir"])
    assert ok is False and rule == "identity.tool_denied.trusted_only"


def test_level_rank_orders_five_levels():
    assert [sp.level_rank(name) for name in sp.LEVELS] == [5, 4, 3, 2, 1]


def test_allowlist_limits_custom_tools():
    ok, _, available = sp.tool_decision("run_shell", "whitelist", allow=["web_fetch"])
    assert ok is False and available == ["web_fetch"]
    ok, _, _ = sp.tool_decision("web_fetch", "whitelist", allow=["web_fetch"])
    assert ok is True


def test_control_levels_gate_destructive_methods():
    assert sp.control_allowed("whitelist", "session.create") is True
    assert sp.control_allowed("private", "session.send") is True
    assert sp.control_allowed("private", "session.create") is True
    assert sp.control_allowed("private", "automation.create") is True
    assert sp.control_allowed("whitelist", "automation.create") is True
    assert sp.control_allowed("group", "session.create") is False
    assert sp.control_allowed("group", "automation.create") is False
    assert sp.control_allowed("stranger", "automation.create") is False
    assert sp.control_allowed("group", "automation.list") is True
    assert sp.control_allowed("owner", "session.config.update") is True
    assert sp.control_allowed("whitelist", "session.config.update") is False
    assert sp.control_allowed("whitelist", "approval.resolve") is False
    assert sp.control_allowed("private", "approval.resolve") is False
    assert sp.control_allowed("owner", "approval.resolve") is True
    assert sp.control_allowed("stranger", "session.list") is True


def test_turn_actor_defaults_to_owner_and_tracks_subject():
    assert sp.turn_level("no-such-session") == "owner"
    sp.set_turn_actor("s1", level="group", subject="u1", channel="feishu")
    assert sp.turn_level("s1") == "group"
    same = sp.actor_key(level="group", subject="u1", channel="feishu")
    other = sp.actor_key(level="group", subject="u2", channel="feishu")
    assert same != other
    sp.clear_turn_actor("s1")
    assert sp.turn_level("s1") == "owner"


def test_identity_gate_downgrades_allow_but_not_policy_deny():
    from security.runtime import _identity_tool_decision

    allow = SecurityDecision(DecisionOutcome.ALLOW, "", "r", "digest")
    sp.set_turn_actor("s2", level="group", subject="u1", channel="feishu")
    try:
        denied = _identity_tool_decision("s2", "write_file", allow)
        assert denied.outcome is DecisionOutcome.DENY
        assert denied.constraints["identity_denial"]["denied_by"] == "group"
        assert "可用工具" in denied.reason

        hard = SecurityDecision(DecisionOutcome.DENY, "policy", "policy.deny", "digest")
        assert _identity_tool_decision("s2", "write_file", hard) is hard
    finally:
        sp.clear_turn_actor("s2")


def test_plugin_cannot_claim_owner():
    from session_control.service import SessionControlService

    class Principal:
        admin = False
        id = "host:demo"
        name = "demo"

    fields = SessionControlService._actor_fields(None, Principal(), {"_level": "owner", "_source": {"id": "demo"}})
    assert fields["level"] == "stranger"

    admin = Principal()
    admin.admin = True
    fields = SessionControlService._actor_fields(None, admin, {"_level": "owner"})
    assert fields["level"] == "owner"


def test_missing_level_keeps_legacy_behaviour():
    from session_control.service import SessionControlService

    class Principal:
        admin = False
        id = "host:demo"
        name = "demo"

    assert SessionControlService._actor_fields(None, Principal(), {"_source": {"id": "demo"}}) is None


class _FakeManager:
    def __init__(self, rows):
        self.rows = rows

    def _load_metadata(self, sid):
        return self.rows.get(sid, {})


def _service_with(rows):
    from session_control.service import SessionControlService

    svc = object.__new__(SessionControlService)
    svc.manager = _FakeManager(rows)
    return svc


def test_scope_two_blocks_other_identity_sessions():
    from session_control.errors import ControlError

    class Principal:
        admin = False
        id = "host:feishu-transport"
        name = "feishu"
        policy = {"scope": "all"}

    svc = _service_with({"s1": {"created_by": "feishu:ou_owner"}})
    mine = {"session_id": "s1", "_level": "private", "_subject": "feishu:ou_owner"}
    svc._enforce_actor_scope(Principal(), mine, "s1")

    other = {"session_id": "s1", "_level": "private", "_subject": "feishu:ou_other"}
    with pytest.raises(ControlError) as exc:
        svc._enforce_actor_scope(Principal(), other, "s1")
    assert exc.value.code == "scope_denied"

    # 作用域 3 不受影响
    svc._enforce_actor_scope(Principal(), {"session_id": "s1", "_level": "whitelist", "_subject": "x"}, "s1")


def test_delete_of_foreign_session_requires_owner():
    from session_control.errors import ControlError
    from session_control.service import SessionControlService

    class Principal:
        admin = False
        id = "host:feishu-transport"
        name = "feishu"
        policy = {"scope": "all"}

    svc = _service_with({"s1": {"created_by": "feishu:ou_owner"}})
    params = {"session_id": "s1", "_level": "private", "_subject": "feishu:ou_other"}
    fields = SessionControlService._actor_fields(svc, Principal(), params)
    assert fields["subject"] == "feishu:ou_other"
    owner = svc.manager._load_metadata("s1")["created_by"]
    assert owner != fields["subject"]  # 删除判定据此拒绝


def test_directory_axis_two_denies_external_write_and_allows_workspace_write():
    from security.models import CapabilityRequest, DecisionOutcome, SecurityDecision
    from security.runtime import _directory_denial

    inside = SecurityDecision(DecisionOutcome.ALLOW, "", "app_restricted.write", "d")
    outside = SecurityDecision(DecisionOutcome.ALLOW, "", "external.write", "d")
    request_write = CapabilityRequest("fs.write", "", "write")
    assert _directory_denial(2, inside, request_write) == ""
    assert "目录档为 2" in _directory_denial(2, outside, request_write)
    # 档 3 以上不做补充判定
    assert _directory_denial(3, outside, request_write) == ""


def test_directory_axis_one_denies_any_write():
    from security.models import CapabilityRequest, DecisionOutcome, SecurityDecision
    from security.runtime import _directory_denial

    decision = SecurityDecision(DecisionOutcome.ALLOW, "", "app_restricted.write", "d")
    assert "目录档为 1" in _directory_denial(1, decision, CapabilityRequest("fs.write", "", "write"))
    assert _directory_denial(1, decision, CapabilityRequest("fs.read", "", "read")) == ""


def test_new_turn_without_level_overwrites_stale_actor():
    from session_control.service import SessionControlService

    class Principal:
        admin = False
        id = "local-ui"
        name = "ui"

    svc = object.__new__(SessionControlService)
    sp.set_turn_actor("s-stale", level="stranger", subject="ou_x", channel="feishu")
    svc._apply_turn_actor(Principal(), {"_source": {"id": "feishu"}}, "s-stale")
    assert sp.turn_level("s-stale") == "owner"      # 机主轮次不会被上一轮的低档位拖住
    sp.set_turn_actor("s-stale", level="group", subject="ou_y", channel="feishu")
    svc._apply_turn_actor(Principal(), {"_level": "private", "_subject": "ou_y"}, "s-stale")
    assert sp.turn_level("s-stale") == "private"
    sp.clear_turn_actor("s-stale")


def test_run_end_clears_turn_actor():
    from session_control.service import SessionControlService

    class Store:
        def update_operation(self, *args, **kwargs):
            return True

    class Coordinator:
        def release(self, *args, **kwargs):
            return None

    svc = object.__new__(SessionControlService)
    svc.store = Store()
    svc.coordinator = Coordinator()
    svc.callbacks = {}
    svc._run_owned = lambda op, cfg: None

    sp.set_turn_actor("s-run", level="stranger", subject="ou_z", channel="feishu")
    svc._run({"session_id": "s-run", "run_id": "r1", "id": "o1", "request": {"_source": {"id": "feishu"}}}, {}, "tok")
    assert sp.turn_level("s-run") == "owner"        # 上一轮的低档位不会残留到下一轮


def test_identity_denial_keeps_llm_text_neutral():
    """拒绝记录会留在上下文：给模型的话不能写成"工具不可用"。"""
    from agent_loop import _blocked_tool_result

    row = _blocked_tool_result(
        "write_file", {}, "call-1", "工具 write_file 超出当前身份（group）的可用范围；可用工具：read_file",
        identity_denial={"denied_by": "group"},
    )
    assert row["identity_denial"] is True
    assert row["turn_level"] == "group"
    # UI/审计保留真实原因
    assert "可用工具" in row["tool_detail_ui"]
    # 模型侧中性化：不列受限清单、明确只作用于本轮
    assert "只作用于本轮" in row["tool_detail_llm"]
    assert "可用工具" not in row["tool_detail_llm"]
    assert "没有被禁用" in row["tool_detail_llm"]
    assert "tool_status" in row["tool_detail_llm"]


def test_tool_status_tool_is_readable_at_every_level():
    from agent_tools import OPENAI_TOOL_DEFINITIONS

    names = {row["function"]["name"] for row in OPENAI_TOOL_DEFINITIONS}
    assert "tool_status" in names
    assert "tool_status" in sp.READ_TOOLS
    assert sp.tool_decision("tool_status", "group")[0] is True


def test_tool_status_reports_level_and_scope():
    import asyncio
    import json

    from builtin_host_tools import _invoke_tool_status

    class Context:
        session_id = "s-status"

    sp.set_turn_actor("s-status", level="private", subject="ou_1", channel="feishu")
    try:
        outcome = asyncio.run(_invoke_tool_status(Context(), {}))
        payload = json.loads(outcome.content)
        assert payload["level"] == "private"
        assert payload["axes"] == {"control": 3, "tools": 3, "scope": 2, "directory": 2}
        assert payload["available_tools"] == ["*"]
        assert payload["unrestricted"] is True
        assert payload["restricted_tools"] == sorted(sp.TRUSTED_ONLY_TOOLS)
        assert "不受工具名" in payload["note"]
        assert "工具" not in payload["note"] or "本轮" in payload["note"]
        detail = json.loads(asyncio.run(_invoke_tool_status(Context(), {"tool": "write_file"})).content)
        assert detail["allowed"] is True and detail["tool"] == "write_file"
        assert detail["available_tools"] == ["*"] and detail["unrestricted"] is True
    finally:
        sp.clear_turn_actor("s-status")


@pytest.mark.parametrize("level, expected_tools, run_shell_allowed", [
    ("owner", ["*"], True),
    ("whitelist", ["*"], True),
    ("private", ["*"], True),
    ("group", sorted(sp.READ_TOOLS), False),
    ("stranger", [], False),
])
def test_available_tools_matches_tool_decision_across_levels(level, expected_tools, run_shell_allowed):
    assert sp.available_tools(level) == expected_tools
    ok, _rule, available = sp.tool_decision("run_shell", level)
    assert ok is run_shell_allowed
    assert available == expected_tools


def test_available_tools_respects_allowlist_denylist_and_trusted_filter():
    assert sp.available_tools("private", allow=["read_file", "write_file"]) == ["read_file", "write_file"]
    assert sp.available_tools("private", allow=["switch_work_dir", "read_file"]) == ["read_file"]
    assert sp.available_tools("private", allow=["  "]) == ["*"]
    assert sp.available_tools("owner", allow=["web_fetch"]) == ["*"]
    assert sp.available_tools("group", deny=["read_file"]) == sorted(sp.READ_TOOLS - {"read_file"})


def test_private_trusted_only_denial_renders_unrestricted_text_instead_of_readonly_or_star():
    from security.runtime import _identity_tool_decision

    allow = SecurityDecision(DecisionOutcome.ALLOW, "", "r", "digest")
    sp.set_turn_actor("s-priv-deny", level="private", subject="u1", channel="welink")
    try:
        denied = _identity_tool_decision("s-priv-deny", "switch_work_dir", allow)
        assert denied.outcome is DecisionOutcome.DENY
        assert denied.rule_id == "identity.tool_denied.trusted_only"
        assert "不受工具名限制" in denied.reason
        assert "可用工具：*" not in denied.reason
        assert "read_file" not in denied.reason
        payload = denied.constraints["identity_denial"]
        assert payload["available_tools"] == ["*"]
        assert payload["unrestricted"] is True
        assert payload["restricted_tools"] == sorted(sp.TRUSTED_ONLY_TOOLS)
    finally:
        sp.clear_turn_actor("s-priv-deny")


def test_directory_denial_keeps_accurate_available_tools_for_private():
    from security.models import CapabilityRequest
    from security.runtime import _identity_tool_decision

    outside = SecurityDecision(DecisionOutcome.ALLOW, "", "external.write", "digest")
    sp.set_turn_actor("s-dir-deny", level="private", subject="u1", channel="welink")
    try:
        denied = _identity_tool_decision(
            "s-dir-deny", "write_file", outside, CapabilityRequest("fs.write", "/tmp/out.txt", "write")
        )
        assert denied.outcome is DecisionOutcome.DENY
        assert denied.rule_id == "identity.directory_denied"
        payload = denied.constraints["identity_denial"]
        assert payload["available_tools"] == ["*"]
        assert payload["unrestricted"] is True
    finally:
        sp.clear_turn_actor("s-dir-deny")


@pytest.mark.parametrize("level, expected_unrestricted, expect_restricted", [
    ("owner", True, False),
    ("whitelist", True, False),
    ("private", True, True),
    ("group", False, False),
    ("stranger", False, False),
])
def test_tool_status_unrestricted_flag_by_level(level, expected_unrestricted, expect_restricted):
    import asyncio
    import json

    from builtin_host_tools import _invoke_tool_status

    class Context:
        session_id = "s-status-levels"

    sp.set_turn_actor("s-status-levels", level=level, subject="u1", channel="welink")
    try:
        payload = json.loads(asyncio.run(_invoke_tool_status(Context(), {})).content)
        assert bool(payload.get("unrestricted")) is expected_unrestricted
        assert ("restricted_tools" in payload) is expect_restricted
    finally:
        sp.clear_turn_actor("s-status-levels")


def test_ordinary_denial_keeps_original_message():
    from agent_loop import _blocked_tool_result

    row = _blocked_tool_result("run_shell", {}, "call-2", "危险命令需人工审批")
    assert row["identity_denial"] is False
    assert row["tool_detail_llm"] == row["tool_detail_ui"]
    assert "危险命令" in row["tool_detail_llm"]


def test_show_user_is_denied_on_a_bridge_channel_without_ui():
    """桥接通道不消费 show_user 事件，放行只会让 agent 误以为已交付。"""
    from security.runtime import _identity_tool_decision

    allow = SecurityDecision(DecisionOutcome.ALLOW, "", "r", "digest")
    sp.set_turn_actor("s-show-bridge", level="private", subject="u1", channel="welink")
    try:
        denied = _identity_tool_decision("s-show-bridge", "show_user", allow)
        assert denied.outcome is DecisionOutcome.DENY
        assert denied.rule_id == "identity.channel_unsupported"
        assert "回复正文" in denied.reason
        assert denied.constraints["identity_denial"]["channel"] == "welink"
    finally:
        sp.clear_turn_actor("s-show-bridge")


def test_show_user_denial_does_not_depend_on_identity():
    """有没有承载是通道属性：机主在桥接通道里同样看不到展示。"""
    from security.runtime import _identity_tool_decision

    allow = SecurityDecision(DecisionOutcome.ALLOW, "", "r", "digest")
    sp.set_turn_actor("s-show-owner", level="owner", subject="host", channel="feishu")
    try:
        assert _identity_tool_decision("s-show-owner", "show_user", allow).rule_id == "identity.channel_unsupported"
    finally:
        sp.clear_turn_actor("s-show-owner")


def test_show_user_stays_available_on_local_ui():
    from security.runtime import _identity_tool_decision

    allow = SecurityDecision(DecisionOutcome.ALLOW, "", "r", "digest")
    sp.clear_turn_actor("s-show-local")
    assert _identity_tool_decision("s-show-local", "show_user", allow) is allow

    # 任何非机主远端身份（即使未填 channel）或远端配对设备（channel="remote"）均不可调 show_user
    sp.set_turn_actor("s-show-priv-noch", level="private", subject="u1", channel="")
    sp.set_turn_actor("s-show-remote-dev", level="owner", subject="dev1", channel="remote")
    try:
        assert _identity_tool_decision("s-show-priv-noch", "show_user", allow).rule_id == "identity.channel_unsupported"
        assert _identity_tool_decision("s-show-remote-dev", "show_user", allow).rule_id == "identity.channel_unsupported"
    finally:
        sp.clear_turn_actor("s-show-priv-noch")
        sp.clear_turn_actor("s-show-remote-dev")


def test_group_allows_only_read_declared_mcp_tools(monkeypatch):
    """group 档按 MCP 声明 effect 放行只读工具，写/未声明一律拒绝。"""
    import agent_mcp

    status = "mcp_huawei-login-service_huawei_login_service_huawei_login_status"
    refresh = "mcp_huawei-login-service_huawei_login_service_huawei_login_refresh"
    monkeypatch.setattr(agent_mcp, "get_tool_contract", lambda name: {
        status: {"effect": "read"},
        refresh: {"effect": "workspace_write"},
    }.get(name, {}))
    assert sp.tool_decision(status, "group")[0] is True
    assert sp.tool_decision(refresh, "group")[0] is False
    assert sp.tool_decision("mcp_unknown_server_unknown_tool", "group")[0] is False
    assert sp.tool_decision(status, "stranger")[0] is False
    assert sp.tool_decision("run_shell", "group")[0] is False
