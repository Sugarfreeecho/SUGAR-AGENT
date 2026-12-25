const aggregateChanges = new Map();
const aggregateRecency = [];
let activeAggregate = null;
let drawer = null;
let bar = null;
let pubarHandle = null;
let cardHost = null;
let panelObserver = null;
let resizeObserver = null;
let processObserver = null;
let sessionObserver = null;
let scanTimer = null;
let renderFrame = null;
let viewportFrame = null;
let mountedSessionId = '';
const aggregateOwners = new WeakMap();
const workspaceReviewUpdates = new Map();
const reviewStatuses = new Map();
const reviewStatusesByTurn = new Map();
let currentReviewState = { state: 'unloaded' };
let currentViewedTurnKey = '';
let renderedTurnKey = '';
let clippingAncestors = new WeakMap();

export function reviewStatusKey(status) {
    return [status.session_id || '', status.run_id || '', status.tool_call_id || '',
        status.stage === 'batch_flush' ? 'batch_flush' : 'tool'].join('\u0000');
}
export function acceptReviewStatus(previous, incoming) {
    return !previous || Number(incoming.at || 0) >= Number(previous.at || 0);
}
export function reviewStatusState(statuses, hasRecordedChanges = false) {
    let count = 0; let unreviewedCalls = 0; let declaredPaths = false; let failure = null;
    for (const status of statuses || []) {
        count += 1;
        if (!failure && status.status === 'failed') failure = status;
        if (status.coverage === 'unavailable') unreviewedCalls += 1;
        if (status.coverage === 'declared_paths') declaredPaths = true;
    }
    if (failure) return { state: 'failed', reason: String(failure.reason || '') };
    if (unreviewedCalls) return {
        state: hasRecordedChanges || unreviewedCalls < count ? 'partial' : 'unavailable',
        unreviewedCalls,
    };
    if (declaredPaths) return { state: 'partial' };
    return { state: count ? 'checked' : 'unloaded' };
}
function rememberReviewStatus(status, detail) {
    if (!status || !['checked', 'failed'].includes(status.status)) return false;
    const key = reviewStatusKey(status);
    const previous = reviewStatuses.get(key);
    if (!acceptReviewStatus(previous && previous.status, status)) return false;
    const aggregate = detail && detail.aggregate;
    let uiTurnKey = aggregate ? inferredAggregateTurnId(aggregate) : (previous && previous.uiTurnKey) || '';
    if (!uiTurnKey) {
        const stream = document.getElementById('chat-stream');
        const users = stream ? stream.querySelectorAll('.msg-wrap--user[data-event-index]') : [];
        const eventIndex = detail && detail.eventIndex;
        users.forEach(function (user) {
            const index = String(user.getAttribute('data-event-index') || '');
            if (eventIndex == null || Number(index) <= Number(eventIndex)) uiTurnKey = index;
        });
    }
    if (previous && previous.uiTurnKey !== uiTurnKey) {
        reviewStatusesByTurn.get(previous.uiTurnKey)?.delete(key);
    }
    if (!reviewStatusesByTurn.has(uiTurnKey)) reviewStatusesByTurn.set(uiTurnKey, new Map());
    reviewStatusesByTurn.get(uiTurnKey).set(key, status);
    reviewStatuses.set(key, { status, uiTurnKey });
    return true;
}
function statusForViewedTurn(hasRecordedChanges = false) {
    const range = viewedTurnRange();
    const key = range ? range.key : latestRootTurnId();
    renderedTurnKey = key;
    return reviewStatusState(reviewStatusesByTurn.get(key)?.values() || [], hasRecordedChanges);
}
function reviewStateText(state, hasRecordedChanges = false) {
    if (state.state !== 'failed') return '';
    const recorded = hasRecordedChanges ? t('已记录上述改动；', 'The changes above are recorded; ') : '';
    return recorded + (hasRecordedChanges
        ? t('部分改动审查失败：', 'Some change reviews failed: ')
        : t('改动审查未记录：', 'Change review failed: ')) + state.reason;
}
function reviewStateHtml(state) {
    return reviewStateText(state).replace(/[&<>"']/g, ch => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]));
}

function zh() {
    return String(document.documentElement.lang || 'zh').toLowerCase().startsWith('zh');
}
function t(cn, en) { return zh() ? cn : en; }
function activeSessionId() {
    // The sidebar may filter/collapse the active row. The app's session is
    // authoritative; currentSessionId lives in its shared scope, not on window.
    const dock = globalThis.MyAgentDock;
    if (dock && typeof dock.sessionId === 'function') {
        const sessionId = String(dock.sessionId() || '');
        return sessionId && typeof dock.surfaceKey === 'function'
            ? String(dock.surfaceKey(sessionId) || sessionId) : sessionId;
    }
    const stream = document.getElementById('chat-stream');
    const owner = stream && (stream.dataset.sessionId || stream.dataset.cacheSessionId);
    if (owner) return String(owner);
    const row = document.querySelector('#sessions-list .session-item.active[data-session-id]');
    if (row) return String(row.dataset.sessionId || '');
    if (typeof globalThis.currentSessionId === 'string') return globalThis.currentSessionId;
    return '';
}
function aggregateSessionId(aggregate, detail) {
    if (!aggregate || !aggregate.closest) return '';
    const explicit = String((detail && detail.rootSessionId) || '');
    if (explicit) return explicit;
    const stream = aggregate.closest('.chat-stream');
    if (stream) {
        const streamSession = String(stream.dataset.sessionId || stream.dataset.cacheSessionId || '');
        if (streamSession) return streamSession;
        if (stream.id === 'chat-stream') return mountedSessionId || activeSessionId();
    }
    return '';
}
function aggregateIsCurrent(aggregate) {
    if (!aggregate || !aggregate.isConnected || !mountedSessionId) return false;
    const owner = aggregateOwners.get(aggregate) || aggregateSessionId(aggregate);
    if (owner && owner !== mountedSessionId) return false;
    const stream = aggregate.closest('.chat-stream');
    return Boolean(stream && stream.id === 'chat-stream');
}
function changesOf(aggregate) {
    if (!aggregateChanges.has(aggregate)) aggregateChanges.set(aggregate, new Map());
    return aggregateChanges.get(aggregate);
}
function latestRootTurnId() {
    const stream = document.getElementById('chat-stream');
    if (!stream) return '';
    const turns = stream.querySelectorAll('.msg-wrap--user[data-event-index]');
    if (!turns.length) return '';
    return String(turns[turns.length - 1].getAttribute('data-event-index') || '');
}
/* 「一轮」口径（见 frontend/src/app/modules/message-rendering.js 术语统一注记）：
   一条非追问用户输入 → 下一条非追问用户输入或链路结束；user_steer 是轮内消息、不切轮。
   改动审查的关联区域 = 当前轮的用户问题 → 对应 final 卡片。 */
function latestTurnRange(stream, users) {
    stream = stream || document.getElementById('chat-stream');
    if (!stream) return null;
    users = users || stream.querySelectorAll('.msg-wrap--user[data-event-index]');
    if (!users.length) return null;
    const start = users[users.length - 1];
    let end = start;
    for (let node = start.nextElementSibling; node; node = node.nextElementSibling) {
        if (node.classList && node.classList.contains('msg-wrap--user')) break;
        end = node;
    }
    return { stream, start, end };
}
function nodeWithinTurnRange(node, range) {
    if (!node || !range) return false;
    if (!range.stream.contains(node)) return false;
    if (node === range.start || node === range.end) return true;
    if (!(range.start.compareDocumentPosition(node) & 4)) return false; // DOCUMENT_POSITION_FOLLOWING
    return Boolean(range.end.compareDocumentPosition(node) & 2); // DOCUMENT_POSITION_PRECEDING
}
/* 正在「查看」的轮（视口口径）：贴近底部 = 最新轮；否则取视口中线以上最近一条用户消息所在轮。 */
function scrollViewportOf(stream) {
    let node = stream && stream.parentElement;
    while (node && node !== document.documentElement) {
        const style = typeof globalThis.getComputedStyle === 'function'
            ? globalThis.getComputedStyle(node) : null;
        if (style && (overflowClips(style.overflowY) || overflowClips(style.overflow))) return node;
        node = node.parentElement;
    }
    return null;
}
function reviewViewport(stream) {
    const container = scrollViewportOf(stream) || stream;
    let inset = 0;
    if (pubarHandle && typeof pubarHandle.getNarrowHeight === 'function') {
        inset = pubarHandle.getNarrowHeight();
    } else if (bar && !bar.hidden) {
        const style = getComputedStyle(bar);
        inset = bar.getBoundingClientRect().height
            + (parseFloat(style.marginTop) || 0) + (parseFloat(style.marginBottom) || 0);
    }
    // A narrow entry consumes composer space and shrinks the message viewport.
    // Use bounds without that contribution so showing/hiding the review cannot
    // change which turn/process is selected and trigger the reverse transition.
    return { container, inset: Math.max(0, Number(inset) || 0) };
}
function viewedTurnRange(stream, users) {
    stream = stream || document.getElementById('chat-stream');
    if (!stream) return null;
    users = users || stream.querySelectorAll('.msg-wrap--user[data-event-index]');
    if (!users.length) return null;
    const viewport = reviewViewport(stream);
    const container = viewport.container;
    let nearBottom = false;
    if (typeof container.scrollTop === 'number' && Number(container.clientHeight) > 0) {
        nearBottom = container.scrollTop + container.clientHeight + viewport.inset >= container.scrollHeight - 24;
    }
    const cr = container.getBoundingClientRect ? container.getBoundingClientRect() : { top: 0, height: 0 };
    const pivot = cr.top + (cr.height + viewport.inset) * 0.5;
    let chosen = null;
    if (!nearBottom) {
        // 用户轮次按文档流排序，二分定位视口中线之前最近的一轮。
        // 长历史不再在每个滚动帧读取所有用户消息的位置。
        let low = 0, high = users.length;
        while (low < high) {
            const mid = Math.floor((low + high) / 2);
            if (users[mid].getBoundingClientRect().top <= pivot) low = mid + 1;
            else high = mid;
        }
        if (low > 0) chosen = users[low - 1];
    }
    if (nearBottom) chosen = users[users.length - 1];
    if (!chosen) chosen = users[0];
    let end = chosen;
    for (let node = chosen.nextElementSibling; node; node = node.nextElementSibling) {
        if (node.classList && node.classList.contains('msg-wrap--user')) break;
        end = node;
    }
    return { stream, start: chosen, end, key: String(chosen.getAttribute('data-event-index') || ''), viewport };
}
function turnRangeAggregate(range) {
    if (!range) return null;
    let last = null;
    range.stream.querySelectorAll('.process-aggregate').forEach(function (aggregate) {
        if (nodeWithinTurnRange(aggregate, range)) last = aggregate;
    });
    return last;
}

function inferredAggregateTurnId(aggregate) {
    if (!aggregate) return '';
    const remembered = String(aggregate.dataset.changeReviewTurnId || '');
    if (remembered) return remembered;
    let sibling = aggregate.previousElementSibling;
    while (sibling) {
        if (sibling.matches && sibling.matches('.msg-wrap--user[data-event-index]')) {
            return String(sibling.getAttribute('data-event-index') || '');
        }
        sibling = sibling.previousElementSibling;
    }
    return latestRootTurnId();
}
function turnKeyOf(aggregate) {
    return String(aggregate && aggregate.dataset.changeReviewTurnToken
        || inferredAggregateTurnId(aggregate) || '');
}
function displayTurnRows(aggregate) {
    const key = turnKeyOf(aggregate);
    const merged = new Map();
    aggregateChanges.forEach(function (_rows, candidate) {
        if (!aggregateIsCurrent(candidate) || turnKeyOf(candidate) !== key) return;
        displayRows(candidate).forEach(function (row) {
            const rowKey = `${row._sessionId || ''}\0${row.snapshot_id || row.path || ''}`;
            const previous = merged.get(rowKey);
            if (!previous || Number(previous.revision || 0) <= Number(row.revision || 0)) merged.set(rowKey, row);
        });
    });
    return Array.from(merged.values());
}
function activeRows(aggregate) {
    return sessionRows(aggregate).filter(function (row) {
        return row.effective !== false && row.reverted !== true;
    });
}
function sessionRows(aggregate) {
    return Array.from(changesOf(aggregate).values()).filter(function (row) {
        return row && row._rootSessionId === mountedSessionId;
    });
}
function displayRows(aggregate) {
    // Everything still actionable or still meaningful to show: net changes
    // plus reverted ones (they can be restored from the same panel).
    return sessionRows(aggregate).filter(function (row) {
        return row.reverted === true || row.effective !== false;
    });
}
export function splitReviewRows(rows) {
    const active = [];
    const reverted = [];
    (Array.isArray(rows) ? rows : []).forEach(function (row) {
        if (!row) return;
        (row.reverted === true ? reverted : active).push(row);
    });
    return { active: active, reverted: reverted };
}
function isExpanded(aggregate) {
    if (!aggregate) return false;
    return !aggregate.classList.contains('is-collapsed');
}
function remember(aggregate) {
    const index = aggregateRecency.indexOf(aggregate);
    if (index >= 0) aggregateRecency.splice(index, 1);
    aggregateRecency.push(aggregate);
}

export function chooseVisibleChangeReviewIndex(metrics) {
    let best = -1;
    (Array.isArray(metrics) ? metrics : []).forEach(function (item, index) {
        if (!item || Number(item.visibleHeight || 0) <= 1 || Number(item.ratio || 0) <= 0) return;
        if (best < 0) { best = index; return; }
        const current = metrics[best];
        const ratioDelta = Number(item.ratio || 0) - Number(current.ratio || 0);
        if (Math.abs(ratioDelta) > 0.001) {
            if (ratioDelta > 0) best = index;
            return;
        }
        const centerDelta = Number(item.centerDistance || 0) - Number(current.centerDistance || 0);
        if (Math.abs(centerDelta) > 0.001) {
            if (centerDelta < 0) best = index;
            return;
        }
        const heightDelta = Number(item.visibleHeight || 0) - Number(current.visibleHeight || 0);
        if (Math.abs(heightDelta) > 0.5) {
            if (heightDelta > 0) best = index;
            return;
        }
        if (Boolean(item.preferred) !== Boolean(current.preferred)) {
            if (item.preferred) best = index;
            return;
        }
        if (Number(item.recency || 0) > Number(current.recency || 0)) best = index;
    });
    return best;
}
function overflowClips(style) {
    return /^(auto|scroll|hidden|clip)$/.test(String(style || '').toLowerCase());
}
function clippingParents(aggregate) {
    const cached = clippingAncestors.get(aggregate);
    if (cached) return cached;
    const parents = [];
    let node = aggregate && aggregate.parentElement;
    while (node && node !== document.documentElement) {
        const style = typeof globalThis.getComputedStyle === 'function'
            ? globalThis.getComputedStyle(node) : null;
        if (style && (overflowClips(style.overflowY) || overflowClips(style.overflow))) parents.push(node);
        node = node.parentElement;
    }
    clippingAncestors.set(aggregate, parents);
    return parents;
}
function visibilityMetric(aggregate, viewport) {
    if (!aggregate || !aggregate.getBoundingClientRect) return null;
    const rect = aggregate.getBoundingClientRect();
    const documentHeight = document.documentElement && document.documentElement.clientHeight;
    let top = 0;
    let bottom = Math.max(0, Number(documentHeight || globalThis.innerHeight || 0));
    clippingParents(aggregate).forEach(function (parent) {
        if (!parent.isConnected || !parent.getBoundingClientRect) return;
        const bounds = parent.getBoundingClientRect();
        top = Math.max(top, bounds.top);
        bottom = Math.min(bottom, bounds.bottom
            + (viewport && parent === viewport.container ? viewport.inset : 0));
    });
    const visibleTop = Math.max(top, rect.top);
    const visibleBottom = Math.min(bottom, rect.bottom);
    const visibleHeight = Math.max(0, visibleBottom - visibleTop);
    const availableHeight = Math.max(0, bottom - top);
    const comparableHeight = Math.min(Math.max(0, rect.height), availableHeight);
    return {
        visibleHeight,
        ratio: comparableHeight > 0 ? Math.min(1, visibleHeight / comparableHeight) : 0,
        centerDistance: availableHeight > 0
            ? Math.abs(((visibleTop + visibleBottom) / 2) - ((top + bottom) / 2)) / availableHeight
            : Number.POSITIVE_INFINITY,
        preferred: aggregate === activeAggregate,
        recency: aggregateRecency.indexOf(aggregate),
    };
}
export function pickReviewedTurnKey(viewedKey, latestKey) {
    /* 审查关联以「正在查看的轮」为准；查看轮未知时退回最新轮。 */
    return String(viewedKey || latestKey || '');
}
export function viewportFallbackAllowed(viewedKey, latestKey) {
    /* “过程框收起也关联显示”的兜底仅当正在查看的轮就是最新轮时生效；切到别的轮次 → 收起。 */
    return Boolean(latestKey) && (!viewedKey || viewedKey === latestKey);
}
function viewportAggregate() {
    const stream = document.getElementById('chat-stream');
    const users = stream ? stream.querySelectorAll('.msg-wrap--user[data-event-index]') : [];
    const viewed = viewedTurnRange(stream, users);
    const latest = latestTurnRange(stream, users);
    const latestKey = latest ? String(latest.start.getAttribute('data-event-index') || '') : '';
    const reviewedKey = pickReviewedTurnKey(viewed && viewed.key, latestKey);
    currentViewedTurnKey = reviewedKey;
    const candidates = [];
    const metrics = [];
    aggregateChanges.forEach(function (_rows, aggregate) {
        if (!aggregateIsCurrent(aggregate) || !isExpanded(aggregate) || !displayRows(aggregate).length) return;
        /* 关联按轮：只取「正在查看的那一轮」的过程框。 */
        if (reviewedKey && inferredAggregateTurnId(aggregate) !== reviewedKey) return;
        candidates.push(aggregate);
        metrics.push(visibilityMetric(aggregate, viewed && viewed.viewport));
    });
    const index = chooseVisibleChangeReviewIndex(metrics);
    if (index >= 0) return candidates[index];
    /* 关联区域放宽（仅当正在查看的轮就是最新轮）：过程框收起（轮已结束/手动收起）时，
       本轮改动仍关联显示，直到下一轮用户消息出现；切到别的轮次 → 收起。 */
    if (!viewportFallbackAllowed(viewed && viewed.key, latestKey)) return null;
    if (!latest) return null;
    let fallback = null;
    aggregateChanges.forEach(function (_rows, aggregate) {
        if (!aggregateIsCurrent(aggregate) || !displayRows(aggregate).length) return;
        if (nodeWithinTurnRange(aggregate, latest)) fallback = aggregate;
    });
    return fallback;
}
function syncActiveAggregateToViewport(options) {
    const next = viewportAggregate();
    const changed = next !== activeAggregate || currentViewedTurnKey !== renderedTurnKey;
    activeAggregate = next;
    if (changed && !(options && options.deferRender)) scheduleRender();
    return changed;
}
function scheduleViewportSync() {
    if (viewportFrame !== null) return;
    const enqueue = typeof globalThis.requestAnimationFrame === 'function'
        ? globalThis.requestAnimationFrame.bind(globalThis)
        : function (callback) { return globalThis.setTimeout(callback, 0); };
    viewportFrame = enqueue(function () {
        viewportFrame = null;
        syncActiveAggregateToViewport();
    });
}
export function hasLineStats(row) {
    return row.added != null && row.removed != null
        && Number.isFinite(Number(row.added)) && Number.isFinite(Number(row.removed));
}
function omittedReasonLabel(reason) {
    return reason === 'binary' ? t('二进制', 'binary')
        : reason === 'too_many_lines' ? t('超 20,000 行', 'over 20,000 lines')
        : reason === 'too_complex' ? t('改动过于复杂', 'too complex')
        : reason === 'snapshot_missing' ? t('未保存基线内容', 'no baseline content')
        : t('超过 1 MiB', 'over 1 MiB');
}
export function stats(rows) {
    let added = 0; let removed = 0; let omitted = 0;
    const reasons = {};
    rows.forEach(function (row) {
        if (hasLineStats(row)) {
            added += Number(row.added); removed += Number(row.removed);
            return;
        }
        const reason = String(row.diff_omitted_reason || '');
        if (reason === 'directory') return;
        omitted += 1;
        const key = reason || 'too_large_bytes';
        reasons[key] = (reasons[key] || 0) + 1;
    });
    return { added, removed, omitted, reasons };
}
function statsTitle(value) {
    const lines = [t(
        '统计口径：一条非追问用户输入到下一条非追问用户输入（或链路结束）为一轮；追问不切轮。显示该用户轮内的净变更，已还原或改回原样的改动不计入。',
        'Scope: one user turn runs from a non-follow-up user message to the next such message (or the end of the chain). Follow-ups stay in the same turn. Reverted and no-op changes are excluded.')];
    const reasons = value.reasons || {};
    const breakdown = Object.keys(reasons).filter(function (reason) {
        return reasons[reason];
    }).map(function (reason) {
        return `${omittedReasonLabel(reason)} ${reasons[reason]}`;
    });
    if (breakdown.length) {
        lines.push(t('未统计行数的文件：', 'Files without line stats: ') + breakdown.join(' · '));
    }
    return lines.join('\n');
}
function appendColoredStats(container, value, includeOmitted) {
    if (!container) return;
    const add = document.createElement('span'); add.className = 'change-review-stat-added';
    add.textContent = `+${value.added}`;
    const remove = document.createElement('span'); remove.className = 'change-review-stat-removed';
    remove.textContent = `−${value.removed}`;
    container.append(add, document.createTextNode(' '), remove);
    if (!includeOmitted) return;
    if (value.omitted) {
        container.append(document.createTextNode(
            ` · ${value.omitted} ${t('个文件未统计行数', 'files without line stats')}`));
    }
    globalThis.setUiHoverTip?.(container, statsTitle(value));
}
function setSummary(container, active, reverted, compact) {
    if (!container) return;
    container.replaceChildren();
    if (!active.length) {
        if (reverted.length) {
            container.append(document.createTextNode(
                `${reverted.length} ${t('个文件已撤销，可恢复', 'files reverted, restorable')}`));
        }
        globalThis.setUiHoverTip?.(container, container.textContent);
        return;
    }
    const value = stats(active);
    if (compact) {
        appendColoredStats(container, value, false);
        globalThis.setUiHoverTip?.(container, statsTitle(value));
        return;
    }
    container.append(document.createTextNode(`${active.length} ${t('个文件', 'files')} · `));
    appendColoredStats(container, value, true);
    if (reverted.length) {
        container.append(document.createTextNode(` · ${reverted.length} ${t('已撤销', 'reverted')}`));
    }
}
/* 窄态条目摘要（HTML）：N 个文件 · <i class="pn-add">+x</i> <i class="pn-del">−y</i> */
function narrowSummaryHtml(parts) {
    if (!parts.active.length) {
        return parts.reverted.length
            ? `${parts.reverted.length} ${t('个文件已撤销，可恢复', 'files reverted, restorable')}`
            : '';
    }
    const value = stats(parts.active);
    let html = `${parts.active.length} ${t('个文件', 'files')} · `
        + `<i class="pn-add">+${value.added}</i> <i class="pn-del">−${value.removed}</i>`;
    if (parts.reverted.length) html += ` · ${parts.reverted.length} ${t('已撤销', 'reverted')}`;
    return html;
}
const pendingBadgeTimers = new WeakMap();

function updateBadge(aggregate) {
    if (!aggregate || !aggregate.querySelector) return;
    const rows = displayTurnRows(aggregate);
    let badge = aggregate.querySelector('.change-review-process-badge');
    if (!rows.length) {
        if (badge) badge.remove();
        return;
    }
    if (!badge) {
        badge = document.createElement('button');
        badge.type = 'button';
        badge.className = 'change-review-process-badge';
        badge.setAttribute('aria-label', t('查看本轮改动', 'View changes for this turn'));
        badge.addEventListener('click', function (event) {
            event.stopPropagation();
            openDetails();
        });
        const title = aggregate.querySelector('.process-aggregate-title');
        const wrap = aggregate.querySelector('.process-aggregate-title-wrap');
        if (title) title.appendChild(badge);
        else if (wrap) wrap.insertBefore(badge, wrap.querySelector('.process-aggregate-stats'));
    }
    const parts = splitReviewRows(rows);
    const value = stats(parts.active);
    const lineStatsReady = parts.active.length
        ? (value.added > 0 || value.removed > 0
            || parts.active.some(function (row) { return hasLineStats(row); }))
        : true;
    if (parts.active.length && !lineStatsReady) {
        // 行数统计尚未就绪（历史回放 / 统计后到）：先静默隐藏，等真实数字一次到位，
        // 避免 badge 先渲染 +0 −0（灰白）再跳变成 +N −M（红绿）的闪烁。
        if (!pendingBadgeTimers.has(badge)) {
            pendingBadgeTimers.set(badge, globalThis.setTimeout(function () {
                pendingBadgeTimers.delete(badge);
                if (!badge.isConnected || !badge.hidden) return;
                badge.hidden = false;
                badge.replaceChildren(document.createTextNode(
                    `${parts.active.length} ${t('个文件', 'files')}`));
                if (value.omitted) globalThis.setUiHoverTip?.(badge, statsTitle(value));
            }, 1500));
        }
        badge.hidden = true;
        return;
    }
    if (pendingBadgeTimers.has(badge)) {
        globalThis.clearTimeout(pendingBadgeTimers.get(badge));
        pendingBadgeTimers.delete(badge);
    }
    badge.hidden = false;
    badge.replaceChildren();
    if (parts.active.length) {
        appendColoredStats(badge, value, true);
        if (parts.reverted.length) {
            badge.append(document.createTextNode(` · ${parts.reverted.length} ${t('已撤销', 'reverted')}`));
        }
    } else {
        badge.append(document.createTextNode(`${parts.reverted.length} ${t('已撤销', 'reverted')}`));
    }
}
function updateTurnBadges(turnKey) {
    aggregateChanges.forEach(function (_rows, aggregate) {
        if (!turnKey || turnKeyOf(aggregate) === turnKey) updateBadge(aggregate);
    });
}
function formatBytes(value) {
    const number = Number(value) || 0;
    if (number < 1024) return `${number} B`;
    if (number < 1048576) return `${(number / 1024).toFixed(1)} KiB`;
    return `${(number / 1048576).toFixed(1)} MiB`;
}
function button(label, className) {
    const el = document.createElement('button');
    el.type = 'button';
    el.className = className || '';
    el.textContent = label;
    return el;
}
function omittedText(row) {
    const reason = String(row.diff_omitted_reason || '');
    const why = reason === 'directory' ? t('目录结构', 'Directory structure')
        : reason === 'binary' ? t('二进制文件', 'Binary file')
        : reason === 'too_many_lines' ? t('超过 20,000 行', 'More than 20,000 lines')
        : reason === 'too_complex' ? t('改动较复杂，已省略逐行预览；仍可撤销', 'Line preview omitted for complex changes; undo is available')
        : reason === 'snapshot_missing' ? t('未保存基线内容，无法预览或撤销', 'No baseline content was saved; preview and undo are unavailable')
            : t('超过 1 MiB', 'Larger than 1 MiB');
    const before = row.before || {}; const after = row.after || {};
    return `${why} · ${formatBytes(before.bytes)} / ${before.lines || 0} ${t('行', 'lines')} → `
        + `${formatBytes(after.bytes)} / ${after.lines || 0} ${t('行', 'lines')}`;
}
function markRows(snapshotIds, reverted) {
    const ids = new Set(snapshotIds || []);
    aggregateChanges.forEach(function (rows, aggregate) {
        rows.forEach(function (row) {
            if (ids.has(String(row.snapshot_id || ''))) {
                row.reverted = reverted; row.effective = !reverted;
            }
        });
        updateBadge(aggregate);
    });
    updateTurnBadges();
    syncActiveAggregateToViewport({ deferRender: true });
    render();
}
function markReverted(snapshotIds) {
    markRows(snapshotIds, true);
}
function markRestored(snapshotIds) {
    markRows(snapshotIds, false);
}
function renderFile(row, options) {
    options = options || {};
    const reverted = row.reverted === true;
    const item = document.createElement('article'); item.className = 'change-review-file';
    if (reverted) item.classList.add('is-reverted');
    item.dataset.snapshotId = String(row.snapshot_id || '');
    const head = document.createElement('div'); head.className = 'change-review-file-head';
    const toggle = button('', 'change-review-file-toggle');
    const path = document.createElement('span'); path.className = 'change-review-path'; path.textContent = row.path || '';
    globalThis.setUiHoverTip?.(path, row.path || '');
    const count = document.createElement('span'); count.className = 'change-review-count';
    if (!hasLineStats(row)) {
        count.textContent = t('未统计', 'no line stats');
        globalThis.setUiHoverTip?.(count, omittedText(row));
    } else {
        appendColoredStats(count, { added: Number(row.added) || 0, removed: Number(row.removed) || 0 }, false);
        globalThis.setUiHoverTip?.(count, `${t('新增', 'Added')} ${Number(row.added) || 0} · ${t('删除', 'Removed')} ${Number(row.removed) || 0}`);
    }
    toggle.append(path, count);
    item.classList.add('change-review-file--link');
    toggle.setAttribute('aria-label', `${t('查看改动', 'View changes')}: ${row.path || ''}`);
    if (reverted) {
        const tag = document.createElement('span');
        tag.className = 'change-review-reverted-tag';
        tag.textContent = t('已撤销', 'Reverted');
        head.append(toggle, tag);
    } else head.append(toggle);
    item.appendChild(head);
    toggle.addEventListener('click', function () {
        if (typeof options.onOpen === 'function') options.onOpen(row);
    });
    return item;
}
function renderReviewHost(host, rows, options) {
    options = options || {};
    const list = host.querySelector('.change-review-list'); list.replaceChildren();
    rows.forEach(function (row) {
        list.appendChild(renderFile(row, {
            onOpen: options.onOpen,
        }));
    });
    const state = options.reviewState || { state: 'unloaded' };
    // Coverage limits do not establish that files were missed; show actual failures only.
    if (state.state === 'failed') {
        const message = document.createElement('div');
        message.className = 'change-review-status is-error';
        message.setAttribute('role', 'alert');
        message.textContent = reviewStateText(state, rows.length > 0);
        list.appendChild(message);
    }
    const parts = splitReviewRows(rows);
    const summary = host.querySelector('.change-review-summary');
    setSummary(summary, parts.active, parts.reverted, host.classList.contains('change-review-card'));
    const view = host.querySelector('.change-review-view');
    if (view) {
        view.hidden = !options.showView || !rows.length;
        view.onclick = function () { openDetails(); };
    }
}
function buildCard() {
    const card = document.createElement('div');
    card.className = 'change-review-card';
    card.innerHTML = `<header class="change-review-head">`
        + `<strong>${t('改动审查', 'Change review')}</strong>`
        + `<div class="change-review-summary"></div>`
        + `<button type="button" class="change-review-view" aria-label="${t('查看', 'View')}"><span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="open_in_new"></span></button>`
        + `</header><div class="change-review-list"></div>`;
    globalThis.setUiHoverTip?.(card.querySelector('.change-review-view'), t('查看本轮改动', 'View changes for this turn'));
    return card;
}
function shell(className) {
    const host = document.createElement('aside'); host.className = className;
    host.appendChild(buildCard());
    return host;
}
function openDetails(selectedRow) {
    const aggregate = activeAggregate;
    const payload = {
        turnId: inferredAggregateTurnId(aggregate),
        turnToken: turnKeyOf(aggregate),
        snapshotId: selectedRow && selectedRow.snapshot_id,
        path: selectedRow && selectedRow.path,
    };
    const open = function () {
        if (globalThis.MyAgentDock && typeof globalThis.MyAgentDock.openChangeReview === 'function') {
            globalThis.MyAgentDock.openChangeReview(payload);
        }
    };
    if (globalThis.MyAgentDock && typeof globalThis.MyAgentDock.openChangeReview === 'function') open();
    else document.addEventListener('myagent:dock-ready', open, { once: true });
}
function hasRoom() {
    const stage = document.querySelector('.chat-stage'); const panel = document.querySelector('.panel-inner');
    if (!stage || !panel) return false;
    const spare = Math.max(0, (stage.getBoundingClientRect().width - panel.getBoundingClientRect().width) / 2);
    const goal = document.getElementById('chat-todo-plan');
    const goalWidth = goal && goal.classList.contains('is-open') ? goal.getBoundingClientRect().width + 12 : 0;
    return spare >= 224 + goalWidth;
}
function updatePlacement(visible) {
    if (pubarHandle) {
        pubarHandle.setVisible(Boolean(visible));
        const rows = visible && activeAggregate ? displayTurnRows(activeAggregate) : [];
        const parts = splitReviewRows(rows);
        pubarHandle.setCount(parts.active.length + parts.reverted.length);
        /* 窄态条目由公共栏统一承载（输入框上方）：条目含摘要与「查看」；点击条目本体打开浮窗。 */
        if (typeof pubarHandle.setNarrow === 'function') {
            pubarHandle.setNarrow({
                icon: 'diff',
                label: t('改动审查', 'Change review'),
                summaryHtml: rows.length && currentReviewState.state !== 'failed'
                    ? narrowSummaryHtml(parts) : reviewStateHtml(currentReviewState),
                summaryTip: rows.length ? statsTitle(stats(parts.active))
                    + (currentReviewState.state === 'failed'
                        ? '\n' + reviewStateText(currentReviewState) : '') : reviewStateText(currentReviewState),
                actions: rows.length ? [{ label: t('查看', 'View'), tip: t('查看本轮改动', 'View changes for this turn'), onClick: function () { openDetails(); } }] : [],
            });
        }
        bar.hidden = true;
        return;
    }
    const wide = visible && hasRoom();
    drawer.hidden = !wide; bar.hidden = !visible || wide;
    if (visible && !wide) {
        const rows = activeAggregate ? displayTurnRows(activeAggregate) : [];
        const summary = bar.querySelector('.change-review-bar-summary');
        const parts = splitReviewRows(rows);
        if (rows.length && currentReviewState.state !== 'failed') setSummary(summary, parts.active, parts.reverted);
        else summary.textContent = reviewStateText(currentReviewState);
        bar.querySelector('.change-review-view').hidden = !rows.length;
    }
}
function render() {
    const rows = activeAggregate ? displayTurnRows(activeAggregate) : [];
    /* 关联区域 = 当前轮（用户问题 → 对应 final 卡片）：过程框展开与否不再影响
       “这一轮的改动”是否关联显示。 */
    currentReviewState = statusForViewedTurn(rows.length > 0);
    const visible = Boolean(mountedSessionId && (rows.length || currentReviewState.state === 'failed'));
    if (visible && cardHost) renderReviewHost(cardHost, rows, {
        showView: true,
        onOpen: openDetails,
        reviewState: currentReviewState,
    });
    updatePlacement(visible);
}
function scheduleRender() {
    if (renderFrame !== null) return;
    const enqueue = typeof globalThis.requestAnimationFrame === 'function'
        ? globalThis.requestAnimationFrame.bind(globalThis)
        : function (callback) { return globalThis.setTimeout(callback, 0); };
    renderFrame = enqueue(function () {
        renderFrame = null;
        render();
    });
}
function scheduleScanExisting() {
    if (scanTimer !== null) return;
    scanTimer = globalThis.setTimeout(function () {
        scanTimer = null;
        scanExisting();
    }, 0);
}
export function acceptChangeUpdate(old, raw) {
    if (!old) return true;
    // Revisions restart at 1 for every run.  Only a stale event for the same
    // snapshot may be ignored; a different snapshot is a newer run's record
    // and must replace the previous one even at a lower revision.
    if (!old.snapshot_id || !raw || !raw.snapshot_id) return true;
    if (String(old.snapshot_id) !== String(raw.snapshot_id)) return true;
    return !(Number(old.revision || 0) > Number(raw.revision || 0));
}
export function workspaceReviewKey(event) {
    return [event.run_id || '', Number(event.react_iter || 0),
        Number(event.stream_seq || 0), event.tool_call_id || ''].join('\u0000');
}
export function mergeReviewChanges(existing, incoming) {
    const rows = new Map();
    (existing || []).concat(incoming || []).forEach(function (row) {
        if (!row || !row.path || !row.snapshot_id) return;
        const key = String(row.path).toLowerCase();
        if (acceptChangeUpdate(rows.get(key), row)) rows.set(key, row);
    });
    return Array.from(rows.values());
}
export function reviewUpdatesForTool(event, row, updates) {
    const data = (row && row.dataset) || {};
    const scope = Object.assign({}, event, {
        run_id: event.run_id || data.runId || '',
        react_iter: event.react_iter == null ? data.reactIter : event.react_iter,
        tool_call_id: event.tool_call_id || data.toolCallId || '',
    });
    if (event.stream_seq != null || data.streamSeq != null) {
        scope.stream_seq = event.stream_seq == null ? data.streamSeq : event.stream_seq;
        return updates.get(workspaceReviewKey(scope)) || [];
    }
    // Execution-record hydration retains run/iteration on the row but may omit
    // the stream sequence from its synthetic tool event. Match only inside that
    // execution scope; never fall back to a tool id across runs or iterations.
    if (!scope.run_id || !scope.tool_call_id) return [];
    let rows = [];
    let matches = 0;
    updates.forEach(function (changes, key) {
        const parts = key.split('\u0000');
        if (parts[0] === scope.run_id && Number(parts[1]) === Number(scope.react_iter || 0)
            && parts[3] === scope.tool_call_id) {
            rows = changes;
            matches += 1;
        }
    });
    return matches === 1 ? rows : [];
}
function applyTool(detail, options) {
    options = options || {};
    const event = detail && detail.event; let aggregate = detail && detail.aggregate;
    const owner = String((detail && detail.rootSessionId) || (detail && detail.sessionId) || '');
    if (owner && owner !== mountedSessionId) return false;
    const hasStatus = rememberReviewStatus(event && event.ui && event.ui.change_review_status, detail);
    if (hasStatus && !options.deferRender) scheduleRender();
    const updates = event && reviewUpdatesForTool(event, detail.row, workspaceReviewUpdates);
    const incoming = mergeReviewChanges(event && event.ui && event.ui.changes, updates);
    if (!incoming.length) return hasStatus;
    if (!aggregate && detail && detail.row) {
        /* 关联区域 = 当前轮（用户问题 → 对应 final 卡片）：行即便不在任何执行过程框内，
           只要落在当前轮区间内，也归属该轮。 */
        const range = latestTurnRange();
        if (range && nodeWithinTurnRange(detail.row, range)) aggregate = turnRangeAggregate(range);
    }
    if (!aggregate) {
        // 工具行已渲染但过程框尚未就绪（或正在移动）：安排一次重扫，尽快补挂改动统计，
        // 避免要等到下一个工具事件/整段重放才出现 +- 数字。
        scheduleScanExisting();
        return false;
    }
    const ownerSessionId = aggregateSessionId(aggregate, detail);
    if (!ownerSessionId || ownerSessionId !== mountedSessionId || !aggregateIsCurrent(aggregate)) {
        if (!ownerSessionId || ownerSessionId === mountedSessionId) scheduleScanExisting();
        return false;
    }
    aggregateOwners.set(aggregate, ownerSessionId);
    aggregate.dataset.changeReviewSessionId = ownerSessionId;
    const fallbackTurnId = inferredAggregateTurnId(aggregate);
    const incomingTurnToken = String((incoming[0] && incoming[0].turn_id) || fallbackTurnId || '');
    if (fallbackTurnId) aggregate.dataset.changeReviewTurnId = fallbackTurnId;
    if (incomingTurnToken) aggregate.dataset.changeReviewTurnToken = incomingTurnToken;
    const rows = changesOf(aggregate);
    incoming.forEach(function (raw) {
        if (!raw || !raw.snapshot_id || !raw.path) return;
        const old = rows.get(String(raw.path).toLowerCase());
        if (!acceptChangeUpdate(old, raw)) return;
        const enriched = Object.assign({}, raw, {
            _sessionId: String(raw._reviewSessionId || detail.sessionId || ''),
            _rootSessionId: ownerSessionId,
            _turnId: fallbackTurnId,
            _turnToken: String(raw.turn_id || incomingTurnToken || fallbackTurnId),
        });
        rows.set(String(raw.path).toLowerCase(), enriched);
        if (globalThis.MyAgentDock && typeof globalThis.MyAgentDock.registerChangeReviewRows === 'function') {
            globalThis.MyAgentDock.registerChangeReviewRows({ sessionId: ownerSessionId, rows: [enriched] });
        }
    });
    remember(aggregate); updateTurnBadges(turnKeyOf(aggregate));
    if (!options.deferRender) {
        syncActiveAggregateToViewport({ deferRender: true });
        scheduleRender();
    }
    return true;
}
function onToggle(detail) {
    const aggregate = detail && detail.aggregate;
    if (!aggregate || !aggregateChanges.has(aggregate) || !aggregateIsCurrent(aggregate)) return;
    if (detail.expanded && displayRows(aggregate).length) remember(aggregate);
    syncActiveAggregateToViewport({ deferRender: true });
    render();
}
function onUiEvent(detail) {
    const event = detail && detail.event;
    const ownerSessionId = String((detail && detail.rootSessionId) || (detail && detail.sessionId) || '');
    if (ownerSessionId && ownerSessionId !== mountedSessionId) return;
    const status = event && (event.change_review_status || (event.ui && event.ui.change_review_status));
    if (status && (event.change_review_status || status.status === 'failed'
        || reviewStatuses.has(reviewStatusKey(status))) && rememberReviewStatus(status, detail)) scheduleRender();
    if (event && event.type === 'file_changes_updated') {
        const key = workspaceReviewKey(event);
        const changes = (event.changes || []).map(function (row) {
            return Object.assign({}, row, {_reviewSessionId: event.session_id || detail.sessionId || ownerSessionId});
        });
        workspaceReviewUpdates.set(key, mergeReviewChanges(workspaceReviewUpdates.get(key), changes));
        // Also covers replay-before-lazy-tool-body: retain the scoped updates
        // until its tool row exists. Native tool events remain the normal path.
        scheduleScanExisting();
    }
    if (event && event.type === 'file_changes_reverted') markReverted(event.snapshot_ids || []);
    if (event && event.type === 'file_changes_restored') markRestored(event.snapshot_ids || []);
}
function scanExisting() {
    let found = false;
    const roots = [];
    const stream = document.getElementById('chat-stream');
    if (stream) roots.push(stream);
    /* 关联区域 = 当前轮（用户问题 → 对应 final 卡片）：行优先归属所在过程框；
       不在任何过程框内的行，回落归属当前轮的最后一个过程框。 */
    const range = latestTurnRange();
    const rangeAggregate = turnRangeAggregate(range);
    roots.forEach(function (root) { root.querySelectorAll('.feed-item.feed--tool').forEach(function (row) {
        if (!row._toolCallEvent) return;
        let aggregate = row.closest('.process-aggregate');
        if (!aggregate && rangeAggregate && nodeWithinTurnRange(row, range)) aggregate = rangeAggregate;
        if (!aggregate) return;
        const applied = applyTool({ event: row._toolCallEvent, row, aggregate,
            sessionId: row._toolCallEvent.session_id || mountedSessionId,
            rootSessionId: aggregateSessionId(aggregate) || mountedSessionId },
        { deferRender: true });
        found = found || Boolean(applied);
    }); });
    if (found) {
        syncActiveAggregateToViewport({ deferRender: true });
        scheduleRender();
    }
}
function resetForSession(nextSessionId) {
    workspaceReviewUpdates.clear();
    reviewStatuses.clear();
    reviewStatusesByTurn.clear();
    renderedTurnKey = currentViewedTurnKey = '';
    if (scanTimer !== null) {
        globalThis.clearTimeout(scanTimer);
        scanTimer = null;
    }
    if (renderFrame !== null) {
        if (typeof globalThis.cancelAnimationFrame === 'function') {
            globalThis.cancelAnimationFrame(renderFrame);
        } else globalThis.clearTimeout(renderFrame);
        renderFrame = null;
    }
    if (viewportFrame !== null) {
        if (typeof globalThis.cancelAnimationFrame === 'function') {
            globalThis.cancelAnimationFrame(viewportFrame);
        } else globalThis.clearTimeout(viewportFrame);
        viewportFrame = null;
    }
    mountedSessionId = String(nextSessionId || '');
    activeAggregate = null;
    aggregateChanges.clear();
    aggregateRecency.splice(0);
    clippingAncestors = new WeakMap();
    render();
}
function mount() {
    const stage = document.querySelector('.chat-stage'); const inner = document.querySelector('.panel-inner');
    if (!stage || !inner) return false;
    const pubar = globalThis.MyAgentPubar;
    if (pubar && typeof pubar.registerPane === 'function') {
        pubarHandle = pubar.registerPane({
            id: 'changes',
            label: '改动',
            order: 90,
        });
        if (pubarHandle && pubarHandle.host) {
            pubarHandle.setVisible(false);
            cardHost = buildCard();
            pubarHandle.host.appendChild(cardHost);
        } else {
            pubarHandle = null;
        }
    }
    if (!cardHost) {
        drawer = shell('change-review-drawer'); drawer.hidden = true; stage.appendChild(drawer);
        cardHost = drawer;
    }
    bar = document.createElement('div'); bar.className = 'change-review-bar'; bar.hidden = true;
    bar.innerHTML = `<strong>${t('改动审查', 'Change review')}</strong>`
        + `<span class="change-review-bar-summary"></span><button type="button" class="change-review-view" aria-label="${t('查看', 'View')}" title="${t('查看本轮改动', 'View changes for this turn')}"><span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="open_in_new"></span></button>`;
    inner.insertBefore(bar, inner.querySelector('.composer-row'));
    bar.querySelector('.change-review-view').addEventListener('click', function () { openDetails(); });
    // Resizing only changes drawer-vs-bar placement; rebuilding the complete
    // file list on every geometry notification caused ResizeObserver feedback
    // and long main-thread stalls on large histories.
    resizeObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(function () {
        const rows = activeAggregate && aggregateIsCurrent(activeAggregate) ? displayTurnRows(activeAggregate) : [];
        updatePlacement(Boolean(mountedSessionId && (rows.length || currentReviewState.state === 'failed')));
        scheduleViewportSync();
    }) : null;
    if (resizeObserver) { resizeObserver.observe(stage); resizeObserver.observe(inner); }
    if (pubarHandle) {
        panelObserver = typeof MutationObserver === 'function' ? new MutationObserver(function () {
            scheduleRender();
        }) : null;
        const planRoot = document.getElementById('chat-todo-plan');
        if (panelObserver && planRoot) {
            panelObserver.observe(planRoot, { attributes: true, attributeFilter: ['class'] });
        }
    }
    processObserver = typeof MutationObserver === 'function' ? new MutationObserver(function (mutations) {
        let hasInsertedRows = false;
        let hasUserTurnBoundary = false;
        let shouldSync = false;
        mutations.forEach(function (mutation) {
            if (mutation.type === 'childList' && mutation.addedNodes && mutation.addedNodes.length) {
                // The compact review drawer is also mounted under chat-stage.
                // Rescan when a real tool row was inserted, or when a process
                // aggregate / its title is (re)built, since both can detach
                // review badges; otherwise a review render would observe
                // itself and spin indefinitely.
                hasInsertedRows = hasInsertedRows || Array.from(mutation.addedNodes).some(function (node) {
                    return node && node.nodeType === 1 && (
                        (node.matches && (node.matches('.feed-item.feed--tool')
                            || node.matches('.process-aggregate')
                            || node.matches('.process-aggregate-title')))
                        || (node.querySelector && (node.querySelector('.feed-item.feed--tool')
                            || node.querySelector('.process-aggregate-title')))
                    );
                });
                /* 新一轮用户消息 = 轮边界：重新解析“当前轮”关联区域。 */
                hasUserTurnBoundary = hasUserTurnBoundary || Array.from(mutation.addedNodes).some(function (node) {
                    return node && node.nodeType === 1 && (
                        (node.matches && node.matches('.msg-wrap--user'))
                        || (node.querySelector && node.querySelector('.msg-wrap--user'))
                    );
                });
            }
            // Only the aggregate's own expanded/collapsed class affects which
            // review is active. Streaming text and child-node mutations inside
            // it must not rebuild the review UI.
            if (mutation.type !== 'attributes') return;
            const aggregate = mutation.target && mutation.target.matches
                && mutation.target.matches('.process-aggregate')
                ? mutation.target : null;
            if (!aggregate || !aggregateChanges.has(aggregate) || !aggregateIsCurrent(aggregate)) return;
            shouldSync = true;
            if (isExpanded(aggregate) && activeRows(aggregate).length) remember(aggregate);
        });
        // Historical process bodies are rendered lazily after expansion. Re-read
        // their tool rows so persisted ui.changes become visible immediately.
        if (hasInsertedRows) scheduleScanExisting();
        if (shouldSync || hasUserTurnBoundary) syncActiveAggregateToViewport();
        if (hasUserTurnBoundary) scheduleRender();
    }) : null;
    if (processObserver) processObserver.observe(stage, {
        subtree: true, attributes: true, childList: true, attributeFilter: ['class'],
    });
    return true;
}

export async function installChatExtension(context) {
    if (!mount()) return;
    mountedSessionId = activeSessionId();
    const toolListener = function (event) { applyTool(event.detail || {}); };
    const toggleListener = function (event) { onToggle(event.detail || {}); };
    const uiListener = function (event) { onUiEvent(event.detail || {}); };
    const reviewStateListener = function (event) {
        const detail = event && event.detail ? event.detail : {};
        markRows(detail.snapshotIds || [], detail.reverted === true);
    };
    const viewportListener = function () { scheduleViewportSync(); };
    const switchSessionView = function (next) {
        next = String(next || '');
        if (next === mountedSessionId) return;
        resetForSession(next);
        scheduleScanExisting();
    };
    const sessionListener = function (event) {
        const detail = event && event.detail ? event.detail : {};
        const active = activeSessionId();
        // Child-agent extension events must not switch the root conversation.
        // Resolve the root through the app session, independently of sidebar rows.
        if (detail.sessionId && active && String(detail.sessionId) !== active) return;
        switchSessionView(active || detail.sessionId || '');
    };
    sessionObserver = typeof MutationObserver === 'function' ? new MutationObserver(function () {
        switchSessionView(activeSessionId());
    }) : null;
    const sessions = document.querySelector('#sessions-list');
    if (sessionObserver && sessions) sessionObserver.observe(sessions, {
        subtree: true, attributes: true, childList: true, attributeFilter: ['class'],
    });
    const stream = document.getElementById('chat-stream');
    if (sessionObserver && stream) sessionObserver.observe(stream, {
        attributes: true, attributeFilter: ['data-session-id', 'data-cache-session-id'],
    });
    document.addEventListener('myagent:tool-call-rendered', toolListener);
    document.addEventListener('myagent:process-aggregate-toggle', toggleListener);
    document.addEventListener('myagent:ui-event', uiListener);
    document.addEventListener('myagent:change-review-state', reviewStateListener);
    document.addEventListener('myagent:extension-state-changed', sessionListener);
    document.addEventListener('myagent:session-change', sessionListener);
    document.addEventListener('myagent:language-change', render);
    // Scroll events do not bubble, so capture them to cover both the main chat
    // scroller and the sub-agent grid without installing per-panel listeners.
    document.addEventListener('scroll', viewportListener, true);
    if (typeof globalThis.addEventListener === 'function') {
        globalThis.addEventListener('resize', viewportListener);
    }
    // Installing a chat extension is awaited by the page bootstrap. Defer the
    // historical scan so plugin discovery never blocks first paint.
    scheduleScanExisting();
    scheduleRender();
    return function () {
        document.removeEventListener('myagent:tool-call-rendered', toolListener);
        document.removeEventListener('myagent:process-aggregate-toggle', toggleListener);
        document.removeEventListener('myagent:ui-event', uiListener);
        document.removeEventListener('myagent:change-review-state', reviewStateListener);
        document.removeEventListener('myagent:extension-state-changed', sessionListener);
        document.removeEventListener('myagent:session-change', sessionListener);
        document.removeEventListener('myagent:language-change', render);
        document.removeEventListener('scroll', viewportListener, true);
        if (typeof globalThis.removeEventListener === 'function') {
            globalThis.removeEventListener('resize', viewportListener);
        }
        if (resizeObserver) resizeObserver.disconnect();
        if (processObserver) processObserver.disconnect();
        if (sessionObserver) sessionObserver.disconnect();
        if (panelObserver) panelObserver.disconnect();
        panelObserver = null;
        if (pubarHandle) {
            pubarHandle.remove();
            pubarHandle = null;
        }
        cardHost = null;
        if (scanTimer !== null) {
            globalThis.clearTimeout(scanTimer);
            scanTimer = null;
        }
        if (renderFrame !== null) {
            if (typeof globalThis.cancelAnimationFrame === 'function') {
                globalThis.cancelAnimationFrame(renderFrame);
            } else globalThis.clearTimeout(renderFrame);
            renderFrame = null;
        }
        if (viewportFrame !== null) {
            if (typeof globalThis.cancelAnimationFrame === 'function') {
                globalThis.cancelAnimationFrame(viewportFrame);
            } else globalThis.clearTimeout(viewportFrame);
            viewportFrame = null;
        }
        document.querySelectorAll('.change-review-process-badge').forEach(function (node) { node.remove(); });
        document.querySelectorAll('[data-change-review-session-id]').forEach(function (node) {
            delete node.dataset.changeReviewSessionId;
        });
        activeAggregate = null; aggregateChanges.clear(); aggregateRecency.splice(0);
        reviewStatuses.clear();
        reviewStatusesByTurn.clear();
        clippingAncestors = new WeakMap();
        [drawer, bar].forEach(function (node) { if (node) node.remove(); });
        drawer = bar = null;
    };
}
