import asyncio
import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_tool_workspace_override_is_context_local(tmp_path):
    import agent_tools

    root = tmp_path / "isolated"
    root.mkdir()
    with agent_tools.tool_work_dir_override(root):
        assert agent_tools.safe_work_path("a.txt") == (root / "a.txt").resolve()
        assert agent_tools.resolve_unrestricted_path("/") == root.resolve()
    assert agent_tools.active_tool_work_dir() == agent_tools.WORK_DIR.resolve()


def test_task_steer_reuses_durable_session_inbox(monkeypatch, tmp_path):
    import agent_harness
    import agent_loop
    import agent_subagent

    manager = agent_harness.SessionManager(tmp_path, tmp_path / "sessions.json")
    monkeypatch.setattr(agent_subagent, "session_manager", manager)
    monkeypatch.setattr(agent_loop, "session_manager", manager)
    registry = agent_subagent.SubagentTaskRegistry()
    monkeypatch.setattr(agent_subagent, "subagent_registry", registry)
    parent = manager.get_or_create_session()[0]
    child = manager.create_subagent_session(parent, "test", "generalPurpose", 1)
    assert asyncio.run(registry.reserve(child, "run-1", parent_session_id=parent))
    monkeypatch.setattr(agent_loop, "abort_session_steer_run", lambda *args, **kwargs: True)

    result = asyncio.run(
        agent_subagent._run_single_subagent(
            tool_args={
                "action": "steer",
                "resume": child,
                "prompt": "Use the narrower implementation.",
                "steer_mode": "interrupt",
            },
            parent_session_id=parent,
        )
    )
    item, = agent_loop.list_session_steers(child)["items"]
    assert item["id"] in result and item["content"] == "Use the narrower implementation."
    assert item["target_run_id"] == "run-1" and agent_loop._has_session_steers(child, modes={"interrupt"})
    assert "interrupted_current_step=True" in result
    asyncio.run(registry.unregister(child, "run-1"))
    assert agent_loop.get_session_steer(child, item["id"])["item"]["state"] == "cancelled"


def test_reconcile_marks_persisted_running_task_orphaned(tmp_path, monkeypatch):
    import agent_subagent

    parent_dir = tmp_path / "parent"
    task_dir = parent_dir / "subagents"
    child_dir = task_dir / "child"
    child_dir.mkdir(parents=True)
    (task_dir / "tasks.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "child",
                    "agent_id": "child",
                    "parent_session_id": "parent",
                    "run_id": "old-run",
                    "status": "running",
                }
            ]
        ),
        encoding="utf-8",
    )

    patches = []
    task_patches = []

    class _SessionManager:
        sessions_dir = tmp_path

        def _load_metadata(self, child_id):
            return {
                "is_subagent": True,
                "parent_session_id": "parent",
                "subagent_run_instance_id": "old-process",
            }

        def patch_subagent_metadata(self, child_id, patch):
            patches.append((child_id, dict(patch)))

        def upsert_subagent_task(self, parent_id, child_id, patch):
            task_patches.append((parent_id, child_id, dict(patch)))

    monkeypatch.setattr(agent_subagent, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_subagent.subagent_registry, "is_running", lambda child: False)
    result = agent_subagent.reconcile_orphaned_subagent_runs()

    assert result["reconciled"] == ["child"]
    assert any(patch.get("subagent_run_status") == "orphaned" for _, patch in patches)
    assert task_patches[0][2]["status"] == "orphaned"


def test_managed_worktree_can_diff_and_merge_cleanly(tmp_path, monkeypatch):
    import agent_subagent

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args, cwd=repo):
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )

    git("init")
    git("config", "user.email", "tests@example.invalid")
    git("config", "user.name", "SugarAgent Tests")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    git("add", "base.txt")
    git("commit", "-m", "base")

    monkeypatch.setattr(agent_subagent, "WORK_DIR", repo)
    created = agent_subagent._create_managed_worktree("child")
    assert created is not None
    worktree_root, work_dir, branch, base_commit = created
    assert worktree_root.parent.parent.name == ".myagent-worktrees"
    (work_dir / "child.txt").write_text("from child\n", encoding="utf-8")

    metadata = {
        "git_worktree_path": str(worktree_root),
        "subagent_work_dir": str(work_dir),
        "git_worktree_branch": branch,
        "git_worktree_base_commit": base_commit,
        "git_worktree_main_root": str(repo),
        "git_worktree_state": "active",
        "git_worktree_managed": True,
    }

    class _SessionManager:
        sessions_dir = tmp_path / "sessions"

        def validate_subagent_resume(self, parent, child):
            return child if parent == "parent" else None

        def _load_metadata(self, child):
            return dict(metadata)

        def patch_subagent_metadata(self, child, patch):
            metadata.update(patch)

    monkeypatch.setattr(agent_subagent, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_subagent.subagent_registry, "is_running", lambda child: False)

    diff = agent_subagent.manage_subagent_worktree("parent", "child", "diff")
    assert "child.txt" in diff
    merged = agent_subagent.manage_subagent_worktree("parent", "child", "merge")
    assert "Merged subagent child" in merged
    assert (repo / "child.txt").read_text(encoding="utf-8") == "from child\n"
    assert metadata["git_worktree_state"] == "merged"
    assert not worktree_root.exists()


def test_managed_worktree_can_start_from_dirty_main_checkout(tmp_path, monkeypatch):
    import agent_subagent

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )

    git("init")
    git("config", "user.email", "tests@example.invalid")
    git("config", "user.name", "SugarAgent Tests")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    git("add", "base.txt")
    git("commit", "-m", "base")
    (repo / "base.txt").write_text("dirty user change\n", encoding="utf-8")

    monkeypatch.setattr(agent_subagent, "WORK_DIR", repo)
    created = agent_subagent._create_managed_worktree("dirty-child")

    assert created is not None
    worktree_root, work_dir, _branch, base_commit = created
    assert worktree_root.is_dir()
    assert work_dir.is_dir()
    assert base_commit == git("rev-parse", "HEAD").stdout.strip()
    assert (repo / "base.txt").read_text(encoding="utf-8") == "dirty user change\n"


def test_orphan_reconciliation_checks_background_child_process_identity(tmp_path, monkeypatch):
    import agent_subagent
    import run_ownership
    task = tmp_path / "parent" / "subagents" / "tasks.json"
    task.parent.mkdir(parents=True)
    task.write_text(json.dumps([{"status":"running", "agent_id":"child", "parent_session_id":"parent"}]))
    class Manager:
        sessions_dir = tmp_path
        def _load_metadata(self, sid):
            return {"subagent_run_instance_id":"foreign", "subagent_run_owner_pid":4567,
                    "subagent_run_owner_started_at":100.0}
        def _resolve_session_path(self, sid): return tmp_path / sid
        def patch_subagent_metadata(self, *a, **k): pass
        def upsert_subagent_task(self, *a, **k): pass
    monkeypatch.setattr(agent_subagent, "session_manager", Manager())
    monkeypatch.setattr(agent_subagent.subagent_registry, "is_running", lambda _: False)
    for status, started, orphan in [("live",100.0,False),("unknown",None,False),("dead",None,True),("live",200.0,True)]:
        monkeypatch.setattr(run_ownership,"_process_start_time",lambda _, s=status, t=started:(s,t))
        result=agent_subagent.reconcile_orphaned_subagent_runs()
        assert result["reconciled"] == (["child"] if orphan else [])
