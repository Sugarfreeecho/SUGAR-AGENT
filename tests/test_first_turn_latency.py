import asyncio
import os
import threading


def test_long_history_reuses_unchanged_blocks_after_restart(tmp_path, monkeypatch):
    import json
    import pytest
    import agent_tokenizer as t
    from agent_messages import SystemMessage, UserMessage

    if not t._use_token_blocks("x" * 65536):
        pytest.skip("bundled DeepSeek vocabulary required")
    path = tmp_path / "prompt_tokens.json"
    monkeypatch.setattr(t, "_prompt_usage_baseline_path", lambda sid: path)
    monkeypatch.setattr(t, "_PROMPT_USAGE_BASELINE_CACHE", {})
    monkeypatch.setattr(t, "_PROMPT_USAGE_EXACT_CACHE", {})
    t._clear_flatten_token_cache()
    history = [UserMessage(content=f"分段 {i} " + "hello!\n\n尾部 😃\n" * 32) for i in range(400)]
    first = [SystemMessage(content="first"), *history]
    assert t.estimate_full_input_tokens_for_messages("sample", first) == t.count_text_tokens(
        t._flatten_messages_for_count(first)
    )
    t.record_prompt_tokens_for_messages("sample", first, 987654)
    data = json.loads(path.read_text(encoding="utf8"))
    assert data["local_blocks"] and "分段" not in str(data)
    t._clear_flatten_token_cache()
    t._PROMPT_USAGE_BASELINE_CACHE.clear()
    t._PROMPT_USAGE_EXACT_CACHE.clear()
    t.message_token_path_stats(reset=True)
    updated = [SystemMessage(content="updated!!!"), *history, UserMessage(content="next")]
    result, source = t.estimate_full_input_tokens_for_messages("sample", updated, return_source=True)
    text = t._flatten_messages_for_count(updated)
    assert source == "local_estimate"
    assert result == t.count_text_tokens(text)
    assert t.message_token_path_stats()["block_encoded_chars"] < len(text) // 2
    data["local_tokenizer"] = "old"
    path.write_text(json.dumps(data), encoding="utf8")
    assert t._load_prompt_usage_baseline("sample")["local_blocks"] == {}


def test_cancel_during_acquisition_drains_and_clears_fence(monkeypatch, tmp_path):
    import pytest
    import agent_harness
    from hooks.models import HookDispatchResult
    from tests.test_run_source_isolation import _patch_minimal_agent_loop

    agent = _patch_minimal_agent_loop(monkeypatch, tmp_path, fake_run_react=None)
    monkeypatch.setattr(agent_harness, "warm_llm_connections_if_stale", lambda: None)
    monkeypatch.setattr(agent, "WORK_DIR", tmp_path)
    sid = "cancel-fence"
    release, started = threading.Event(), threading.Event()

    def clear_interrupt(*args):
        started.set()
        assert release.wait(5)

    async def hook(event, *args, **kwargs):
        return HookDispatchResult(event=event)

    monkeypatch.setattr(agent.session_manager, "clear_interrupt", clear_interrupt)
    monkeypatch.setattr(agent, "_dispatch_state_hook", hook)

    async def scenario():
        stream = agent.astream_events("test", session_id=sid)
        task = asyncio.create_task(anext(stream))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and sid in agent._ACTIVE_STEER_RUNS
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sid not in agent._ACTIVE_STEER_RUNS
        assert not (tmp_path / sid / "active_run_fence.json").exists()

    asyncio.run(scenario())


def test_prompt_approval_and_cancellation(monkeypatch, tmp_path):
    import agent_harness
    from tests.test_run_source_isolation import _patch_minimal_agent_loop

    agent = _patch_minimal_agent_loop(monkeypatch, tmp_path, fake_run_react=None)
    monkeypatch.setattr(agent_harness, "warm_llm_connections_if_stale", lambda: None)

    async def scenario():
        stopped = asyncio.Event()

        async def hook(event, state, payload, emit):
            try:
                await emit({"type": "approval"})
                await asyncio.Event().wait()
            finally:
                stopped.set()

        monkeypatch.setattr(agent, "_dispatch_state_hook", hook)
        stream = agent.astream_events("test", session_id="prompt-close")
        assert (await anext(stream))["type"] == "approval"
        await stream.aclose()
        assert stopped.is_set()

    asyncio.run(scenario())


def test_log_retention_is_background_and_once(monkeypatch):
    import agent_harness as harness
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    threads = []

    def scan():
        threads.append(threading.get_ident())
        entered.set()
        release.wait(3)
        finished.set()

    monkeypatch.setattr(harness, "_LOG_PRUNE_DONE", False)
    monkeypatch.setattr(harness, "_prune_log_dir_once", scan)
    try:
        harness.schedule_log_prune()
        harness.schedule_log_prune()
        assert entered.wait(2) and not finished.is_set()
        assert len(threads) == 1 and threads[0] != threading.get_ident()
    finally:
        release.set()
        assert finished.wait(2)


def test_log_retention_modes_and_protection(tmp_path, monkeypatch):
    import agent_harness as harness
    monkeypatch.setattr(harness, "LOG_DIR", tmp_path)
    monkeypatch.setattr(harness, "LOG_RETENTION_DAYS", 1)
    monkeypatch.setattr(harness, "LOG_TOTAL_MAX_MB", 1)
    for name in ("agent_terminal.log", "expired.log.1", "session_index.jsonl"):
        path = tmp_path / name
        path.touch()
        os.utime(path, (1, 1))
    import time
    for i in (1, 2):
        path = tmp_path / f"{i}.log"
        path.write_bytes(b"x" * 600000)
        now = time.time() - (3 - i) * 60
        os.utime(path, (now, now))
    monkeypatch.setattr(harness, "LOG_PRUNE_MODE", "report")
    harness._prune_log_dir_once()
    assert len(list(tmp_path.iterdir())) == 5
    monkeypatch.setattr(harness, "LOG_PRUNE_MODE", "delete")
    harness._prune_log_dir_once()
    assert {p.name for p in tmp_path.iterdir()} == {"agent_terminal.log", "session_index.jsonl", "2.log"}
