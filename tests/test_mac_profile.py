"""Local profile tests. No server, Electron launch or live home."""
import os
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
