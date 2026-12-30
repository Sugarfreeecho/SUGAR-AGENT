"""Local profile tests. No server, Electron launch or live home."""
import os
import json
from pathlib import Path
import pytest

import mac_profile as profile

pytestmark = pytest.mark.skipif(os.name != "posix", reason="desktop POSIX modes")


@pytest.fixture
def roots(tmp_path, monkeypatch):
    user = tmp_path.resolve() / "Library/Application Support/SugarAgent"
    code = tmp_path.resolve() / "SugarAgent.app/Contents/Resources/runtime"
    code.mkdir(parents=True)
    monkeypatch.setattr(profile, "CODE", code)
    profile.initialize(user)
    return user, user / profile.NAME, code


def test_resume_and_missing_generation(roots):
    user, root, _ = roots
    (root / "workspace/user").write_text("saved")
    assert profile.initialize(user)["version"] == 2
    assert (root / "workspace/user").read_text() == "saved"
    (root / "python-site").rename(root / "offline")
    with pytest.raises(OSError):
        profile.initialize(user)
    (root / "python-site").symlink_to(root / "offline")
    with pytest.raises(ValueError):
        profile.initialize(user)


def test_path_mapping_only_for_owned_state(roots):
    user, root, code = roots
    env = root / "app/.env"
    env.write_text(f"WORK_DIR={code}/workspace\nSKILLS_DIR=workspace/skills\nAGENT_HOST_SITE_DIR={code}/.config/python-site\n")
    env.chmod(0o600)
    settings = profile.paths(root, code, [], {})
    assert settings["WORK_DIR"] == str(root / "workspace")
    assert settings["SKILLS_DIR"] == str(root / "workspace/skills")
    assert settings["AGENT_HOST_SITE_DIR"] == str(root / "python-site")
    outside = user / "other"
    outside.mkdir()
    env.write_text(f"LOG_DIR={outside}\n")
    assert profile.paths(root, code, [], {})["LOG_DIR"] == str(outside)
    env.write_text(f"LOG_DIR={code}/python\n")
    with pytest.raises(ValueError):
        profile.paths(root, code, [], {})
    env.write_text(f"LOG_DIR={code.parents[2]}/Contents\n")
    with pytest.raises(ValueError):
        profile.paths(root, code, [], {})


def test_migration_guard_and_legacy_profile(roots):
    user, root, _ = roots
    flag = user / profile.MARKER
    profile.publish(flag, b"v1\n")
    with pytest.raises(ValueError):
        profile.initialize(user)
    profile.publish(flag, profile.VERSION)
    profile.publish(user / ".migration-pending", b'{"phase":"rollback"}')
    with pytest.raises(RuntimeError):
        profile.initialize(user)


def test_user_dir_redirect_blocked(roots):
    user, root, _ = roots
    link = user.parent / "other"
    link.symlink_to(user)
    with pytest.raises(ValueError):
        profile.initialize(link)


def test_session_paths_cannot_expand_a_saved_grant(roots, monkeypatch):
    _, root, code = roots
    monkeypatch.setattr(profile, "PACKAGED", True)
    monkeypatch.setattr(profile, "DATA", root)
    monkeypatch.setattr(profile, "_previous", lambda: [str(code)])
    old = code / "workspace/project"
    assert profile.workspace_reference(old) == root / "workspace/project"
    assert profile.workspace_reference(code / "app") == code / "app"
    assert profile.workspace_reference(code / "workspace-other") == code / "workspace-other"
    assert profile.workspace_reference(root.parent / "external") == root.parent / "external"
    (root / "workspace/project").symlink_to(root / "app")
    with pytest.raises(ValueError, match="redirected"):
        profile.workspace_reference(old)


@pytest.mark.parametrize("work", [".", "..", "python-site", ".config", "app", "plugins"])
def test_workspace_must_not_expose_the_private_profile(roots, work):
    _, root, code = roots
    with pytest.raises(ValueError):
        profile.paths(root, code, [], {"WORK_DIR": work})


def test_direct_replacement_checks_abi_and_keeps_original(roots):
    user, root, code = roots
    data = root / "python-site/keep"
    data.write_text("keep")
    (code / "runtime-manifest.json").write_text('{"pythonLayer":{"abi":"different"}}')
    with pytest.raises(ValueError, match="ABI"):
        profile.initialize(user)
    assert data.read_text() == "keep"


def test_invalid_previous_cannot_redirect_external_directories(roots):
    user, root, code = roots
    profile.prepare(root, previous=[user.parent], runtime=code)
    with pytest.raises(ValueError, match="legacy"):
        profile.initialize(user)


def test_browser_lock_links_retained_outside_active_profile(tmp_path):
    import mac_migrate as migration
    stage = tmp_path / "staged"
    folder = stage / "workspace/TempOutput/user"
    (folder / "Default").mkdir(parents=True)
    (folder / "Local State").write_text("{}")
    (folder / "SingletonCookie").symlink_to("1234")
    (folder / "SingletonSocket").symlink_to("/private/tmp/com.google.Chrome.test/SingletonSocket")
    (folder / "SingletonLock").symlink_to("host-123")
    (folder / "RunningChromeVersion").symlink_to("1.0:1")
    migration.detach_browser_locks(stage)
    migration.safe_tree(stage)
    assert (folder / "Local State").is_file()
    retained = tmp_path / "retained-browser-links" / folder.relative_to(stage)
    assert len([p for p in retained.iterdir() if p.is_symlink()]) == 4
    (folder / "SingletonSocket").symlink_to("/private/tmp/other")
    migration.detach_browser_locks(stage)
    with pytest.raises(ValueError):
        migration.safe_tree(stage)


def test_only_exact_same_bundle_virtual_environment_launcher_allowed(roots):
    import mac_migrate as migration
    user, root, code = roots
    new = user / "candidate"
    for base in (code, new):
        (base / "python/bin").mkdir(parents=True)
        exe = base / "python/bin/python3.10"
        exe.write_text("test")
        exe.chmod(0o700)
        (exe.parent / "python3").symlink_to(exe.name)
    venv = root / "workspace/venv/bin"
    venv.mkdir(parents=True)
    (venv / "python3").symlink_to(code / "python/bin/python3")
    (venv / "python").symlink_to("python3")
    with pytest.raises(ValueError):
        migration.safe_tree(root, legacy=code, candidate=new)
    (venv.parent / "pyvenv.cfg").write_text("home = python")
    migration.safe_tree(root, legacy=code, candidate=new)
    (venv / "python3.10").symlink_to("/usr/bin/python3")
    with pytest.raises(ValueError):
        migration.safe_tree(root, legacy=code, candidate=new)


@pytest.fixture
def moved(roots, monkeypatch):
    user, root, code = roots
    monkeypatch.setattr(profile, "PACKAGED", True)
    monkeypatch.setattr(profile, "DATA", root)
    monkeypatch.setattr(profile, "_previous", lambda: [str(code)])
    (code / "workspace").mkdir()
    return code / "workspace", root / "workspace"


def test_schedule_policy_projection_preserves_source_and_grant_scope(moved):
    from session_control.store import ControlStore
    old, new = map(str, moved)
    policy = {"scope": "workspaces", "workspaces": [old + "/a", "/outside"], "capabilities": ["read"]}
    task = {"workspace": old, "policy": policy, "_principal": {"policy": policy, "delegated_policies": [policy]},
            "action": {"kind": "prompt", "text": old + "/tool.py"}}
    store = ControlStore(Path(new) / "test.sqlite")
    stored = store.put("automations", "task", task)
    current = store.get("automations", "task")
    assert current == store.list("automations")[0]
    assert current["workspace"] == new
    for value in [current["policy"], current["_principal"]["policy"], *current["_principal"]["delegated_policies"]]:
        assert value == {**policy, "workspaces": [new + "/a", "/outside"]}
    assert current["action"] == stored["action"]
    with store.transaction() as conn:
        assert json.loads(conn.execute("SELECT body FROM documents").fetchone()[0]) == stored
    assert profile.saved_workspace(old + "-other") == old + "-other"
    with pytest.raises(ValueError):
        profile.saved_workspace(old + "/../.config")


def test_render_only_current_instruction_paths(moved):
    from session_system_context import assemble_session_system_segments
    old, new = map(str, moved)
    text = f'python "{old}/test.py" {old}/YYYY-MM-DD {old}-suffix https://example.org{old}/abc'
    meta = {"system_context": text}
    value = assemble_session_system_segments([], "", meta)[-1]
    assert value.endswith(f'python "{new}/test.py" "{new}/YYYY-MM-DD" {old}-suffix https://example.org{old}/abc')
    assert meta["system_context"] == text
    assert profile.instruction_paths(value) == value


def test_external_acp_keeps_exact_target_and_binding(moved):
    from acp_bridge.client import AgentTarget
    from acp_bridge.outbound import OutboundStore, fingerprint
    old, new = moved
    store = OutboundStore(new / "catalog.sqlite")
    try:
        target = AgentTarget("peer", "node", (str(old / "acp/cli.js"),))
        first = store.bind("owner", target, str(old), "sid")
        assert store.rows("sessions")[0]["cwd"] == str(new)
        assert profile.saved_workspace(target.args[0]) == str(new / "acp/cli.js")
        row = store.require_binding("owner", target, str(new), "sid")
        assert row["fingerprint"] == fingerprint(target) and row["cwd"] == str(new)
        assert row["binding_id"] == first["binding_id"]
        for who, peer in [("other", target), ("owner", AgentTarget("peer", "different"))]:
            with pytest.raises(ValueError):
                store.require_binding(who, peer, str(new), "sid")
        store.bind("owner", target, str(new), "sid")
        assert len(store.rows("sessions")) == 1
    finally:
        store.close()


def test_index_moves_only_paths_on_verified_copy(roots):
    import sqlite3
    import mac_migrate as migration
    user, root, code = roots
    stage = user / "stage"
    relative = Path("workspace/sessions/s/events.jsonl")
    for base in (stage, code):
        (base / relative).parent.mkdir(parents=True)
        (base / relative).write_text("event\n")
    old = str(code / relative)
    index = stage / "workspace/sessions/.history-search-global.sqlite3"
    db = sqlite3.connect(index)
    with db:
        db.execute("CREATE TABLE files(path TEXT PRIMARY KEY, size INTEGER,mtime INTEGER,ctime INTEGER)")
        db.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY,path TEXT,content TEXT)")
        db.execute("INSERT INTO files VALUES(?,0,0,0)", (old,))
        db.execute("INSERT INTO docs VALUES(17,?,?)", (old, old))
    migration.relocate_search_indexes(stage, code, root)
    migration.relocate_search_indexes(stage, code, root)
    assert db.execute("SELECT * FROM docs").fetchall() == [(17, str(root / relative), old)]
    assert db.execute("SELECT path,ctime FROM files").fetchall() == [(str(root / relative), 0)]
    db.close()


def test_previous_host_needs_pin_receipt_and_unchanged_code(roots, monkeypatch):
    import mac_migrate as migration
    import shutil
    from types import SimpleNamespace
    from plugins import host
    user, root, code = roots
    legacy = user.parent / "Old.app/Contents/Resources/runtime"
    src, dst = legacy / "plugins/local", root / "plugins/local"
    (src / ".myagent-plugin").mkdir(parents=True)
    (code / "plugins").mkdir()
    manifest = {"id": "local", "capabilities": {"trusted_host": {"entry": "host.py"}}}
    (src / ".myagent-plugin/plugin.json").write_text(json.dumps(manifest))
    (src / "host.py").write_text("pass")
    (src / "helper.py").write_text("pass")
    shutil.copytree(src, dst)
    pins = {"local": profile.host_digest(src, readonly=False)}
    release = code / "runtime-manifest.json"
    release.write_text(json.dumps({"previousHostPins": pins}))
    monkeypatch.setattr(profile, "PACKAGED", True)
    monkeypatch.setattr(profile, "USER", user)
    monkeypatch.setattr(profile, "DATA", root)
    monkeypatch.setattr(profile, "_previous", lambda: [str(legacy)])
    monkeypatch.setattr(host, "_BUNDLED_ROOT", code / "plugins")
    plugin = SimpleNamespace(plugin_id="local", source_format="native", root=dst)
    assert not host.is_bundled_trusted_host_plugin(plugin)
    assert migration.freeze_previous_hosts(legacy, root, code) == pins
    assert not host.is_bundled_trusted_host_plugin(plugin)
    migration.store(user / ".migration-completed", {"profileId": profile.identity(root), "previousHostPins": pins})
    assert host.is_bundled_trusted_host_plugin(plugin)
    release.write_text("{}")
    assert not host.is_bundled_trusted_host_plugin(plugin)
    with pytest.raises(ValueError):
        profile.check_compatibility(root, dict(profile.validate(root), previousHostPins=pins), code)
    release.write_text(json.dumps({"previousHostPins": pins}))
    (dst / "helper.py").chmod(0o600)
    assert not host.is_bundled_trusted_host_plugin(plugin)
    (dst / "helper.py").write_text("fail")
    (dst / "helper.py").chmod(0o400)
    assert not host.is_bundled_trusted_host_plugin(plugin)
    for directory in (dst, dst / ".myagent-plugin"):
        directory.chmod(0o700)
    (dst / "alias").symlink_to("host.py")
    with pytest.raises(ValueError):
        profile.host_digest(dst, readonly=False)
