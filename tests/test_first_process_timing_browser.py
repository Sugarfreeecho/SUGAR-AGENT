"""SSE timing uses fresh, visible process rows and survives frame boundaries."""
import pytest

pytest.importorskip("playwright.sync_api")
from tests.test_compression_reasoning_browser import (
    ROOT, browser_page, compression_page, function_source, send,
)


def test_live_status_reports_one_frame_per_send(compression_page):
    page = compression_page
    source = (ROOT / "frontend/src/app/modules/sse-handling.js").read_text(encoding="utf8")
    dispatch = (ROOT / "frontend/src/app/modules/event-dispatch.js").read_text(encoding="utf8")
    page.add_script_tag(content=function_source(dispatch, "renderPluginContextInjection"))
    page.add_script_tag(content="\n".join(function_source(source, name) for name in (
        "nowPipelineMs", "reportClientPipelineStep", "flushClientPipelineTiming",
        "isClientPipelineTerminalStep", "observeFirstProcessFrame",
    )))
    page.evaluate("""() => {
        window.reports = [];
        navigator.sendBeacon = (url, blob) => {
            blob.text().then(text => reports.push(JSON.parse(text)));
            return true;
        };
        ctx.runId = 'run1';
        ctx.firstProcessTiming = {
            label: 'client_first_process_timing', sessionId: currentSessionId,
            runId: 'run1', startedAt: performance.now() - 80, fetchStartedAt: performance.now() - 40
        };
    }""")
    status = {"type": "status", "content": "New Agent Loop Start", "run_id": "run1"}
    send(page, dict(status, replayed_snapshot=True))
    assert page.evaluate("reports.length") == 0
    send(page, status, status)
    page.wait_for_function("reports.length === 1", timeout=2000)
    report = page.evaluate("reports[0]")
    assert report["run_id"] == "run1"
    assert report["final_step"] == "first_frame"
    assert report["steps"]["send_to_frame"]["ms"] >= report["steps"]["send_to_status"]["ms"] >= 80
    assert report["steps"]["status_to_frame"]["ms"] > 0
    assert "New Agent Loop Start" in page.locator("#body").inner_text()
