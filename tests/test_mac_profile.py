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
