"""Audit a frozen export containing control.sqlite3 and sessions/<id>/.

    python scripts/audit_subagent_identities.py /tmp/export
    python scripts/audit_subagent_identities.py /tmp/export --output /tmp/repaired

The input must be a consistent offline copy (SQLite backup, no WAL). Output
is a new private sibling directory, never an in-place update. No application
imports, model calls, scheduler dispatch, operation rewrites or result replay.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import uuid


OWNER = "sugar:sugar-assistant:owner"
SOURCE = "sugar-assistant"


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def compatible(actor, proof):
    """A missing sender is the only field the evidence may supply."""
    return bool(actor and proof and all(actor.get(k, "") == proof.get(k, "")
                for k in ("level", "channel", "subject", "account"))
                and actor.get("sender", "") in ("", proof["sender"]))


def valid_identity(actor):
    if (actor.get("subject") != OWNER or actor.get("level") not in {"private", "whitelist"}
            or not isinstance(actor.get("account", ""), str)):
        return False
    channel = actor.get("channel", "").removeprefix(SOURCE + ":")
    sender = actor.get("sender")
    return (channel in {"wechat", "qq", "feishu"} and actor["channel"] == SOURCE + ":" + channel
            and isinstance(sender, str) and sender.startswith(channel + ":") and bool(sender.split(":", 1)[1].strip()))


def bridge_actor(request, binding):
    origin = request.get("_principal", {})
    channel, sender = request.get("_channel"), request.get("_sender")
    if (not binding or request.get("_source") != binding or origin.get("id") != OWNER
            or origin.get("credential_kind") != "plugin" or origin.get("admin")
            or request.get("_subject") != OWNER or not isinstance(channel, str)):
        return None
    proof = dict(level=request.get("_level"), channel=SOURCE + ":" + channel, sender=sender,
                 subject=OWNER, account=request.get("_account", ""))
    if not valid_identity(proof) or (origin.get("actor") and not compatible(origin["actor"], proof)):
        return None
    return proof


def evidence(db, sessions):
    # Source, session, run and tool-call IDs form the join. A recent sender,
    # display name, notification or similar prompt is never a source of proof.
    source = db.execute("SELECT body FROM documents WHERE family='host_sources' AND id=?", (SOURCE,)).fetchone()
    live = json.loads(source[0]) if source else {}
    binding = ({"id": SOURCE, "epoch": live["epoch"]} if live.get("enabled") is True
               and type(live.get("epoch")) is int else None)
    runs, starts, calls, mutations = (defaultdict(list) for _ in range(4))
    for row in db.execute("""SELECT id, principal, idem, method, request, session_id, run_id, result
            FROM operations WHERE status='succeeded' AND method IN
            ('session.send','automation.create','automation.update')"""):
        op = dict(row)
        req = op["request"] = json.loads(op["request"])
        sid, rid = op["session_id"], op["run_id"]
        if op["method"] == "session.send":
            if sid and rid:
                runs[sid, rid].append(op)
        elif op["principal"] == OWNER:
            created = op["method"] == "automation.create"
            task = str(uuid.uuid5(uuid.UUID(op["id"]), "automations")) if created else req.get("id")
            mutations[task].append(op)
    for path in sessions.glob("*/events.jsonl"):
        sid = path.parent.name
        with path.open(encoding="utf-8") as events:
            for line in events:
                event = json.loads(line)
                payload = event.get("payload", {})
                rid = event.get("run_id") or payload.get("run_id")
                if (event.get("session_id") != sid or not rid or payload.get("run_id", rid) != rid
                        or payload.get("_subagent_forward")):
                    continue
                if event["type"] == "ui_event" and payload.get("type") == "subagent_start":
                    starts[sid, payload.get("agent_id")].append((rid, payload.get("resumed")))
                if (event["type"] in {"tool_started", "tool_finished"}
                        and payload.get("tool") == "manage_scheduled_task" and payload.get("tool_call_id")):
                    key = "model-schedule:" + digest(json.dumps([sid, rid, payload["tool_call_id"]]))
                    calls[key].append((sid, rid))

    def request_for(sid, rid):
        matches = runs[sid, rid]
        if len(matches) == 1 and matches[0]["principal"] == OWNER:
            request = matches[0]["request"]
            if request.get("session_id") == sid:
                return request
        return {}

    def schedule_proof(row):
        target = row.get("target", {})
        sid = target.get("session_id")
        changes = mutations[row["id"]]
        created = [op for op in changes if op["method"] == "automation.create"]
        if (not binding or not sid or target.get("mode") != "existing" or len(created) != 1
                or row.get("deleted") or row.get("owner") != OWNER):
            return None
        create = created[0]
        if (create["request"].get("target") != target or not create["idem"].startswith("model-schedule:")
                or json.loads(create["result"] or "{}").get("id") != row["id"]):
            return None
        proofs = []
        for op in changes:
            if op["request"].get("target", target) != target:
                return None
            linked = set(calls[op["idem"]])
            if linked:
                if len(linked) != 1:
                    return None
                parent, rid = linked.pop()
                proof = bridge_actor(request_for(parent, rid), binding)
                if parent != sid or not proof:
                    return None
                proofs.append(proof)
            else:
                # An explicit key cannot be joined to a tool call. Only a
                # complete, source-bound admission can prove the creator.
                principal = op["request"]["_principal"]
                actor = principal.get("actor") or {}
                if not valid_identity(actor) or principal.get("source_ancestors") != [binding]:
                    return None
                proofs.append(actor)
        proof = proofs[0]
        if not all(compatible(p, proof) for p in proofs) or proof.get("subject") != OWNER:
            return None
        for record in [row, *(op["request"] for op in changes)]:
            origin = record.get("_principal") or {}
            if (origin.get("id") != OWNER or origin.get("admin") or origin.get("credential_kind") != "host"
                    or origin.get("parent_id") != OWNER or origin.get("source_ancestors", []) not in ([], [binding])
                    or not compatible(origin.get("actor"), proof)):
                return None
        return proof

    verified = {}

    def child_proof(sid, child, meta):
        history = starts[sid, child]
        if not history or history[0][1] is not False or any(flag is not True for _, flag in history[1:]):
            return None
        # A manual child turn does not emit a durable parent start. Check
        # both logs, including the last run, before attributing any history.
        log = sessions / sid / "subagents" / child / "events.jsonl"
        if not log.is_file() or meta.get("subagent_run_manual"):
            return None
        child_runs = []
        with log.open(encoding="utf-8") as events:
            for line in events:
                event = json.loads(line)
                if event["type"] == "run_started":
                    if event.get("session_id") != child or event.get("payload", {}).get("mode") != "subagent":
                        return None
                    child_runs.append(event.get("run_id"))
        if (len(child_runs) != len(history) or not all(child_runs)
                or child_runs[-1] != meta.get("subagent_run_id")):
            return None
        proof = None
        for rid, _ in history:
            request = request_for(sid, rid)
            task = request.get("_automation_id")
            if task:
                trigger = request.get("_trigger_key", "")
                actor = request.get("_principal", {})
                candidate = verified.get((sid, task))
                if (not candidate or not trigger.startswith(task + ":")
                        or runs[sid, rid][0]["idem"] != "auto:" + digest(trigger)
                        or actor.get("credential_kind") != "automation" or actor.get("id") != OWNER
                        or actor.get("source_ancestors", []) not in ([], [binding])
                        or not compatible(actor.get("actor"), candidate)):
                    return None
            else:
                candidate = bridge_actor(request, binding)
            if not candidate or (proof and not compatible(candidate, proof)):
                return None
            proof = candidate
        return proof

    return binding, schedule_proof, verified, child_proof


def inspect(db, sessions, apply):
    binding, schedule_proof, verified, child_proof = evidence(db, sessions)
    counts, findings = Counter(), []

    def record(kind, identifier):
        counts[kind] += 1
        findings.append({"kind": kind, "ref": digest(identifier)[:12]})

    for item in db.execute("SELECT id,revision,body FROM documents WHERE family='automations'"):
        row = json.loads(item["body"])
        if row.get("owner") != OWNER or row.get("deleted"):
            continue
        if row.get("id") != item["id"] or row.get("revision") != item["revision"]:
            raise ValueError("inconsistent document revision")
        proof = schedule_proof(row)
        if not proof:
            record("schedule_unverified", row["id"])
            continue
        verified[row["target"]["session_id"], row["id"]] = proof
        origin = row["_principal"]
        if not origin["actor"].get("sender") or not origin.get("source_ancestors"):
            record("schedule_repairable", row["id"])
            if apply:
                origin["actor"]["sender"] = proof["sender"]
                origin["source_ancestors"] = [binding]
                # Keep the original revision and therefore its trigger keys.
                db.execute("UPDATE documents SET body=? WHERE family='automations' AND id=? AND revision=?",
                           (json.dumps(row, ensure_ascii=False), row["id"], item["revision"]))
    for folder in sessions.glob("*/subagents"):
        sid = folder.parent.name
        index = folder / "tasks.json"
        rows, changed = read(index, []), False
        pending = read(folder / "pending_results.json", [])
        for row in pending:
            actor = row.get("actor") or {}
            if not actor or (actor.get("subject") == OWNER and not actor.get("sender")):
                record("notification_unverified", str(row.get("result_id") or sid))
        for path in folder.glob("*/metadata.json"):
            meta = read(path, {})
            child = path.parent.name
            matches = [r for r in rows if (r.get("task_id") or r.get("agent_id")) == child]
            creator = meta.get("subagent_actor") or {}
            if creator.get("subject") != OWNER and not any(
                    (r.get("subagent_actor") or {}).get("subject") == OWNER for r in matches):
                continue
            proof = child_proof(sid, child, meta)
            records = [meta, *matches]
            if (not proof or len(matches) != 1 or not meta.get("is_subagent") or meta.get("archived")
                    or matches[0].get("run_id") != meta.get("subagent_run_id")
                    or any(r.get("parent_session_id") != sid or r.get("agent_id", child) != child
                           or not compatible(r.get("subagent_actor"), proof)
                           or ("subagent_run_actor" in r and not compatible(r["subagent_run_actor"], proof))
                           for r in records)
                    or any(r.get("agent_id") == child and r.get("actor")
                           and not compatible(r["actor"], proof) for r in pending)):
                record("child_unverified", child)
                continue
            missing = [r[k] for r in records for k in ("subagent_actor", "subagent_run_actor")
                       if k in r and not r[k].get("sender")]
            if missing:
                record("child_repairable", child)
                if apply:
                    for actor in missing:
                        actor["sender"] = proof["sender"]
                    write(path, meta)
                    changed = True
        if changed:
            write(index, rows)
    return {"mode": "copy" if apply else "dry-run", "counts": dict(counts), "findings": findings}


def audit(snapshot, output=None):
    root = Path(snapshot).resolve(strict=True)
    database = root / "control.sqlite3"
    if (not database.is_file() or not (root / "sessions").is_dir()
            or any(root.glob("control.sqlite3-*")) or any(p.is_symlink() for p in root.rglob("*"))):
        raise ValueError("expected a closed standalone export without links, WAL or journal")
    apply = output is not None
    if apply:
        destination = Path(output).absolute()
        if destination.parent.resolve() != root.parent or destination.is_symlink() or destination.exists():
            raise ValueError("output must be a new sibling of the export")
        destination.mkdir(mode=0o700)
        shutil.copy2(database, destination / database.name)
        shutil.copytree(root / "sessions", destination / "sessions")
        root, database = destination, destination / database.name
    connection = sqlite3.connect(database.as_uri() + ("?mode=rw" if apply else "?mode=ro&immutable=1"), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            return inspect(connection, root / "sessions", apply)
    finally:
        connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    try:
        print(json.dumps(audit(options.snapshot, options.output), sort_keys=True))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        parser.error("invalid or inconsistent offline export, discard any incomplete output")
