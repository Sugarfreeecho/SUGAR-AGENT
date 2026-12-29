"""Bridge the existing authorized shell preparation to owned process jobs."""
from __future__ import annotations

import asyncio
import inspect
import time

class _LimitUnset:
    """Sentinel: caller did not pass memory_limit_mb (resolve from env)."""

    def __repr__(self) -> str:
        return "<unset>"


_LIMIT_UNSET = _LimitUnset()


def jobs_enabled():
    from plugins.host import bundled_host_plugin_enabled
    return bundled_host_plugin_enabled("execution-tools")


async def execute_prepared(prepared, cwd, spawn_kw, command, timeout, background,
                           cleanup_paths, active, sink=None, interrupt_check=None,
                           memory_limit_mb=_LIMIT_UNSET):
    from .jobs import execution_service, JobLimitReached
    from agent_tools import (_decode_cli_subprocess_bytes, _truncate_output,
        _summarize_shell_stream_if_binary_like, _run_cli_stderr_hints,
        _run_shell_memory_limit_hint, _resolve_shell_job_memory_mb,
        redact_sensitive_tool_text, _RunShellProgressPublisher, _run_shell_stream_max_chars,
        _run_shell_state_sink)

    service = execution_service()
    import runtime_files
    from agent_tools import WORK_DIR
    scratch_lease = runtime_files.current_run(WORK_DIR).hold()
    owner = str(active["session_id"])
    resolved_limit_mb = (
        _resolve_shell_job_memory_mb()
        if memory_limit_mb is _LIMIT_UNSET
        else _resolve_shell_job_memory_mb(memory_limit_mb)
    )
    spec = {"argv": list(prepared.argv), "env": dict(prepared.env), "cwd": str(cwd),
            "spawn_kw": spawn_kw, "label": command,
            "permission_mode": str(active["context"].mode),
            "memory_limit_mb": resolved_limit_mb,
            "cleanup_paths": [str(p) for p in cleanup_paths], "scratch_lease": scratch_lease}
    # The service owns temporary scripts until the process actually settles.
    try:
        identifier = await service.call(service.spawn_process, owner, spec, visible=background)
    except JobLimitReached:
        await asyncio.to_thread(scratch_lease.release)
        if background:
            raise
        # DSH falls back to ordinary bounded foreground execution when its
        # jobs registry cannot admit another operation. Nothing was spawned.
        return None
    except BaseException:
        await asyncio.to_thread(scratch_lease.release)
        raise
    cleanup_paths.clear()
    began = time.monotonic()
    async def report(status, result, snapshot, decoded=None):
        sink = _run_shell_state_sink.get()
        if sink is None:
            return
        payload = {"status": status, "result": result, "executed": True,
            "process_state": "stopped" if snapshot["done"] else "running",
            "exit_code": snapshot["job"]["exit_code"], "job_id": identifier,
            "duration_ms": int((time.monotonic() - began) * 1000),
            **{name: redact_sensitive_tool_text(
                decoded[name] if decoded is not None else _decode_cli_subprocess_bytes(snapshot[name]))
               for name in ("stdout", "stderr")}}
        outcome = sink(payload)
        if inspect.isawaitable(outcome):
            await outcome
    deadline = time.monotonic() + timeout
    publisher = _RunShellProgressPublisher(sink, max_chars=_run_shell_stream_max_chars())
    emitted = {"stdout": b"", "stderr": b""}
    emitted_text = {"stdout": "", "stderr": ""}
    try:
        snapshot = await service.call(service.foreground_snapshot, identifier)
        if background:
            text = f"started background job {identifier}\nCollect with job_output(job_id=\"{identifier}\")."
            await report("running" if not snapshot["done"] else snapshot["job"]["status"], text, snapshot)
            return text
        await report("running", "", snapshot)
        while True:
            progress = bool(sink) and publisher.wants_progress
            snapshot = await service.call(service.foreground_snapshot, identifier, poll_only=not progress)
            if snapshot["visible"]:
                # A steer promoted this process. Only the service monitor owns
                # its remaining lifetime, output and completion notification.
                return f'started background job {identifier}\nCollect with job_output(job_id="{identifier}").'
            if progress:
                for name in emitted:
                    raw = snapshot[name]
                    previous = emitted[name]
                    delta = raw[len(previous):] if raw.startswith(previous) else raw
                    if delta:
                        prev_text = emitted_text[name]
                        # 优先解码“整段累计字节”再取新增文本差：避免按任意字节切片解码把多字节字符劈开；
                        # 超过 1MB 的巨量输出退回按片解码，控制每轮快照的解码开销。
                        full_text = (
                            _decode_cli_subprocess_bytes(raw) if len(raw) <= 1048576 else None
                        )
                        if full_text is not None and full_text.startswith(prev_text):
                            piece = full_text[len(prev_text):]
                            emitted_text[name] = full_text
                        else:
                            piece = _decode_cli_subprocess_bytes(delta)
                            emitted_text[name] = prev_text + piece
                        if piece:
                            await publisher.push(name, piece)
                    emitted[name] = raw
            if snapshot["done"]:
                break
            if interrupt_check and interrupt_check():
                raise asyncio.CancelledError()
            if time.monotonic() >= deadline:
                from session_control.integration import shell_background_allowed
                if not shell_background_allowed():
                    await service.call(service.kill_foreground, owner, identifier, "background execution forbidden by task configuration")
                    snapshot = await service.call(service.foreground_snapshot, identifier)
                    text = "Error: Command timed out; background execution is disabled for this task."
                    await report("failed", text, snapshot)
                    return text
                snapshot = await service.call(service.foreground_snapshot, identifier, promote=True)
                text = f"Command still running; promoted to background job {identifier}\nCollect with job_output(job_id=\"{identifier}\")."
                await report("running" if not snapshot["done"] else snapshot["job"]["status"], text, snapshot)
                return text
            await asyncio.sleep(.1)
    except BaseException as exc:
        if background:
            await service.call(service.kill, owner, identifier, "background launch interrupted")
        elif await service.call(service.kill_foreground, owner, identifier,
                                "foreground call interrupted", publish=True) is None:
            # Already transferred. The old caller may no longer cancel or
            # report this job, even if it exits before its next poll.
            raise
        snapshot = await service.call(service.foreground_snapshot, identifier)
        await report("interrupted" if isinstance(exc, asyncio.CancelledError) else "failed",
            redact_sensitive_tool_text(_decode_cli_subprocess_bytes(snapshot["stdout"]) +
                _decode_cli_subprocess_bytes(snapshot["stderr"])), snapshot)
        raise
    finally:
        await publisher.close()
    # Decode the terminal snapshot once. The state sink needs the original
    # decoded streams, not the binary preview used for the model.
    decoded = {name: _decode_cli_subprocess_bytes(snapshot[name]) for name in ("stdout", "stderr")}
    parts = []
    for name in ("stdout", "stderr"):
        raw = snapshot[name]
        text = _truncate_output(_summarize_shell_stream_if_binary_like(
            decoded[name], raw, name))
        if text.strip():
            if snapshot["truncated"][name]:
                text = "[output truncated; earlier bytes unavailable]\n" + text
            parts.append(("STDERR:\n" if name == "stderr" else "") + text)
    job = snapshot["job"]
    if job["status"] == "failed":
        parts.append("Error executing command: " + job["detail"])
    parts.append(f"Exit code: {job['exit_code']}")
    hint = _run_cli_stderr_hints(command, decoded["stderr"], job["exit_code"] or 0)
    if hint:
        parts.append(hint)
    memory_hint = _run_shell_memory_limit_hint(
        decoded["stdout"] + "\n" + decoded["stderr"], job["exit_code"], resolved_limit_mb,
    ) if job["exit_code"] and resolved_limit_mb else ""
    if memory_hint:
        parts.append(memory_hint)
    result = redact_sensitive_tool_text("\n".join(parts))
    await report("completed" if job["exit_code"] == 0 else "failed", result, snapshot, decoded)
    await service.call(service.release_foreground, identifier)
    return result
