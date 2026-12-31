"""Bind a scheduled goal to a child, and admit each occurrence at most once."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from session_permissions import same_subagent_actor, turn_identity

_delivery = ContextVar("scheduled_delegation", default=None)
_BINDINGS = "scheduled_subagent_goals"
_RECEIPTS = "scheduled_subagent_occurrences"


def _digest(*parts):
    data = json.dumps(parts, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


@dataclass(frozen=True)
class Delivery:
    store: object
    parent: str
    run: str
    task: str
    occurrence: str
    authority: str
    actor: tuple


@contextmanager
def scheduled_delivery(store, op, principal, config):
    """Called only by the authorized control worker. Model arguments carry no schedule identity."""
    from session_permissions import get_turn_actor

    p = op["request"]
    task = p["_automation_id"]
    parent = op["session_id"]
    trigger = p["_trigger_key"]
    row = store.get("automations", task)
    if (not row or row.get("deleted") or principal.credential_kind != "automation"
            or not trigger.startswith(task + ":") or not turn_identity(get_turn_actor(parent))):
        raise PermissionError("Missing scheduled delegation authority")
    # A settings revision is not a new daily issue. Manual and external events
    # have distinct trigger identities even if their timestamps are identical.
    key = trigger[len(task) + 1:].partition(":")[2]
    if not key:
        raise ValueError("Missing occurrence key")
    if row["trigger"]["kind"] != "event" and not key.startswith("manual:"):
        key = str(float(p["_scheduled_at"]))
    authority = _digest(principal.id, principal.policy, principal.runtime_ceiling,
                        principal.delegated_policies, principal.source_ancestors, config,
                        row.get("workspace"), row.get("action"), row.get("target"))
    token = _delivery.set(Delivery(store, parent, op["run_id"], task, _digest(task, key),
                                   authority, turn_identity(get_turn_actor(parent))))
    try:
        yield
    finally:
        _delivery.reset(token)


class BindingError(Exception):
    pass


def _profile_signature(profile, profiles):
    choice = next((r for r in profiles if r.get("id") == profile), None)
    if profile and not choice:
        raise BindingError("模型配置已失效")
    return _digest(profile, choice)


def _child_context(meta, profiles):
    return _digest(_profile_signature(meta.get("model_profile_id", ""), profiles),
                   *(meta.get(k) for k in (
                       "executor_model", "executor_llm_type", "subagent_type", "readonly_strict",
                       "work_dir", "subagent_work_dir", "git_worktree_state", "git_worktree_branch",
                       "authorized_dirs", "session_runtime_config", "system_context", "system_context_mode")))


class ScheduledGoal:
    """A single authorized delegation. Writes use the control store's revision checks."""

    def __init__(self, delivery, manager, actor, args, workspace, profiles):
        self.delivery = delivery
        self.manager = manager
        self.actor = actor
        self.profiles = profiles
        self.workspace = str(workspace)
        if turn_identity(actor) != delivery.actor:
            raise BindingError("定时任务执行身份发生变化")
        parent = manager._load_metadata(delivery.parent) or {}
        self.environment = _digest(delivery.authority, delivery.actor, self.workspace,
                                   parent.get("authorized_dirs"), parent.get("model_profile_id"),
                                   parent.get("system_context"), parent.get("session_runtime_config"))
        # Optional explicit sub-goals let one schedule run independent work in parallel.
        # The ordinary single-goal schedule uses its stable ID, never a guessed title.
        name = " ".join(str(args.get("goal") or "").split())
        self.key = _digest(delivery.task, delivery.parent, name)
        self.requested = str(args.get("resume") or "").strip()
        if self.requested and not name:
            cid = manager.validate_subagent_resume(delivery.parent, self.requested)
            meta = manager._load_metadata(cid) if cid else {}
            anchor = (meta or {}).get("subagent_binding") or {}
            if (anchor.get("task") == _digest(delivery.task)
                    and same_subagent_actor(actor, (meta or {}).get("subagent_actor"))):
                self.key = anchor["goal"]
        self.receipt_id = _digest(self.key, delivery.occurrence)
        self.binding = delivery.store.get(_BINDINGS, self.key)
        self.child = (self.binding or {}).get("child") or self.requested
        self.instruction = _digest(args.get("prompt"))
        self.followup = False

    def validate(self, child, *, new=False):
        from session_permissions import get_turn_actor
        from session_control.configuration import _authority_check

        d = self.delivery
        authorize = _authority_check.get()
        if authorize:
            authorize()
        if (not same_subagent_actor(get_turn_actor(d.parent), self.actor)
                or self.manager.validate_subagent_resume(d.parent, child) != child):
            raise BindingError("无法验证父会话和直属子代理")
        meta = self.manager._load_metadata(child) or {}
        if (not same_subagent_actor(meta.get("subagent_actor"), self.actor)
                or ("subagent_run_actor" in meta and not same_subagent_actor(meta["subagent_run_actor"], self.actor))
                or any(meta.get(k) for k in ("deleted", "archived", "best_of_run_id", "forked_from_parent",
                                             "subagent_run_manual", "interrupt_requested"))
                or meta.get("subagent_run_status") in {"interrupted", "orphaned", "unknown"}
                or self.manager.is_interrupt_requested(child)):
            raise BindingError("已绑定的子会话已停止、被手动接管或身份不匹配")
        if (meta.get("work_dir") != self.workspace or not Path(self.workspace).is_dir()
                or (meta.get("subagent_work_dir") and not Path(meta["subagent_work_dir"]).is_dir())):
            raise BindingError("工作目录已变化或不可用")
        context = _child_context(meta, self.profiles)
        if self.binding:
            if (self.binding.get("environment") != self.environment or self.binding.get("context") != context
                    or self.binding["child"] != child or meta.get("subagent_binding") != self.anchor):
                raise BindingError("定时目标的身份、权限、工作环境或模型能力已变化")
        elif meta.get("subagent_binding") or (not new and meta.get("subagent_run_status") == "running"):
            raise BindingError("所选子代理已有其他绑定或仍在运行")
        return context

    @property
    def anchor(self):
        return {"task": _digest(self.delivery.task), "goal": self.key}

    def route(self, running, access_error, *, profile, kind, readonly, isolation):
        if self.child and (self.manager.validate_subagent_resume(self.delivery.parent, self.child) != self.child
                           or access_error(self.delivery.parent, self.child)):
            raise BindingError("无法验证定时子代理的身份与权限")
        if self.binding:
            if self.requested and self.requested != self.child:
                raise BindingError("本目标已绑定其他子代理")
            self.validate(self.child)
            meta = self.manager._load_metadata(self.child)
            if not self.requested and (
                    (meta.get("model_profile_id") or "") != profile or meta.get("subagent_type") != kind
                    or bool(meta.get("readonly_strict")) != readonly
                    or isolation == "shared" and meta.get("git_worktree_managed")
                    or isolation == "worktree" and not meta.get("git_worktree_managed")):
                raise BindingError("本次请求的执行方式与原绑定不匹配")
        elif self.child:
            self.validate(self.child)
        prior = self.delivery.store.get(_RECEIPTS, self.receipt_id)
        if prior:
            if (self.binding and prior.get("child") == self.child
                    and prior.get("parent_run") == self.delivery.run and self.requested
                    and prior.get("instruction") != self.instruction):
                # Explicit corrections within this turn still use normal resume idempotency.
                self.followup = True
            elif self.binding and prior.get("child") == self.child:
                return f"本期已受理，子代理 {self.child}，执行轮次 {prior['run']}。可用 status 查看进度。"
            else:
                raise BindingError("本期已有受理记录，执行状态待核对")
        if self.child and not self.followup and running(self.child):
            raise BindingError("上期任务仍在运行，本期尚未启动")
        return ""

    def claim(self):
        if self.followup:
            return
        from session_control.errors import ControlError
        try:
            self.delivery.store.put(_RECEIPTS, self.receipt_id, {
                "parent_run": self.delivery.run, "instruction": self.instruction,
            }, expected=0)
        except ControlError as exc:
            if exc.code != "revision_conflict":
                raise
            raise BindingError("本期正在受理，重复请求未再次派发") from exc

    def bind(self, child, run):
        if self.followup:
            return
        context = self.validate(child, new=not self.child)
        if self.child:
            # An existing child must first win the manual/stop fence. Losing that
            # race is not a delivery and must not consume this occurrence.
            self.claim()
        if not self.binding:
            self.delivery.store.put(_BINDINGS, self.key, {
                "child": child, "environment": self.environment, "context": context,
            }, expected=0)
            self.manager.patch_subagent_metadata(child, {"subagent_binding": self.anchor})
        self.delivery.store.put(_RECEIPTS, self.receipt_id, {
            "parent_run": self.delivery.run, "instruction": self.instruction, "child": child, "run": run,
        }, expected=1)


def scheduled_goal(parent, run, manager, actor, args, workspace_for, profiles):
    delivery = _delivery.get()
    if not delivery or delivery.parent != parent:
        return None
    if run != delivery.run:
        raise BindingError("定时任务执行轮次不匹配")
    return ScheduledGoal(delivery, manager, actor, args, workspace_for(parent), profiles)
