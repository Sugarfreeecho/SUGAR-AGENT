const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../..');
const rendering = fs.readFileSync(path.join(root, 'frontend/src/app/modules/message-rendering.js'), 'utf8');
const sse = fs.readFileSync(path.join(root, 'frontend/src/app/modules/sse-handling.js'), 'utf8');
const messages = fs.readFileSync(path.join(root, 'frontend/src/app/state/message-renderers.js'), 'utf8');
function fn(source, name) {
  const match = source.match(new RegExp('^(?:async )?function ' + name + '\\([^]*?^}', 'm'));
  assert(match, `missing ${name}`);
  return match[0];
}
function classList(...initial) {
  const names = new Set(initial);
  return {contains: name => names.has(name), add: name => names.add(name), remove: name => names.delete(name),
    toggle(name, on) { if (on) names.add(name); else names.delete(name); }};
}
function display() {
  const group = {dataset: {processGroupId: 'turn:1'}, classList: classList('process-aggregate'), isConnected: true};
  const body = {children: [], closest: () => group,
    querySelectorAll: selector => selector === '[data-temporary-status="1"]'
      ? body.children.map(row => row.scroller).filter(sc => sc.dataset.temporaryStatus === '1') : body.children,
    querySelector: selector => body.querySelectorAll(selector)[0] || null};
  group.body = body;
  group.querySelector = () => body;
  const stream = {children: [group], isConnected: true, querySelectorAll: selector =>
    selector === '.process-aggregate' ? [group]
      : selector === '[data-execution-id]' ? body.children.filter(row => row.dataset.executionId) : body.children,
    contains: node => body.children.some(row => row === node || row.scroller === node)};
  const ctx = {stream, currentProcessGroup: group, lastRuntimeSeq: 0, streamEventIndex: 0};
  return {ctx, group, body, rows: () => body.children,
    pending: () => body.querySelectorAll('[data-temporary-status="1"]').length,
    row: id => body.children.find(row => row.dataset.executionId === id)};
}
function createRow(ctx, type, text) {
  const body = ctx.currentProcessGroup.body;
  const row = {dataset: {}, isConnected: true, classList: classList('feed-item', type === 'tool-call' ? 'feed--tool' : ''),
    remove() { body.children.splice(body.children.indexOf(row), 1); row.isConnected = false; scroller.isConnected = false; },
    closest: selector => selector === '.feed-item' ? row : selector === '.process-aggregate' ? ctx.currentProcessGroup : body,
    getAttribute: name => row.dataset[name.replace(/^data-/, '').replace(/-([a-z])/g, (_, c) => c.toUpperCase())],
    removeAttribute(name) { delete row.dataset[name.replace(/^data-/, '').replace(/-([a-z])/g, (_, c) => c.toUpperCase())]; }};
  const chunk = {classList: classList('feed-chunk')};
  const scroller = {dataset: {}, textContent: text, isConnected: true,
    closest: selector => selector === '.feed-chunk' ? chunk
      : selector === '.process-aggregate-body' ? body
      : selector === '.process-aggregate' ? ctx.currentProcessGroup : row};
  row.scroller = scroller;
  row.querySelector = selector => selector === '.feed-chunk-scroller' ? scroller : selector === '.feed-chunk' ? chunk : null;
  body.children.push(row);
  return scroller;
}
function runtime() {
  const c = vm.createContext({console, Date, Number, String, Array, Object, Map, Set, JSON, TextDecoder, setTimeout,
    replayingMessages: false, currentSessionId: 'parent', SSE_IDLE_TIMEOUT_MS: 1000,
    readSseChunkWithIdleTimeout: reader => reader.read(),
    sessionStore: {shouldAcceptSseEvent: () => true}, consumeExtensionControlEvent: () => false,
    applySessionEvent: () => ({}), streamHistoryRecoveryBySession: new Set(),
    noteSubagentLifecycleFrame() {}, scheduleFinalVisibleAfterRunIfEnabled() {},
    createProcessFeedRow: createRow, appendLog: (ctx, text, type) => createRow(ctx, type, text),
    getExistingProcessBody: ctx => ctx.currentProcessGroup && ctx.currentProcessGroup.body,
    getLastProcessFeedItem: body => body.children.at(-1),
    getUiRuntimeText: sc => sc.textContent, setUiRuntimeText: (sc, text) => { sc.textContent = text; },
    findToolCallRow: (ctx, id) => ctx.currentProcessGroup.body.children.find(row => row.dataset.toolCallId === id),
    discardPendingToolRowRender() {}, rememberToolStreamRow() {},
    LOG_TRUNCATE_HEAD_LINES: 100, LOG_TRUNCATE_TAIL_LINES: 100,
    LOG_TRUNCATE_HEAD_CHARS: 12000, LOG_TRUNCATE_TAIL_CHARS: 12000,
    refreshFeedChunkOverflow() {}, refreshAggregateStatsSmart() {}, reactGenerationForContext: () => 0,
    unregisterProcessAggregateRow() {}, registerProcessAggregateRow() {}, scrollContentAreaIfFollow() {},
    renderEvent() { throw new Error('execution identity must use the durable renderer'); }});
  vm.runInContext(rendering.slice(rendering.indexOf('var executionRecordsBySession'), rendering.indexOf('function ensureProcessGroup')), c);
  vm.runInContext(['trimSurroundingBlankLines', 'truncateLogTextForUi'].map(name => fn(rendering, name)).join('\n'), c);
  for (const name of ['removeTemporaryStatus', 'upsertTemporaryStatus', 'formatToolDraftLine', 'formatToolPendingLine', 'writeToolCallLlmText']) {
    vm.runInContext(fn(rendering, name), c);
  }
  vm.runInContext(fn(messages, 'renderMessageRecord'), c);
  for (const name of ['shouldApplySseSeqFilter', 'sseSequenceScope', 'shouldSkipRecoveredEphemeralEvent', 'consumeAgentSseResponseInner']) vm.runInContext(fn(sse, name), c);
  return c;
}
async function send(c, ui, events) {
  // Exercise the real SSE decoder/dispatcher, including split UTF-8 chunks.
  const bytes = new TextEncoder().encode(events.map(event => 'data: ' + JSON.stringify(event) + '\n\n').join(''));
  let offset = 0;
  const response = {ok: true, headers: {get: () => 'text/event-stream'}, body: {getReader: () => ({read: async () => {
    if (offset >= bytes.length) return {done: true};
    const value = bytes.slice(offset, offset + 17); offset += value.length;
    return {done: false, value};
  }})}};
  return c.consumeAgentSseResponseInner(response, ui.ctx, 'parent', ui.ctx.streamEventIndex);
}
const waiting = {type: 'status', ephemeral: true, session_id: 'parent', content: '正在思考中...'};
function event(type, id, fields = {}) {
  return {type, execution_id: id, process_group_id: 'turn:1', session_id: 'parent', ephemeral: true,
    execution_runtime_seq: 2, ...fields};
}
function update(seq, fields) {
  return {type: 'execution_update', session_id: 'parent', ephemeral: true, runtime_seq: seq,
    update: {process_group_id: 'turn:1', ...fields}};
}

async function main() {
  for (const type of ['llm_reasoning_delta', 'llm_response_delta', 'llm_reasoning', 'llm_response']) {
    const c = runtime(), ui = display();
    await send(c, ui, [waiting]);
    assert.equal(ui.pending(), 1);
    await send(c, ui, [event(type, 'text', {delta: '第一段真实内容', content: '第一段真实内容'})]);
    assert.equal(ui.pending(), 0, `${type} must clear the temporary wait row`);
    assert.equal(ui.rows().length, 1);
    assert.equal(ui.row('text').scroller.textContent, '第一段真实内容');
    assert(!ui.row('text').scroller.textContent.includes('[生成中]'));
    assert.equal(ui.ctx._temporaryStatusScroller, null);
  }
  for (const kind of ['reasoning', 'response']) {
    const c = runtime(), ui = display();
    await send(c, ui, [waiting, update(3, {execution_id: 'text', kind, status: 'generating', text_delta: '恢复的正文'})]);
    assert.equal(ui.pending(), 0, `execution_update/${kind} must clear the wait row`);
    assert.equal(ui.row('text').scroller.textContent, '恢复的正文');
  }

  for (const kind of ['reasoning', 'response']) {
    const c = runtime(), ui = display();
    const text = Array.from({length: 400}, (_, i) => `row ${i} 中间正文`).join('\n')
      + '\n' + '超长单行😀 '.repeat(4000);
    const type = kind === 'reasoning' ? 'llm_reasoning' : 'llm_response';
    await send(c, ui, [event(type + '_delta', 'long', {delta: text})]);
    assert.equal(ui.row('long').scroller.textContent, text);
    await send(c, ui, [event(type, 'long', {execution_runtime_seq: 3, content: text + ' completed'})]);
    assert.equal(ui.row('long').scroller.textContent, text + ' completed');
    const recovered = display();
    c.replayingMessages = true;
    c.renderExecutionRecord(recovered.ctx, c.executionRecordsBySession.get('parent').get('long'), 'parent');
    assert.equal(recovered.row('long').scroller.textContent, text + ' completed');
  }

  const c = runtime(), ui = display();
  await send(c, ui, [waiting, event('tool_call_delta', 'tool', {id: 'call', name_delta: '', arguments_delta: ''})]);
  assert.equal(ui.pending(), 1, 'an ID-only delta is not real content');
  assert.equal(ui.row('tool').scroller.textContent, '工具调用生成中...');
  await send(c, ui, [event('tool_call_delta', 'tool', {execution_runtime_seq: 3, id: 'call', name_delta: 'run_shell', arguments_delta: '{"command":'})]);
  assert.equal(ui.pending(), 0);
  assert.equal(ui.row('tool').scroller.textContent, 'run_shell({"command":\n生成中...');
  const pending = event('tool_pending', 'tool', {execution_runtime_seq: 4, tool_call_id: 'call', tool: 'run_shell',
    args: {command: 'test'}, command_preview: 'test'});
  await send(c, ui, [pending, pending]);
  assert.equal(ui.rows().length, 1);
  assert.equal(ui.row('tool').scroller.textContent, 'test\n执行中...');
  await send(c, ui, [event('tool_execution_state', 'tool', {execution_runtime_seq: 5, tool_call_id: 'call', status: 'running'}),
    event('tool_command_delta', 'tool', {execution_runtime_seq: 6, tool_call_id: 'call', delta: '部分输出\n'})]);
  assert(ui.row('tool').scroller.textContent.includes('部分输出'));
  assert(ui.row('tool').scroller.textContent.endsWith('执行中...'));
  assert(!ui.row('tool').scroller.textContent.includes('[执行中]'));
  await send(c, ui, [update(7, {execution_id: 'tool', kind: 'tool', status: 'running', output_delta: '恢复输出\n'})]);
  const saved = JSON.parse(JSON.stringify(c.executionRecordsBySession.get('parent').get('tool')));
  assert(ui.row('tool').scroller.textContent.includes('恢复输出'));
  assert.equal(ui.rows().length, 1);

  // Reconnection on the same DOM, then a fresh DOM with a restored snapshot.
  ui.ctx = {...ui.ctx, currentProcessGroup: null};
  await send(c, ui, [pending, update(7, {execution_id: 'tool', kind: 'tool', output_delta: '恢复输出\n'})]);
  assert.equal(ui.rows().length, 1);
  assert.equal(c.executionRecordsBySession.get('parent').get('tool').output, '部分输出\n恢复输出\n');
  const fresh = display(), restored = runtime();
  restored.replayingMessages = true;
  restored.renderExecutionRecord(fresh.ctx, restored.updateExecutionRecord('parent', saved), 'parent');
  restored.replayingMessages = false;
  await send(restored, fresh, [update(7, {...saved}), pending,
    update(8, {execution_id: 'tool', kind: 'tool', status: 'running', output_delta: '下一段\n'})]);
  assert.equal(fresh.rows().length, 1);
  assert.equal(restored.executionRecordsBySession.get('parent').get('tool').output, '部分输出\n恢复输出\n下一段\n');
  assert(fresh.row('tool').scroller.textContent.endsWith('执行中...'));
  // History events and auxiliary records converge on the same stable row.
  restored.renderMessageRecord(fresh.ctx, {event: {...pending, execution_runtime_seq: 4}}, 'parent');
  assert.equal(fresh.rows().length, 1);
  let terminalSeq = 8;
  for (const [status, label] of [['interrupted', '已中断'], ['failed', '执行失败'], ['timed_out', '已超时'], ['unknown', '执行状态未知']]) {
    await send(restored, fresh, [update(++terminalSeq, {execution_id: 'tool', kind: 'tool', status})]);
    assert(fresh.row('tool').scroller.textContent.includes('[' + label + ']'));
    assert(fresh.row('tool').scroller.textContent.includes('部分输出'));
    assert(!fresh.row('tool').scroller.textContent.includes('[执行中]'));
  }

  // Durable tool replay also removes a wait row without a live tool_pending.
  for (const status of ['generating', 'waiting_execution', 'running']) {
    const recovered = runtime(), target = display();
    await send(recovered, target, [waiting, update(2, {execution_id: 'tool', kind: 'tool', status,
      tool: 'run_shell', arguments_raw: '{"command":', command_preview: 'test'})]);
    assert.equal(target.pending(), 0);
    assert(!target.row('tool').scroller.textContent.includes('[生成中]'));
    if (status !== 'generating') assert(target.row('tool').scroller.textContent.endsWith('执行中...'));
  }
  // Child frames must be isolated before both execution rendering branches.
  const parent = display(), childRuntime = runtime();
  await send(childRuntime, parent, [waiting]);
  const childEvents = [
    event('llm_reasoning_delta', 'child-1', {agent_id: 'child', _subagent_forward: true, delta: 'child', execution_runtime_seq: 99}),
    event('llm_response_delta', 'child-2', {agent_id: 'child', session_id: 'child-session', delta: 'child', execution_runtime_seq: 100}),
    event('tool_call_delta', 'child-3', {agent_id: 'child', name_delta: 'task', arguments_delta: '{}', execution_runtime_seq: 101}),
    {...update(102, {execution_id: 'child-4', kind: 'response', text_delta: 'child'}), agent_id: 'child'},
    {...update(103, {execution_id: 'child-update', kind: 'response', text_delta: 'child'}), agent_id: 'child', ephemeral: false},
    {protocol: 'runtime_v2', seq: 103, session_id: 'parent', ui_event:
      event('llm_reasoning_delta', 'child-5', {agent_id: 'child', delta: 'child'})},
    event('tool_call', 'child-6', {agent_id: 'child', ephemeral: false, execution_runtime_seq: undefined,
      tool: 'task', result: 'child result'}),
  ];
  await send(childRuntime, parent, childEvents);
  assert.equal(parent.pending(), 1);
  assert.equal(parent.rows().length, 1, 'child content must not create a parent row');
  assert.equal(parent.ctx.lastRuntimeSeq, 0);
  assert.equal(parent.ctx.streamEventIndex, 1, 'legacy durable child frames still occupy their parent UI history position');
  assert.equal(childRuntime.executionRecordsBySession.has('parent'), false);
  await send(childRuntime, parent, [event('llm_response_delta', 'parent-text', {delta: '父会话正文'})]);
  assert.equal(parent.pending(), 0);
  assert.equal(parent.rows().length, 1);
  assert.equal(parent.row('parent-text').scroller.textContent, '父会话正文');

  // Non-generating tool state without tool/args still clears temporary status.
  {
    const stRt = runtime(), stUi = display();
    await send(stRt, stUi, [waiting, event('tool_execution_state', 'tool-wait', {tool_call_id: 'call-wait', status: 'waiting_approval'})]);
    assert.equal(stUi.pending(), 0, 'non-generating tool_execution_state must clear temporary status');
  }

  // Duplicate runtimeSeq and offscreen background coalescing still clear a re-shown wait row.
  {
    const dupRt = runtime(), dupUi = display();
    dupUi.ctx.stream.classList = classList('chat-stream');
    await send(dupRt, dupUi, [event('llm_response_delta', 'dup-text', {execution_runtime_seq: 2, delta: '已有内容'})]);
    await send(dupRt, dupUi, [waiting]);
    assert.equal(dupUi.pending(), 1);
    await send(dupRt, dupUi, [update(2, {execution_id: 'dup-text', kind: 'response', status: 'generating', text_delta: '已有内容'})]);
    assert.equal(dupUi.pending(), 0, 'duplicate runtimeSeq on active row must still clear temporary status');

    let queuedBackground = 0;
    dupRt.flushPendingExecutionRenders = () => {};
    dupRt.queueBackgroundExecutionRender = () => { queuedBackground += 1; };
    dupUi.ctx.stream.classList.add('is-offscreen');
    await send(dupRt, dupUi, [waiting]);
    assert.equal(dupUi.pending(), 1);
    await send(dupRt, dupUi, [event('llm_response_delta', 'dup-text', {execution_runtime_seq: 3, delta: '后台增量'})]);
    assert.equal(queuedBackground, 1);
    assert.equal(dupUi.pending(), 0, 'offscreen background coalescing must clear temporary status before returning');
  }

  // Cross-ctx cleanup removes an orphaned wait row and discards its empty temporary group,
  // while the O(1) hot path avoids DOM queries once no temporary status is active.
  {
    const crossRt = runtime();
    vm.runInContext(fn(rendering, 'discardEmptyTemporaryProcessGroup'), crossRt);
    let qsaCalls = 0;
    const makeGroup = (id) => {
      const grp = {
        dataset: {processGroupId: id},
        classList: classList('process-aggregate'),
        isConnected: true,
        removed: false,
        remove() { grp.removed = true; grp.isConnected = false; },
      };
      const grpBody = {
        dataset: {},
        children: [],
        closest: () => grp,
        querySelectorAll(selector) {
          qsaCalls += 1;
          return selector === '[data-temporary-status="1"]'
            ? grpBody.children.map(row => row.scroller).filter(sc => sc.dataset.temporaryStatus === '1')
            : grpBody.children;
        },
        querySelector(selector) { return grpBody.querySelectorAll(selector)[0] || null; },
      };
      grp.body = grpBody;
      grp.querySelector = () => grpBody;
      return {grp, grpBody};
    };
    const g1 = makeGroup('turn:1');
    const g2 = makeGroup('turn:2');
    const stream = {
      children: [g1.grp, g2.grp],
      isConnected: true,
      querySelectorAll(selector) {
        if (selector === '.process-aggregate') return [g1.grp, g2.grp].filter(g => g.isConnected);
        if (selector === '[data-execution-id]') return g1.grpBody.children.concat(g2.grpBody.children).filter(r => r.dataset.executionId);
        return [];
      },
      contains(node) {
        return [g1.grpBody, g2.grpBody].some(b => b.children.some(r => r === node || r.scroller === node));
      },
    };
    const oldCtx = {stream, currentProcessGroup: g1.grp, lastRuntimeSeq: 0, streamEventIndex: 0};
    crossRt.upsertTemporaryStatus(oldCtx, '正在思考中...', 'parent');
    assert.equal(g1.grpBody.children.length, 1);
    assert.equal(g1.grpBody.dataset.hasTemporaryStatus, '1');
    assert.equal(g1.grp.dataset.temporaryStatusGroup, '1');

    // A fresh ctx (e.g. after SSE reconnect) has no _temporaryStatusScroller and points to another group.
    const newCtx = {stream, currentProcessGroup: g2.grp, lastRuntimeSeq: 0, streamEventIndex: 0};
    crossRt.removeTemporaryStatus(newCtx);
    assert.equal(g1.grpBody.children.length, 0, 'fresh ctx must clear wait row created by previous ctx');
    assert.equal(g1.grp.removed, true, 'empty abandoned temporary process group must be discarded');

    // Subsequent hot-path removeTemporaryStatus calls must exit in O(1) without querying DOM.
    qsaCalls = 0;
    crossRt.removeTemporaryStatus(newCtx);
    crossRt.removeTemporaryStatus(oldCtx);
    assert.equal(qsaCalls, 0, 'hot-path removeTemporaryStatus must skip querySelectorAll when inactive');
  }

  // Non-execution process rows (ordinary status/log, model switch, progress log) clear temporary status,
  // while keepTemporaryStatus preserves it.
  {
    let removeCalls = 0;
    const realRowCtx = vm.createContext({
      console, Date, Number, String, Array, Object, Map, Set,
      replayingMessages: false,
      stripWelcome() {},
      removeTemporaryStatus() { removeCalls += 1; },
      getProcessBody: () => null,
      getLastProcessFeedItem: () => null,
      ensureProgressScroller: () => null,
      prepareContextProgressRows() {},
      trimSurroundingBlankLines: text => text,
      splitThinkTagsForUi: text => ({content: text}),
      findExistingLlmFeedRow: () => null,
      removeDuplicateLlmFeedRows() {},
      scrollContentAreaIfFollow() {},
      appendLog: () => null,
    });
    for (const name of ['createProcessFeedRow', 'appendModelSwitchStatus', 'appendProgressLog', 'upsertLlmFeedRow']) {
      vm.runInContext(fn(rendering, name), realRowCtx);
    }
    const stubCtx = {};
    realRowCtx.createProcessFeedRow(stubCtx, 'status', '普通状态', {}, 'parent');
    assert.equal(removeCalls, 1, 'ordinary process row must clear temporary status');
    realRowCtx.createProcessFeedRow(stubCtx, 'tool-call', '工具调用生成中...', {keepTemporaryStatus: true}, 'parent');
    assert.equal(removeCalls, 1, 'keepTemporaryStatus must preserve wait row');
    realRowCtx.createProcessFeedRow(stubCtx, 'status', '历史回放', {historyHydrate: true}, 'parent');
    assert.equal(removeCalls, 1, 'historyHydrate must not clear live temporary status');
    realRowCtx.appendModelSwitchStatus(stubCtx, {content: '已切换模型'}, 'parent');
    assert.equal(removeCalls, 2, 'model switch status must clear temporary status');
    realRowCtx.appendProgressLog(stubCtx, '正在压缩上下文...', 'context-summary', 'parent');
    assert.equal(removeCalls, 3, 'progress log must clear temporary status');
    realRowCtx.upsertLlmFeedRow(stubCtx, '最终思考', 'llm-reasoning', 'parent', 1);
    assert.equal(removeCalls, 4, 'upsertLlmFeedRow must clear temporary status');
  }

  console.log('execution display compatibility SSE checks passed');
}
main().catch(error => {console.error(error); process.exitCode = 1;});
