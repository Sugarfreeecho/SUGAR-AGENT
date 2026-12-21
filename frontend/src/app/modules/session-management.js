function setSendButtonState() {
    syncMessageInputPlaceholder();
    sendBtn.disabled = false;
    const uploadBusy = isChatFileUploadBusy();
    const newSessionPreflight = !currentSessionId && optimisticNewSessionRun;
    const newSessionCreating = !currentSessionId && materializeNewSessionQueue;
    if (uploadBusy) {
        sendBtn.textContent = '上传中';
        sendBtn.classList.remove('is-stop');
        sendBtn.classList.remove('is-followup');
        sendBtn.disabled = true;
        return;
    }
    if (newSessionCreating && !newSessionPreflight) {
        sendBtn.textContent = '创建中';
        sendBtn.classList.remove('is-stop');
        sendBtn.classList.remove('is-followup');
        sendBtn.disabled = true;
        return;
    }
    if (isSessionRunning(currentSessionId) || newSessionPreflight) {
        const run = newSessionPreflight || (typeof getSessionRunState === 'function' ? getSessionRunState(currentSessionId) : null);
        const suppressFollowup = !!(run && run.suppressFollowupButton);
        const hasDraft = (typeof inputHasSendableText === 'function')
            ? inputHasSendableText()
            : !!(messageInput && String(messageInput.value || '').trim());
        const followupEnabled = (typeof isMyAgentFeatureEnabled === 'function') && isMyAgentFeatureEnabled('followupRestart', false);
        sendBtn.innerHTML = (followupEnabled && hasDraft && !suppressFollowup) ? '追问' : '停止 <span class="loader" aria-hidden="true"></span>';
        sendBtn.classList.add('is-stop');
        sendBtn.classList.toggle('is-followup', followupEnabled && hasDraft && !suppressFollowup);
    } else {
        sendBtn.textContent = '发送';
        sendBtn.classList.remove('is-stop');
        sendBtn.classList.remove('is-followup');
        sendBtn.disabled = false;
    }
}

const MESSAGE_INPUT_PLACEHOLDER_DEFAULT = '说说你想做什么…（Enter 发送 · Shift/Ctrl/Cmd + Enter 换行）';
const MESSAGE_INPUT_PLACEHOLDER_RUNNING = 'Agent运行中，输入后续任务';
const MESSAGE_INPUT_PLACEHOLDER_QUEUED = '按 Enter 发送刚加入或第一条待发送任务';

function syncMessageInputPlaceholder() {
    if (!messageInput) return;
    var queue = currentSessionId && typeof getFollowupQueue === 'function'
        ? getFollowupQueue(currentSessionId)
        : [];
    var running = !!(optimisticNewSessionRun || isSessionRunning(currentSessionId));
    var value = queue.some(function (item) { return item && !item.status; })
        ? MESSAGE_INPUT_PLACEHOLDER_QUEUED
        : (running ? MESSAGE_INPUT_PLACEHOLDER_RUNNING : MESSAGE_INPUT_PLACEHOLDER_DEFAULT);
    messageInput.placeholder = typeof translateUiString === 'function'
        ? translateUiString(value)
        : value;
}

function isChatFileUploadBusy() {
    return !!(messageInput && messageInput.dataset.fileUploadBusy === '1');
}

document.addEventListener('myagent:language-change', syncMessageInputPlaceholder);
document.addEventListener('myagent:language-change', function () {
    if (typeof renderSessionListIfChanged === 'function') renderSessionListIfChanged(true);
});

async function requestInterrupt(sessionId, runId, reason) {
    if (!sessionId) return;
    try {
        await fetch('/sessions/' + sessionId + '/interrupt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ run_id: runId || '', reason: reason || '' }),
        });
    }
    catch (e) { /* ignore */ }
}

function pauseCurrentRun() {
    if (!currentSessionId) {
        if (optimisticNewSessionRun) {
            markRunAbortReason(optimisticNewSessionRun, 'user');
            try { optimisticNewSessionRun.controller.abort(); } catch (e) { /* ignore */ }
            optimisticNewSessionRun = null;
            setSendButtonState();
        }
        return;
    }
    const run = getSessionRunState(currentSessionId);
    const sid = currentSessionId;
    const activeInfo = sessionStore.getActiveRunInfo(sid) || {};
    const runId = run && run.runId ? run.runId : (activeInfo.run_id || activeInfo.runId || '');
    if (typeof markFollowupQueueManualOnly === 'function') markFollowupQueueManualOnly(sid);
    suppressSessionServerStreamActive(sid);
    if (!run) {
        setSendButtonState();
        syncSessionListIndicatorClasses();
        renderSessionListIfChanged(false);
        void requestInterrupt(sid, runId, 'user_button');
        setTimeout(function () { reconcileRunStateFromServer({ silent: true, respectStopSuppress: true }); }, 3000);
        return;
    }
    const ctx = run.ctx;
    const reachedServer = run.submitted !== false;
    /* 先同步 abort 本地 fetch 与从 sessionStore 摘除，UI 立即反映「已停止」状态；
       后端 interrupt 走 fire-and-forget，避免被主线程阻塞时按钮响应卡顿。*/
    abortSessionRun(sid, 'user');
    setSendButtonState();
    syncSessionListIndicatorClasses();
    renderSessionListIfChanged(false);
    appendLog(ctx, '已请求停止当前任务', 'status', sid);
    sealProcessGroup(ctx);
    if (reachedServer) void requestInterrupt(sid, runId, 'user_button');
    setTimeout(function () { reconcileRunStateFromServer({ silent: true, respectStopSuppress: true }); }, 3000);
}

function showLoading() {
    resetSessionHistoryPaging();
    clearTocForSessionLoad();
    if (!getVisibleChatStream()) ensureVisibleChatStreamSlot();
    const vs = getVisibleChatStream();
    if (vs) emptyChatStreamKeepingStrip(vs);
    const box = document.createElement('div');
    box.className = 'skeleton';
    box.id = 'chat-loading';
    box.setAttribute('role', 'status');
    box.innerHTML = ''
        + '<div class="skeleton-page" aria-hidden="true">'
        + '<div class="skeleton-mast"><span></span><span></span></div>'
        + '<div class="skeleton-hero"><div class="skeleton-image"></div><div class="skeleton-column"><span></span><span></span><span></span><span></span></div></div>'
        + '<div class="skeleton-grid"><div><span></span><span></span><span></span></div><div><span></span><span></span><span></span></div><div><span></span><span></span><span></span></div></div>'
        + '</div><div class="skeleton-copy">加载中...</div>';
    box.setAttribute('data-ui-tip', '加载会话');
    bindUiHoverTip(box);
    (getVisibleChatStream() || chatContainer).appendChild(box);
    scrollToBottom();
}

function hideLoading() { const loader = document.getElementById('chat-loading'); if (loader) loader.remove(); }

function sessionHasUnsentDraft(sessionId) {
    if (!sessionId) return false;
    var draft = Object.prototype.hasOwnProperty.call(draftBySession, sessionId)
        ? draftBySession[sessionId]
        : readStoredInputDraft(sessionId);
    return !!String(draft || '').trim();
}

function syncSessionDraftBadge(itemDiv, sessionId) {
    if (!itemDiv || !sessionId) return;
    var badge = itemDiv.querySelector('.session-draft-badge');
    if (!badge) return;
    var visible = String(sessionId) !== String(currentSessionId || '') && sessionHasUnsentDraft(sessionId);
    badge.hidden = !visible;
    itemDiv.classList.toggle('has-unsent-draft', visible);
}

/** 只同步草稿标签，不重绘会话列表；传入 sessionId 时仅更新对应行。 */
function syncSessionDraftBadges(sessionId) {
    if (!sessionsList) return;
    var targetId = sessionId ? String(sessionId) : '';
    sessionsList.querySelectorAll('.session-item').forEach(function (div) {
        var sid = String(div.dataset.sessionId || '');
        if (!sid || (targetId && sid !== targetId)) return;
        syncSessionDraftBadge(div, sid);
    });
}

/** 同步行内高频动作（置顶）的按下态与文案；状态变了也不重建行。 */
function syncSessionRowQuickActions(itemDiv, sessionId) {
    var btn = itemDiv && itemDiv.querySelector ? itemDiv.querySelector('[data-session-pin]') : null;
    if (!btn) return;
    var sess = findSessionForActions(sessionId, null);
    var pinned = !!(sess && sess.pinned);
    var label = pinned ? '取消置顶' : '置顶会话';
    btn.setAttribute('aria-pressed', pinned ? 'true' : 'false');
    btn.setAttribute('data-ui-tip', label);
    btn.classList.toggle('is-on', pinned);
}

/** 根据 sessionStore / 服务端 stream_active / sessionUnreadComplete 更新红点、绿点 */
function applySessionItemIndicators(itemDiv, sessionId, opts) {
    opts = opts || {};
    if (!itemDiv || !sessionId) return;
    syncSessionDraftBadge(itemDiv, sessionId);
    syncSessionRowQuickActions(itemDiv, sessionId);
    itemDiv.classList.remove('is-generating', 'is-finalizing', 'is-background-running', 'is-unread-result', 'is-unread-failed');
    var nameEl = itemDiv.querySelector('.session-name');
    if (nameEl) nameEl.removeAttribute('data-ui-tip');
    var sess = sessionStore.get(sessionId);
    var localUnreadResult = sessionUnreadComplete.has(sessionId);
    var isSelectedSession = String(sessionId) === String(currentSessionId || '');
    var failed = !!(sess && sess.unread_result_status === 'failed');
    var hasUnreadResult = failed || (!isSelectedSession && (sess ? !!sess.unread_result : localUnreadResult));
    var running = isSessionRunning(sessionId);
    var backgroundRunning = sessionHasBackgroundWork(sess);
    var finalizing = running && sessionStore.isRunFinalizing(sessionId);
    if (running) {
        itemDiv.classList.add(finalizing ? 'is-finalizing' : 'is-generating');
        // A retry shows the current running state while retaining the failure
        // record. Successful queued results can still show a pulsing green dot.
        var hasUnreadSuccess = hasUnreadResult && !failed && !backgroundRunning;
        if (hasUnreadSuccess) {
            itemDiv.classList.add('is-unread-result');
        }
        if (nameEl) {
            nameEl.setAttribute(
                'data-ui-tip',
                hasUnreadSuccess
                    ? '已有任务完成，当前任务仍在处理'
                    : (finalizing ? '回复已生成，正在收尾' : '生成中')
            );
        }
    } else if (backgroundRunning) {
        itemDiv.classList.add('is-background-running');
        if (nameEl) nameEl.setAttribute('data-ui-tip', '后台任务仍在运行');
    } else {
        if (!hasUnreadResult) return;
        itemDiv.classList.add(failed ? 'is-unread-failed' : 'is-unread-result');
        if (nameEl) nameEl.setAttribute('data-ui-tip', failed ? '任务失败，点击查看' : '有新回复，点击查看');
    }
    if (nameEl) bindUiHoverTip(nameEl);
}

/** 子代理在对话区打开时，侧栏仍高亮它所属的根主会话。 */
function sidebarHighlightedSessionId() {
    var sid = String(currentSessionId || '');
    if (typeof subagentAddressing !== 'undefined' && subagentAddressing
        && typeof subagentAddressing.sidebarSessionId === 'function') {
        return subagentAddressing.sidebarSessionId(sid);
    }
    return sid;
}

/** 指示器全量同步的本体（同步执行，读取的永远是最新状态）。 */
function performSessionListIndicatorSync() {
    if (!sessionsList) return;
    var highlightedId = sidebarHighlightedSessionId();
    sessionsList.querySelectorAll('.session-item').forEach(function (div) {
        var el = div.querySelector('.session-name[data-id]');
        if (!el) return;
        var sid = el.getAttribute('data-id');
        div.classList.toggle('active', !!sid && sid === highlightedId);
        applySessionItemIndicators(div, sid);
    });
    if (typeof updateAllHumanInteractionSessionBadges === 'function') updateAllHumanInteractionSessionBadges();
}

/** 立即刷新侧栏全部指示点与当前选中项；不依赖 loadSessions 网络回流，与是否切换会话无关。
 *  突发合并：同一帧内被多处（多为 SSE 高频分支）连续调用时只跑一次——幂等操作，合并后状态一致。 */
var sessionIndicatorSyncQueued = false;
function syncSessionListIndicatorClasses() {
    if (sessionIndicatorSyncQueued) return;
    sessionIndicatorSyncQueued = true;
    var run = function () {
        sessionIndicatorSyncQueued = false;
        performSessionListIndicatorSync();
    };
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(run);
    else run();
}

function sessionSectionExpanded(key) {
    try {
        return localStorage.getItem(LS_SESSION_SECTION_PREFIX + key) !== '0';
    } catch (e) {
        return true;
    }
}
function persistSessionSectionExpanded(key, expanded) {
    try {
        localStorage.setItem(LS_SESSION_SECTION_PREFIX + key, expanded ? '1' : '0');
    } catch (e) { /* ignore */ }
}
function closeAllSessionMenus(event) {
    // 旧写法把「点任意处都关掉所有侧栏弹层」当成兜底，于是弹层内部一点就没了
    // （导入会话面板里的输入框 / 来源切换 / 拖拽区全都点不了）。现在：来自弹层内部的
    // click 不再由这里收口——菜单项该关的自己关（视图选项、新建会话菜单都有显式
    // setSidebarPopupOpen(popup,false)），无参调用（会话/分组动作后的收尾）仍全关。
    var target = event && event.target;
    document.querySelectorAll('.session-more-wrap.is-open').forEach(function (w) {
        if (target && w.contains(target)) return;
        w.classList.remove('is-open');
        var b = w.querySelector('.session-more-btn');
        if (b) b.setAttribute('aria-expanded', 'false');
    });
    document.querySelectorAll('.sidebar-popup.is-open').forEach(function (p) {
        if (target && p.contains(target)) return;
        p.classList.remove('is-open');
        var t = p.querySelector('[data-popup-trigger]');
        if (t) t.setAttribute('aria-expanded', 'false');
    });
}
(function bindSessionMenuDocumentCloserOnce() {
    if (window.__myAgentSessionMenuCloser) return;
    window.__myAgentSessionMenuCloser = true;
    document.addEventListener('click', closeAllSessionMenus);
})();

/* ── 侧栏通用弹出菜单（视图选项 / 分组动作 / 会话行动作共用） ──────────────
   结构：<div class="sidebar-popup" data-sidebar-popup>
          <button data-popup-trigger aria-haspopup="menu" aria-expanded="false">…</button>
          <div class="sidebar-popup-menu" role="menu">…</div></div>
   行为对齐 DSH：Esc 关闭并把焦点还给触发按钮、外部 pointerdown 关闭、
   ↑↓/Home/End 在菜单项之间走查。 */
function sidebarPopupMenuItems(popup) {
    if (!popup) return [];
    return Array.prototype.slice.call(
        popup.querySelectorAll('.sidebar-popup-menu [role="menuitem"]:not([disabled]), .sidebar-popup-menu [role="menuitemradio"]:not([disabled])')
    );
}

function setSidebarPopupOpen(popup, open, opts) {
    if (!popup) return;
    var options = opts || {};
    var trigger = popup.querySelector('[data-popup-trigger]');
    var next = !!open;
    if (next) {
        // 同时只允许一个侧栏弹出层（含会话行菜单）。
        document.querySelectorAll('.sidebar-popup.is-open').forEach(function (other) {
            if (other !== popup) setSidebarPopupOpen(other, false);
        });
        document.querySelectorAll('.session-more-wrap.is-open').forEach(function (w) {
            w.classList.remove('is-open');
            var b = w.querySelector('.session-more-btn');
            if (b) b.setAttribute('aria-expanded', 'false');
        });
    }
    popup.classList.toggle('is-open', next);
    if (trigger) trigger.setAttribute('aria-expanded', next ? 'true' : 'false');
    // 菜单展开期间抑制/撤掉悬停提示，避免提示框压住菜单投影。
    if (next && typeof hideUiHoverTipsNow === 'function') hideUiHoverTipsNow();
    if (next && options.focusFirst) {
        var items = sidebarPopupMenuItems(popup);
        if (items.length) requestAnimationFrame(function () { items[0].focus(); });
    }
    if (!next && options.returnFocus && trigger && typeof trigger.focus === 'function') {
        try { trigger.focus(); } catch (e) { /* ignore */ }
    }
}

/** 给一个 .sidebar-popup 绑定开关、键盘与外部关闭；items 变化时由调用方重建菜单内容。 */
function bindSidebarPopup(popup) {
    if (!popup || popup.dataset.popupBound === '1') return;
    popup.dataset.popupBound = '1';
    var trigger = popup.querySelector('[data-popup-trigger]');
    if (!trigger) return;
    if (typeof bindUiHoverTip === 'function') bindUiHoverTip(trigger);
    trigger.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        var willOpen = !popup.classList.contains('is-open');
        // e.detail === 0 表示键盘触发（Enter/Space）：打开后把焦点送给第一项。
        setSidebarPopupOpen(popup, willOpen, { focusFirst: willOpen && e.detail === 0 });
    });
    popup.addEventListener('keydown', function (e) {
        if (!popup.classList.contains('is-open')) return;
        var items = sidebarPopupMenuItems(popup);
        if (!items.length) return;
        if (e.key === 'Escape') {
            e.preventDefault();
            e.stopPropagation();
            setSidebarPopupOpen(popup, false, { returnFocus: true });
            return;
        }
        var idx = items.indexOf(document.activeElement);
        if (e.key === 'ArrowDown') {
            e.preventDefault();
            items[idx < 0 ? 0 : (idx + 1) % items.length].focus();
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            items[idx < 0 ? items.length - 1 : (idx - 1 + items.length) % items.length].focus();
        } else if (e.key === 'Home') {
            e.preventDefault();
            items[0].focus();
        } else if (e.key === 'End') {
            e.preventDefault();
            items[items.length - 1].focus();
        }
    });
}

// 全局只有一个 pointerdown 关闭器：弹出层随列表重绘频繁重建，逐元素挂 document 监听会累积泄漏。
(function bindSidebarPopupDocumentCloserOnce() {
    if (window.__myAgentSidebarPopupCloser) return;
    window.__myAgentSidebarPopupCloser = true;
    document.addEventListener('pointerdown', function (e) {
        var open = document.querySelectorAll('.sidebar-popup.is-open, .session-more-wrap.is-open');
        if (!open.length) return;
        open.forEach(function (popup) {
            if (popup.contains(e.target)) return;
            if (popup.classList.contains('sidebar-popup')) setSidebarPopupOpen(popup, false);
            else {
                popup.classList.remove('is-open');
                var b = popup.querySelector('.session-more-btn');
                if (b) b.setAttribute('aria-expanded', 'false');
            }
        });
    }, true);
})();

var SIDEBAR_ICON_SVG = {
    search: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"></circle><path d="M20 20l-3.5-3.5"></path></svg>',
    sliders: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 5v14M12 5v14M19 5v14"></path><circle cx="5" cy="14" r="2"></circle><circle cx="12" cy="9" r="2"></circle><circle cx="19" cy="15" r="2"></circle></svg>',
    folderPlus: window.MyAgentIcons.svg('folder-plus'),
    plus: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"></path></svg>',
    dots: '<svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.6"></circle><circle cx="12" cy="12" r="1.6"></circle><circle cx="19" cy="12" r="1.6"></circle></svg>',
    pin: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 17v5"></path><path d="M9 3h6l-1 6 3 3v2H7v-2l3-3z"></path></svg>',
    star: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m12 3.6 2.6 5.3 5.9.9-4.3 4.1 1 5.9-5.2-2.7-5.2 2.7 1-5.9L3.5 9.8l5.9-.9z"></path></svg>',
    close: '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"></path></svg>',
    chevron: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m7 10 5 5 5-5"></path></svg>',
    check: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"></path></svg>',
    newChat: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="8.2"></circle><path d="M12 8.6v6.8M8.6 12h6.8"></path></svg>',
};

(function bindSessionListDelegatedSwitcherOnce() {
    if (!sessionsList || window.__myAgentSessionListSwitcher) return;
    window.__myAgentSessionListSwitcher = true;
    // 指针刚进入该行就点了图标（⋯ / 置顶）：那枚图标是 hover 之后才浮出的，
    // 用户来不及"瞄准"它 —— 判定为"想点这一行"，拦下这次点击并切换会话。
    // 行情景：行右侧正是相对时间的位置，用户点那里切会话时会撞上刚浮出的 ⋯。
    // 真正想点图标的人（进入该行 ≥220ms 后才点）不受影响。
    sessionsList.addEventListener('click', function (e) {
        var iconTarget = e.target;
        if (!iconTarget || !iconTarget.closest) return;
        var icon = iconTarget.closest('.session-more-btn, [data-session-pin]');
        if (!icon) return;
        var iconRow = icon.closest('.session-item');
        if (!iconRow || !sessionsList.contains(iconRow)) return;
        var hoverAt = Number(iconRow.dataset.hoverAt || 0);
        if (!hoverAt || Date.now() - hoverAt >= 220) return;
        e.preventDefault();
        e.stopPropagation();
        var iconSid = iconRow.dataset.sessionId;
        if (!iconSid) return;
        if (iconSid === currentSessionId) {
            clearSessionUnreadState(iconSid);
        } else {
            Promise.resolve(switchSession(iconSid)).catch(function (err) {
                console.error('切换会话失败:', err);
            });
        }
    }, true);
    sessionsList.addEventListener('click', function (e) {
        var target = e.target;
        if (!target || !target.closest) return;
        if (target.closest('button, .session-item-actions, .session-more-wrap, .session-more-menu, .sidebar-popup, input, textarea, a')) return;
        if (target.isContentEditable) return;
        var row = target.closest('.session-item');
        if (!row || !sessionsList.contains(row)) return;
        var sid = row.dataset.sessionId;
        if (!sid) {
            var nameEl = row.querySelector('.session-name[data-id]');
            sid = nameEl ? nameEl.getAttribute('data-id') : '';
        }
        if (sid && sid === currentSessionId) {
            clearSessionUnreadState(sid);
        } else if (sid) {
            Promise.resolve(switchSession(sid)).catch(function (err) {
                console.error('切换会话失败:', err);
            });
        }
    });
})();

function buildSessionMoreMenuMarkup() {
    return '<div class="session-more-wrap">'
        + '<button type="button" class="session-more-btn" aria-label="更多操作" aria-expanded="false" aria-haspopup="true" data-ui-tip="更多">'
        + '<span class="session-more-dots" aria-hidden="true"><span></span><span></span><span></span></span></button>'
        + '<div class="session-more-menu" role="menu">'
        + '<button type="button" class="session-menu-favorite" role="menuitem"></button>'
        + '<button type="button" class="session-menu-pin" role="menuitem"></button>'
        + '<button type="button" class="session-menu-todo" role="menuitem"></button>'
        + '<button type="button" class="session-menu-rename" role="menuitem">重命名</button>'
        + '<button type="button" class="session-menu-workdir" role="menuitem">切换工作区</button>'
        + '<button type="button" class="session-menu-archive" role="menuitem"></button>'
        + '<div class="session-menu-separator" role="separator"></div>'
        + '<button type="button" class="session-menu-export" role="menuitem">导出会话</button>'
        + '<button type="button" class="session-menu-delete" role="menuitem">删除会话</button>'
        + '</div></div>';
}

function findSessionForActions(sessionId, fallback) {
    var sid = String(sessionId || '');
    var current = sessionStore.get(sid);
    if (current) return current;
    if (sessionStore.archivedLoaded) {
        current = (sessionStore.archivedSessions || []).find(function (item) {
            return item && String(item.id) === sid;
        });
    }
    return current || fallback || null;
}

function syncSessionMenuLabels(wrap, sess) {
    if (!wrap || !sess) return;
    wrap._sessionMenuSession = sess;
    var favorite = wrap.querySelector('.session-menu-favorite');
    var pin = wrap.querySelector('.session-menu-pin');
    var todo = wrap.querySelector('.session-menu-todo');
    var archive = wrap.querySelector('.session-menu-archive');
    if (favorite) {
        // 已归档会话不在一级「收藏夹」中展示；隐藏「收藏会话」避免点击后无反馈，
        // 但已带收藏标记的归档会话仍允许「取消收藏」清理标记。
        favorite.hidden = !!(sess.archived && !sess.favorite);
        favorite.textContent = sess.favorite ? '取消收藏' : '收藏会话';
    }
    if (pin) pin.textContent = sess.pinned ? '取消置顶' : '置顶会话';
    if (todo) todo.textContent = sess.todo ? '取消待办' : '设为待办';
    if (archive) archive.textContent = sess.archived ? '取消归档' : '归档会话';
    var exportButton = wrap.querySelector('.session-menu-export');
    if (exportButton) {
        var exporting = sessionExportsInFlight.has(String(sess.id));
        exportButton.disabled = exporting;
        exportButton.textContent = exporting ? '正在导出…' : '导出会话';
    }
}

function beginSidebarMetadataMutation() {
    // Invalidate list/archive loads already in flight. Direct reconciliation
    // calls are independently fenced by sessionStore.shouldAcceptSnapshot().
    sessionListLoadEpoch += 1;
    archivedSessionsLoadEpoch += 1;
    return sessionStore.beginMetadataMutation();
}

function commitSidebarMetadataMutation(token, responsePayload) {
    sessionListLoadEpoch += 1;
    archivedSessionsLoadEpoch += 1;
    sessionStore.commitMetadataMutation(
        token,
        responsePayload && responsePayload.state_revision
    );
}

function cancelSidebarMetadataMutation(token) {
    sessionListLoadEpoch += 1;
    archivedSessionsLoadEpoch += 1;
    sessionStore.cancelMetadataMutation(token);
}

async function toggleSessionPinnedFromMenu(sess) {
    const mutationToken = beginSidebarMetadataMutation();
    let mutationCommitted = false;
    let previous = null;
    try {
        const formData = new FormData();
        const nextPinned = !sess.pinned;
        previous = applyOptimisticSessionUpdate(sess.id, { pinned: nextPinned });
        formData.append('pinned', nextPinned ? 'true' : 'false');
        const response = await fetchWithTimeout(
            '/sessions/' + encodeURIComponent(sess.id) + '/pin',
            { method: 'PUT', body: formData },
            12000
        );
        if (!response.ok) {
            throw new Error('pin failed: ' + response.status);
        }
        const responsePayload = await response.json().catch(function () { return null; });
        commitSidebarMetadataMutation(mutationToken, responsePayload);
        mutationCommitted = true;
        await refreshSingleSessionRow(sess.id);
    } catch (err) {
        if (!mutationCommitted) {
            cancelSidebarMetadataMutation(mutationToken);
            if (previous) applyOptimisticSessionUpdate(sess.id, previous);
        }
        console.error('置顶失败', err);
    }
}

async function toggleSessionFavoritedFromMenu(sess) {
    const mutationToken = beginSidebarMetadataMutation();
    let mutationCommitted = false;
    let previous = null;
    const hadAnyFavorite = sessionStore.list().some(function (item) {
        return item && item.favorite && !item.archived;
    });
    const nextFavorite = !sess.favorite;
    const shouldAutoExpand = nextFavorite && !hadAnyFavorite && !sess.archived;
    const prevFavoritesExpanded = sessionSectionExpanded('favorites');
    try {
        const formData = new FormData();
        // 第一次收藏时在乐观渲染之前就展开收藏夹，确保 DOM 立即以展开态呈现，
        // 否则会话从原分组移出后若此前折叠过收藏夹，用户会看不到它去了哪里。
        if (shouldAutoExpand) {
            persistSessionSectionExpanded('favorites', true);
        }
        previous = applyOptimisticSessionUpdate(sess.id, { favorite: nextFavorite });
        if (shouldAutoExpand && sessionsList) {
            const favSec = sessionsList.querySelector('.session-section[data-section="favorites"]');
            if (favSec) {
                favSec.classList.remove('is-collapsed');
                const favToggle = favSec.querySelector('.session-section-toggle');
                if (favToggle) favToggle.setAttribute('aria-expanded', 'true');
            }
        }
        formData.append('favorite', nextFavorite ? 'true' : 'false');
        const response = await fetchWithTimeout(
            '/sessions/' + encodeURIComponent(sess.id) + '/favorite',
            { method: 'PUT', body: formData },
            12000
        );
        if (!response.ok) {
            throw new Error('favorite failed: ' + response.status);
        }
        const responsePayload = await response.json().catch(function () { return null; });
        commitSidebarMetadataMutation(mutationToken, responsePayload);
        mutationCommitted = true;
        await refreshSingleSessionRow(sess.id);
    } catch (err) {
        if (!mutationCommitted) {
            cancelSidebarMetadataMutation(mutationToken);
            if (shouldAutoExpand && !prevFavoritesExpanded) {
                persistSessionSectionExpanded('favorites', false);
            }
            if (previous) applyOptimisticSessionUpdate(sess.id, previous);
        }
        console.error('收藏失败', err);
    }
}

async function toggleSessionTodoFromMenu(sess) {
    const mutationToken = beginSidebarMetadataMutation();
    let mutationCommitted = false;
    let previous = null;
    try {
        const formData = new FormData();
        const nextTodo = !sess.todo;
        previous = applyOptimisticSessionUpdate(sess.id, { todo: nextTodo });
        formData.append('todo', nextTodo ? 'true' : 'false');
        const response = await fetchWithTimeout(
            '/sessions/' + encodeURIComponent(sess.id) + '/todo',
            { method: 'PUT', body: formData },
            12000
        );
        if (!response.ok) {
            throw new Error('todo failed: ' + response.status);
        }
        const responsePayload = await response.json().catch(function () { return null; });
        commitSidebarMetadataMutation(mutationToken, responsePayload);
        mutationCommitted = true;
        await refreshSingleSessionRow(sess.id);
    } catch (err) {
        if (!mutationCommitted) {
            cancelSidebarMetadataMutation(mutationToken);
            if (previous) applyOptimisticSessionUpdate(sess.id, previous);
        }
        console.error('待办设置失败', err);
    }
}

async function toggleSessionArchivedFromMenu(sess) {
    const mutationToken = beginSidebarMetadataMutation();
    let mutationCommitted = false;
    let previous = null;
    try {
        const formData = new FormData();
        const nextArchived = !sess.archived;
        previous = applyOptimisticSessionUpdate(sess.id, { archived: nextArchived });
        formData.append('archived', nextArchived ? 'true' : 'false');
        const response = await fetchWithTimeout(
            '/sessions/' + encodeURIComponent(sess.id) + '/archive',
            { method: 'PUT', body: formData },
            12000
        );
        if (!response.ok) {
            throw new Error('archive failed: ' + response.status);
        }
        const responsePayload = await response.json().catch(function () { return null; });
        commitSidebarMetadataMutation(mutationToken, responsePayload);
        mutationCommitted = true;
        await refreshSingleSessionRow(sess.id);
        if (!nextArchived && sessionStore.archivedLoaded) {
            await loadArchivedSessions({ background: true, refresh: true, forceRender: true });
        }
    } catch (err) {
        if (!mutationCommitted) {
            cancelSidebarMetadataMutation(mutationToken);
            if (previous) applyOptimisticSessionUpdate(sess.id, previous);
        }
        console.error('归档失败', err);
    }
}

async function changeSessionWorkDirFromMenu(sess) {
    const picked = await pickNewSessionWorkDir(sess.effective_work_dir || sess.work_dir || '');
    if (!picked) return;
    const token = beginSidebarMetadataMutation();
    let committed = false;
    try {
        const response = await fetchWithTimeout('/sessions/' + encodeURIComponent(sess.id) + '/work-dir', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ work_dir: String(picked).trim() }),
        }, 12000);
        const payload = await response.json();
        if (!response.ok || !payload.ok) throw new Error(payload.error || ('HTTP ' + response.status));
        commitSidebarMetadataMutation(token, payload);
        committed = true;
        applyOptimisticSessionUpdate(sess.id, payload.session);
        syncSessionWorkspaceUi(sess.id);
    } catch (error) {
        if (!committed) cancelSidebarMetadataMutation(token);
        await openUiModal({ title: '工作区未切换', message: String(error.message || error),
            confirmText: '知道了', cancelText: '' });
    }
}

async function renameSessionFromMenu(sess) {
    var requestedName = await openUiModal({
        title: '重命名会话',
        subtitle: '编辑会话名称',
        message: '',
        inputLabel: '会话名称',
        inputValue: String(sess.name || ''),
        inputMaxLength: 160,
        inputRequired: true,
        confirmText: '保存名称',
        cancelText: '取消',
    });
    if (typeof requestedName !== 'string') return;
    var newName = requestedName.trim().slice(0, 160);
    if (!newName || newName === String(sess.name || '')) return;
    const mutationToken = beginSidebarMetadataMutation();
    let mutationCommitted = false;
    let previous = null;
    try {
        previous = applyOptimisticSessionUpdate(sess.id, { name: newName });
        if (currentSessionId === sess.id) updateSessionTitle();
        const formData = new FormData();
        formData.append('name', newName);
        const response = await fetchWithTimeout(
            '/sessions/' + encodeURIComponent(sess.id) + '/name',
            { method: 'PUT', body: formData },
            12000
        );
        if (!response.ok) throw new Error('rename failed: ' + response.status);
        const responsePayload = await response.json().catch(function () { return null; });
        commitSidebarMetadataMutation(mutationToken, responsePayload);
        mutationCommitted = true;
        await refreshSingleSessionRow(sess.id);
        if (currentSessionId === sess.id) updateSessionTitle();
    } catch (err) {
        console.error('重命名失败', err);
        if (!mutationCommitted) {
            cancelSidebarMetadataMutation(mutationToken);
            if (previous) applyOptimisticSessionUpdate(sess.id, previous);
        }
        if (currentSessionId === sess.id) updateSessionTitle();
    }
}

var sessionExportsInFlight = new Set();

async function exportSessionFromMenu(sess) {
    var sessionId = String(sess.id || '');
    if (!sessionId || sessionExportsInFlight.has(sessionId)) return;
    var confirmed = await openUiModal({
        title: '导出会话',
        subtitle: '下载会话文件',
        message: '将会话「' + String(sess.name || '未命名') + '」对应的 session 文件夹压缩为 ZIP 并下载。',
        confirmText: '确认导出',
        cancelText: '取消',
    });
    if (!confirmed) return;
    if (sessionExportsInFlight.has(sessionId)) return;
    function syncExportMenus() {
        document.querySelectorAll('.session-more-wrap').forEach(function (wrap) {
            var menuSession = wrap._sessionMenuSession;
            if (menuSession && String(menuSession.id) === sessionId) syncSessionMenuLabels(wrap, menuSession);
        });
    }
    sessionExportsInFlight.add(sessionId);
    syncExportMenus();
    try {
        // Read errors before starting a download: native downloads hide HTTP
        // error bodies, and Electron otherwise appears to do nothing at all.
        var response = await fetch('/sessions/' + encodeURIComponent(sess.id) + '/export', {
            credentials: 'same-origin',
            cache: 'no-store',
        });
        if (!response.ok) {
            var payload = await response.json().catch(function () { return {}; });
            throw new Error(payload.error || '导出请求失败（HTTP ' + response.status + '）');
        }
        if (response.redirected || (response.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase() !== 'application/zip') {
            throw new Error('服务器未返回会话 ZIP 文件，请刷新页面后重试。');
        }
        var blob = await response.blob();
        if (!blob.size) throw new Error('导出文件为空，请重试。');
        var downloadUrl = URL.createObjectURL(blob);
        var link = document.createElement('a');
        var filename = (response.headers.get('Content-Disposition') || '').match(/filename="([^"]+)"/i);
        link.href = downloadUrl;
        link.download = filename ? filename[1] : 'session-' + sessionId + '.zip';
        link.hidden = true;
        document.body.appendChild(link);
        try {
            link.click();
        } finally {
            link.remove();
            // Give both Chromium and the desktop shell time to consume the URL.
            setTimeout(function () { URL.revokeObjectURL(downloadUrl); }, 60000);
        }
    } catch (err) {
        console.error('导出会话失败', err);
        showUiAlert({
            title: '导出失败',
            message: String((err && err.message) || err || '无法导出该会话'),
            variant: 'error',
        });
    } finally {
        sessionExportsInFlight.delete(sessionId);
        syncExportMenus();
    }
}

async function deleteSessionFromMenu(sess, rowDiv) {
    const okDel = await openUiModal({
        title: '删除会话',
        subtitle: '此操作不可恢复',
        message: '确定删除会话「' + String(sess.name || '未命名') + '」吗？其中的消息与记录将被移除。',
        danger: true,
        confirmText: '删除会话',
        cancelText: '取消',
    });
    if (!okDel) return;
    const wasArchivedLoaded = sessionStore.archivedLoaded;
    const deletedSessionId = String(sess.id || '');
    await removeDeletedSessionFromUi(sess, rowDiv);
    void requestInterrupt(deletedSessionId, '', 'session_deleted');
    void fetch('/sessions/' + encodeURIComponent(deletedSessionId), { method: 'DELETE' })
        .then(function (resp) {
            if (!resp.ok) throw new Error('delete failed: ' + resp.status);
            releaseDeletedSessionDock(deletedSessionId);
        })
        .catch(function (err) {
            console.error('删除会话失败:', err);
            sessionStore.clearDeletedSessionTombstone(deletedSessionId);
            void loadSessions({ skipArchivedRefresh: true });
            if (wasArchivedLoaded) void loadArchivedSessions({ background: true });
        });
}

function releaseDeletedSessionDock(sessionId) {
    if (typeof dockRightPageHost !== 'undefined') dockRightPageHost?.releaseSession(sessionId);
    if (typeof dockForgetSession === 'function') dockForgetSession(sessionId);
}

async function removeDeletedSessionFromUi(sess, rowDiv, opts) {
    const wasArchivedLoaded = sessionStore.archivedLoaded;
    const deletedSessionId = String(sess.id || '');
    const nextSession = sessionStore.list().find(function (s) {
        return s && s.id && String(s.id) !== deletedSessionId && !s.archived;
    }) || null;
    sessionStore.markDeletedSession(deletedSessionId);
    if (wasArchivedLoaded && sess.archived) {
        const archivedBeforeDelete = sessionStore.archivedSessions || [];
        const deletedArchiveIndex = archivedBeforeDelete.findIndex(function (s) {
            return s && String(s.id) === deletedSessionId;
        });
        sessionStore.setArchivedLoaded(archivedBeforeDelete.filter(function (s) {
            return s && String(s.id) !== deletedSessionId;
        }), {
            visibleCount: Math.max(
                0,
                sessionStore.archivedVisibleCount
                    - (deletedArchiveIndex >= 0 && deletedArchiveIndex < sessionStore.archivedVisibleCount ? 1 : 0)
            ),
            totalCount: Math.max(0, sessionStore.archivedCount - 1),
            exhausted: sessionStore.archivedExhausted,
        });
        syncArchivedSessionStateFromStore();
    }
    renderSessionListIfChanged(true);
    if (rowDiv && rowDiv.parentNode) rowDiv.remove();
    sessionUnreadComplete.delete(deletedSessionId);
    scheduleTitleGenerationRefresh(deletedSessionId, false);
    persistSessionUnread();
    delete draftBySession[deletedSessionId];
    removeStoredInputDraft(deletedSessionId);
    if (typeof removeStoredFollowupQueue === 'function') removeStoredFollowupQueue(deletedSessionId);
    delete lastUserMessageBySession[deletedSessionId];
    clearContextStateForSession(deletedSessionId);
    if (typeof discardCachedSessionStream === 'function') discardCachedSessionStream(deletedSessionId);
    if (isSessionRunning(sess.id)) {
        const r = abortSessionRun(sess.id, 'delete');
        if (r && r.ctx && r.ctx.stream && r.ctx.stream.parentNode) r.ctx.stream.remove();
        setSendButtonState();
        syncSessionListIndicatorClasses();
    }
    if (currentSessionId === deletedSessionId && !(opts && opts.deferSwitch)) {
        if (nextSession) await switchSession(nextSession.id);
        else await createNewSession();
    }
}

function bindSessionActionMenu(wrap, getSession, rowDiv) {
    if (!wrap || wrap.dataset.sessionMenuBound === '1') return;
    wrap.dataset.sessionMenuBound = '1';
    var moreBtn = wrap.querySelector('.session-more-btn');
    if (moreBtn) {
        bindUiHoverTip(moreBtn);
        moreBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            var wasOpen = wrap.classList.contains('is-open');
            closeAllSessionMenus();
            var sess = getSession();
            if (!sess) return;
            syncSessionMenuLabels(wrap, sess);
            if (!wasOpen) {
                wrap.classList.add('is-open');
                moreBtn.setAttribute('aria-expanded', 'true');
                // 打开后把焦点留在触发按钮上：↑↓/Esc 的键盘走查才有事件起点。
                try { moreBtn.focus(); } catch (err) { /* ignore */ }
                if (typeof hideUiHoverTipsNow === 'function') hideUiHoverTipsNow();
            }
        });
    }
    // DSH 对齐：Esc 关闭并把焦点还给触发按钮，↑↓/Home/End 在菜单项之间走查。
    wrap.addEventListener('keydown', function (e) {
        var menu = wrap.querySelector('.session-more-menu');
        if (!menu || !wrap.classList.contains('is-open')) return;
        var items = Array.prototype.slice.call(menu.querySelectorAll('[role="menuitem"]'));
        if (!items.length) return;
        if (e.key === 'Escape') {
            e.preventDefault();
            e.stopPropagation();
            wrap.classList.remove('is-open');
            if (moreBtn) {
                moreBtn.setAttribute('aria-expanded', 'false');
                try { moreBtn.focus(); } catch (err) { /* ignore */ }
            }
            return;
        }
        var idx = items.indexOf(document.activeElement);
        if (e.key === 'ArrowDown') {
            e.preventDefault();
            items[idx < 0 ? 0 : (idx + 1) % items.length].focus();
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            items[idx < 0 ? items.length - 1 : (idx - 1 + items.length) % items.length].focus();
        } else if (e.key === 'Home') {
            e.preventDefault();
            items[0].focus();
        } else if (e.key === 'End') {
            e.preventDefault();
            items[items.length - 1].focus();
        }
    });
    wrap.addEventListener('click', function (e) {
        var target = e.target && e.target.closest ? e.target.closest('[role="menuitem"]') : null;
        if (!target || !wrap.contains(target)) return;
        var handler = target.classList.contains('session-menu-favorite') ? toggleSessionFavoritedFromMenu
            : target.classList.contains('session-menu-pin') ? toggleSessionPinnedFromMenu
                : target.classList.contains('session-menu-todo') ? toggleSessionTodoFromMenu
                : target.classList.contains('session-menu-rename') ? renameSessionFromMenu
                    : target.classList.contains('session-menu-workdir') ? changeSessionWorkDirFromMenu
                    : target.classList.contains('session-menu-archive') ? toggleSessionArchivedFromMenu
                        : target.classList.contains('session-menu-export') ? exportSessionFromMenu
                            : target.classList.contains('session-menu-delete') ? deleteSessionFromMenu
                                : null;
        if (!handler) return;
        e.stopPropagation();
        closeAllSessionMenus();
        var sess = getSession();
        if (!sess) return;
        Promise.resolve(handler(sess, rowDiv)).catch(function (err) {
            console.error('会话菜单操作失败:', err);
        });
    });
}

var titlebarSessionMenuSnapshot = null;

function getTitlebarSessionForActions(host, wrap) {
    var sessionId = (host && host.dataset.sessionId) || currentSessionId;
    return findSessionForActions(sessionId, wrap && wrap._sessionMenuSession)
        || titlebarSessionMenuSnapshot;
}

function syncTitlebarSessionMenu(sess) {
    var host = document.getElementById('breadcrumb-session-actions');
    if (!host) return;
    titlebarSessionMenuSnapshot = sess ? Object.assign({}, titlebarSessionMenuSnapshot || {}, sess) : null;
    host.dataset.sessionId = titlebarSessionMenuSnapshot ? String(titlebarSessionMenuSnapshot.id || '') : '';
    host.classList.toggle('hidden', !sess);
    var wrap = host.querySelector('.session-more-wrap');
    if (wrap && titlebarSessionMenuSnapshot) syncSessionMenuLabels(wrap, titlebarSessionMenuSnapshot);
}

(function mountTitlebarSessionMenu() {
    var host = document.getElementById('breadcrumb-session-actions');
    if (!host || host.dataset.sessionMenuMounted === '1') return;
    host.dataset.sessionMenuMounted = '1';
    host.innerHTML = buildSessionMoreMenuMarkup();
    var wrap = host.querySelector('.session-more-wrap');
    bindSessionActionMenu(wrap, function () {
        return getTitlebarSessionForActions(host, wrap);
    }, null);
    syncTitlebarSessionMenu(currentSessionId ? findSessionForActions(currentSessionId, null) : null);
})();

/** 创建并绑定单条会话及其分区操作菜单。 */
function buildAndBindSessionRow(sess, allSessions, nextStreamMap) {
    const div = document.createElement('div');
    div.className = 'session-item';
    div.dataset.sessionId = sess.id || '';
    // 记录指针进入本行的时刻（见上面的 capture 拦截）：用于区分"点这一行"与"点浮出的图标"。
    div.addEventListener('mouseenter', function () {
        div.dataset.hoverAt = String(Date.now());
    });
    if (sidebarHighlightedSessionId() === sess.id) div.classList.add('active');
    if (sess.id) nextStreamMap[sess.id] = !!sess.stream_active;
    if (sess.id) scheduleTitleGenerationRefresh(sess.id, !!sess.title_generation_pending);
    var displayName = typeof localizeSessionPlaceholderName === 'function'
        ? localizeSessionPlaceholderName(sess.name)
        : (sess.name || '');
    div.innerHTML = '<div class="session-item-head">'
        + '<div class="session-item-main">'
        + '<div class="session-item-title-row">'
        + '<span class="session-name" data-id="' + escapeHtml(String(sess.id || '')) + '" data-original="' + escapeHtml(sess.name) + '">' + escapeHtml(displayName) + '</span>'
        + '<span class="session-todo-badge" aria-label="待办"' + (sess.todo ? '' : ' hidden') + '>待办</span>'
        + '<span class="session-draft-badge" aria-label="草稿" hidden>草稿</span>'
        // 归档标记：工作目录模式下归档会话并回各自目录后，行内标出它已归档。
        + '<span class="session-archived-badge" aria-label="已归档" title="已归档"' + (sess.archived ? '' : ' hidden') + '>归档</span>'
        + '<span class="session-item-date"></span>'
        // 收藏标记：与置顶标记同排、同规格；hover 时一起淡出，把位置让给行内动作。
        + '<span class="session-favorite-mark" aria-label="已收藏" title="已收藏"' + (sess.favorite ? '' : ' hidden') + '>' + SIDEBAR_ICON_SVG.star + '</span>'
        // 置顶标记（DSH 同款）：行尾、相对时间之后的一枚 16px 图钉；hover 时与时间一起淡出，
        // 把位置让给行内动作（置顶/⋯），避免同一位置出现两个图钉。
        + '<span class="session-pin-mark" aria-label="置顶" title="置顶"' + (sess.pinned ? '' : ' hidden') + '>' + SIDEBAR_ICON_SVG.pin + '</span>'
        // 动作区与相对时间共用标题行的定位容器，避免被第二行摘要拉低。
        + '<div class="session-item-actions">'
        + '<button type="button" class="session-row-icon session-row-pin" data-session-pin aria-label="置顶会话" aria-pressed="false" data-ui-tip="置顶会话">'
        + SIDEBAR_ICON_SVG.pin + '</button>'
        + buildSessionMoreMenuMarkup()
        + '</div>'
        + '</div>'
        + '<div class="session-last-query"></div>'
        + '</div>'
        + '</div>';
    if (typeof updateHumanInteractionSessionBadge === 'function') {
        setTimeout(function () { updateHumanInteractionSessionBadge(sess.id); }, 0);
    }
    var wsLine = formatSessionListSubtitle(sess);
    var wsEl = div.querySelector('.session-last-query');
    if (wsEl) wsEl.textContent = wsLine;
    var dateEl = div.querySelector('.session-item-date');
    var dateLine = '';
    if (dateEl) {
        // 行列尾用相对时间（DSH 风格），完整时间仍在整行 tooltip 里。
        // 活动时间戳落一份在 DOM 上：30 秒共享时钟据此做纯文本刷新（不动列表结构）。
        var activityTs = typeof sessionActivityTimestampMs === 'function' ? sessionActivityTimestampMs(sess) : 0;
        if (activityTs > 0) dateEl.setAttribute('data-activity-at', String(activityTs));
        dateLine = typeof formatSessionListRelativeTime === 'function'
            ? formatSessionListRelativeTime(sess)
            : '';
        dateEl.textContent = dateLine || '';
    }
    var itemTip = typeof buildSessionItemTooltip === 'function' ? buildSessionItemTooltip(sess) : '';
    if (itemTip) {
        div.setAttribute('data-ui-tip', itemTip);
        bindUiHoverTip(div);
    }
    var moreWrap = div.querySelector('.session-more-wrap');
    syncSessionMenuLabels(moreWrap, sess);
    bindSessionActionMenu(moreWrap, function () {
        return findSessionForActions(sess.id, sess);
    }, div);
    var pinBtn = div.querySelector('[data-session-pin]');
    if (pinBtn) {
        bindUiHoverTip(pinBtn);
        pinBtn.addEventListener('click', function (e) {
            e.preventDefault();
            e.stopPropagation();
            var target = findSessionForActions(sess.id, sess);
            if (!target) return;
            Promise.resolve(toggleSessionPinnedFromMenu(target)).catch(function (err) {
                console.error('置顶失败:', err);
            });
                // 点「置顶」按钮时也切换到该会话：行尾这个位置在原版里就是"点行切会话"的热区，
                // 用户期望点这里能进入该会话（置顶动作照旧执行）。
                if (String(sess.id) !== String(currentSessionId || '') && typeof switchSession === 'function') {
                    Promise.resolve(switchSession(sess.id)).catch(function (err) {
                        console.error('切换会话失败:', err);
                    });
                }
        });
    }
    var nameEl = div.querySelector('.session-name');
    if (nameEl) {
        nameEl.addEventListener('dblclick', function (e) {
            e.preventDefault();
            e.stopPropagation();
            var current = findSessionForActions(sess.id, sess);
            if (!current) return;
            Promise.resolve(renameSessionFromMenu(current)).catch(function (err) {
                console.error('双击重命名会话失败:', err);
            });
        });
    }
    applySessionItemIndicators(div, sess.id, { serverStreamActive: !!sess.stream_active });
    ensureSidebarTextTimesAutoRefresh();
    return div;
}

/** 侧栏行时间自动刷新（学 DSH 的 relative-clock）：30 秒共享节拍（经统一节拍器）+ 聚焦/可见性即时补拍。
 *  只更新 .session-item-date 的文本，不触碰列表结构。 */
function refreshSessionListTimes(root) {
    var scope = root || document;
    if (!scope || !scope.querySelectorAll) return;
    if (typeof formatSessionListRelativeTimeFromTs !== 'function') return;
    var now = Date.now();    // 一次采样：列表所有行共用同一 now（与 DSH 的行 props 传递方式一致）
    scope.querySelectorAll('.session-item-date[data-activity-at]').forEach(function (el) {
        var ts = Number(el.getAttribute('data-activity-at')) || 0;
        var txt = ts > 0 ? formatSessionListRelativeTimeFromTs(ts, now) : '';
        if (el.textContent !== txt) el.textContent = txt;
    });
}

// ═══════════════════════════════════════════════════════════
// 侧栏统一刷新节拍（学 DSH 的共享时钟思路）
//   一个动态定时器驱动所有周期性刷新任务：任务各自带周期与可见性策略；
//   「只在可见时有意义」的任务在窗口隐藏时整体跳过；恢复可见/聚焦时立即补拍。
//   取代此前彼此独立的 5s / 30s / 60s 三个 setInterval。
// ═══════════════════════════════════════════════════════════
var sidebarRefreshTasks = [];
var sidebarRefreshTimer = null;

function registerSidebarRefreshTask(key, everyMs, run, opts) {
    opts = opts || {};
    if (!key || typeof run !== 'function') return;
    var existing = sidebarRefreshTasks.find(function (t) { return t.key === key; });
    if (existing) {
        existing.everyMs = Math.max(1000, Number(everyMs) || 30000);
        existing.run = run;
        existing.runWhenHidden = !!opts.runWhenHidden;
    } else {
        // lastAt = 0：注册后的第一次到期判定即为「立即执行」（保留各任务"启动先跑一次"的旧语义）。
        sidebarRefreshTasks.push({
            key: key,
            everyMs: Math.max(1000, Number(everyMs) || 30000),
            run: run,
            runWhenHidden: !!opts.runWhenHidden,
            lastAt: 0,
        });
    }
    scheduleSidebarRefreshTimer();
}

function scheduleSidebarRefreshTimer() {
    if (sidebarRefreshTimer) { clearTimeout(sidebarRefreshTimer); sidebarRefreshTimer = null; }
    var now = Date.now();
    var nextIn = Infinity;
    sidebarRefreshTasks.forEach(function (t) {
        if (document.hidden && !t.runWhenHidden) return;
        nextIn = Math.min(nextIn, Math.max(t.lastAt + t.everyMs - now, 0));
    });
    // 全部任务都被隐藏跳过时不再武装定时器，等 visibilitychange 重新校准。
    if (!isFinite(nextIn)) return;
    sidebarRefreshTimer = setTimeout(runSidebarRefreshDue, Math.max(nextIn, 16));
}

function runSidebarRefreshDue() {
    sidebarRefreshTimer = null;
    var now = Date.now();
    sidebarRefreshTasks.forEach(function (t) {
        if (document.hidden && !t.runWhenHidden) return;
        if (now - t.lastAt < t.everyMs) return;
        t.lastAt = now;
        try { t.run(); } catch (e) { /* 单任务失败不影响其它任务 */ }
    });
    scheduleSidebarRefreshTimer();
}

/** 恢复可见 / 聚焦时立即补拍「可见才有意义」的任务（跳过常驻任务，避免聚焦触发额外网络请求）。 */
function catchUpSidebarRefresh() {
    var now = Date.now();
    sidebarRefreshTasks.forEach(function (t) {
        if (t.runWhenHidden || document.hidden) return;
        t.lastAt = now;
        try { t.run(); } catch (e) { /* ignore */ }
    });
    scheduleSidebarRefreshTimer();
}

document.addEventListener('visibilitychange', function () {
    if (document.hidden) scheduleSidebarRefreshTimer();   // 隐藏：按隐藏策略重排
    else catchUpSidebarRefresh();                          // 恢复可见：立即补拍
});
window.addEventListener('focus', catchUpSidebarRefresh);

/** 只读调试句柄：用于自动化验证节拍统一与任务周期。 */
window.__sidebarRefreshDebug = function () {
    return sidebarRefreshTasks.map(function (t) {
        return { key: t.key, everyMs: t.everyMs, runWhenHidden: t.runWhenHidden, lastAt: t.lastAt };
    });
};

/** 两类时间文案（侧栏相对时间 + 消息绝对时间）共用一个 30 秒任务：
 *  同属分钟粒度、同属"只改文本"，分两个任务只是重复；合并后一拍完成、状态天然一致。 */
function ensureSidebarTextTimesAutoRefresh() {
    if (window.__sidebarTextTimesBound) return;
    window.__sidebarTextTimesBound = true;
    registerSidebarRefreshTask('text-times', 30000, function () {
        refreshSessionListTimes();
        if (typeof refreshUserMessageTimes === 'function') refreshUserMessageTimes(document);
    }, { runWhenHidden: false });
}

const sessionTitleRefreshState = Object.create(null);

function scheduleTitleGenerationRefresh(sessionId, pending) {
    const sid = String(sessionId || '');
    if (!sid) return;
    let state = sessionTitleRefreshState[sid];
    if (!pending) {
        if (state && state.timer) clearTimeout(state.timer);
        delete sessionTitleRefreshState[sid];
        return;
    }
    if (!state) state = sessionTitleRefreshState[sid] = { attempts: 0, timer: null };
    if (state.timer || state.attempts >= 60) return;
    const delayMs = Math.min(10000, Math.round(1000 * Math.pow(1.45, state.attempts)));
    state.timer = setTimeout(function () {
        state.timer = null;
        state.attempts += 1;
        void refreshSingleSessionRow(sid);
    }, delayMs);
}

const sessionNameRecheckState = Object.create(null);

/**
 * run 结束后对「名字可能刚生成」的会话做有限复查（兜底）。
 *
 * 标题由服务端后台 worker 生成，前端只在 title_generation_pending 窗口内轮询；
 * 一旦本次 run 的收尾请求与「生成完成」擦肩而过（错过窗口），会话名会一直停留
 * 在旧值，直到用户手动切换会话。这里以 run 结束时的名字为基线短周期复查：
 * 名字一变立即停止；到上限（默认 30s）无变化也停止。
 */
function scheduleSessionNameRecheck(sessionId, opts) {
    const sid = String(sessionId || '');
    if (!sid || !sessionsList) return;
    const baseline = String((opts && opts.baseline) || '');
    const maxAttempts = Math.max(1, Math.min(60, Number((opts && opts.maxAttempts) || 15)));
    const delayMs = Math.max(600, Number((opts && opts.delayMs) || 2000));
    let state = sessionNameRecheckState[sid];
    if (!state) {
        state = sessionNameRecheckState[sid] = { attempts: 0, timer: null, baseline: '', maxAttempts: maxAttempts, delayMs: delayMs };
    }
    if (baseline) state.baseline = baseline;
    state.maxAttempts = maxAttempts;
    state.delayMs = delayMs;
    if (state.timer) return;
    const tick = async function () {
        state.timer = null;
        state.attempts += 1;
        await refreshSingleSessionRow(sid);
        const live = sessionNameRecheckState[sid];
        if (!live) return;
        const session = sessionStore.get(sid);
        const currentName = session ? String(session.name || '') : '';
        if (currentName && live.baseline && currentName !== live.baseline) {
            delete sessionNameRecheckState[sid];
            return;
        }
        if (live.attempts >= live.maxAttempts) {
            delete sessionNameRecheckState[sid];
            return;
        }
        live.timer = setTimeout(tick, live.delayMs);
    };
    state.timer = setTimeout(tick, delayMs);
}

var sessionRowRefreshPromises = new Map();
async function refreshSingleSessionRow(sessionId) {
    if (sessionRowRefreshPromises.has(sessionId)) return sessionRowRefreshPromises.get(sessionId);
    var promise = refreshSingleSessionRowInner(sessionId);
    sessionRowRefreshPromises.set(sessionId, promise);
    try { return await promise; }
    finally { if (sessionRowRefreshPromises.get(sessionId) === promise) sessionRowRefreshPromises.delete(sessionId); }
}

async function refreshSingleSessionRowInner(sessionId) {
    if (!sessionId || !sessionsList) return;
    try {
        const response = await fetch('/sessions/' + encodeURIComponent(sessionId));
        if (!response.ok) return;
        const sess = await response.json();
        if (!sess || !sess.id) return;
        scheduleTitleGenerationRefresh(sess.id, !!sess.title_generation_pending);
        if (sess.is_subagent) {
            // Child details must be addressable without inserting a duplicate
            // row into the root-session sidebar.
            sessionStore.sessionsById.set(String(sess.id), sess);
            setSessionServerStreamActive(sess.id, !!sess.stream_active);
        } else {
            applySessionPatch({
                session: sess,
                session_id: sess.id,
            });
        }
        const appliedSession = sessionStore.get(sess.id) || sess;
        sessionStore.applyActiveRunForSession(
            sess.id,
            sess.active_run || (sess.run_active ? {
                session_id: sess.id,
                run_active: true,
                started_at: sess.run_started_at || null,
            } : null)
        );
        if (appliedSession.unread_result) {
            if (!sessionUnreadComplete.has(sess.id)) {
                sessionUnreadComplete.add(sess.id);
                persistSessionUnread();
            }
        } else if (sessionUnreadComplete.delete(sess.id)) {
            persistSessionUnread();
        }
        if (sessionHasBackgroundWork(sess)) {
            sessionUnreadComplete.delete(sess.id);
            persistSessionUnread();
        }
        renderSessionListIfChanged(false);
        if (!sess.is_subagent && typeof maybeAutoResumeInterruptedReact === 'function') {
            maybeAutoResumeInterruptedReact(sessionId, sess);
        }
        return sess;
    } catch (e) {
        console.error('刷新会话摘要失败:', e);
    }
}

let sessionListLoadEpoch = 0;
let sessionListLoadPromise = null;
let sessionListLayoutKey = '';
let sessionListContentMap = null;
let materializeNewSessionQueue = null;
// 点“新会话”后立即启动的后台预取（服务端隐藏草稿会话）：{ sessionId, response, session }。
// 页面内重复点击与刷新后重新进入草稿态都复用它，避免把会话文件创建算进首条消息的等待。
let pendingNewSession = null;
let prefetchNewSessionPromise = null;
let prefetchNewSessionWorkDir = null;
const PENDING_NEW_SESSION_KEY = 'myagent-pending-new-session-id';
// 下一个新会话要用的工作目录（绝对路径）。由「在新工作目录新建会话」设置，
// 随 POST /sessions 的 work_dir 字段提交；会话创建后即清空，回到全局默认目录。
let newSessionWorkDir = '';
let newSessionWorkDirRevision = 0;
let archivedSessionsLoaded = false;
let archivedSessionsCache = null;
let archivedSessionsCount = 0;
let archivedSessionsLoadEpoch = 0;
let archivedSessionsLoadingEpoch = 0;

function isArchivedSessionsLoading() {
    return archivedSessionsLoadingEpoch > 0 && archivedSessionsLoadingEpoch === archivedSessionsLoadEpoch;
}

function syncArchivedSessionStateFromStore() {
    archivedSessionsLoaded = !!sessionStore.archivedLoaded;
    archivedSessionsCache = sessionStore.archivedSessions;
    archivedSessionsCount = sessionStore.archivedCount;
}

/** 渲染键拆两半（增量渲染的地基）：
 *  - 布局键：分组方式/筛选 + 实际渲染出的 (区块·分组·会话) 有序序列 + 归档计数类装饰。
 *    只在"结构或顺序"变化时改变（新建/删除/置顶/归档/排序变化 → 整表重建）。
 *  - 内容键：每会话的"可见字段"指纹（名字/待办/活动时间/预览/工作目录…）。
 *    纯内容变化可以只替换受影响的行，不再整表重建。 */
function computeSessionListLayoutKey() {
    const sections = selectSessionSections();
    const query = (typeof getSessionListSearchQuery === 'function') ? getSessionListSearchQuery() : '';
    const parts = [
        'groupBy=' + (typeof getSessionGroupBy === 'function' ? getSessionGroupBy() : 'time'),
        'q=' + query,
        'archive=' + (typeof getSessionArchiveFilter === 'function' ? getSessionArchiveFilter() : 'show'),
        'archivedLoaded=' + (sessionStore.archivedLoaded ? '1' : '0'),
        'archivedCount=' + String(sessionStore.archivedCount || 0),
        'archivedVisible=' + String(sessionStore.archivedVisibleCount || 0),
        'searching=' + (query ? '1' : '0'),
    ];
    const pushIds = function (tag, list) {
        if (!Array.isArray(list)) return;
        for (let i = 0; i < list.length; i += 1) {
            const s = list[i];
            if (s && s.id) parts.push(tag + ':' + s.id);
        }
    };
    pushIds('p', sections.pinned);
    pushIds('f', sections.favorites);
    if (Array.isArray(sections.normalGroups) && sections.normalGroups.length) {
        sections.normalGroups.forEach(function (group) {
            parts.push('g:' + String((group && group.key) || ''));
            // 实际渲染出的行 = 配额截断后的集合；「显示更多」按钮存在与否也进键，
            // 展开/收起时布局键变化 → 触发整表重建。
            var vis = (group && group.isWorkDirGroup && typeof sessionGroupSessionsVisible === 'function')
                ? sessionGroupSessionsVisible(group, { noLimit: !!query })
                : { rows: (group && group.sessions) || [], hiddenCount: 0 };
            pushIds('n', vis.rows);
            if (vis.hiddenCount > 0) parts.push('of:' + String((group && group.key) || ''));
        });
    } else {
        pushIds('n', sections.normal);
    }
    pushIds('a', sections.archived);
    return parts.join('\u001e');
}

function computeSessionListContentMap() {
    const map = Object.create(null);
    const stamp = function (s) {
        if (!s || !s.id) return;
        map[s.id] = [
            s.name || '',
            s.pinned ? 'p' : '',
            s.favorite ? 'f' : '',
            s.todo ? 't' : '',
            s.archived ? 'a' : '',
            s.last_activity_at || s.updated_at || '',
            s.last_user_preview || '',
            s.work_dir || '',
            s.work_dir_label || '',
            s.work_dir_is_default ? 'd' : '',
        ].join('\u001f');
    };
    sessionStore.list().forEach(stamp);
    sessionStore.archivedList().forEach(stamp);
    return map;
}

function sessionContentMapsEqual(a, b) {
    if (a === b) return true;
    if (!a || !b) return false;
    const keys = Object.keys(a);
    if (keys.length !== Object.keys(b).length) return false;
    for (let i = 0; i < keys.length; i += 1) {
        if (a[keys[i]] !== b[keys[i]]) return false;
    }
    return true;
}

/** 内容级变化：只就地替换受影响的会话行（保序、保结构）。
 *  stream 映射按"实际渲染出的集合"构建，与整表渲染语义一致；
 *  行数过多（> 24）时退化为整表重建，避免逐行替换的调度开销得不偿失。 */
function patchSessionListRows(ids) {
    if (!sessionsList || !ids || !ids.length) return;
    const sections = selectSessionSections();
    const nextStreamMap = Object.create(null);
    const collect = function (s) {
        if (s && s.id) nextStreamMap[s.id] = !!s.stream_active;
    };
    (sections.pinned || []).forEach(collect);
    (sections.favorites || []).forEach(collect);
    if (Array.isArray(sections.normalGroups) && sections.normalGroups.length) {
        sections.normalGroups.forEach(function (g) {
            // 与渲染/布局键一致：stream 映射只覆盖"实际渲染出的行"。
            var rows = (g && g.isWorkDirGroup && typeof sessionGroupSessionsVisible === 'function')
                ? sessionGroupSessionsVisible(g, {
                    noLimit: !!(typeof getSessionListSearchQuery === 'function' && getSessionListSearchQuery())
                }).rows
                : ((g && g.sessions) || []);
            rows.forEach(collect);
        });
    } else {
        (sections.normal || []).forEach(collect);
    }
    (sections.archived || []).forEach(collect);

    const allSessions = selectAllSessions();
    const byId = Object.create(null);
    allSessions.forEach(function (s) { if (s && s.id) byId[s.id] = s; });
    // 工作目录模式会把归档会话渲染进分组：内容级更新时也要能找到它们。
    sessionStore.archivedList().forEach(function (s) { if (s && s.id && !byId[s.id]) byId[s.id] = s; });

    let replaced = 0;
    ids.forEach(function (id) {
        const sess = byId[id];
        if (!sess) return;
        let node = null;
        try {
            node = sessionsList.querySelector('.session-item[data-session-id="' +
                ((window.CSS && CSS.escape) ? CSS.escape(id) : id) + '"]');
        } catch (e) { node = null; }
        if (!node) return;
        node.replaceWith(buildAndBindSessionRow(sess, allSessions, nextStreamMap));
        replaced += 1;
    });
    applyServerStreamActiveMap(nextStreamMap);
    if (replaced) {
        normalizeTruncatedSessionNames(sessionsList);
        if (typeof syncSessionListHead === 'function') {
            syncSessionListHead(sections, { searching: !!getSessionListSearchQuery() });
        }
        syncSessionListIndicatorClasses();
    }
    renderSessionTitleFromStore();
}

function renderSessionListIfChanged(force) {
    if (typeof sessionSearchState !== 'undefined' && sessionSearchState.dialog && sessionSearchState.q) {
        observeSessionSearchStore();
        renderSessionSearchResults();
    }
    const nextLayout = computeSessionListLayoutKey();
    const nextContent = computeSessionListContentMap();
    if (!force && nextLayout === sessionListLayoutKey && sessionContentMapsEqual(nextContent, sessionListContentMap)) {
        syncSessionListIndicatorClasses();
        renderSessionTitleFromStore();
        return;
    }
    const layoutChanged = nextLayout !== sessionListLayoutKey;
    const prevContent = sessionListContentMap;
    sessionListLayoutKey = nextLayout;
    sessionListContentMap = nextContent;

    if (!force && !layoutChanged && prevContent) {
        const changedIds = [];
        for (const id in nextContent) {
            if (prevContent[id] !== nextContent[id]) changedIds.push(id);
        }
        if (changedIds.length && changedIds.length <= 24) {
            patchSessionListRows(changedIds);
            return;
        }
    }

    const nextStreamMap = renderSessionListFromStore();
    applyServerStreamActiveMap(nextStreamMap);
    renderSessionTitleFromStore();
}

function clearSessionListError() {
    if (!sessionsList) return;
    sessionsList.classList.remove('sessions-list--error');
    if (sessionsList.dataset.loadError === '1') delete sessionsList.dataset.loadError;
}

function renderSessionListError(message) {
    if (!sessionsList) return;
    sessionListLayoutKey = '';
    sessionListContentMap = null;
    sessionsList.classList.add('sessions-list--error');
    sessionsList.dataset.loadError = '1';
    sessionsList.innerHTML = '';
    const row = document.createElement('div');
    row.className = 'session-list-error';
    row.setAttribute('role', 'status');
    row.textContent = message || '加载会话列表失败';
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'btn-small';
    retry.textContent = '重试';
    retry.addEventListener('click', function () {
        resetSessionListRetry();
        void loadSessions();
    });
    row.appendChild(retry);
    sessionsList.appendChild(row);
}

function applyOptimisticSessionUpdate(sessionId, patch) {
    const sid = String(sessionId || '');
    const current = sessionStore.get(sid) || (sessionStore.archivedLoaded
        ? (sessionStore.archivedSessions || []).find(function (session) {
            return session && String(session.id) === sid;
        })
        : null);
    if (!current) return null;
    const prev = Object.assign({}, current);
    const next = Object.assign({}, current, patch || {});
    if (Object.prototype.hasOwnProperty.call(patch || {}, 'pinned')) {
        next.pinned_at = next.pinned ? (next.pinned_at || new Date().toISOString()) : null;
    }
    sessionStore.upsert(next);
    if (prev.archived || next.archived) {
        if (sessionStore.archivedLoaded) {
            const archivedList = (sessionStore.archivedSessions || []).slice();
            const archivedIndex = archivedList.findIndex(function (s) {
                return s && String(s.id) === sid;
            });
            let visibleCount = sessionStore.archivedVisibleCount;
            let totalCount = sessionStore.archivedCount;
            if (prev.archived && next.archived) {
                if (archivedIndex >= 0) archivedList[archivedIndex] = next;
            } else if (prev.archived) {
                if (archivedIndex >= 0) archivedList.splice(archivedIndex, 1);
                if (archivedIndex >= 0 && archivedIndex < visibleCount) visibleCount -= 1;
                totalCount = Math.max(0, totalCount - 1);
            } else if (next.archived) {
                archivedList.unshift(next);
                visibleCount += 1;
                totalCount += 1;
            }
            sessionStore.setArchivedLoaded(archivedList, {
                visibleCount: visibleCount,
                totalCount: totalCount,
                exhausted: sessionStore.archivedExhausted,
            });
            syncArchivedSessionStateFromStore();
        } else if (!!prev.archived !== !!next.archived) {
            sessionStore.setArchivedCount(Math.max(
                0,
                sessionStore.archivedCount + (next.archived ? 1 : -1)
            ));
        }
    }
    renderSessionListIfChanged(true);
    return prev;
}

// Event count cache for optimistic UI updates.
const uiEventCountCache = {
    cache: new Map(),
    maxAgeMs: 10000,

    get(sessionId) {
        var entry = this.cache.get(sessionId);
        if (entry && typeof entry === 'object') return Number(entry.count) || 0;
        return Number(entry) || 0;
    },

    has(sessionId) {
        return this.cache.has(sessionId);
    },

    isFresh(sessionId, maxAgeMs) {
        var entry = this.cache.get(sessionId);
        if (!entry || typeof entry !== 'object') return false;
        var age = Date.now() - Number(entry.updatedAt || 0);
        var limit = Number(maxAgeMs) > 0 ? Number(maxAgeMs) : this.maxAgeMs;
        return age >= 0 && age <= limit;
    },

    set(sessionId, count) {
        this.cache.set(sessionId, {
            count: Math.max(0, Number(count) || 0),
            updatedAt: Date.now(),
        });
    },

    increment(sessionId) {
        const current = this.get(sessionId);
        this.set(sessionId, current + 1);
        return current + 1;
    },

    updateFromServer(sessionId, count) {
        this.set(sessionId, count);
    },

    invalidate(sessionId) {
        if (sessionId) this.cache.delete(sessionId);
    }
};

async function fetchSessionsStateSnapshot(opts) {
    opts = opts || {};
    const requestSeq = ++sessionStore.snapshotRequestSeq;
    const humanEpochs = typeof captureHumanInteractionEpochs === 'function' ? captureHumanInteractionEpochs() : null;
    const url = '/sessions/state' + (opts.includeArchived ? '?include_archived=true' : '');
    if (typeof sessionLoadingDiagnostics !== 'undefined') {
        const ownsTrace = !opts.loadingTrace;
        const trace = opts.loadingTrace || sessionLoadingDiagnostics.start('', 'session_list');
        let outcome = 'failed', failure = null;
        try {
            const result = await sessionLoadingDiagnostics.fetchJSON(trace, url, {}, 12000);
            if (!result.response.ok || !result.data || !Array.isArray(result.data.sessions)) {
                const error = new Error('invalid sessions state: ' + result.response.status);
                error.uiLoadReason = result.response.ok ? 'invalid_payload' : 'http';
                throw error;
            }
            outcome = 'success';
            return Object.assign(result.data, {include_archived:!!opts.includeArchived, client_request_seq:requestSeq,
                client_human_interaction_epochs:humanEpochs});
        } catch (error) {
            failure = error;
            throw error;
        } finally {
            if (ownsTrace) sessionLoadingDiagnostics.end(trace, outcome, failure);
        }
    }
    return fetchWithTimeout(url, {}, 12000, async function (response) {
        if (!response.ok) throw new Error('sessions state failed: ' + response.status);
        const snapshot = await response.json();
        if (!snapshot || !Array.isArray(snapshot.sessions)) throw new Error('invalid sessions state response');
        snapshot.include_archived = !!opts.includeArchived;
        snapshot.client_request_seq = requestSeq;
        snapshot.client_human_interaction_epochs = humanEpochs;
        return snapshot;
    });
}

function deriveSidebarRuntimeStatus() {
    var busy = false;
    sessionStore.runsBySession.forEach(function () { busy = true; });
    if (!busy) {
        sessionStore.activeRunInfoBySession.forEach(function (info) {
            if (!info || info.run_active !== false) busy = true;
        });
    }
    if (busy) return 'busy';
    return 'online';
}

function updateSidebarRuntimeStatus(nextStatus) {
    var footer = document.querySelector('.sidebar-runtime');
    var status = document.getElementById('sidebar-runtime-status');
    if (!footer || !status) return;
    var state = nextStatus === false ? 'offline'
        : (nextStatus === true || !nextStatus ? deriveSidebarRuntimeStatus() : String(nextStatus));
    // 左下角 Runtime 状态只表达连通性：告警（服务端 alert）不再在这里变红，
    // 会话级失败/中断仍由会话列表的红色标记呈现。
    if (state === 'alert') state = 'online';
    if (['online', 'busy', 'waiting', 'offline'].indexOf(state) < 0) state = 'online';
    footer.classList.remove('is-online', 'is-busy', 'is-waiting', 'is-alert', 'is-offline');
    footer.classList.add('is-' + state);
    var labels = {
        online: 'Runtime 在线',
        busy: 'Runtime 繁忙',
        waiting: 'Runtime 待处理',
        offline: 'Runtime 离线'
    };
    setUiRuntimeText(status, labels[state]);
    footer.dataset.runtimeStatus = state;
}

var runtimeStatusHeartbeatPending = false;
var runtimeTakeoverBySession = Object.create(null);
var lastUiActivationSeq = (function () {
    // A reload in the same tab must not replay a notification target that was
    // already consumed. A newly opened tab still picks up the latest request.
    try { return Number(sessionStorage.getItem('myagent-ui-activation-seq')) || 0; } catch (e) { return 0; }
})();
function rememberUiActivationSeq(seq) {
    lastUiActivationSeq = Number(seq) || 0;
    try { sessionStorage.setItem('myagent-ui-activation-seq', String(lastUiActivationSeq)); } catch (e) { /* optional cache */ }
}
var initialDeepLinkSession = '';
var pendingQuerySession = (function () {
    // Deep link support: /?session=<id> selects that conversation once the
    // session list is ready, then the parameter is stripped so a manual
    // refresh does not yank the user back.
    try {
        var params = new URLSearchParams(window.location.search || '');
        var sid = String(params.get('session') || '').trim();
        if (sid && /^[A-Za-z0-9][A-Za-z0-9\-]{0,63}$/.test(sid)) {
            initialDeepLinkSession = sid;
            params.delete('session');
            var nextSearch = params.toString();
            try {
                window.history.replaceState(
                    {}, '',
                    window.location.pathname + (nextSearch ? '?' + nextSearch : '') + (window.location.hash || '')
                );
            } catch (e) { /* history may be unavailable */ }
            return sid;
        }
    } catch (e) { /* ignore */ }
    return '';
})();

/* 插件体检：设置页把诊断提示词放进 localStorage，主界面在新会话就绪后自动发送一次。 */
function pluginDiagnosePromptKey(sessionId) {
    return 'myagent.pluginDiagnosePrompt:' + sessionId;
}

function hasPluginDiagnosePrompt(sessionId) {
    try { return !!localStorage.getItem(pluginDiagnosePromptKey(sessionId)); } catch (e) { return false; }
}

function maybeAutoSendPluginDiagnose(sessionId) {
    var key = pluginDiagnosePromptKey(sessionId);
    var text = '';
    try {
        text = localStorage.getItem(key) || '';
        if (text) localStorage.removeItem(key);
    } catch (e) { return; }
    if (!text) return;
    var input = document.getElementById('message-input');
    if (input) {
        input.value = text;
        if (typeof syncComposerInputState === 'function') {
            try { syncComposerInputState(); } catch (e) { /* ignore */ }
        }
    }
    if (typeof sendMessage !== 'function') return;
    try {
        var pending = sendMessage({ message: text, sessionId: sessionId });
        if (pending && typeof pending.catch === 'function') {
            pending.catch(function (error) { console.warn('plugin diagnose autosend failed', error); });
        }
    } catch (error) {
        console.warn('plugin diagnose autosend failed', error);
    }
}

/* 设置中心（应用内 iframe）通过 postMessage 调这里，避免再开一个应用页。 */
function openPluginDiagnoseSession(sessionId, prompt) {
    var sid = String(sessionId || '').trim();
    if (!sid) return;
    if (prompt) {
        try { localStorage.setItem(pluginDiagnosePromptKey(sid), String(prompt)); } catch (e) { /* ignore */ }
    }
    var run = function () { maybeAutoSendPluginDiagnose(sid); };
    if (typeof switchSession === 'function' && sid !== currentSessionId) {
        void Promise.resolve(switchSession(sid)).then(run).catch(run);
    } else {
        run();
    }
}
try { window.myagentOpenPluginDiagnose = openPluginDiagnoseSession; } catch (e) { /* ignore */ }

function maybeTakeOverActiveRuntimeSession(payload) {
    var sid = String(currentSessionId || '').trim();
    var activeIds = payload && Array.isArray(payload.active_session_ids)
        ? payload.active_session_ids.map(function (value) { return String(value || '').trim(); })
        : [];
    if (!sid || activeIds.indexOf(sid) < 0) return;
    if (typeof navigator !== 'undefined' && navigator.onLine === false) return;
    if (typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid)) return;
    if (typeof getSessionRunState === 'function' && getSessionRunState(sid)) return;
    if (runtimeTakeoverBySession[sid]) return;

    var task = (async function () {
        try {
            if (sid !== String(currentSessionId || '')) return;
            if (typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid)) return;
            if (typeof getSessionRunState === 'function' && getSessionRunState(sid)) return;
            // A heartbeat requested before run_finished may arrive afterwards.
            // Reuse the detail refresh this takeover already performs, and let
            // its identified run state decide whether there is work to attach.
            const session = await refreshSingleSessionRow(sid);
            if (!session || (!session.run_active && !session.stream_active)) return;
            if (sid !== String(currentSessionId || '')) return;
            if (typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid)) return;
            if (getSessionRunState(sid) || !isServerStreamActive(sid)) return;
            const activeInfo = sessionStore.getActiveRunInfo(sid) || {};
            const runId = String(activeInfo.run_id || activeInfo.runId || '');
            if (runId && sessionStore.isTerminalRun(sid, runId)) return;
            if (typeof resetStreamReconnectState === 'function') resetStreamReconnectState(sid);
            document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
                detail: { sessionId: sid, phase: 'runtime-takeover' },
            }));
            if (typeof attachSessionEventStream === 'function') {
                await attachSessionEventStream(sid, { skipInitialLoad: true, force: true });
            }
        } catch (error) {
            console.warn('自动接管服务端会话流失败:', error);
        }
    })();
    runtimeTakeoverBySession[sid] = task;
    void task.finally(function () {
        if (runtimeTakeoverBySession[sid] === task) delete runtimeTakeoverBySession[sid];
    });
}

async function refreshRuntimeStatus() {
    if (runtimeStatusHeartbeatPending) return;
    runtimeStatusHeartbeatPending = true;
    try {
        var response = await fetchWithTimeout('/api/runtime-status', { cache: 'no-store' }, 5000);
        if (!response.ok) throw new Error('runtime status failed: ' + response.status);
        var payload = await response.json();
        updateSidebarRuntimeStatus(payload && payload.status ? payload.status : true);
        maybeTakeOverActiveRuntimeSession(payload);
        var activationSeq = Number(payload && payload.activation_seq) || 0;
        // A backend restart resets the counter; keep the local cursor from
        // suppressing the first activation of the new process.
        if (activationSeq < lastUiActivationSeq) rememberUiActivationSeq(0);
        if (activationSeq > lastUiActivationSeq) {
            rememberUiActivationSeq(activationSeq);
            try { window.focus(); } catch (e) { /* browser policy may reject focus */ }
            var activationSession = String((payload && payload.activation_session) || '').trim();
            var activationTarget = payload && payload.activation_target;
            var activationDone = Promise.resolve();
            if (activationSession && activationSession !== currentSessionId
                    && typeof switchSession === 'function') {
                activationDone = Promise.resolve(switchSession(activationSession)).catch(function (err) {
                    /* session may be gone; do not open its plugin page in another chat */
                    return false;
                });
            }
            if (activationTarget && typeof applyUiActivationTarget === 'function') {
                void activationDone.then(function (switched) {
                    if (switched === false) return;
                    applyUiActivationTarget(activationTarget, {
                        sessionId: activationSession || currentSessionId,
                    });
                }).catch(function (err) { /* activation target is best effort */ });
            }
        }
    } catch (error) {
        updateSidebarRuntimeStatus(false);
    } finally {
        runtimeStatusHeartbeatPending = false;
    }
}

var lastFocusRuntimeStatusAt = 0;
function triggerFocusRuntimeStatusRefresh() {
    if (document.visibilityState === 'hidden') return;
    var now = Date.now();
    if (now - lastFocusRuntimeStatusAt < 300) return;
    lastFocusRuntimeStatusAt = now;
    void refreshRuntimeStatus();
}

function startRuntimeStatusHeartbeat() {
    // 统一节拍：5 秒任务；窗口隐藏时仍需运行（要支持「服务端拉起窗口 / 自动接管」能力）。
    registerSidebarRefreshTask('runtime-status', 5000, function () {
        void refreshRuntimeStatus();
    }, { runWhenHidden: true });
    // 窗口被系统通知置前时立即检查激活目标，避免干等下一次 5 秒轮询。
    if (!window.__myAgentFocusRuntimeStatusBound) {
        window.__myAgentFocusRuntimeStatusBound = true;
        window.addEventListener('focus', triggerFocusRuntimeStatusRefresh);
        document.addEventListener('visibilitychange', function () {
            if (!document.hidden) triggerFocusRuntimeStatusRefresh();
        });
    }
}

async function fetchWithTimeout(url, options, timeoutMs, consume) {
    options = options || {};
    const ms = Number(timeoutMs) > 0 ? Number(timeoutMs) : 15000;
    const controller = new AbortController();
    const outerSignal = options.signal;
    let abortReason = '';
    const abortFromOuter = function () { if (!abortReason) abortReason = 'cancelled'; controller.abort(); };
    if (outerSignal) {
        if (outerSignal.aborted) abortFromOuter();
        else outerSignal.addEventListener('abort', abortFromOuter, { once: true });
    }
    const timer = setTimeout(function () { if (!abortReason) abortReason = 'timeout'; controller.abort(); }, ms);
    const nextOptions = Object.assign({}, options, { signal: controller.signal });
    try {
        const response = await fetch(url, nextOptions);
        // Keep cancellation and the deadline alive while a JSON body is read.
        return typeof consume === 'function' ? await consume(response) : response;
    } catch (error) {
        if (error && typeof error === 'object' && abortReason) {
            error.uiLoadReason = abortReason;
            error.uiLoadTimeoutMs = ms;
        }
        throw error;
    } finally {
        clearTimeout(timer);
        if (outerSignal) outerSignal.removeEventListener('abort', abortFromOuter);
    }
}

async function fetchArchivedSessionPage(offset, limit) {
    const url = '/sessions?include_archived=true&archived_only=true&offset=' + String(offset)
        + '&limit=' + String(limit);
    const response = await fetchWithTimeout(url, {}, 15000);
    if (!response.ok) throw new Error('archived sessions failed: ' + response.status);
    const sessions = await response.json();
    const countHeader = response.headers.get('X-Archived-Count');
    const parsedCount = Number(countHeader);
    return {
        sessions: Array.isArray(sessions) ? sessions : [],
        totalCount: Number.isFinite(parsedCount) && parsedCount >= 0
            ? parsedCount
            : Math.max(offset + (Array.isArray(sessions) ? sessions.length : 0), sessionStore.archivedCount),
    };
}

function appendArchivedSessionPage(page, visibleCount, opts) {
    opts = opts || {};
    const combined = (sessionStore.archivedSessions || []).concat(page.sessions || []);
    const seen = new Set();
    const deduplicated = combined.filter(function (s) {
        const sid = s && s.id ? String(s.id) : '';
        if (!sid || seen.has(sid)) return false;
        seen.add(sid);
        return true;
    });
    sessionStore.setArchivedLoaded(deduplicated, {
        visibleCount: visibleCount,
        totalCount: page.totalCount,
        exhausted: opts.exhausted === true,
    });
}

async function prefetchNextArchivedPage(loadEpoch) {
    if (sessionStore.archivedExhausted) return;
    const cachedCount = Array.isArray(sessionStore.archivedSessions)
        ? sessionStore.archivedSessions.length
        : 0;
    const wantedCount = Math.min(
        sessionStore.archivedCount,
        sessionStore.archivedVisibleCount + ARCHIVED_SESSIONS_PAGE_SIZE
    );
    if (cachedCount >= wantedCount) return;
    const requestLimit = wantedCount - cachedCount;
    const page = await fetchArchivedSessionPage(cachedCount, requestLimit);
    if (loadEpoch !== archivedSessionsLoadEpoch) return;
    appendArchivedSessionPage(page, sessionStore.archivedVisibleCount, {
        exhausted: page.sessions.length < requestLimit,
    });
}

async function loadArchivedSessions(opts) {
    opts = opts || {};
    if (opts.auto && isArchivedSessionsLoading()) return;
    const loadEpoch = ++archivedSessionsLoadEpoch;
    archivedSessionsLoadingEpoch = loadEpoch;
    let madeVisibleProgress = false;
    try {
        if (!sessionStore.archivedLoaded) {
            const initialLimit = ARCHIVED_SESSIONS_PAGE_SIZE * 2;
            const initialPage = await fetchArchivedSessionPage(0, initialLimit);
            if (loadEpoch !== archivedSessionsLoadEpoch) return;
            sessionStore.setArchivedLoaded(initialPage.sessions, {
                visibleCount: ARCHIVED_SESSIONS_PAGE_SIZE,
                totalCount: initialPage.totalCount,
                exhausted: initialPage.sessions.length < initialLimit,
            });
            madeVisibleProgress = sessionStore.archivedVisibleCount > 0;
        } else if (opts.background || opts.refresh || !sessionStore.hasMoreArchivedSessions()) {
            const refreshLimit = Math.max(
                ARCHIVED_SESSIONS_PAGE_SIZE * 2,
                sessionStore.archivedVisibleCount + ARCHIVED_SESSIONS_PAGE_SIZE
            );
            const refreshedPage = await fetchArchivedSessionPage(0, refreshLimit);
            if (loadEpoch !== archivedSessionsLoadEpoch) return;
            sessionStore.setArchivedLoaded(refreshedPage.sessions, {
                visibleCount: sessionStore.archivedVisibleCount,
                totalCount: refreshedPage.totalCount,
                exhausted: refreshedPage.sessions.length < refreshLimit,
            });
        } else {
            let revealed = sessionStore.revealNextArchivedPage();
            let renderedNow = false;
            if (revealed === 0) {
                const cachedCount = Array.isArray(sessionStore.archivedSessions)
                    ? sessionStore.archivedSessions.length
                    : 0;
                const nextPage = await fetchArchivedSessionPage(cachedCount, ARCHIVED_SESSIONS_PAGE_SIZE);
                if (loadEpoch !== archivedSessionsLoadEpoch) return;
                appendArchivedSessionPage(nextPage, sessionStore.archivedVisibleCount, {
                    exhausted: nextPage.sessions.length < ARCHIVED_SESSIONS_PAGE_SIZE,
                });
                revealed = sessionStore.revealNextArchivedPage();
                if (revealed === 0 && !sessionStore.archivedExhausted) {
                    sessionStore.setArchivedLoaded(sessionStore.archivedSessions || [], {
                        visibleCount: sessionStore.archivedVisibleCount,
                        totalCount: nextPage.totalCount,
                        exhausted: true,
                    });
                }
            }
            madeVisibleProgress = revealed > 0;
            syncArchivedSessionStateFromStore();
            if (revealed > 0 || !sessionStore.hasMoreArchivedSessions()) {
                renderSessionListIfChanged(false);
                renderedNow = true;
            }
            clearSessionListError();
            if (sessionStore.hasMoreArchivedSessions() && !sessionStore.archivedExhausted) {
                try {
                    await prefetchNextArchivedPage(loadEpoch);
                } catch (prefetchErr) {
                    console.error('预加载下一批归档目录失败:', prefetchErr);
                }
            }
            if (loadEpoch !== archivedSessionsLoadEpoch) return;
            syncArchivedSessionStateFromStore();
            renderSessionListIfChanged(!renderedNow && !!opts.forceRender);
            clearSessionListError();
            return;
        }
        if (loadEpoch !== archivedSessionsLoadEpoch) return;
        syncArchivedSessionStateFromStore();
        renderSessionListIfChanged(!!opts.forceRender);
        clearSessionListError();
    } catch (err) {
        console.error('加载归档目录失败:', err);
        if (!opts.background) throw err;
    } finally {
        const finishedCurrentLoad = archivedSessionsLoadingEpoch === loadEpoch;
        if (finishedCurrentLoad) archivedSessionsLoadingEpoch = 0;
        if (
            finishedCurrentLoad
            && loadEpoch === archivedSessionsLoadEpoch
            && !opts.background
            && madeVisibleProgress
            && sessionStore.hasMoreArchivedSessions()
            && typeof maybeAutoLoadMoreArchivedSessions === 'function'
            && typeof requestAnimationFrame === 'function'
        ) {
            requestAnimationFrame(maybeAutoLoadMoreArchivedSessions);
        }
    }
}

var archivedSessionsAutoLoadPromise = null;

/** 工作目录分组 + 非「隐藏已归档」：归档会话要进分组，首次进入该模式时自动取第一页。
    归档目录区段此时不渲染，否则就没有「加载归档」入口了。 */
function maybeLoadArchivedForWorkDirGroups() {
    if (typeof getSessionGroupBy !== 'function' || getSessionGroupBy() !== 'workdir') return;
    if (typeof getSessionArchiveFilter === 'function' && getSessionArchiveFilter() === 'hide') return;
    if (sessionStore.archivedLoaded || archivedSessionsAutoLoadPromise) return;
    archivedSessionsAutoLoadPromise = Promise.resolve(loadArchivedSessions({ background: true, forceRender: true }))
        .catch(function (err) { console.error('加载归档会话失败:', err); })
        .finally(function () { archivedSessionsAutoLoadPromise = null; });
}

var sessionListChangeWatcherStarted = false;
var sessionListChangeWatcherEpoch = 0;
var sessionListChangeController = null;
var sessionListChangeTimer = null;
var sessionListChangeRevision = null;

function startSessionListChangeWatcher() {
    if (sessionListChangeWatcherStarted) return;
    sessionListChangeWatcherStarted = true;
    const epoch = ++sessionListChangeWatcherEpoch;
    let revision = sessionListChangeRevision != null ? sessionListChangeRevision
        : (Number(sessionStore.lastAppliedStateRevision) || 0);
    const poll = async function () {
        let delay = 0;
        const controller = new AbortController();
        sessionListChangeController = controller;
        try {
            const payload = await fetchWithTimeout('/sessions/changes?after_revision=' + revision,
                { cache: 'no-store', signal: controller.signal }, 35000, async function (response) {
                    if (!response.ok) throw new Error('session changes failed: ' + response.status);
                    return response.json();
                });
            const next = Number(payload && payload.state_revision);
            if (epoch !== sessionListChangeWatcherEpoch) return;
            if (!Number.isFinite(next) || next <= 0) throw new Error('invalid session changes response');
            // The existing long poll also carries committed terminal facts.
            // Apply them before loading summaries so a lost SSE terminal never
            // leaves a local reader or an old HTTP response owning the run.
            if (typeof applySessionTerminalNotifications === 'function') {
                applySessionTerminalNotifications(payload.terminal_events);
            }
            if (next !== Number(sessionStore.lastAppliedStateRevision)) {
                // A request already in flight can predate this notification.
                // Start a fresh one; its epoch prevents older results winning.
                const loaded = await loadSessions({ background: true, force: true });
                if (!loaded || Number(sessionStore.lastAppliedStateRevision) < next) {
                    throw new Error('session changes snapshot not yet applied');
                }
            }
            // A summary loaded above can already include a later revision.
            // Only acknowledge notifications actually delivered by this poll;
            // otherwise a terminal committed during that load is skipped.
            revision = next;
            sessionListChangeRevision = revision;
        } catch (error) {
            delay = 2000;
        } finally {
            if (sessionListChangeController === controller) sessionListChangeController = null;
            if (sessionListChangeWatcherStarted && epoch === sessionListChangeWatcherEpoch) {
                sessionListChangeTimer = setTimeout(poll, delay);
            }
        }
    };
    void poll();
}

function stopSessionListChangeWatcher() {
    sessionListChangeWatcherStarted = false;
    sessionListChangeWatcherEpoch += 1;
    if (sessionListChangeController) sessionListChangeController.abort();
    if (sessionListChangeTimer) clearTimeout(sessionListChangeTimer);
    sessionListChangeTimer = null;
}

window.addEventListener('pagehide', stopSessionListChangeWatcher);
window.addEventListener('pageshow', function (event) {
    if (event.persisted) startSessionListChangeWatcher();
});

async function loadSessions(opts) {
    opts = opts || {};
    if (sessionListLoadPromise && !opts.force) return sessionListLoadPromise;
    const pending = loadSessionsInner(opts);
    sessionListLoadPromise = pending;
    try {
        return await pending;
    } finally {
        if (sessionListLoadPromise === pending) sessionListLoadPromise = null;
    }
}

var sessionListRetryTimer = null;
var sessionListRetryAttempts = 0;
function resetSessionListRetry() {
    if (sessionListRetryTimer) clearTimeout(sessionListRetryTimer);
    sessionListRetryTimer = null;
    sessionListRetryAttempts = 0;
}

function scheduleSessionListRetry() {
    if (sessionListRetryTimer || sessionListRetryAttempts >= 3) return;
    const delay = 1000 * Math.pow(2, sessionListRetryAttempts++);
    sessionListRetryTimer = setTimeout(function () {
        sessionListRetryTimer = null;
        void loadSessions({ background: true });
    }, delay);
}

async function loadSessionsInner(opts) {
    const loadingTrace = typeof sessionLoadingDiagnostics !== 'undefined' ? sessionLoadingDiagnostics.start('', 'session_list') : null;
    let loadingOutcome = 'cancelled', loadingError = null;
    const loadEpoch = ++sessionListLoadEpoch;
    sessionStore.ui.loadingSessions = true;
    try {
        let allSessions;
        let snapshot = null;

        try {
            snapshot = await fetchSessionsStateSnapshot({loadingTrace:loadingTrace});
            if (loadEpoch !== sessionListLoadEpoch) return;
            updateSidebarRuntimeStatus(true);
            allSessions = Array.isArray(snapshot.sessions) ? snapshot.sessions : [];
        } catch (stateErr) {
            if (loadEpoch !== sessionListLoadEpoch) return false;
            console.error('加载会话状态快照失败，回退至旧接口', stateErr);
            const fallbackRequestSeq = ++sessionStore.snapshotRequestSeq;
            const fallbackHumanEpochs = typeof captureHumanInteractionEpochs === 'function' ? captureHumanInteractionEpochs() : null;
            if (loadingTrace) sessionLoadingDiagnostics.phase(loadingTrace, 'fallback');
            const result = loadingTrace
                ? await sessionLoadingDiagnostics.fetchJSON(loadingTrace, '/sessions', {}, 12000)
                : await fetchWithTimeout('/sessions', {}, 12000, async function (response) {
                if (!response.ok) throw new Error('sessions fallback failed: ' + response.status);
                const sessions = await response.json();
                if (!Array.isArray(sessions)) throw new Error('invalid sessions fallback response');
                return { response: response, sessions: sessions };
            });
            const response = result.response;
            if (!response.ok || !Array.isArray(result.data || result.sessions)) {
                const error = new Error('invalid sessions fallback: ' + response.status);
                error.uiLoadReason = response.ok ? 'invalid_payload' : 'http';
                throw error;
            }
            const archivedCountHeader = response.headers.get('X-Archived-Count');
            if (archivedCountHeader != null && archivedCountHeader !== '') {
                const parsedArchivedCount = Number(archivedCountHeader);
                if (Number.isFinite(parsedArchivedCount) && parsedArchivedCount >= 0) {
                    sessionStore.setArchivedCount(parsedArchivedCount);
                    syncArchivedSessionStateFromStore();
                }
            }
            const sessions = result.data || result.sessions;
            if (loadEpoch !== sessionListLoadEpoch) return;
            updateSidebarRuntimeStatus(true);
            allSessions = Array.isArray(sessions) ? sessions : [];
            snapshot = {
                sessions: allSessions,
                archived_count: archivedSessionsCount,
                client_request_seq: fallbackRequestSeq,
                client_human_interaction_epochs: fallbackHumanEpochs,
            };
        }
        if (loadingTrace) sessionLoadingDiagnostics.phase(loadingTrace, 'layout');
        applySessionSnapshot(snapshot || { sessions: allSessions, archived_count: archivedSessionsCount });
        syncArchivedSessionStateFromStore();
        allSessions = sessionStore.list();

        const idSet = new Set();
        for (let si = 0; si < allSessions.length; si += 1) {
            if (allSessions[si] && allSessions[si].id) idSet.add(allSessions[si].id);
        }
        [...sessionUnreadComplete].forEach(function (uid) {
            if (!idSet.has(uid)) sessionUnreadComplete.delete(uid);
        });
        persistSessionUnread();

        if (pendingQuerySession) {
            var queryTarget = pendingQuerySession;
            pendingQuerySession = '';
            var known = allSessions.some(function (s) { return s && s.id === queryTarget; });
            var diagnosePrompt = hasPluginDiagnosePrompt(queryTarget);
            if ((known || diagnosePrompt) && queryTarget !== currentSessionId && typeof switchSession === 'function') {
                void Promise.resolve(switchSession(queryTarget)).then(function () {
                    maybeAutoSendPluginDiagnose(queryTarget);
                }).catch(function (err) { /* ignore */ });
            } else if (!known && !diagnosePrompt && sessionStore.archivedCount > 0
                    && queryTarget !== currentSessionId && typeof switchSession === 'function') {
                // 冷启动深链可能指向已归档会话：先查单条摘要确认存在后再切换，避免误切空壳会话。
                void Promise.resolve(refreshSingleSessionRow(queryTarget)).then(function (found) {
                    if (found && found.id && queryTarget !== currentSessionId) {
                        return switchSession(queryTarget);
                    }
                }).catch(function (err) { /* ignore */ });
            } else if (queryTarget === currentSessionId) {
                maybeAutoSendPluginDiagnose(queryTarget);
            }
        }

        renderSessionListIfChanged(!!opts.forceRender);
        clearSessionListError();
        resetSessionListRetry();
        if (typeof sessionsList !== 'undefined' && sessionsList && sessionsList.dataset) sessionsList.dataset.snapshotReady = '1';
        sessionStore.ui.loadingSessions = false;
        if (opts.refreshArchived && !opts.skipArchivedRefresh && sessionStore.archivedLoaded) {
            void loadArchivedSessions({ background: true });
        }
        // 工作目录分组 + 非「隐藏已归档」：归档会话也要进分组，首次加载后自动补第一页。
        maybeLoadArchivedForWorkDirGroups();
        loadingOutcome = 'success';
        return true;
    } catch (error) {
        loadingError = error;
        if (loadEpoch !== sessionListLoadEpoch) return false;
        loadingOutcome = 'failed';
        sessionStore.ui.loadingSessions = false;
        updateSidebarRuntimeStatus(false);
        console.error('加载会话列表失败:', error);
        if (sessionStore.list().length > 0) {
            renderSessionListIfChanged(true);
            clearSessionListError();
        } else {
            renderSessionListError('加载会话列表失败');
        }
        scheduleSessionListRetry();
        return false;
    } finally {
        if (loadingTrace) sessionLoadingDiagnostics.end(loadingTrace, loadingOutcome, loadingError);
    }
}

async function reconcileRunStateFromServer(opts) {
    opts = opts || {};
    const suppressedBeforeFetch = new Set();
    if (opts.respectStopSuppress) {
        sessionStore.sessionOrder.forEach(function (sid) {
            if (isSessionStreamStopSuppressed(sid)) suppressedBeforeFetch.add(String(sid));
        });
        if (currentSessionId && isSessionStreamStopSuppressed(currentSessionId)) {
            suppressedBeforeFetch.add(String(currentSessionId));
        }
    }
    let snapshot = null;
    try {
        const cur = currentSessionId ? sessionStore.get(currentSessionId) : null;
        snapshot = await fetchSessionsStateSnapshot({
            includeArchived: !!(sessionStore.archivedLoaded || (cur && cur.archived)),
        });
    } catch (e) {
        updateSidebarRuntimeStatus(false);
        if (!opts.silent) console.error('reconcile run state failed:', e);
        return;
    }
    applySessionSnapshot(snapshot);
    updateSidebarRuntimeStatus(true);
    if (opts.respectStopSuppress) {
        suppressedBeforeFetch.forEach(function (sid) {
            if (isSessionStreamStopSuppressed(sid)) {
                sessionStore.setStreamActive(sid, false);
                const sess = sessionStore.get(sid);
                if (sess) {
                    sess.stream_active = false;
                    sess.run_active = false;
                    sess.run_started_at = null;
                }
                sessionStore.activeRunInfoBySession.delete(sid);
            }
        });
    }
    const active = new Set();
    sessionStore.activeRunInfoBySession.forEach(function (info, sid) {
        if (info && info.run_active === true) active.add(String(sid));
    });
    const localIds = [];
    sessionStore.runsBySession.forEach(function (_run, sid) {
        localIds.push(String(sid));
    });
    localIds.forEach(function (sid) {
        if (!active.has(sid)) {
            var run = getSessionRunState(sid);
            // 本地仍在消费 SSE 且未见真终态时不得误杀：/sessions/state 轻快照有 5s TTL
            // 且在“新一轮刚启动”的首步窗口可能瞬时报 inactive；15s reconcile 若此时
            // abort/endRun 会收起过程框并 seal，导致后续增量无处渲染而“卡死”。
            var streamAlive = !!(run && run.ctx && run.ctx.streamConsuming && run.ctx.terminalSeen !== true);
            if (streamAlive) return;
            var staleSubmittedStream = !!(
                run && run.submitted && run.ctx && run.ctx.streamConsuming
            );
            if (run && (run.reattached || staleSubmittedStream || run.transportClosed)) {
                abortSessionRun(sid, 'reconcile-finished');
                if (run.ctx && typeof endRunForClient === 'function') {
                    // A missing terminal SSE event must not leave the process
                    // panel running after the server has already ended this run.
                    endRunForClient(sid, run.ctx, {
                        runId: run.runId,
                        drainFollowup: false,
                        syncFollowup: false,
                        scroll: false,
                        // 对账路径不是真终态：禁止折叠/封印过程框（渲染中的内容仍需收尾）。
                        collapseProcess: false,
                    });
                }
            }
        }
    });
    if (currentSessionId && active.has(currentSessionId)) {
        const info = sessionStore.getActiveRunInfo(currentSessionId) || {};
        const run = getSessionRunState(currentSessionId);
        const ctx = run && run.ctx;
        const recovery = executionRecoveryBySession.get(String(currentSessionId)) || {};
        const agg = ctx && ctx.currentProcessGroup && ctx.currentProcessGroup.isConnected
            ? ctx.currentProcessGroup
            : findExecutionProcessGroup(getVisibleChatStream(), recovery.processGroupId, info.run_id || info.runId);
        if (agg && info.started_at) applyRunStartedAtToProcessGroup(agg, info.started_at);
    }
    syncSessionListIndicatorClasses();
    setSendButtonState();
    renderSessionListIfChanged(false);
}

function showSessionLoadRetry(sessionId) {
    var sid = String(sessionId || '');
    var stream = getVisibleChatStream();
    if (!sid || !stream) return;
    if (stream.querySelector('.session-load-retry')) return;
    var row = document.createElement('div');
    row.className = 'feed-item feed--err session-load-retry';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'history-load-older-btn';
    btn.textContent = '重新加载';
    btn.addEventListener('click', function (e) {
        e.preventDefault();
        if (typeof discardCachedSessionStream === 'function') discardCachedSessionStream(sid);
        void switchSession(sid, { forceReload: true });
    });
    row.appendChild(btn);
    stream.appendChild(row);
}

var sessionHistoryLoadController = null;
var initialSessionHistoryPrefetch = null;

function initialSessionHistoryUrl(sessionId) {
    return '/sessions/' + encodeURIComponent(sessionId)
        + '/history_snapshot?turns=' + encodeURIComponent(String(HISTORY_DIALOGUES_PER_PAGE))
        + '&event_budget=' + encodeURIComponent(String(HISTORY_EVENT_BUDGET))
        + '&include_aux=false&prefer_active_turn=true&tail_limit=200';
}

function prefetchInitialSessionHistory(sessionId) {
    if (!sessionId || initialSessionHistoryPrefetch) return;
    var controller = new AbortController();
    var url = initialSessionHistoryUrl(sessionId);
    var loadingTrace = typeof sessionLoadingDiagnostics !== 'undefined' ? sessionLoadingDiagnostics.start(sessionId, 'history') : null;
    if (loadingTrace) controller.signal.addEventListener('abort', function () {
        sessionLoadingDiagnostics.end(loadingTrace, 'cancelled');
    }, {once:true});
    initialSessionHistoryPrefetch = {
        sessionId: sessionId, url: url, controller: controller, startedAt: Date.now(),
        loadingTrace: loadingTrace,
        contextTokenVersion: typeof getContextTokenVersion === 'function' ? getContextTokenVersion(sessionId) : null,
        // Store failures for the consumer too: do not turn one timeout into
        // another full projection. Catch now to avoid an unhandled rejection.
        promise: fetchSessionHistoryJSON(url, controller.signal, loadingTrace).catch(function (error) { return { error: error }; }),
    };
}

async function fetchInitialSessionHistorySnapshot(sessionId, url, signal, loadingTrace) {
    var entry = initialSessionHistoryPrefetch;
    initialSessionHistoryPrefetch = null;
    if (entry && entry.sessionId === sessionId && entry.url === url) {
        var abort = function () { entry.controller.abort(); };
        signal.addEventListener('abort', abort, { once: true });
        if (signal.aborted) abort();
        try {
            var response = await entry.promise;
            if (response && response.error) throw response.error;
            return response;
        } finally { signal.removeEventListener('abort', abort); }
    } else if (entry) {
        entry.controller.abort();
        if (typeof sessionLoadingDiagnostics !== 'undefined') sessionLoadingDiagnostics.end(entry.loadingTrace, 'cancelled');
    }
    return fetchSessionHistoryJSON(url, signal, loadingTrace);
}

// Retry brief cold-server failures once. A timeout must not launch another
// expensive projection, and switching sessions cancels the backoff as well.
async function fetchSessionHistoryJSON(url, signal, loadingTrace) {
    for (let attempt = 0; attempt < 2; attempt += 1) {
        try {
            const result = typeof sessionLoadingDiagnostics !== 'undefined'
                ? await sessionLoadingDiagnostics.fetchJSON(loadingTrace, url, {signal:signal}, 30000, attempt + 1)
                : await fetchWithTimeout(url, { signal: signal }, 30000, async function (response) {
                return { response: response, data: await response.json().catch(function () { return null; }) };
            });
            if (attempt || [502, 503, 504].indexOf(result.response.status) < 0) return result;
        } catch (error) {
            if (attempt || (signal && signal.aborted) || error.name !== 'TypeError') throw error;
        }
        await new Promise(function (resolve, reject) {
            const abort = function () {
                clearTimeout(timer);
                if (signal) signal.removeEventListener('abort', abort);
                const error = new Error('History request cancelled');
                error.name = 'AbortError';
                reject(error);
            };
            const timer = setTimeout(function () {
                if (signal) signal.removeEventListener('abort', abort);
                resolve();
            }, 400);
            if (signal) {
                if (signal.aborted) abort();
                else signal.addEventListener('abort', abort, { once: true });
            }
        });
    }
}

/**
 * Older servers (or a window that still lands mid-turn) can return process
 * rows and a final card without the user bubble that owns them. Walk backwards
 * a bounded number of pages until the replay starts at a user message, then
 * hydrate that merged range once. The normal aligned snapshot path returns a
 * user row first and does not issue any extra request.
 */
async function backfillInitialTurnEvents(sessionId, events, pageMeta, signal, loadingTrace) {
    var merged = Array.isArray(events) ? events : [];
    if (!pageMeta || !pageMeta.has_older || !merged.length) return merged;
    // The server already chose a valid boundary (a user row or a Goal
    // continuation run). Do not walk further back just because no user row
    // exists in a continuation run.
    if (pageMeta.turn_aligned || pageMeta.alignment_kind === 'run') return merged;
    var startsAtUser = function () {
        return !!(merged[0] && merged[0].type === 'user');
    };
    var guard = 0;
    while (!startsAtUser() && pageMeta.has_older && guard < 4) {
        var before = Number(pageMeta.range_start) || 0;
        if (before <= 0) break;
        var url = '/sessions/' + encodeURIComponent(sessionId)
            + '/messages?limit=200&align_to_turn=1&before_index=' + encodeURIComponent(String(before))
            + '&event_budget=' + encodeURIComponent(String(HISTORY_EVENT_BUDGET));
        var result;
        try {
            result = await fetchSessionHistoryJSON(url, signal, loadingTrace);
        } catch (error) {
            break;
        }
        var older = result && result.data;
        if (!result.response || !result.response.ok || !older || !Array.isArray(older.events)) break;
        if (!older.events.length || Number(older.range_end) !== before) break;
        merged = older.events.concat(merged);
        pageMeta.range_start = Number(older.range_start) || 0;
        pageMeta.has_older = !!older.has_older;
        if (Number.isFinite(Number(older.total))) pageMeta.total = Number(older.total);
        guard += 1;
    }
    return merged;
}

async function loadSessionMessages(sessionId, scrollBehavior, opts) {
    const loadingTrace = typeof sessionLoadingDiagnostics !== 'undefined'
        ? (initialSessionHistoryPrefetch && initialSessionHistoryPrefetch.sessionId === sessionId
            ? initialSessionHistoryPrefetch.loadingTrace : sessionLoadingDiagnostics.start(sessionId, 'history')) : null;
    let loadingOutcome = 'cancelled', loadingError = null;
    const contextTokenVersion = typeof getContextTokenVersion === 'function'
        ? (initialSessionHistoryPrefetch && initialSessionHistoryPrefetch.sessionId === sessionId
            ? initialSessionHistoryPrefetch.contextTokenVersion : getContextTokenVersion(sessionId)) : null;
    const openSessionStartedAt = (typeof performance !== 'undefined' && performance.now)
        ? performance.now()
        : Date.now();
    scrollBehavior = scrollBehavior || 'saved-or-bottom';
    opts = opts || {};
    const loadToken = ++messageLoadEpoch;
    if (typeof sessionHistoryLoadController !== 'undefined' && sessionHistoryLoadController) sessionHistoryLoadController.abort();
    const loadController = new AbortController();
    sessionHistoryLoadController = loadController;
    let historyHydrationStream = null;
    const finishHistoryHydration = function () {
        if (historyHydrationStream) {
            if (loadToken === messageLoadEpoch || historyHydrationStream !== getVisibleChatStream()) {
                historyHydrationStream.hidden = false;
            }
            historyHydrationStream = null;
        }
        if (loadToken !== messageLoadEpoch) return;
        hideLoading();
        if (typeof attachAllHumanInteractionCards === 'function') {
            attachAllHumanInteractionCards(getVisibleChatStream());
        }
    };
    sessionStore.ui.loadingMessages = true;
    suppressTocDuringSessionLoad = true;
    if (typeof cancelSmoothStreamFollowForHistoryLoad === 'function') {
        cancelSmoothStreamFollowForHistoryLoad();
    }
    resetSessionHistoryPaging();
    try {
        let raw;
        let snapshotTocTurns = null;
        let historySource = 'messages';
        let snapshotTiming = null;
        let savedExecutions = [];
        let manualHistory = false;
        const canUseSnapshot = !opts.full && opts.useSnapshot !== false && beforeSessionMessageSnapshotAvailable();
        if (canUseSnapshot) {
            const snapshotUrl = initialSessionHistoryUrl(sessionId);
            for (let migrationAttempt = 0; migrationAttempt < 120; migrationAttempt += 1) {
                const result = migrationAttempt === 0
                    ? await fetchInitialSessionHistorySnapshot(sessionId, snapshotUrl, loadController.signal, loadingTrace)
                    : await fetchSessionHistoryJSON(snapshotUrl, loadController.signal, loadingTrace);
                const snapshotResp = result.response;
                const snapshot = result.data;
                if (snapshot && snapshot.migration_pending) {
                    if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
                    if (migrationAttempt === 119) throw new Error('历史迁移尚未完成，请稍后重新加载');
                    const retryMs = Math.max(100, Math.min(Number(snapshot.retry_after_ms) || 250, 1000));
                    await new Promise(function (resolve) { setTimeout(resolve, retryMs); });
                    continue;
                }
                // Only an older server/runtime needs the compatibility route.
                // Retrying the same projection on timeout doubles its work.
                if ([404, 405, 409].indexOf(snapshotResp.status) >= 0) break;
                if (!snapshotResp.ok || !snapshot || !snapshot.ok || !snapshot.messages) {
                    const error = new Error('history snapshot failed: ' + snapshotResp.status);
                    error.uiLoadReason = snapshotResp.ok ? 'invalid_payload' : 'http';
                    throw error;
                }
                raw = snapshot.messages;
                manualHistory = snapshot.history_mode === 'current_turn';
                savedExecutions = Array.isArray(snapshot.execution_records) ? snapshot.execution_records : [];
                executionRecoveryBySession.set(String(sessionId), {
                    lastRuntimeSeq:Number(snapshot.last_runtime_seq || 0),
                    revision:Number(snapshot.projection_revision || 0),
                    projectionVersion:Number(snapshot.projection_version || 0),
                    processGroupId:String(snapshot.process_group_id || ''),
                });
                executionRecordsBySession.set(String(sessionId), new Map());
                historySource = 'history_snapshot';
                snapshotTiming = snapshot.timing && typeof snapshot.timing === 'object'
                    ? snapshot.timing
                    : null;
                if (typeof uiEventCountCache !== 'undefined' && typeof snapshot.count === 'number') {
                    uiEventCountCache.updateFromServer(sessionId, snapshot.count);
                }
                if (Array.isArray(snapshot.user_turns)) {
                    snapshotTocTurns = snapshot.user_turns;
                    if (typeof setTocTurnsForSession === 'function') setTocTurnsForSession(sessionId, snapshot.user_turns);
                }
                if (snapshot.context_tokens && snapshot.context_tokens.estimated != null) {
                    recordContextTokens(
                        sessionId,
                        snapshot.context_tokens.estimated,
                        snapshot.context_tokens.threshold,
                        snapshot.context_tokens.breakdown,
                        { expectedVersion: contextTokenVersion, stale: !!(snapshot.context_tokens.stale || snapshot.context_tokens.pending_recalculation) }
                    );
                }
                if (typeof snapshot.stream_active === 'boolean' || typeof snapshot.run_active === 'boolean') {
                    const __snapActive = !!(snapshot.stream_active || snapshot.run_active);
                    sessionStore.applyActiveRunForSession(
                        sessionId,
                        snapshot.active_run || (__snapActive ? {
                            session_id: sessionId,
                            run_active: true,
                            started_at: snapshot.run_started_at || null,
                            runtime_v2: snapshot.source === 'runtime_v2_snapshot',
                        } : null)
                    );
                }
                break;
            }
        }
        if (!raw) {
            manualHistory = !opts.full && !!(getSessionRunState(sessionId) || isServerStreamActive(sessionId));
            let url = '/sessions/' + encodeURIComponent(sessionId) + '/messages';
            if (!opts.full) {
                url += '?turns=' + (manualHistory ? 1 : HISTORY_DIALOGUES_PER_PAGE)
                    + '&event_budget=' + encodeURIComponent(String(HISTORY_EVENT_BUDGET));
            }
            const result = await fetchSessionHistoryJSON(url, loadController.signal, loadingTrace);
            if (!result.response.ok) {
                const error = new Error('messages failed: ' + result.response.status);
                error.uiLoadReason = 'http';
                throw error;
            }
            raw = result.data;
        }
        if (!Array.isArray(raw) && !(raw && typeof raw === 'object' && Array.isArray(raw.events))) {
            const error = new Error('Invalid history response');
            error.uiLoadReason = 'invalid_payload';
            throw error;
        }
        if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
        if (getSessionRunState(sessionId) && !opts.allowDuringRun) return;
        replayingMessages = true;
        if (loadingTrace) sessionLoadingDiagnostics.phase(loadingTrace, 'hydrate');
        if (typeof uiPerformance !== 'undefined') uiPerformance.sample(sessionId, 'history.fetch', elapsedSince(openSessionStartedAt));
        if (!getVisibleChatStream()) ensureVisibleChatStreamSlot();
        const vis = getVisibleChatStream();
        if (vis) {
            const loader = document.getElementById('chat-loading');
            if (loader && loader.parentNode === vis && chatContainer) {
                chatContainer.insertBefore(loader, vis);
            }
            vis.hidden = true;
            historyHydrationStream = vis;
            emptyChatStreamKeepingStrip(vis);
        }
        else {
            chatContainer.innerHTML = '';
            ensureVisibleChatStreamSlot();
        }
        markVisibleSessionStreamLoadState(sessionId, 'loading');
        let events;
        let pageMeta = null;
        if (Array.isArray(raw)) {
            events = raw;
        } else if (raw && typeof raw === 'object' && Array.isArray(raw.events)) {
            events = raw.events;
            const pageTotal = Number(raw.total) || 0;
            const pageRangeEnd = Number(raw.range_end) || 0;
            pageMeta = {
                total: pageTotal,
                range_start: Number(raw.range_start) || 0,
                range_end: pageRangeEnd,
                has_older: !!raw.has_older,
                has_newer: raw.has_newer == null ? pageRangeEnd < pageTotal : !!raw.has_newer,
                manual_history: manualHistory,
                event_limited_tail: !!raw.event_limited_tail,
                turn_aligned: !!raw.turn_aligned,
                alignment_kind: String(raw.alignment_kind || ''),
            };
            uiEventCountCache.updateFromServer(sessionId, pageMeta.total);
        } else {
            events = [];
        }
        if (!opts.full && pageMeta && !pageMeta.manual_history && events.length) {
            events = await backfillInitialTurnEvents(
                sessionId, events, pageMeta, loadController.signal, loadingTrace
            );
            if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
        }
        beginMessageReplay(sessionId, pageMeta || {
            total: events.length,
            range_start: 0,
            range_end: events.length,
        });
        if (!opts.full && pageMeta) {
            setSessionHistoryPaging({
                sessionId: sessionId,
                total: pageMeta.total,
                range_start: pageMeta.range_start,
                range_end: pageMeta.range_end,
                has_older: !!pageMeta.has_older,
                has_newer: !!pageMeta.has_newer,
                manual_history: !!pageMeta.manual_history,
                event_limited_tail: !!pageMeta.event_limited_tail,
            });
            ensureHistorySentinel(getVisibleChatStream());
        }
        if (events.length === 0) {
            suppressTocDuringSessionLoad = false;
            setWelcome();
            finishHistoryHydration();
            updateSessionTitle();
            scheduleContextTokensAfterPaint(sessionId);
            applyChatScrollAfterHistoryLoad(sessionId, scrollBehavior);
            markVisibleSessionStreamLoadState(sessionId, 'ok');
            loadingOutcome = 'success';
            logOpenSessionTiming(sessionId, {
                source: historySource,
                events: 0,
                snapshotTiming: snapshotTiming,
                totalMs: elapsedSince(openSessionStartedAt),
            });
            return true;
        }
        const loadCtx = newDomContext(getVisibleChatStream());
        if (typeof seedRenderContextRunGenerations === 'function') {
            seedRenderContextRunGenerations(loadCtx, events, savedExecutions);
        }
        const hydrationStartedAt = performance.now();
        loadCtx.lastUserEventIndex = -1;
        const indexBase = pageMeta ? pageMeta.range_start : 0;
        let replaySliceStartedAt = performance.now();
        let replayYieldCount = 0, replayYieldWaitMs = 0, replayMaxSliceMs = 0;
        for (let evi = 0; evi < events.length; evi += 1) {
            const ev = events[evi];
            if (ev && typeof ev === 'object' && ev.type) {
                reduceAndRenderMessageEvent(loadCtx, ev, {
                    sessionId: sessionId,
                    eventIndex: indexBase + evi,
                    source: 'history',
                });
            }
            if (evi + 1 < events.length && performance.now() - replaySliceStartedAt >= 12) {
                replayMaxSliceMs = Math.max(replayMaxSliceMs, performance.now() - replaySliceStartedAt);
                const yieldStartedAt = performance.now();
                if (typeof MyAgentUiTasks !== 'undefined' && MyAgentUiTasks.yieldToMain) await MyAgentUiTasks.yieldToMain();
                else await new Promise(function (resolve) { setTimeout(resolve, 0); });
                replayYieldCount += 1;
                replayYieldWaitMs += performance.now() - yieldStartedAt;
                if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
                replaySliceStartedAt = performance.now();
            }
        }
        savedExecutions.forEach(function (record) {
            updateExecutionRecord(sessionId, record);
            if (!record.ui_committed) renderExecutionRecord(loadCtx, record, sessionId);
        });
        mergeAdjacentExecutionGroups(loadCtx.stream);
        if (typeof uiPerformance !== 'undefined') {
            uiPerformance.sample(sessionId, 'history.maxReplaySlice', Math.max(replayMaxSliceMs, performance.now() - replaySliceStartedAt));
            uiPerformance.sample(sessionId, 'history.yieldWait', replayYieldWaitMs);
            uiPerformance.count(sessionId, 'history.yields', replayYieldCount);
            uiPerformance.sample(sessionId, 'history.hydrate', performance.now() - hydrationStartedAt);
            uiPerformance.count(sessionId, 'history.events', events.length);
        }
        var imageLayoutStartedAt = performance.now();
        if (loadingTrace) sessionLoadingDiagnostics.phase(loadingTrace, 'images');
        var historyScrollBehavior = scrollBehavior;
        if ((scrollBehavior === 'smooth-bottom' || scrollBehavior === 'bottom' || scrollBehavior === 'entry-bottom') && typeof prepareWorkspaceImageLayout === 'function') {
            var imagePreparation = prepareWorkspaceImageLayout(getVisibleChatStream(), sessionId);
            if (scrollBehavior === 'smooth-bottom') await imagePreparation;
            else Promise.resolve(imagePreparation).catch(function () { /* Reserved frames keep history usable. */ });
            if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
        }
        var historyImagesReady = await waitForHistoryImageLayout(
            sessionId,
            scrollBehavior,
            getVisibleChatStream()
        );
        if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
        if ((scrollBehavior === 'smooth-bottom' || scrollBehavior === 'entry-bottom') && !historyImagesReady) {
            historyScrollBehavior = 'bottom';
        }
        if (typeof uiPerformance !== 'undefined') {
            uiPerformance.sample(sessionId, 'history.images', performance.now() - imageLayoutStartedAt);
            if (!historyImagesReady) uiPerformance.count(sessionId, 'history.imageFallbacks');
        }
        finishHistoryHydration();
        if (!chatStreamHasConversationContent()) {
            suppressTocDuringSessionLoad = false;
            setWelcome();
            updateSessionTitle();
            scheduleContextTokensAfterPaint(sessionId);
            applyChatScrollAfterHistoryLoad(sessionId, scrollBehavior);
            markVisibleSessionStreamLoadState(sessionId, 'ok');
            loadingOutcome = 'success';
            logOpenSessionTiming(sessionId, {
                source: historySource,
                events: events.length,
                snapshotTiming: snapshotTiming,
                totalMs: elapsedSince(openSessionStartedAt),
            });
            return true;
        }
        if (!manualHistory && !opts.full && opts.preloadOlderIfShort && pageMeta && pageMeta.has_older && events.length <= 2) {
            await loadOlderHistoryChunk({ keepTocStable: true });
            if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
        }
        if (historyLoadScrollsToBottom(sessionId, historyScrollBehavior)) {
            tocScrollBottomOnNextBuild = true;
        }
        if (loadingTrace) sessionLoadingDiagnostics.phase(loadingTrace, 'layout');
        suppressTocDuringSessionLoad = false;
        if (snapshotTocTurns) rebuildToc({ turns: snapshotTocTurns });
        else if (!opts.tocAlreadyStarted) rebuildToc();
        updateSessionTitle();
        updateHistorySentinelVisibility();
        bindExistingLogInteractions();
        var historyScrollStartedAt = performance.now();
        if (loadingTrace) sessionLoadingDiagnostics.phase(loadingTrace, 'scroll');
        // Entry motion starts after log geometry settles and does not gate
        // history readiness or stream reattachment.
        if (historyScrollBehavior === 'bottom' || historyScrollBehavior === 'entry-bottom') finalizeExistingLogLayout();
        applyChatScrollAfterHistoryLoad(sessionId, historyScrollBehavior);
        var initialSmoothReachedBottom = await waitForChatScrollAfterHistoryLoad(sessionId, historyScrollBehavior);
        if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
        if (historyScrollBehavior !== 'bottom' && historyScrollBehavior !== 'entry-bottom') finalizeExistingLogLayout();
        if (typeof uiPerformance !== 'undefined') uiPerformance.sample(sessionId, 'history.scroll', performance.now() - historyScrollStartedAt);
        if (historyScrollBehavior === 'smooth-bottom' && initialSmoothReachedBottom) {
            setScrollTopImmediate(chatContainer, chatContainer.scrollHeight);
            requestAnimationFrame(function () {
                requestAnimationFrame(function () {
                    if (loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return;
                    setScrollTopImmediate(chatContainer, chatContainer.scrollHeight);
                });
            });
        }
        scheduleTocActiveUpdate();
        scheduleContextTokensAfterPaint(sessionId);
        markVisibleSessionStreamLoadState(sessionId, 'ok');
        loadingOutcome = 'success';
        logOpenSessionTiming(sessionId, {
            source: historySource,
            events: events.length,
            snapshotTiming: snapshotTiming,
            totalMs: elapsedSince(openSessionStartedAt),
        });
        return true;
    } catch (error) {
        loadingError = error;
        if (loadController.signal.aborted || loadToken !== messageLoadEpoch || sessionId !== currentSessionId) return false;
        loadingOutcome = 'failed';
        console.error('加载会话消息失败:', error);
        document.getElementById('chat-loading')?.remove();
        appendLogVisible('加载历史消息失败', 'error-log');
        markVisibleSessionStreamLoadState(sessionId, 'failed');
        showSessionLoadRetry(sessionId);
        return false;
    } finally {
        if (loadingTrace) sessionLoadingDiagnostics.end(loadingTrace, loadingOutcome, loadingError);
        if (sessionHistoryLoadController === loadController) sessionHistoryLoadController = null;
        finishHistoryHydration();
        if (loadToken === messageLoadEpoch) sessionStore.ui.loadingMessages = false;
        if (loadToken === messageLoadEpoch) suppressTocDuringSessionLoad = false;
        if (loadToken === messageLoadEpoch) replayingMessages = false;
    }
}

function chatStreamHasConversationContent() {
    var stream = getVisibleChatStream();
    if (!stream) return false;
    return !!stream.querySelector('.msg-wrap, .process-aggregate, .human-interaction-card, .human-interaction-banner');
}

function elapsedSince(startedAt) {
    var now = (typeof performance !== 'undefined' && performance.now)
        ? performance.now()
        : Date.now();
    return Math.max(0, Math.round(now - Number(startedAt || now)));
}

function logOpenSessionTiming(sessionId, data) {
    data = data || {};
    var timing = data.snapshotTiming && typeof data.snapshotTiming === 'object' ? data.snapshotTiming : {};
    var backendTotal = Number(timing.total || 0);
    var frontendTotal = Number(data.totalMs || 0);
    if (typeof uiPerformance !== 'undefined') {
        uiPerformance.sample(sessionId, 'history.total', frontendTotal);
        if (timing.total != null && Number.isFinite(Number(timing.total))) {
            uiPerformance.sample(sessionId, 'history.backend', backendTotal);
        }
    }
    if (frontendTotal < 500 && backendTotal < 500) return;
    console.info(
        'open_session_timing session=%s source=%s total=%sms events=%s backend_total=%sms read_page=%sms count=%sms user_turns=%sms context_tokens=%sms',
        sessionId,
        data.source || 'unknown',
        frontendTotal,
        Number(data.events || 0),
        backendTotal,
        Number(timing.read_page || 0),
        Number(timing.count || 0),
        Number(timing.user_turns || 0),
        Number(timing.context_tokens || 0)
    );
}

function beforeSessionMessageSnapshotAvailable() {
    return true;
}

async function switchSession(sessionId, opts) {
    if (globalThis.MyAgentContextMenu) globalThis.MyAgentContextMenu.close(false);
    opts = opts || {};
    if (typeof endHistorySmoothScroll === 'function') endHistorySmoothScroll();
    // 子代理寻址：任何不是"由寻址栈驱动"的会话切换都退出寻址态
    // （返回父会话时栈已先弹出，此处同样得到正确结果）。
    if (typeof subagentAddressing !== 'undefined' && subagentAddressing) {
        var addressingTop = subagentAddressing.current();
        if (!addressingTop || String(addressingTop.childSessionId || '') !== String(sessionId || '')) {
            subagentAddressing.reset();
        }
    }
    if (currentSessionId === sessionId && !opts.forceReload) {
        const stream = typeof getVisibleChatStream === 'function' ? getVisibleChatStream() : null;
        if (!(stream && stream.dataset && stream.dataset.sessionLoadFailed === '1')) {
            clearSessionUnreadState(sessionId);
            return true;
        }
        opts.forceReload = true;
    }
    if (typeof sessionHistoryLoadController !== 'undefined' && sessionHistoryLoadController) sessionHistoryLoadController.abort();
    const switchStartedAt = performance.now();
    if (opts.forceReload && typeof discardCachedSessionStream === 'function') discardCachedSessionStream(sessionId);
    const switchToken = ++switchSessionEpoch;
    // Cached restores do not start a new message request. Invalidate the old
    // request here as well, including A -> B -> A switches during hydration.
    messageLoadEpoch += 1;
    sessionStore.ui.loadingMessages = false;
    replayingMessages = false;
    cancelSmoothStreamFollowForSessionSwitch();
    // 子代理会话寻址：子会话在主对话区打开时，右侧扩展面板/历史面板保持与
    // 主 Agent 一致（不清空、不收起），只有普通会话切换才重置这些面板。
    var addressingChildSwitch = false;
    if (typeof subagentAddressing !== 'undefined' && subagentAddressing) {
        var __addrTop = subagentAddressing.current();
        addressingChildSwitch = !!__addrTop
            && String(__addrTop.childSessionId || '') === String(sessionId || '');
    }
    suppressTocDuringSessionLoad = true;
    if (!addressingChildSwitch) {
        clearTocForSessionLoad();
        clearOptionalPanelsForSessionLoad();
    }
    pendingRewriteTruncate = null;
    hideRewriteUndoToast();
    // A green-dot session represents an unread completed result. Opening it
    // must land at the newest result, never at a stale reading anchor.
    var sessionHadUnreadResult = !!(
        (sessionStore.get(sessionId) && sessionStore.get(sessionId).unread_result)
        || sessionUnreadComplete.has(sessionId)
    );
    // Startup prefetch is a fresh server read, including unread results. Do
    // not abort it merely because local unread state was restored first.
    // Cached DOM still gets discarded; explicit reloads still bypass prefetch.
    var freshInitialPrefetch = !!(opts.initialLoad && typeof initialSessionHistoryPrefetch !== 'undefined' && initialSessionHistoryPrefetch
        && initialSessionHistoryPrefetch.sessionId === sessionId);
    if ((opts.forceReload || (sessionHadUnreadResult && !freshInitialPrefetch))
        && typeof initialSessionHistoryPrefetch !== 'undefined' && initialSessionHistoryPrefetch) {
        initialSessionHistoryPrefetch.controller.abort();
        initialSessionHistoryPrefetch = null;
    }
    clearSessionUnreadState(sessionId);
    const leaving = currentSessionId;
    recentComposerQueuedFollowup = null;
    saveChatScrollForSession(leaving);
    stashInputDraft(leaving);
    if (typeof stashSkillPickerDraft === 'function') stashSkillPickerDraft(leaving);
    prepareStashLeaving(leaving);
    setCurrentSessionState(sessionId);
    // Hold observer attachment until the addressed session's durable history
    // has been restored (or its complete in-memory stream has been reused).
    sessionStore.ui.loadingMessages = true;
    // The session identity and its side-panel contents must cross the switch
    // boundary together. Waiting for history requests leaves the previous
    // session title or plan visible for a frame (and sometimes much longer on
    // a cold load).
    updateSessionTitle();
    if (typeof updateHumanInteractionBanner === 'function') updateHumanInteractionBanner(sessionId);
    localStorage.setItem('lastSessionId', sessionId);
    if (typeof applyContextTokenLabelForCurrentSession === 'function') applyContextTokenLabelForCurrentSession();
    restoreInputDraft(sessionId);
    if (typeof restoreSkillPickerDraft === 'function') restoreSkillPickerDraft(sessionId);
    if (typeof renderFollowupQueue === 'function') renderFollowupQueue(sessionId);
    if (typeof syncFollowupQueueFromServer === 'function') syncFollowupQueueFromServer(sessionId);
    if (typeof refreshModelProfileSelector === 'function') refreshModelProfileSelector(sessionId);
    if (typeof refreshHumanInteractions === 'function') void refreshHumanInteractions(sessionId);
    syncSessionListIndicatorClasses();
    // Refresh extension panels only after the new row owns the active marker;
    // otherwise the projection request can render the session we just left.
    document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
        detail: { sessionId: sessionId },
    }));
    setSendButtonState();
    // Restore/render immediately; authoritative runtime discovery runs alongside
    // history instead of adding a fixed preflight delay to every recent session.
    var sessionStateRefresh = refreshSingleSessionRow(sessionId);
    void sessionStateRefresh.then(function (latest) {
        if (switchToken !== switchSessionEpoch || sessionId !== currentSessionId || !latest) return;
        if (restoredFromCache && latest.unread_result) {
            void switchSession(sessionId, { forceReload: true });
        } else if (latest.stream_active || latest.run_active) {
            maybeStartStreamPollForSession(sessionId, { skipInitialLoad: true });
        }
    });
    if (switchToken !== switchSessionEpoch || sessionId !== currentSessionId) {
        if (typeof uiPerformance !== 'undefined') uiPerformance.count(sessionId, 'switch.cancelled');
        return false;
    }
    if (typeof uiPerformance !== 'undefined') uiPerformance.sample(sessionId, 'switch.prepare', performance.now() - switchStartedAt);
    var restoredFromCache = false;
    var restoredRunningStream = false;
    var sessionHasActiveServerRun = !!(
        isSessionRunning(sessionId)
        || (typeof isServerStreamActive === 'function' && isServerStreamActive(sessionId))
    );
    if (!opts.forceReload && (
        (restoredRunningStream = restoreStreamForRunningSession(sessionId))
        || (!sessionHadUnreadResult
            && !sessionHasActiveServerRun
            && (restoredFromCache = restoreCachedSessionStream(sessionId)))
    )) {
        suppressTocDuringSessionLoad = false;
        sessionStore.ui.loadingMessages = false;
        hideLoading();
        rebuildToc({ localOnly: true });
        updateSessionTitle();
        scheduleContextTokensAfterPaint(sessionId);
        // Only a complete, idle stream restored from the in-memory cache may
        // return to its prior reading position. A live run and a green-dot
        // completion always open on their newest content.
        var sessionIsRunningNow = !!(
            restoredRunningStream
            || isSessionRunning(sessionId)
            || (typeof isServerStreamActive === 'function' && isServerStreamActive(sessionId))
        );
        if (restoredFromCache && !sessionHadUnreadResult && !sessionIsRunningNow) {
            restoreCachedSessionScrollPosition(sessionId);
        } else {
            streamChatNearBottom = true;
            streamProcNearBottom = true;
            liveAutoFollow = true;
            scrollToBottom();
            if (sessionIsRunningNow && typeof scrollCurrentRunningProcessToBottom === 'function') {
                scrollCurrentRunningProcessToBottom(sessionId);
            }
        }
        if (switchToken !== switchSessionEpoch || sessionId !== currentSessionId) return false;
        document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
            detail: { sessionId: sessionId, phase: 'loaded' },
        }));
        setSendButtonState();
        maybeStartStreamPollForSession(sessionId, { skipInitialLoad: true });
        if (typeof uiPerformance !== 'undefined') uiPerformance.sample(sessionId,
            restoredRunningStream ? 'switch.live' : 'switch.cached', performance.now() - switchStartedAt);
        return;
    }
    const vs = getVisibleChatStream();
    resetSessionHistoryPaging();
    if (vs) emptyChatStreamKeepingStrip(vs);
    else {
        chatContainer.innerHTML = '';
        ensureVisibleChatStreamSlot();
    }
    showLoading();
    const tocAlreadyStarted = opts.useSnapshot === false && typeof startTocForSessionLoad === 'function';
    if (tocAlreadyStarted) startTocForSessionLoad(sessionId);
    return new Promise(function (resolve) {
        setTimeout(async function () {
        if (switchToken !== switchSessionEpoch || sessionId !== currentSessionId) { resolve(false); return; }
        try {
            // Cold history gets a bounded entry glide; cached streams restore
            // their viewport above. Animation never gates load completion.
            var initialScrollMode = 'entry-bottom';
            var loadedOk = await loadSessionMessages(sessionId, initialScrollMode, {
                preloadOlderIfShort: isServerStreamActive(sessionId),
                allowDuringRun: addressingChildSwitch || isServerStreamActive(sessionId),
                tocAlreadyStarted: tocAlreadyStarted,
            });
            if (!loadedOk) { resolve(false); return; }
        } catch (error) {
            console.error('切换会话加载失败:', error);
            resolve(false);
            return;
        } finally {
            if (switchToken === switchSessionEpoch && sessionId === currentSessionId) {
                hideLoading();
                sessionStore.ui.loadingMessages = false;
                suppressTocDuringSessionLoad = false;
                replayingMessages = false;
            }
        }
        if (switchToken !== switchSessionEpoch || sessionId !== currentSessionId) { resolve(false); return; }
        document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
            detail: { sessionId: sessionId, phase: 'loaded' },
        }));
        setSendButtonState();
        maybeStartStreamPollForSession(sessionId, { skipInitialLoad: true });
        if (typeof uiPerformance !== 'undefined') uiPerformance.sample(sessionId, 'switch.loaded', performance.now() - switchStartedAt);
        resolve(true);
        }, 20);
    });
}

async function createNewSession(targetWorkDir) {
    if (globalThis.MyAgentContextMenu) globalThis.MyAgentContextMenu.close(false);
    if (typeof targetWorkDir === 'string') {
        const requestedWorkDir = targetWorkDir.trim();
        rememberNewSessionWorkDir(requestedWorkDir);
        if (requestedWorkDir !== newSessionWorkDir) {
            newSessionWorkDir = requestedWorkDir;
            newSessionWorkDirRevision += 1;
            clearPendingNewSession();
        }
        if (typeof syncWelcomeSessionDirectory === 'function') {
            syncWelcomeSessionDirectory(null, requestedWorkDir);
        }
    }
    const leavingSessionId = currentSessionId;
    if (!leavingSessionId) {
        setCurrentSessionState(null);
        // 已在草稿态：复用（或继续）后台预取，不重复创建会话。
        void ensurePrefetchedNewSession();
        localStorage.setItem('lastSessionId', NEW_SESSION_DRAFT_KEY);
        if (!getVisibleChatStream()) ensureVisibleChatStreamSlot();
        const draftStream = getVisibleChatStream();
        if (!draftStream || !draftStream.querySelector('.welcome')) setWelcome();
        restoreInputDraft(null);
        if (typeof restoreSkillPickerDraft === 'function') restoreSkillPickerDraft(null);
        updateSessionTitle();
        syncSessionListIndicatorClasses();
        setSendButtonState();
        if (messageInput) messageInput.focus();
        return null;
    }

    cancelSmoothStreamFollowForSessionSwitch();
    saveChatScrollForSession(leavingSessionId);
    stashInputDraft(leavingSessionId);
    if (typeof stashSkillPickerDraft === 'function') stashSkillPickerDraft(leavingSessionId);
    prepareStashLeaving(leavingSessionId);
    clearOptionalPanelsForSessionLoad();
    clearTocForSessionLoad();
    switchSessionEpoch += 1;
    messageLoadEpoch += 1;
    setCurrentSessionState(null);
    // 点“新会话”即开始后台物化：会话目录、元数据与索引在用户写首条消息之前落好，
    // 发送时直接复用，不再把真实会话文件的创建算进首条消息的等待时间。
    void ensurePrefetchedNewSession();
    localStorage.setItem('lastSessionId', NEW_SESSION_DRAFT_KEY);
    if (!getVisibleChatStream()) ensureVisibleChatStreamSlot();
    setWelcome();
    restoreInputDraft(null);
    if (typeof restoreSkillPickerDraft === 'function') restoreSkillPickerDraft(null);
    if (typeof renderFollowupQueue === 'function') renderFollowupQueue(null);
    if (typeof refreshModelProfileSelector === 'function') refreshModelProfileSelector(null);
    updateSessionTitle();
    syncSessionListIndicatorClasses();
    replayingMessages = false;
    hideLoading();
    setSendButtonState();
    document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
        detail: { sessionId: null, phase: 'draft' },
    }));
    if (messageInput) messageInput.focus();
    return null;
}

/* ── 新建会话：可选工作目录 ────────────────────────────────────────────────
   菜单两项：在当前工作目录新建 / 在新工作目录新建（复用 MyAgentPathPicker 的原生目录
   选择器）。选定的目录只作用于「下一个新会话」：草稿态会立刻按新目录重开隐藏草稿。
   已有会话通过会话菜单的「切换工作区」直接修改。 */

/** 目录选择器不可用（无原生对话框 / 无该 API）时的手填兜底；返回绝对路径或 null。 */
function promptNewSessionWorkDirFallback(initial, reason) {
    if (typeof openUiModal !== 'function') return Promise.resolve(null);
    const detail = String(reason || '').trim();
    return openUiModal({
        title: '选择工作目录',
        message: detail
            ? ('系统目录选择器没能返回目录（' + detail + '）。请直接填写目标工作目录的绝对路径。')
            : '无法打开系统目录选择器，请直接填写目标工作目录的绝对路径。',
        inputLabel: '工作目录绝对路径',
        inputValue: String(initial || ''),
        inputPlaceholder: 'D:\\work\\my-project',
        confirmText: '选择此目录',
        cancelText: '取消',
    }).then(function (value) {
        return typeof value === 'string' ? value : null;
    });
}

async function pickNewSessionWorkDir(initialDir) {
    const initial = initialDir || activeSessionWorkDir()
        || newSessionWorkDirTarget()
        || ((typeof getActiveWorkDir === 'function') ? getActiveWorkDir() : '');
    const picker = (typeof window !== 'undefined' && window.MyAgentPathPicker)
        ? window.MyAgentPathPicker
        : null;
    let failure = '';
    if (picker && typeof picker.pickPath === 'function') {
        try {
            const picked = await picker.pickPath('directory', initial, false);
            if (picked) return String(picked);
            return null; // 用户取消
        } catch (error) {
            failure = String((error && error.message) || error || '');
            console.warn('目录选择器不可用，改为手填路径:', error);
        }
    }
    return promptNewSessionWorkDirFallback(initial, failure);
}

/** 路径末级名字：`D:\work\proj` → `proj`（目录名优先于完整路径）。 */
function workDirDisplayName(path) {
    const parts = String(path || '').replace(/\\/g, '/').replace(/\/+$/, '').split('/').filter(Boolean);
    return parts.length ? parts[parts.length - 1] : String(path || '');
}

/** 路径比较用的规范形式（Windows 不区分大小写，去掉结尾分隔符）。 */
function normalizeWorkDirIdentity(path) {
    return String(path || '').replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
}

/**
 * 「已经创建过的工作目录」：默认工作目录 + 各会话自己的工作目录。
 * 默认目录固定排第一（可以随时切回去），其余按最近活动倒序。
 */
function listCreatedSessionWorkDirs() {
    const defaultPath = String(
        ((typeof window !== 'undefined' && window.__WORK_DIR__) || '')
    ).trim();
    const defaultEntry = {
        key: '__default__',
        label: '默认工作目录',
        path: '',
        absolutePath: defaultPath,
        isDefault: true,
        count: 0,
        activityMs: 0,
    };
    const byKey = Object.create(null);
    byKey[defaultEntry.key] = defaultEntry;
    const out = [defaultEntry];
    let sessions = [];
    try { sessions = sessionStore.list(); } catch (error) { sessions = []; }
    sessions.forEach(function (session) {
        if (!session) return;
        const path = String(session.work_dir || '').trim();
        const isDefault = !!session.work_dir_is_default || !path;
        const key = isDefault
            ? '__default__'
            : ('path:' + normalizeWorkDirIdentity(path));
        let entry = byKey[key];
        if (!entry) {
            entry = {
                key: key,
                label: String(session.work_dir_label || '').trim() || workDirDisplayName(path),
                path: path,
                absolutePath: path,
                isDefault: false,
                count: 0,
                activityMs: 0,
            };
            byKey[key] = entry;
            out.push(entry);
        }
        entry.count += 1;
        if (isDefault && !entry.absolutePath) entry.absolutePath = path;
        const stamp = Date.parse(session.last_activity_at || session.updated_at || '');
        if (Number.isFinite(stamp) && stamp > entry.activityMs) entry.activityMs = stamp;
    });
    const rest = out.slice(1).sort(function (a, b) {
        if (b.activityMs !== a.activityMs) return b.activityMs - a.activityMs;
        return 0;
    });
    return [out[0]].concat(rest);
}

/** 重新填充欢迎页「选择」下拉：当前生效的目录打勾。 */
function renderWelcomeSessionDirectoryMenu(menu) {
    if (!menu) return;
    const selected = String(newSessionWorkDirTarget() || '');
    const selectedId = normalizeWorkDirIdentity(selected);
    menu.innerHTML = '';
    listCreatedSessionWorkDirs().forEach(function (entry) {
        const active = entry.isDefault
            ? (!selectedId
                || (!!entry.absolutePath
                    && selectedId === normalizeWorkDirIdentity(entry.absolutePath)))
            : (!!selectedId && selectedId === normalizeWorkDirIdentity(entry.path));
        const item = document.createElement('button');
        item.type = 'button';
        item.className = 'welcome-session-dir-item' + (active ? ' is-active' : '');
        item.setAttribute('role', 'menuitemradio');
        item.setAttribute('aria-checked', active ? 'true' : 'false');
        // 空串 = 服务端全局默认目录。
        item.setAttribute('data-welcome-session-workdir', entry.path || '');
        const head = document.createElement('span');
        head.className = 'welcome-session-dir-item-head';
        const name = document.createElement('span');
        name.className = 'welcome-session-dir-item-name';
        name.textContent = entry.label;
        const check = document.createElement('span');
        check.className = 'welcome-session-dir-item-check';
        check.innerHTML = SIDEBAR_ICON_SVG.check;
        head.appendChild(name);
        head.appendChild(check);
        item.appendChild(head);
        const pathNode = document.createElement('span');
        pathNode.className = 'welcome-session-dir-item-path';
        pathNode.textContent = entry.absolutePath || '';
        pathNode.title = entry.absolutePath || '';
        item.appendChild(pathNode);
        menu.appendChild(item);
    });
    if (typeof translateUiNode === 'function') translateUiNode(menu);
}

/** 欢迎页卡片每次重建都要重新接线（按元素去重，不会重复绑定）。 */
function bindWelcomeSessionDirectoryCard(card) {
    if (!card) return;
    const popup = card.querySelector('[data-welcome-session-directory-menu-wrap]');
    if (!popup || popup.dataset.popupBound === '1') return;
    bindSidebarPopup(popup);
    const trigger = popup.querySelector('[data-popup-trigger]');
    const menu = popup.querySelector('[data-welcome-session-directory-menu]');
    if (trigger) {
        // 展开前按当前会话列表重算条目（目录可能刚被新建 / 删除 / 改名）。
        trigger.addEventListener('click', function () {
            renderWelcomeSessionDirectoryMenu(menu);
        });
    }
}

(function bindWelcomeSessionDirectoryActionsOnce() {
    if (typeof window === 'undefined' || window.__myAgentWelcomeSessionDirectoryBound) return;
    window.__myAgentWelcomeSessionDirectoryBound = true;

    // 「选择」下拉里挑一个已创建的工作目录。
    document.addEventListener('click', async function (event) {
        const item = event.target && event.target.closest
            ? event.target.closest('[data-welcome-session-workdir]')
            : null;
        if (!item || currentSessionId) return;
        event.preventDefault();
        event.stopPropagation();
        const popup = item.closest('.sidebar-popup');
        if (popup) setSidebarPopupOpen(popup, false);
        const workDir = String(item.getAttribute('data-welcome-session-workdir') || '').trim();
        try {
            await applyNewSessionWorkDir(workDir);
        } catch (error) {
            console.error('切换会话工作目录失败:', error);
        }
    });

    // 文件夹图标：系统「选择文件夹」对话框（原「选择 >」的行为）。
    document.addEventListener('click', async function (event) {
        const target = event.target && event.target.closest
            ? event.target.closest('[data-welcome-session-directory-browse]')
            : null;
        if (!target || target.disabled || currentSessionId) return;
        event.preventDefault();
        event.stopPropagation();
        target.disabled = true;
        let selectedWorkDir = '';
        try {
            const picked = await pickNewSessionWorkDir();
            const workDir = String(picked || '').trim();
            if (!workDir || currentSessionId) return;
            selectedWorkDir = workDir;
            // Update the existing draft in place. Keep any text already typed in
            // the composer; only its hidden server draft is recreated for this path.
            await applyNewSessionWorkDir(workDir);
        } catch (error) {
            console.error('选择会话目录失败:', error);
        } finally {
            target.disabled = false;
            if (typeof syncWelcomeSessionDirectory === 'function') {
                syncWelcomeSessionDirectory(null, selectedWorkDir || undefined);
            }
        }
    });
})();

/** 记下目标目录；草稿态下按新目录预取隐藏草稿，保持创建请求的版本隔离。 */
function applyNewSessionWorkDir(workDir) {
    const next = String(workDir || '').trim();
    rememberNewSessionWorkDir(next);
    if (next === newSessionWorkDir) return Promise.resolve(null);
    newSessionWorkDir = next;
    newSessionWorkDirRevision += 1;
    const targetRevision = newSessionWorkDirRevision;
    if (typeof syncWelcomeSessionDirectory === 'function') syncWelcomeSessionDirectory(null, next);
    clearPendingNewSession();
    const inFlight = prefetchNewSessionPromise
        ? Promise.resolve(prefetchNewSessionPromise).catch(function () { return null; })
        : Promise.resolve(null);
    return inFlight.then(function () {
        // The old request may have finished after clearPendingNewSession() and
        // published a draft for its previous directory. ensurePrefetchedNewSession()
        // checks the captured target before reusing or creating a draft.
        if (currentSessionId) return null;
        return ensurePrefetchedNewSession();
    }).then(function (pending) {
        if (targetRevision === newSessionWorkDirRevision
                && next === newSessionWorkDirTarget()
                && typeof syncWelcomeSessionDirectory === 'function') {
            syncWelcomeSessionDirectory(null, next);
        }
        return pending;
    });
}

/** 「在新工作目录新建会话」：选目录 → 记下 → 进入新会话草稿态。 */
async function startNewSessionInFolder() {
    const picked = await pickNewSessionWorkDir();
    const dir = String(picked || '').trim();
    if (!dir) return null;
    return startNewSessionInDir(dir);
}

/** 在指定工作目录（空=服务端默认目录）里新建会话；各入口共用这一条链路。 */
async function startNewSessionInDir(dir) {
    const next = String(dir || '').trim();
    await applyNewSessionWorkDir(next);
    return createNewSession(next);
}

/** 当前会话（= 当前分组）的工作目录；没有会话（草稿态）时返回空串。 */
function activeSessionWorkDir() {
    const active = currentSessionId ? sessionStore.get(currentSessionId) : null;
    return active ? String(active.effective_work_dir || active.subagent_work_dir || active.git_worktree_path || active.work_dir || '').trim() : '';
}

/** 主按钮与菜单「当前工作目录」：在当前会话的目录里新建（DSH 的当前工作区语义）。 */
async function startNewSessionInCurrentDir() {
    // Return to the unfinished draft, including its selected folder, after
    // visiting a real session. Explicit folder/default menu choices still win.
    if (!currentSessionId || pendingNewSession || prefetchNewSessionPromise
            || readStoredPendingNewSession() || readStoredNewSessionWorkDir() !== null) {
        return createNewSession();
    }
    return startNewSessionInDir(activeSessionWorkDir());
}

/** 菜单「在默认工作目录新建对话」：回到服务端全局默认目录，创建逻辑与主按钮一致。 */
async function startNewSessionInDefaultDir() {
    return startNewSessionInDir('');
}

// 刷新后重新进入草稿态时，草稿自身的工作目录来自服务端；把待用目录恢复成它，
// 避免下一次 ensurePrefetchedNewSession 把仍然有效的草稿当成「目录不符」丢弃。
(function restorePendingNewSessionWorkDirOnce() {
    const selected = readStoredNewSessionWorkDir();
    if (selected !== null) {
        newSessionWorkDir = selected;
        return;
    }
    const stored = readStoredPendingNewSession();
    if (stored && typeof stored.work_dir === 'string' && stored.work_dir) {
        newSessionWorkDir = stored.work_dir;
    }
})();

/** 「新会话」右侧 ▾：当前目录 / 默认目录 / 新目录三条入口（开关与键盘走通用弹出层）。 */
(function bindNewSessionMenuOnce() {
    const menu = document.getElementById('new-session-menu');
    const popup = document.getElementById('new-session-options');
    if (!menu || !popup || window.__myAgentNewSessionMenuBound) return;
    window.__myAgentNewSessionMenuBound = true;
    bindSidebarPopup(popup);
    menu.querySelectorAll('[data-new-session-scope]').forEach(function (item) {
        item.addEventListener('click', function (e) {
            e.preventDefault();
            e.stopPropagation();
            setSidebarPopupOpen(popup, false);
            const scope = String(item.getAttribute('data-new-session-scope') || '');
            let task;
            if (scope === 'new') task = startNewSessionInFolder();
            else if (scope === 'default') task = startNewSessionInDefaultDir();
            else task = startNewSessionInDir(activeSessionWorkDir() || newSessionWorkDirTarget());
            Promise.resolve(task).catch(function (error) {
                console.error('新建会话失败:', error);
            });
        });
    });
})();

/* ── 工作目录分组头的 hover 动作：在该目录新建会话 / 目录更多操作 ────────── */

/** 复制工作目录绝对路径到剪贴板（失败时回退到临时 textarea）。 */
function copyWorkDirPath(path) {
    var text = String(path || '');
    if (!text) return;
    var done = function () {
        if (typeof showCopyFeedback === 'function') showCopyFeedback();
    };
    var fallback = function () {
        try {
            var ta = document.createElement('textarea');
            ta.value = text;
            ta.setAttribute('readonly', '1');
            ta.style.position = 'fixed';
            ta.style.left = '-9999px';
            document.body.appendChild(ta);
            ta.select();
            document.execCommand('copy');
            ta.remove();
            done();
        } catch (e) {
            console.error('复制工作目录路径失败:', e);
        }
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done).catch(fallback);
    } else {
        fallback();
    }
}

/** 打开分组目录时不借用当前会话的相对路径上下文。 */
function revealWorkDirInExplorer(path) {
    var rel = String(path || '');
    if (!rel) return;
    openWorkspaceLocalPath(rel, true, { context: {} })
        .then(function (data) {
            if (typeof showOpenFileFeedback !== 'function') return;
            if (data && data.ok) showOpenFileFeedback('已请求打开');
            else showOpenFileFeedback((data && data.error) ? ('无法打开：' + data.error) : '无法打开文件');
        })
        .catch(function () {
            if (typeof showOpenFileFeedback === 'function') showOpenFileFeedback('无法连接服务');
        });
}

/** 工作目录重命名：只改侧栏显示名（localStorage 记忆，空名恢复为目录名），不动磁盘。 */
async function renameWorkDirGroup(group, workDirPath) {
    var current = String((group && group.title) || '');
    var requested = await openUiModal({
        title: '重命名工作目录',
        subtitle: '只改侧栏显示的名称（留空恢复为目录名），不影响磁盘目录',
        message: String(workDirPath || '') ? ('目录：' + String(workDirPath)) : '',
        inputLabel: '显示名称',
        inputValue: current,
        inputMaxLength: 60,
        inputRequired: false,
        confirmText: '保存名称',
        cancelText: '取消',
    });
    if (typeof requested !== 'string') return;
    var next = requested.trim().slice(0, 60);
    if (typeof setWorkDirCustomLabel === 'function') setWorkDirCustomLabel(group.key, next);
    renderSessionListIfChanged(true);
}

/** 工作目录分组的拖拽排序（Pointer 事件；移动超过阈值才算拖拽，原地点击仍是折叠/展开）。
 *  顺序写入 localStorage（getWorkDirOrder/setWorkDirOrder），下次渲染按新顺序排布。 */
function bindSessionGroupDrag(wrap, headRow, group) {
    if (!wrap || !headRow || !group || !group.isWorkDirGroup) return;
    if (headRow.dataset.groupDragBound === '1') return;
    headRow.dataset.groupDragBound = '1';
    var drag = null;
    var suppressClickUntil = 0;
    var DRAG_THRESHOLD_PX = 5;

    // 拖拽结束后抑制紧随其后的 click（否则会顺带触发折叠开关）。
    headRow.addEventListener('click', function (e) {
        if (Date.now() < suppressClickUntil) {
            e.preventDefault();
            e.stopPropagation();
        }
    }, true);

    headRow.addEventListener('pointerdown', function (e) {
        if (e.button !== 0) return;
        var t = e.target;
        if (t && t.closest && t.closest('.session-group-actions')) return;   // 动作区自己处理
        drag = { pointerId: e.pointerId, startY: e.clientY, started: false, target: null, half: null };
    });

    function clearDropIndicators() {
        document.querySelectorAll('.session-group.is-drop-before, .session-group.is-drop-after')
            .forEach(function (el) { el.classList.remove('is-drop-before', 'is-drop-after'); });
    }

    function updateDropIndicator(clientY) {
        clearDropIndicators();
        drag.target = null;
        drag.half = null;
        var groups = document.querySelectorAll('.session-group');
        for (var i = 0; i < groups.length; i += 1) {
            var el = groups[i];
            if (el === wrap) continue;
            var r = el.getBoundingClientRect();
            if (clientY < r.top || clientY > r.bottom) continue;
            var half = clientY < (r.top + r.bottom) / 2 ? 'before' : 'after';
            drag.target = el;
            drag.half = half;
            el.classList.add(half === 'before' ? 'is-drop-before' : 'is-drop-after');
            return;
        }
    }

    headRow.addEventListener('pointermove', function (e) {
        if (!drag || e.pointerId !== drag.pointerId) return;
        if (!drag.started) {
            if (Math.abs(e.clientY - drag.startY) < DRAG_THRESHOLD_PX) return;
            drag.started = true;
            wrap.classList.add('is-dragging');
            document.body.classList.add('session-group-drag-active');
            try { headRow.setPointerCapture(drag.pointerId); } catch (err) { /* ignore */ }
        }
        e.preventDefault();
        updateDropIndicator(e.clientY);
    });

    function finishDrag(e) {
        if (!drag || e.pointerId !== drag.pointerId) return;
        var started = drag.started;
        var target = drag.target;
        var half = drag.half;
        drag = null;
        wrap.classList.remove('is-dragging');
        document.body.classList.remove('session-group-drag-active');
        clearDropIndicators();
        if (!started) return;
        suppressClickUntil = Date.now() + 400;
        if (!target) return;
        // 以 DOM 顺序为基准重排（搜索态下只含可见组；未渲染的组按原相对顺序保留在后面）。
        var domKeys = [];
        document.querySelectorAll('.session-group').forEach(function (el) {
            var key = el.dataset.groupKey;
            if (key && key.indexOf('workdir:') === 0) {
                domKeys.push(key);
            }
        });
        var fromKey = wrap.dataset.groupKey;
        var targetKey = target.dataset.groupKey;
        var prevOrder = (typeof getWorkDirOrder === 'function') ? getWorkDirOrder() : [];
        prevOrder.forEach(function (key) {
            if (domKeys.indexOf(key) < 0) domKeys.push(key);
        });
        var fromIdx = domKeys.indexOf(fromKey);
        if (fromIdx < 0) return;
        domKeys.splice(fromIdx, 1);
        var at = domKeys.indexOf(targetKey);
        if (at < 0) return;
        domKeys.splice(half === 'before' ? at : at + 1, 0, fromKey);
        if (typeof setWorkDirOrder === 'function') setWorkDirOrder(domKeys);
        renderSessionListIfChanged(false);
    }
    headRow.addEventListener('pointerup', finishDrag);
    headRow.addEventListener('pointercancel', function (e) {
        if (!drag || e.pointerId !== drag.pointerId) return;
        drag = null;
        wrap.classList.remove('is-dragging');
        document.body.classList.remove('session-group-drag-active');
        clearDropIndicators();
    });
}

/** 所有分组提供会话管理；工作目录额外提供新建与路径操作。 */
function buildSessionGroupActions(group, workDirPath) {
    const actions = document.createElement('div');
    actions.className = 'session-group-actions';
    // 标题可能是自定义名（默认组也可改名），动作文案统一用当前显示名。
    const name = String((group && group.title) || '');
    const newLabel = '在“' + name + '”中新建会话';
    const moreLabel = '“' + name + '”的更多操作';

    const newBtn = document.createElement('button');
    newBtn.type = 'button';
    newBtn.className = 'session-row-icon session-group-icon';
    newBtn.setAttribute('aria-label', newLabel);
    newBtn.setAttribute('data-ui-tip', newLabel);
    newBtn.innerHTML = SIDEBAR_ICON_SVG.plus;
    bindUiHoverTip(newBtn);
    newBtn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        Promise.resolve(startNewSessionInDir(workDirPath)).catch(function (err) {
            console.error('在该工作目录中新建会话失败:', err);
        });
    });

    const popup = document.createElement('div');
    popup.className = 'sidebar-popup session-group-popup';
    popup.setAttribute('data-sidebar-popup', '1');
    popup.innerHTML = '<button type="button" class="session-row-icon session-group-icon" data-popup-trigger'
        + ' aria-haspopup="menu" aria-expanded="false"'
        + ' aria-label="' + escapeHtml(moreLabel) + '" data-ui-tip="' + escapeHtml(moreLabel) + '">'
        + SIDEBAR_ICON_SVG.dots + '</button>'
        + '<div class="sidebar-popup-menu session-group-menu" role="menu" aria-label="'
        + escapeHtml(moreLabel) + '">'
        + '<button type="button" role="menuitem" data-group-action="manage">会话管理</button>'
        + (group.isWorkDirGroup ? '<div class="sidebar-popup-separator" role="separator"></div>'
            + '<button type="button" role="menuitem" data-group-action="rename">重命名</button>'
            + (workDirPath ? '<button type="button" role="menuitem" data-group-action="copy">复制路径</button>'
                + '<button type="button" role="menuitem" data-group-action="reveal">在资源管理器打开</button>' : '') : '')
        + '</div>';
    bindSidebarPopup(popup);
    popup.addEventListener('click', function (e) {
        const item = (e.target && e.target.closest) ? e.target.closest('[data-group-action]') : null;
        if (!item) return;
        e.preventDefault();
        e.stopPropagation();
        setSidebarPopupOpen(popup, false);
        const action = item.getAttribute('data-group-action');
        if (action === 'manage') openSessionGroupManager(group, popup.querySelector('[data-popup-trigger]'));
        else if (action === 'copy') copyWorkDirPath(workDirPath);
        else if (action === 'reveal') revealWorkDirInExplorer(workDirPath);
        else if (action === 'rename') renameWorkDirGroup(group, workDirPath);
    });

    if (group.isWorkDirGroup && workDirPath) actions.appendChild(newBtn);
    actions.appendChild(popup);
    return actions;
}

/* ── 侧栏静态头：会话 / 工作区 + 搜索 + 视图选项 + 在新文件夹中新建 ──────── */

function buildSessionViewMenuMarkup() {
    function row(attr, value, text) {
        return '<button type="button" role="menuitemradio" aria-checked="false" '
            + attr + '="' + value + '">'
            + '<span class="session-view-menu-text">' + text + '</span>'
            + '<span class="session-view-menu-check" aria-hidden="true">' + SIDEBAR_ICON_SVG.check + '</span>'
            + '</button>';
    }
    return '<button type="button" role="menuitem" data-session-advanced-search>高级搜索</button>'
        + '<div class="sidebar-popup-separator" role="separator"></div>'
        + '<div class="sidebar-popup-label" role="presentation">分组方式</div>'
        + row('data-session-group-by', 'time', '按时间')
        + row('data-session-group-by', 'workdir', '按工作目录')
        + '<div class="sidebar-popup-separator" role="separator"></div>'
        + '<div class="sidebar-popup-label" role="presentation">列表模式</div>'
        + row('data-session-list-mode-option', 'compact', '紧凑')
        + row('data-session-list-mode-option', 'detailed', '详细')
        + '<div class="sidebar-popup-separator" role="separator"></div>'
        + '<div class="sidebar-popup-label" role="presentation">筛选会话</div>'
        + row('data-session-archive-filter', 'hide', '隐藏已归档')
        + row('data-session-archive-filter', 'show', '全部')
        + row('data-session-archive-filter', 'only', '仅已归档');
}

/** 让视图选项菜单的对勾与当前状态（分组方式 / 列表模式 / 归档筛选）一致。 */
function syncSessionViewMenu() {
    const menu = document.getElementById('session-view-menu');
    if (!menu) return;
    const groupBy = (typeof getSessionGroupBy === 'function') ? getSessionGroupBy() : 'time';
    const listMode = (typeof getStoredSessionListMode === 'function') ? getStoredSessionListMode() : 'detailed';
    const archiveFilter = (typeof getSessionArchiveFilter === 'function') ? getSessionArchiveFilter() : 'show';
    const mark = function (selector, attr, value) {
        menu.querySelectorAll(selector).forEach(function (btn) {
            const on = String(btn.getAttribute(attr)) === String(value);
            btn.classList.toggle('is-active', on);
            if (btn.getAttribute('role') === 'menuitemradio') {
                btn.setAttribute('aria-checked', on ? 'true' : 'false');
            }
        });
    };
    mark('[data-session-group-by]', 'data-session-group-by', groupBy);
    mark('[data-session-list-mode-option]', 'data-session-list-mode-option', listMode);
    mark('[data-session-archive-filter]', 'data-session-archive-filter', archiveFilter);
}

/** 切换归档筛选（show=显示归档区段，历史行为；hide=不渲染；only=只看归档）。 */
function applySessionArchiveFilter(filter) {
    const next = (typeof setSessionArchiveFilter === 'function') ? setSessionArchiveFilter(filter) : filter;
    syncSessionViewMenu();
    // 工作目录模式由 maybeLoadArchivedForWorkDirGroups 统一补归档数据，
    // 否则「仅已归档」会同时发两次首屏请求（epoch 会让前一次白跑）。
    const workDirMergeMode = (typeof getSessionGroupBy === 'function') && getSessionGroupBy() === 'workdir';
    if (next === 'only' && !sessionStore.archivedLoaded && !workDirMergeMode) {
        void loadArchivedSessions({ background: true, forceRender: true });
    }
    // 工作目录模式选「全部」时，归档会话要回到分组里：没有加载过就先取第一页。
    if (typeof maybeLoadArchivedForWorkDirGroups === 'function') maybeLoadArchivedForWorkDirGroups();
    if (typeof renderSessionListIfChanged === 'function') renderSessionListIfChanged(true);
}

function setSessionSearchExpanded(expanded, opts) {
    const head = document.getElementById('session-list-head');
    const box = document.getElementById('session-search-box');
    const btn = document.getElementById('session-search-btn');
    const input = document.getElementById('session-search-input');
    if (!head || !box || !btn) return;
    const next = !!expanded;
    head.classList.toggle('is-searching', next);
    box.hidden = !next;
    btn.setAttribute('aria-expanded', next ? 'true' : 'false');
    if (next && typeof hideUiHoverTipsNow === 'function') hideUiHoverTipsNow();
    if (next) {
        if (input) {
            input.focus();
            if (opts && opts.selectInput) input.select();
        }
    } else if (input) {
        input.value = '';
        if (getSessionListSearchQuery()) applySessionListSearch('');
    }
}

function applySessionListSearch(value) {
    setSessionListSearchQuery(value);
    if (typeof renderSessionListIfChanged === 'function') renderSessionListIfChanged(true);
}

/** 收起/展开当前一级目录区段（会话 / 收藏夹 / 归档目录）。 */
function toggleSessionListHeadCollapse() {
    const activeKey = (typeof activeSessionDirectoryKey === 'string' && activeSessionDirectoryKey)
        ? activeSessionDirectoryKey
        : 'normal';
    if (activeKey !== 'normal') {
        // 静态头现在代表当前一级目录（会话 / 收藏夹 / 归档目录）：点击它折叠/展开当前目录。
        const activeSection = sessionsList
            ? sessionsList.querySelector('.session-section[data-section="' + activeKey + '"]')
            : null;
        const activeToggle = activeSection ? activeSection.querySelector('.session-section-toggle') : null;
        if (activeToggle) {
            activeToggle.click();
            // 折叠可能引起滚动高度收缩和 scrollTop 回弹，等布局稳定后再同步静态头。
            if (typeof scheduleSessionDirectorySpy === 'function') scheduleSessionDirectorySpy();
            return;
        }
    }
    const next = !sessionSectionExpanded('normal');
    persistSessionSectionExpanded('normal', next);
    const sec = sessionsList ? sessionsList.querySelector('.session-section[data-section="normal"]') : null;
    if (sec) sec.classList.toggle('is-collapsed', !next);
    syncSessionListHead(null, {});
}

/** 当前滚动到列表顶部的一级目录（normal / favorites / archived）。 */
var activeSessionDirectoryKey = 'normal';
var sessionDirectorySpyQueued = false;

function localizeSidebarDirectoryText(source) {
    var text = String(source == null ? '' : source);
    if (typeof uiLanguage !== 'undefined' && uiLanguage === 'en' && typeof translateUiString === 'function') {
        return translateUiString(text);
    }
    return text;
}

function setSidebarHeadLabelText(el, source) {
    if (!el) return;
    if (typeof setUiRuntimeText === 'function') {
        setUiRuntimeText(el, source);
    } else {
        el.textContent = localizeSidebarDirectoryText(source);
    }
}

function setSidebarHeadAttr(el, attr, source) {
    if (!el) return;
    el.setAttribute(attr, localizeSidebarDirectoryText(source));
}

function sessionDirectoryInfo(key) {
    if (key === 'normal') {
        const sections = typeof selectSessionSections === 'function' ? selectSessionSections() : { normal: [] };
        const workDirGrouping = (typeof getSessionGroupBy === 'function') && getSessionGroupBy() === 'workdir';
        return {
            title: workDirGrouping ? '工作区' : '会话',
            count: String(sections.normalCount != null ? sections.normalCount : (sections.normal || []).length),
            collapsed: !sessionSectionExpanded('normal'),
        };
    }
    if (!sessionsList) return null;
    const sec = sessionsList.querySelector('.session-section[data-section="' + key + '"]');
    if (!sec) return null;
    const toggle = sec.querySelector('.session-section-toggle');
    const count = toggle ? toggle.querySelector('.session-section-count') : null;
    // 静态头右侧还有计数、箭头与四个动作图标，宽度有限；收藏夹 / 归档目录用两字短名，
    // 完整名称仍保留在分区标题与 aria-label 里。
    const title = key === 'archived' ? '归档' : '收藏';
    return {
        title: title,
        fullTitle: key === 'archived' ? '归档目录' : '收藏夹',
        count: count ? String(count.textContent || '') : '',
        collapsed: sec.classList.contains('is-collapsed'),
    };
}

/** 侧栏静态头作为唯一固定的一级目录标题：滚到收藏夹 / 归档目录时切换标题，
    同时把原分区标题隐掉，避免它被列表顶部裁成半截或与静态头叠在一起。 */
function updateSessionDirectorySpy() {
    if (!sessionsList) return;
    const listTop = sessionsList.getBoundingClientRect().top;
    const threshold = listTop + 4;
    const hasNormalSection = !!sessionsList.querySelector('.session-section[data-section="normal"]');
    const scrolled = sessionsList.scrollTop > 2;
    let active = 'normal';
    let mergedFirst = false;
    ['favorites', 'archived'].forEach(function (key) {
        const sec = sessionsList.querySelector('.session-section[data-section="' + key + '"]');
        if (!sec) return;
        const toggle = sec.querySelector('.session-section-toggle');
        if (!toggle) return;
        // 常规会话区未渲染（如仅看归档、搜索只命中收藏夹）时，首个可见一级分区直接由
        // 顶部静态头接管并完全收起原分区头，避免顶部留出一整行透明占位空洞。
        if (!hasNormalSection && !mergedFirst) {
            mergedFirst = true;
            toggle.classList.add('is-head-merged');
            toggle.classList.remove('is-scrolled-under');
            active = key;
            return;
        }
        toggle.classList.remove('is-head-merged');
        const under = scrolled && toggle.getBoundingClientRect().top <= threshold;
        toggle.classList.toggle('is-scrolled-under', under);
        if (under) active = key;
    });
    activeSessionDirectoryKey = active;
    const head = document.getElementById('session-list-head');
    const labelEl = document.getElementById('session-head-label');
    const countEl = document.getElementById('session-head-count');
    const toggle = document.getElementById('session-head-toggle');
    if (active === 'normal') {
        // 常规列表的标题/计数由 syncSessionListHead 维护；滚动时只恢复缓存值，
        // 避免每帧重算 selectSessionSections（138 个会话时会拖慢滚动）。
        if (head) {
            if (labelEl && head.dataset.normalLabel) setSidebarHeadLabelText(labelEl, head.dataset.normalLabel);
            if (countEl && head.dataset.normalCount) countEl.textContent = head.dataset.normalCount;
        }
        const expanded = sessionSectionExpanded('normal');
        if (toggle) {
            toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
            toggle.classList.toggle('is-collapsed', !expanded);
            setSidebarHeadAttr(toggle, 'aria-label', '会话列表');
            setSidebarHeadAttr(toggle, 'data-ui-tip', '折叠或展开列表');
        }
        return;
    }
    const info = sessionDirectoryInfo(active);
    if (!info) return;
    if (labelEl) setSidebarHeadLabelText(labelEl, info.title);
    if (countEl) countEl.textContent = info.count;
    if (toggle) {
        toggle.setAttribute('aria-expanded', info.collapsed ? 'false' : 'true');
        toggle.classList.toggle('is-collapsed', info.collapsed);
        const fullTitle = info.fullTitle || info.title;
        setSidebarHeadAttr(toggle, 'aria-label', fullTitle + '列表');
        setSidebarHeadAttr(toggle, 'data-ui-tip', (info.collapsed ? '展开' : '折叠') + fullTitle);
    }
}

function scheduleSessionDirectorySpy() {
    if (sessionDirectorySpyQueued) return;
    sessionDirectorySpyQueued = true;
    const run = function () {
        sessionDirectorySpyQueued = false;
        updateSessionDirectorySpy();
    };
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(run);
    else setTimeout(run, 0);
}

(function bindSessionDirectorySpyOnce() {
    if (!sessionsList || window.__myAgentSessionDirectorySpy) return;
    window.__myAgentSessionDirectorySpy = true;
    sessionsList.addEventListener('scroll', scheduleSessionDirectorySpy, { passive: true });
    window.addEventListener('resize', scheduleSessionDirectorySpy, { passive: true });
    document.addEventListener('myagent:language-change', updateSessionDirectorySpy);
})();

/** 每次列表重绘后同步静态头：标题（会话 / 工作区）、计数、折叠态、视图选项对勾。 */
function syncSessionListHead(sections, opts) {
    const head = document.getElementById('session-list-head');
    if (!head) return;
    const options = opts || {};
    const labelEl = document.getElementById('session-head-label');
    const workDirGrouping = (typeof getSessionGroupBy === 'function') && getSessionGroupBy() === 'workdir';
    const normalLabel = workDirGrouping ? '工作区' : '会话';
    if (labelEl) setSidebarHeadLabelText(labelEl, normalLabel);
    const countEl = document.getElementById('session-head-count');
    if (countEl && sections) {
        countEl.textContent = String(sections.normalCount != null
            ? sections.normalCount
            : (sections.normal || []).length);
    }
    head.dataset.normalLabel = normalLabel;
    if (countEl && sections && countEl.textContent) head.dataset.normalCount = countEl.textContent;
    if (options.searching !== undefined) {
        const head2 = document.getElementById('session-list-head');
        if (head2) head2.classList.toggle('is-filtering', !!options.searching);
    }
    const expanded = sessionSectionExpanded('normal');
    const toggle = document.getElementById('session-head-toggle');
    if (toggle) {
        toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
        toggle.classList.toggle('is-collapsed', !expanded);
    }
    const sec = sessionsList ? sessionsList.querySelector('.session-section[data-section="normal"]') : null;
    if (sec) sec.classList.toggle('is-collapsed', !expanded);
    syncSessionViewMenu();
    updateSessionDirectorySpy();
}

/* 索引重建完成后直接重载；新页面会读取权威列表，无需在旧页面重复构建。 */
var sessionRefreshInFlight = false;

/**
 * 侧栏刷新：按会话目录重建内存索引和 sessions.json，再重载页面读取列表。
 * 桌面端也通过此入口完成整页刷新；重建失败时保留当前页面并允许重试。
 */
async function refreshSessionListAndPage(btn) {
    if (sessionRefreshInFlight) return;
    sessionRefreshInFlight = true;
    if (btn) {
        btn.disabled = true;
        btn.classList.add('is-busy');
        btn.setAttribute('aria-busy', 'true');
    }
    try {
        var repair = await fetchWithTimeout('/sessions/index/repair', {
            method: 'POST',
            credentials: 'same-origin',
        }, 120000, async function (response) {
            return { response: response, data: await response.json().catch(function () { return {}; }) };
        });
        var response = repair.response;
        var result = repair.data;
        if (!response.ok || result.ok !== true) {
            throw new Error(result.error || '重建会话索引失败（HTTP ' + response.status + '）');
        }
        window.location.reload();
    } catch (err) {
        console.error('重建会话索引失败:', err);
        showUiAlert({
            title: '刷新失败',
            message: err && err.name === 'AbortError' ? '重建会话索引超时，请稍后重试。'
                : String((err && err.message) || err || '无法重建会话索引'),
            variant: 'error',
        });
    } finally {
        sessionRefreshInFlight = false;
        if (btn) {
            btn.disabled = false;
            btn.classList.remove('is-busy');
            btn.removeAttribute('aria-busy');
        }
    }
}

/* ── 导入会话（列表头「文件夹+」按钮）───────────────────────────────────────
   还原「导出会话」产生的 zip（会话目录名 = 原会话 id，内含 events.jsonl 等），
   四条途径：压缩包（浏览）/ 文件夹（浏览）/ 手输或粘贴路径 / 直接拖进面板或按钮。
   落点：POST /api/sessions/import（本机路径）· /api/sessions/import-upload（浏览器拖入）。
   后端沿用原会话 id；仅当 id 已被占用时换新 id 并改写会话自有引用（标记为副本）。 */
var SESSION_IMPORT_ARCHIVE_EXT = /\.(zip|tar|tar\.gz|tgz|tar\.bz2|tbz2|tar\.xz|txz)$/i;
var SESSION_IMPORT_MAX_FILES = 5000;
var SESSION_IMPORT_MAX_BYTES = 200 * 1024 * 1024;

function buildSessionImportMarkup() {
    return ''
        + '<div class="session-import-head">'
        +   '<span class="session-import-title">导入会话</span>'
        +   '<span class="session-import-hint">还原「导出会话」下载的 zip，或整个会话文件夹</span>'
        + '</div>'
        + '<div class="session-import-kinds" role="tablist" aria-label="导入来源">'
        +   '<button type="button" class="session-import-kind is-active" role="tab" aria-selected="true" data-import-kind="zip">压缩包</button>'
        +   '<button type="button" class="session-import-kind" role="tab" aria-selected="false" data-import-kind="dir">文件夹</button>'
        + '</div>'
        + '<div class="session-import-path-row">'
        +   '<input class="session-import-input" type="text" data-import-path aria-label="会话路径" placeholder="D:\\downloads\\session-xxxx.zip" autocomplete="off" spellcheck="false" maxlength="4096">'
        +   '<button type="button" class="session-import-browse" data-import-browse>浏览…</button>'
        + '</div>'
        + '<div class="session-import-drop" data-import-drop>把会话 zip 或会话文件夹拖到这里（可多个）</div>'
        + '<p class="session-import-status" data-import-status role="status" aria-live="polite" hidden></p>'
        + '<div class="session-import-actions">'
        +   '<button type="button" class="session-import-submit" data-import-submit>导入</button>'
        + '</div>';
}

function sessionImportPlaceholder(kind) {
    return kind === 'dir' ? 'D:\\sessions\\<会话目录>' : 'D:\\downloads\\session-xxxx.zip';
}

/** 与设置中心 package_import.js 同一套取数方式：目录用 webkitGetAsEntry 递归，压缩包取单文件。
    批量：每个目录 / 每个压缩包各算一个包，零散文件合成一个包。 */
async function collectDroppedSessionPackages(dataTransfer) {
    var items = Array.prototype.slice.call((dataTransfer && dataTransfer.items) || []).filter(function (item) {
        return item.kind === 'file';
    });
    var entries = items.map(function (item) { return item.webkitGetAsEntry ? item.webkitGetAsEntry() : null; });
    var fallback = Array.prototype.slice.call((dataTransfer && dataTransfer.files) || []);
    var bytes = 0;
    function budget(size, count) {
        bytes += size;
        if (count > SESSION_IMPORT_MAX_FILES || bytes > SESSION_IMPORT_MAX_BYTES) {
            throw new Error('目录最多 5000 个文件，总大小不能超过 200 MB');
        }
    }
    function add(sink, file, path) {
        budget(file.size, sink.files.length + 1);
        sink.files.push({ file: file, path: path });
    }
    async function walk(entry, prefix, depth, sink) {
        if (depth > 40) throw new Error('目录层级过深');
        var path = prefix + entry.name;
        if (entry.isFile) {
            var file = await new Promise(function (resolve, reject) { entry.file(resolve, reject); });
            add(sink, file, path);
            return;
        }
        if (!entry.isDirectory) return;
        var reader = entry.createReader();
        for (;;) {
            var children = await new Promise(function (resolve, reject) { reader.readEntries(resolve, reject); });
            if (!children.length) return;
            for (var i = 0; i < children.length; i += 1) await walk(children[i], path + '/', depth + 1, sink);
        }
    }
    if (entries.length && entries.every(Boolean)) {
        var packages = [];
        var loose = { kind: 'dir', files: [] };
        for (var index = 0; index < entries.length; index += 1) {
            var entry = entries[index];
            if (entry.isDirectory) {
                var dirSink = { kind: 'dir', files: [] };
                await walk(entry, '', 0, dirSink);
                packages.push(dirSink);
            } else if (SESSION_IMPORT_ARCHIVE_EXT.test(entry.name)) {
                var zipSink = { kind: 'zip', files: [] };
                await walk(entry, '', 0, zipSink);
                packages.push(zipSink);
            } else {
                await walk(entry, '', 0, loose);
            }
        }
        if (loose.files.length) packages.push(loose);
        return packages;
    }
    var archives = fallback.filter(function (file) {
        return SESSION_IMPORT_ARCHIVE_EXT.test(file.webkitRelativePath || file.name);
    });
    var rest = fallback.filter(function (file) { return archives.indexOf(file) < 0; });
    var out = archives.map(function (file) {
        var sink = { kind: 'zip', files: [] };
        add(sink, file, file.name);
        return sink;
    });
    if (rest.length) {
        var restSink = { kind: 'dir', files: [] };
        rest.forEach(function (file) { add(restSink, file, file.webkitRelativePath || file.name); });
        out.push(restSink);
    }
    return out;
}

function mountSessionImportOnce() {
    var popup = document.getElementById('session-import');
    var menu = document.getElementById('session-import-menu');
    if (!popup || !menu || popup.dataset.importMounted === '1') return;
    popup.dataset.importMounted = '1';
    menu.innerHTML = buildSessionImportMarkup();
    bindSidebarPopup(popup);

    var kind = 'zip';
    var busy = false;
    var input = menu.querySelector('[data-import-path]');
    var statusLine = menu.querySelector('[data-import-status]');
    var submit = menu.querySelector('[data-import-submit]');
    var browse = menu.querySelector('[data-import-browse]');
    var drop = menu.querySelector('[data-import-drop]');

    function setStatus(text, isError) {
        if (!statusLine) return;
        statusLine.textContent = text || '';
        statusLine.hidden = !text;
        statusLine.classList.toggle('is-error', !!isError);
    }

    function setKind(next) {
        kind = next === 'dir' ? 'dir' : 'zip';
        Array.prototype.forEach.call(menu.querySelectorAll('[data-import-kind]'), function (button) {
            var active = button.getAttribute('data-import-kind') === kind;
            button.classList.toggle('is-active', active);
            button.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        if (input) input.placeholder = sessionImportPlaceholder(kind);
        setStatus('');
    }

    function setBusy(next) {
        busy = !!next;
        popup.setAttribute('aria-busy', busy ? 'true' : 'false');
        Array.prototype.forEach.call(menu.querySelectorAll('button, input'), function (control) {
            control.disabled = busy;
        });
    }

    /** 汇总一批导入结果：刷新列表、单个成功时切过去、一次弹窗说明成败。 */
    async function finishImportBatch(imported, failed) {
        var ok = Array.isArray(imported) ? imported : [];
        var bad = Array.isArray(failed) ? failed : [];
        if (!ok.length && bad.length) {
            var only = bad.length === 1 ? bad[0].error : '全部失败：' + bad.map(function (item) { return item.error; }).join('；');
            throw new Error(only);
        }
        setStatus('');
        setSidebarPopupOpen(popup, false);
        if (input) input.value = '';
        try {
            await loadSessions({ force: true });
            if (ok.length === 1 && ok[0].id) await switchSession(ok[0].id);
        } catch (err) {
            console.error('导入后刷新会话列表失败', err);
        }
        var lines = [];
        lines.push(ok.length === 1
            ? '会话「' + String(ok[0].name || '未命名') + '」已导入。'
            : '已导入 ' + ok.length + ' 个会话。');
        var remapped = ok.filter(function (item) { return item && item.remapped; }).length;
        if (remapped) lines.push(remapped + ' 个因原 id 被占用，已换新 id 作为副本导入。');
        var attachments = ok.reduce(function (sum, item) { return sum + ((item && item.attachments) || 0); }, 0);
        if (attachments) lines.push('已同时还原 ' + attachments + ' 张图片附件。');
        if (bad.length) {
            lines.push('失败 ' + bad.length + ' 个：' + bad.map(function (item) {
                return String(item.source || '') + '（' + String(item.error || '') + '）';
            }).join('；'));
        }
        showUiAlert({
            title: bad.length ? '部分导入完成' : '已导入会话',
            message: lines.join(''),
            variant: bad.length ? 'error' : 'info',
        });
    }

    async function importFromPath() {
        var raw = input ? String(input.value || '') : '';
        var sources = String(raw).split(/[\r\n;]+/).map(function (item) { return item.trim(); }).filter(Boolean);
        if (!sources.length) {
            setStatus(kind === 'dir' ? '请填写会话文件夹路径' : '请填写会话压缩包路径', true);
            if (input) input.focus();
            return;
        }
        if (sources.length > 1) setStatus('正在导入 ' + sources.length + ' 个会话…');
        var response = await fetch('/api/sessions/import', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sources: sources, kind: kind }),
        });
        var result = await response.json().catch(function () { return {}; });
        if (!response.ok || !result.ok) throw new Error(result.error || '导入失败');
        await finishImportBatch(result.imported, result.failed);
    }

    async function importFromDrop(dataTransfer) {
        var packages = await collectDroppedSessionPackages(dataTransfer);
        if (!packages.length) throw new Error('没有可导入的文件');
        var bad = null;
        for (var i = 0; i < packages.length; i += 1) {
            var pack = packages[i];
            if (pack.kind === 'zip' && (pack.files.length !== 1 || !SESSION_IMPORT_ARCHIVE_EXT.test(pack.files[0].path))) {
                bad = pack;
                break;
            }
        }
        if (bad) throw new Error('请拖入会话导出的 ZIP / TAR 压缩包，或整个会话文件夹');
        var imported = [];
        var failed = [];
        for (var index = 0; index < packages.length; index += 1) {
            var item = packages[index];
            setKind(item.kind);
            setStatus(packages.length > 1
                ? '正在导入会话…（' + (index + 1) + '/' + packages.length + '）'
                : '正在导入会话…');
            try {
                var form = new FormData();
                form.append('kind', item.kind);
                item.files.forEach(function (entry) { form.append('files', entry.file, entry.path); });
                var response = await fetch('/api/sessions/import-upload', {
                    method: 'POST',
                    credentials: 'same-origin',
                    body: form,
                });
                var result = await response.json().catch(function () { return {}; });
                if (!response.ok || !result.ok) throw new Error(result.error || '导入失败');
                imported.push(result.session);
            } catch (error) {
                failed.push({
                    source: (item.files[0] && item.files[0].path) || '',
                    error: String((error && error.message) || error || '导入失败'),
                });
            }
        }
        await finishImportBatch(imported, failed);
    }

    async function runImport(task) {
        if (busy) return;
        setBusy(true);
        setStatus('正在导入会话…');
        try {
            await task();
        } catch (error) {
            setStatus(String((error && error.message) || error || '导入失败'), true);
            showUiAlert({
                title: '导入失败',
                message: String((error && error.message) || error || '无法导入该会话'),
                variant: 'error',
            });
        } finally {
            setBusy(false);
        }
    }

    Array.prototype.forEach.call(menu.querySelectorAll('[data-import-kind]'), function (button) {
        button.addEventListener('click', function () {
            if (busy) return;
            setKind(button.getAttribute('data-import-kind'));
        });
    });
    if (submit) {
        submit.addEventListener('click', function () { runImport(importFromPath); });
    }
    if (input) {
        input.addEventListener('keydown', function (event) {
            if (event.key !== 'Enter') return;
            event.preventDefault();
            event.stopPropagation();
            runImport(importFromPath);
        });
    }
    if (browse) {
        browse.addEventListener('click', async function () {
            if (busy) return;
            var picker = typeof window !== 'undefined' ? window.MyAgentPathPicker : null;
            if (!picker || typeof picker.pickPath !== 'function') {
                setStatus('当前环境不支持系统文件选择框，请直接粘贴路径或拖入', true);
                return;
            }
            try {
                var chosen = await picker.pickPath(kind === 'dir' ? 'directory' : 'file', input ? input.value : '', true);
                if (Array.isArray(chosen) && !chosen.length) return;
                if (!chosen) return;
                if (input) {
                    // <input> 会吃掉换行：多选结果用「; 」拼接，导入时按 [\r\n;] 再拆开
                    input.value = Array.isArray(chosen) ? chosen.join('; ') : chosen;
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                }
                setStatus('');
            } catch (error) {
                setStatus(String((error && error.message) || error || '无法打开选择对话框'), true);
            }
        });
    }
    // 拖拽：整个弹出层（含收起状态的按钮）都收，面板内高亮提示。
    function hasDraggedFiles(event) {
        return !!(event.dataTransfer && Array.prototype.indexOf.call(event.dataTransfer.types || [], 'Files') >= 0);
    }
    popup.addEventListener('dragover', function (event) {
        if (!hasDraggedFiles(event)) return;
        event.preventDefault();
        event.stopPropagation();
        if (event.dataTransfer) event.dataTransfer.dropEffect = busy ? 'none' : 'copy';
        popup.classList.add('is-dragover');
    });
    popup.addEventListener('dragleave', function (event) {
        if (!popup.contains(event.relatedTarget)) popup.classList.remove('is-dragover');
    });
    popup.addEventListener('drop', function (event) {
        if (!hasDraggedFiles(event)) return;
        event.preventDefault();
        event.stopPropagation();
        popup.classList.remove('is-dragover');
        runImport(function () { return importFromDrop(event.dataTransfer); });
    });
    popup.addEventListener('keydown', function (event) {
        if (event.key !== 'Escape' || !popup.classList.contains('is-open')) return;
        event.preventDefault();
        event.stopPropagation();
        setSidebarPopupOpen(popup, false, { returnFocus: true });
    });
}

(function mountSessionListHeadOnce() {
    const head = document.getElementById('session-list-head');
    if (!head || head.dataset.headMounted === '1') return;
    head.dataset.headMounted = '1';

    const viewMenu = document.getElementById('session-view-menu');
    if (viewMenu) viewMenu.innerHTML = buildSessionViewMenuMarkup();
    const viewPopup = document.getElementById('session-view-options');
    if (viewPopup) {
        bindSidebarPopup(viewPopup);
        viewPopup.addEventListener('click', function (e) {
            const item = (e.target && e.target.closest) ? e.target.closest('[role="menuitemradio"], [data-session-advanced-search]') : null;
            if (!item) return;
            e.preventDefault();
            e.stopPropagation();
            setSidebarPopupOpen(viewPopup, false);
            if (item.hasAttribute('data-session-advanced-search')) {
                openAdvancedSessionSearch(getSessionListSearchQuery(), viewPopup.querySelector('[data-popup-trigger]'));
                return;
            }
            const groupBy = item.getAttribute('data-session-group-by');
            const listMode = item.getAttribute('data-session-list-mode-option');
            const archive = item.getAttribute('data-session-archive-filter');
            if (groupBy && typeof applySessionGroupBy === 'function') applySessionGroupBy(groupBy, true);
            else if (listMode && typeof applySessionListMode === 'function') applySessionListMode(listMode, true);
            else if (archive) applySessionArchiveFilter(archive);
            syncSessionViewMenu();
        });
    }
    mountSessionImportOnce();

    const toggle = document.getElementById('session-head-toggle');
    if (toggle) {
        toggle.addEventListener('click', function (e) {
            e.preventDefault();
            toggleSessionListHeadCollapse();
        });
    }

    const searchBox = document.getElementById('session-search-box');
    const searchInput = document.getElementById('session-search-input');
    if (typeof initSessionSearchControls === 'function') initSessionSearchControls(head);

    // 第三个按钮已由「在新文件夹中新建会话」改为「刷新会话列表和页面」（见 refreshSessionListAndPage）。
    const refreshBtn = document.getElementById('session-refresh-btn');
    if (refreshBtn) {
        bindUiHoverTip(refreshBtn);
        refreshBtn.addEventListener('click', function (e) {
            e.preventDefault();
            e.stopPropagation();
            refreshSessionListAndPage(refreshBtn);
        });
    }
    if (searchBox && searchInput) searchBox.hidden = true;
    syncSessionViewMenu();
    syncSessionListHead(null, {});
})();

async function materializeNewSession() {
    if (currentSessionId) return currentSessionId;
    if (materializeNewSessionQueue) return materializeNewSessionQueue;
    materializeNewSessionQueue = Promise.resolve()
        .then(function () { return materializeNewSessionInner(); })
        .finally(function () {
            materializeNewSessionQueue = null;
        });
    return materializeNewSessionQueue;
}

function collectNewSessionCreateOptions(targetWorkDir) {
    const createOptions = {};
    if (typeof newSessionModelProfileId === 'function') {
        const modelProfileId = newSessionModelProfileId();
        if (modelProfileId) createOptions.model_profile_id = modelProfileId;
    }
    if (typeof newSessionReasoningEffort === 'function') {
        const effort = newSessionReasoningEffort();
        if (effort) createOptions.reasoning_effort = effort;
    }
    if (typeof selectedNewSessionPermissionMode === 'function') {
        const permissionMode = selectedNewSessionPermissionMode();
        if (permissionMode) createOptions.permission_mode = permissionMode;
    }
    // 创建时指定初始工作目录（POST /sessions 的可选 work_dir）。
    const workDir = (typeof targetWorkDir === 'string')
        ? targetWorkDir.trim()
        : newSessionWorkDirTarget();
    if (workDir) createOptions.work_dir = workDir;
    return createOptions;
}

/** 当前待用的新会话工作目录；空串表示用服务端全局默认目录。 */
function newSessionWorkDirTarget() {
    return String(newSessionWorkDir || '').trim();
}

function rememberNewSessionWorkDir(workDir) {
    try { sessionStorage.setItem('myagent-new-session-work-dir', String(workDir || '').trim()); } catch (error) { /* unavailable */ }
}

function readStoredNewSessionWorkDir() {
    try { return sessionStorage.getItem('myagent-new-session-work-dir'); } catch (error) { return null; }
}

function readStoredPendingNewSession() {
    try {
        // Keep one pending server draft per tab. sessionStorage survives reloads
        // without letting two tabs send independent first turns to the same ID.
        let raw = sessionStorage.getItem(PENDING_NEW_SESSION_KEY);
        if (!raw) {
            // One-time handoff for drafts created by the earlier build, which
            // stored this pointer in localStorage shared by all tabs.
            raw = localStorage.getItem(PENDING_NEW_SESSION_KEY);
            if (raw) {
                sessionStorage.setItem(PENDING_NEW_SESSION_KEY, raw);
                localStorage.removeItem(PENDING_NEW_SESSION_KEY);
            }
        }
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object' && parsed.session_id) return parsed;
    } catch (error) { /* 旧格式或存储不可用：按未预取处理 */ }
    return null;
}

function writeStoredPendingNewSession(sessionId, data, workDir) {
    try {
        if (!sessionId) {
            sessionStorage.removeItem(PENDING_NEW_SESSION_KEY);
            return;
        }
        sessionStorage.setItem(PENDING_NEW_SESSION_KEY, JSON.stringify({
            session_id: String(sessionId),
            model_profile_id: (data && data.model_profile_id) || '',
            permission_mode: (data && data.permission_status && data.permission_status.mode) || '',
            // 记录草稿用的是哪个工作目录：刷新后重新进入草稿态时据此判断能否复用。
            work_dir: String(workDir || '').trim(),
        }));
    } catch (error) { /* 存储不可用时退化为页面内复用 */ }
}

function clearPendingNewSession() {
    pendingNewSession = null;
    writeStoredPendingNewSession('');
}

function sessionWorkDirMatchesTarget(session, targetWorkDir) {
    const actual = String(session && session.work_dir || '').trim();
    const defaultWorkDir = (typeof window !== 'undefined') ? window.__WORK_DIR__ : '';
    const expected = String(targetWorkDir || defaultWorkDir || '').trim();
    if (!actual || !expected) return false;
    function normalize(path) {
        const windowsPath = /^[a-z]:[\\/]/i.test(path) || path.indexOf('\\') >= 0;
        const normalized = path.replace(/\\/g, '/').replace(/\/+$/, '');
        return windowsPath ? normalized.toLowerCase() : normalized;
    }
    return normalize(actual) === normalize(expected);
}

/**
 * 后台预取：创建隐藏草稿会话（服务端 metadata.draft，首条 user 事件落盘后才进入列表）。
 * 页面内多次点击“新会话”复用同一份；刷新后重新进入草稿态时按记录的会话 ID 复用。
 */
function ensurePrefetchedNewSession() {
    if (currentSessionId) return Promise.resolve(null);
    const targetWorkDir = newSessionWorkDirTarget();
    if (pendingNewSession) {
        if (String(pendingNewSession.workDir || '') === targetWorkDir) {
            return Promise.resolve(pendingNewSession);
        }
        clearPendingNewSession();
    }
    if (prefetchNewSessionPromise) {
        if (String(prefetchNewSessionWorkDir || '') === targetWorkDir) {
            return prefetchNewSessionPromise;
        }
        return Promise.resolve(prefetchNewSessionPromise).catch(function () { return null; }).then(function () {
            if (currentSessionId) return null;
            return ensurePrefetchedNewSession();
        });
    }
    const targetRevision = newSessionWorkDirRevision;
    const promise = Promise.resolve()
        .then(function () { return prefetchNewSessionInner(targetWorkDir, targetRevision); })
        .catch(function (error) {
            console.warn('新会话后台预取失败，发送时回退为即时创建:', error);
            clearPendingNewSession();
            return null;
        })
        .finally(function () {
            if (prefetchNewSessionPromise === promise) {
                prefetchNewSessionPromise = null;
                prefetchNewSessionWorkDir = null;
            }
        });
    prefetchNewSessionWorkDir = targetWorkDir;
    prefetchNewSessionPromise = promise;
    return promise;
}

async function prefetchNewSessionInner(targetWorkDir, targetRevision) {
    const prefetchStartedAt = performance.now();
    const requestIsCurrent = function () {
        return targetRevision === newSessionWorkDirRevision
            && targetWorkDir === newSessionWorkDirTarget();
    };
    let stored = readStoredPendingNewSession();
    // 用户刚换了目标工作目录：丢弃旧目标的预取引用，避免复用过期的创建请求。
    if (stored && String(stored.work_dir || '') !== targetWorkDir) {
        writeStoredPendingNewSession('');
        stored = null;
    }
    if (stored) {
        try {
            const response = await fetch('/sessions/' + encodeURIComponent(stored.session_id), { cache: 'no-store' });
            if (response.ok) {
                const sess = await response.json();
                if (sess && sess.id && sess.draft
                        && sessionWorkDirMatchesTarget(sess, targetWorkDir)
                        && requestIsCurrent()) {
                    pendingNewSession = {
                        sessionId: String(sess.id),
                        workDir: targetWorkDir,
                        response: {
                            model_profile_id: stored.model_profile_id || '',
                            permission_status: stored.permission_mode ? { mode: stored.permission_mode } : null,
                        },
                        session: sess,
                    };
                    return pendingNewSession;
                }
            }
        } catch (error) { /* 校验失败则重新预取 */ }
        writeStoredPendingNewSession('');
    }
    if (!requestIsCurrent()) return null;
    const createOptions = collectNewSessionCreateOptions(targetWorkDir);
    const response = await fetch('/sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({ prefetch: true }, createOptions)),
    });
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const data = await response.json();
    if (!data || !data.session_id) throw new Error('服务端未返回会话 ID');
    // A directory switch can happen while POST /sessions is in flight. Do not
    // let the stale response become the pending draft for the newly selected path.
    if (!requestIsCurrent() || !sessionWorkDirMatchesTarget(data.session, targetWorkDir)) return null;
    pendingNewSession = {
        sessionId: String(data.session_id),
        workDir: targetWorkDir,
        response: data,
        session: data.session || null,
    };
    writeStoredPendingNewSession(pendingNewSession.sessionId, data, targetWorkDir);
    if (typeof uiPerformance !== 'undefined') {
        uiPerformance.sample(pendingNewSession.sessionId, 'session.prefetch', performance.now() - prefetchStartedAt);
    }
    return pendingNewSession;
}

async function applyNewSessionOptionsToLegacyBackend(sessionId, createOptions, createResponse) {
    const tasks = [];
    if (createOptions.reasoning_effort && createResponse.reasoning_effort !== createOptions.reasoning_effort) {
        tasks.push(fetch('/sessions/' + encodeURIComponent(sessionId) + '/reasoning_effort', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
            body: JSON.stringify({ reasoning_effort: createOptions.reasoning_effort }),
        }).then(async function (response) {
            const data = await response.json();
            if (!response.ok || !data || !data.ok) throw new Error((data && data.error) || '推理强度应用失败');
        }));
    }
    if (createOptions.model_profile_id
        && String(createResponse.model_profile_id || '') !== String(createOptions.model_profile_id)) {
        tasks.push(fetch('/sessions/' + encodeURIComponent(sessionId) + '/model_profile', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ profile_id: createOptions.model_profile_id }),
        }).then(async function (response) {
            const data = await response.json();
            if (!response.ok || !data || !data.ok) {
                throw new Error((data && data.error) || '模型配置应用失败');
            }
        }));
    }
    if (createOptions.permission_mode
        && (!createResponse.permission_status
            || String(createResponse.permission_status.mode || '') !== String(createOptions.permission_mode))) {
        tasks.push(fetch('/sessions/' + encodeURIComponent(sessionId) + '/permissions', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ mode: createOptions.permission_mode }),
        }).then(async function (response) {
            const data = await response.json();
            if (!response.ok || !data || !data.ok) {
                throw new Error((data && data.error) || '权限等级应用失败');
            }
            createResponse.permission_status = data;
        }));
    }
    if (tasks.length) await Promise.all(tasks);
}

async function materializeNewSessionInner() {
    const draftEpoch = switchSessionEpoch;
    const createStartedAt = performance.now();
    let createdSessionId = '';
    try {
        const createOptions = collectNewSessionCreateOptions();
        // 优先复用点“新会话”时启动的后台预取（可能仍在途）；预取失败或超时才回退到
        // 发送时创建，保证这条路径永远可用。
        const prefetched = await ensurePrefetchedNewSession();
        let sessionId = prefetched && prefetched.sessionId ? String(prefetched.sessionId) : '';
        let data = prefetched && prefetched.response ? prefetched.response : null;
        if (!sessionId) {
            const response = await fetch('/sessions', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(createOptions),
            });
            if (!response.ok) throw new Error('HTTP ' + response.status);
            data = await response.json();
            if (!data || !data.session_id) throw new Error('服务端未返回会话 ID');
            sessionId = String(data.session_id);
        }
        clearPendingNewSession();
        // 这次选定的工作目录已被本会话消费；下一次「新建对话」回到全局默认目录。
        newSessionWorkDir = '';
        try { sessionStorage.removeItem('myagent-new-session-work-dir'); } catch (error) { /* unavailable */ }
        createdSessionId = sessionId;
        const session = (data && data.session)
            || (prefetched && prefetched.session)
            || { id: sessionId, name: '新会话' };
        sessionStore.protectFromSnapshots(session);

        const ownsDraft = !currentSessionId && switchSessionEpoch === draftEpoch;
        const draftText = ownsDraft && messageInput
            ? messageInput.value
            : readStoredInputDraft(null);
        persistInputDraft(sessionId, draftText);
        if (window.MyAgentPathPicker && typeof window.MyAgentPathPicker.moveChatSession === 'function') {
            window.MyAgentPathPicker.moveChatSession(messageInput, null, sessionId);
        }
        removeStoredInputDraft(null);

        if (ownsDraft) {
            setCurrentSessionState(sessionId);
            if (typeof updateHumanInteractionBanner === 'function') updateHumanInteractionBanner(sessionId);
            localStorage.setItem('lastSessionId', sessionId);
            // Do not restore the composer here: it is already the live source
            // of truth and restoring an older value causes the visible blink.
            if (typeof renderFollowupQueue === 'function') renderFollowupQueue(sessionId);
            if (typeof syncFollowupQueueFromServer === 'function') syncFollowupQueueFromServer(sessionId);
        }
        syncArchivedSessionStateFromStore();
        renderSessionListIfChanged(false);
        await applyNewSessionOptionsToLegacyBackend(sessionId, createOptions, data || {});
        if (typeof commitNewSessionModelProfile === 'function') {
            commitNewSessionModelProfile(sessionId);
        }
        if (typeof commitNewSessionReasoningEffort === 'function') commitNewSessionReasoningEffort(sessionId);
        if (typeof commitNewSessionPermissionMode === 'function') {
            commitNewSessionPermissionMode(data.permission_status || null);
        }
        if (ownsDraft && typeof refreshModelProfileSelector === 'function') {
            refreshModelProfileSelector(sessionId);
        }
        document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
            detail: { sessionId: sessionId, phase: 'created' },
        }));
        if (typeof uiPerformance !== 'undefined') {
            uiPerformance.sample(sessionId, 'session.create', performance.now() - createStartedAt);
        }
        return sessionId;
    } catch (error) {
        console.error('创建新会话失败', error);
        if (createdSessionId) {
            appendLogVisible('新会话配置应用失败，请重新选择模型或权限后再发送', 'error-log');
        } else if (!currentSessionId && switchSessionEpoch === draftEpoch) {
            appendLogVisible('创建新会话失败，请重试发送', 'error-log');
        }
        return null;
    }
}
