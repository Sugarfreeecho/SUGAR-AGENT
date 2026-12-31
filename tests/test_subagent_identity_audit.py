"""Frozen control/Runtime V2 exports. No application data or running service."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from scripts import audit_subagent_identities as audit
from session_control.store import ControlStore


@pytest.fixture
def export(tmp_path):
    root = tmp_path / "export"
    store = ControlStore(root / "control.sqlite3")
    sid, child = str(uuid.uuid4()), str(uuid.uuid4())
    parent = root / "sessions" / sid
    directory = parent / "subagents" / child
    directory.mkdir(parents=True)
    owner = audit.OWNER
    sender = "wechat:synthetic-member"
    actor = {"subject": owner, "level": "whitelist", "channel": "sugar-assistant:wechat"}
    bound = {**actor, "sender": sender}
    source = {"id": audit.SOURCE, "epoch": 7}
    store.put("host_sources", audit.SOURCE, {"enabled": True, "epoch": 7})

    def execute(method, key, request):
        op, _ = store.admit(owner, key, method, request)
        store.update_operation(op["id"], status="succeeded", delivery="committed")
        return op

    user = execute("session.send", "user", {
        "_principal": {"id": owner, "credential_kind": "plugin"}, "_source": source,
        "_sender": sender, "_level": actor["level"], "_subject": owner,
        "_channel": "wechat", "session_id": sid,
    })
    key = "model-schedule:" + audit.digest(json.dumps([sid, user["run_id"], "tool-call"]))
    target = {"mode": "existing", "session_id": sid}
    origin = {"id": owner, "parent_id": owner, "actor": actor, "credential_kind": "host"}
    created = execute("automation.create", key, {"target": target, "_principal": origin})["id"]
    task = str(uuid.uuid5(uuid.UUID(created), "automations"))
    store.update_operation(created, result={"id": task})
    store.put("automations", task, {"owner": owner, "_principal": origin, "target": target})
    trigger = task + ":1:daily"
    daily = execute("session.send", "auto:" + audit.digest(trigger), {
        "session_id": sid, "_trigger_key": trigger, "_automation_id": task,
        "_principal": {**origin, "credential_kind": "automation"},
    })
    events = [
        {"session_id": sid, "type": "tool_finished", "run_id": user["run_id"],
         "payload": {"tool": "manage_scheduled_task", "tool_call_id": "tool-call"}},
        {"session_id": sid, "type": "ui_event", "run_id": daily["run_id"],
         "payload": {"type": "subagent_start", "agent_id": child, "resumed": False}},
    ]
    (parent / "events.jsonl").write_text("".join(json.dumps(row) + "\n" for row in events))
    meta = {"is_subagent": True, "parent_session_id": sid, "subagent_actor": actor, "subagent_run_id": "child-run"}
    (directory / "events.jsonl").write_text(json.dumps({
        "type": "run_started", "session_id": child, "run_id": "child-run", "payload": {"mode": "subagent"},
    }) + "\n")
    audit.write(directory / "metadata.json", meta)
    audit.write(directory.parent / "tasks.json", [{**meta, "agent_id": child, "task_id": child, "run_id": "child-run"}])
    audit.write(directory.parent / "pending_results.json", [
        {"agent_id": child, "actor": actor, "result": "sensitive", "result_id": "historical"}])
    return root, store, task, directory, bound


def fingerprint(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def test_default_cli_is_read_only_and_copy_is_idempotent(export, tmp_path):
    root, store, task, directory, bound = export
    before = fingerprint(root)
    cli = [sys.executable, str(Path(audit.__file__)), str(root)]
    report = subprocess.check_output(cli, text=True)
    assert "sensitive" not in report and bound["sender"] not in report and task not in report
    assert json.loads(report)["counts"] == {
        "schedule_repairable": 1, "child_repairable": 1, "notification_unverified": 1}
    assert audit.audit(root) == json.loads(report)
    out = tmp_path / "fixed"
    applied = json.loads(subprocess.check_output([*cli, "--output", str(out)], text=True))
    assert applied["counts"] == json.loads(report)["counts"]
    assert fingerprint(root) == before
    repaired = out / directory.relative_to(root)
    assert audit.read(repaired / "metadata.json", {})["subagent_actor"] == bound
    assert audit.read(repaired.parent / "tasks.json", [])[0]["subagent_actor"] == bound
    assert audit.audit(out)["counts"] == {"notification_unverified": 1}
    for name in ("pending_results.json", "../events.jsonl"):
        assert (repaired.parent / name).read_bytes() == (directory.parent / name).read_bytes()
    db = ControlStore(out / "control.sqlite3")
    row = db.get("automations", task)
    assert row["revision"] == 1 and row["_principal"]["actor"] == bound
    assert row["_principal"]["source_ancestors"] == [{"id": audit.SOURCE, "epoch": 7}]
    assert db.operations() == store.operations()
    with pytest.raises(ValueError):
        audit.audit(root, out)


@pytest.mark.parametrize("conflict", ["sender", "epoch", "run", "account", "duplicate", "tool", "manual"])
def test_conflicting_evidence_stays_unresolved(export, tmp_path, conflict):
    root, store, task, directory, bound = export
    if conflict == "epoch":
        store.put("host_sources", audit.SOURCE, {"enabled": True, "epoch": 8})
    elif conflict == "manual":
        path = directory / "events.jsonl"
        path.write_text(path.read_text().replace("subagent", "chat"))
    elif conflict == "tool":
        path = directory.parent.parent / "events.jsonl"
        path.write_text(path.read_text().replace("tool-call", "other-call"))
    elif conflict == "run":
        with store.transaction() as db:
            db.execute("UPDATE operations SET run_id='different' WHERE idem LIKE 'auto:%'")
    else:
        path = directory.parent / "tasks.json"
        rows = audit.read(path, [])
        if conflict == "duplicate":
            rows *= 2
        else:
            rows[0]["subagent_actor"][conflict] = "other"
        audit.write(path, rows)
    output = tmp_path / "repaired"
    result = audit.audit(root, output)
    assert result["counts"]["child_unverified"] == 1
    assert fingerprint(output / "sessions") == fingerprint(root / "sessions")
    if conflict in {"epoch", "tool"}:
        assert result["counts"]["schedule_unverified"] == 1
        assert "sender" not in ControlStore(output / store.path.name).get("automations", task)["_principal"]["actor"]
