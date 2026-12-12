"""Tests for per-model concurrent session limits and temporary overflow routing."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import agent_harness
import model_profiles
from llm import TransportEvent


@pytest.fixture(autouse=True)
def _clean_concurrency_state():
    agent_harness.reset_model_concurrency_tracker()
    yield
    agent_harness.reset_model_concurrency_tracker()


def _make_candidate(pid: str, model: str, *, limit: int = 0, transport=None, provider: str = "openai-compatible"):
    return {
        "profile_id": pid,
        "profile_name": f"Profile {pid}",
        "max_concurrent_sessions": limit,
        "client": None,
        "transport": transport,
        "provider": provider,
        "model": model,
        "host": "example.test",
        "max_output_tokens": 4096,
        "context_window": 128000,
        "temperature": 0.7,
        "extra_body": {},
        "reasoning_effort": "",
        "thinking_format": "deepseek",
        "system_prompt_mode": "preserve",
        "multimodal_input": False,
        "input_modalities": ["text"],
        "image_request_policy": {},
        "mark_multimodal_failed": lambda _e: None,
        "mark_modalities_failed": lambda _m, _e: None,
    }


def test_profile_persists_validates_and_clears_max_concurrent_sessions(tmp_path):
    saved = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "demo-a",
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-1",
            "max_concurrent_sessions": 3,
        },
    )
    assert saved["max_concurrent_sessions"] == 3
    assert model_profiles.public_profile(saved)["max_concurrent_sessions"] == 3

    for bad in (-1, "abc", 1.5, True):
        with pytest.raises(ValueError, match="max_concurrent_sessions"):
            model_profiles.upsert_profile(
                tmp_path,
                {
                    "id": saved["id"],
                    "model": "demo-a",
                    "base_url": "https://api.example.com/v1",
                    "max_concurrent_sessions": bad,
                },
            )

    # Clearing to 0 or empty removes the cap cleanly.
    cleared = model_profiles.upsert_profile(
        tmp_path,
        {
            "id": saved["id"],
            "model": "demo-a",
            "base_url": "https://api.example.com/v1",
            "max_concurrent_sessions": 0,
        },
    )
    assert "max_concurrent_sessions" not in cleared
    assert model_profiles.public_profile(cleared)["max_concurrent_sessions"] == 0


def test_overflows_to_next_model_at_cap_and_returns_to_configured_model_after_release(monkeypatch):
    candidates = [
        _make_candidate("p1", "model-primary", limit=1),
        _make_candidate("p2", "model-backup", limit=2),
    ]
    base_client_s1 = agent_harness.ExecutorLLMClient(list(candidates))
    base_client_s2 = agent_harness.ExecutorLLMClient(list(candidates))
    base_client_s3 = agent_harness.ExecutorLLMClient(list(candidates))

    # Session 1 takes the single slot on p1.
    c1, m1, _, _, lease1, notice1 = agent_harness.apply_model_concurrency_for_session_run(
        "sess-1", base_client_s1, "model-primary", 4096, 128000
    )
    assert m1 == "model-primary"
    assert lease1.active_profile_id == "p1"
    assert lease1.overflowed is False
    assert notice1 is None
    assert agent_harness.active_model_concurrency_counts() == {"p1": 1}

    # Same session's subsequent ReAct iteration reuses its own slot without overflowing.
    c1_iter2, m1_iter2, _, _, lease1_iter2, notice1_iter2 = agent_harness.apply_model_concurrency_for_session_run(
        "sess-1", base_client_s1, "model-primary", 4096, 128000, lease=lease1
    )
    assert m1_iter2 == "model-primary"
    assert lease1_iter2 is lease1
    assert notice1_iter2 is None
    assert agent_harness.active_model_concurrency_counts() == {"p1": 1}

    # Session 2 arrives while sess-1 is active: p1 is at cap (1/1), so sess-2 overflows to p2.
    c2, m2, _, _, lease2, notice2 = agent_harness.apply_model_concurrency_for_session_run(
        "sess-2", base_client_s2, "model-primary", 4096, 128000
    )
    assert m2 == "model-backup"
    assert lease2.active_profile_id == "p2"
    assert lease2.configured_profile_id == "p1"
    assert lease2.overflowed is True
    assert c2._skip_fallback_adoption is True
    assert notice2 is not None and notice2["concurrency_overflow"] is True
    assert notice2["from_profile_id"] == "p1" and notice2["to_profile_id"] == "p2"
    assert agent_harness.active_model_concurrency_counts() == {"p1": 1, "p2": 1}

    # Session 1 finishes its turn and releases p1.
    assert agent_harness.release_session_model_concurrency_lease(lease1) is True
    assert agent_harness.active_model_concurrency_counts() == {"p2": 1}

    # While sess-2 is still mid-turn (holding lease2), its next iteration stays stable on p2.
    _, m2_iter2, _, _, lease2_iter2, notice2_iter2 = agent_harness.apply_model_concurrency_for_session_run(
        "sess-2", base_client_s2, "model-primary", 4096, 128000, lease=lease2
    )
    assert m2_iter2 == "model-backup"
    assert lease2_iter2 is lease2
    assert notice2_iter2 is None

    # Session 2 finishes its turn.
    assert agent_harness.release_session_model_concurrency_lease(lease2) is True
    assert agent_harness.active_model_concurrency_counts() == {}

    # Next user message in Session 2 starts a fresh turn: p1 is below cap, so it resumes using p1!
    _, m2_next_msg, _, _, lease2_next, notice2_next = agent_harness.apply_model_concurrency_for_session_run(
        "sess-2", base_client_s3, "model-primary", 4096, 128000
    )
    assert m2_next_msg == "model-primary"
    assert lease2_next.active_profile_id == "p1"
    assert lease2_next.overflowed is False
    assert notice2_next is None
    agent_harness.release_session_model_concurrency_lease(lease2_next)


def test_concurrency_overflow_does_not_overwrite_session_bound_profile(monkeypatch):
    adopted_calls = []
    monkeypatch.setattr(
        agent_harness,
        "adopt_fallback_profile_for_session",
        lambda sid, pid, **kw: adopted_calls.append((sid, pid)) or True,
    )

    class OkTransport:
        def stream_completion(self, **kwargs):
            yield TransportEvent("content_delta", text="ok")

    candidates = [
        _make_candidate("p1", "model-primary", limit=1, transport=OkTransport()),
        _make_candidate("p2", "model-backup", limit=2, transport=OkTransport()),
    ]
    base_s1 = agent_harness.ExecutorLLMClient(list(candidates))
    base_s2 = agent_harness.ExecutorLLMClient(list(candidates))

    _, _, _, _, lease1, _ = agent_harness.apply_model_concurrency_for_session_run(
        "sess-1", base_s1, "model-primary", 4096, 128000
    )
    c2, m2, _, _, lease2, _ = agent_harness.apply_model_concurrency_for_session_run(
        "sess-2", base_s2, "model-primary", 4096, 128000
    )
    assert m2 == "model-backup"
    c2.set_request_scope("run-s2")
    c2.note_scope_session("sess-2")

    events = list(c2.stream_completion(messages=[{"role": "user", "content": "hi"}]))
    assert any(ev.kind == "content_delta" and ev.text == "ok" for ev in events)
    assert adopted_calls == [], "temporary concurrency overflow must not overwrite session model_profile_id"

    agent_harness.release_session_model_concurrency_lease(lease1)
    agent_harness.release_session_model_concurrency_lease(lease2)


def test_all_candidates_at_capacity_degrades_gracefully_without_deadlock():
    candidates = [
        _make_candidate("p1", "model-a", limit=1),
        _make_candidate("p2", "model-b", limit=1),
    ]
    _, _, _, _, l1, _ = agent_harness.apply_model_concurrency_for_session_run(
        "sess-1", agent_harness.ExecutorLLMClient(list(candidates)), "model-a", 4096, 128000
    )
    _, m2, _, _, l2, _ = agent_harness.apply_model_concurrency_for_session_run(
        "sess-2", agent_harness.ExecutorLLMClient(list(candidates)), "model-a", 4096, 128000
    )
    assert m2 == "model-b"

    # Third session sees both p1 and p2 full: falls back to configured primary p1 with a notice.
    _, m3, _, _, l3, notice3 = agent_harness.apply_model_concurrency_for_session_run(
        "sess-3", agent_harness.ExecutorLLMClient(list(candidates)), "model-a", 4096, 128000
    )
    assert m3 == "model-a"
    assert l3.all_at_capacity is True
    assert notice3 is not None and notice3.get("concurrency_all_full") is True
    assert agent_harness.active_model_concurrency_counts() == {"p1": 2, "p2": 1}

    agent_harness.release_session_model_concurrency_lease(l1)
    agent_harness.release_session_model_concurrency_lease(l2)
    agent_harness.release_session_model_concurrency_lease(l3)
    assert agent_harness.active_model_concurrency_counts() == {}


def test_mid_run_manual_switch_releases_old_lease_and_acquires_new_one():
    cands_a = [_make_candidate("p1", "m1", limit=1), _make_candidate("p2", "m2", limit=1)]
    cands_b = [_make_candidate("p2", "m2", limit=1), _make_candidate("p1", "m1", limit=1)]
    client_a = agent_harness.ExecutorLLMClient(cands_a)
    client_a._bound_model_selection_id = "sel-1"
    client_b = agent_harness.ExecutorLLMClient(cands_b)
    client_b._bound_model_selection_id = "sel-2"

    _, m1, _, _, lease1, _ = agent_harness.apply_model_concurrency_for_session_run(
        "sess-1", client_a, "m1", 4096, 128000
    )
    assert m1 == "m1"
    assert agent_harness.active_model_concurrency_counts() == {"p1": 1}

    # User switches session model to p2 mid-run -> old p1 lease released, p2 acquired.
    _, m2, _, _, lease2, _ = agent_harness.apply_model_concurrency_for_session_run(
        "sess-1", client_b, "m2", 4096, 128000, lease=lease1
    )
    assert m2 == "m2"
    assert lease1.released is True
    assert lease2.active_profile_id == "p2"
    assert agent_harness.active_model_concurrency_counts() == {"p2": 1}
    agent_harness.release_session_model_concurrency_lease(lease2)


def test_error_failover_skips_full_candidate_and_transfers_lease(monkeypatch):
    monkeypatch.setattr(agent_harness, "_candidate_retry_policy", lambda: (0, 0.0))

    class FailTransport:
        def stream_completion(self, **kwargs):
            raise RuntimeError("upstream 503")

    class OkTransport:
        def stream_completion(self, **kwargs):
            yield TransportEvent("content_delta", text=f"from-{kwargs['model']}")

    cands = [
        _make_candidate("p1", "m1", limit=2, transport=FailTransport()),
        _make_candidate("p2", "m2", limit=1, transport=OkTransport()),
        _make_candidate("p3", "m3", limit=2, transport=OkTransport()),
    ]
    # Occupy p2 with another session so p2 is at cap (1/1).
    _, _, _, _, other_lease, _ = agent_harness.apply_model_concurrency_for_session_run(
        "other-sess", agent_harness.ExecutorLLMClient([cands[1]]), "m2", 4096, 128000
    )
    assert agent_harness.active_model_concurrency_counts() == {"p2": 1}

    client, _, _, _, lease, _ = agent_harness.apply_model_concurrency_for_session_run(
        "main-sess", agent_harness.ExecutorLLMClient(list(cands)), "m1", 4096, 128000
    )
    client.set_request_scope("run-failover")
    client.note_scope_session("main-sess")
    monkeypatch.setattr(agent_harness, "adopt_fallback_profile_for_session", lambda *a, **kw: False)

    events = list(client.stream_completion(messages=[{"role": "user", "content": "hi"}]))
    assert any(ev.text == "from-m3" for ev in events), "error failover should skip full p2 and use p3"
    assert lease.active_profile_id == "p3"
    assert agent_harness.active_model_concurrency_counts() == {"p2": 1, "p3": 1}

    agent_harness.release_session_model_concurrency_lease(lease)
    agent_harness.release_session_model_concurrency_lease(other_lease)
    assert agent_harness.active_model_concurrency_counts() == {}


def test_api_model_profiles_reports_max_and_active_concurrent_sessions(tmp_path, monkeypatch):
    import webui

    monkeypatch.setattr(webui, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(webui, "_invalidate_executor_config_cache", lambda *a, **kw: None)
    monkeypatch.setattr(webui, "refresh_executor_client_from_env", lambda: None)

    p1 = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "m1",
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-1",
            "max_concurrent_sessions": 2,
        },
    )
    _, _, _, _, lease, _ = agent_harness.apply_model_concurrency_for_session_run(
        "sess-live",
        agent_harness.ExecutorLLMClient([_make_candidate(p1["id"], "m1", limit=2)]),
        "m1",
        4096,
        128000,
    )
    try:
        resp = TestClient(webui.fastapi_app).get("/api/model_profiles")
        assert resp.status_code == 200
        row = resp.json()["profiles"][0]
        assert row["max_concurrent_sessions"] == 2
        assert row["active_concurrent_sessions"] == 1
    finally:
        agent_harness.release_session_model_concurrency_lease(lease)
