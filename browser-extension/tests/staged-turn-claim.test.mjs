import test from 'node:test';
import assert from 'node:assert/strict';
import {
  applyTimeline, initialTimeline, mergeLiveTurns, stageUserMessage,
  acknowledgeUserMessage, timelineFromHistory,
} from '../src/timeline.mjs';

const userTurns = state => state.turns.filter(turn => turn.user);

const receipt = { operation_id: 'local', run_id: 'control-local' };
const fact = { type: 'user', content: '好了', runtime_seq: 4, ...receipt };
const stage = () => stageUserMessage(initialTimeline('s'), 'local-client', '好了');

for (const order of ['history-first', 'receipt-first']) {
  for (const ack of [receipt, { operation_id: 'local' }]) {
    test(`history and receipt merge exactly once: ${order}, run=${!!ack.run_id}`, () => {
      const snapshot = timelineFromHistory([
        fact, { type: 'final', run_id: receipt.run_id, content: 'done', runtime_seq: 6 },
      ], 0, 's');
      const accept = state => acknowledgeUserMessage(state, 'local-client', ack);
      const merged = order === 'history-first'
        ? accept(mergeLiveTurns(snapshot, stage()))
        : mergeLiveTurns(snapshot, accept(stage()));
      const replay = applyTimeline(merged, fact, 'replayed');
      assert.equal(replay.turns.length, 1);
      assert.equal(replay.turns[0].final, 'done');
      assert.equal(replay.turns[0].status, 'succeeded');
      assert.ok(!replay.turns[0].pending);
    });
  }
}

test('another client can start and send identical text before our receipt', () => {
  let state = applyTimeline(stage(), { type: 'run_started', run_id: 'foreign' }, 'f0');
  state = applyTimeline(state, { ...fact, run_id: 'foreign', operation_id: 'other', runtime_seq: 1 }, 'f1');
  assert.equal(state.turns.filter(turn => turn.pending).length, 1);
  state = acknowledgeUserMessage(state, 'local-client', receipt);
  state = applyTimeline(state, { type: 'final', run_id: 'foreign', content: 'other reply' }, 'f2');
  state = applyTimeline(state, { type: 'run_started', run_id: receipt.run_id }, 'l1');
  state = applyTimeline(state, fact, 'l2');
  assert.deepEqual(state.turns.map(t => [t.runId, t.userIdentity, t.final]), [
    ['foreign', 'other', 'other reply'], ['control-local', 'local', ''],
  ]);
});

test('re-attaching a different live run never consumes a pending send', () => {
  const before = stageUserMessage(timelineFromHistory([fact], 0, 's'), 'second', '好了');
  const next = applyTimeline(before, { type: 'run_attached', run_id: receipt.run_id }, 'attached');
  assert.equal(next.turns.length, 2);
  assert.equal(next.turns[1].pending, true);
});

test('an early start and a late receipt retain the process and the user', () => {
  let state = applyTimeline(stage(), { type: 'run_started', run_id: receipt.run_id }, 'start');
  state = applyTimeline(state, { type: 'llm_response_delta', run_id: receipt.run_id, delta: 'early' }, 'd');
  state = acknowledgeUserMessage(state, 'local-client', receipt);
  state = applyTimeline(state, fact, 'user');
  assert.equal(state.turns.length, 1);
  assert.equal(state.turns[0].body, 'early');
  assert.equal(state.turns[0].user, '好了');
  assert.equal(state.turns[0].pending, false);
});

test('an operation-only receipt can claim an early start before the user fact', () => {
  let state = applyTimeline(stage(), { type: 'run_started', ...receipt }, 'start');
  state = acknowledgeUserMessage(state, 'local-client', { operation_id: 'local' });
  assert.equal(state.turns.length, 1);
  assert.equal(state.turns[0].status, 'running');
  assert.equal(state.turns[0].user, '好了');
  assert.ok(!state.turns[0].pending);
});

test('an operation-only fact cannot overwrite a different client’s live run', () => {
  let state = acknowledgeUserMessage(stage(), 'local-client', receipt);
  state = applyTimeline(state, { type: 'run_started', run_id: 'foreign' }, 'other');
  state = applyTimeline(state, { type: 'user', operation_id: 'local', content: '好了' }, 'local');
  assert.deepEqual(state.turns.map(t => [t.runId, t.user]), [['control-local', '好了'], ['foreign', '']]);
  assert.ok(!state.turns[0].pending);
});

test('receipt run id binds the staged turn so run_started clears 等待执行', () => {
  let state = initialTimeline('s');
  state = stageUserMessage(state, 'send-1', '好了');
  state = acknowledgeUserMessage(state, 'send-1', { operation_id: 'op1', run_id: 'control-1' });
  assert.equal(state.turns[0].pending, true);
  assert.equal(state.turns[0].runId, 'control-1');
  state = applyTimeline(state, { type: 'run_started', run_id: 'control-1', mode: 'chat' }, 'e1');
  assert.equal(state.turns.length, 1);
  assert.equal(state.turns[0].pending, false);
  assert.equal(state.turns[0].status, 'running');
  state = applyTimeline(state, { type: 'user', run_id: 'control-1', content: '好了', operation_id: 'op1' }, 'e2');
  assert.equal(state.turns.length, 1);
  assert.equal(state.turns[0].user, '好了');
});

test('a re-hydration during a send keeps a single user bubble', () => {
  let live = initialTimeline('s');
  live = applyTimeline(live, { type: 'run_started', run_id: 'old', mode: 'chat' }, 'h0');
  live = applyTimeline(live, { type: 'user', run_id: 'old', content: '旧消息', operation_id: 'op-old' }, 'h1');
  live = stageUserMessage(live, 'send-2', '好了');
  live = acknowledgeUserMessage(live, 'send-2', { operation_id: 'op2', run_id: 'control-2' });
  const snapshot = timelineFromHistory([
    { type: 'run_started', run_id: 'old', mode: 'chat' },
    { type: 'user', run_id: 'old', content: '旧消息', operation_id: 'op-old' },
    { type: 'run_started', run_id: 'control-2', mode: 'chat' },
    { type: 'user', run_id: 'control-2', content: '好了', operation_id: 'op2' },
  ], 0, 's');
  const merged = mergeLiveTurns(snapshot, live);
  assert.equal(userTurns(merged).length, 2);
  assert.deepEqual(userTurns(merged).map(turn => turn.user), ['旧消息', '好了']);
  assert.equal(merged.turns.filter(turn => turn.pending).length, 0);
});

test('a staged turn without run id never survives next to its admitted run', () => {
  let state = initialTimeline('s');
  state = stageUserMessage(state, 'send-3', '好了');
  state = acknowledgeUserMessage(state, 'send-3', { operation_id: 'op3' });
  state = applyTimeline(state, { type: 'run_started', run_id: 'control-3', mode: 'chat' }, 'e1');
  state = applyTimeline(state, { type: 'user', run_id: 'control-3', content: '好了', operation_id: 'op3' }, 'e2');
  state = applyTimeline(state, { type: 'final', run_id: 'control-3', content: '好，我刷新页面并再次触发。' }, 'e3');
  assert.equal(state.turns.length, 1);
  assert.equal(state.turns[0].pending, false);
  assert.equal(state.turns[0].user, '好了');
});

test('an unrelated queued message still keeps its own pending turn', () => {
  let state = initialTimeline('s');
  state = applyTimeline(state, { type: 'run_started', run_id: 'control-4', mode: 'chat' }, 'e0');
  state = applyTimeline(state, { type: 'user', run_id: 'control-4', content: '旧消息', operation_id: 'op-4' }, 'e1');
  state = stageUserMessage(state, 'send-5', '后来的一条');
  state = acknowledgeUserMessage(state, 'send-5', { operation_id: 'op5', run_id: 'control-5' });
  state = applyTimeline(state, { type: 'llm_response_delta', run_id: 'control-4', delta: '正文' }, 'e2');
  assert.equal(state.turns.length, 2);
  assert.equal(state.turns[1].pending, true);
  assert.equal(state.turns[1].status, 'queued');
  state = applyTimeline(state, { type: 'run_started', run_id: 'control-5', mode: 'chat' }, 'e3');
  assert.equal(state.turns[1].pending, false);
  assert.equal(state.turns[1].runId, 'control-5');
});
