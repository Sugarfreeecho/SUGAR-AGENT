/**
 * A failure dot must disappear once the server snapshot resolves the failure,
 * while a proven-stale HTTP snapshot must never erase a newer confirmed
 * failure. Leaked metadata mutations and post-restart revision floors must also
 * expire instead of blocking snapshots forever.
 *
 * Run: node tests/session-red-dot-state.test.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const storeSource = readFileSync(new URL('../src/app/state/session-store.js', import.meta.url), 'utf8');
const storeContext = vm.createContext({
    console,
    Date,
    localStorage: { getItem: () => null, setItem: () => {} },
});
vm.runInContext(`${storeSource}\nthis.sessionStore = sessionStore;`, storeContext);
const store = storeContext.sessionStore;

// 1. Ambiguous versionless merge: a failure the incoming snapshot no longer
// asserts must not be resurrected, and an incoming unread success keeps green.
const cleared = store.inheritUnreadResult(
    { id: 's1', unread_result: false, unread_result_status: 'success' },
    { id: 's1', unread_result: true, unread_result_status: 'failed', unread_result_run_id: 'run-old' },
    { preserveFailed: false }
);
assert.equal(cleared.unread_result_status, undefined, 'ambiguous read success must drop the stale failure');
assert.equal(cleared.unread_result, false, 'ambiguous read success must not keep the unread failure flag');

const unreadGreen = store.inheritUnreadResult(
    { id: 's1b', unread_result: true, unread_result_status: 'success', unread_result_run_id: 'run-new' },
    { id: 's1b', unread_result: true, unread_result_status: 'failed', unread_result_run_id: 'run-old' },
    { preserveFailed: false }
);
assert.equal(unreadGreen.unread_result, true, 'ambiguous unread success must preserve the green dot');
assert.equal(unreadGreen.unread_result_status, 'success', 'ambiguous unread success must keep success status');

// 2. Proven-stale merge (default preserveFailed=true) MUST preserve a newer failure.
const preserved = store.inheritUnreadResult(
    { id: 's2a', unread_result: true, unread_result_status: 'success', unread_result_run_order: 4 },
    { id: 's2a', unread_result: true, unread_result_status: 'failed', unread_result_run_id: 'run-5', unread_result_run_order: 5 }
);
assert.equal(preserved.unread_result_status, 'failed', 'a proven-stale success snapshot must not erase a newer failure');
assert.equal(preserved.unread_result_run_id, 'run-5', 'the newer failed run id must be preserved');

// 3. An explicit failure snapshot still wins even when preserveFailed is false.
const kept = store.inheritUnreadResult(
    { id: 's2', unread_result: true, unread_result_status: 'failed' },
    { id: 's2', unread_result: true, unread_result_status: 'failed', unread_result_run_id: 'run-x' },
    { preserveFailed: false }
);
assert.equal(kept.unread_result_status, 'failed', 'an explicit failure snapshot must still keep the failure');

// 4. Leaked metadata mutations (with or without timestamps) and stale
// post-restart revision floors expire instead of rejecting snapshots forever.
const token = store.beginMetadataMutation();
assert.equal(store.shouldAcceptSnapshot({}), false, 'a fresh mutation still defers snapshots');
store.metadataMutationStartedAt.set(token, Date.now() - 60000);
assert.equal(store.shouldAcceptSnapshot({}), true, 'an expired mutation must not block snapshots');

store.pendingMetadataMutations.add(9999);
assert.equal(store.shouldAcceptSnapshot({}), true, 'a timestamp-less leaked mutation must also expire');

const commitToken = store.beginMetadataMutation();
store.commitMetadataMutation(commitToken, 50);
assert.equal(store.shouldAcceptSnapshot({ state_revision: 1 }), false, 'a fresh revision floor rejects older snapshots');
store.committedStateRevisionFloorSetAt = Date.now() - 60000;
assert.equal(store.shouldAcceptSnapshot({ state_revision: 1 }), true, 'an expired revision floor must not freeze post-restart polling');

// 5. Reconcile with real confirmed history: older generation keeps failure,
// newer generation clears it, and versionless-on-versionless resolves to server.
store.recordConfirmedResult('s3', 'run-old', 'failed', 5);
const prevFailed = {
    id: 's3',
    unread_result: true,
    unread_result_status: 'failed',
    unread_result_run_id: 'run-old',
    unread_result_run_order: 5,
};
const staleOrder = store.reconcileSessionUnreadResult(
    {
        id: 's3',
        unread_result: true,
        unread_result_status: 'success',
        unread_result_run_id: 'run-older',
        unread_result_run_order: 4,
    },
    prevFailed
);
assert.equal(staleOrder.unread_result_status, 'failed', 'an older server generation must not erase a newer failure');
assert.equal(staleOrder.unread_result_run_order, 5);

const reconciled = store.reconcileSessionUnreadResult(
    {
        id: 's3',
        unread_result: false,
        unread_result_status: 'success',
        unread_result_run_id: 'run-new',
        unread_result_run_order: 9,
    },
    prevFailed
);
assert.equal(reconciled.unread_result_status, 'success', 'a newer server generation success must clear the failure');

store.recordConfirmedResult('s3-legacy', 'run-legacy-fail', 'failed', 0);
const legacyCleared = store.reconcileSessionUnreadResult(
    {
        id: 's3-legacy',
        unread_result: false,
        unread_result_status: 'success',
        unread_result_last_run_id: 'run-legacy-ok',
    },
    {
        id: 's3-legacy',
        unread_result: true,
        unread_result_status: 'failed',
        unread_result_run_id: 'run-legacy-fail',
    }
);
assert.equal(legacyCleared.unread_result_status, undefined, 'unversioned non-failed snapshot clears unversioned local failure');
assert.equal(legacyCleared.unread_result, false);

// 6. A newer run's success terminal clears the dot; the failed run's own replay
// and a runless success competing against an identified failure do not.
const sharedSource = readFileSync(
    new URL('../src/app/modules/shared-state-and-dialogs.js', import.meta.url),
    'utf8'
);
const start = sharedSource.indexOf('function markSessionResultComplete(');
const end = sharedSource.indexOf('\nfunction ', start + 10);
assert.ok(start >= 0 && end > start, 'markSessionResultComplete must be findable');

function buildHarness(session) {
    const context = vm.createContext({
        console,
        Date,
        sessionUnreadClearInFlight: Object.create(null),
        sessionUnreadComplete: new Set(),
        sessionStore: {
            get: () => session,
            resolveSessionResult: (_sid, _rid, status) => status,
            recordConfirmedResult: () => 'failed',
        },
        persistSessionUnread: () => {},
        syncSessionListIndicatorClasses: () => {},
    });
    vm.runInContext(
        `${sharedSource.slice(start, end)}\nthis.markSessionResultComplete = markSessionResultComplete;`,
        context
    );
    return context;
}

const newer = { unread_result: true, unread_result_status: 'failed', unread_result_run_id: 'run-old' };
buildHarness(newer).markSessionResultComplete('s4', 'success', 'run-new', 9);
assert.equal(newer.unread_result_status, 'success', "a newer run's success must clear the failure");

const replay = { unread_result: true, unread_result_status: 'failed', unread_result_run_id: 'run-old' };
buildHarness(replay).markSessionResultComplete('s5', 'success', 'run-old', 5);
assert.equal(replay.unread_result_status, 'failed', 'the failed run replay must not clear the failure');

const runlessOverIdentified = { unread_result: true, unread_result_status: 'failed', unread_result_run_id: 'run-old' };
buildHarness(runlessOverIdentified).markSessionResultComplete('s6', 'success', '', 0);
assert.equal(runlessOverIdentified.unread_result_status, 'failed', 'a runless success must not clear an identified failure');

const runlessOverLegacy = { unread_result: true, unread_result_status: 'failed' };
buildHarness(runlessOverLegacy).markSessionResultComplete('s7', 'success', '', 0);
assert.equal(runlessOverLegacy.unread_result_status, 'success', 'a success may clear a legacy runless failure');

console.log('Session red-dot state: all assertions passed.');
