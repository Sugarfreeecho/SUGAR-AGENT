function ensureUiHoverTooltipEl() {
    if (uiHoverTooltipEl) return uiHoverTooltipEl;
    uiHoverTooltipEl = document.getElementById('ui-hover-tooltip');
    if (!uiHoverTooltipEl) {
        uiHoverTooltipEl = document.createElement('div');
        uiHoverTooltipEl.id = 'ui-hover-tooltip';
        uiHoverTooltipEl.setAttribute('role', 'tooltip');
        document.body.appendChild(uiHoverTooltipEl);
    }
    return uiHoverTooltipEl;
}

function showUiHoverTooltip(ev, text) {
    var t = (text != null) ? String(text) : '';
    if (!t.trim()) return;
    var el = ensureUiHoverTooltipEl();
    el.textContent = t;
    el.classList.add('is-visible');
    requestAnimationFrame(function () {
        positionUiHoverTooltip(ev);
    });
}

function moveUiHoverTooltip(ev) {
    if (!uiHoverTooltipEl || !uiHoverTooltipEl.classList.contains('is-visible')) return;
    if (hoverTooltipMoveScheduled) return;
    hoverTooltipMoveScheduled = true;
    requestAnimationFrame(function () {
        hoverTooltipMoveScheduled = false;
        positionUiHoverTooltip(ev);
    });
}

function clearUiHoverTipTimer() {
    if (uiHoverTipTimer) {
        clearTimeout(uiHoverTipTimer);
        uiHoverTipTimer = null;
    }
}

function hideUiHoverTooltip() {
    clearUiHoverTipTimer();
    uiHoverTipActiveEl = null;
    uiHoverTipLastEv = null;
    if (uiHoverTooltipEl) uiHoverTooltipEl.classList.remove('is-visible');
}

function isUiHoverTipTriggerHovered(el) {
    return !!(el && el.isConnected && el.matches(':hover'));
}

function isUiHoverTipPointerOverTrigger(el, ev) {
    if (!el || !el.isConnected) return false;
    if (
        ev
        && Number.isFinite(Number(ev.clientX))
        && Number.isFinite(Number(ev.clientY))
        && typeof document.elementFromPoint === 'function'
    ) {
        var hit = document.elementFromPoint(Number(ev.clientX), Number(ev.clientY));
        return !!(hit && (hit === el || el.contains(hit)));
    }
    return isUiHoverTipTriggerHovered(el);
}

function reconcileVisibleUiHoverTooltipAfterScroll() {
    if (!uiHoverTooltipEl || !uiHoverTooltipEl.classList.contains('is-visible')) return;
    if (uiHoverTipScrollReconcileScheduled) return;
    uiHoverTipScrollReconcileScheduled = true;
    requestAnimationFrame(function () {
        uiHoverTipScrollReconcileScheduled = false;
        var active = uiHoverTipActiveEl;
        var pointer = uiHoverTipLastEv;
        if (!active || !pointer || !isUiHoverTipPointerOverTrigger(active, pointer)) {
            hideUiHoverTooltip();
            return;
        }
        // A streaming answer scrolls the chat whenever a new visual line is
        // appended. If that scroll is unrelated to the hovered composer item,
        // keep its tooltip open and merely refresh the fixed-position layout.
        positionUiHoverTooltip(pointer);
    });
}

function bindUiHoverTipGlobalCleanup() {
    if (document._uiHoverTipGlobalCleanupBound) return;
    document._uiHoverTipGlobalCleanupBound = true;

    // Element-level mouseleave is not guaranteed when a live-rendered trigger is
    // replaced or removed. Validate the active trigger against the real pointer
    // target so a detached tooltip cannot remain visible indefinitely.
    document.addEventListener('mousemove', function (ev) {
        var active = uiHoverTipActiveEl;
        if (!active) return;
        if (!active.isConnected || !active.contains(ev.target)) hideUiHoverTooltip();
    }, true);

    // Scrolling can move a trigger without producing mouseleave. Reconcile the
    // pointer after layout instead of closing unconditionally: live generation
    // also scrolls the chat behind composer popovers on every newly wrapped line.
    function hideVisibleUiHoverTooltip() {
        if (uiHoverTooltipEl && uiHoverTooltipEl.classList.contains('is-visible')) {
            hideUiHoverTooltip();
        }
    }
    document.addEventListener('scroll', reconcileVisibleUiHoverTooltipAfterScroll, true);
    window.addEventListener('resize', hideVisibleUiHoverTooltip, { passive: true });
    window.addEventListener('blur', hideUiHoverTooltip);
    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState !== 'visible') hideUiHoverTooltip();
    });
}

function positionUiHoverTooltip(ev) {
    var el = uiHoverTooltipEl;
    if (!el) return;
    el.style.left = '-9999px';
    el.style.top = '0';
    var pad = 14;
    var bw = el.offsetWidth;
    var bh = el.offsetHeight;
    var vw = window.innerWidth;
    var vh = window.innerHeight;
    var x = ev.clientX + pad;
    var y = ev.clientY + pad;
    if (x + bw > vw - 10) x = Math.max(10, vw - bw - 10);
    if (y + bh > vh - 10) y = Math.max(10, ev.clientY - bh - pad);
    if (x < 10) x = 10;
    if (y < 10) y = 10;
    el.style.left = x + 'px';
    el.style.top = y + 'px';
}

/**
 * 菜单 / 搜索这类「就地展开的浮层」打开期间抑制悬停提示：提示框会压住菜单投影（DSH 行为）。
 * 不显示 + 立即隐藏两件事一起做，保证提示与菜单不重叠。
 */
function uiHoverTipsSuppressed() {
    if (typeof document === 'undefined' || !document.querySelector) return false;
    return !!document.querySelector(
        '.sidebar-popup.is-open, .session-more-wrap.is-open, .session-list-head.is-searching'
    );
}

/** 展开浮层时立即撤掉已经可见的悬停提示。 */
function hideUiHoverTipsNow() {
    if (typeof clearUiHoverTipTimer === 'function') clearUiHoverTipTimer();
    if (typeof uiHoverTipActiveEl !== 'undefined') uiHoverTipActiveEl = null;
    if (typeof hideUiHoverTooltip === 'function') hideUiHoverTooltip();
}

/** 统一悬停说明（替代原生 title），文案来自 data-ui-tip；停留超过 UI_HOVER_TIP_DELAY_MS 才显示 */
function bindUiHoverTip(el) {
    if (!el || el._uiHoverTipBound) return;
    var tip = el.getAttribute('data-ui-tip');
    if (!tip || !String(tip).trim()) {
        var legacyTitle = el.getAttribute('title');
        if (legacyTitle && String(legacyTitle).trim()) {
            el.setAttribute('data-ui-tip', legacyTitle);
            tip = legacyTitle;
        }
    }
    if (!tip || !String(tip).trim()) return;
    el._uiHoverTipBound = true;
    el.removeAttribute('title');
    el.addEventListener('mouseenter', function (ev) {
        if (uiHoverTipsSuppressed()) return;
        var t = el.getAttribute('data-ui-tip');
        if (t == null || !String(t).trim()) return;
        clearUiHoverTipTimer();
        hideUiHoverTooltip();
        uiHoverTipActiveEl = el;
        uiHoverTipLastEv = ev;
        uiHoverTipTimer = setTimeout(function () {
            uiHoverTipTimer = null;
            // 延迟期间浮层可能已经打开：此时不再显示，避免与菜单重叠。
            if (uiHoverTipsSuppressed()) {
                hideUiHoverTooltip();
                return;
            }
            if (uiHoverTipActiveEl !== el || !isUiHoverTipTriggerHovered(el)) {
                hideUiHoverTooltip();
                return;
            }
            var currentTip = el.getAttribute('data-ui-tip');
            if (!currentTip || !String(currentTip).trim()) { hideUiHoverTooltip(); return; }
            if (typeof translateUiString === 'function') currentTip = translateUiString(currentTip);
            showUiHoverTooltip(uiHoverTipLastEv || ev, currentTip);
        }, UI_HOVER_TIP_DELAY_MS);
    });
    el.addEventListener('mousemove', function (ev) {
        uiHoverTipLastEv = ev;
        moveUiHoverTooltip(ev);
    });
    el.addEventListener('mouseleave', function () {
        if (uiHoverTipActiveEl === el) uiHoverTipActiveEl = null;
        clearUiHoverTipTimer();
        hideUiHoverTooltip();
    });
    el.addEventListener('focus', function () {
        if (uiHoverTipsSuppressed()) return;
        var t = el.getAttribute('data-ui-tip');
        if (t == null || !String(t).trim()) return;
        if (typeof translateUiString === 'function') t = translateUiString(t);
        hideUiHoverTooltip();
        var rect = el.getBoundingClientRect();
        showUiHoverTooltip({ clientX: rect.right, clientY: rect.top }, t);
    });
    el.addEventListener('blur', hideUiHoverTooltip);
}

/* Renderers can update live tooltip text without reintroducing a native title. */
function setUiHoverTip(el, text) {
    if (!el) return;
    el.removeAttribute('title');
    var value = text == null ? '' : String(text);
    if (value.trim()) el.setAttribute('data-ui-tip', value);
    else el.removeAttribute('data-ui-tip');
    bindUiHoverTip(el);
    if (uiHoverTooltipEl && uiHoverTooltipEl.classList.contains('is-visible')
        && (uiHoverTipActiveEl === el || (!uiHoverTipActiveEl && document.activeElement === el))) {
        if (!value.trim()) { hideUiHoverTooltip(); return; }
        var rect = el.getBoundingClientRect();
        var pointer = uiHoverTipActiveEl === el && uiHoverTipLastEv;
        showUiHoverTooltip(pointer || { clientX: rect.right, clientY: rect.top },
            typeof translateUiString === 'function' ? translateUiString(value) : value);
    }
}

function initUiHoverTips(root) {
    bindUiHoverTipGlobalCleanup();
    root = root || document;
    root.querySelectorAll('[data-ui-tip]').forEach(function (el) {
        bindUiHoverTip(el);
    });
    root.querySelectorAll('[title]').forEach(function (el) {
        bindUiHoverTip(el);
    });
}

/* 插件（ES 模块）经 globalThis 使用统一悬停说明（与 toggleTodoPlanPanel 同类的桥接）。 */
globalThis.bindUiHoverTip = bindUiHoverTip;
globalThis.setUiHoverTip = setUiHoverTip;

function scheduleTocActiveUpdate() {
    var list = document.getElementById('chat-toc-list');
    if (!list || !list.querySelector('a[data-event-index]')) return;
    if (tocActiveUpdateRaf) return;
    tocActiveUpdateRaf = requestAnimationFrame(function () {
        tocActiveUpdateRaf = 0;
        updateTocActiveFromViewport();
    });
}

function updateTocActiveFromViewport() {
    var list = document.getElementById('chat-toc-list');
    if (!list || !chatContainer) return;
    var stream = getVisibleChatStream();
    if (!stream) return;
    var users = stream.querySelectorAll('.msg-wrap--user[data-event-index]');
    if (!users.length) return;
    var cr = chatContainer.getBoundingClientRect();
    var pivot = cr.top + cr.height * 0.5;
    var chosen = null;
    for (var i = 0; i < users.length; i += 1) {
        var u = users[i];
        var r = u.getBoundingClientRect();
        if (r.top <= pivot) {
            chosen = u;
            continue;
        }
        break;
    }
    if (!chosen) chosen = users[0];
    if (!chosen) return;
    var idx = chosen.getAttribute('data-event-index');
    if (idx == null) return;
    var active = list.querySelector('a[data-event-index="' + idx + '"]');
    list.querySelectorAll('a.is-current').forEach(function (a) {
        if (a !== active) a.classList.remove('is-current');
    });
    if (!active) return;
    active.classList.add('is-current');
    var pad = 6;
    var top = active.offsetTop;
    var bottom = top + active.offsetHeight;
    if (top < list.scrollTop + pad) {
        list.scrollTop = Math.max(0, top - pad);
    } else if (bottom > list.scrollTop + list.clientHeight - pad) {
        list.scrollTop = bottom - list.clientHeight + pad;
    }
}

function clearTocForSessionLoad() {
    const toc = document.getElementById('chat-toc');
    const list = document.getElementById('chat-toc-list');
    tocRebuildEpoch += 1;
    if (list) list.textContent = '';
    if (toc) toc.classList.remove('is-open');
    notifyPanelContentChanged();
}

function clearOptionalPanelsForSessionLoad() {
    const root = document.getElementById('chat-todo-plan');
    const pluginPanels = document.getElementById('plugin-session-panels');
    if (pluginPanels) {
        pluginPanels.replaceChildren();
        pluginPanels.hidden = true;
    }
    if (globalThis.MyAgentPubar && typeof globalThis.MyAgentPubar.resetForSession === 'function') {
        globalThis.MyAgentPubar.resetForSession();
    }
    if (root) root.classList.remove('is-open');
    notifyPanelContentChanged();
}

const tocTurnsCacheBySession = new Map();

function setTocTurnsForSession(sessionId, turns) {
    if (!sessionId || !Array.isArray(turns)) return;
    tocTurnsCacheBySession.set(sessionId, turns);
}

function truncateTocTurnsForSession(sessionId, beforeIndex) {
    if (!sessionId) return;
    const before = Math.max(0, Number(beforeIndex) || 0);
    const turns = tocTurnsCacheBySession.get(sessionId) || [];
    tocTurnsCacheBySession.set(sessionId, turns.filter(function (row) {
        return Number(row && row.event_index) < before;
    }));
}

function startTocForSessionLoad(sessionId) {
    if (!sessionId || sessionId !== currentSessionId) return;
    var prevSuppress = suppressTocDuringSessionLoad;
    suppressTocDuringSessionLoad = false;
    try {
        rebuildToc();
    } finally {
        suppressTocDuringSessionLoad = prevSuppress;
    }
}

function rebuildToc(options) {
    options = options || {};
    const toc = document.getElementById('chat-toc');
    const list = document.getElementById('chat-toc-list');
    if (!toc || !list) return;
    if (suppressTocDuringSessionLoad) {
        return;
    }
    if (!list._tocTipScrollHide) {
        list._tocTipScrollHide = true;
        list.addEventListener('scroll', hideUiHoverTooltip, { passive: true });
    }
    list.textContent = '';
    const sid = currentSessionId;
    const epoch = ++tocRebuildEpoch;
    (async function () {
        let turns = [];
        if (sid) {
            if (Array.isArray(options.turns)) {
                turns = options.turns;
                tocTurnsCacheBySession.set(sid, turns);
            } else if (options.localOnly) {
                turns = tocTurnsCacheBySession.get(sid) || [];
            } else {
                try {
                    const r = await fetch('/sessions/' + encodeURIComponent(sid) + '/user_turns', { cache: 'no-store' });
                    if (epoch !== tocRebuildEpoch || sid !== currentSessionId) return;
                    if (r.ok) {
                        const j = await r.json();
                        if (Array.isArray(j)) {
                            turns = j;
                            tocTurnsCacheBySession.set(sid, j);
                        }
                    }
                } catch (e) {
                    turns = tocTurnsCacheBySession.get(sid) || [];
                }
            }
        }
        if (epoch !== tocRebuildEpoch || sid !== currentSessionId) return;
        /** event_index → 预览（服务端与当前 DOM 合并：刚发出的提问尚未写入 ui_events，由气泡补上） */
        const merged = new Map();
        turns.forEach(function (row) {
            const ei = Number(row.event_index);
            if (!Number.isFinite(ei)) return;
            merged.set(ei, String(row.preview || '').trim());
        });
        const vs = getVisibleChatStream();
        const rootForUsers = vs || chatContainer;
        if (rootForUsers) {
            rootForUsers.querySelectorAll('.msg-wrap--user[data-event-index]').forEach(function (wrap) {
                const ei = parseInt(wrap.getAttribute('data-event-index'), 10);
                if (!Number.isFinite(ei)) return;
                const text = (wrap.querySelector('.message') && wrap.querySelector('.message').innerText || '').trim();
                merged.set(ei, text);
            });
        }
        if (epoch !== tocRebuildEpoch || sid !== currentSessionId) return;
        list.replaceChildren();
        let indices = [...merged.keys()].filter(function (x) { return Number.isFinite(x); }).sort(function (a, b) { return a - b; });
        function normalizedPreviewKey(p) {
            return String(p || '').trim().replace(/\s+/g, ' ');
        }
        const dupCountByKey = new Map();
        indices.forEach(function (ei) {
            const k = normalizedPreviewKey(merged.get(ei));
            dupCountByKey.set(k, (dupCountByKey.get(k) || 0) + 1);
        });
        function appendTocLink(label, titleFull, scrollToWrap, eventIndex) {
            const a = document.createElement('a');
            a.href = '#';
            if (eventIndex != null) a.setAttribute('data-event-index', String(eventIndex));
            var tipText = (titleFull != null && String(titleFull).trim() !== '')
                ? String(titleFull)
                : String(label || '');
            a.setAttribute('data-ui-tip', tipText);
            bindUiHoverTip(a);
            const tocSpan = document.createElement('span');
            tocSpan.className = 'chat-toc-text';
            tocSpan.textContent = label;
            a.appendChild(tocSpan);
            a.addEventListener('click', function (e) {
                e.preventDefault();
                hideUiHoverTooltip();
                if (typeof scrollToWrap === 'function') scrollToWrap();
            });
            list.appendChild(a);
        }
        if (indices.length === 0) {
            const users = rootForUsers ? rootForUsers.querySelectorAll('.msg-wrap--user') : [];
            if (users.length === 0) {
                toc.classList.remove('is-open');
                notifyPanelContentChanged();
                return;
            }
            toc.classList.add('is-open');
            users.forEach(function (wrap, idx) {
                if (!wrap.id) wrap.id = 'user-msg-' + idx;
                const text = (wrap.querySelector('.message') && wrap.querySelector('.message').innerText || '').trim();
                const label = text.length > 44 ? text.slice(0, 42) + '…' : (text || ('问题 ' + (idx + 1)));
                appendTocLink(label, text, function () {
                    wrap.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                }, wrap.getAttribute('data-event-index'));
            });
        } else {
            toc.classList.add('is-open');
            indices.forEach(function (ei) {
                const preview = merged.get(ei) || '';
                var label = preview.length > 44 ? preview.slice(0, 42) + '…' : (preview || ('问题 #' + (ei + 1)));
                var titleFull = preview || label;
                const nk = normalizedPreviewKey(preview);
                if ((dupCountByKey.get(nk) || 0) > 1) {
                    label = label + ' #' + (ei + 1);
                    titleFull = (preview || '') + '（事件索引 ' + ei + '）';
                }
                appendTocLink(label, titleFull, function () {
                    void scrollToUserTurnOrLoadOlder(ei);
                }, ei);
            });
        }
        notifyPanelContentChanged();
        if (tocScrollBottomOnNextBuild) {
            tocScrollBottomOnNextBuild = false;
            list.scrollTop = list.scrollHeight;
        } else if (!replayingMessages) {
            requestAnimationFrame(function () {
                requestAnimationFrame(function () {
                    list.scrollTop = list.scrollHeight;
                });
            });
        } else {
            scheduleTocActiveUpdate();
        }
    })();
}

function syncExtensionPanelVisibility() {
    const root = document.getElementById('chat-todo-plan');
    const pluginPanels = document.getElementById('plugin-session-panels');
    if (!root) return;
    const pubar = globalThis.MyAgentPubar;
    const hasVisibleCard = (pubar && typeof pubar.hasContent === 'function')
        ? pubar.hasContent()
        : !!(pluginPanels && !pluginPanels.hidden && pluginPanels.children.length);
    if (typeof syncTodoPanelContentVisibility === 'function') {
        syncTodoPanelContentVisibility(hasVisibleCard);
    } else if (!hasVisibleCard) {
        root.classList.remove('is-open');
    }
    notifyPanelContentChanged();
}

document.addEventListener('myagent:plugin-session-ui-rendered', syncExtensionPanelVisibility);
