import asyncio
from types import SimpleNamespace

import pytest

import agent_tools as tools
from execution_services import jobs, shell


@pytest.mark.parametrize("limit", [None, 3, 20000])
def test_pipe_keeps_exact_bytes_and_streams_only_to_limit(limit, monkeypatch):
    raw = b"x" * 4095 + "🙂汉字".encode() + b"!" * 8200

    async def scenario():
        events = []
        pipe = asyncio.StreamReader()
        pipe.feed_data(raw)
        pipe.feed_eof()
        publisher = tools._RunShellProgressPublisher(
            (lambda name, text: events.append(text)) if limit else None, max_chars=limit or 1)
        if limit is None:
            monkeypatch.setattr(tools.codecs, "getincrementaldecoder", lambda *_: pytest.fail("unused decoder"))
        result = await tools._read_run_shell_pipe(pipe, "stdout", publisher)
        await publisher.close()
        assert result == raw and result is publisher.output_bytes["stdout"]
        return "".join(events)

    text = asyncio.run(scenario())
    if limit is None:
        assert text == ""
    elif limit == 3:
        assert text.startswith("xxx\n") and text.count("实时输出已截断") == 1
    else:
        assert text == raw.decode()


def test_managed_poll_preserves_visible_transfer_and_terminal_bytes():
    async def scenario():
        service = jobs.ExecutionService()
        job = jobs.Job("id", "owner", "process", "sample", visible=False)
        service.jobs[job.id] = job
        job.stdout.append(b"some text")
        assert await service.foreground_snapshot("id", poll_only=True) == {"done": False, "visible": False}
        assert (await service.foreground_snapshot("id"))["stdout"] == b"some text"
        job.visible = True
        assert (await service.foreground_snapshot("id", poll_only=True))["visible"]
        job.done.set()
        assert (await service.foreground_snapshot("id", poll_only=True))["stdout"] == b"some text"

    asyncio.run(scenario())


@pytest.mark.parametrize("code", [0, 1])
def test_managed_final_decodes_once_and_retains_full_state(tmp_path, monkeypatch, code):
    service = jobs.ExecutionService()
    job = jobs.Job("id", "owner", "process", "sample", visible=False)
    service.jobs[job.id] = job
    monkeypatch.setattr(jobs, "execution_service", lambda: service)
    monkeypatch.setattr(tools, "WORK_DIR", tmp_path)
    stdout, stderr = b"\0" * 500, b"allocation failed"
    stats, calls = [], []
    original = tools._decode_cli_subprocess_bytes

    def decode(data):
        if data:
            calls.append(data)
        return original(data)

    async def spawn(owner, spec, **kwargs):
        spec["scratch_lease"].release()
        return job.id

    async def direct(operation, *args, **kwargs):
        if kwargs.get("poll_only"):
            job.stdout.append(stdout)
            job.stderr.append(stderr)
            job.done.set()
            job.status, job.exit_code = ("failed" if code else "completed"), code
        return await operation(*args, **kwargs)

    monkeypatch.setattr(tools, "_decode_cli_subprocess_bytes", decode)
    service.spawn_process, service.call = spawn, direct
    with tools.run_shell_runtime_context(state_sink=stats.append):
        result = asyncio.run(shell.execute_prepared(
            SimpleNamespace(argv=["fixture"], env={}), tmp_path, {}, "fixture", 3, False, [],
            {"session_id": "owner", "context": SimpleNamespace(mode="test")}))
    assert calls == [stdout, stderr]
    assert "binary-like" in result and f"Exit code: {code}" in result
    assert stats[-1]["stdout"] == stdout.decode() and stats[-1]["stderr"] == stderr.decode()
    assert stats[-1]["status"] == job.status and not service.jobs
