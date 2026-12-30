"""Web UI 启动入口。依赖自检请运行 check_requirements.bat / check_requirements.py。"""

from __future__ import annotations

import mac_profile
mac_profile.activate()

import ssl_bypass  # SSL certificate bypass

import asyncio
import logging
import os
import socket
import threading
import time
import webbrowser
from contextlib import asynccontextmanager

import uvicorn

from host_site import ensure_host_site_on_path
from python_runtime import configure_agent_python_environment


# 机主依赖区（<root>/.config/python-site）不随升级删除，须在导入插件前挂到 sys.path。
ensure_host_site_on_path()

# Establish one Python runtime policy for the whole agent and all inherited subprocesses.
configure_agent_python_environment()


def _env_wants_browser() -> bool:
    v = os.getenv("OPEN_BROWSER", "True").strip().lower()
    return v not in ("0", "false", "no", "off")


def _open_browser_when_listening(host: str, port: int) -> None:
    url = f"http://{host}:{port}/"
    deadline = time.monotonic() + 120.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                pass
        except OSError:
            time.sleep(0.15)
            continue
        try:
            webbrowser.open(url, new=0, autoraise=True)
        except TypeError:
            webbrowser.open(url, new=0)
        return


def _schedule_browser_open(host: str, port: int) -> None:
    if not _env_wants_browser():
        return
    threading.Thread(
        target=_open_browser_when_listening,
        args=(host, port),
        daemon=True,
    ).start()


if __name__ == "__main__":
    from webui import (
        _RUNTIME_V2_ORPHAN_GRACE_SEC,
        fastapi_app,
        run_startup_step,
        schedule_runtime_auto_migration,
        start_webui_lifecycle,
        stop_webui_lifecycle,
    )
    from agent_harness import refresh_executor_client_from_env
    from agent_subagent import reconcile_orphaned_subagent_runs, subagent_registry
    
    # 确保配置正确加载，避免重启后400/401错误
    refresh_executor_client_from_env()

    # Exercise the installed imports and real configuration without starting
    # lifespan tasks, recovering an unfinished run, or binding a server.
    import sys
    if sys.argv[1:] == ["--check-profile"]:
        import json
        from agent_harness import WORK_DIR, LOG_DIR, PROJECT_ROOT, dotenv_file_path
        from plugins.manager import default_discovery_dirs, default_state_path
        from host_site import host_site_dir
        print(json.dumps(dict(root=str(PROJECT_ROOT), workspace=str(WORK_DIR), logs=str(LOG_DIR),
                              dotenv=str(dotenv_file_path()), hostSite=str(host_site_dir()),
                              pluginState=str(default_state_path()), plugins=list(map(str, default_discovery_dirs())))))
        raise SystemExit(0)

    _listen_host = "127.0.0.1"
    # 桌面版/多实例支持：允许用 MYAGENT_SERVER_PORT 覆盖监听端口（默认仍是 8192）。
    try:
        _listen_port = int(os.getenv("MYAGENT_SERVER_PORT") or 8192)
    except (TypeError, ValueError):
        _listen_port = 8192

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import cpu_pressure

        async def _timed_step(label, awaitable):
            return await run_startup_step(
                label, awaitable, step_logger=logging.getLogger(__name__)
            )

        cpu_pressure.start()
        pressure_probe_task = asyncio.create_task(cpu_pressure.event_loop_lag_probe())
        # 启动时打开浏览器
        _schedule_browser_open("127.0.0.1", _listen_port)
        await _timed_step(
            "orphaned_subagents",
            asyncio.to_thread(reconcile_orphaned_subagent_runs),
        )
        import runtime_observability
        from agent_harness import session_manager
        from session_lifecycle import cancel_run_tasks_by_id, is_run_active

        runtime_observability.configure(
            session_manager.sessions_dir,
            path_resolver=session_manager._resolve_session_path,
        )

        def runtime_run_is_locally_active(session_id: str, run_id: str) -> bool:
            """Keep heartbeat records alive while any process still owns the run."""
            if is_run_active(session_id, run_id) or subagent_registry.is_running(session_id):
                return True
            # A previous instance can still be executing a long tool, which
            # produces no heartbeat. Only the owner may decide a run is stale;
            # otherwise a second instance mutates rows it does not own.
            try:
                from webui import run_has_live_owner

                return run_has_live_owner(session_id, run_id)
            except Exception:
                return False

        def runtime_run_has_foreign_owner(session_id: str, run_id: str) -> bool:
            from run_ownership import inspect_session_run_fence

            try:
                owner = inspect_session_run_fence(session_manager._resolve_session_path(session_id))
            except Exception:
                return False
            return owner.run_id == run_id and (
                owner.status == "live" or (owner.status == "unknown" and owner.pid is not None)
            )

        # This scans persisted observability files; keep it out of the HTTP
        # startup critical path. The ReAct recovery runner has its own owner
        # check and can prioritize the visible session independently.
        async def reconcile_observability_in_background() -> None:
            started_at = time.perf_counter()
            try:
                interrupted = []
                orphaned = await asyncio.to_thread(
                    runtime_observability.reconcile_orphaned_runs,
                    live_checker=runtime_run_is_locally_active,
                    owner_checker=runtime_run_has_foreign_owner,
                    grace_seconds=_RUNTIME_V2_ORPHAN_GRACE_SEC,
                    interrupted=interrupted,
                )
                logging.getLogger(__name__).info(
                    "Startup observability reconciliation completed: orphaned=%s elapsed_ms=%d",
                    len(orphaned), int((time.perf_counter() - started_at) * 1000),
                )
                # Also cover graceful restarts from versions without a marker.
                if orphaned or interrupted:
                    try:
                        from webui import recover_orphaned_sessions

                        await recover_orphaned_sessions(orphaned + interrupted)
                    except Exception:
                        logging.getLogger(__name__).warning(
                            "Orphan-fed ReAct recovery failed", exc_info=True
                        )
            except Exception:
                logging.getLogger(__name__).exception("Startup observability reconciliation failed")

        observability_reconcile_task = asyncio.create_task(reconcile_observability_in_background())

        async def warm_history_index() -> None:
            # Rebuildable caches only; failures must never affect startup.
            try:
                from history_global_index import gc, warm_recent

                root = session_manager.sessions_dir
                await asyncio.to_thread(gc, root)
                queued = await asyncio.to_thread(warm_recent, root)
                logging.getLogger(__name__).info("history index warm queued=%s", queued)
            except Exception:
                logging.getLogger(__name__).debug("history index warm skipped", exc_info=True)

        history_warm_task = asyncio.create_task(warm_history_index())

        watchdog_stop = asyncio.Event()

        async def runtime_watchdog() -> None:
            stale_seconds = max(
                30.0,
                float(os.getenv("AGENT_RUN_STALE_SECONDS", "90")),
            )
            interval = max(
                5.0,
                min(60.0, float(os.getenv("AGENT_RUN_WATCHDOG_INTERVAL_SECONDS", "15"))),
            )
            while not watchdog_stop.is_set():
                await asyncio.sleep(interval)
                stale = await asyncio.to_thread(
                    runtime_observability.scan_stale_runs,
                    stale_seconds,
                    live_checker=runtime_run_is_locally_active,
                )
                targets = {
                    (
                        str(item.get("session_id") or "").strip(),
                        str(item.get("run_id") or "").strip(),
                    )
                    for item in stale
                    if str(item.get("session_id") or "").strip()
                    and str(item.get("run_id") or "").strip()
                }
                for sid, run_id in targets:
                    try:
                        session_manager.request_interrupt(
                            sid,
                            run_id=run_id,
                            reason="runtime_watchdog",
                        )
                    except Exception:
                        pass
                if targets:
                    await cancel_run_tasks_by_id(targets)

        watchdog_task = asyncio.create_task(runtime_watchdog())
        schedule_runtime_auto_migration()
        from agent_team.tools import start_auto_scheduler, stop_auto_scheduler

        await _timed_step("auto_scheduler", start_auto_scheduler())
        try:
            await _timed_step("webui_lifecycle", start_webui_lifecycle())
            yield
        finally:
            history_warm_task.cancel()
            try:
                await history_warm_task
            except asyncio.CancelledError:
                pass
            cpu_pressure.stop()
            pressure_probe_task.cancel()
            try:
                await pressure_probe_task
            except asyncio.CancelledError:
                pass
            watchdog_stop.set()
            watchdog_task.cancel()
            try:
                await watchdog_task
            except asyncio.CancelledError:
                pass
            await stop_auto_scheduler()
            await stop_webui_lifecycle()
            if not observability_reconcile_task.done():
                observability_reconcile_task.cancel()
        
    fastapi_app.router.lifespan_context = lifespan

    server = uvicorn.Server(uvicorn.Config(fastapi_app, host=_listen_host, port=_listen_port,
                                          timeout_graceful_shutdown=10))
    from run_ownership import start_supervisor_watchdog
    from runtime_lifecycle import set_exit_callback
    set_exit_callback(lambda: setattr(server, "should_exit", True))
    supervisor_watchdog_stop = start_supervisor_watchdog(
        lambda: setattr(server, "should_exit", True),
    )
    try:
        server.run()
    finally:
        if supervisor_watchdog_stop is not None:
            supervisor_watchdog_stop.set()
