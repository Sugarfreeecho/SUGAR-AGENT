import tempfile
import unittest

from app.runtime_v2 import (
    RuntimeHistoryOps,
    RuntimeMirror,
    RuntimeUiProjection,
    SessionExtensionStateStore,
)
from app.runtime_v2.blob_store import BlobStore


class RuntimeUiProjectionTests(unittest.TestCase):
    def test_failed_run_exposes_persisted_cause_in_full_and_cached_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.append("s1", "run_started", {}, run_id="failed-run")
            mirror.append("s1", "run_failed", {"error": "deque mutated during iteration"}, run_id="failed-run")
            projection = RuntimeUiProjection(tmp)
            rows = projection.read_ui_events("s1")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["type"], "run_failed")
            self.assertEqual(rows[0]["run_id"], "failed-run")
            self.assertEqual(rows[0]["error"], "deque mutated during iteration")
            self.assertEqual(projection.read_ui_page("s1")["events"][0]["error"], rows[0]["error"])

    def test_user_projection_exposes_stable_turn_id_and_steer_is_not_a_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = RuntimeHistoryOps(tmp)
            history.commit_user_turn("s1", "question", run_id="user-turn-1")
            history.commit_user_turn(
                "s1", "follow-up", ui_type="user_steer", run_id="steer-run-2"
            )

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual(events[0]["type"], "user")
            self.assertEqual(events[0]["turn_id"], "user-turn-1")
            self.assertEqual(events[1]["type"], "user_steer")
            self.assertEqual(
                RuntimeUiProjection(tmp).read_user_turns_light("s1"),
                [{"event_index": 0, "preview": "question"}],
            )

    def test_extension_state_is_not_projected_as_a_chat_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            goal = {
                "id": "goal-1",
                "objective": "large objective " * 1000,
                "version": 7,
                "status": "active",
                "used_tokens": 123,
                "token_budget": 1000,
                "accounted_usage_ids": [f"usage-{index}" for index in range(500)],
                "accounted_run_ids": [f"run-{index}" for index in range(100)],
            }
            from pathlib import Path

            (Path(tmp) / "s1").mkdir()
            SessionExtensionStateStore(tmp).set_latest("s1", "agent-goal", "goal", goal)

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual(events, [])

    def test_projects_runtime_events_to_legacy_ui_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "hello"})
            mirror.mirror_ui_event("s1", {"type": "status", "content": "thinking"})
            mirror.mirror_ui_event("s1", {"type": "tool_call", "tool": "shell", "result": "ok"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "done"})

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual([ev["type"] for ev in events], ["user", "status", "tool_call", "final"])
            self.assertEqual(events[1]["content"], "thinking")
            self.assertEqual(events[2]["result"], "ok")

    def test_blank_llm_rows_are_not_projected_into_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "hello"})
            mirror.mirror_ui_event("s1", {"type": "llm_reasoning", "content": " \n "})
            mirror.mirror_ui_event("s1", {"type": "llm_response", "content": ""})
            mirror.mirror_ui_event("s1", {"type": "llm_response", "content": "visible"})

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual([event["type"] for event in events], ["user", "llm_response"])
            self.assertEqual(events[-1]["content"], "visible")

    def test_context_summary_is_model_state_not_a_history_process_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "first question"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "first answer"})
            mirror.mirror_ui_event("s1", {
                "type": "context_summary_body",
                "content": "durable compression state",
            })
            mirror.mirror_ui_event("s1", {
                "type": "user_steer",
                "content": "follow up",
                "steer": True,
                "steer_id": "steer-1",
                "steer_mode": "interrupt",
            })

            projection = RuntimeUiProjection(tmp)
            events = projection.read_ui_events("s1")
            snapshot = mirror.snapshots.read("s1")

            self.assertEqual([event["type"] for event in events], ["user", "final", "user_steer"])
            self.assertEqual(snapshot["context"]["summary"]["summary"], "durable compression state")

    def test_repairs_legacy_tool_before_llm_order_and_preserves_tool_call_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "question"})
            second_tool = mirror.append("s1", "tool_started", {
                "type": "tool_call",
                "tool": "second",
                "react_iter": 1,
                "tool_call_index": 1,
            })
            first_tool = mirror.append("s1", "tool_started", {
                "type": "tool_call",
                "tool": "first",
                "react_iter": 1,
                "tool_call_index": 0,
            })
            response = mirror.append("s1", "ui_event", {
                "type": "llm_response",
                "content": "response",
                "react_iter": 1,
            })
            reasoning = mirror.append("s1", "ui_event", {
                "type": "llm_reasoning",
                "content": "reasoning",
                "react_iter": 1,
            })
            projection = RuntimeUiProjection(tmp)

            events = projection.read_ui_events("s1")
            page = projection.read_ui_page("s1", turns=1)
            index = projection._read_or_build_ui_index("s1")

            self.assertEqual(
                [(event["type"], event.get("tool")) for event in events[1:]],
                [
                    ("llm_reasoning", None),
                    ("llm_response", None),
                    ("tool_call", "first"),
                    ("tool_call", "second"),
                ],
            )
            expected_seqs = [reasoning.seq, response.seq, first_tool.seq, second_tool.seq]
            self.assertEqual([event["runtime_seq"] for event in events[1:]], expected_seqs)
            self.assertEqual([event["runtime_seq"] for event in page["events"][1:]], expected_seqs)
            self.assertEqual(index["runtime_seqs"][1:], expected_seqs)

    def test_incremental_projection_repairs_inverted_process_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            first = mirror.mirror_ui_event("s1", {"type": "user", "content": "question"})
            mirror.append("s1", "tool_started", {
                "type": "tool_call",
                "tool": "shell",
                "react_iter": 2,
            })
            mirror.append("s1", "ui_event", {
                "type": "llm_response",
                "content": "response",
                "react_iter": 2,
            })
            mirror.append("s1", "ui_event", {
                "type": "llm_reasoning",
                "content": "reasoning",
                "react_iter": 2,
            })

            page = RuntimeUiProjection(tmp).read_ui_after_runtime_seq(
                "s1", after_runtime_seq=first.seq
            )

            self.assertFalse(page["requires_reprojection"])
            self.assertEqual(
                [event["type"] for event in page["events"]],
                ["llm_reasoning", "llm_response", "tool_call"],
            )

    def test_restarted_run_keeps_existing_ui_indices_and_run_scopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "question"})
            mirror.mirror_run_started("s1", "run-old")
            old_first = mirror.append("s1", "ui_event", {
                "type": "llm_reasoning", "content": "old first", "react_iter": 1,
            })
            old_second = mirror.append("s1", "ui_event", {
                "type": "llm_reasoning", "content": "old second", "react_iter": 2,
            })
            mirror.append("s1", "interaction_requested", {"interaction_id": "q1"}, run_id="run-old")
            mirror.mirror_run_interrupted("s1", "run-old", {"reason": "no_local_activity"})
            mirror.append("s1", "interaction_resolved", {"interaction_id": "q1"}, run_id="run-old")
            projection = RuntimeUiProjection(tmp)
            before = projection.read_ui_events("s1")

            mirror.mirror_run_started("s1", "run-recovered")
            new_first = mirror.append("s1", "ui_event", {
                "type": "llm_reasoning", "content": "new first", "react_iter": 1,
            })
            new_response = mirror.append("s1", "ui_event", {
                "type": "llm_response", "content": "new response", "react_iter": 1,
            })
            after = projection.read_ui_events("s1")
            tail = projection.read_ui_page("s1", after_index=len(before) - 1)
            recent = projection.read_ui_page("s1", turns=1)
            live_tail = projection.read_ui_after_runtime_seq(
                "s1", after_runtime_seq=before[-1]["runtime_seq"]
            )
            index = projection._read_or_build_ui_index("s1")

            self.assertEqual(
                [event["runtime_seq"] for event in after[:len(before)]],
                [event["runtime_seq"] for event in before],
            )
            self.assertEqual(
                [event["runtime_seq"] for event in tail["events"]],
                [new_first.seq, new_response.seq],
            )
            self.assertEqual(
                [event["runtime_seq"] for event in recent["events"]],
                [event["runtime_seq"] for event in after],
            )
            self.assertEqual(
                [event["run_id"] for event in recent["events"][-2:]],
                ["run-recovered", "run-recovered"],
            )
            self.assertEqual(
                [event["run_id"] for event in live_tail["events"]],
                ["run-recovered", "run-recovered"],
            )
            self.assertEqual(index["runtime_seqs"], [event["runtime_seq"] for event in after])
            self.assertEqual(
                [event["run_id"] for event in after if event["runtime_seq"] in {old_first.seq, old_second.seq, new_first.seq, new_response.seq}],
                ["run-old", "run-old", "run-recovered", "run-recovered"],
            )

    def test_restarted_run_without_interaction_does_not_merge_equal_iterations(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "question"})
            mirror.mirror_run_started("s1", "run-old")
            old_response = mirror.append("s1", "ui_event", {
                "type": "llm_response", "content": "old", "react_iter": 1,
            })
            mirror.mirror_run_interrupted("s1", "run-old", {"reason": "restart"})
            mirror.mirror_run_started("s1", "run-new")
            new_reasoning = mirror.append("s1", "ui_event", {
                "type": "llm_reasoning", "content": "new", "react_iter": 1,
            })

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual(
                [event["runtime_seq"] for event in events[1:]],
                [old_response.seq, new_reasoning.seq],
            )

    def test_ui_index_rebuilds_when_late_llm_row_must_precede_indexed_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "question"})
            tool = mirror.append("s1", "tool_started", {
                "type": "tool_call",
                "tool": "shell",
                "react_iter": 1,
            })
            projection = RuntimeUiProjection(tmp)
            initial = projection._read_or_build_ui_index("s1")
            self.assertEqual(initial["runtime_seqs"][-1], tool.seq)

            response = mirror.append("s1", "ui_event", {
                "type": "llm_response",
                "content": "late response",
                "react_iter": 1,
            })
            repaired = projection._read_or_build_ui_index("s1")

            self.assertEqual(repaired["runtime_seqs"][-2:], [response.seq, tool.seq])

    def test_index_based_history_op_targets_normalized_react_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "question"})
            mirror.append("s1", "tool_started", {
                "type": "tool_call",
                "tool": "shell",
                "react_iter": 1,
            })
            response = mirror.append("s1", "ui_event", {
                "type": "llm_response",
                "content": "response",
                "react_iter": 1,
            })
            mirror.append("s1", "visible_range_changed", {
                "to_ui_index": 2,
                "reason": "test normalized prefix",
            })

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual([event["type"] for event in events], ["user", "llm_response"])
            self.assertEqual(events[-1]["runtime_seq"], response.seq)

    def test_backfills_legacy_events_when_runtime_log_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            projection = RuntimeUiProjection(tmp)
            count = projection.ensure_backfilled_from_legacy("s1", [
                {"type": "user", "content": "hello"},
                {"type": "validate_final", "result": "PASS"},
                {"type": "final", "content": "done"},
            ])

            events = projection.read_ui_events("s1")

            self.assertEqual(count, 3)
            self.assertEqual([ev["type"] for ev in events], ["user", "validate_final", "final"])

    def test_read_ui_events_backfills_with_loader(self):
        with tempfile.TemporaryDirectory() as tmp:
            projection = RuntimeUiProjection(tmp)

            events = projection.read_ui_events("s1", legacy_loader=lambda: [
                {"type": "user", "content": "hello"},
                {"type": "final", "content": "done"},
            ])

            self.assertEqual([ev["type"] for ev in events], ["user", "final"])
            self.assertFalse(projection.needs_legacy_backfill("s1"))

    def test_read_ui_events_does_not_replace_partial_runtime_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "partial"})
            projection = RuntimeUiProjection(tmp)

            events = projection.read_ui_events("s1", legacy_loader=lambda: [
                {"type": "user", "content": "legacy user"},
                {"type": "status", "content": "legacy status"},
                {"type": "final", "content": "legacy final"},
            ])

            self.assertEqual([ev["content"] for ev in events], ["partial"])
            self.assertEqual(len(projection.read_ui_events_fast("s1")), 1)

    def test_read_ui_events_does_not_replace_expanded_runtime_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "duplicate user"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "duplicate final"})
            projection = RuntimeUiProjection(tmp)

            events = projection.read_ui_events("s1", legacy_loader=lambda: [
                {"type": "user", "content": "legacy user"},
            ])

            self.assertEqual(len(events), 2)
            self.assertEqual([ev["content"] for ev in events], ["duplicate user", "duplicate final"])

    def test_sync_from_legacy_reports_v2_ahead_without_replacing(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "legacy user"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "runtime tail"})
            projection = RuntimeUiProjection(tmp)

            result = projection.sync_from_legacy_if_needed("s1", lambda: [
                {"type": "user", "content": "legacy user"},
            ])

            self.assertEqual(result["action"], "v2_ahead")
            self.assertEqual(result["written"], 0)
            self.assertEqual([ev["content"] for ev in projection.read_ui_events_fast("s1")], [
                "legacy user",
                "runtime tail",
            ])

    def test_sync_from_legacy_reports_mismatch_without_replacing(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "runtime"})
            projection = RuntimeUiProjection(tmp)

            result = projection.sync_from_legacy_if_needed("s1", lambda: [
                {"type": "user", "content": "legacy"},
            ])

            self.assertEqual(result["action"], "mismatch")
            self.assertEqual(result["written"], 0)
            self.assertEqual([ev["content"] for ev in projection.read_ui_events_fast("s1")], ["runtime"])

    def test_pages_by_turns_from_runtime_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            for index in range(4):
                mirror.mirror_ui_event("s1", {"type": "user", "content": f"u{index}"})
                mirror.mirror_ui_event("s1", {"type": "final", "content": f"a{index}"})

            page = RuntimeUiProjection(tmp).read_ui_page("s1", turns=2)

            self.assertEqual(page["total"], 8)
            self.assertTrue(page["has_older"])
            self.assertEqual([ev["content"] for ev in page["events"]], ["u2", "a2", "u3", "a3"])

    def test_event_budget_moves_start_only_to_a_complete_turn_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            for turn, process_count in enumerate((10, 6, 1, 0)):
                mirror.mirror_ui_event("s1", {"type": "user", "content": f"u{turn}"})
                for index in range(process_count):
                    mirror.mirror_ui_event(
                        "s1",
                        {"type": "status", "content": f"p{turn}-{index}"},
                    )
                mirror.mirror_ui_event("s1", {"type": "final", "content": f"a{turn}"})

            page = RuntimeUiProjection(tmp).read_ui_page(
                "s1",
                turns=5,
                event_budget=5,
            )

            self.assertEqual(page["total"], 25)
            self.assertEqual(page["requested_range_start"], 0)
            self.assertEqual(page["range_start"], 20)
            self.assertTrue(page["event_budget_applied"])
            self.assertTrue(page["has_older"])
            self.assertEqual(
                [event["content"] for event in page["events"]],
                ["u2", "p2-0", "a2", "u3", "a3"],
            )

    def test_tail_page_does_not_drop_dense_process_events_inside_recent_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "older"})
            mirror.mirror_ui_event("s1", {"type": "status", "content": "older process"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "older answer"})
            mirror.mirror_ui_event("s1", {"type": "user", "content": "dense"})
            for index in range(650):
                mirror.mirror_ui_event("s1", {"type": "status", "content": f"process {index}"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "dense answer"})

            page = RuntimeUiProjection(tmp).read_ui_page("s1", turns=1, event_budget=500)

            self.assertEqual(page["total"], 655)
            self.assertEqual(page["range_start"], 3)
            self.assertEqual(page["range_end"], 655)
            self.assertTrue(page["has_older"])
            self.assertEqual(len(page["events"]), 652)
            self.assertEqual(page["events"][0]["content"], "dense")
            self.assertEqual(page["events"][1]["content"], "process 0")
            self.assertEqual(page["events"][-1]["content"], "dense answer")

    def test_tail_window_can_align_back_to_the_owning_user_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "older"})
            mirror.mirror_ui_event("s1", {"type": "status", "content": "older process"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "older answer"})
            mirror.mirror_ui_event("s1", {"type": "user", "content": "dense"})
            for index in range(300):
                mirror.mirror_ui_event("s1", {"type": "status", "content": f"process {index}"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "dense answer"})
            projection = RuntimeUiProjection(tmp)

            # Default tail paging is unchanged: it still returns a raw window.
            raw_tail = projection.read_ui_page("s1", limit=200)
            self.assertGreater(raw_tail["range_start"], 3)
            self.assertFalse(raw_tail["turn_aligned"])
            self.assertFalse(any(event["type"] == "user" for event in raw_tail["events"]))

            # Initial-screen callers can ask for the owning user row; the
            # dense turn is kept whole even though it exceeds the 200 cap.
            page = projection.read_ui_page("s1", limit=200, align_to_turn=True)
            self.assertEqual(page["range_start"], 3)
            self.assertTrue(page["turn_aligned"])
            self.assertEqual(page["alignment_kind"], "user")
            self.assertEqual(page["requested_range_start"], 105)
            self.assertEqual(len(page["events"]), 302)
            self.assertEqual(page["events"][0]["content"], "dense")
            self.assertEqual(page["events"][-1]["content"], "dense answer")

            # A window already starting at a user row must not rewind another turn.
            whole = projection.read_ui_page("s1", limit=1000, align_to_turn=True)
            self.assertEqual(whole["range_start"], 0)
            self.assertFalse(whole["turn_aligned"])

    def test_tail_window_prefers_the_next_user_row_when_one_is_in_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "older"})
            for index in range(140):
                mirror.mirror_ui_event("s1", {"type": "status", "content": f"older {index}"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "older answer"})
            mirror.mirror_ui_event("s1", {"type": "user", "content": "next"})
            for index in range(100):
                mirror.mirror_ui_event("s1", {"type": "status", "content": f"next {index}"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "next answer"})
            projection = RuntimeUiProjection(tmp)

            raw_tail = projection.read_ui_page("s1", limit=200)
            self.assertEqual(raw_tail["range_start"], 44)
            self.assertIn("older answer", [event["content"] for event in raw_tail["events"]])

            page = projection.read_ui_page("s1", limit=200, align_to_turn=True)
            self.assertEqual(page["range_start"], 142)
            self.assertTrue(page["turn_aligned"])
            self.assertEqual(page["events"][0]["content"], "next")
            self.assertEqual(page["events"][-1]["content"], "next answer")
            self.assertEqual(len(page["events"]), 102)

            # Older-page requests can opt into the same alignment; the
            # returned range still ends exactly at the requested cursor.
            older = projection.read_ui_page("s1", limit=100, before_index=142, align_to_turn=True)
            self.assertEqual(older["range_start"], 0)
            self.assertEqual(older["range_end"], 142)
            self.assertEqual(older["events"][0]["content"], "older")

    def test_tail_window_keeps_a_goal_continuation_run_without_a_user_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.append("s1", "run_started", {}, run_id="goal-run-1")
            mirror.append("s1", "message_user", {"content": "goal prompt"}, run_id="goal-run-1")
            mirror.append("s1", "message_assistant_final", {"content": "step one"}, run_id="goal-run-1")
            mirror.append("s1", "run_finished", {}, run_id="goal-run-1")
            mirror.append("s1", "run_started", {}, run_id="goal-run-2")
            for index in range(300):
                mirror.append(
                    "s1", "ui_event",
                    {"type": "status", "content": f"goal step {index}"},
                    run_id="goal-run-2",
                )
            mirror.append("s1", "message_assistant_final", {"content": "goal done"}, run_id="goal-run-2")
            projection = RuntimeUiProjection(tmp)

            page = projection.read_ui_page("s1", limit=200, align_to_turn=True)

            # A Goal continuation starts a new run without a user row. Keep
            # that run's first row instead of rewinding to the goal prompt
            # (which would load the entire goal history).
            self.assertEqual(page["range_start"], 2)
            self.assertEqual(page["range_end"], 303)
            self.assertEqual(len(page["events"]), 301)
            self.assertEqual(page["events"][0]["type"], "status")
            self.assertEqual(page["events"][0]["content"], "goal step 0")
            self.assertFalse(any(event["type"] == "user" for event in page["events"]))
            self.assertEqual(page["events"][-1]["content"], "goal done")
            self.assertEqual(page["alignment_kind"], "run")

            exact = projection.read_ui_page("s1", limit=301, align_to_turn=True)
            self.assertEqual(exact["range_start"], 2)
            self.assertFalse(exact["turn_aligned"])
            self.assertEqual(exact["alignment_kind"], "run")

    def test_recovery_keeps_unanswered_question_across_index_updates_and_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            projection = RuntimeUiProjection(tmp)
            mirror.append("s", "message_user", {"content": "older"}, run_id="old")
            mirror.append("s", "message_assistant_final", {"content": "answered"}, run_id="old")
            mirror.append("s", "message_user", {"content": "resume me"}, run_id="original")
            mirror.append("s", "ui_event", {"type": "status", "content": "working"}, run_id="original")
            mirror.append("s", "run_interrupted", {"reason": "process_restart"}, run_id="original")
            projection.read_ui_page("s", limit=1)
            for run in ("one", "two"):
                mirror.append("s", "run_started", {"continuation_source": "recovery"}, run_id=run)
                # A checkpoint between run_started and the first visible row
                # must retain the source, even for opaque control run IDs.
                projection.read_ui_page("s", limit=1)
                mirror.append("s", "ui_event", {"type": "status", "content": run}, run_id=run)
                if run == "one":
                    mirror.append("s", "run_interrupted", {"reason": "process_restart"}, run_id=run)
            mirror.append("s", "message_assistant_final", {"content": "done"}, run_id="two")

            def check_page(**kwargs):
                page = projection.read_ui_page("s", limit=1, align_to_turn=True, **kwargs)
                self.assertEqual(page["range_start"], 2)
                self.assertEqual(page["alignment_kind"], "user")
                self.assertEqual(page["events"][0]["content"], "resume me")
                self.assertEqual(page["events"][-1]["content"], "done")

            diagnostics = {}
            check_page(diagnostics=diagnostics)
            self.assertEqual(diagnostics["index"], "extended")
            check_page(legacy_loader=lambda: [])
            mirror.append("s", "legacy_truncate_observed", {"new_event_count": 7})
            check_page()
            projection.invalidate_cache("s")
            check_page()
            # A compacted baseline no longer has run_started facts.
            baseline = projection.read_ui_events("s")
            mirror.append("s", "runtime_snapshot_compacted", {"ui_events": baseline})
            check_page()

    def test_recovery_boundaries_respect_answers_workflows_and_older_cursors(self):
        page = RuntimeUiProjection._page_events
        events = [
            {"type": "user", "run_id": "original"},
            {"type": "status", "run_id": "original"},
            *[{"type": "status", "run_id": "react-recovery-old"} for _ in range(201)],
            {"type": "user", "run_id": "new"},
        ]
        for limit in (200, 201):
            older = page(events, before_index=203, limit=limit, align_to_turn=True)
            self.assertEqual((older["range_start"], older["range_end"]), (0, 203))
            self.assertEqual(older["alignment_kind"], "user")
        self.assertEqual(page(events, limit=200, align_to_turn=True)["range_start"], 203)
        self.assertEqual(page(events, before_index=203, limit=200)["range_start"], 3)
        for boundary in ({"type": "final", "run_id": "original"},
                         {"type": "status", "run_id": "goal", "continuation_source": "agent-goal"}):
            events[1] = boundary
            older = page(events, before_index=203, limit=200, align_to_turn=True)
            self.assertEqual(older["range_start"], 2)
            self.assertEqual(older["alignment_kind"], "run")

    def test_pages_by_turns_backfill_when_runtime_projection_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            projection = RuntimeUiProjection(tmp)

            page = projection.read_ui_page(
                "s1",
                turns=2,
                legacy_loader=lambda: [
                    {"type": "user", "content": "u0"},
                    {"type": "final", "content": "a0"},
                    {"type": "user", "content": "u1"},
                    {"type": "final", "content": "a1"},
                    {"type": "user", "content": "u2"},
                    {"type": "final", "content": "a2"},
                ],
            )

            self.assertEqual(page["total"], 6)
            self.assertEqual([ev["content"] for ev in page["events"]], ["u1", "a1", "u2", "a2"])

    def test_pages_after_ui_index_from_runtime_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            for index in range(3):
                mirror.mirror_ui_event("s1", {"type": "user", "content": f"u{index}"})
                mirror.mirror_ui_event("s1", {"type": "final", "content": f"a{index}"})

            page = RuntimeUiProjection(tmp).read_ui_page("s1", after_index=1, limit=3)

            self.assertEqual(page["total"], 6)
            self.assertEqual(page["range_start"], 2)
            self.assertEqual(page["range_end"], 5)
            self.assertTrue(page["has_newer"])
            self.assertEqual([ev["content"] for ev in page["events"]], ["u1", "a1", "u2"])

    def test_legacy_truncate_observation_limits_projected_ui_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "u1"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "a1"})
            mirror.mirror_ui_event("s1", {"type": "user", "content": "u2"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "a2"})
            mirror.append("s1", "legacy_truncate_observed", {
                "before_index": 2,
                "old_event_count": 4,
                "new_event_count": 2,
            })

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual([ev["content"] for ev in events], ["u1", "a1"])

    def test_native_visible_range_ui_index_limits_projected_ui_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "u1"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "a1"})
            mirror.mirror_ui_event("s1", {"type": "user", "content": "u2"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "a2"})
            mirror.append("s1", "visible_range_changed", {
                "to_ui_index": 2,
                "reason": "test",
            })
            projection = RuntimeUiProjection(tmp)

            events = projection.read_ui_events("s1")
            count, latest_seq = projection.count_ui_events_light("s1")
            page = projection.read_ui_page("s1", turns=2)

            self.assertEqual([ev["content"] for ev in events], ["u1", "a1"])
            self.assertEqual(count, 2)
            self.assertGreater(latest_seq, 0)
            self.assertEqual([ev["content"] for ev in page["events"]], ["u1", "a1"])

    def test_user_turns_are_available_from_projection_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "first question"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "answer"})
            mirror.mirror_ui_event("s1", {"type": "user", "content": "second question"})
            projection = RuntimeUiProjection(tmp)

            self.assertEqual(projection.read_user_turns_light("s1"), [
                {"event_index": 0, "preview": "first question"},
                {"event_index": 2, "preview": "second question"},
            ])
            index = projection._read_or_build_ui_index("s1")
            self.assertEqual(index["user_turns"], [
                {"event_index": 0, "preview": "first question"},
                {"event_index": 2, "preview": "second question"},
            ])

    def test_user_steer_stays_process_event_and_is_not_toc_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "first question"})
            mirror.mirror_ui_event("s1", {
                "type": "user_steer",
                "content": "follow up",
                "steer": True,
                "steer_id": "steer-1",
                "client_id": "client-1",
                "steer_mode": "append",
            })
            projection = RuntimeUiProjection(tmp)

            events = projection.read_ui_events("s1")

            self.assertEqual(events[1]["type"], "user_steer")
            self.assertTrue(events[1]["steer"])
            self.assertEqual(events[1]["steer_id"], "steer-1")
            self.assertEqual(events[1]["client_id"], "client-1")
            self.assertEqual(events[1]["steer_mode"], "append")
            self.assertEqual(projection.read_user_turns_light("s1"), [
                {"event_index": 0, "preview": "first question"},
            ])

    def test_maps_visible_ui_index_to_runtime_seq(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            e1 = mirror.mirror_ui_event("s1", {"type": "user", "content": "u1"})
            e2 = mirror.mirror_ui_event("s1", {"type": "final", "content": "a1"})
            mirror.mirror_ui_event("s1", {"type": "user", "content": "u2"})
            mirror.append("s1", "visible_range_changed", {
                "to_ui_index": 2,
                "reason": "test",
            })
            projection = RuntimeUiProjection(tmp)

            self.assertEqual(projection.ui_index_to_runtime_seq("s1", 0), e1.seq)
            self.assertEqual(projection.ui_index_to_runtime_seq("s1", 1), e2.seq)
            self.assertIsNone(projection.ui_index_to_runtime_seq("s1", 2))
            self.assertEqual(projection.runtime_seq_to_ui_end_index("s1", e1.seq), 1)
            self.assertEqual(projection.runtime_seq_to_ui_end_index("s1", e2.seq), 2)
            self.assertIsNone(projection.runtime_seq_to_ui_end_index("s1", 3))

    def test_visible_index_mapping_respects_deleted_and_rewritten_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            e1 = mirror.mirror_ui_event("s1", {"type": "user", "content": "u1"})
            e2 = mirror.mirror_ui_event("s1", {"type": "final", "content": "a1"})
            e3 = mirror.mirror_ui_event("s1", {"type": "user", "content": "u2"})
            ops = RuntimeHistoryOps(tmp)
            deleted = ops.delete_message("s1", e1.seq)
            rewritten = ops.rewrite_message("s1", e3.seq, "u2-new")
            projection = RuntimeUiProjection(tmp)

            events = projection.read_ui_events("s1")
            count, latest_seq = projection.count_ui_events_light("s1")
            index = projection._read_or_build_ui_index("s1")

            self.assertEqual([ev["content"] for ev in events], ["a1", "u2-new"])
            self.assertEqual(projection.ui_index_to_runtime_seq("s1", 0), e2.seq)
            self.assertEqual(projection.ui_index_to_runtime_seq("s1", 1), e3.seq)
            self.assertIsNone(projection.runtime_seq_to_ui_end_index("s1", e1.seq))
            self.assertEqual(projection.runtime_seq_to_ui_end_index("s1", e3.seq), 2)
            self.assertEqual(projection.previous_visible_runtime_seq_before("s1", e3.seq), e2.seq)
            self.assertEqual(count, 2)
            self.assertEqual(latest_seq, 0)
            self.assertEqual(index["user_turns"], [{"event_index": 1, "preview": "u2-new"}])
            self.assertGreater(rewritten.seq, deleted.seq)

    def test_recent_turn_page_falls_back_to_full_projection_after_history_ops(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "u1"})
            e2 = mirror.mirror_ui_event("s1", {"type": "final", "content": "a1"})
            e3 = mirror.mirror_ui_event("s1", {"type": "user", "content": "u2"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "a2"})
            ops = RuntimeHistoryOps(tmp)
            ops.delete_message("s1", e2.seq)
            ops.rewrite_message("s1", e3.seq, "u2-new")
            projection = RuntimeUiProjection(tmp)

            page = projection.read_ui_page("s1", turns=1)

            self.assertEqual([event["content"] for event in page["events"]], ["u2-new", "a2"])
            self.assertNotIn(page.get("source"), {"runtime_v2_tail", "runtime_v2_tail_index"})

    def test_recent_turn_page_uses_seq_index_when_history_ops_are_outside_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            old_user = mirror.mirror_ui_event("s1", {"type": "user", "content": "old"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "old-answer"})
            RuntimeHistoryOps(tmp).rewrite_message("s1", old_user.seq, "old-new")
            for index in range(30):
                mirror.mirror_ui_event("s1", {"type": "user", "content": f"u{index}"})
                mirror.mirror_ui_event("s1", {"type": "final", "content": f"a{index}"})

            page = RuntimeUiProjection(tmp).read_ui_page("s1", turns=5)

            self.assertEqual(page.get("source"), "runtime_v2_ui_rows")
            self.assertEqual(page["events"][0]["content"], "u25")
            self.assertEqual(page["events"][-1]["content"], "a29")

    def test_recent_turn_page_does_not_drop_user_when_event_appends_after_index_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "keep-user"})
            mirror.mirror_ui_event("s1", {"type": "status", "content": "working"})
            projection = RuntimeUiProjection(tmp)
            index = projection._read_or_build_ui_index("s1")
            self.assertEqual(index["total"], 2)

            # Row-store pages no longer fetch facts by seq; the append now lands
            # while the published rows are being materialized.
            from app.runtime_v2.ui_row_store import UiRowStore
            original_row_read = UiRowStore.read
            appended = False

            def append_during_row_read(store, files, locations):
                nonlocal appended
                if not appended:
                    appended = True
                    mirror.mirror_ui_event("s1", {"type": "llm_response", "content": "new-tail"})
                return original_row_read(store, files, locations)

            UiRowStore.read = append_during_row_read
            try:
                page = projection.read_ui_page("s1", turns=50)
            finally:
                UiRowStore.read = original_row_read

            self.assertEqual(page.get("source"), "runtime_v2_ui_rows")
            self.assertEqual(page["total"], 2)
            self.assertEqual(
                [(event["type"], event["content"]) for event in page["events"]],
                [("user", "keep-user"), ("status", "working")],
            )
            self.assertEqual(
                [event["content"] for event in projection.read_ui_events("s1")],
                ["keep-user", "working", "new-tail"],
            )

    def test_live_runtime_seq_projection_reads_only_new_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            first = mirror.mirror_ui_event("s1", {"type": "user", "content": "u1"})
            mirror.append("s1", "run_heartbeat", {}, run_id="r1")
            mirror.mirror_ui_event("s1", {"type": "final", "content": "a1"})

            page = RuntimeUiProjection(tmp).read_ui_after_runtime_seq(
                "s1",
                after_runtime_seq=first.seq,
            )

            self.assertFalse(page["requires_reprojection"])
            self.assertEqual([event["content"] for event in page["events"]], ["a1"])
            self.assertEqual(page["last_runtime_seq"], 3)

    def test_projected_ui_events_include_runtime_seq(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            e1 = mirror.mirror_ui_event("s1", {"type": "user", "content": "u1"})
            e2 = mirror.mirror_ui_event("s1", {"type": "final", "content": "a1"})

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual(events[0]["runtime_seq"], e1.seq)
            self.assertEqual(events[0]["runtime_event_type"], "message_user")
            self.assertEqual(events[1]["runtime_seq"], e2.seq)
            self.assertEqual(events[1]["runtime_event_type"], "message_assistant_final")

    def test_visible_range_to_seq_limits_projected_ui_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            e1 = mirror.mirror_ui_event("s1", {"type": "user", "content": "u1"})
            e2 = mirror.mirror_ui_event("s1", {"type": "final", "content": "a1"})
            e3 = mirror.mirror_ui_event("s1", {"type": "user", "content": "u2"})
            mirror.mirror_ui_event("s1", {"type": "final", "content": "a2"})
            mirror.append("s1", "visible_range_changed", {
                "to_seq": e2.seq,
                "reason": "test",
            })
            projection = RuntimeUiProjection(tmp)

            events = projection.read_ui_events("s1")
            count, latest_seq = projection.count_ui_events_light("s1")

            self.assertEqual([ev["content"] for ev in events], ["u1", "a1"])
            self.assertEqual(count, 2)
            self.assertGreater(latest_seq, e3.seq)
            self.assertEqual(projection.previous_visible_runtime_seq_before("s1", e1.seq), 0)
            self.assertEqual(projection.previous_visible_runtime_seq_before("s1", e2.seq), e1.seq)
            self.assertIsNone(projection.previous_visible_runtime_seq_before("s1", e3.seq))

    def test_backfills_when_runtime_log_has_only_history_ops(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.append("branch", "history_branch_created", {
                "source_session_id": "source",
                "branch_from_seq": 2,
            })
            projection = RuntimeUiProjection(tmp)
            count = projection.ensure_backfilled_from_legacy("branch", [
                {"type": "user", "content": "u1"},
                {"type": "final", "content": "a1"},
            ])

            events = projection.read_ui_events("branch")

            self.assertEqual(count, 2)
            self.assertEqual([ev["content"] for ev in events], ["u1", "a1"])

    def test_does_not_backfill_when_runtime_has_projectable_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "runtime"})
            projection = RuntimeUiProjection(tmp)

            self.assertFalse(projection.needs_legacy_backfill("s1"))
            count = projection.ensure_backfilled_from_legacy("s1", [
                {"type": "user", "content": "legacy"},
            ])

            events = projection.read_ui_events("s1")

            self.assertEqual(count, 0)
            self.assertEqual([ev["content"] for ev in events], ["runtime"])

    def test_ui_projection_cache_invalidates_when_log_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            projection = RuntimeUiProjection(tmp)
            mirror.mirror_ui_event("s1", {"type": "user", "content": "first"})

            first = projection.read_ui_events_fast("s1")
            mirror.mirror_ui_event("s1", {"type": "final", "content": "second"})
            second = projection.read_ui_events_fast("s1")

            self.assertEqual([ev["content"] for ev in first], ["first"])
            self.assertEqual([ev["content"] for ev in second], ["first", "second"])

    def test_hydrates_blob_refs_for_large_tool_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref = BlobStore(f"{tmp}/s1").put_text("large result")
            mirror = RuntimeMirror(tmp)
            mirror.append("s1", "tool_finished", {
                "type": "tool_call",
                "tool": "read_file",
                "result_ref": ref,
            })

            events = RuntimeUiProjection(tmp).read_ui_events("s1")

            self.assertEqual(events[0]["result"], "large result")

    def test_legacy_branch_normalizes_stale_source_process_group_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.append("legacy_branch", "history_branch_created", {
                "source_session_id": "source",
                "branch_from_seq": 7315,
                "name": "(1)legacy",
            })
            u1 = mirror.append("legacy_branch", "message_user", {
                "content": "q1",
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 7271,
            })
            mirror.append("legacy_branch", "ui_event", {
                "type": "status",
                "content": "New Agent Loop Start",
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 7272,
            })
            r1 = mirror.append("legacy_branch", "ui_event", {
                "type": "llm_reasoning",
                "content": "thinking",
                "execution_id": "run-1:reasoning:1:0",
                "process_group_id": "turn:7271",
                "execution_runtime_seq": 7303,
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 7304,
            })
            a1 = mirror.append("legacy_branch", "ui_event", {
                "type": "approval_requested",
                "approval_id": "appr-1",
                "process_group_id": "turn:7271",
                "turn_id": "7271",
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 7305,
            })
            f1 = mirror.append("legacy_branch", "message_assistant_final", {
                "content": "a1",
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 7312,
            })
            bg1 = mirror.append("legacy_branch", "tool_finished", {
                "type": "tool_call",
                "tool": "bg",
                "result": "ok",
                "execution_id": "run-1:tool:2:0",
                "process_group_id": "after-final:7312",
                "execution_runtime_seq": 7314,
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 7315,
            })
            # New local turn appended after branching must keep its own local group id.
            u2 = mirror.append("legacy_branch", "message_user", {"content": "q2"})
            r2 = mirror.append("legacy_branch", "ui_event", {
                "type": "llm_reasoning",
                "content": "local thinking",
                "execution_id": "run-2:reasoning:1:0",
                "process_group_id": f"turn:{u2.seq}",
                "execution_runtime_seq": u2.seq + 1,
            })

            projection = RuntimeUiProjection(tmp)
            full_events = projection.read_ui_events("legacy_branch")
            page_events = projection.read_ui_page("legacy_branch", turns=10)["events"]
            direct_events = RuntimeUiProjection.events_to_ui(mirror.event_log.read_all("legacy_branch"))

            for rows in (full_events, page_events, direct_events):
                by_seq = {ev["runtime_seq"]: ev for ev in rows}
                self.assertEqual(by_seq[r1.seq]["process_group_id"], f"turn:{u1.seq}")
                self.assertEqual(by_seq[r1.seq]["execution_runtime_seq"], r1.seq)
                self.assertEqual(by_seq[a1.seq]["process_group_id"], f"turn:{u1.seq}")
                self.assertEqual(by_seq[a1.seq]["turn_id"], str(u1.seq))
                self.assertEqual(by_seq[bg1.seq]["process_group_id"], f"after-final:{f1.seq}")
                self.assertEqual(by_seq[r2.seq]["process_group_id"], f"turn:{u2.seq}")

    def test_remapped_branch_is_not_double_remapped_on_seq_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror = RuntimeMirror(tmp)
            mirror.append("remapped_branch", "history_branch_created", {
                "source_session_id": "source",
                "branch_from_seq": 50,
                "process_groups_remapped": True,
            })
            # Turn 1 had source seq 4 (which collides with Turn 2's local seq 4!).
            mirror.append("remapped_branch", "message_user", {
                "content": "q1",
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 4,
            })
            mirror.append("remapped_branch", "message_assistant_final", {
                "content": "a1",
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 10,
            })
            u2 = mirror.append("remapped_branch", "message_user", {
                "content": "q2",
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 40,
            })
            self.assertEqual(u2.seq, 4)
            r2 = mirror.append("remapped_branch", "ui_event", {
                "type": "llm_reasoning",
                "content": "turn2 reasoning",
                "execution_id": "run-2:reasoning:1:0",
                "process_group_id": "turn:4",
                "branch_source_session_id": "source",
                "branch_source_runtime_seq": 45,
            })

            events = RuntimeUiProjection(tmp).read_ui_events("remapped_branch")
            by_seq = {ev["runtime_seq"]: ev for ev in events}
            self.assertEqual(by_seq[r2.seq]["process_group_id"], "turn:4")


if __name__ == "__main__":
    unittest.main()
