const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '../..');
const sseSource = fs.readFileSync(path.join(ROOT, 'frontend/src/app/modules/sse-handling.js'), 'utf8');
const dispatchSource = fs.readFileSync(path.join(ROOT, 'frontend/src/app/modules/event-dispatch.js'), 'utf8');
const renderSource = fs.readFileSync(path.join(ROOT, 'frontend/src/app/modules/message-rendering.js'), 'utf8');
const sessionsSource = fs.readFileSync(path.join(ROOT, 'frontend/src/app/modules/session-management.js'), 'utf8');

function sliceBetween(src, startMarker, endMarker) {
  const s = src.indexOf(startMarker);
  assert(s >= 0, `missing start marker: ${startMarker}`);
  const e = src.indexOf(endMarker, s);
  assert(e > s, `missing end marker: ${endMarker}`);
  return src.slice(s, e);
}

function makeFakeElement(role, attrs = {}) {
  const dataset = {};
  const attrMap = new Map();
  const classListSet = new Set(['msg-wrap', role === 'user' ? 'msg-wrap--user' : 'msg-wrap--assistant']);
  const el = {
    dataset,
    previousElementSibling: null,
    nextElementSibling: null,
    classList: {
      contains: (c) => classListSet.has(c),
      add: (c) => classListSet.add(c),
      remove: (c) => classListSet.delete(c),
    },
    getAttribute: (k) => (attrMap.has(k) ? attrMap.get(k) : null),
    setAttribute: (k, v) => {
      const str = String(v);
      attrMap.set(k, str);
      if (k.startsWith('data-')) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        dataset[camel] = str;
      }
    },
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  for (const [k, v] of Object.entries(attrs)) {
    el.setAttribute(k, v);
  }
  return el;
}

function makeFakeStream(children) {
  for (let i = 0; i < children.length; i += 1) {
    children[i].previousElementSibling = i > 0 ? children[i - 1] : null;
    children[i].nextElementSibling = i + 1 < children.length ? children[i + 1] : null;
  }
  return {
    children,
    querySelector(sel) {
      const m = sel.match(/\.msg-wrap--user\[data-event-index="([^"]+)"\]/);
      if (m) {
        return children.find((c) => c.classList.contains('msg-wrap--user') && c.getAttribute('data-event-index') === m[1]) || null;
      }
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.msg-wrap--user[data-event-index]') {
        return children.filter((c) => c.classList.contains('msg-wrap--user') && c.getAttribute('data-event-index') !== null);
      }
      if (sel === '.msg-wrap--user') {
        return children.filter((c) => c.classList.contains('msg-wrap--user'));
      }
      return [];
    },
  };
}

async function testReattachAndSteerFinalAnchoring() {
  const appended = [];
  const sseHelpers = sliceBetween(sseSource, 'function latestVisibleUserEventIndex(', 'function hasVisibleFinalAfterUser(')
    + '\n' + sliceBetween(sseSource, 'function applySkippedRuntimeV2EventMetadata(', 'function restoreReactGenerationFromProcessGroup(')
    + '\n' + sliceBetween(sseSource, 'function markSteerEventPosition(', 'function removePendingSteerFromProcess(');
  const dispatchFn = dispatchSource.slice(dispatchSource.indexOf('function renderEvent('));

  const u1 = makeFakeElement('user', { 'data-event-index': '0', 'data-runtime-seq': '11' });
  const stream = makeFakeStream([u1]);

  const ctx = vm.createContext({
    console,
    Math,
    Number,
    String,
    currentSessionId: 's1',
    replayingMessages: false,
    document: { querySelector: () => null, querySelectorAll: () => [], dispatchEvent: () => {} },
    CustomEvent: function (type, opts) { return { type, detail: opts && opts.detail }; },
    getVisibleChatStream: () => stream,
    syncRenderContextRunScope: () => {},
    renderPluginExtensionEvent: () => false,
    applyMessageEvent: () => {},
    renderPluginContextInjection: () => false,
    sealProcessGroup: () => {},
    appendMessage: (_ctx, role, content, meta) => {
      appended.push({ role, content, meta });
    },
    appendLog: () => {},
    renderDurableAttachmentImages: () => {},
    prepareSteerProcessBoundary: () => {},
    removeConsumedFollowupSteer: () => {},
    hasDuplicateVisibleFinal: () => false,
    splitThinkTagsForUi: (c) => ({ reasoning: '', content: c }),
    isUiRuntimeFinalText: () => false,
    uiEventReactIter: () => 0,
  });
  vm.runInContext(sseHelpers + '\n' + dispatchFn, ctx);

  // 1) Reattach context starts with lastUserEventIndex = -1; final must still resolve from stream DOM.
  const reattachCtx = { stream, lastUserEventIndex: -1, turnRootUserEventIndex: -1 };
  ctx.renderEvent(reattachCtx, { type: 'final', content: 'reattached answer', runtime_seq: 18 }, 4, 's1');
  assert.equal(appended.length, 1);
  assert.equal(appended[0].meta.turnTruncateIdx, 0);
  assert.equal(appended[0].meta.truncateBeforeSeq, 11);

  // 2) seedTurnAnchorFromStream seeds both lastUser* and turnRootUser*.
  const seededCtx = { stream, lastUserEventIndex: -1, turnRootUserEventIndex: -1 };
  ctx.seedTurnAnchorFromStream(seededCtx, stream);
  assert.equal(seededCtx.lastUserEventIndex, 0);
  assert.equal(seededCtx.lastUserRuntimeSeq, 11);
  assert.equal(seededCtx.turnRootUserEventIndex, 0);
  assert.equal(seededCtx.turnRootUserRuntimeSeq, 11);

  // 3) Mid-turn user_steer must NOT hijack final's turnTruncateIdx / truncateBeforeSeq.
  const steerCtx = { stream, lastUserEventIndex: -1, turnRootUserEventIndex: -1 };
  ctx.renderEvent(steerCtx, { type: 'user', content: 'root prompt', runtime_seq: 21 }, 6, 's1');
  ctx.renderEvent(steerCtx, { type: 'user_steer', content: 'steer note', runtime_seq: 25 }, 9, 's1');
  assert.equal(steerCtx.lastUserEventIndex, 9, 'markSteerEventPosition keeps lastUserEventIndex updated');
  assert.equal(steerCtx.lastUserRuntimeSeq, 25);
  assert.equal(steerCtx.turnRootUserEventIndex, 6, 'turnRootUserEventIndex stays anchored to owning user turn');
  assert.equal(steerCtx.turnRootUserRuntimeSeq, 21);

  ctx.renderEvent(steerCtx, { type: 'final', content: 'final after steer', runtime_seq: 28 }, 11, 's1');
  const finalCall = appended[appended.length - 1];
  assert.equal(finalCall.meta.turnTruncateIdx, 6);
  assert.equal(finalCall.meta.truncateBeforeSeq, 21);

  // 4) applySkippedRuntimeV2EventMetadata stamps optimistic live user bubble and ignores steer.
  const liveU2 = makeFakeElement('user', { 'data-event-index': '12' });
  const liveStream = makeFakeStream([u1, liveU2]);
  const liveCtx = { stream: liveStream, lastUserEventIndex: 12, turnRootUserEventIndex: 12 };
  ctx.applySkippedRuntimeV2EventMetadata({
    protocol: 'runtime_v2',
    skip_ui: true,
    seq: 35,
    runtime_seq: 35,
    runtime_event: { type: 'user_turn_committed', payload: { operation_id: 'op-1' } },
  }, liveCtx, 's1');
  assert.equal(liveU2.getAttribute('data-runtime-seq'), '35');
  assert.equal(liveCtx.turnRootUserRuntimeSeq, 35);
  assert.equal(liveCtx.lastRuntimeSeq, 35);

  // Steer receipt must not overwrite turnRootUserRuntimeSeq or user bubble seq.
  ctx.applySkippedRuntimeV2EventMetadata({
    protocol: 'runtime_v2',
    skip_ui: true,
    seq: 39,
    runtime_seq: 39,
    runtime_event: { type: 'user_turn_committed', payload: { ui_type: 'user_steer' } },
  }, liveCtx, 's1');
  assert.equal(liveU2.getAttribute('data-runtime-seq'), '35');
  assert.equal(liveCtx.turnRootUserRuntimeSeq, 35);
}

async function testToolbarDeleteNeverSilentlyHidesDomAndRemovesOwningUserTurn() {
  const renderHelpers = sliceBetween(renderSource, 'function hasPreviousUserMessageBefore(', 'let activeInlineRewriteWrap')
    + '\n' + sliceBetween(renderSource, 'function onMessageToolbarClick(', 'function attachMessageToolbar(');

  const alerts = [];
  const modals = [];
  const serverTruncates = [];
  const clientTruncates = [];
  const removedNodes = [];

  const ctx = vm.createContext({
    console,
    Math,
    Number,
    String,
    Promise,
    parseInt,
    currentSessionId: 's1',
    isSessionRunning: () => false,
    showUiAlert: (a) => alerts.push(a),
    openUiModal: async (m) => { modals.push(m); return true; },
    confirmAndCancelPendingHumanQuestionsForHistoryMutation: async () => true,
    truncateSessionOnServer: async (before, opts) => {
      serverTruncates.push({ before, opts });
      return { ok: true };
    },
    describeServerSyncFailure: (_r, fallback) => fallback,
    applyClientHistoryTruncate: (sid, before, anchor) => {
      clientTruncates.push({ sid, before, anchor });
    },
    removeMessagesFromNode: (n) => removedNodes.push(n),
    syncDisconnectedProcessGroups: () => {},
    rebuildToc: () => {},
    messageRawMarkdown: new Map(),
    branchUiOperationsBySession: new Set(),
  });
  vm.runInContext(renderHelpers, ctx);

  // Case 1: Orphan assistant bubble with missing truncateFrom and no preceding user bubble must alert, NOT silently hide DOM.
  const orphanAssistant = makeFakeElement('assistant', { 'data-event-index': '3' });
  makeFakeStream([orphanAssistant]);
  ctx.onMessageToolbarClick(orphanAssistant, 'assistant', 'delete');
  await new Promise((r) => setImmediate(r));
  assert.equal(removedNodes.length, 0, 'must never silently remove DOM without server sync');
  assert.equal(serverTruncates.length, 0);
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].title, '无法删除该条');

  // Case 2: Turn 1 assistant bubble (before === 0) must NOT be falsely blocked by hasPreviousUserMessageBefore
  // and must remove from its owning user bubble so user DOM does not linger.
  const u1 = makeFakeElement('user', { 'data-event-index': '0', 'data-runtime-seq': '10' });
  const a1 = makeFakeElement('assistant', { 'data-event-index': '2', 'data-truncate-from': '0', 'data-truncate-before-seq': '10' });
  makeFakeStream([u1, a1]);
  ctx.onMessageToolbarClick(a1, 'assistant', 'delete');
  await new Promise((r) => setImmediate(r));
  assert.equal(serverTruncates.length, 1);
  assert.equal(serverTruncates[0].before, 0);
  assert.equal(serverTruncates[0].opts.beforeSeq, 10);
  assert.equal(clientTruncates.length, 1);
  assert.equal(clientTruncates[0].anchor, u1, 'assistant delete must anchor DOM removal at owning user bubble');

  // Case 3: Turn 2 assistant bubble missing data-truncate-from recovers BOTH before and beforeSeq from owning user bubble.
  const u2 = makeFakeElement('user', { 'data-event-index': '4', 'data-runtime-seq': '20' });
  const a2 = makeFakeElement('assistant', { 'data-event-index': '7' });
  makeFakeStream([u1, a1, u2, a2]);
  ctx.onMessageToolbarClick(a2, 'assistant', 'delete');
  await new Promise((r) => setImmediate(r));
  assert.equal(serverTruncates.length, 2);
  assert.equal(serverTruncates[1].before, 4);
  assert.equal(serverTruncates[1].opts.beforeSeq, 20);
  assert.equal(clientTruncates.length, 2);
  assert.equal(clientTruncates[1].anchor, u2);
}

function testUiEventCountCacheInvalidate() {
  const cacheSnippet = sliceBetween(sessionsSource, 'const uiEventCountCache = {', 'async function fetchSessionsStateSnapshot(');
  const ctx = vm.createContext({ Map, Date, Math, Number });
  vm.runInContext(cacheSnippet + '\nthis.cacheObj = uiEventCountCache;', ctx);
  ctx.cacheObj.updateFromServer('s1', 5);
  assert.equal(ctx.cacheObj.has('s1'), true);
  assert.equal(ctx.cacheObj.get('s1'), 5);
  ctx.cacheObj.invalidate('s1');
  assert.equal(ctx.cacheObj.has('s1'), false);
}

async function main() {
  await testReattachAndSteerFinalAnchoring();
  await testToolbarDeleteNeverSilentlyHidesDomAndRemovesOwningUserTurn();
  testUiEventCountCacheInvalidate();
  console.log('delete context sync runtime: all scenarios passed');
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
