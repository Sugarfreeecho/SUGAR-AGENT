"""Synthetic trace callbacks only. No socket, wall-clock timing or live provider."""
from concurrent.futures import ThreadPoolExecutor
import threading
from types import SimpleNamespace

import httpx
import pytest


@pytest.mark.parametrize("outcome", ["success", "error", "proxy", "small"])
def test_mock_write_callbacks_obey_attempt_boundary(outcome, monkeypatch):
    from agent_harness import RequestResponseLogger
    import agent_request_timing as timing

    clock = [100.0]
    monkeypatch.setattr(timing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    size = timing.LARGE_HEDGE_BODY_BYTES - int(outcome == "small")
    progress = timing.RequestWriteProgress()

    def handler(request):
        callback = request.extensions["trace"]
        method = b"CONNECT" if outcome == "proxy" else b"POST"
        callback("http11.send_request_body.started", {"request": SimpleNamespace(method=method)})
        clock[0] += 75
        expected = 0 if outcome in {"small", "proxy"} else timing.WRITE_PROGRESS_POLL_SEC
        assert progress.hedge_delay(30) == expected
        if outcome == "error":
            raise httpx.WriteError("synthetic interruption")
        callback("http11.send_request_body.complete", {})
        return httpx.Response(200)

    with RequestResponseLogger(transport=httpx.MockTransport(handler)) as client:
        with timing.request_write_scope(progress):
            request = client.build_request("POST", "https://model.invalid", content=b"X" * size)
            if outcome == "error":
                with pytest.raises(httpx.WriteError):
                    client.send(request)
            else:
                assert client.send(request).status_code == 200
            assert client.finish_transport_trace()["metrics"]["request_bytes"] == size
        assert timing.current_request_write_progress() is None
        assert progress.hedge_delay(30) == (0 if outcome in {"small", "proxy"} else 30)
        clock[0] += 31
        assert progress.hedge_delay(30) == 0


def test_fifty_in_process_attempts_do_not_share_progress():
    import agent_request_timing as timing
    barrier = threading.Barrier(50)
    def check(index):
        progress = timing.RequestWriteProgress()
        with timing.request_write_scope(progress):
            if index % 2:
                progress.begin(timing.LARGE_HEDGE_BODY_BYTES)
            barrier.wait(timeout=10)
            assert timing.current_request_write_progress() is progress
            assert bool(progress.hedge_delay(30)) == bool(index % 2)
            progress.finish()
        assert timing.current_request_write_progress() is None
    with ThreadPoolExecutor(50) as pool:
        list(pool.map(check, range(50)))
