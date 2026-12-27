"""Exercise the real Git index and installed hooks without touching the developer's checkout."""
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PICKER = "app/templates/static/myagent_path_picker.js"
RESOURCE_CACHE = "app/templates/static/settings/resource_cache.js"
SHELL = "frontend/index.html"
DIST = "app/templates/dist/index.html"
ASSET = "app/templates/dist/assets/main-new.js"
CHECK = (sys.executable, "scripts/check_frontend_commit_policy.py")
INSTALL = (sys.executable, "scripts/install_git_hooks.py")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("Git required for hook tests")
    for key in list(os.environ):
        if key.startswith("GIT_") or key == "SKIP_FRONTEND_CHECK":
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.chdir(tmp_path)

    def run(*cmd, ok=True):
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=15, check=False)
        assert (proc.returncode == 0) == ok, (cmd, proc.stdout, proc.stderr)
        return proc

    run("git", "init", "-q", "--template=")
    Path(".git/hooks").mkdir(exist_ok=True)
    Path("scripts").mkdir()
    for name in ("install_git_hooks.py", "check_frontend_commit_policy.py", "update_frontend_version.py"):
        shutil.copy(ROOT / "scripts" / name, Path("scripts") / name)
    # Keep these tests independent of Node. The build itself is checked separately.
    Path("scripts/check_frontend_dist_sync.py").write_text("print('build checked')\n", encoding="utf-8")
    for name in (SHELL, DIST, PICKER, RESOURCE_CACHE):
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("v5.20000101\n", encoding="utf-8")
    run("git", "add", ".")
    run("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    return run


@pytest.mark.parametrize("source", [PICKER, RESOURCE_CACHE])
def test_shared_source_requires_dist_and_complete_asset_set(repo, source):
    Path(source).write_text("update()\n", encoding="utf-8")
    repo("git", "add", source)
    assert "not staged" in repo(*CHECK, ok=False).stderr
    Path(DIST).write_text("main-new.js\n", encoding="utf-8")
    Path(ASSET).parent.mkdir()
    Path(ASSET).write_text("bundle\n", encoding="utf-8")
    repo("git", "add", "-u")
    assert ASSET in repo(*CHECK, ok=False).stderr
    repo("git", "add", ASSET)
    assert "build checked" in repo(*CHECK).stdout
    Path(ASSET).write_text("another build\n", encoding="utf-8")
    assert ASSET in repo(*CHECK, ok=False).stderr
    repo("git", "add", ASSET)
    Path(source).write_text("secondUpdate()\n", encoding="utf-8")
    assert source in repo(*CHECK, ok=False).stderr


def test_only_dist_is_rejected_and_unrelated_static_files_skip_build(repo):
    Path("app/templates/static/settings.js").write_text("settings()\n", encoding="utf-8")
    repo("git", "add", "app/templates/static")
    assert "build checked" not in repo(*CHECK).stdout
    Path(DIST).write_text("edited\n", encoding="utf-8")
    repo("git", "add", DIST)
    assert "without matching" in repo(*CHECK, ok=False).stderr


@pytest.mark.parametrize("previous_stamp_written", [False, True])
def test_upgrade_obsolete_hooks_and_check_head_with_empty_index(repo, previous_stamp_written):
    hook = Path(".git/hooks/pre-commit")
    hook.write_text(
        "#!/bin/sh\npython scripts/update_frontend_version.py\n"
        "git add frontend/index.html frontend/src/shell-body.html app/templates/dist/index.html 2>/dev/null || true\n"
        "python scripts/check_frontend_commit_policy.py\n", encoding="utf-8",
    )
    if previous_stamp_written:
        repo(sys.executable, "scripts/update_frontend_version.py")
    assert "install_git_hooks.py" in repo(*CHECK, ok=False).stderr
    repo(*INSTALL)
    repo(*INSTALL)
    assert "shell-body.html" not in hook.read_text(encoding="utf-8")
    assert "--pushed" in Path(".git/hooks/pre-push").read_text(encoding="utf-8")
    if not previous_stamp_written:
        assert "build checked" in repo(*CHECK, "--pushed").stdout
    if shutil.which("sh"):
        repo("sh", str(hook))
    else:
        repo(*CHECK, "--pre-commit")
    assert set(repo("git", "diff", "--cached", "--name-only").stdout.splitlines()) == {SHELL, DIST}
    for target in (SHELL, DIST):
        assert repo("git", "show", ":" + target).stdout.strip() == f"v5.{date.today():%Y%m%d}"


def test_hook_upgrade_preserves_custom_hooks_and_unstaged_html(repo):
    custom = Path(".git/hooks/pre-push")
    custom.write_bytes(b"#!/bin/sh\necho custom\n")
    assert "Custom hook preserved" in repo(*INSTALL, ok=False).stderr
    assert custom.read_bytes() == b"#!/bin/sh\necho custom\n"
    assert not Path(".git/hooks/pre-commit").exists()
    Path(SHELL).write_text("draft v5.20000101\n", encoding="utf-8")
    assert "unstaged HTML" in repo(*CHECK, "--pre-commit", ok=False).stderr
    assert repo("git", "diff", "--cached", "--name-only").stdout == ""
    assert Path(SHELL).read_text(encoding="utf-8") == "draft v5.20000101\n"
