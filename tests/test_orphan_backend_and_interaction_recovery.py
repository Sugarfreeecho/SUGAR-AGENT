"""Regression tests for orphan-backend prevention and post-restart interaction recovery."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

_TEST_TMP_ROOT = tempfile.TemporaryDirectory(prefix="sugaragent-test-")
# app/.env 会在导入 agent_harness 时覆盖 WORK_DIR；测试显式隔离时必须关掉它。
os.environ["MYAGENT_DOTENV_OVERRIDE"] = "0"
os.environ["WORK_DIR"] = str(Path(_TEST_TMP_ROOT.name) / "workspace")
os.environ["LOG_DIR"] = str(Path(_TEST_TMP_ROOT.name) / "logs")
os.environ["OPEN_BROWSER"] = "0"
Path(os.environ["WORK_DIR"]).mkdir(parents=True, exist_ok=True)
Path(os.environ["LOG_DIR"]).mkdir(parents=True, exist_ok=True)

import run_ownership  # noqa: E402


def _spawn_sleeper() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


class SupervisorWatchdogTests(unittest.TestCase):
    def test_no_supervisor_env_returns_none(self) -> None:
        self.assertIsNone(run_ownership.capture_supervisor_identity({}))
        self.assertIsNone(
            run_ownership.start_supervisor_watchdog(lambda: None, env={})
        )

    def test_detects_supervisor_exit_and_pid_reuse(self) -> None:
        proc = _spawn_sleeper()
        try:
            identity = run_ownership.capture_supervisor_identity(
                {"MYAGENT_SUPERVISOR_PID": str(proc.pid)}
            )
            self.assertIsNotNone(identity)
            pid, started_at = identity
            self.assertEqual(pid, proc.pid)
            self.assertGreater(started_at, 0)
            self.assertTrue(run_ownership.is_supervisor_alive(pid, started_at))
            # Simulated PID reuse with mismatched start time must read as dead.
            self.assertFalse(run_ownership.is_supervisor_alive(pid, started_at - 10.0))

            fired = threading.Event()
            forced = threading.Event()
            stop_ev = run_ownership.start_supervisor_watchdog(
                fired.set,
                env={"MYAGENT_SUPERVISOR_PID": str(proc.pid)},
                poll_interval=0.1,
                force_exit_timeout=0.3,
                on_force_exit=forced.set,
            )
            self.assertIsNotNone(stop_ev)
            time.sleep(0.25)
            self.assertFalse(fired.is_set())

            _stop_proc(proc)
            self.assertTrue(fired.wait(timeout=2.0), "watchdog should trigger on supervisor exit")
            # Marking clean shutdown stops force-exit escalation.
            stop_ev.set()
            time.sleep(0.4)
            self.assertFalse(forced.is_set())
        finally:
            _stop_proc(proc)

    def test_force_exit_fires_when_graceful_shutdown_hangs(self) -> None:
        proc = _spawn_sleeper()
        _stop_proc(proc)
        fired = threading.Event()
        forced = threading.Event()
        stop_ev = run_ownership.start_supervisor_watchdog(
            fired.set,
            env={"MYAGENT_SUPERVISOR_PID": str(proc.pid)},
            poll_interval=0.1,
            force_exit_timeout=0.2,
            on_force_exit=forced.set,
        )
        self.assertIsNotNone(stop_ev)
        try:
            self.assertTrue(fired.wait(timeout=2.0))
            self.assertTrue(forced.wait(timeout=2.0))
        finally:
            stop_ev.set()


class InteractionWaitAndRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import agent as agent_module  # noqa: E402
        import agent_harness  # noqa: E402
        import agent_loop  # noqa: E402
        import human_interaction.service as hi_service  # noqa: E402
        import webui  # noqa: E402

        cls.agent_loop = agent_loop
        cls.hi_service = hi_service
        cls.webui = webui

        # 整套 pytest 可能先导入 agent_harness，把全局 manager 绑到真实工作区；
        # 这里显式改用临时目录中的 manager，避免测试会话落进用户会话列表。
        from agent_harness import SessionManager

        isolated_sessions = Path(_TEST_TMP_ROOT.name) / "workspace" / "sessions"
        isolated_sessions.mkdir(parents=True, exist_ok=True)
        isolated_manager = SessionManager(
            isolated_sessions, isolated_sessions / "sessions.json"
        )
        cls._session_manager_patches = []
        for module in (webui, agent_module, agent_harness, agent_loop, hi_service):
            if hasattr(module, "session_manager"):
                cls._session_manager_patches.append(
                    (module, module.session_manager)
                )
                module.session_manager = isolated_manager
        cls._saved_shared_hi_service = hi_service._shared_human_interaction_service
        hi_service._shared_human_interaction_service = None

    @classmethod
    def tearDownClass(cls) -> None:
        for module, original in cls._session_manager_patches:
            module.session_manager = original
        cls.hi_service._shared_human_interaction_service = (
            cls._saved_shared_hi_service
        )

    def _create_session_with_pending_question(self) -> tuple[str, str, str, Path]:
        sm = self.webui.session_manager
        sid = sm.get_or_create_session()[0]
        session_path = Path(sm._resolve_session_path(sid))
        run_id = "old-run-1"
        tool_call_id = "call_ask_1"

        from runtime_v2 import RuntimeHistoryOps
        from runtime_v2.mirror import RuntimeMirror

        mirror = RuntimeMirror(sm.sessions_dir, path_resolver=sm._resolve_session_path)
        history_ops = RuntimeHistoryOps(sm.sessions_dir, path_resolver=sm._resolve_session_path)
        mirror.mirror_run_started(sid, run_id, {"mode": "chat"})
        history_ops.append_model_message(sid, "user", "hello", run_id=run_id)
        history_ops.append_model_message(
            sid,
            "assistant",
            "please pick one",
            tool_calls=[{"id": tool_call_id, "name": "ask_user", "args": {}}],
            run_id=run_id,
        )
        svc = self.hi_service.get_human_interaction_service()
        rec = svc.create_question(
            sid,
            {
                "questions": [
                    {
                        "header": "Choice",
                        "question": "Pick A or B?",
                        "options": [
                            {"label": "A", "description": "Option A"},
                            {"label": "B", "description": "Option B"},
                        ],
                    }
                ]
            },
            run_id=run_id,
            tool_call_id=tool_call_id,
        )
        return sid, run_id, str(rec["interaction_id"]), session_path

    def _write_fence(self, session_path: Path, run_id: str, pid: int, started_at: float) -> None:
        (session_path / "active_run_fence.json").write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "token": "tok-" + run_id,
                    "created_at": time.time(),
                    "owner_pid": pid,
                    "owner_started_at": started_at,
                }
            ),
            encoding="utf-8",
        )

    def test_wait_for_user_answers_unblocks_on_external_disk_resolution(self) -> None:
        sm = self.webui.session_manager
        sid = sm.get_or_create_session()[0]
        svc = self.hi_service.get_human_interaction_service()

        async def _run() -> dict:
            created_iid: list[str] = []

            async def _emit(event: dict) -> None:
                if event.get("interaction_id"):
                    created_iid.append(str(event["interaction_id"]))

            wait_task = asyncio.create_task(
                self.hi_service.wait_for_user_answers(
                    sid,
                    {
                        "questions": [
                            {
                                "header": "Pick",
                                "question": "Which option?",
                                "options": [
                                    {"label": "One", "description": "First"},
                                    {"label": "Two", "description": "Second"},
                                ],
                            }
                        ]
                    },
                    run_id="run-ext",
                    tool_call_id="call-ext",
                    emit=_emit,
                )
            )
            for _ in range(40):
                if created_iid:
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(created_iid, "interaction should have been created")
            iid = created_iid[0]

            # Resolve on disk while suppressing in-process _wake_waiter (simulating cross-process write).
            with mock.patch.object(self.hi_service, "_wake_waiter", return_value=False):
                svc.resolve_question(
                    sid,
                    iid,
                    {"answers": [{"question_id": "q1", "selected_option_ids": ["q1o1"]}]},
                )

            return await asyncio.wait_for(wait_task, timeout=3.5)

        result = asyncio.run(_run())
        self.assertEqual(result.get("status"), "resolved")
        self.assertEqual(result["answers"][0]["selected_option_ids"], ["q1o1"])

    def test_foreign_live_owner_blocks_reserve_and_resolve_without_mutation(self) -> None:
        sid, run_id, iid, session_path = self._create_session_with_pending_question()
        proc = _spawn_sleeper()
        try:
            status, started_at = run_ownership._process_start_time(proc.pid)
            self.assertEqual(status, "live")
            self.assertIsNotNone(started_at)
            self._write_fence(session_path, run_id, proc.pid, float(started_at))

            # 1. _foreign_live_run_owner detects the other process.
            owner = self.webui._foreign_live_run_owner(sid)
            self.assertIsNotNone(owner)
            self.assertEqual(owner.pid, proc.pid)

            # 2. _reserve_session_chat_start refuses to start a competing /chat.
            self.assertIsNone(self.webui._reserve_session_chat_start(sid, "new-run-2"))

            # 3. resolve_session_interaction & cancel_session_interaction reject with 409 and leave interaction pending.
            class _FakeRequest:
                headers = {}

                async def json(self):
                    return {"answers": [{"question_id": "q1", "selected_option_ids": ["q1o1"]}]}

            resp = asyncio.run(
                self.webui.resolve_session_interaction(sid, iid, _FakeRequest())
            )
            self.assertEqual(resp.status_code, 409)
            body = json.loads(resp.body.decode("utf-8"))
            self.assertFalse(body.get("ok"))
            self.assertIn(str(proc.pid), body.get("error", ""))

            cancel_resp = asyncio.run(
                self.webui.cancel_session_interaction(sid, iid, _FakeRequest())
            )
            self.assertEqual(cancel_resp.status_code, 409)
            cancel_body = json.loads(cancel_resp.body.decode("utf-8"))
            self.assertFalse(cancel_body.get("ok"))
            self.assertIn(str(proc.pid), cancel_body.get("error", ""))

            svc = self.hi_service.get_human_interaction_service()
            self.assertEqual(svc.get(sid, iid).get("status"), "pending")

            # 4. astream_events_continuation fails before mutating metadata.json via clear_interrupt.
            with mock.patch.object(
                self.agent_loop.session_manager, "clear_interrupt"
            ) as clear_mock:
                async def _consume() -> None:
                    async for _ in self.agent_loop.astream_events_continuation(
                        sid,
                        require_pending_subagents=False,
                        run_id="blocked-cont-run",
                    ):
                        pass

                with self.assertRaises(RuntimeError) as ctx:
                    asyncio.run(_consume())
                self.assertIn(str(proc.pid), str(ctx.exception))
                clear_mock.assert_not_called()
        finally:
            _stop_proc(proc)

    def test_dead_owner_interaction_resolve_recovers_immediately_without_grace_stall(self) -> None:
        sid, run_id, iid, session_path = self._create_session_with_pending_question()
        proc = _spawn_sleeper()
        status, started_at = run_ownership._process_start_time(proc.pid)
        self.assertEqual(status, "live")
        self._write_fence(session_path, run_id, proc.pid, float(started_at))
        _stop_proc(proc)

        # Verify fence owner is now dead, while snapshot still has active_runs=[run_id].
        self.assertEqual(self.webui._react_run_fence_owner(sid).status, "dead")

        continued_runs: list[str] = []

        async def _fake_continuation(session_id: str, **kwargs):
            continued_runs.append(session_id)
            if False:
                yield {}

        class _FakeRequest:
            headers = {}

            async def json(self):
                return {"answers": [{"question_id": "q1", "selected_option_ids": ["q1o2"]}]}

        async def _run_resolve_and_wait() -> None:
            with mock.patch.object(
                self.webui, "astream_events_continuation", side_effect=_fake_continuation
            ):
                resp = await self.webui.resolve_session_interaction(sid, iid, _FakeRequest())
                self.assertEqual(resp.status_code, 200)
                payload = json.loads(resp.body.decode("utf-8"))
                self.assertTrue(payload.get("ok"))
                self.assertTrue(payload.get("recovery_scheduled"))
                worker = self.webui._human_interaction_recovery_workers.get(sid)
                self.assertIsNotNone(worker)
                await asyncio.wait_for(worker, timeout=5.0)

        asyncio.run(_run_resolve_and_wait())
        self.assertEqual(continued_runs, [sid])
        # Old orphaned active run must have been closed cleanly.
        snap = self.webui._runtime_v2_snapshot(sid)
        self.assertEqual(snap.get("active_runs"), [])

    def test_absent_fence_interaction_resolve_recovers_immediately_without_grace_stall(self) -> None:
        sid, _run_id, iid, session_path = self._create_session_with_pending_question()
        # No active_run_fence.json (e.g. graceful shutdown cleared the fence) and no recent observability heartbeat.
        self.assertFalse((session_path / "active_run_fence.json").exists())
        self.assertEqual(self.webui._react_run_fence_owner(sid).status, "absent")

        continued_runs: list[str] = []

        async def _fake_continuation(session_id: str, **kwargs):
            continued_runs.append(session_id)
            if False:
                yield {}

        class _FakeRequest:
            headers = {}

            async def json(self):
                return {"answers": [{"question_id": "q1", "selected_option_ids": ["q1o1"]}]}

        async def _run_resolve_and_wait() -> None:
            with mock.patch.object(
                self.webui, "astream_events_continuation", side_effect=_fake_continuation
            ):
                resp = await self.webui.resolve_session_interaction(sid, iid, _FakeRequest())
                self.assertEqual(resp.status_code, 200)
                worker = self.webui._human_interaction_recovery_workers.get(sid)
                self.assertIsNotNone(worker)
                await asyncio.wait_for(worker, timeout=5.0)

        asyncio.run(_run_resolve_and_wait())
        self.assertEqual(continued_runs, [sid])
        snap = self.webui._runtime_v2_snapshot(sid)
        self.assertEqual(snap.get("active_runs"), [])


class ElectronMainJsSignalTests(unittest.TestCase):
    def test_electron_main_registers_signal_cleanup(self) -> None:
        source = (REPO_ROOT / "packaging" / "electron" / "main.js").read_text(encoding="utf-8")
        self.assertIn("process.on('SIGTERM'", source)
        self.assertIn("process.on('SIGINT'", source)
        self.assertIn("cleanupBridgesAndBackend()", source)
        self.assertIn("desktopPid: process.pid", source)


if __name__ == "__main__":
    unittest.main()
