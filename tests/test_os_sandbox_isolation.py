"""End-to-end and cross-platform tests for Step 3 OS filesystem + network sandboxing."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _load_posix_helper_module():
    spec = importlib.util.spec_from_file_location(
        "sugaragent_egress_helper_mod",
        APP_DIR / "native" / "sugaragent-egress-helper.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _active_ctx(workspace: Path, *, session_id: str, intent: str = "none"):
    from security.models import (
        CapabilityRequest,
        DecisionOutcome,
        PERMISSION_PRESETS,
        PermissionMode,
        SecurityDecision,
    )

    request = CapabilityRequest.create(
        action="process.exec",
        resource="sandbox test",
        effect="workspace_write",
        arguments={"command": "sandbox test"},
        metadata={"egress_intent": intent, "destinations": []},
    )
    decision = SecurityDecision(DecisionOutcome.ALLOW, "test", "test", request.digest(4))
    return {
        "session_id": session_id,
        "workspace": workspace,
        "context": PERMISSION_PRESETS[PermissionMode.ASK_FOR_APPROVAL],
        "request": request,
        "decision": decision,
    }


# ------------------------------------------------------------------ cross-platform policy & fail-closed tests

def test_sandbox_fail_closed_blocks_degraded_launch(monkeypatch, tmp_path):
    from security import egress_guard as guard

    monkeypatch.setenv("SUGAR_AGENT_EGRESS_HELPER", "definitely-missing-helper")
    monkeypatch.setenv("SANDBOX_FAIL_CLOSED", "1")
    guard.sandbox_health(refresh=True)
    with pytest.raises(PermissionError, match="fail-closed"):
        guard.prepare_egress_launch(
            ["echo", "ok"], {}, command="echo ok", active_context=_active_ctx(tmp_path, session_id="fc-1")
        )


@pytest.mark.parametrize("remote_setting", [None, "1"])
def test_sandbox_fail_closed_remote_only_blocks_untrusted_remote(monkeypatch, tmp_path, remote_setting):
    import session_permissions as sp
    from security import egress_guard as guard

    monkeypatch.setenv("SUGAR_AGENT_EGRESS_HELPER", "definitely-missing-helper")
    monkeypatch.setenv("SANDBOX_FAIL_CLOSED", "0")
    if remote_setting is None:
        monkeypatch.delenv("SANDBOX_FAIL_CLOSED_REMOTE", raising=False)
    else:
        monkeypatch.setenv("SANDBOX_FAIL_CLOSED_REMOTE", remote_setting)
    guard.sandbox_health(refresh=True)

    # Owner falls back to degraded
    owner_launch = guard.prepare_egress_launch(
        ["echo", "ok"], {}, command="echo ok", active_context=_active_ctx(tmp_path, session_id="fc-owner")
    )
    assert owner_launch.enforcement_level == "degraded"

    # Whitelist (trusted tier) also falls back to degraded under SANDBOX_FAIL_CLOSED=0
    sp.set_turn_actor("fc-wl", level="whitelist", subject="u-wl", channel="sugar-assistant:qq")
    try:
        wl_launch = guard.prepare_egress_launch(
            ["echo", "ok"], {}, command="echo ok", active_context=_active_ctx(tmp_path, session_id="fc-wl")
        )
        assert wl_launch.enforcement_level == "degraded"
    finally:
        sp.clear_turn_actor("fc-wl")

    # Private remote actor fails closed
    sp.set_turn_actor("fc-priv", level="private", subject="u-priv", channel="feishu")
    try:
        with pytest.raises(PermissionError, match="fail-closed"):
            guard.prepare_egress_launch(
                ["echo", "ok"], {}, command="echo ok", active_context=_active_ctx(tmp_path, session_id="fc-priv")
            )
    finally:
        sp.clear_turn_actor("fc-priv")


@pytest.mark.parametrize("level", ["owner", "whitelist", "private", "group", "stranger"])
def test_full_access_shell_respects_remote_identity(monkeypatch, tmp_path, level):
    import agent_tools
    import runtime_files
    import session_permissions as sp
    from security import egress_guard as guard, runtime
    from security.models import PERMISSION_PRESETS, PermissionMode

    sid = "remote-mode-" + level
    active = _active_ctx(tmp_path, session_id=sid)
    active["context"] = PERMISSION_PRESETS[PermissionMode.FULL_ACCESS]
    monkeypatch.setenv("EGRESS_HELPER_ENABLED", "0")
    monkeypatch.delenv("SANDBOX_FAIL_CLOSED_REMOTE", raising=False)
    monkeypatch.delenv("SANDBOX_FAIL_CLOSED", raising=False)
    monkeypatch.setenv("SHELL_TEST_SENTINEL", "owner-only")
    sp.set_turn_actor(sid, level=level, channel="feishu")
    trusted = level in {"owner", "whitelist"}
    try:
        assert guard.sandbox_fail_closed(session_id=sid, source={}) == (not trusted)
        with runtime_files.run_scope(tmp_path, sid, "test"), runtime.execution_scope(**active):
            env = agent_tools._subprocess_env_for_shell()
            assert ("SHELL_TEST_SENTINEL" in env) == trusted
            if trusted:
                launch = guard.prepare_egress_launch(["echo"], env, command="echo", active_context=active)
                assert launch.enforcement_level == "disabled"
                if level == "whitelist":
                    # Explicit global SANDBOX_FAIL_CLOSED=1 still isolates whitelist in full_access.
                    monkeypatch.setenv("SANDBOX_FAIL_CLOSED", "1")
                    assert not guard.shell_has_full_access(PermissionMode.FULL_ACCESS, sid)
                    with pytest.raises(PermissionError, match="fail-closed"):
                        guard.prepare_egress_launch(["echo"], env, command="echo", active_context=active)
            else:
                with pytest.raises(PermissionError, match="fail-closed"):
                    guard.prepare_egress_launch(["echo"], env, command="echo", active_context=active)
                monkeypatch.setenv("SANDBOX_FAIL_CLOSED_REMOTE", "0")
                assert guard.shell_has_full_access(PermissionMode.FULL_ACCESS, sid)
                monkeypatch.setenv("SANDBOX_FAIL_CLOSED", "1")
                assert not guard.shell_has_full_access(PermissionMode.FULL_ACCESS, sid)
    finally:
        sp.clear_turn_actor(sid)


@pytest.mark.parametrize("backend,capabilities,intent,missing", [
    ("linux-landlock", ("filesystem-grants", "network-in-sandbox"), "none", "deny-network"),
    ("linux-network-namespace", ("deny-network",), "read", "filesystem-grants"),
    ("linux-network-namespace", ("deny-network",), "none", "filesystem-grants"),
    ("legacy", ("filesystem-grants", "deny-network"), "read", "network-in-sandbox"),
])
def test_fail_closed_requires_capabilities_for_this_launch(monkeypatch, tmp_path, backend, capabilities, intent, missing):
    from security import egress_guard as guard

    monkeypatch.setenv("SANDBOX_FAIL_CLOSED", "1")
    health = guard.SandboxHealth("partial", backend, True, "", capabilities)
    monkeypatch.setattr(guard, "sandbox_health", lambda: health)
    with pytest.raises(PermissionError, match=missing):
        guard.prepare_egress_launch(["echo", "ok"], {}, command="echo ok",
                                    active_context=_active_ctx(tmp_path, session_id="fc", intent=intent))


def test_helper_rechecks_capabilities_after_health_probe(monkeypatch, tmp_path):
    from security import egress_guard as guard

    helper = _load_posix_helper_module()
    monkeypatch.setenv("EGRESS_HELPER_ENABLED", "1")
    monkeypatch.setenv("SANDBOX_FAIL_CLOSED", "1")
    monkeypatch.setattr(guard, "_helper_path", lambda: "helper")
    health = guard.SandboxHealth("partial", "linux-landlock-netns", True, "", ("deny-network", "filesystem-grants"))
    monkeypatch.setattr(guard, "sandbox_health", lambda: health)
    launch = guard.prepare_egress_launch(["echo", "ok"], {}, command="echo ok",
                                         active_context=_active_ctx(tmp_path, session_id="probe"))
    for key, value in launch.env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(helper.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(helper, "_backend", lambda: ("partial", "linux-landlock", ["filesystem-grants"], ""))
    monkeypatch.setattr(helper.subprocess, "call", lambda *a, **kw: pytest.fail("launched after losing netns"))
    assert helper._launch(list(launch.argv[2:])) == 69


def test_whitelist_uses_approved_directories_only_for_current_tool(monkeypatch, tmp_path):
    import session_authorized_dirs as dirs
    import session_permissions as sp
    from security import egress_guard as guard

    workspace, approved = tmp_path / "workspace", tmp_path / "approved"
    workspace.mkdir()
    approved.mkdir()
    sid = "whitelist-grants"
    ctx = _active_ctx(workspace, session_id=sid)
    monkeypatch.setattr(dirs, "_get_persisted_authorized_dirs", lambda *_: [workspace])
    sp.set_turn_actor(sid, level="whitelist")
    try:
        with dirs.tool_directory_authorization_scope(sid):
            dirs.authorize_dir_for_current_tool(sid, str(approved))
            fs = guard._filesystem_grants(ctx, ["echo"])
            assert fs["strict_read"] is False
            assert str(approved) in fs["write_dirs"]
        assert str(approved) not in guard._filesystem_grants(ctx, ["echo"])["write_dirs"]
    finally:
        sp.clear_turn_actor(sid)


def test_network_in_sandbox_capability_attaches_filesystem_on_network_launches(monkeypatch, tmp_path):
    import session_authorized_dirs
    from security import egress_guard as guard

    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("EGRESS_HELPER_ENABLED", "1")
    monkeypatch.setattr(guard, "_helper_path", lambda: "helper")
    monkeypatch.setattr(
        guard,
        "sandbox_health",
        lambda refresh=False: guard.SandboxHealth(
            "partial",
            "windows-appcontainer",
            True,
            "",
            ("deny-network", "filesystem-grants", "network-in-sandbox", "per-session-sid", "scoped-filesystem"),
        ),
    )
    monkeypatch.setattr(session_authorized_dirs, "_get_persisted_authorized_dirs", lambda *_: [ws])

    launch = guard.prepare_egress_launch(
        ["curl", "https://example.com"],
        {},
        command="curl https://example.com",
        active_context=_active_ctx(ws, session_id="net-fs", intent="read"),
    )
    ticket_b64 = launch.argv[launch.argv.index("--ticket") + 1]
    padded = ticket_b64 + "=" * (-len(ticket_b64) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded))["payload"]
    assert payload["network"] == "allow"
    assert payload["profile_key"] == "s:net-fs"
    assert set(payload["required_capabilities"]) == {"filesystem-grants", "network-in-sandbox", "scoped-filesystem"}
    assert str(ws.resolve()) in payload["filesystem"]["write_dirs"]
    assert str((APP_DIR / "security").resolve()) in payload["filesystem"]["deny_read_dirs"]


def test_private_actor_filesystem_grants_enable_strict_read_and_exclude_owner_dirs(monkeypatch, tmp_path):
    import session_authorized_dirs
    import session_permissions as sp
    from security import egress_guard as guard

    ws = tmp_path / "priv_ws"
    owner_dir = tmp_path / "owner_extra"
    ws.mkdir()
    owner_dir.mkdir()
    monkeypatch.setenv("EGRESS_HELPER_ENABLED", "1")
    monkeypatch.setattr(guard, "_helper_path", lambda: "helper")
    monkeypatch.setattr(
        guard,
        "sandbox_health",
        lambda refresh=False: guard.SandboxHealth(
            "partial",
            "macos-sandbox-profile",
            True,
            "",
            ("deny-network", "filesystem-grants", "network-in-sandbox"),
        ),
    )
    monkeypatch.setattr(session_authorized_dirs, "get_authorized_dirs_for_session", lambda *_: [ws, owner_dir])

    sp.set_turn_actor("priv-fs", level="private", subject="u1", channel="feishu")
    try:
        launch = guard.prepare_egress_launch(
            ["python", "script.py"],
            {},
            command="python script.py",
            active_context=_active_ctx(ws, session_id="priv-fs", intent="none"),
        )
        ticket_b64 = launch.argv[launch.argv.index("--ticket") + 1]
        padded = ticket_b64 + "=" * (-len(ticket_b64) % 4)
        fs = json.loads(base64.urlsafe_b64decode(padded))["payload"]["filesystem"]
        assert fs["strict_read"] is True
        assert str(ws.resolve()) in fs["write_dirs"]
        assert str(owner_dir.resolve()) not in fs["write_dirs"]
    finally:
        sp.clear_turn_actor("priv-fs")


def test_sandbox_protected_paths_includes_macos_sensitive_dirs(monkeypatch, tmp_path):
    from security import egress_guard as guard

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(guard.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(guard.sys, "platform", "darwin")
    protected = guard.sandbox_protected_paths(tmp_path / "sessions")
    for rel in (
        "Library/Keychains",
        "Library/Cookies",
        "Library/Application Support/Google/Chrome",
    ):
        assert str((fake_home / rel).resolve()) in protected
    # Non-sensitive caches such as ms-playwright stay outside protected paths.
    assert str((fake_home / "Library/Caches/ms-playwright").resolve()) not in protected

    monkeypatch.setattr(guard.sys, "platform", "linux")
    linux_protected = guard.sandbox_protected_paths(tmp_path / "sessions")
    assert str((fake_home / "Library/Keychains").resolve()) not in linux_protected


def test_shell_uses_strict_read_disables_bash_login_for_strict_sandbox(monkeypatch, tmp_path):
    import session_permissions as sp
    from security import egress_guard as guard
    from security.models import PERMISSION_PRESETS, PermissionMode

    monkeypatch.setenv("EGRESS_HELPER_ENABLED", "1")
    monkeypatch.setenv("SANDBOX_FAIL_CLOSED", "0")
    monkeypatch.setenv("SANDBOX_FAIL_CLOSED_REMOTE", "1")

    for sid, level, mode, expected in [
        ("sr-owner-full", "owner", PermissionMode.FULL_ACCESS, False),
        ("sr-owner-ask", "owner", PermissionMode.ASK_FOR_APPROVAL, False),
        ("sr-wl-full", "whitelist", PermissionMode.FULL_ACCESS, False),
        ("sr-wl-ask", "whitelist", PermissionMode.ASK_FOR_APPROVAL, False),
        ("sr-priv-full", "private", PermissionMode.FULL_ACCESS, True),
        ("sr-priv-ask", "private", PermissionMode.ASK_FOR_APPROVAL, True),
    ]:
        ctx = _active_ctx(tmp_path, session_id=sid)
        ctx["context"] = PERMISSION_PRESETS[mode]
        sp.set_turn_actor(sid, level=level, channel="sugar-assistant:qq")
        try:
            assert guard.shell_uses_strict_read(ctx) is expected
        finally:
            sp.clear_turn_actor(sid)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS live Seatbelt enforcement")
def test_macos_seatbelt_live_non_login_bash_has_no_profile_eperm_and_enforces_protected_dirs(tmp_path):
    import shutil

    sandbox_exec = shutil.which("sandbox-exec")
    bash_exe = shutil.which("bash")
    if not sandbox_exec or not bash_exe:
        pytest.skip("sandbox-exec or bash unavailable")
    helper = _load_posix_helper_module()
    fake_home = tmp_path / "home"
    protected_chrome = fake_home / "Library" / "Application Support" / "Google" / "Chrome"
    allowed_cache = fake_home / "Library" / "Caches" / "ms-playwright"
    ws = tmp_path / "ws"
    for d in (protected_chrome, allowed_cache, ws):
        d.mkdir(parents=True)
    (fake_home / ".profile").write_text("export SHOULD_NOT_RUN=1\n", encoding="utf-8")
    (protected_chrome / "Cookies").write_text("secret-cookie", encoding="utf-8")
    (allowed_cache / "marker.txt").write_text("playwright-ok", encoding="utf-8")

    # 1. strict_read=True with non-login bash -c produces zero ~/.profile EPERM noise.
    strict_profile = helper._build_macos_seatbelt_profile(
        {
            "network": "deny",
            "filesystem": {
                "write_dirs": [str(ws)],
                "deny_read_dirs": [str(protected_chrome)],
                "strict_read": True,
            },
        },
        home_dir=str(fake_home),
    )
    res_strict = subprocess.run(
        [sandbox_exec, "-p", strict_profile, bash_exe, "-c", "echo clean-ok"],
        cwd=ws,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(fake_home)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res_strict.returncode == 0
    assert res_strict.stdout.strip() == "clean-ok"
    assert "Operation not permitted" not in res_strict.stderr

    # 2. strict_read=False (whitelist in ask_for_approval) can read ms-playwright, still cannot read Chrome Cookies.
    wl_profile = helper._build_macos_seatbelt_profile(
        {
            "network": "deny",
            "filesystem": {
                "write_dirs": [str(ws)],
                "deny_read_dirs": [str(protected_chrome)],
                "strict_read": False,
            },
        },
        home_dir=str(fake_home),
    )
    res_wl = subprocess.run(
        [
            sandbox_exec, "-p", wl_profile, bash_exe, "-c",
            f'cat "{allowed_cache / "marker.txt"}"; echo ""; ! cat "{protected_chrome / "Cookies"}" 2>/dev/null',
        ],
        cwd=ws,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(fake_home)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res_wl.returncode == 0, res_wl.stderr
    assert "playwright-ok" in res_wl.stdout
    assert "secret-cookie" not in res_wl.stdout


# ------------------------------------------------------------------ macOS Seatbelt & Linux Landlock plan tests

def test_macos_seatbelt_profile_enforces_filesystem_for_both_deny_and_allow_network():
    helper = _load_posix_helper_module()
    base_payload = {
        "network": "allow",
        "filesystem": {
            "write_dirs": ["/Users/alice/ws"],
            "scratch_dirs": ["/Users/alice/ws/scratch"],
            "read_dirs": ["/opt/python"],
            "deny_read_dirs": ["/Users/alice/sessions", "/Users/alice/.ssh"],
            "strict_read": True,
        },
    }
    allow_net_profile = helper._build_macos_seatbelt_profile(
        base_payload, home_dir="/Users/alice", resolve_real=False
    )
    assert "(deny file-write*)" in allow_net_profile
    assert '(subpath "/Users/alice/ws")' in allow_net_profile
    assert '(deny file-read* (subpath "/Users/alice"))' in allow_net_profile
    assert '(allow file-read* (subpath "/Users/alice/ws")' in allow_net_profile
    assert "(deny network*)" not in allow_net_profile
    # deny_read_dirs MUST appear after allow rules (last-match-wins in SBPL)
    assert allow_net_profile.rfind('(deny file-read* (subpath "/Users/alice/sessions"') > allow_net_profile.find("(allow file-read*")
    assert allow_net_profile.rfind('(deny file-write* (subpath "/Users/alice/sessions"') > allow_net_profile.find("(allow file-write*")

    deny_net_profile = helper._build_macos_seatbelt_profile(
        {**base_payload, "network": "deny"}, home_dir="/Users/alice", resolve_real=False
    )
    assert "(deny network*)" in deny_net_profile


def test_macos_seatbelt_escapes_quotes_and_rejects_control_chars():
    helper = _load_posix_helper_module()
    profile = helper._build_macos_seatbelt_profile(
        {"network": "deny", "filesystem": {"write_dirs": ['/Users/a/my "ws"']}},
        resolve_real=False,
    )
    assert r'(subpath "/Users/a/my \"ws\"")' in profile
    with pytest.raises(ValueError, match="control character"):
        helper._build_macos_seatbelt_profile(
            {"network": "deny", "filesystem": {"write_dirs": ["/Users/a/bad\n(allow default)"]}},
            resolve_real=False,
        )


def test_linux_landlock_plan_excludes_root_home_and_denied_dirs():
    helper = _load_posix_helper_module()
    plan = helper._build_linux_landlock_plan(
        {
            "filesystem": {
                "write_dirs": ["/home/alice/ws", "/"],
                "scratch_dirs": ["/tmp/scratch"],
                "read_dirs": ["/opt/python", "/home/alice", "/home/alice/.ssh"],
                "deny_read_dirs": ["/home/alice/.ssh", "/home/alice/sessions"],
            }
        },
        home_dir="/home/alice",
        resolve_real=False,
    )
    assert "/home/alice/ws" in plan["write_paths"]
    assert "/tmp/scratch" in plan["write_paths"]
    assert "/dev/null" in plan["write_paths"]
    assert not {"/dev/stdout", "/dev/stderr"}.intersection(plan["write_paths"])
    assert "/" not in plan["write_paths"]
    assert "/opt/python" in plan["read_paths"]
    assert "/usr" in plan["read_paths"]
    assert "/home/alice" not in plan["read_paths"]
    assert "/home/alice/.ssh" not in plan["read_paths"]


def test_landlock_splits_authorized_parents_without_following_links(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    helper = _load_posix_helper_module()
    tree = {"/work": ["sessions", "project", "link"], "/opt/app": ["security", "source"]}
    def scandir(path):
        return nullcontext([SimpleNamespace(path=path + "/" + name, is_symlink=lambda n=name: n == "link")
                            for name in tree[path]])
    fake_os = SimpleNamespace(path=SimpleNamespace(realpath=lambda p: p), scandir=scandir)
    monkeypatch.setattr(helper, "os", fake_os)
    fs = {"write_dirs": ["/work"], "read_dirs": ["/opt/app"],
          "deny_read_dirs": ["/work/sessions", "/opt/app/security"]}
    plan = helper._build_linux_landlock_plan({"filesystem": fs}, home_dir="/home/user")
    assert "/work/project" in plan["write_paths"]
    assert "/opt/app/source" in plan["read_paths"]
    combined = set(plan["write_paths"] + plan["read_paths"])
    assert not combined.intersection({"/work", "/work/link", "/work/sessions", "/opt/app", "/opt/app/security"})


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Landlock integration")
def test_linux_landlock_with_captured_stdio_and_nested_protected_dir(tmp_path):
    helper = _load_posix_helper_module()
    if not helper._linux_landlock_abi():
        pytest.skip("Landlock not available")
    workspace = tmp_path / "work"
    sessions = workspace / "sessions"
    sessions.mkdir(parents=True)
    (workspace / "project").mkdir()
    (sessions / "record").write_text("private")
    fs = {"write_dirs": [str(workspace)], "deny_read_dirs": [str(sessions)]}
    encoded = base64.urlsafe_b64encode(json.dumps(fs).encode()).decode()
    result = subprocess.run(
        [sys.executable, helper.__file__, "_landlock", "--filesystem", encoded, "--", "/bin/sh", "-c",
         "echo ok > project/result && cat project/result && ! cat sessions/record"],
        cwd=workspace, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok\n"
    assert (workspace / "project/result").read_text() == "ok\n"


# ------------------------------------------------------------------ Windows live AppContainer adversarial tests

@pytest.mark.skipif(os.name != "nt", reason="Windows live AppContainer enforcement tests")
def test_windows_appcontainer_blocks_ast_bypass_network_launch_and_cross_session_access(tmp_path, monkeypatch):
    from security import egress_guard as guard
    import session_authorized_dirs

    helper_exe = APP_DIR / "native" / "sugaragent-egress-helper.exe"
    if not helper_exe.is_file():
        pytest.skip("Compiled Windows helper exe unavailable")

    ws_a = tmp_path / "session_a_ws"
    ws_b = tmp_path / "session_b_ws"
    secret_outside = tmp_path / "host_secret"
    for d in (ws_a, ws_b, secret_outside):
        d.mkdir()
    (ws_a / "alice_secret.txt").write_text("alice-only-data", encoding="utf-8")
    (secret_outside / "vault.txt").write_text("host-only-secret", encoding="utf-8")

    sid_a = f"iso-a-{uuid.uuid4().hex[:10]}"
    sid_b = f"iso-b-{uuid.uuid4().hex[:10]}"

    monkeypatch.setenv("SUGAR_AGENT_EGRESS_HELPER", str(helper_exe))
    monkeypatch.setenv("EGRESS_HELPER_ENABLED", "1")
    monkeypatch.setattr(guard, "_HEALTH_CACHE", None)

    def _run_in_sandbox(sid: str, ws: Path, intent: str, py_code: str):
        monkeypatch.setattr(session_authorized_dirs, "get_authorized_dirs_for_session", lambda *_: [ws])
        launch = guard.prepare_egress_launch(
            [sys.executable, "-I", "-c", py_code],
            os.environ,
            command=py_code,
            active_context=_active_ctx(ws, session_id=sid, intent=intent),
        )
        return subprocess.run(
            launch.argv,
            env=launch.env,
            cwd=ws,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    try:
        # 1. Session A (with network=ALLOW!) writes inside ws_a, but CANNOT read obfuscated host secret (bypassing AST).
        vault_ords = [ord(c) for c in str(secret_outside / "vault.txt")]
        code_a = (
            "from pathlib import Path\n"
            "Path('a_ok.txt').write_text('ok')\n"
            f"target = ''.join(chr(n) for n in {vault_ords!r})\n"
            "try:\n"
            "    Path(target).read_text()\n"
            "except PermissionError:\n"
            "    print('obfuscated-outside-denied')\n"
            "else:\n"
            "    raise RuntimeError('network-allowed AppContainer leaked outside file!')\n"
        )
        res_a = _run_in_sandbox(sid_a, ws_a, "read", code_a)
        assert res_a.returncode == 0, res_a.stdout + res_a.stderr
        assert "obfuscated-outside-denied" in res_a.stdout
        assert (ws_a / "a_ok.txt").read_text() == "ok"

        # 2. Session B gets its OWN AppContainer SID and CANNOT read or write Session A's provisioned workspace!
        code_b = (
            "from pathlib import Path\n"
            "Path('b_ok.txt').write_text('ok')\n"
            f"a_file = Path({str(ws_a / 'alice_secret.txt')!r})\n"
            "try:\n"
            "    a_file.read_text()\n"
            "except PermissionError:\n"
            "    print('cross-session-read-denied')\n"
            "else:\n"
            "    raise RuntimeError('Session B read Session A workspace!')\n"
            f"a_pwn = Path({str(ws_a / 'pwn.txt')!r})\n"
            "try:\n"
            "    a_pwn.write_text('pwn')\n"
            "except PermissionError:\n"
            "    print('cross-session-write-denied')\n"
            "else:\n"
            "    raise RuntimeError('Session B wrote to Session A workspace!')\n"
        )
        res_b = _run_in_sandbox(sid_b, ws_b, "none", code_b)
        assert res_b.returncode == 0, res_b.stdout + res_b.stderr
        assert "cross-session-read-denied" in res_b.stdout
        assert "cross-session-write-denied" in res_b.stdout
        assert not (ws_a / "pwn.txt").exists()
    finally:
        # Clean up ephemeral Windows AppContainer profiles so no registry entries leak.
        assert guard.cleanup_session_sandbox_profile(sid_a) is True
        assert guard.cleanup_session_sandbox_profile(sid_b) is True
