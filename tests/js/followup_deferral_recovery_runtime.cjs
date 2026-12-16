/**
 * 验证非 SSE 快照恢复路径与终止边界都能正确清除追问队列的 deferUntilRunEnd。
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..', '..');
const sseSource = fs.readFileSync(
  path.join(root, 'frontend/src/app/modules/sse-handling.js'),
  'utf8',
);
const reducerSource = fs.readFileSync(
  path.join(root, 'frontend/src/app/state/session-event-reducer.js'),
  'utf8',
);

const start = sseSource.indexOf('function releaseFollowupRunEndDeferral');
const end = sseSource.indexOf('function scheduleAcceptedFollowupWatch', start);
assert.ok(start >= 0 && end > start, 'missing releaseFollowupRunEndDeferral section');
const sseSection = sseSource.slice(start, end);

async function testSnapshotRecoveryReleasesRunEndDeferral() {
  const queues = {
    'bg-auto': [{ id: '1', status: '', awaitingRunEnd: true, deferUntilRunEnd: true, deferForHumanQuestion: true }],
    'bg-manual': [{ id: '2', status: '', awaitingRunEnd: false, deferUntilRunEnd: true, deferForHumanQuestion: true }],
    'bg-ask': [{ id: '3', status: '', awaitingRunEnd: true, deferUntilRunEnd: true, deferForHumanQuestion: true }],
  };
  const persisted = [];
  const rendered = [];
  const drained = [];
  const ctx = vm.createContext({
    console,
    Promise,
    Set,
    String,
    LS_FOLLOWUP_QUEUE_PREFIX: 'followup:',
    followupSnapshotRecoveryInitialized: true,
    localStorage: { length: 0, key: () => '' },
    isSessionStreamStopSuppressed: () => false,
    isSessionRunning: () => false,
    isServerStreamActive: () => false,
    pendingHumanQuestions: (sid) => (sid === 'bg-ask' ? [{ interaction_id: 'q1' }] : []),
    getFollowupQueue: (sid) => queues[sid] || [],
    persistFollowupQueue: (sid) => persisted.push(sid),
    renderFollowupQueue: (sid) => rendered.push(sid),
    syncFollowupQueueFromServer: async () => {},
    scheduleFollowupQueueDrain: (sid, delay) => drained.push([sid, delay]),
  });
  vm.runInContext(sseSection, ctx);

  ctx.recoverFollowupQueueDrainsFromSessionSnapshot(
    new Set(['bg-auto', 'bg-manual', 'bg-ask']),
    new Set(),
  );
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(queues['bg-auto'][0].deferUntilRunEnd, false, 'snapshot completion must clear deferUntilRunEnd');
  assert.equal(queues['bg-auto'][0].deferForHumanQuestion, false);
  assert.equal(queues['bg-manual'][0].deferUntilRunEnd, false, 'manual-only entry must still unlock Send now');
  assert.equal(queues['bg-ask'][0].deferUntilRunEnd, true, 'active Ask must preserve deferral');
  assert.deepEqual(drained, [['bg-auto', 0], ['bg-ask', 0]], 'only awaitingRunEnd entries should schedule drain');
  assert.ok(persisted.includes('bg-auto') && persisted.includes('bg-manual'));
  assert.ok(rendered.includes('bg-auto') && rendered.includes('bg-manual'));
}

function testSseTerminalReleasesRunEndDeferral() {
  const queue = [{ id: '1', status: '', awaitingRunEnd: true, deferUntilRunEnd: true, deferForHumanQuestion: true }];
  const persisted = [];
  const ctx = vm.createContext({
    console,
    String,
    Number,
    Object,
    currentSessionId: 's1',
    sessionStore: {
      activeRunInfoBySession: new Map(),
      confirmedResultsBySession: new Map(),
      resultIsSuperseded: () => false,
      isTerminalRun: () => false,
      markTerminalRun() {},
      get: () => null,
      clearRunFinalizing() {},
      markRunFinalizing() {},
      recordSessionMessage: () => null,
    },
    getSessionRunState: () => null,
    applyMessageEvent: () => null,
    clearSessionStreamStopSuppress() {},
    markSessionRunInactive() {},
    isGoalActiveForSession: () => false,
    sessionHasBackgroundWork: () => false,
    markSessionResultComplete() {},
    clearSessionUnreadState() {},
    pendingHumanQuestions: () => [],
    getFollowupQueue: () => queue,
    persistFollowupQueue: (sid) => persisted.push(sid),
    renderFollowupQueue() {},
  });
  vm.runInContext(sseSection, ctx);
  vm.runInContext(reducerSource, ctx);

  ctx.applySessionEvent({ type: 'run_finished', session_id: 's1', run_id: 'r1' }, { source: 'sse' });
  assert.equal(queue[0].deferUntilRunEnd, false);
  assert.equal(queue[0].deferForHumanQuestion, false);
  assert.deepEqual(persisted, ['s1']);
}

(async () => {
  await testSnapshotRecoveryReleasesRunEndDeferral();
  testSseTerminalReleasesRunEndDeferral();
  console.log('followup deferral recovery runtime: 2 scenarios passed');
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
