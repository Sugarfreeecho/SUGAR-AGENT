import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { marked } from 'marked';
import {
  classifyImageSource,
  eventKey,
  isLocalApiReference,
  isPrivateOrLocalHost,
  localAppUrl,
  readJsonSafe,
  safeDecodeName,
} from '../src/shared.mjs';
import {
  applyTimeline,
  initialTimeline,
  mergeLiveTurns,
  stageSteerMessage,
  acknowledgeSteerMessage,
  timelineFromHistory,
} from '../src/timeline.mjs';

test('private/local host classification blocks LAN, metadata, loopback and single-label hosts', () => {
  for (const host of [
    'localhost', 'sub.localhost', 'router.local', 'service.internal', 'intranet',
    '127.0.0.1', '127.0.1.1', '10.0.0.1', '172.16.0.1', '172.31.255.254',
    '192.168.1.1', '169.254.169.254', '100.64.0.1', '0.0.0.0',
    '[::1]', '[::]', '[fe80::1]', '[fc00::1]', '[fd12::1]', '[::ffff:127.0.0.1]', '[::ffff:7f00:1]',
  ]) {
    assert.equal(isPrivateOrLocalHost(host), true, `Expected private/local: ${host}`);
  }
  for (const host of ['example.com', 'cdn.github.com', '8.8.8.8', '172.32.0.1', '192.169.0.1', '[2606:4700:4700::1111]']) {
    assert.equal(isPrivateOrLocalHost(host), false, `Expected public: ${host}`);
  }
});

test('image source classification distinguishes inline, local SugarAgent, external-private and external-public', () => {
  const base = 'http://127.0.0.1:8192';
  assert.equal(classifyImageSource('data:image/png;base64,AAAA', base), 'inline');
  assert.equal(classifyImageSource('attachment:img-1', base), 'local');
  assert.equal(classifyImageSource('docs/chart.png', base), 'local');
  assert.equal(classifyImageSource('http://127.0.0.1:8192/api/attachments/abc', base), 'local');
  assert.equal(classifyImageSource('http://127.0.0.1:9090/admin', base), 'external-private');
  assert.equal(classifyImageSource('http://192.168.1.10/photo.png', base), 'external-private');
  assert.equal(classifyImageSource('http://169.254.169.254/latest/meta-data', base), 'external-private');
  assert.equal(classifyImageSource('https://cdn.example.com/pic.png', base), 'external-public');
});

test('localAppUrl validates loopback baseUrl and normalizes trailing slashes', () => {
  assert.equal(localAppUrl('http://127.0.0.1:8192/', '/plugins/browser-use'), 'http://127.0.0.1:8192/plugins/browser-use');
  assert.equal(localAppUrl('http://[::1]:8192', '/settings?section=a'), 'http://[::1]:8192/settings?section=a');
  assert.throws(() => localAppUrl('https://evil.example', '/'));
  assert.throws(() => localAppUrl('javascript:alert(1)', '/'));
});

test('isLocalApiReference checks origin so external URLs containing /api/attachments/ stay external', () => {
  assert.equal(isLocalApiReference('http://127.0.0.1:8192/api/attachments/abc', 'http://127.0.0.1:8192'), true);
  assert.equal(isLocalApiReference('/api/workspace-media?rel=a.png', 'http://127.0.0.1:8192'), true);
  assert.equal(isLocalApiReference('https://example.com/api/attachments/123', 'http://127.0.0.1:8192'), false);
});

test('safeDecodeName and readJsonSafe tolerate malformed percent-encoding and non-JSON responses', async () => {
  assert.equal(safeDecodeName('report_100%_final.txt'), 'report_100%_final.txt');
  assert.equal(safeDecodeName('%E6%B5%8B%E8%AF%95.md'), '测试.md');
  const nonJson = await readJsonSafe({ async text() { return '502 Bad Gateway'; } });
  assert.equal(nonJson._rawText, '502 Bad Gateway');
});

test('SeenIndex deduplicates high-volume streams with immutable snapshots and bounded live chunks', () => {
  let state = initialTimeline('s');
  state = applyTimeline(state, { type: 'user', run_id: 'r', runtime_seq: 1, content: 'hello' }, eventKey({ type: 'user', run_id: 'r', runtime_seq: 1 }, 's'));
  const snapshotBefore = state;
  for (let i = 1; i <= 500; i++) {
    const ev = { type: 'llm_response_delta', run_id: 'r', delta: 'a', ephemeral: true, event_bus_epoch: 'e', event_bus_seq: i };
    state = applyTimeline(state, ev, eventKey(ev, 's'));
  }
  assert.equal(state.turns[0].body.length, 500);
  // Earlier snapshot remains completely untouched and serializable.
  assert.equal(snapshotBefore.turns[0].body, '');
  assert.equal(JSON.parse(JSON.stringify(state.seen)) && typeof JSON.parse(JSON.stringify(state.seen)), 'object');
  // Replaying an already seen delta or durable fact is a no-op.
  const dupLive = { type: 'llm_response_delta', run_id: 'r', delta: 'a', ephemeral: true, event_bus_epoch: 'e', event_bus_seq: 420 };
  assert.equal(applyTimeline(state, dupLive, eventKey(dupLive, 's')), state);
  const dupFact = { type: 'user', run_id: 'r', runtime_seq: 1, content: 'hello' };
  assert.equal(applyTimeline(state, dupFact, eventKey(dupFact, 's')), state);
});

test('mergeLiveTurns preserves unconsumed pendingSteers and steerStates across automatic repair', () => {
  let previous = applyTimeline(initialTimeline('s'), { type: 'run_started', run_id: 'r1' });
  previous = stageSteerMessage(previous, 'c1', '插话内容', 'append');
  previous = acknowledgeSteerMessage(previous, 'c1', { operation_id: 'op1', item: { id: 'st1', ui_content: '插话内容', state: 'queued', mode: 'append' } });
  const next = timelineFromHistory([{ type: 'user', run_id: 'r1', content: '主问题' }], 0, 's');
  const merged = mergeLiveTurns(next, previous);
  assert.equal(merged.pendingSteers.length, 1);
  assert.equal(merged.pendingSteers[0].steerId, 'st1');
  // Once consumed in history, mergeLiveTurns drops it from pendingSteers.
  const consumed = timelineFromHistory([
    { type: 'user', run_id: 'r1', content: '主问题' },
    { type: 'user_steer', run_id: 'r1', steer_id: 'st1', client_id: 'op1', content: '插话内容' },
  ], 0, 's');
  const mergedAfter = mergeLiveTurns(consumed, previous);
  assert.equal(mergedAfter.pendingSteers.length, 0);
});

test('markdown image links escape parentheses in URLs', () => {
  const state = timelineFromHistory([
    { type: 'user', run_id: 'r', content: 'task' },
    { type: 'final', run_id: 'r', content: [{ type: 'image_url', image_url: { url: 'https://example.test/img (1).png' } }] },
  ]);
  assert.match(state.turns[0].final, /img%20%281%29\.png/);
});

test('manifest removes unused downloads permission and allows IPv6 loopback in CSP', async () => {
  const manifest = JSON.parse(await readFile(new URL('../public/manifest.json', import.meta.url), 'utf8'));
  assert.equal(manifest.permissions.includes('downloads'), false);
  assert.match(manifest.content_security_policy.extension_pages, /ws:\/\/\[::1\]:\*/);
  assert.match(manifest.content_security_policy.extension_pages, /http:\/\/\[::1\]:\*/);
});

test('markdown breaks:true preserves single newlines in text without breaking code blocks or tables', async () => {
  const source = await readFile(new URL('../src/Markdown.tsx', import.meta.url), 'utf8');
  assert.match(source, /marked\.parse\([^)]*breaks:\s*true/);
  const prose = marked.parse('第一行\n第二行\n第三行', { async: false, gfm: true, breaks: true });
  assert.match(prose, /第一行<br>\s*第二行<br>\s*第三行/);
  const code = marked.parse('```txt\nline1\nline2\n```', { async: false, gfm: true, breaks: true });
  assert.doesNotMatch(code, /<br>/);
  const table = marked.parse('| A | B |\n| - | - |\n| 1 | 2 |', { async: false, gfm: true, breaks: true });
  assert.match(table, /<table>/);
  assert.doesNotMatch(table, /<br>/);
});

test('ToolBlock renders tool results in pre blocks and image strips outside collapsed details', async () => {
  const source = await readFile(new URL('../src/ToolBlock.tsx', import.meta.url), 'utf8');
  assert.match(source, /tool-result"><strong>结果<\/strong><pre>\{block\.content\}<\/pre>/);
  assert.match(source, /<\/details>\s*\{!!block\.images\?\.length && <div className="message-images tool-images">/);
});
