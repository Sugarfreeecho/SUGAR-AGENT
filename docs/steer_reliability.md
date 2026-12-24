# Agent Steer Reliability Contract

Agent steer is a durable user turn. The server stores each operation in
`steer_inbox.json` with a stable
`id`, `client_id`, `mode`, source/replacement run IDs, state, version, and timestamps.

## Delivery modes

- `interrupt` stops model generation, preserves received output and execution
  records, commits the steer, and replans. Eligible tools that already started
  continue in the background.
- `append` never requests an abort. The UI appends an optimistic follow-up row
  to the end of the active process block after server acceptance. The ReAct loop
  claims and durably commits it after all tool results are persisted or a
  no-tool model response finishes, before constructing the next model request.

Old inbox rows without `mode` normalize to `interrupt` for compatibility.
When an API caller omits the mode, the server uses `MYAGENT_STEER_MODE`
(`append` when unset or invalid). The desktop composer defaults to `interrupt`
for the main session and `append` for a child session. The browser extension
can select the mode for each message. Both modes get a follow-up model request
even if the current stream used the last available ReAct iteration.

## State transitions

| Delivery path | Typical state sequence |
| --- | --- |
| Append | `queued -> claimed -> consumed` |
| Native interrupt | `queued -> interrupting -> claimed -> consumed` |
| Replacement run | `queued -> restarting -> claimed -> consumed` |

During compaction or a non-interruptible wait, an interrupt can enter
`deferred` until the next safe point. A new run owner can resume it. Browser
recovery can assign a replacement only after local activity has stopped and
the previous owner's fence is absent or confirmed dead.

`queued`, `interrupting` and `deferred` may be cancelled. A claimed operation
cannot be withdrawn because its Runtime V2 commit may already be in progress.
Terminal records are retained in a bounded journal so retries with the same
`client_id` return the original operation without aborting another run.

The Runtime V2 `operation_id` is the steer ID. The inbox is acknowledged only
after the atomic user-turn commit succeeds. A crash after commit but before UI
delivery is recovered through Runtime V2 projection plus the steer status API.
On a duplicate commit the replacement run reloads projected history so the
next model request includes the user turn exactly once.

## Recovery API

- `POST /sessions/{session_id}/steer` queues or deduplicates an operation.
- `GET /sessions/{session_id}/steer` lists authoritative pending operations.
- `GET /sessions/{session_id}/steer/{steer_id}` returns one operation.
- `POST /sessions/{session_id}/steer/{steer_id}/recover` assigns a stable
  replacement run to an orphaned operation.
- `DELETE /sessions/{session_id}/steer` cancels only an unclaimed operation.

The browser persists a presentation queue but reconciles it with these APIs on
session activation and while an operation is accepted. Unknown status is never
treated as permission to create a new operation.

The desktop composer registers ordinary queued turns with `after_turn=true`
through `POST /sessions/{session_id}/followup_queue`. They stay in FIFO order
and wait for an answer boundary, even when their stored mode is `interrupt`.
“Send now” promotes the existing row in one inbox transaction. Only the
first promotion can signal an interrupt. A withdrawal during promotion waits
for the receipt and cancels the same operation before restoring the draft.

The browser reconciles server state before automatically sending a remaining
FIFO head. It waits until the local run, server stream, send pipeline, and
per-session dispatcher are all idle. Once that starts a new run, the remaining
rows wait for its completion boundary. Duplicate completion signals are
coalesced. A user-requested stop and its suppression window never
auto-continue the queue. Each completion boundary attempts at most one row, so a
failed request remains queued without entering an automatic retry loop.

## Run and content fencing

Each active run owns a process-local control object and a cross-process
`active_run_fence.json` token. A replacement run atomically replaces that token.
Claiming a steer and committing its user turn each check ownership under
the same session lock used to replace the fence. A superseded run releases
its outstanding claims if it loses ownership before commit. Late events,
model-history writes, and final commits from the old run are suppressed.

Native replanning uses a non-recursive outer loop. Confirmed assistant text and
completed tool results remain in history. Interrupted complete calls receive a
matching tool result containing confirmed progress and stop state. Incomplete
parameters remain execution drafts outside provider message history.

## Independent jobs on interrupt

With `execution-tools` enabled, each eligible running call transfers to a
single job owned by the current session. The foreground tool row closes with
`[已转为后台任务] <job_id>`. Its matching model message carries the same ID and
instructions to collect the result. The journal stores `background_job_id`
so live rendering and history replay show the same receipt.

For `run_shell`, the service exposes the existing process job with its PID
and buffered output intact. Exiting the old foreground caller leaves it
running. Other eligible tools finish on their original event loop and pass
their result to the service. The worker returns the foreground answer
immediately and keeps the loop and temporary inputs alive until those tools
settle. Neither path repeats the invocation. Use
`job_list`, `job_output` and `job_kill` or the execution panel to manage jobs.
Completion uses the standard job notice and idle wake mechanism. No final
output is written back to the receipt or queued as a second tool note.
Manual cancellation suppresses the wake.

Commands waiting for a workspace lease have not started and cannot transfer.
If background shell execution is forbidden, the job service refuses admission,
or a write is non-interruptible, the loop waits for a safe point. Installations
with `execution-tools` disabled retain the old in-place completion path.

## Required invariants

1. One `client_id` maps to one durable steer ID.
2. One steer ID commits at most one Runtime V2 user turn.
3. Only the active fence owner may publish or persist run output.
4. A replacement run must claim the matching steer ID and replacement run ID.
5. Missing SSE delivery must be recoverable through projection and status APIs.
6. Received output and unfinished execution artifacts are retained in Runtime V2.
7. Append mode is invisible to interruption polling and is consumed only at a
   completed ReAct boundary before the next model request.
8. Interrupt mode, request retries and replacement runs reuse the same durable
   process block. Only an ordinary user message or visible final answer defines
   a block boundary. Its durable steer event reuses the optimistic operation-keyed
   row and reserved UI index. Generation-aware rows preserve phase order.

See [execution_recovery.md](execution_recovery.md) for journal, recovery cursor
and bounded output continuation behavior.
