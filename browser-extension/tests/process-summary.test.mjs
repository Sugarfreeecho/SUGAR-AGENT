import test from 'node:test';
import assert from 'node:assert/strict';
import { buildTurnLayout, summarizeProcessSegment } from '../src/process-summary.mjs';

test('summarizeProcessSegment formats Chinese and English tool summaries and image galleries', () => {
  const blocks = [
    ...Array.from({ length: 15 }, (_, index) => ({ id: `cmd-${index}`, kind: 'tool', title: 'run_shell', statusCode: 'completed' })),
    { id: 'ws-1', kind: 'tool', title: 'web_search', statusCode: 'completed' },
    { id: 'ws-2', kind: 'tool', title: 'web_search', statusCode: 'completed' },
    ...Array.from({ length: 14 }, (_, index) => ({
      id: `img-${index}`,
      kind: 'tool',
      title: 'read_file',
      images: [`att-${index}`],
      imageMeta: { [`att-${index}`]: { name: `photo-${index}.png`, bytes: 1024, mediaType: 'image/png' } },
      statusCode: 'completed',
    })),
  ];

  const zh = summarizeProcessSegment(blocks, { english: false });
  assert.equal(zh.actionText, '执行了 15 条命令、联网搜索 2 次');
  assert.equal(zh.imageText, '查看了 14 张图片');
  assert.equal(zh.icon, 'terminal');
  assert.equal(zh.images.length, 14);
  assert.equal(zh.statusNote, '');

  const en = summarizeProcessSegment(blocks, { english: true });
  assert.equal(en.actionText, 'Ran 15 commands, searched the web 2 times');
  assert.equal(en.imageText, 'Viewed 14 images');
  assert.equal(en.icon, 'terminal');
});

test('summarizeProcessSegment handles singular English wording, image-only segments, thinking, and failures', () => {
  const singleSearch = summarizeProcessSegment([
    ...Array.from({ length: 9 }, (_, i) => ({ id: `c-${i}`, kind: 'tool', title: 'run_shell', statusCode: 'completed' })),
    { id: 'ws', kind: 'tool', title: 'web_search', statusCode: 'failed' },
  ], { english: true });
  assert.equal(singleSearch.actionText, 'Ran 9 commands, searched the web');
  assert.equal(singleSearch.statusNote, '1 failed');

  const imageOnly = summarizeProcessSegment([
    { id: 'shot', kind: 'tool', title: 'browser_take_screenshot', images: ['s1', 's1'], imageMeta: { s1: { name: 'page.png' } } },
  ], { english: true });
  assert.equal(imageOnly.actionText, '');
  assert.equal(imageOnly.hasSummaryRow, false);
  assert.equal(imageOnly.images.length, 1);
  assert.equal(imageOnly.imageText, 'Viewed 1 image');

  const thinkingOnlyZh = summarizeProcessSegment([
    { id: 'r1', kind: 'reason', durationMs: 4200 },
  ], { english: false });
  assert.equal(thinkingOnlyZh.actionText, '思考过程 · 4s');
  assert.equal(thinkingOnlyZh.icon, 'thought');

  const thinkingOnlyEn = summarizeProcessSegment([
    { id: 'r1', kind: 'reason', durationMs: 4200 },
  ], { english: true });
  assert.equal(thinkingOnlyEn.actionText, 'Thought for 4s');
});

test('summarizeProcessSegment omits anchored ask_user from generic tool counts', () => {
  const blocks = [
    { id: 't1', kind: 'tool', title: 'run_shell', statusCode: 'completed' },
    { id: 't2', kind: 'tool', title: 'ask_user', statusCode: 'completed' },
    { id: 't3', kind: 'tool', title: 'run_shell', statusCode: 'completed' },
  ];
  const zh = summarizeProcessSegment(blocks, { english: false, anchoredBlockIds: new Set(['t2']) });
  assert.equal(zh.actionText, '执行了 2 条命令');
  const en = summarizeProcessSegment(blocks, { english: true, anchoredBlockIds: new Set(['t2']) });
  assert.equal(en.actionText, 'Ran 2 commands');
});

test('buildTurnLayout keeps segments unified around approval/ask cards and anchors them before later answers', () => {
  const turn = {
    runId: 'run-1',
    processGroupId: 'turn:1',
    process: [
      { id: 'a1', kind: 'answer', content: '第一段说明' },
      { id: 'cmd-1', kind: 'tool', title: 'run_shell', toolCallId: 'tc-1', executionId: 'ex-1' },
      { id: 'ask-1', kind: 'tool', title: 'ask_user', toolCallId: 'tc-ask', executionId: 'ex-ask' },
      { id: 'cmd-2', kind: 'tool', title: 'run_shell', toolCallId: 'tc-2', executionId: 'ex-2' },
      { id: 'a2', kind: 'answer', content: '第二段说明' },
      { id: 'cmd-3', kind: 'tool', title: 'run_shell', toolCallId: 'tc-3', executionId: 'ex-3', phase: '3' },
      { id: 'ws-1', kind: 'tool', title: 'web_search', toolCallId: 'tc-4', executionId: 'ex-4', phase: '3' },
    ],
    final: '最终结论',
  };

  const askCard = {
    session_id: 's1', kind: 'question', interaction_id: 'i-1', status: 'resolved',
    execution_id: 'ex-ask', tool_call_id: 'tc-ask', created_at: '2026-12-20T10:00:01Z',
  };
  const approvalCard = {
    session_id: 's1', kind: 'approval', approval_id: 'ap-1', status: 'resolved', decision: 'allow_once',
    tool_call_id: 'tc-3', created_at: '2026-12-20T10:00:05Z',
  };

  const { groups, trailingHumans } = buildTurnLayout(turn, [askCard, approvalCard]);
  assert.equal(trailingHumans.length, 0);
  // Layout order: answer 1 -> unified segment 1 (with askCard) -> answer 2 -> unified segment 2 (with approvalCard)
  assert.deepEqual(groups.map(g => g.kind), ['answer', 'process', 'answer', 'process']);

  const seg1 = groups[1];
  assert.equal(seg1.blocks.length, 3);
  assert.deepEqual(seg1.humans, [askCard]);
  assert.deepEqual(seg1.humansByBlock.get('ask-1'), [askCard]);

  const seg2 = groups[3];
  assert.equal(seg2.blocks.length, 2);
  assert.deepEqual(seg2.humans, [approvalCard]);
  assert.deepEqual(seg2.humansByBlock.get('cmd-3'), [approvalCard]);
});

test('buildTurnLayout falls back by phase/timestamp and keeps completed legacy cards off the tail', () => {
  const turn = {
    runId: 'run-2',
    process: [
      { id: 'b1', kind: 'tool', title: 'run_shell', phase: '1', startedAt: Date.parse('2026-12-20T10:00:00Z') },
      { id: 'a1', kind: 'answer', content: '中间说明' },
      { id: 'b2', kind: 'tool', title: 'read_file', phase: '2', startedAt: Date.parse('2026-12-20T10:01:00Z') },
    ],
  };

  const byPhase = { session_id: 's1', kind: 'approval', approval_id: 'ap-phase', status: 'resolved', react_iter: 1 };
  const byTime = { session_id: 's1', kind: 'question', interaction_id: 'q-time', status: 'resolved', created_at: '2026-12-20T10:01:05Z' };
  const legacyCompleted = { session_id: 's1', kind: 'question', interaction_id: 'q-legacy', status: 'cancelled' };

  const { groups, trailingHumans } = buildTurnLayout(turn, [byPhase, byTime, legacyCompleted]);
  assert.equal(trailingHumans.length, 0);
  assert.deepEqual(groups[0].humansByBlock.get('b1'), [byPhase]);
  assert.deepEqual(groups[2].humansByBlock.get('b2'), [byTime]);
  assert.deepEqual(groups[2].segmentHumans, [legacyCompleted]);

  // A pending card on a turn with no process blocks yet remains in trailingHumans.
  const pendingCard = { session_id: 's1', kind: 'question', interaction_id: 'q-pending', status: 'pending' };
  const emptyResult = buildTurnLayout({ runId: 'run-3', process: [] }, [pendingCard]);
  assert.deepEqual(emptyResult.trailingHumans, [pendingCard]);
});
