import { toolLabel } from './tool-labels.mjs';

const FAILED_STATUSES = new Set(['failed', 'timed_out', 'denied', 'blocked']);
const INTERRUPTED_STATUSES = new Set(['interrupted', 'cancelled']);

const COMMAND_TOOLS = new Set(['run_shell', 'shell', 'bash', 'exec', 'execute_command']);
const WEB_SEARCH_TOOLS = new Set(['web_search', 'search_web', 'google_search', 'internet_search']);
const WEB_FETCH_TOOLS = new Set(['fetch_url', 'web_fetch', 'fetch_webpage', 'read_url']);
const FILE_READ_TOOLS = new Set(['read_file', 'ls', 'list_dir', 'history_context']);
const CODE_SEARCH_TOOLS = new Set(['grep', 'glob', 'find_files', 'search_files']);
const FILE_EDIT_TOOLS = new Set(['write_file', 'edit_file', 'apply_patch', 'delete_file']);
const SUBAGENT_TOOLS = new Set(['task', 'team', 'invoke_subagent']);
const PLAN_TOOLS = new Set(['update_todo', 'todo_write']);

function rawToolName(block) {
  return String(block?.nameRaw || block?.title || '').trim();
}

function classifyTool(block, hasAnchoredCard) {
  const raw = rawToolName(block);
  const lower = raw.toLowerCase();
  const hasImages = !!(block?.images?.length);

  // An ask_user block whose card is already rendered inline doesn't need to be
  // double-counted as an opaque tool call in the collapsed summary bar.
  if (lower === 'ask_user') {
    return hasAnchoredCard ? null : { category: 'ask', icon: 'question', customName: '' };
  }
  // Image reads and screenshots are surfaced in the dedicated "Viewed N images"
  // gallery row rather than duplicating as generic file/browser counts.
  if (hasImages && (lower === 'read_file' || lower === 'browser_take_screenshot')) {
    return null;
  }
  if (COMMAND_TOOLS.has(lower)) return { category: 'command', icon: 'terminal', customName: '' };
  if (WEB_SEARCH_TOOLS.has(lower) || /(?:^|[:_.-])web_?search$/.test(lower)) return { category: 'web_search', icon: 'search', customName: '' };
  if (WEB_FETCH_TOOLS.has(lower)) return { category: 'web_fetch', icon: 'globe', customName: '' };
  if (FILE_READ_TOOLS.has(lower)) return { category: 'file_read', icon: 'file', customName: '' };
  if (CODE_SEARCH_TOOLS.has(lower)) return { category: 'code_search', icon: 'search', customName: '' };
  if (FILE_EDIT_TOOLS.has(lower)) return { category: 'file_edit', icon: 'edit', customName: '' };
  if (lower.startsWith('browser_')) return { category: 'browser', icon: 'tabs', customName: '' };
  if (SUBAGENT_TOOLS.has(lower)) return { category: 'subagent', icon: 'agents', customName: '' };
  if (lower === 'activate_skill') return { category: 'skill', icon: 'skill', customName: '' };
  if (PLAN_TOOLS.has(lower) || lower.startsWith('schedule_')) return { category: 'plan', icon: 'history', customName: '' };
  return { category: 'other', icon: 'terminal', customName: raw };
}

function capitalize(text) {
  return text ? text[0].toUpperCase() + text.slice(1) : text;
}

function formatCategoryPhrase(entry, english) {
  const n = entry.count;
  if (english) {
    switch (entry.category) {
      case 'command': return `ran ${n} command${n === 1 ? '' : 's'}`;
      case 'web_search': return n === 1 ? 'searched the web' : `searched the web ${n} times`;
      case 'web_fetch': return n === 1 ? 'fetched a webpage' : `fetched ${n} webpages`;
      case 'file_read': return `read ${n} file${n === 1 ? '' : 's'}`;
      case 'code_search': return n === 1 ? 'searched files' : `searched files ${n} times`;
      case 'file_edit': return `edited ${n} file${n === 1 ? '' : 's'}`;
      case 'browser': return n === 1 ? 'used the browser' : `used the browser ${n} times`;
      case 'subagent': return `ran ${n} subagent${n === 1 ? '' : 's'}`;
      case 'skill': return `activated ${n} skill${n === 1 ? '' : 's'}`;
      case 'plan': return n === 1 ? 'updated plan' : `updated plan ${n} times`;
      case 'ask': return n === 1 ? 'asked a question' : `asked ${n} questions`;
      case 'other': {
        const names = [...entry.names];
        if (names.length === 1 && names[0]) {
          return n === 1 ? `ran ${names[0]}` : `ran ${names[0]} ${n} times`;
        }
        return `ran ${n} tool${n === 1 ? '' : 's'}`;
      }
      default: return `ran ${n} action${n === 1 ? '' : 's'}`;
    }
  }
  switch (entry.category) {
    case 'command': return `执行了 ${n} 条命令`;
    case 'web_search': return `联网搜索 ${n} 次`;
    case 'web_fetch': return `读取了 ${n} 个网页`;
    case 'file_read': return `查看了 ${n} 个文件`;
    case 'code_search': return `搜索了 ${n} 次文件`;
    case 'file_edit': return `修改了 ${n} 个文件`;
    case 'browser': return `操作了 ${n} 次浏览器`;
    case 'subagent': return `调用了 ${n} 次子代理`;
    case 'skill': return `启用了 ${n} 个技能`;
    case 'plan': return `更新了 ${n} 次计划`;
    case 'ask': return `发起了 ${n} 次提问`;
    case 'other': {
      const names = [...entry.names];
      if (names.length === 1 && names[0]) {
        return `调用了 ${n} 次 ${toolLabel(names[0])}`;
      }
      return `调用了 ${n} 次工具`;
    }
    default: return `执行了 ${n} 次操作`;
  }
}

export function formatDurationCompact(ms) {
  const value = Number(ms);
  if (!Number.isFinite(value) || value < 500) return '';
  if (value < 60000) return `${Math.round(value / 1000)}s`;
  const minutes = Math.floor(value / 60000);
  const seconds = Math.round((value % 60000) / 1000);
  return seconds > 0 ? `${minutes}m ${seconds}s` : `${minutes}m`;
}

export function summarizeProcessSegment(blocks = [], options = {}) {
  const english = !!options.english;
  const anchoredBlockIds = options.anchoredBlockIds || new Set();
  const categories = new Map();
  const images = [];
  const seenImages = new Set();
  let toolCount = 0;
  let reasonCount = 0;
  let reasonDurationMs = 0;
  let failedCount = 0;
  let interruptedCount = 0;

  for (const block of blocks) {
    if (!block) continue;
    for (const id of block.images || []) {
      if (!id || seenImages.has(id)) continue;
      seenImages.add(id);
      images.push({ id, meta: block.imageMeta?.[id] || {} });
    }
    if (block.kind === 'reason') {
      reasonCount += 1;
      if (Number.isFinite(Number(block.durationMs))) reasonDurationMs += Number(block.durationMs);
      continue;
    }
    if (block.kind !== 'tool') continue;
    toolCount += 1;
    if (FAILED_STATUSES.has(block.statusCode)) failedCount += 1;
    else if (INTERRUPTED_STATUSES.has(block.statusCode)) interruptedCount += 1;

    const info = classifyTool(block, anchoredBlockIds.has(block.id));
    if (!info) continue;
    let entry = categories.get(info.category);
    if (!entry) {
      entry = { category: info.category, icon: info.icon, count: 0, names: new Set() };
      categories.set(info.category, entry);
    }
    entry.count += 1;
    if (info.customName) entry.names.add(info.customName);
  }

  const ordered = [...categories.values()];
  let actionText = '';
  let icon = 'terminal';

  if (ordered.length > 0) {
    icon = ordered[0].icon;
    const phrases = ordered.map(entry => formatCategoryPhrase(entry, english));
    if (english) {
      phrases[0] = capitalize(phrases[0]);
      actionText = phrases.join(', ');
    } else {
      actionText = phrases.join('、');
    }
  } else if (!images.length && reasonCount > 0) {
    icon = 'thought';
    const dur = formatDurationCompact(reasonDurationMs);
    if (english) actionText = dur ? `Thought for ${dur}` : 'Thought';
    else actionText = dur ? `思考过程 · ${dur}` : '思考过程';
  } else if (!images.length && toolCount === 0 && blocks.length > 0) {
    icon = 'terminal';
    actionText = english ? 'Process details' : '过程记录';
  }

  let statusNote = '';
  if (failedCount > 0) {
    statusNote = english ? `${failedCount} failed` : `${failedCount} 项失败`;
  } else if (interruptedCount > 0) {
    statusNote = english ? `${interruptedCount} stopped` : `${interruptedCount} 项已停止`;
  }

  const imageText = images.length
    ? (english
        ? `Viewed ${images.length} image${images.length === 1 ? '' : 's'}`
        : `查看了 ${images.length} 张图片`)
    : '';

  return {
    actionText,
    statusNote,
    icon,
    images,
    imageText,
    toolCount,
    reasonCount,
    failedCount,
    interruptedCount,
    hasSummaryRow: !!actionText,
    hasImages: images.length > 0,
  };
}

function blockTimestamp(block) {
  for (const raw of [block?.startedAt, block?.endedAt, block?.created_at]) {
    if (typeof raw === 'number' && Number.isFinite(raw)) return raw;
    if (typeof raw === 'string') {
      const parsed = Date.parse(raw);
      if (Number.isFinite(parsed)) return parsed;
    }
  }
  return NaN;
}

export function buildTurnLayout(turn, humans = []) {
  const groups = [];
  let processIndex = 0;

  for (const block of turn?.process || []) {
    if (!block || block.kind === 'error') continue;
    if (block.kind === 'steer') {
      groups.push({ kind: 'steer', key: block.id || `steer-${groups.length}`, steer: block });
    } else if (block.kind === 'answer' || block.kind === 'text') {
      groups.push({ kind: 'answer', key: block.id || `answer-${groups.length}`, content: block.content });
    } else {
      const last = groups.at(-1);
      if (last?.kind === 'process') {
        last.blocks.push(block);
      } else {
        groups.push({
          kind: 'process',
          key: `process-${block.id || processIndex++}`,
          blocks: [block],
          humansByBlock: new Map(),
          segmentHumans: [],
          humans: [],
        });
      }
    }
  }

  const processGroups = groups.filter(group => group.kind === 'process');
  const allBlocks = [];
  for (const group of processGroups) {
    for (const block of group.blocks) {
      allBlocks.push({ group, block });
    }
  }

  const trailingHumans = [];

  for (const record of humans || []) {
    if (!record) continue;
    let matched = null;

    // 1. Exact execution_id match on a tool block.
    if (record.execution_id) {
      matched = allBlocks.find(({ block }) => block.kind === 'tool' && block.executionId === record.execution_id) || null;
    }
    // 2. Exact tool_call_id match on a tool block.
    if (!matched && record.tool_call_id) {
      matched = allBlocks.find(({ block }) => block.kind === 'tool' && block.toolCallId === record.tool_call_id) || null;
    }
    // 3. Fallback by react_iter / phase.
    if (!matched && record.react_iter != null) {
      const phase = String(record.react_iter);
      matched = allBlocks.findLast(({ block }) => block.kind === 'tool' && block.phase === phase)
        || allBlocks.findLast(({ block }) => block.phase === phase)
        || null;
    }
    // 4. Fallback by created_at timestamp against timed blocks.
    if (!matched && allBlocks.length > 0) {
      const created = Date.parse(record.created_at || '');
      if (Number.isFinite(created)) {
        const timed = allBlocks.filter(({ block }) => Number.isFinite(blockTimestamp(block)));
        if (timed.length > 0) {
          matched = timed.findLast(({ block }) => blockTimestamp(block) <= created) || timed[0];
        }
      }
    }

    if (matched) {
      const { group, block } = matched;
      const list = group.humansByBlock.get(block.id) || [];
      list.push(record);
      group.humansByBlock.set(block.id, list);
      group.humans.push(record);
    } else if (processGroups.length > 0 && record.status !== 'pending') {
      // Completed card belonging to this turn without a direct tool anchor stays
      // attached to the latest process segment rather than after the final answer.
      const fallbackGroup = processGroups.at(-1);
      fallbackGroup.segmentHumans.push(record);
      fallbackGroup.humans.push(record);
    } else {
      trailingHumans.push(record);
    }
  }

  return { groups, trailingHumans };
}
