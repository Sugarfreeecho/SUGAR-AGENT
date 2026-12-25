function removeMessagesFromNode(startWrap) {
    const stream = getVisibleChatStream() || chatContainer;
    if (!stream) return;
    const kids = Array.from(stream.children);
    const i = kids.indexOf(startWrap);
    if (i < 0) return;
    for (let j = kids.length - 1; j >= i; j--) kids[j].remove();
    syncDisconnectedProcessGroups();
}

function applyClientHistoryTruncate(sessionId, beforeIndex, anchor) {
    const sid = String(sessionId || '');
    const before = Math.max(0, Number(beforeIndex) || 0);
    if (!sid) return;
    if (typeof truncateMessageStateForSession === 'function') {
        truncateMessageStateForSession(sid, before);
    }
    if (typeof uiEventCountCache !== 'undefined') {
        uiEventCountCache.updateFromServer(sid, before);
    }
    if (typeof truncateTocTurnsForSession === 'function') {
        truncateTocTurnsForSession(sid, before);
    }
    if (typeof contextStore !== 'undefined') {
        contextStore.clearTokens(sid);
    }
    if (sid !== currentSessionId) return;
    if (anchor) removeMessagesFromNode(anchor);
    syncDisconnectedProcessGroups();
    rebuildToc({ localOnly: true });
    scheduleContextTokensAfterPaint(sid);
    document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
        detail: { sessionId: sid },
    }));
}

async function historyOperationJson(url, options, timeoutMs) {
    options = options || {};
    var ms = Number(timeoutMs) > 0 ? Number(timeoutMs) : 45000;
    var controller = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    var timer = null;
    var requestOptions = Object.assign({}, options);
    if (controller && !requestOptions.signal) {
        requestOptions.signal = controller.signal;
        timer = setTimeout(function () { controller.abort(); }, ms);
    }
    try {
        var r = await fetch(url, requestOptions);
        var j = await r.json().catch(function () { return { ok: false, error: 'invalid_server_response' }; });
        if (!j || typeof j !== 'object') j = {};
        j.ok = !!r.ok && j.ok !== false;
        if (!j.error && !r.ok) j.error = 'http_' + r.status;
        return j;
    } catch (e) {
        var isAbort = e && (e.name === 'AbortError' || String(e.message || e).indexOf('aborted') >= 0);
        return { ok: false, error: isAbort ? 'request_timeout' : ((e && e.message) || String(e)) };
    } finally {
        if (timer) clearTimeout(timer);
    }
}

const truncateRequestReceipts = new Map();

async function truncateSessionOnServer(beforeIndex, options) {
    options = options || {};
    const sid = options.sessionId || currentSessionId;
    if (!sid) return { ok: false, error: 'no_session' };
    if (!Number.isFinite(Number(beforeIndex)) || Number(beforeIndex) < 0) {
        return { ok: false, error: 'invalid_before_index' };
    }
    var url = '/sessions/' + encodeURIComponent(sid) + '/truncate'
        + '?before_index=' + encodeURIComponent(String(beforeIndex))
        + '&backup=' + (options.backup ? '1' : '0');
    if (Number.isFinite(Number(options.beforeSeq)) && Number(options.beforeSeq) > 0) {
        url += '&before_seq=' + encodeURIComponent(String(Math.floor(Number(options.beforeSeq))));
    }
    // Retain inconclusive receipts so another click queries the SAME operation
    // instead of submitting another destructive request against shifted indexes.
    const key = sid + ':' + String(options.beforeSeq || '') + ':' + String(beforeIndex) + ':' + !!options.backup;
    function makeReceiptId() {
        return (window.crypto && window.crypto.randomUUID)
            ? window.crypto.randomUUID()
            : ('truncate-' + Date.now() + '-' + Math.random().toString(36).slice(2));
    }
    var receipt = truncateRequestReceipts.get(key);
    if (!receipt) {
        receipt = {
            id: makeReceiptId(),
            started: false,
            pending: null
        };
        truncateRequestReceipts.set(key, receipt);
    }
    if (receipt.pending) return receipt.pending;
    receipt.pending = (async function () {
        const deadline = Date.now() + (Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : 180000);
        var preflightDeadline = Math.min(deadline, Date.now() + 20000);
        var res;
        while (true) {
            var requestUrl = url + '&request_id=' + encodeURIComponent(receipt.id);
            var statusUrl = '/sessions/' + encodeURIComponent(sid) + '/truncate/status?request_id=' + encodeURIComponent(receipt.id);
            if (!receipt.started) {
                // 服务端会拒绝"还有 run 在跑"或"历史锁正忙"的历史改写。停止是异步的，
                // 先按 retry_after_ms 有界重试，避免用户点一次发送就弹一次错误。
                while (!receipt.started) {
                    receipt.started = true;
                    res = await historyOperationJson(requestUrl, { method: 'POST' }, 10000);
                    // The synchronous response also supports a server during rolling
                    // upgrades. Transport errors are NOT evidence of a failed edit.
                    if (res.ok && !res.status) {
                        truncateRequestReceipts.delete(key);
                        return res;
                    }
                    var retryable = !res.ok && (res.error === 'run_active' || res.error === 'history_op_busy');
                    if (retryable && Date.now() < preflightDeadline) {
                        receipt.started = false;
                        var waitMs = Math.max(300, Math.min(Number(res.retry_after_ms) || 1200, 3000));
                        await new Promise(function (resolve) { setTimeout(resolve, waitMs); });
                        continue;
                    }
                    break;
                }
                if (!res.ok && res.error && (res.error === 'truncation failed'
                    || res.error === 'invalid before_index'
                    || res.error.indexOf('truncate_request') === 0
                    || res.error === 'truncate_session_busy'
                    || res.error === 'run_active'
                    || res.error === 'history_op_busy'
                    || res.error.indexOf('pending human interaction') === 0)) {
                    truncateRequestReceipts.delete(key);
                    return res;
                }
            }
            while (true) {
                if (res && res.status === 'completed') {
                    var asyncRetryable = !res.ok && (res.error === 'run_active' || res.error === 'history_op_busy');
                    if (asyncRetryable && Date.now() < preflightDeadline) {
                        // 202 受理后在后台内层竞态命中的 run_active/history_op_busy：
                        // 旧 request_id 已落为终态失败，换新收据在窗口内重提。
                        var asyncWaitMs = Math.max(300, Math.min(Number(res.retry_after_ms) || 1200, 3000));
                        receipt.id = makeReceiptId();
                        receipt.started = false;
                        res = null;
                        await new Promise(function (resolve) { setTimeout(resolve, asyncWaitMs); });
                        break;
                    }
                    if (res.error !== 'truncate_result_unknown') truncateRequestReceipts.delete(key);
                    return res;
                }
                if (res && res.status === 'unknown') {
                    return { ok: false, error: 'truncate_result_unknown' };
                }
                if (Date.now() >= deadline) {
                    return { ok: false, error: res && res.status === 'pending' ? 'truncate_result_pending' : 'truncate_result_unknown' };
                }
                res = await historyOperationJson(statusUrl, { method: 'GET', cache: 'no-store' }, Math.min(10000, Math.max(1, deadline - Date.now())));
                if (res.error === 'http_404' || res.error === 'http_405') {
                    return { ok: false, error: 'truncate_result_unknown' };
                }
                if (res.status === 'completed' || res.status === 'unknown') continue;
                await new Promise(function (resolve) { setTimeout(resolve, 1000); });
            }
        }
    })();
    try {
        return await receipt.pending;
    } finally {
        receipt.pending = null;
    }
}

function describeServerSyncFailure(res, fallback) {
    var base = fallback || '无法同步服务器。';
    var err = res && res.error ? String(res.error).trim() : '';
    if (!err) return base;
    if (err === 'truncate_result_pending') return '历史裁剪仍在后台处理中，改写后的消息尚未发送。编辑内容已保留；再次确认将查询原任务，不会重复裁剪。';
    if (err === 'truncate_result_unknown') return '暂时无法确认历史裁剪结果，改写后的消息尚未发送。请保留编辑内容，恢复连接后刷新会话核对历史；不要直接重复裁剪。';
    if (err === 'run_active') return '当前会话还有任务在运行，历史改写被拒绝，所以改写未生效。请先停止当前任务（或等它结束）再发送。';
    if (err === 'history_op_busy') return '服务端正在处理另一个历史操作（裁剪/分支/迁移），本次改写未生效。请稍等几秒后重试。';
    var friendly = err;
    if (err === 'no_session') friendly = '当前没有选中的会话。';
    else if (err === 'invalid_before_index' || err === 'invalid before_index') friendly = '消息定位索引无效，可能需要刷新当前会话。';
    else if (err === 'refuse empty truncation') friendly = '服务端拒绝清空整个会话。';
    else if (err === 'truncation failed') friendly = '服务端裁剪历史失败，可能是历史索引已变化或会话文件暂时不一致。';
    else if (err === 'truncate_session_busy' || err === 'truncate_requests_busy') friendly = '历史裁剪任务仍在处理中，请稍后核对会话状态。';
    else if (err === 'truncate_request_conflict') friendly = '历史操作请求与原任务不一致，请刷新会话核对。';
    return base + '\n原因：' + friendly;
}

function hasPreviousUserMessageBefore(wrap) {
    var node = wrap ? wrap.previousElementSibling : null;
    while (node) {
        if (node.classList && node.classList.contains('msg-wrap--user')) return true;
        node = node.previousElementSibling;
    }
    return false;
}

function findOwningUserWrapForAssistant(assistantWrap, targetIndex, targetSeq) {
    if (!assistantWrap) return null;
    var nearestUser = null;
    var node = assistantWrap.previousElementSibling;
    while (node) {
        if (node.classList && node.classList.contains('msg-wrap--user')) {
            if (!nearestUser) nearestUser = node;
            var nodeSeq = Number(node.dataset && node.dataset.runtimeSeq);
            if (Number.isFinite(targetSeq) && targetSeq > 0 && Number.isFinite(nodeSeq) && Math.floor(nodeSeq) === Math.floor(targetSeq)) {
                return node;
            }
            var nodeIdx = Number(node.dataset && node.dataset.eventIndex);
            if (Number.isFinite(targetIndex) && targetIndex >= 0 && Number.isFinite(nodeIdx) && Math.floor(nodeIdx) === Math.floor(targetIndex)) {
                return node;
            }
            if (!Number.isFinite(targetIndex) && !(Number.isFinite(targetSeq) && targetSeq > 0)) {
                return nearestUser;
            }
        }
        node = node.previousElementSibling;
    }
    return nearestUser;
}

let activeInlineRewriteWrap = null;

function restoreUserMessageBubble(wrap, rawText) {
    if (!wrap) return;
    const div = wrap.querySelector('.message.user');
    if (!div) return;
    wrap.classList.remove('is-inline-rewriting', 'user-msg-expanded', 'has-turn-process');
    div.className = 'message user';
    div.textContent = '';
    messageRawMarkdown.set(wrap, String(rawText || ''));
    renderUserMessageContent(wrap, div, String(rawText || ''), linkifyAssistantTextNodes);
}

function closeInlineRewriteEditor(wrap, rawText) {
    restoreUserMessageBubble(wrap, rawText);
    if (activeInlineRewriteWrap === wrap) activeInlineRewriteWrap = null;
}

function autoResizeInlineRewriteTextarea(textarea) {
    if (!textarea) return;
    textarea.style.height = 'auto';
    textarea.style.height = Math.min(Math.max(textarea.scrollHeight, 84), 260) + 'px';
}

function openInlineRewriteEditor(wrap, rawText, beforeIndex) {
    if (!wrap) return;
    if (activeInlineRewriteWrap && activeInlineRewriteWrap !== wrap) {
        const prevRaw = messageRawMarkdown.get(activeInlineRewriteWrap) || '';
        closeInlineRewriteEditor(activeInlineRewriteWrap, prevRaw);
    }
    const div = wrap.querySelector('.message.user');
    if (!div) return;
    activeInlineRewriteWrap = wrap;
    wrap.classList.add('is-inline-rewriting');
    wrap.classList.remove('user-msg-expanded', 'has-turn-process');
    div.className = 'message user user-inline-rewrite';
    div.textContent = '';

    const editor = document.createElement('div');
    editor.className = 'user-inline-rewrite-box';
    const textarea = document.createElement('textarea');
    textarea.className = 'user-inline-rewrite-input';
    textarea.value = String(rawText || '');
    textarea.rows = 3;
    const actions = document.createElement('div');
    actions.className = 'user-inline-rewrite-actions';
    const shortcutHint = document.createElement('span');
    shortcutHint.className = 'input-shortcut-hint user-inline-rewrite-shortcut';
    shortcutHint.textContent = 'Ctrl/Cmd + Enter 提交';
    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'user-inline-rewrite-btn user-inline-rewrite-btn--ghost';
    cancelBtn.textContent = '取消';
    const confirmBtn = document.createElement('button');
    confirmBtn.type = 'button';
    confirmBtn.className = 'user-inline-rewrite-btn user-inline-rewrite-btn--primary';
    confirmBtn.textContent = '确认';
    actions.appendChild(shortcutHint);
    actions.appendChild(cancelBtn);
    actions.appendChild(confirmBtn);
    editor.appendChild(textarea);
    editor.appendChild(actions);
    div.appendChild(editor);

    function cancel() {
        closeInlineRewriteEditor(wrap, rawText);
    }

    async function confirm() {
        const nextText = String(textarea.value || '');
        if (!hasSendableText(nextText)) {
            showUiAlert({
                title: '无法改写',
                message: '改写内容不能为空。',
                variant: 'warning',
            });
            return;
        }
        if (!currentSessionId || !Number.isFinite(Number(beforeIndex))) return;
        if (typeof confirmAndCancelPendingHumanQuestionsForHistoryMutation === 'function') {
            var canRewrite = await confirmAndCancelPendingHumanQuestionsForHistoryMutation(currentSessionId);
            if (!canRewrite) return;
        }
        confirmBtn.disabled = true;
        cancelBtn.disabled = true;
        var rewriteRuntimeSeq = Number(wrap.dataset.runtimeSeq);
        pendingRewriteTruncate = {
            sessionId: currentSessionId,
            before: Number(beforeIndex),
            beforeSeq: Number.isFinite(rewriteRuntimeSeq) && rewriteRuntimeSeq > 0 ? Math.floor(rewriteRuntimeSeq) : null,
            prevInput: ''
        };
        try {
            await sendMessage({
                message: nextText,
                sessionId: currentSessionId,
                preserveInput: true,
                fromInlineRewrite: true,
            });
        } finally {
            if (wrap.isConnected) {
                confirmBtn.disabled = false;
                cancelBtn.disabled = false;
            }
        }
    }

    textarea.addEventListener('input', function () {
        autoResizeInlineRewriteTextarea(textarea);
    });
    textarea.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') {
            e.preventDefault();
            cancel();
            return;
        }
        if (isInputSubmitShortcut(e, 'editor')) {
            e.preventDefault();
            void confirm();
        }
    });
    cancelBtn.addEventListener('click', function (e) {
        e.preventDefault();
        cancel();
    });
    confirmBtn.addEventListener('click', function (e) {
        e.preventDefault();
        void confirm();
    });
    autoResizeInlineRewriteTextarea(textarea);
    textarea.focus();
    try {
        textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    } catch (e) { /* ignore */ }
}

var branchRequestsByAnchor = new Map();
var branchUiOperationsBySession = new Map();

async function branchSessionOnServer(beforeIndex, sessionId, afterSeq) {
    const sid = sessionId || currentSessionId;
    if (!sid) return { ok: false, error: 'no_session' };
    var anchor = JSON.stringify([sid, beforeIndex, Number(afterSeq) || 0]);
    var receipt = branchRequestsByAnchor.get(anchor);
    if (receipt && receipt.pending) return receipt.pending;
    if (!receipt) {
        if (branchRequestsByAnchor.size >= 128) {
            var oldest = Array.from(branchRequestsByAnchor).find(function (entry) { return !entry[1].pending; });
            if (oldest) branchRequestsByAnchor.delete(oldest[0]);
            else return { ok: false, error: 'branch_requests_busy' };
        }
        receipt = { id: typeof crypto !== 'undefined' && crypto.randomUUID ? crypto.randomUUID()
            : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2), pending: null };
        branchRequestsByAnchor.set(anchor, receipt);
    }
    var url = '/sessions/' + encodeURIComponent(sid) + '/branch'
        + '?before_index=' + encodeURIComponent(String(beforeIndex))
        + '&request_id=' + encodeURIComponent(receipt.id);
    if (Number.isFinite(Number(afterSeq)) && Number(afterSeq) > 0) {
        url += '&after_seq=' + encodeURIComponent(String(Math.floor(Number(afterSeq))));
    }
    receipt.pending = historyOperationJson(url, { method: 'POST' }, 60000);
    try {
        var result = await receipt.pending;
        // On timeout the server may still be creating the branch. A retry must
        // reuse its receipt instead of silently creating another conversation.
        if (result && result.ok) branchRequestsByAnchor.delete(anchor);
        return result;
    } finally {
        receipt.pending = null;
    }
}

async function createBranchFromMessage(wrap, sourceSessionId, sourceSwitchEpoch, branchBefore, branchAfterSeq) {
    if (branchUiOperationsBySession.has(sourceSessionId)) return;
    var operation = {}, button = wrap.querySelector('[data-act="branch"]');
    var originalLabel = button ? button.textContent : '分支';
    var status = null, label = null, elapsed = null, timer = null, opened = false;
    branchUiOperationsBySession.set(sourceSessionId, operation);
    wrap.dataset.branching = '1';
    if (button) { button.disabled = true; button.setAttribute('aria-busy', 'true'); }
    function progress(text) {
        if (!status) {
            var old = wrap.querySelector('.branch-operation-status');
            if (old) old.remove();
            status = document.createElement('div');
            status.className = 'branch-operation-status';
            label = document.createElement('span');
            label.setAttribute('role', 'status');
            label.setAttribute('aria-live', 'polite');
            elapsed = document.createElement('span');
            elapsed.setAttribute('aria-hidden', 'true');
            status.append(label, elapsed);
            wrap.appendChild(status);
            var started = Date.now();
            timer = setInterval(function () { elapsed.textContent = ' · ' + Math.floor((Date.now() - started) / 1000) + ' s'; }, 1000);
        }
        label.textContent = text;
        if (button) button.textContent = text.indexOf('正在创建分支') === 0 ? '创建中…' : '打开中…';
    }
    try {
        var existingBranch = wrap.dataset.branchSessionId;
        var pendingBranch = wrap.dataset.branchPending === '1';
        if (!existingBranch && !pendingBranch && !await openUiModal({
            title: '创建分支会话', subtitle: '原会话不会被修改',
            message: '将在当前回答之后创建独立分支会话。分支点之前的内容与原会话相同，可在分支中继续提问且不影响原会话。',
            confirmText: '创建分支', cancelText: '取消',
        })) return;
        progress(existingBranch ? '正在打开分支…' : pendingBranch ? '正在检查分支创建结果…' : '正在创建分支，请勿重复点击…');
        var res = existingBranch ? { ok: true, session_id: existingBranch }
            : await branchSessionOnServer(branchBefore, sourceSessionId, branchAfterSeq);
        if (!res || !res.ok || !res.session_id) {
            if (res && res.error === 'request_timeout') {
                wrap.dataset.branchPending = '1';
                throw new Error('等待响应超时，后台可能仍在创建。点击“继续检查”会查询同一次分支请求。');
            }
            throw new Error(describeServerSyncFailure(res, '创建分支未生效。'));
        }
        delete wrap.dataset.branchPending;
        wrap.dataset.branchSessionId = res.session_id;
        if (res.session && typeof sessionStore !== 'undefined') {
            // 新分支行要挡住仍在路上的旧快照：否则列表重放会把它覆盖成"默认目录"。
            if (typeof sessionStore.protectFromSnapshots === 'function') {
                sessionStore.protectFromSnapshots(res.session);
            } else {
                sessionStore.upsert(res.session);
            }
            renderSessionListIfChanged(true);
        }
        var sourceStillActive = currentSessionId === sourceSessionId
            && (sourceSwitchEpoch == null || sourceSwitchEpoch === switchSessionEpoch);
        if (sourceStillActive) {
            progress('分支已创建，正在加载会话…');
            if (typeof discardCachedSessionStream === 'function') discardCachedSessionStream(res.session_id);
            if (await switchSession(res.session_id, { forceReload: true }) === false) {
                throw new Error('分支已创建，但打开失败。请点击“打开分支”重试。');
            }
            opened = true;
            delete wrap.dataset.branchSessionId;
        } else {
            progress('分支已创建，可在会话列表打开。');
        }
        setTimeout(function () { void loadSessions({ force: true, forceRender: true }); }, 0);
    } catch (err) {
        var message = String((err && err.message) || err || 'unknown error');
        progress(message);
        status.classList.add('is-error');
        showUiAlert({ title: wrap.dataset.branchSessionId ? '打开分支失败' : wrap.dataset.branchPending ? '创建结果待确认' : '创建失败', message: message, variant: 'error' });
    } finally {
        if (timer) clearInterval(timer);
        if (status) { status.classList.add('is-settled'); if (opened) status.remove(); }
        delete wrap.dataset.branching;
        if (button) {
            button.disabled = false;
            button.removeAttribute('aria-busy');
            button.textContent = wrap.dataset.branchSessionId ? '打开分支' : wrap.dataset.branchPending ? '继续检查' : originalLabel;
        }
        if (branchUiOperationsBySession.get(sourceSessionId) === operation) branchUiOperationsBySession.delete(sourceSessionId);
    }
}

function normalizeBranchFinalText(text) {
    return String(text || '').replace(/\s+/g, ' ').trim();
}

function copyMessageText(wrap) {
    const msg = wrap && wrap.querySelector('.message');
    const plain = msg ? (msg.innerText || '') : '';
    const raw = messageRawMarkdown.get(wrap);
    const toCopy = raw !== undefined ? String(raw) : plain;
    const done = function () {
        showCopyFeedback();
        return true;
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
        return navigator.clipboard.writeText(toCopy).then(done).catch(function () {
            try {
                const ta = document.createElement('textarea');
                ta.value = toCopy;
                ta.setAttribute('readonly', 'readonly');
                ta.style.position = 'fixed';
                ta.style.opacity = '0';
                document.body.appendChild(ta);
                ta.select();
                document.execCommand('copy');
                document.body.removeChild(ta);
                return done();
            } catch (e) {
                throw e;
            }
        });
    }
    return Promise.reject(new Error('当前浏览器不支持复制文本'));
}

function buildFinalExportFilename(extension) {
    var sess = typeof selectCurrentSession === 'function' ? selectCurrentSession() : null;
    var nameEl = currentSessionId
        ? document.querySelector('.session-name[data-id="' + currentSessionId + '"]')
        : null;
    var rawName = sess && sess.name != null
        ? String(sess.name)
        : (nameEl ? String(nameEl.getAttribute('data-original') || nameEl.textContent || '') : '');
    var safeName = (rawName.trim() || 'Session')
        .replace(/[<>:"/\\|?*\u0000-\u001F]/g, '_')
        .replace(/[.\s]+$/g, '')
        .slice(0, 100) || 'Session';
    var timestamp = new Date().toISOString().replace(/[:.]/g, '-');
    return safeName + '-' + timestamp + '.' + String(extension || '').replace(/^\./, '');
}

function saveMessageAsMarkdown(wrap) {
    var msg = wrap && wrap.querySelector('.message');
    if (!msg) throw new Error('找不到可导出的 Final 内容');
    var raw = messageRawMarkdown.get(wrap);
    var markdown = raw !== undefined ? String(raw) : String(msg.innerText || '');
    var filename = buildFinalExportFilename('md');
    triggerDownloadBlob(new Blob([markdown], { type: 'text/markdown;charset=utf-8' }), filename);
    return true;
}

function waitForImageExportImages(target) {
    var images = target ? Array.prototype.slice.call(target.querySelectorAll('img')) : [];
    return Promise.all(images.map(function (img) {
        if (!img.complete) {
            return new Promise(function (resolve) {
                img.addEventListener('load', resolve, { once: true });
                img.addEventListener('error', resolve, { once: true });
            });
        }
        return img.decode ? img.decode().catch(function () {}) : Promise.resolve();
    }));
}

function imageExportCanvasToBlob(canvas) {
    return new Promise(function (resolve, reject) {
        try {
            canvas.toBlob(function (blob) {
                if (blob) resolve(blob);
                else reject(new Error('Final 卡片图片保存失败'));
            }, 'image/png');
        } catch (error) {
            reject(error);
        }
    });
}

/* Final 卡片导出：把「真实渲染出来的颜色」和「屏幕上实际占位的尺寸」固化到克隆节点。
   html2canvas 只认它自己解析到的样式：克隆文档里 CSS 变量 / color-mix 之类拿不到时，
   文字会退回 UA 默认色（深色主题下就是黑字压在深底上，完全看不清）；图片则按原始
   像素尺寸绘制，max-width 根本裁不住，于是导出图和卡片对不上。导出前逐节点写死颜色
   与媒体尺寸，导出的图片才和当前看到的卡片一致。 */
var EXPORT_COLOR_CANVAS = null;
var EXPORT_COLOR_SENTINEL = '#010203';
var EXPORT_BORDER_SIDES = [['top', 'Top'], ['right', 'Right'], ['bottom', 'Bottom'], ['left', 'Left']];
var EXPORT_IGNORED_SELECTOR = 'button, .mermaid-download-btn, .mermaid-zoom-btn';
var EXPORT_SANITIZED_MEDIA_SELECTOR = 'img, svg, video, iframe, object, embed, canvas';
var EXPORT_SVG_NS = 'http://www.w3.org/2000/svg';
/* html2canvas@1.4.1 只支持传统逗号分隔的 rgb()/rgba()；CSS Color 4 的空格+斜杠
   语法（如 rgb(255 255 255 / 0.8)）会被它解析成 5 个 token 退回透明黑，必须走 canvas 归一化。 */
var EXPORT_LEGACY_RGB_RE = /^rgba?\(\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?(?:\s*,\s*[\d.]+)?\s*\)$/i;

function isImageExportIgnoredElement(node) {
    return !!(node && node.matches && node.matches(EXPORT_IGNORED_SELECTOR));
}

function isImageExportFallbackIgnoredElement(node) {
    return isImageExportIgnoredElement(node)
        || !!(node && node.matches && node.matches(EXPORT_SANITIZED_MEDIA_SELECTOR));
}

/* 与 html2canvas@1.4.1 DocumentCloner.prototype.appendChildNode 的跳过规则对齐，
   防止 source.children 与 clone.children 下标错位导致兄弟节点串色或漏冻结媒体。 */
function isImageExportSkippedByCloner(node, ignoreFn) {
    if (!node || node.nodeType !== 1) return false;
    var tag = String(node.tagName || '').toUpperCase();
    if (tag === 'SCRIPT') return true;
    if (node.hasAttribute && node.hasAttribute('data-html2canvas-ignore')) return true;
    return typeof ignoreFn === 'function' ? !!ignoreFn(node) : isImageExportIgnoredElement(node);
}

function resolveImageExportColor(value) {
    var raw = String(value == null ? '' : value).trim();
    if (!raw || raw === 'transparent' || raw === 'none' || raw === 'currentcolor') return '';
    if (EXPORT_LEGACY_RGB_RE.test(raw)) {
        var alphaMatch = raw.match(/,\s*([\d.]+)\s*\)$/);
        if (alphaMatch && parseFloat(alphaMatch[1]) <= 0) return '';
        return raw;
    }
    try {
        if (!EXPORT_COLOR_CANVAS) {
            EXPORT_COLOR_CANVAS = document.createElement('canvas');
            EXPORT_COLOR_CANVAS.width = 1;
            EXPORT_COLOR_CANVAS.height = 1;
        }
        var ctx = EXPORT_COLOR_CANVAS.getContext('2d', { willReadFrequently: true });
        if (!ctx) return '';
        ctx.clearRect(0, 0, 1, 1);
        ctx.fillStyle = EXPORT_COLOR_SENTINEL;
        ctx.fillStyle = raw;
        /* fillStyle 赋值失败时会保留上一个值（哨兵色），据此判定这个颜色能不能用。 */
        if (ctx.fillStyle === EXPORT_COLOR_SENTINEL && raw.toLowerCase() !== EXPORT_COLOR_SENTINEL) return '';
        ctx.fillRect(0, 0, 1, 1);
        var data = ctx.getImageData(0, 0, 1, 1).data;
        if (!data[3]) return '';
        var alpha = data[3];
        if (alpha >= 255) return 'rgb(' + data[0] + ', ' + data[1] + ', ' + data[2] + ')';
        return 'rgba(' + data[0] + ', ' + data[1] + ', ' + data[2] + ', ' + (alpha / 255).toFixed(3) + ')';
    } catch (e) {
        return '';
    }
}

/* 图片/视频/SVG 按屏幕上实际尺寸写死，避免 html2canvas 用原始像素尺寸撑破卡片。 */
function freezeImageExportMediaSize(source, node) {
    var box = source.getBoundingClientRect();
    var width = Math.round(box.width);
    var height = Math.round(box.height);
    if (width > 0 && height > 0) {
        node.style.setProperty('width', width + 'px', 'important');
        node.style.setProperty('height', height + 'px', 'important');
        node.style.setProperty('min-width', '0', 'important');
        node.style.setProperty('min-height', '0', 'important');
        node.style.setProperty('max-width', 'none', 'important');
        node.style.setProperty('max-height', 'none', 'important');
        node.style.setProperty('aspect-ratio', 'auto', 'important');
        node.style.setProperty('box-sizing', 'border-box', 'important');
        if (String(source.tagName || '').toLowerCase() === 'svg') {
            node.setAttribute('width', String(width));
            node.setAttribute('height', String(height));
        }
    }
    var style = null;
    try {
        style = source.ownerDocument.defaultView.getComputedStyle(source);
    } catch (e) {
        style = null;
    }
    if (style && style.objectFit) node.style.setProperty('object-fit', style.objectFit, 'important');
}

function bakeImageExportSvgChildStyle(style, node) {
    var color = resolveImageExportColor(style.color);
    if (color) node.style.setProperty('color', color, 'important');
    if (style.fill === 'none') {
        node.style.setProperty('fill', 'none', 'important');
    } else if (style.fill && style.fill.indexOf('url(') !== 0) {
        var fillColor = resolveImageExportColor(style.fill);
        if (fillColor) node.style.setProperty('fill', fillColor, 'important');
    }
    if (style.stroke === 'none') {
        node.style.setProperty('stroke', 'none', 'important');
    } else if (style.stroke && style.stroke.indexOf('url(') !== 0) {
        var strokeColor = resolveImageExportColor(style.stroke);
        if (strokeColor) node.style.setProperty('stroke', strokeColor, 'important');
    }
    if (style.fontFamily) node.style.setProperty('font-family', style.fontFamily, 'important');
    if (style.fontSize) node.style.setProperty('font-size', style.fontSize, 'important');
    if (style.fontWeight) node.style.setProperty('font-weight', style.fontWeight, 'important');
    if (style.fontStyle) node.style.setProperty('font-style', style.fontStyle, 'important');
}

function bakeImageExportSubtree(source, node, ignoreFn, isRoot) {
    if (!source || !node || source.nodeType !== 1 || node.nodeType !== 1) return;
    var style = null;
    try {
        style = source.ownerDocument.defaultView.getComputedStyle(source);
    } catch (e) {
        style = null;
    }
    var isSvgChild = source.namespaceURI === EXPORT_SVG_NS
        && String(source.tagName || '').toLowerCase() !== 'svg';
    if (style) {
        if (isSvgChild) {
            bakeImageExportSvgChildStyle(style, node);
        } else {
            var color = resolveImageExportColor(style.color);
            if (color) node.style.setProperty('color', color, 'important');
            var background = resolveImageExportColor(style.backgroundColor);
            if (background) node.style.setProperty('background-color', background, 'important');
            /* 字体也一起固化：克隆文档拿不到作者样式时，html2canvas 会退回 UA 默认字体，
               导出的字重/字号/行高就和卡片对不上。 */
            if (style.fontFamily) node.style.setProperty('font-family', style.fontFamily, 'important');
            if (style.fontSize) node.style.setProperty('font-size', style.fontSize, 'important');
            if (style.fontWeight) node.style.setProperty('font-weight', style.fontWeight, 'important');
            if (style.fontStyle) node.style.setProperty('font-style', style.fontStyle, 'important');
            if (style.lineHeight && style.lineHeight !== 'normal') {
                node.style.setProperty('line-height', style.lineHeight, 'important');
            }
            /* 盒模型也固化：克隆文档丢了作者样式时，内边距/外边距/边框仍然和卡片一致。
               根节点保留由外层写死的 border-box 与零外边距，避免画布偏移或宽度失配。 */
            if (style.padding) node.style.setProperty('padding', style.padding, 'important');
            if (!isRoot && style.margin) node.style.setProperty('margin', style.margin, 'important');
            if (style.borderRadius && style.borderRadius !== '0px') {
                node.style.setProperty('border-radius', style.borderRadius, 'important');
            }
            if (!isRoot && style.boxSizing) node.style.setProperty('box-sizing', style.boxSizing, 'important');
            if (style.letterSpacing && style.letterSpacing !== 'normal') {
                node.style.setProperty('letter-spacing', style.letterSpacing, 'important');
            }
            if (style.textDecorationLine && style.textDecorationLine !== 'none') {
                var decoration = resolveImageExportColor(style.textDecorationColor);
                if (decoration) node.style.setProperty('text-decoration-color', decoration, 'important');
            }
            EXPORT_BORDER_SIDES.forEach(function (side) {
                var width = parseFloat(style['border' + side[1] + 'Width']) || 0;
                if (!width) return;
                node.style.setProperty('border-' + side[0] + '-width', width + 'px', 'important');
                node.style.setProperty('border-' + side[0] + '-style', style['border' + side[1] + 'Style'], 'important');
                var borderColor = resolveImageExportColor(style['border' + side[1] + 'Color']);
                if (borderColor) node.style.setProperty('border-' + side[0] + '-color', borderColor, 'important');
            });
            if (source.matches && source.matches('img, video, canvas, svg')) {
                freezeImageExportMediaSize(source, node);
            }
        }
    }
    var sourceChildren = source.children;
    var nodeChildren = node.children;
    if (!sourceChildren || !nodeChildren || !nodeChildren.length) return;
    var dstIndex = 0;
    for (var srcIndex = 0; srcIndex < sourceChildren.length && dstIndex < nodeChildren.length; srcIndex += 1) {
        var srcChild = sourceChildren[srcIndex];
        if (isImageExportSkippedByCloner(srcChild, ignoreFn)) continue;
        var dstChild = nodeChildren[dstIndex];
        var srcTag = String(srcChild.tagName || '').toUpperCase();
        var dstTag = String(dstChild.tagName || '').toUpperCase();
        if (srcTag && dstTag && srcTag !== dstTag) {
            /* 若遇到未知跳过项，向前小幅对齐，避免整段兄弟子树级联错位。 */
            var matched = false;
            for (var probe = srcIndex + 1; probe < sourceChildren.length; probe += 1) {
                var probeChild = sourceChildren[probe];
                if (isImageExportSkippedByCloner(probeChild, ignoreFn)) continue;
                if (String(probeChild.tagName || '').toUpperCase() === dstTag) {
                    srcIndex = probe;
                    srcChild = probeChild;
                    matched = true;
                    break;
                }
            }
            if (!matched) continue;
        }
        bakeImageExportSubtree(srcChild, dstChild, ignoreFn, false);
        dstIndex += 1;
    }
}

function bakeImageExportDocument(clonedDocument, exportId, original, ignoreFn) {
    if (!original) return;
    var clone = clonedDocument.querySelector('[data-image-export-id="' + exportId + '"]');
    if (!clone) return;
    bakeImageExportSubtree(original, clone, ignoreFn, true);
    /* 克隆文档里的容器宽度/字号可能不同，卡片宽度最后按屏幕上量到的 border-box 写死
       并清除外边距，否则同样一句话在导出图里的换行或位置会和卡片不一致。 */
    var box = original.getBoundingClientRect();
    if (box.width > 0) {
        clone.style.setProperty('width', Math.ceil(box.width) + 'px', 'important');
        clone.style.setProperty('min-width', '0', 'important');
        clone.style.setProperty('max-width', 'none', 'important');
        clone.style.setProperty('box-sizing', 'border-box', 'important');
    }
    clone.style.setProperty('margin', '0', 'important');
}

function sanitizeImageExportDocument(clonedDocument, exportId) {
    var clone = clonedDocument.querySelector('[data-image-export-id="' + exportId + '"]');
    if (!clone) return;
    clone.querySelectorAll(EXPORT_SANITIZED_MEDIA_SELECTOR).forEach(function (node) {
        node.remove();
    });
    [clone].concat(Array.prototype.slice.call(clone.querySelectorAll('*'))).forEach(function (node) {
        node.style.setProperty('background-image', 'none', 'important');
        node.style.setProperty('border-image', 'none', 'important');
        node.style.setProperty('list-style-image', 'none', 'important');
        node.style.setProperty('mask-image', 'none', 'important');
        node.style.setProperty('-webkit-mask-image', 'none', 'important');
    });
    var safeStyle = clonedDocument.createElement('style');
    safeStyle.textContent = '[data-image-export-id="' + exportId + '"],'
        + '[data-image-export-id="' + exportId + '"] *,'
        + '[data-image-export-id="' + exportId + '"]::before,'
        + '[data-image-export-id="' + exportId + '"]::after,'
        + '[data-image-export-id="' + exportId + '"] *::before,'
        + '[data-image-export-id="' + exportId + '"] *::after'
        + '{background-image:none!important;border-image:none!important;'
        + 'list-style-image:none!important;mask-image:none!important;'
        + '-webkit-mask-image:none!important;}';
    clonedDocument.head.appendChild(safeStyle);
}

async function saveMessageAsImage(wrap) {
    var target = wrap && wrap.querySelector('.message');
    if (!target) throw new Error('找不到可保存的 Final 卡片');
    await waitForImageExportImages(target);
    await new Promise(function (resolve) { requestAnimationFrame(resolve); });

    var rect = target.getBoundingClientRect();
    /* 用卡片当前可见宽度（border-box）而不是 scrollWidth：表格/图片在界面里是滚动裁剪的，
       按 scrollWidth 导出会和看到的卡片对不上。 */
    var width = Math.max(1, Math.ceil(Math.max(rect.width, target.clientWidth || 0)));
    var height = Math.max(1, Math.ceil(Math.max(rect.height, target.scrollHeight || 0)));
    /* 卡片自身背景多为半透明，直接当 backgroundColor 会让 PNG 带 alpha、在查看器里变暗。
       统一用主题实色打底，卡片的半透明背景再叠上去，和屏幕上的一致。 */
    var background = getUiThemeCanvasBackground();
    if (typeof globalThis.loadMyAgentHtml2Canvas !== 'function') {
        throw new Error('当前版本未加载图片导出组件');
    }
    var html2canvas = await globalThis.loadMyAgentHtml2Canvas();
    var scale = Math.min(2, 16384 / width, 16384 / height, Math.sqrt(100000000 / (width * height)));
    var exportId = 'final-' + Date.now() + '-' + Math.random().toString(36).slice(2);
    target.setAttribute('data-image-export-id', exportId);
    var baseOptions = {
        backgroundColor: background,
        scale: scale,
        width: width,
        height: height,
        useCORS: true,
        allowTaint: false,
        imageTimeout: 12000,
        logging: false,
        removeContainer: true,
        onclone: function (clonedDocument) {
            bakeImageExportDocument(clonedDocument, exportId, target, isImageExportIgnoredElement);
        },
        ignoreElements: isImageExportIgnoredElement
    };
    var png;
    try {
        try {
            var canvas = await html2canvas(target, baseOptions);
            png = await imageExportCanvasToBlob(canvas);
        } catch (firstError) {
            var fallbackOptions = Object.assign({}, baseOptions, {
                useCORS: false,
                imageTimeout: 0,
                ignoreElements: isImageExportFallbackIgnoredElement,
                onclone: function (clonedDocument) {
                    bakeImageExportDocument(
                        clonedDocument,
                        exportId,
                        target,
                        isImageExportFallbackIgnoredElement
                    );
                    sanitizeImageExportDocument(clonedDocument, exportId);
                }
            });
            /* 降级分支已剥离媒体节点，不沿用删图前高度，交由 html2canvas 按克隆后实际高度重算。 */
            delete fallbackOptions.height;
            canvas = await html2canvas(target, fallbackOptions);
            png = await imageExportCanvasToBlob(canvas);
        }
    } finally {
        target.removeAttribute('data-image-export-id');
    }
    var downloadUrl = URL.createObjectURL(png);
    var link = document.createElement('a');
    link.href = downloadUrl;
    link.download = buildFinalExportFilename('png');
    link.click();
    setTimeout(function () { URL.revokeObjectURL(downloadUrl); }, 1000);
}

function closeAllMessageCopyPopovers() {
    document.querySelectorAll('.msg-copy-popover.is-open').forEach(function (popover) {
        popover.classList.remove('is-open');
        var wrap = popover.closest('.msg-wrap');
        var button = wrap && wrap.querySelector('.msg-tb[data-act="copy"]');
        if (button) button.setAttribute('aria-expanded', 'false');
    });
}

(function bindMessageCopyPopoverCloserOnce() {
    if (window.__myAgentMessageCopyPopoverCloser) return;
    window.__myAgentMessageCopyPopoverCloser = true;
    document.addEventListener('click', closeAllMessageCopyPopovers);
})();

function toggleMessageCopyPopover(wrap) {
    var popover = wrap && wrap.querySelector('.msg-copy-popover');
    var button = wrap && wrap.querySelector('.msg-tb[data-act="copy"]');
    if (!popover) return;
    var open = !popover.classList.contains('is-open');
    closeAllMessageCopyPopovers();
    popover.classList.toggle('is-open', open);
    if (button) button.setAttribute('aria-expanded', open ? 'true' : 'false');
}

function applyMessageCopyOption(wrap, role, option) {
    closeAllMessageCopyPopovers();
    var button = wrap.querySelector('.msg-tb[data-act="copy"]');
    if (button) button.setAttribute('aria-expanded', 'false');
    var tasks = [];
    if (role === 'assistant' && option === 'text') tasks.push(Promise.resolve().then(function () {
        saveMessageAsMarkdown(wrap);
        showOpenFileFeedback('Markdown 已导出');
        return true;
    }));
    if (role === 'assistant' && option === 'image') tasks.push(saveMessageAsImage(wrap).then(function () {
        showOpenFileFeedback('图片已保存');
        return true;
    }));
    if (!tasks.length) return;
    Promise.all(tasks).catch(function (err) {
        showUiAlert({ title: '操作失败', message: String((err && err.message) || err || '无法完成导出'), variant: 'error' });
    });
}

function onMessageToolbarClick(wrap, role, act) {
    const msg = wrap.querySelector('.message');
    const plain = msg ? (msg.innerText || '') : '';
    const tf = wrap.dataset.truncateFrom;
    const eiRaw = wrap.dataset.eventIndex;
    const runtimeSeqRaw = wrap.dataset.runtimeSeq;
    const truncateBeforeSeqRaw = wrap.dataset.truncateBeforeSeq;
    const eventIndex = eiRaw !== undefined && eiRaw !== '' ? parseInt(eiRaw, 10) : NaN;
    const runtimeSeq = runtimeSeqRaw !== undefined && runtimeSeqRaw !== '' ? parseInt(runtimeSeqRaw, 10) : NaN;
    const truncateBeforeSeq = truncateBeforeSeqRaw !== undefined && truncateBeforeSeqRaw !== '' ? parseInt(truncateBeforeSeqRaw, 10) : NaN;
    const truncateFrom = tf !== undefined && tf !== '' ? parseInt(tf, 10) : NaN;
    let before = role === 'user' ? eventIndex : truncateFrom;
    let beforeSeq = role === 'user' ? runtimeSeq : truncateBeforeSeq;
    let removeAnchor = wrap;
    if (role === 'assistant') {
        const owningUserWrap = findOwningUserWrapForAssistant(wrap, before, beforeSeq);
        if (owningUserWrap) {
            const ownerIdxRaw = owningUserWrap.dataset ? owningUserWrap.dataset.eventIndex : undefined;
            const ownerSeqRaw = owningUserWrap.dataset ? owningUserWrap.dataset.runtimeSeq : undefined;
            const ownerIdx = ownerIdxRaw !== undefined && ownerIdxRaw !== '' ? parseInt(ownerIdxRaw, 10) : NaN;
            const ownerSeq = ownerSeqRaw !== undefined && ownerSeqRaw !== '' ? parseInt(ownerSeqRaw, 10) : NaN;
            if (!Number.isFinite(before) || before < 0) {
                if (Number.isFinite(ownerIdx) && ownerIdx >= 0) before = ownerIdx;
                if ((!Number.isFinite(beforeSeq) || beforeSeq <= 0) && Number.isFinite(ownerSeq) && ownerSeq > 0) {
                    beforeSeq = ownerSeq;
                }
            } else if ((!Number.isFinite(beforeSeq) || beforeSeq <= 0)
                && Number.isFinite(ownerIdx) && ownerIdx === before
                && Number.isFinite(ownerSeq) && ownerSeq > 0) {
                beforeSeq = ownerSeq;
            }
            if ((Number.isFinite(ownerSeq) && ownerSeq > 0 && Number.isFinite(beforeSeq) && ownerSeq === beforeSeq)
                || (Number.isFinite(ownerIdx) && ownerIdx >= 0 && Number.isFinite(before) && ownerIdx === before)) {
                removeAnchor = owningUserWrap;
            }
        }
    }
    if ((act === 'delete' || act === 'rewrite') && isSessionRunning(currentSessionId)) {
        showUiAlert({
            title: '生成中不可操作',
            message: '当前会话仍在生成。请等待完成或停止后再修改历史。',
            variant: 'warning',
        });
        return;
    }
    if (act === 'copy') {
        if (role === 'assistant') {
            toggleMessageCopyPopover(wrap);
        } else {
            copyMessageText(wrap).catch(function () { /* preserve the original silent copy behavior */ });
        }
        return;
    }
    if (act === 'delete') {
        if (!Number.isFinite(before) || before < 0 || (before === 0 && hasPreviousUserMessageBefore(removeAnchor))) {
            if (Number.isFinite(before) && (before < 0 || (before === 0 && hasPreviousUserMessageBefore(removeAnchor)))) {
                showUiAlert({
                    title: '无法删除该条',
                    message: '消息索引异常，已阻止清空整个会话。请刷新后再试。',
                    variant: 'error'
                });
                return;
            }
            showUiAlert({
                title: '无法删除该条',
                message: '该消息尚未与服务器索引对齐，请刷新当前会话后再试。',
                variant: 'warning',
            });
            return;
        }
        openUiModal({
            title: '删除消息',
            subtitle: '将同步到服务器',
            message: '确定删除本条及之后的所有对话内容吗？',
            danger: true,
            confirmText: '删除',
            cancelText: '取消',
        }).then(function (ok) {
            if (!ok) return;
            var guard = typeof confirmAndCancelPendingHumanQuestionsForHistoryMutation === 'function'
                ? confirmAndCancelPendingHumanQuestionsForHistoryMutation(currentSessionId)
                : Promise.resolve(true);
            guard.then(function (canMutate) {
                if (!canMutate) return;
                truncateSessionOnServer(before, { beforeSeq: beforeSeq }).then(function (res) {
                    if (!res || !res.ok) {
                        showUiAlert({
                            title: '同步失败',
                            message: describeServerSyncFailure(res, '删除未生效。'),
                            variant: 'error'
                        });
                        return;
                    }
                    applyClientHistoryTruncate(currentSessionId, before, removeAnchor);
                });
            });
        });
        return;
    }
    if (act === 'rewrite' && role === 'user') {
        const raw = messageRawMarkdown.get(wrap);
        const toFill = raw !== undefined ? String(raw) : plain;
        if (Number.isFinite(before) && before === 0 && hasPreviousUserMessageBefore(wrap)) {
            showUiAlert({
                title: '无法改写该条',
                message: '消息索引异常，已阻止从错误位置清空会话。请刷新后再试。',
                variant: 'error'
            });
            return;
        }
        if (!Number.isFinite(before)) {
            showUiAlert({
                title: '无法改写该条',
                message: '该消息尚未与服务器索引对齐，请刷新当前会话后再试。',
                variant: 'warning',
            });
            return;
        }
        openInlineRewriteEditor(wrap, toFill, before);
        return;
    }
    if (act === 'branch' && role === 'assistant') {
        if (wrap.dataset.branching === '1' || branchUiOperationsBySession.has(currentSessionId)) return;
        const sourceSessionId = currentSessionId;
        const sourceSwitchEpoch = (typeof switchSessionEpoch === 'number') ? switchSessionEpoch : null;
        const eiRaw = wrap.dataset.eventIndex;
        const eventIdx = eiRaw !== undefined && eiRaw !== '' ? parseInt(eiRaw, 10) : NaN;
        if (!Number.isFinite(eventIdx) || eventIdx < 0) {
            showUiAlert({
                title: '无法分支',
                message: '该回答尚未与服务器同步，请刷新页面后重试。',
                variant: 'error',
            });
            return;
        }
        const branchBefore = eventIdx + 1;
        // V2 final commits and imported UI finals also carry stable runtime
        // identities. The server verifies that the target is a visible final.
        var branchAfterSeq = Number.isFinite(runtimeSeq) && runtimeSeq > 0 ? runtimeSeq : null;
        void createBranchFromMessage(wrap, sourceSessionId, sourceSwitchEpoch, branchBefore, branchAfterSeq);
        return;
    }
}

function attachMessageToolbar(wrap, role) {
    const bar = document.createElement('div');
    bar.className = 'msg-toolbar';
    if (role === 'user') {
        var createdAt = wrap && wrap.dataset ? (wrap.dataset.createdAt || '') : '';
        if (createdAt) {
            var timeEl = document.createElement('span');
            timeEl.className = 'user-message-time';
            timeEl.setAttribute('data-created-at', createdAt);
            timeEl.title = createdAt;
            timeEl.textContent = formatUserMessageTimestamp(createdAt);
            bar.appendChild(timeEl);
        }
    }
    var copyButtonLabel = role === 'assistant' ? '导出' : '复制';
    var copyButtonTip = role === 'assistant' ? '导出选项' : '复制';
    var copyIconName = role === 'assistant' ? 'ios_share' : 'content_copy';
    var mkIcon = function (name) {
        return window.MyAgentIcons
            ? window.MyAgentIcons.icon(name)
            : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="' + name + '"></span>';
    };
    var html = '<button type="button" class="msg-tb msg-tb--icon" data-act="copy" aria-label="' + copyButtonLabel + '" data-ui-tip="' + copyButtonTip + '" aria-haspopup="true" aria-expanded="false">' + mkIcon(copyIconName) + '</button>'
        + '<button type="button" class="msg-tb msg-tb--icon" data-act="delete" aria-label="删除" data-ui-tip="删除">' + mkIcon('delete') + '</button>';
    if (role === 'assistant') {
        html += '<button type="button" class="msg-tb msg-tb--icon" data-act="branch" aria-label="分支" data-ui-tip="分支">' + mkIcon('call_split') + '</button>';
    }
    if (role === 'user') html += '<button type="button" class="msg-tb msg-tb--icon" data-act="rewrite" aria-label="改写" data-ui-tip="改写">' + mkIcon('edit') + '</button>';
    bar.insertAdjacentHTML('beforeend', html);
    if (role === 'assistant') {
        var copyPopover = document.createElement('div');
        copyPopover.className = 'msg-copy-popover';
        copyPopover.setAttribute('role', 'menu');
        copyPopover.innerHTML = '<button type="button" class="msg-copy-menu-item" data-copy-option="image" role="menuitem">导出图片</button>'
            + '<button type="button" class="msg-copy-menu-item" data-copy-option="text" role="menuitem">导出文本</button>';
        bar.appendChild(copyPopover);
        bar.querySelectorAll('[data-copy-option]').forEach(function (item) {
            item.addEventListener('click', function (e) {
                e.preventDefault();
                e.stopPropagation();
                applyMessageCopyOption(wrap, role, item.getAttribute('data-copy-option'));
            });
        });
        copyPopover.addEventListener('click', function (e) {
            e.stopPropagation();
        });
    }
    bar.querySelectorAll('.msg-tb').forEach(bindUiHoverTip);
    bar.addEventListener('click', function (e) {
        var t = e.target && e.target.closest ? e.target.closest('button.msg-tb') : e.target;
        if (!t || t.tagName !== 'BUTTON' || !t.getAttribute) return;
        e.preventDefault();
        e.stopPropagation();
        var a = t.getAttribute('data-act');
        if (a) onMessageToolbarClick(wrap, role, a);
    });
    wrap.appendChild(bar);
}

function getFeedItemText(row) {
    const sc = row.querySelector('.feed-chunk-scroller');
    if (sc) return sc.textContent.trim();
    const ch = row.querySelector('.feed-chunk');
    return ch ? ch.textContent.trim() : '';
}

function getProcessBriefComparableText(row) {
    if (row && typeof row._processBriefRawText === 'string') {
        return normalizeProcessBriefComparableText(row._processBriefRawText);
    }
    return normalizeProcessBriefComparableText(getFeedItemText(row));
}

function extractToolNameFromLog(text) {
    if (!text) return '工具';
    const line = (text.split(/\n/)[0] || text).trim();
    var m = line.match(/^([A-Za-z_][\w-]*)\s*\(/);
    if (m) return m[1];
    m = line.match(/^([^\s(]+)\s*\(/);
    if (m) return m[1];
    m = line.match(/^(\S+?)(?:\(|：)/);
    if (m) return m[1];
    return '工具';
}

function pushBriefLine(lines, line, type) {
    if (!line || !String(line).trim()) return;
    var t = String(line);
    var previous = lines.length ? lines[lines.length - 1] : null;
    var previousText = previous && typeof previous === 'object' ? previous.text : previous;
    if (previousText === t) return;
    lines.push(type ? { text: t, type: type } : t);
}

function measureFeedChunkOverflow(chunk) {
    if (!chunk || !chunk.isConnected) return;
    if (chunk.closest && chunk.closest('.chat-stream[hidden]')) return;
    const sc = chunk.querySelector('.feed-chunk-scroller');
    if (!sc) return;
    if (chunk.classList.contains('expanded')) {
        chunk.classList.remove('is-overflowing');
        return;
    }
    if (!chunk.isConnected || chunk.classList.contains('expanded')) return;
    var collapsedMax = feedChunkCollapsedMax(chunk);
    var contentH = sc.scrollHeight;
    if (contentH < 2) contentH = measureFeedChunkScrollerHeight(sc, chunk);
    if (chunk.classList.contains('is-streaming') || sc.clientHeight < 2) {
        chunk.classList.toggle('is-overflowing', contentH > collapsedMax + 1);
        return;
    }
    chunk.classList.toggle('is-overflowing', sc.scrollHeight > sc.clientHeight + 1);
}

var feedChunkOverflowQueue = new Set();
var feedChunkOverflowRaf = 0;

function scheduleFeedChunkOverflowRefresh(chunk) {
    if (!chunk) return;
    feedChunkOverflowQueue.add(chunk);
    if (feedChunkOverflowRaf) return;
    feedChunkOverflowRaf = requestAnimationFrame(function () {
        feedChunkOverflowRaf = requestAnimationFrame(function () {
            feedChunkOverflowRaf = 0;
            var queued = Array.from(feedChunkOverflowQueue);
            feedChunkOverflowQueue.clear();
            var measurementStartedAt = performance.now();
            queued.forEach(measureFeedChunkOverflow);
            if (typeof uiPerformance !== 'undefined') {
                uiPerformance.sample(currentSessionId, 'layout.overflowBatch', performance.now() - measurementStartedAt);
                uiPerformance.count(currentSessionId, 'layout.overflowCandidates', queued.length);
            }
        });
    });
}

function refreshFeedChunkOverflow(chunk) {
    scheduleFeedChunkOverflowRefresh(chunk);
}

function bindFeedChunkScrollChain(sc) {
    if (!sc || sc._wheelScrollChainBound) return;
    sc._wheelScrollChainBound = true;
    sc.addEventListener('wheel', onFeedChunkScrollerWheel, { passive: false });
}

function onFeedChunkScrollerWheel(e) {
    const sc = e.currentTarget;
    const chunk = sc.closest && sc.closest('.feed-chunk');
    if (!chunk || !chunk.classList.contains('expanded')) return;
    const dy = e.deltaY;
    const eps = 2;
    const st = sc.scrollTop;
    const ch = sc.clientHeight;
    const sh = sc.scrollHeight;
    const canScrollY = sh > ch + eps;
    if (canScrollY) {
        if (dy < 0 && st > eps) return;
        if (dy > 0 && st < sh - ch - eps) return;
    }
    e.preventDefault();
    e.stopPropagation();
    const body = sc.closest('.process-aggregate-body');
    const chat = document.getElementById('chat-container');
    if (body) {
        const bPrev = body.scrollTop;
        const bMax = Math.max(0, body.scrollHeight - body.clientHeight);
        var bt = bPrev + dy;
        if (bt < 0) bt = 0;
        if (bt > bMax) bt = bMax;
        if (bt !== bPrev) { smoothScrollBy(body, dy); return; }
    }
    if (chat) smoothScrollBy(chat, dy);
}

function bindProcessBriefScrollChain(brief) {
    if (!brief || brief._briefWheelBound) return;
    brief._briefWheelBound = true;
    brief.addEventListener('wheel', onProcessBriefWheel, { passive: false });
}

function onProcessBriefWheel(e) {
    const brief = e.currentTarget;
    const agg = brief.closest && brief.closest('.process-aggregate');
    if (!agg || !agg.classList.contains('is-collapsed')) return;
    const dy = e.deltaY;
    const eps = 2;
    const st = brief.scrollTop;
    const ch = brief.clientHeight;
    const sh = brief.scrollHeight;
    const canScrollY = sh > ch + eps;
    if (canScrollY) {
        if (dy < 0 && st > eps) return;
        if (dy > 0 && st < sh - ch - eps) return;
    }
    e.preventDefault();
    e.stopPropagation();
    const chat = document.getElementById('chat-container');
    if (chat) smoothScrollBy(chat, dy);
}

function setBriefRows(brief, texts) {
    brief.textContent = '';
    texts.forEach(function (t) {
        var rowType = t && typeof t === 'object' ? String(t.type || '') : '';
        var sourceText = t && typeof t === 'object' ? String(t.text || '') : String(t || '');
        if (!sourceText.trim()) return;
        const row = document.createElement('div');
        row.className = 'process-brief-item';
        if (rowType === 'response') row.classList.add('process-brief-item--response');
        else if (sourceText.indexOf('Tool calls: ') === 0) row.classList.add('process-brief-item--tool');
        // The collapsed response line is model output and must stay verbatim;
        // only generated tool/status summary lines are runtime-owned UI copy.
        if (rowType !== 'response' && typeof setUiRuntimeText === 'function') setUiRuntimeText(row, sourceText);
        else row.textContent = sourceText;
        brief.appendChild(row);
    });
}

function normalizeProcessBriefComparableText(value) {
    return String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
}

var processAggregateStateByElement = new WeakMap();

function emptyProcessAggregateState() {
    return {
        rows: new WeakMap(),
        maxReactIter: 0,
        llmResponses: 0,
        toolCalls: 0,
        toolFailures: 0,
    };
}

function ensureProcessAggregateState(agg) {
    if (!agg) return null;
    var state = processAggregateStateByElement.get(agg);
    if (!state) {
        state = emptyProcessAggregateState();
        processAggregateStateByElement.set(agg, state);
    }
    return state;
}

function registerProcessAggregateRow(agg, row) {
    var state = ensureProcessAggregateState(agg);
    if (!state || !row || state.rows.has(row)) return;
    var reactIter = parseInt(row.getAttribute('data-react-iter'), 10);
    if (Number.isFinite(reactIter) && reactIter > state.maxReactIter) state.maxReactIter = reactIter;
    var type = row.getAttribute('data-log-type');
    var event = row._toolCallEvent || {};
    var status = row.dataset.executionStatus || event.execution_status
        || (event.status && (event.status.timed_out ? 'timed_out' : event.status.ok === false ? 'failed' : ''));
    var failed = type === 'tool-call' && (status === 'failed' || status === 'timed_out');
    // Retain the counted values: an existing row may already have new status
    // when it is unregistered before its next registration.
    state.rows.set(row, {type:type, failed:failed});
    if (type === 'llm-response') state.llmResponses += 1;
    else if (type === 'tool-call') state.toolCalls += 1;
    if (failed) state.toolFailures += 1;
}

function unregisterProcessAggregateRow(row) {
    if (!row || !row.closest) return;
    var agg = row.closest('.process-aggregate');
    var state = agg && processAggregateStateByElement.get(agg);
    if (!state || !state.rows.has(row)) return;
    var counted = state.rows.get(row);
    state.rows.delete(row);
    var type = counted.type;
    if (type === 'llm-response') state.llmResponses = Math.max(0, state.llmResponses - 1);
    else if (type === 'tool-call') state.toolCalls = Math.max(0, state.toolCalls - 1);
    if (counted.failed) state.toolFailures = Math.max(0, state.toolFailures - 1);
}

function hydrateProcessAggregateState(agg) {
    if (!agg) return null;
    var state = emptyProcessAggregateState();
    processAggregateStateByElement.set(agg, state);
    var body = agg.querySelector('.process-aggregate-body');
    var tailKey = null;
    if (body) body.querySelectorAll('.feed-item').forEach(function (row) {
        registerProcessAggregateRow(agg, row);
        var phase = reactFeedPhase(row.getAttribute('data-log-type'));
        var iter = Number(row.getAttribute('data-react-iter'));
        var generation = Math.max(0, Number(row.getAttribute('data-react-generation')) || 0);
        if (phase == null || !Number.isFinite(iter)) return;
        var key = [generation, iter, phase];
        if (!tailKey || key[0] > tailKey[0]
            || (key[0] === tailKey[0] && (key[1] > tailKey[1]
                || (key[1] === tailKey[1] && key[2] >= tailKey[2])))) tailKey = key;
    });
    if (body) body._reactOrderTailKey = tailKey;
    if (body) delete body._executionOrderTailSeq;
    return state;
}

function updateProcessBrief(agg) {
    if (!agg || !agg.isConnected) return;
    const body = agg.querySelector('.process-aggregate-body');
    const brief = agg.querySelector('.process-aggregate-brief');
    if (!body || !brief) return;
    const items = Array.from(body.querySelectorAll('.feed-item'));
    const lines = [];
    const finalComparable = String(agg._processFinalResponseComparable || '');
    var toolCountMap = {};
    var toolOrder = [];
    function flushBriefTools() {
        if (!toolOrder.length) return;
        var toolParts = [];
        for (var oi = 0; oi < toolOrder.length; oi += 1) {
            var toolName = toolOrder[oi];
            var toolCount = toolCountMap[toolName] || 0;
            if (toolCount > 0) toolParts.push(toolName + ' ×' + toolCount);
        }
        if (toolParts.length) pushBriefLine(lines, 'Tool calls: ' + toolParts.join(', '));
        toolCountMap = {};
        toolOrder = [];
    }
    items.forEach(function (el) {
        var raw = getFeedItemText(el);
        /* 摘要只保留模型 response；reasoning 仍完整保留在展开内容中。 */
        if (el.classList.contains('feed--llm2')) {
            flushBriefTools();
            var responseComparable = getProcessBriefComparableText(el);
            if (raw && (!finalComparable || responseComparable !== finalComparable)) {
                pushBriefLine(lines, raw, 'response');
            }
        } else if (el.classList.contains('feed--tool')) {
            var tname = extractToolNameFromLog(raw);
            if (toolCountMap[tname] === undefined) toolOrder.push(tname);
            toolCountMap[tname] = (toolCountMap[tname] || 0) + 1;
        }
        /* status/reasoning 不进入摘要；工具会在下一个 response 前统一落成一行。 */
    });
    flushBriefTools();
    if (lines.length) setBriefRows(brief, lines);
    else {
        // A collapsed process block must not surface runtime status rows. Keep
        // the fallback useful for other process output, otherwise show only the
        // neutral collapsed placeholder.
        var any = body.querySelector('.feed-item:not(.feed--llm):not(.feed--llm2):not(.feed--st) .feed-chunk-scroller, .feed-item:not(.feed--llm):not(.feed--llm2):not(.feed--st) .feed-chunk');
        var tAny = any ? (typeof getUiRuntimeText === 'function' ? getUiRuntimeText(any) : any.textContent).trim() : '';
        setBriefRows(brief, [tAny || '本段过程已折叠']);
    }
    scheduleProcessAggregateHeightUi(agg);
}

function syncProcessAggregateHeightUi(agg) {
    if (!agg) return;
    // History hydration yields between batches; observers must not measure
    // the hidden partial tree on every yield. Final layout runs after reveal.
    if (agg.closest && agg.closest('.chat-stream[hidden]')) return;
    var btn = agg.querySelector('.process-aggregate-resize');
    if (!btn) return;
    if (!agg.isConnected) {
        btn.hidden = true;
        return;
    }
    applyProcessBodyViewportClamp(agg);
    if (!agg.classList.contains('is-collapsed')) {
        agg.classList.remove('is-height-expanded');
        agg.classList.remove('has-height-overflow');
        if (!btn.hidden) btn.hidden = true;
        if (btn.getAttribute('aria-expanded') !== 'false') btn.setAttribute('aria-expanded', 'false');
        return;
    }
    var expanded = agg.classList.contains('is-height-expanded');
    agg.classList.remove('is-height-expanded');
    agg.classList.remove('has-height-overflow');
    var target = agg.querySelector('.process-aggregate-brief');
    var hasOverflow = !!(target && target.scrollHeight > target.clientHeight + 1);
    agg.classList.toggle('has-height-overflow', hasOverflow);
    if (expanded && hasOverflow) agg.classList.add('is-height-expanded');
    else expanded = false;
    btn.hidden = !hasOverflow;
    var label = expanded ? '收起执行过程高度' : '展开执行过程高度';
    btn.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    btn.setAttribute('aria-label', label);
    btn.setAttribute('data-ui-tip', label);
    var tip = btn._uiHoverTipBound;
    if (!tip && typeof bindUiHoverTip === 'function') bindUiHoverTip(btn);
}

/* 高度上限新增条件：执行过程框的高度不得超出工作区可视区域（聊天容器可见高度）。
 * CSS 原上限（max-height: min(72vh, 41.6rem)）保持不变，仅当可视区域更小时以其为准。
 * 注：度量必须取“可视高度”而非“底边−框顶”——后者在跟随钉底时会自我收缩。 */
function applyProcessBodyViewportClamp(agg, viewportHeight) {
    var body = agg.querySelector('.process-aggregate-body');
    if (!body) return;
    var applied = '';
    var viewport = document.getElementById('chat-container');
    if (viewport && agg.isConnected && !agg.classList.contains('is-collapsed')) {
        var resolvedHeight = viewportHeight;
        if (resolvedHeight == null) {
            resolvedHeight = (typeof processViewportClampHeight === 'number' && processViewportClampHeight > 0)
                ? processViewportClampHeight
                : viewport.getBoundingClientRect().height;
        }
        var available = Math.floor(resolvedHeight - 8);
        if (available > 0) {
            // 让 CSS 一次求最小值；不再逐框清空样式、强制布局、再写回。
            applied = 'min(72vh, 41.6rem, ' + available + 'px)';
        }
    }
    if (body.style.maxHeight !== applied) body.style.maxHeight = applied;
}

/* 可视高度变化才重算。滚动不会改变这个上限，不需要每帧扫描历史。 */
var processViewportClampScheduled = false;
var processViewportClampHeight = null;
function scheduleProcessViewportClampSweep() {
    if (processViewportClampScheduled) return;
    processViewportClampScheduled = true;
    requestAnimationFrame(function () {
        processViewportClampScheduled = false;
        if (typeof document === 'undefined') return;
        var viewport = document.getElementById('chat-container');
        var viewportHeight = viewport ? viewport.getBoundingClientRect().height : 0;
        if (viewportHeight === processViewportClampHeight) return;
        processViewportClampHeight = viewportHeight;
        document.querySelectorAll('.process-aggregate').forEach(function (agg) {
            if (!agg.classList.contains('is-collapsed')) applyProcessBodyViewportClamp(agg, viewportHeight);
        });
    });
}

var processViewportClampBound = false;
function ensureProcessViewportClampBinding() {
    if (processViewportClampBound) return;
    if (typeof document === 'undefined' || typeof window === 'undefined') return;
    var viewport = document.getElementById('chat-container');
    if (!viewport) return;
    processViewportClampBound = true;
    window.addEventListener('resize', scheduleProcessViewportClampSweep, { passive: true });
    if (typeof ResizeObserver === 'function') {
        var observer = new ResizeObserver(scheduleProcessViewportClampSweep);
        observer.observe(viewport);
    }
}

function scheduleProcessAggregateHeightUi(agg) {
    if (!agg) return;
    if (agg._processHeightUiRaf) cancelAnimationFrame(agg._processHeightUiRaf);
    agg._processHeightUiRaf = requestAnimationFrame(function () {
        agg._processHeightUiRaf = 0;
        syncProcessAggregateHeightUi(agg);
    });
}

function bindProcessAggregateHeightButton(agg) {
    if (!agg) return;
    var btn = agg.querySelector('.process-aggregate-resize');
    if (!btn) {
        btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'process-aggregate-resize';
        btn.hidden = true;
        btn.innerHTML = '<span class="ms-icon process-aggregate-chevron" aria-hidden="true" data-i18n-skip="1" data-icon="keyboard_arrow_up"></span>';
        agg.appendChild(btn);
    }
    if (!btn.dataset.bound) {
        btn.dataset.bound = '1';
        btn.addEventListener('click', function (e) {
            e.preventDefault();
            e.stopPropagation();
            agg.classList.toggle('is-height-expanded');
            if (agg.classList.contains('is-collapsed')) updateProcessBrief(agg);
            requestAnimationFrame(function () {
                syncProcessAggregateHeightUi(agg);
                agg.querySelectorAll('.process-aggregate-body .feed-chunk').forEach(refreshFeedChunkOverflow);
                registerMermaidLazy(agg);
            });
        });
    }
    var body = agg.querySelector('.process-aggregate-body');
    function scheduleHeightUiIfNeeded() {
        // Expanded process panels hide the resize handle and receive viewport clamp updates
        // from scheduleProcessViewportClampSweep; avoid per-line layout sync during streaming.
        if (!agg.classList.contains('is-collapsed') && body && body.style.maxHeight && btn && btn.hidden) {
            return;
        }
        scheduleProcessAggregateHeightUi(agg);
    }
    if (body && !agg._processHeightMutationObserver && typeof MutationObserver !== 'undefined') {
        agg._processHeightMutationObserver = new MutationObserver(scheduleHeightUiIfNeeded);
        agg._processHeightMutationObserver.observe(body, {
            childList: true,
            subtree: true,
        });
    }
    if (!agg._processHeightResizeObserver && typeof ResizeObserver !== 'undefined') {
        agg._processHeightResizeObserver = new ResizeObserver(scheduleHeightUiIfNeeded);
        if (body) agg._processHeightResizeObserver.observe(body);
        var brief = agg.querySelector('.process-aggregate-brief');
        if (brief) agg._processHeightResizeObserver.observe(brief);
    }
    ensureProcessViewportClampBinding();
    scheduleProcessAggregateHeightUi(agg);
}

function alignProcessAggregateToViewportTop(agg) {
    if (!agg || !agg.isConnected) return;
    var viewport = document.getElementById('chat-container');
    if (!viewport) return;
    var viewportRect = viewport.getBoundingClientRect();
    var aggregateRect = agg.getBoundingClientRect();
    var targetTop = viewport.scrollTop + aggregateRect.top - viewportRect.top;
    var maxTop = Math.max(0, viewport.scrollHeight - viewport.clientHeight);
    targetTop = Math.max(0, Math.min(maxTop, targetTop));
    if (typeof setScrollTopImmediate === 'function') setScrollTopImmediate(viewport, targetTop);
    else viewport.scrollTop = targetTop;
}

function bindProcessAggregateInteractions(agg) {
    const procBody = agg.querySelector('.process-aggregate-body');
    if (procBody && !procBody._streamFollowScrollBound) {
        procBody._streamFollowScrollBound = true;
        procBody.addEventListener('scroll', function () {
            if (!isSessionRunning(currentSessionId)) return;
            var active = getProcessBodyElForCurrentRun();
            if (active !== procBody) return;
            refreshLiveAutoFollowPins();
        }, { passive: true });
    }
    const top = agg.querySelector('.process-aggregate-top');
    if (top && !top.dataset.bound) {
        top.dataset.bound = '1';
        top.addEventListener('click', function () {
            var openingDetail = agg.classList.contains('is-collapsed');
            agg.classList.toggle('is-collapsed');
            const expanded = !agg.classList.contains('is-collapsed');
            top.setAttribute('aria-expanded', expanded ? 'true' : 'false');
            document.dispatchEvent(new CustomEvent('myagent:process-aggregate-toggle', {
                detail: { aggregate: agg, expanded: expanded },
            }));
            if (agg.classList.contains('is-collapsed')) {
                updateProcessBrief(agg);
            } else {
                requestAnimationFrame(function () {
                    requestAnimationFrame(function () {
                        syncProcessAggregateHeightUi(agg);
                        agg.querySelectorAll('.process-aggregate-body .feed-chunk').forEach(refreshFeedChunkOverflow);
                        registerMermaidLazy(agg);
                        if (openingDetail) alignProcessAggregateToViewportTop(agg);
                    });
                });
            }
        });
        top.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); top.click(); }
        });
    }
    const briefEl = agg.querySelector('.process-aggregate-brief');
    if (briefEl) bindProcessBriefScrollChain(briefEl);
}

function bindProcessAggregate(agg) {
    bindProcessAggregateInteractions(agg);
    if (!agg) return;
    bindProcessAggregateHeightButton(agg);
}

function procNow() {
    return (typeof performance !== 'undefined' && typeof performance.now === 'function') ? performance.now() : Date.now();
}

var processAggregateStatsTimer = null;

function processAggregateNeedsLiveStats(agg) {
    if (!agg || !agg.isConnected || !agg.dataset) return false;
    if (!agg.dataset.procStartedAt || agg.dataset.procEndedAt) return false;
    return !(agg.dataset.procDurationMs != null && agg.dataset.procDurationMs !== '');
}

function refreshLiveProcessAggregateStats() {
    if (typeof document === 'undefined') return false;
    var live = Array.from(document.querySelectorAll('.process-aggregate[data-proc-started-at]'))
        .filter(processAggregateNeedsLiveStats);
    live.forEach(refreshAggregateStatsSmart);
    return live.length > 0;
}

function stopLiveProcessAggregateStats() {
    if (!processAggregateStatsTimer) return;
    clearInterval(processAggregateStatsTimer);
    processAggregateStatsTimer = null;
}

function scheduleLiveProcessAggregateStats() {
    if (processAggregateStatsTimer) return;
    if (!refreshLiveProcessAggregateStats()) return;
    processAggregateStatsTimer = setInterval(function () {
        if (!refreshLiveProcessAggregateStats()) stopLiveProcessAggregateStats();
    }, 1000);
}

function formatProcDurationMs(ms) {
    if (ms == null || !Number.isFinite(ms) || ms < 0) return null;
    if (ms < 800) return Math.max(0, Math.round(ms)) + 'ms';
    if (ms < 60000) {
        var s = ms / 1000;
        return (s < 10 ? s.toFixed(1) : Math.round(s)) + 's';
    }
    var mi = Math.floor(ms / 60000);
    var sec = Math.round((ms % 60000) / 1000);
    return mi + '分' + sec + '秒';
}

function processStartedAtToProcNow(startedAt) {
    if (!startedAt) return null;
    var startedMs = Date.parse(String(startedAt));
    if (!Number.isFinite(startedMs)) return null;
    return procNow() - Math.max(0, Date.now() - startedMs);
}

function applyRunStartedAtToProcessGroup(agg, startedAt) {
    if (!agg) return;
    // Queued user turns share one run, but each process group has its own
    // clock. Reattach/reconcile must keep that turn's persisted start time.
    var groupStartedAt = agg.dataset.procTurnStartedAt || startedAt;
    if (!groupStartedAt) return;
    if (agg.dataset.procEndedAt && !agg.classList.contains('is-running')) return;
    var t0 = processStartedAtToProcNow(groupStartedAt);
    if (t0 == null || !Number.isFinite(t0)) return;
    agg.dataset.procStartedAt = String(t0);
    delete agg.dataset.procEndedAt;
    if (!agg.dataset.procDurationMs) refreshProcessAggregateStats(agg);
    scheduleLiveProcessAggregateStats();
}

function bumpAggregateMaxReactIter(agg, reactIter) {
    if (!agg) return;
    var n = Number(reactIter);
    if (!Number.isFinite(n) || n < 1) return;
    var flo = Math.floor(n);
    var cur = parseInt(agg.dataset.maxReactIter || '0', 10);
    if (flo > cur) agg.dataset.maxReactIter = String(flo);
}

function uiEventReactIter(ev) {
    if (!ev || ev.react_iter == null) return null;
    var n = Number(ev.react_iter);
    if (!Number.isFinite(n) || n < 1) return null;
    return n;
}

function applyCacheStatsFromEvent(ctx, event, runSessionId) {
    if (!event || typeof event !== 'object') return;
    var agg = ctx && ctx.currentProcessGroup;
    if (!agg || !agg.isConnected) {
        var st = (ctx && ctx.stream) ? ctx.stream : getVisibleChatStream();
        if (st) agg = st.querySelector('.process-aggregate:last-of-type');
    }
    if (!agg) return;
    if (event.cache_hit != null) agg.dataset.procCacheHit = String(Math.max(0, Math.floor(Number(event.cache_hit))));
    if (event.cache_miss != null) agg.dataset.procCacheMiss = String(Math.max(0, Math.floor(Number(event.cache_miss))));
    if (event.hit_rate != null) agg.dataset.procCacheRate = String(Math.max(0, Number(event.hit_rate)));
    if (event.model != null) agg.dataset.procCacheModel = String(event.model);
    if (event.input_tokens != null) agg.dataset.procCacheInput = String(Math.max(0, Math.floor(Number(event.input_tokens))));
    if (event.output_tokens != null) agg.dataset.procCacheOutput = String(Math.max(0, Math.floor(Number(event.output_tokens))));
    if (event.tokens_per_sec != null) agg.dataset.procCacheTps = String(Math.max(0, Number(event.tokens_per_sec)));
    // Per-request usage belongs to this process row. Current context comes from
    // context_tokens/snapshots, including after compression and history paging.
    refreshAggregateStatsSmart(agg);
}

function applyProcessMetricsFromEvent(ctx, event) {
    if (!event || typeof event !== 'object') return;
    var agg = ctx && ctx.currentProcessGroup;
    if (!agg || !agg.isConnected) {
        var st = (ctx && ctx.stream) ? ctx.stream : getVisibleChatStream();
        if (st) agg = st.querySelector('.process-aggregate:last-of-type');
    }
    if (!agg) return;
    if (event.duration_ms != null && Number.isFinite(Number(event.duration_ms))) {
        if (!replayingMessages && agg.dataset.procStartedAt) {
            agg.dataset.procEndedAt = String(procNow());
            delete agg.dataset.procDurationMs;
        } else {
            agg.dataset.procDurationMs = String(Math.max(0, Math.round(Number(event.duration_ms))));
        }
    }
    if (event.react_loops != null && Number.isFinite(Number(event.react_loops))) {
        agg.dataset.procReactLoops = String(Math.max(0, Math.floor(Number(event.react_loops))));
    }
    if (event.tool_calls != null && Number.isFinite(Number(event.tool_calls))) {
        agg.dataset.procToolCalls = String(Math.max(0, Math.floor(Number(event.tool_calls))));
    }
    if (event.tool_failures != null && Number.isFinite(Number(event.tool_failures))) {
        agg.dataset.procToolFails = String(Math.max(0, Math.floor(Number(event.tool_failures))));
    }
    refreshAggregateStatsSmart(agg);
    if (processAggregateNeedsLiveStats(agg)) scheduleLiveProcessAggregateStats();
    else if (!refreshLiveProcessAggregateStats()) stopLiveProcessAggregateStats();
}

function refreshAggregateStatsSmart(agg) {
    refreshProcessAggregateStats(agg);
}

function renderProcessAggregateStats(el, sourceText, tailText) {
    if (!el) return;
    // Stream deltas often leave every statistic unchanged. Retain the spans
    // so those updates do not create nodes or invalidate styles again.
    var head = el.firstChild, tail = el.lastChild;
    if (!head || head === tail || el.childNodes.length !== 2
        || head.nodeName !== 'SPAN' || tail.nodeName !== 'SPAN') {
        el.textContent = '';
        head = document.createElement('span');
        tail = document.createElement('span');
        // Model/profile names and cache values are data, not UI copy.
        tail.setAttribute('data-i18n-skip', 'true');
        el.appendChild(head);
        el.appendChild(tail);
    }
    if (typeof setUiRuntimeText === 'function') setUiRuntimeText(head, sourceText);
    else {
        var displayed = typeof translateUiString === 'function' ? translateUiString(sourceText) : sourceText;
        if (head.textContent !== displayed) head.textContent = displayed;
    }
    var nextTail = String(tailText == null ? '' : tailText);
    if (tail.textContent !== nextTail) tail.textContent = nextTail;
}

function refreshProcessAggregateStats(agg) {
    if (!agg) return;
    var el = agg.querySelector('.process-aggregate-stats');
    if (!el) return;
    var body = agg.querySelector('.process-aggregate-body');
    if (!body) { el.textContent = ''; return; }
    var pDur = agg.dataset.procDurationMs != null && agg.dataset.procDurationMs !== ''
        ? parseInt(agg.dataset.procDurationMs, 10) : NaN;
    var pLoops = agg.dataset.procReactLoops != null && agg.dataset.procReactLoops !== ''
        ? parseInt(agg.dataset.procReactLoops, 10) : NaN;
    var pTools = agg.dataset.procToolCalls != null && agg.dataset.procToolCalls !== ''
        ? parseInt(agg.dataset.procToolCalls, 10) : NaN;
    var pFails = agg.dataset.procToolFails != null && agg.dataset.procToolFails !== ''
        ? parseInt(agg.dataset.procToolFails, 10) : NaN;
    var aggregateState = processAggregateStateByElement.get(agg) || hydrateProcessAggregateState(agg);
    var maxFromRows = aggregateState ? aggregateState.maxReactIter : 0;
    var dsRi = agg.dataset.maxReactIter ? parseInt(agg.dataset.maxReactIter, 10) : 0;
    var reactLoops = Math.max(maxFromRows, dsRi);
    if (!reactLoops) {
        reactLoops = aggregateState ? aggregateState.llmResponses : 0;
    }
    if (Number.isFinite(pLoops) && pLoops >= 0) reactLoops = pLoops;
    var toolN = aggregateState ? aggregateState.toolCalls : 0;
    // Run metrics can lag parallel results or cover a partly loaded history.
    // They must never hide tools or failures already in this process group.
    if (Number.isFinite(pTools) && pTools >= 0) toolN = Math.max(toolN, pTools);
    var failN = aggregateState ? aggregateState.toolFailures : 0;
    if (Number.isFinite(pFails) && pFails >= 0) failN = Math.max(failN, pFails);
    var t0s = agg.dataset.procStartedAt;
    var t0 = (t0s != null && t0s !== '') ? Number(t0s) : NaN;
    var parts = [];
    var durStr = null;
    if (Number.isFinite(pDur) && pDur >= 0) durStr = formatProcDurationMs(pDur);
    else if (Number.isFinite(t0)) {
        var t1s = agg.dataset.procEndedAt;
        var t1 = (t1s != null && t1s !== '') ? Number(t1s) : procNow();
        durStr = formatProcDurationMs(t1 - t0);
    }
    if (durStr) parts.push(durStr);
    parts.push(String(reactLoops) + ' 步');
    parts.push('工具 ' + String(toolN) + ' 次');
    parts.push('失败 ' + String(failN) + ' 次');
    var ch = agg.dataset.procCacheHit != null && agg.dataset.procCacheHit !== '' ? parseInt(agg.dataset.procCacheHit, 10) : 0;
    var cm = agg.dataset.procCacheMiss != null && agg.dataset.procCacheMiss !== '' ? parseInt(agg.dataset.procCacheMiss, 10) : 0;
    var cr = agg.dataset.procCacheRate != null && agg.dataset.procCacheRate !== '' ? parseFloat(agg.dataset.procCacheRate) : 0;
    var modelStr = agg.dataset.procCacheModel || '';
    var inputStr = agg.dataset.procCacheInput || '0';
    var outputStr = agg.dataset.procCacheOutput || '0';
    var tps = agg.dataset.procCacheTps;
    var cacheParts = [];
    if (modelStr) cacheParts.push(modelStr);
    cacheParts.push('input=' + inputStr);
    cacheParts.push('output=' + outputStr);
    if (tps && tps !== '0') cacheParts.push(tps + ' tok/s');
    var rateStr = (ch + cm > 0) ? (cr % 1 === 0 ? cr.toFixed(0) : cr.toFixed(1)) + '%' : '0%';
    cacheParts.push('hit_rate=' + rateStr);
    var cacheLine = cacheParts.join(' · ');
    renderProcessAggregateStats(el, parts.join(' · '), cacheLine);
}

/* ═══ 术语统一（执行过程面板） ═══
   会话：侧边栏一条 = 一个会话（session）。
   轮：一条非追问用户输入开始，到下一条非追问用户输入或链路结束；
       user_steer 是轮内消息、不切轮。分页/TOC/user_turns/改动审查均用此口径。
   步：每次 API 发送 = 一步（对应 react_iter，面板统计「N 步」）。
   条：每一步期间产生的一条思考/回复/工具/状态记录（feed item 行单位）。 */
var executionRecordsBySession = new Map();
var executionRecoveryBySession = new Map();
// Share the index across contexts rendering the same stream, including recovery
// and detached history fragments. Dropping a stream also releases its index.
var executionRowsByStream = new WeakMap();
var pendingExecutionRendersByStream = new WeakMap();

function flushPendingExecutionRenders(stream) {
    var pending = pendingExecutionRendersByStream.get(stream);
    if (!pending) return;
    pendingExecutionRendersByStream.delete(stream);
    clearTimeout(pending.timer);
    pending.records.forEach(function (item) {
        // A reload/eviction may have replaced these rows. Never recreate an
        // obsolete row from a delayed presentation update.
        if (!stream.isConnected || !stream.contains(item.row)) return;
        if (item.row.dataset.executionId !== String(item.record.execution_id)) return;
        if (Number(item.row.dataset.executionRenderedSeq || 0) > Number(item.record.last_runtime_seq || 0)) return;
        renderExecutionRecord(item.ctx, item.record, item.sessionId, {backgroundFlush:true});
    });
}

function queueBackgroundExecutionRender(ctx, row, record, sessionId) {
    var stream = ctx.stream;
    var pending = pendingExecutionRendersByStream.get(stream);
    if (!pending) {
        pending = {records:new Map(), timer:0};
        pendingExecutionRendersByStream.set(stream, pending);
        pending.timer = setTimeout(function () { flushPendingExecutionRenders(stream); }, 250);
    }
    pending.records.set(String(record.execution_id), {ctx:ctx, row:row, record:record, sessionId:sessionId});
}

function invalidateExecutionRowIndex(stream) {
    if (stream) executionRowsByStream.delete(stream);
}

function executionRowIndexForStream(stream) {
    var rows = executionRowsByStream.get(stream);
    if (!rows) {
        rows = new Map();
        stream.querySelectorAll('[data-execution-id]').forEach(function (row) {
            var id = String(row.dataset.executionId || '');
            // Interaction cards can repeat their enclosing execution row's id.
            // Preserve the first DOM match, as the previous renderer did.
            if (id && !rows.has(id)) rows.set(id, row);
        });
        executionRowsByStream.set(stream, rows);
    }
    return rows;
}

function findIndexedExecutionRow(stream, executionId) {
    var rows = executionRowIndexForStream(stream);
    var id = String(executionId);
    var row = rows.get(id);
    if (row && (row.dataset.executionId !== id || !stream.contains(row))) {
        // A history edit may replace the node while retaining its identity.
        // Reindex once at that boundary to find the replacement and release
        // removed rows, rather than creating a duplicate execution row.
        invalidateExecutionRowIndex(stream);
        return executionRowIndexForStream(stream).get(id) || null;
    }
    return row || null;
}

function findExecutionProcessGroup(stream, groupId, runId) {
    if (!stream) return null;
    // Observe structural boundaries rather than scanning every historical
    // group for each token. takeRecords also handles synchronous prepend,
    // replacement and metadata changes before the observer callback runs.
    var cache = findExecutionProcessGroup.indexes;
    if (!cache) cache = findExecutionProcessGroup.indexes = new WeakMap();
    var index = cache.get(stream);
    function changed(records) {
        return records.some(function (record) {
            if (record.type === 'attributes') {
                var isGroup = record.target.matches('.process-aggregate');
                if (record.attributeName === 'class') {
                    return /(?:^|\s)process-aggregate(?:\s|$)/.test(record.oldValue || '') !== isGroup;
                }
                return isGroup;
            }
            return Array.from(record.addedNodes).concat(Array.from(record.removedNodes)).some(function (node) {
                return node.nodeType === 1 && (node.matches('.process-aggregate') || node.querySelector('.process-aggregate'));
            });
        });
    }
    if (!index) {
        index = {dirty:true, byGroup:new Map(), byRun:new Map(), observer:null};
        if (typeof MutationObserver === 'function' && stream.nodeType) {
            index.observer = new MutationObserver(function (records) {
                if (changed(records)) index.dirty = true;
            });
            index.observer.observe(stream, {childList:true, subtree:true, attributes:true, attributeOldValue:true,
                attributeFilter:['data-process-group-id', 'data-process-run-id', 'data-proc-ended-at', 'class']});
            cache.set(stream, index);
        }
    }
    if (index.observer && changed(index.observer.takeRecords())) index.dirty = true;
    if (index.dirty) {
        index.byGroup.clear(); index.byRun.clear();
        Array.from(stream.querySelectorAll('.process-aggregate')).forEach(function (group) {
            if (group.dataset.processGroupId) index.byGroup.set(String(group.dataset.processGroupId), group);
            if (group.dataset.processRunId && !group.dataset.procEndedAt) index.byRun.set(String(group.dataset.processRunId), group);
        });
        index.dirty = false;
    }
    if (groupId) return index.byGroup.get(String(groupId)) || null;
    if (runId) return index.byRun.get(String(runId)) || null;
    var users = Array.from(stream.querySelectorAll('.msg-wrap--user[data-runtime-seq]'));
    var latest = users[users.length - 1];
    if (latest) return findExecutionProcessGroup(stream, 'turn:' + latest.dataset.runtimeSeq, '');
    return null;
}

function selectExecutionProcessGroup(ctx, groupId) {
    if (!ctx || !ctx.stream || !groupId) return;
    ctx.processGroupId = String(groupId);
    var existing = findExecutionProcessGroup(ctx.stream, ctx.processGroupId, '');
    if (existing) ctx.currentProcessGroup = existing;
    else if (ctx.currentProcessGroup && !ctx.currentProcessGroup.dataset.processGroupId) ctx.currentProcessGroup.dataset.processGroupId = ctx.processGroupId;
    else if (ctx.currentProcessGroup && ctx.currentProcessGroup.dataset.processGroupId !== ctx.processGroupId) ctx.currentProcessGroup = null;
}

function mergeAdjacentExecutionGroups(stream) {
    if (!stream || !stream.children) return;
    var previous = null;
    Array.from(stream.children).forEach(function (node) {
        if (!node.classList.contains('process-aggregate')) { previous = null; return; }
        if (previous && node.dataset.processGroupId && node.dataset.processGroupId === previous.dataset.processGroupId) {
            var from = node.querySelector('.process-aggregate-body');
            var target = previous.querySelector('.process-aggregate-body');
            if (from && target) Array.from(from.children).forEach(function (row) {
                unregisterProcessAggregateRow(row);
                target.appendChild(row);
                registerProcessAggregateRow(previous, row);
            });
            // Row counts remain authoritative after two run summaries merge.
            delete previous.dataset.procToolCalls;
            delete previous.dataset.procReactLoops;
            if (node.dataset.procStartedAt) previous.dataset.procStartedAt = String(Math.min(
                Number(previous.dataset.procStartedAt || node.dataset.procStartedAt), Number(node.dataset.procStartedAt)));
            if (node.dataset.procEndedAt) previous.dataset.procEndedAt = String(Math.max(
                Number(previous.dataset.procEndedAt || 0), Number(node.dataset.procEndedAt)));
            if (node.dataset.procDurationMs) previous.dataset.procDurationMs = String(
                Number(previous.dataset.procDurationMs || 0) + Number(node.dataset.procDurationMs));
            if (node.dataset.procToolFails) previous.dataset.procToolFails = String(
                Number(previous.dataset.procToolFails || 0) + Number(node.dataset.procToolFails));
            if (typeof smoothFollowController !== 'undefined' && from) smoothFollowController.cancel(from);
            if (target) { delete target._reactOrderTailKey; delete target._executionOrderTailSeq; }
            node.remove();
            refreshProcessAggregateStats(previous);
        } else previous = node;
    });
}

function updateExecutionRecord(sessionId, update) {
    var sid = String(sessionId || '');
    var records = executionRecordsBySession.get(sid);
    if (!records) { records = new Map(); executionRecordsBySession.set(sid, records); }
    var id = String(update.execution_id || '');
    if (!id) return null;
    var prior = records.get(id) || {};
    if (update.last_runtime_seq && Number(update.last_runtime_seq) <= Number(prior.last_runtime_seq || 0)) return prior;
    var row = Object.assign({}, prior);
    Object.keys(update).forEach(function (key) {
        // Partial stream frames omit metadata. Keep the name/arguments/group
        // from the recovered record instead of replacing them with undefined.
        if (update[key] !== undefined) row[key] = update[key];
    });
    if (!Number(row.first_runtime_seq) && Number(update.last_runtime_seq) > 0) row.first_runtime_seq = Number(update.last_runtime_seq);
    [['text_delta', 'content'], ['name_delta', 'tool'], ['arguments_delta', 'arguments_raw'], ['output_delta', 'output']].forEach(function (pair) {
        if (Object.prototype.hasOwnProperty.call(update, pair[0])) row[pair[1]] = String(prior[pair[1]] || '') + String(update[pair[0]] || '');
        delete row[pair[0]];
    });
    if (['completed','failed','timed_out','interrupted','unknown'].indexOf(prior.status) >= 0
        && ['completed','failed','timed_out','interrupted','unknown'].indexOf(update.status) < 0) row.status = prior.status;
    else if (update.status === 'generating' && prior.status && prior.status !== 'generating') row.status = prior.status;
    records.set(id, row);
    return row;
}

function renderExecutionRecord(ctx, record, sessionId, opts) {
    if (!ctx || !ctx.stream || !record || !record.execution_id) return;
    opts = opts || {};
    if (record.kind === 'continuation') return;
    var row = findIndexedExecutionRow(ctx.stream, record.execution_id);
    var runtimeSeq = Number(record.last_runtime_seq || 0);
    var hasContent = record.kind === 'tool'
        ? !!(record.tool || record.arguments_raw || record.args || record.command_preview || record.output || record.result)
        : !!record.content;
    var hasRenderableProgress = hasContent || (record.kind === 'tool' && !!record.status && record.status !== 'generating');
    var rowIsHistorical = !!(row && row.dataset.reactGeneration != null && Number(row.dataset.reactGeneration) < reactGenerationForContext(ctx));
    // The journal replay and event bus can deliver the same token. Do not
    // rewrite its text or move the follow target a second time.
    if (row && runtimeSeq > 0 && row.dataset.executionRenderedSeq === String(runtimeSeq)
        && row.dataset.executionStatus === String(record.status || '') && !opts.snapshot) {
        if (hasRenderableProgress && !rowIsHistorical && !replayingMessages) removeTemporaryStatus(ctx);
        return;
    }
    var background = ctx.stream.classList && ctx.stream.classList.contains('is-offscreen');
    if (!opts.backgroundFlush && typeof flushPendingExecutionRenders === 'function') {
        // The reducer already owns every delta. Only coalesce presentation of
        // existing text rows; new rows and state transitions remain barriers.
        if (row && background && (opts.smoothText || opts.backgroundText) && !opts.snapshot && !replayingMessages
            && (record.status === 'generating' || (record.kind === 'tool' && record.status === 'running'
                && row.dataset.executionStatus === 'running'))
            && (record.kind !== 'tool' || String(row.dataset.toolCallId || '') === String(record.tool_call_id || ''))
            && ['reasoning','response','tool'].indexOf(record.kind) >= 0) {
            if (hasRenderableProgress && !rowIsHistorical) removeTemporaryStatus(ctx);
            queueBackgroundExecutionRender(ctx, row, record, sessionId);
            return;
        }
        flushPendingExecutionRenders(ctx.stream);
    }
    var generation = typeof syncRenderContextRunScope === 'function'
        ? syncRenderContextRunScope(ctx, record) : reactGenerationForContext(ctx);
    var executionGenerations = ctx.reactGenerationsByExecutionId || (ctx.reactGenerationsByExecutionId = new Map());
    var executionId = String(record.execution_id);
    if (row && row.dataset.reactGeneration != null) generation = Number(row.dataset.reactGeneration);
    else if (executionGenerations.has(executionId)) generation = executionGenerations.get(executionId);
    else executionGenerations.set(executionId, generation);
    if (record.run_id && String(ctx.runId || '') === String(record.run_id)
        && generation > reactGenerationForContext(ctx)) {
        ctx.reactGeneration = generation;
        if (ctx.reactGenerationsByRunId) ctx.reactGenerationsByRunId.set(String(record.run_id), generation);
    }
    var historicalRun = generation < reactGenerationForContext(ctx);
    if (historicalRun) {
        ctx = Object.assign({}, ctx, {runId:record.run_id, reactGeneration:generation});
    }
    selectExecutionProcessGroup(ctx, record.process_group_id);
    // Live deltas and durable replay share this entry point. Clear the wait
    // placeholder once this execution has real content or a non-generating state.
    if (hasRenderableProgress && !historicalRun && !replayingMessages) removeTemporaryStatus(ctx);
    if (!row && record.tool_call_id) {
        row = findToolCallRow(ctx, String(record.tool_call_id));
        if (row && row.dataset.executionId && row.dataset.executionId !== String(record.execution_id)) row = null;
    }
    var labels = {waiting_approval:'等待审批', waiting_input:'等待回答', background:'已转入后台，继续执行', interrupted:'已中断', unknown:'执行状态未知', timed_out:'已超时', failed:'执行失败'};
    var text = String(record.content || '');
    if (record.kind === 'tool') {
        var isExecuting = record.status === 'waiting_execution' || record.status === 'running';
        text = record.status === 'generating'
            ? formatToolDraftLine(record.tool, record.arguments_raw)
            : isExecuting ? String(record.command_preview || '')
            : record.command_preview || String(record.tool || '工具') + '(' + (record.arguments_raw || JSON.stringify(record.args || {})) + ')';
        var result = record.background_job_id
            ? '[已转为后台任务] ' + record.background_job_id
            : String(record.result || '');
        var output = String(record.output || '');
        if (output && result.indexOf(output) < 0) text += '\n实时输出\n' + output;
        if (result) text += '\n' + result;
        if (isExecuting) text = formatToolPendingLine(record.tool, record.args, text);
    }
    if (labels[record.status]) text += '\n[' + labels[record.status] + ']';
    if (record.kind === 'tool' && !record.background_job_id && record.background_execution && record.status === 'completed') {
        text += '\n[后台执行完成]';
    }
    // Animate live text only. History and recovery snapshots install their
    // authoritative body immediately, without replaying old typing animations.
    var smoothText = opts.smoothText === true && record.status === 'generating'
        && (record.kind === 'reasoning' || record.kind === 'response' || record.kind === 'tool')
        && !replayingMessages && !historicalRun && !background && ctx.llm
        && typeof isSmoothStreamActive === 'function' && isSmoothStreamActive();
    var attachInteractions = !row || !row.dataset.executionId
        || row.dataset.toolCallId !== String(record.tool_call_id || '') || opts.snapshot;
    if (!row) {
        var type = record.kind === 'tool' ? 'tool-call' : record.kind === 'reasoning' ? 'llm-reasoning' : 'llm-response';
        var sc = createProcessFeedRow(ctx, type, smoothText ? '' : text, {reactIter:record.react_iter,
            reactGeneration:generation, runId:record.run_id, streaming:record.status === 'generating',
            firstRuntimeSeq:record.first_runtime_seq,
            historyHydrate:historicalRun, suppressFollow:historicalRun,
            keepTemporaryStatus:!hasRenderableProgress}, sessionId, record.tool_call_id || '');
        row = sc && sc.closest ? sc.closest('.feed-item') : null;
    }
    if (!row) return;
    discardPendingToolRowRender(ctx, row);
    row.dataset.executionId = String(record.execution_id);
    executionRowIndexForStream(ctx.stream).set(row.dataset.executionId, row);
    row.dataset.executionStatus = String(record.status || '');
    row.dataset.executionRenderedSeq = String(runtimeSeq);
    if (Number(record.first_runtime_seq) > 0) row.dataset.executionFirstSeq = String(record.first_runtime_seq);
    if (record.run_id) row.dataset.runId = String(record.run_id);
    if (record.react_iter != null) row.dataset.reactIter = String(record.react_iter);
    if (record.kind === 'response' && !smoothText) row._processBriefRawText = String(record.content || '');
    if (row.dataset.reactGeneration == null) row.dataset.reactGeneration = String(generation);
    if (record.tool_call_id) {
        row.dataset.toolCallId = String(record.tool_call_id);
        rememberToolStreamRow(ctx, row, '', record.tool_call_id);
    }
    row.removeAttribute('data-llm-live-row');
    row.removeAttribute('data-tool-draft-key');
    row.removeAttribute('data-tool-pending');
    row.dataset.eventCommitted = '1';
    var scroller = row.querySelector('.feed-chunk-scroller');
    // Completed records and recovery snapshots use the same blank-line policy as live reveals.
    var uiText = record.kind === 'tool' ? text : trimSurroundingBlankLines(text);
    if (scroller && smoothText) {
        if (record.kind === 'tool') queueToolCallLlmReveal(ctx, scroller, record.tool, record.arguments_raw, sessionId);
        else queueExecutionLlmReveal(ctx, scroller, text, record.kind, sessionId);
    } else {
        if (ctx.llm && ctx.llm.llmExecutionReveals) cancelExecutionLlmReveal(ctx, scroller);
        if (scroller && record.kind === 'tool' && record.status === 'generating') {
            writeToolCallLlmText(scroller, record.tool, record.arguments_raw);
        } else {
            if (scroller && record.kind !== 'tool') scroller._llmRawText = text;
            if (scroller && record.kind === 'tool' && typeof setUiRuntimeText === 'function') setUiRuntimeText(scroller, uiText);
            else if (scroller && scroller.textContent !== uiText) scroller.textContent = uiText;
        }
    }
    var chunk = row.querySelector('.feed-chunk');
    if (chunk) { chunk.classList.toggle('is-streaming', record.status === 'generating'); refreshFeedChunkOverflow(chunk); }
    // New cards attach through the interaction renderer itself. Reattach on
    // row creation/recovery, not for every text/output delta on the same row.
    if (attachInteractions && typeof attachHumanInteractionCardsForToolCall === 'function' && record.tool_call_id) attachHumanInteractionCardsForToolCall(ctx.stream, record.tool_call_id);
    if (typeof renderDurableAttachmentImages === 'function') renderDurableAttachmentImages(row, record.attachments || []);
    var owner = row.closest && row.closest('.process-aggregate');
    if (owner) { unregisterProcessAggregateRow(row); registerProcessAggregateRow(owner, row); }
    if (record.kind === 'tool' && record.ui_committed) {
        row._toolCallEvent = {type:'tool_call', tool:record.tool, args:record.args, tool_call_id:record.tool_call_id,
            run_id:record.run_id, react_iter:record.react_iter, stream_seq:record.stream_seq,
            execution_id:record.execution_id, process_group_id:record.process_group_id,
            result:record.result, execution_status:record.status, attachments:record.attachments || [],
            /* Plugin-owned UI metadata (change review rows). The execution journal
               carries it so chat extensions see changes on live updates and replay. */
            ui:record.ui};
        if (typeof autoCollapseToolRowAfterResult === 'function') autoCollapseToolRowAfterResult(row);
        if (typeof document !== 'undefined' && typeof CustomEvent !== 'undefined'
            && row.dataset.executionNotifiedSeq !== String(record.last_runtime_seq || '')) {
            row.dataset.executionNotifiedSeq = String(record.last_runtime_seq || '');
            document.dispatchEvent(new CustomEvent('myagent:tool-call-rendered', {detail:{
                event:row._toolCallEvent, row:row, aggregate:owner, sessionId:sessionId,
                rootSessionId:rootSessionIdForRenderedNode(row, sessionId)}}));
        }
    }
    if (record.kind === 'reasoning' && record.status !== 'generating' && typeof autoCollapseLlmReasoningRow === 'function') autoCollapseLlmReasoningRow(row);
    if (ctx.currentProcessGroup) refreshAggregateStatsSmart(ctx.currentProcessGroup);
    if (!replayingMessages && !historicalRun) scrollContentAreaIfFollow(ctx, sessionId, 'text');
}

function renderExecutionEvent(ctx, event, sessionId) {
    if (!event || !event.execution_id) return false;
    var type = String(event.type || '');
    var category = type.indexOf('tool_') === 0 ? 'tool' : type.indexOf('reasoning') >= 0 ? 'reasoning' : 'response';
    var update = {execution_id:event.execution_id, process_group_id:event.process_group_id,
        kind:category, run_id:event.run_id, react_iter:event.react_iter, stream_seq:event.stream_seq,
        last_runtime_seq:event.execution_runtime_seq};
    if (event.background_job_id) update.background_job_id = event.background_job_id;
    if (type === 'tool_call_delta') Object.assign(update, event.replayed_snapshot
        ? {status:'generating', tool_call_id:event.id, tool:event.name_delta || '', arguments_raw:event.arguments_delta || ''}
        : {status:'generating', tool_call_id:event.id, name_delta:event.name_delta || '', arguments_delta:event.arguments_delta || ''});
    else if (type === 'tool_command_delta') Object.assign(update, {status:'running', output_delta:event.delta || '', tool_call_id:event.tool_call_id});
    else if (type === 'tool_pending') Object.assign(update, {status:'waiting_execution', tool:event.tool, args:event.args, command_preview:event.command_preview, tool_call_id:event.tool_call_id});
    else if (type === 'tool_execution_state') {
        Object.assign(update, {status:event.status, tool_call_id:event.tool_call_id});
        ['tool', 'args', 'command_preview', 'result', 'stdout', 'stderr', 'process_state', 'exit_code', 'duration_ms', 'executed'].forEach(function (key) {
            if (event[key] !== undefined && event[key] !== null) update[key] = event[key];
        });
    }
    else if (type === 'tool_call') Object.assign(update, {status:event.execution_status || (event.status && event.status.timed_out ? 'timed_out' : event.status && event.status.ok === false ? 'failed' : 'completed'), tool:event.tool, args:event.args, result:event.result || event.raw_content, command_preview:event.command_preview, tool_call_id:event.tool_call_id, attachments:event.attachments || [], background_execution:!!event.background_execution, ui_committed:true}, event.ui ? {ui:event.ui} : null);
    else if (type === 'llm_reasoning_delta' || type === 'llm_response_delta') Object.assign(update, {status:'generating'},
        event.replayed_snapshot ? {content:event.delta || ''} : {text_delta:event.delta || ''});
    else if (type === 'llm_reasoning' || type === 'llm_response') Object.assign(update, {status:event.execution_status || 'completed', content:event.content || '', ui_committed:true});
    else return false;
    renderExecutionRecord(ctx, updateExecutionRecord(sessionId, update), sessionId, {
        smoothText: !event.replayed_snapshot && (type === 'llm_reasoning_delta' || type === 'llm_response_delta' || type === 'tool_call_delta'),
        backgroundText: !event.replayed_snapshot && type === 'tool_command_delta',
        snapshot: !!event.replayed_snapshot,
    });
    return true;
}

function processGroupTurnStartedAt(ctx) {
    if (!ctx || !ctx.stream) return '';
    var groupId = String(ctx.processGroupId || '');
    // Post-final continuation groups do not begin with a user turn.
    if (groupId && groupId.indexOf('turn:') !== 0) return '';
    var turnSeq = groupId ? groupId.slice(5) : '';
    var users = Array.from(ctx.stream.querySelectorAll('.msg-wrap--user'));
    var anchor = users.reverse().find(function (user) {
        if (turnSeq) return user.getAttribute('data-runtime-seq') === turnSeq;
        if (Number.isFinite(Number(ctx.lastUserEventIndex)) && Number(ctx.lastUserEventIndex) >= 0) {
            return user.getAttribute('data-event-index') === String(ctx.lastUserEventIndex);
        }
        return true;
    });
    var startedAt = anchor && anchor.getAttribute('data-created-at');
    return startedAt && Number.isFinite(Date.parse(startedAt)) ? startedAt : '';
}

function ensureProcessGroup(ctx) {
    if (!ctx || !ctx.stream) return null;
    /* DocumentFragment 或未挂上 document 的节点 isConnected 为 false；回放或「加载更早消息」预挂载时需保留同一执行过程框 */
    if (ctx.currentProcessGroup && !ctx.currentProcessGroup.isConnected && !replayingMessages) ctx.currentProcessGroup = null;
    if (ctx.processGroupId) {
        var identified = findExecutionProcessGroup(ctx.stream, ctx.processGroupId, '');
        if (identified) ctx.currentProcessGroup = identified;
        else if (ctx.currentProcessGroup && ctx.currentProcessGroup.dataset.processGroupId
            && ctx.currentProcessGroup.dataset.processGroupId !== String(ctx.processGroupId)) ctx.currentProcessGroup = null;
    }
    if (ctx.currentProcessGroup) return ctx.currentProcessGroup;
    var last = ctx.stream.lastElementChild;
    if (last && last.classList.contains('process-aggregate') && (!ctx.processGroupId || last.dataset.processGroupId === ctx.processGroupId)) {
        ctx.currentProcessGroup = last;
        return last;
    }
    stripWelcome(ctx);
    const wrap = document.createElement('div');
    wrap.className = 'process-aggregate';
    if (ctx.processGroupId) wrap.dataset.processGroupId = String(ctx.processGroupId);
    if (ctx.runId) wrap.dataset.processRunId = String(ctx.runId);
    var turnStartedAt = processGroupTurnStartedAt(ctx);
    if (turnStartedAt) wrap.dataset.procTurnStartedAt = turnStartedAt;
    var replayCollapsed = !!replayingMessages;
    if (replayCollapsed) wrap.classList.add('is-collapsed');
    if (!replayingMessages) wrap.classList.add('is-running');
    wrap.innerHTML = '<div class="process-aggregate-top" role="button" tabindex="0" aria-expanded="' + (replayCollapsed ? 'false' : 'true') + '">'
        + '<div class="process-aggregate-top-line">'
        + '<span class="process-aggregate-title-wrap">'
        + '<span class="process-aggregate-title">执行过程</span>'
        + '<span class="process-aggregate-stats" aria-live="polite"></span>'
        + '</span>'
        + '<span class="process-chev" aria-hidden="true">▼</span></div>'
        + '<div class="process-aggregate-brief"></div></div>'
        + '<div class="process-aggregate-body"></div>'
        + '<button type="button" class="process-aggregate-resize" aria-label="展开执行过程高度" aria-expanded="false" data-ui-tip="展开执行过程高度" hidden>'
        + '<span class="ms-icon process-aggregate-chevron" aria-hidden="true" data-i18n-skip="1" data-icon="keyboard_arrow_up"></span></button>';
    if (!replayingMessages) {
        if (turnStartedAt || ctx.runStartedAt) applyRunStartedAtToProcessGroup(wrap, ctx.runStartedAt);
        else {
            wrap.dataset.procStartedAt = String(procNow());
        }
    }
    delete wrap.dataset.maxReactIter;
    (ctx.stream || chatContainer).appendChild(wrap);
    if (ctx.processGroupId) {
        var parts = ctx.processGroupId.split(':');
        var anchor = Array.from(ctx.stream.children).find(function (node) {
            return node.getAttribute && node.getAttribute('data-runtime-seq') === parts[1]
                && node.classList.contains(parts[0] === 'turn' ? 'msg-wrap--user' : 'msg-wrap--assistant');
        });
        if (anchor) ctx.stream.insertBefore(wrap, anchor.nextElementSibling);
    }
    bindProcessAggregate(wrap);
    ctx.currentProcessGroup = wrap;
    refreshProcessAggregateStats(wrap);
    if (processAggregateNeedsLiveStats(wrap)) scheduleLiveProcessAggregateStats();
    return wrap;
}

function renderRunFailure(ctx, event, sessionId) {
    if (!ctx || !event || event.type !== 'run_failed') return;
    var runId = String(event.run_id || event.runId || ctx.runId || '');
    var group = ctx.currentProcessGroup || ensureProcessGroup(ctx);
    if (!group) return;
    if (group.dataset.runFailureId === runId && group.classList.contains('is-failed')) return;
    group.dataset.runFailureId = runId;
    group.classList.add('is-failed');
    var error = String(event.error || '执行异常中断，请重试。');
    var title = group.querySelector('.process-aggregate-title');
    if (title) {
        title.textContent = '执行失败';
        title.title = error;
    }
    appendLog(ctx, '本轮执行失败：' + error, 'error-log', sessionId);
}

function sealProcessGroup(ctx) {
    if (!ctx) return;
    removeTemporaryStatus(ctx);
    if (ctx.stream && ctx.processGroupId) {
        Array.from(ctx.stream.querySelectorAll('.process-aggregate')).forEach(function (group) {
            if (group.dataset.processGroupId !== String(ctx.processGroupId)) return;
            group.classList.remove('is-running');
            if (group.dataset.procStartedAt && !group.dataset.procEndedAt) group.dataset.procEndedAt = String(procNow());
            refreshProcessAggregateStats(group);
        });
        if (!ctx.currentProcessGroup || !ctx.currentProcessGroup.isConnected) {
            ctx.currentProcessGroup = findExecutionProcessGroup(ctx.stream, ctx.processGroupId, '');
        }
    }
    if (!ctx.currentProcessGroup) return;
    const agg = ctx.currentProcessGroup;
    // Release the nested follower before the context loses its process group.
    // A final message is a later sibling, so last-of-type cannot recover it.
    if (typeof smoothFollowController !== 'undefined') {
        smoothFollowController.cancel(agg.querySelector('.process-aggregate-body'));
    }
    if (agg.isConnected && !discardEmptyTemporaryProcessGroup(agg, ctx)) {
        agg.classList.remove('is-running');
        updateProcessBrief(agg);
        if (agg.dataset.procStartedAt) agg.dataset.procEndedAt = String(procNow());
        refreshProcessAggregateStats(agg);
        if (!refreshLiveProcessAggregateStats()) stopLiveProcessAggregateStats();
    }
    ctx.currentProcessGroup = null;
    ctx.progressScrollers = {};
    resetKeyContextStreamFilter(ctx);
    finalizeProgressStreamChunks(ctx);
}

function getProcessBody(ctx) {
    const w = ensureProcessGroup(ctx);
    if (!w) return null;
    return w.querySelector('.process-aggregate-body');
}

function getExistingProcessBody(ctx) {
    if (!ctx) return null;
    var current = ctx.currentProcessGroup;
    if (!current || !current.isConnected) return null;
    return current.querySelector('.process-aggregate-body');
}

function autoResizeTextarea() {
    messageInput.style.height = 'auto';
    // An empty composer uses rows="1"; placeholder layout must not size it.
    if (messageInput.value) {
        messageInput.style.height = Math.min(messageInput.scrollHeight, Math.floor(window.innerHeight * 0.5)) + 'px';
    }
    repinStreamScrollAfterComposerResize();
}

/** 输入框增高会压缩工作区高度；若正在跟随底部，立即把聊天区/执行过程区重新钉到底部，避免与流式滚动互相拉扯。 */
function repinStreamScrollAfterComposerResize() {
    if (!liveAutoFollow || !chatContainer) return;
    if (typeof setScrollTopImmediate === 'function') {
        setScrollTopImmediate(chatContainer, chatContainer.scrollHeight);
    }
    var pb = typeof getProcessBodyElForCurrentRun === 'function' ? getProcessBodyElForCurrentRun() : null;
    if (pb) pb.scrollTop = pb.scrollHeight;
}
function syncComposerInputState() {
    rewriteInputWorkspacePaths();
    autoResizeTextarea();
    if (hasSendableText(messageInput.value)) recentComposerQueuedFollowup = null;
    persistInputDraft(currentSessionId, messageInput.value);
    if (typeof setSendButtonState === 'function') setSendButtonState();
}
messageInput.addEventListener('input', syncComposerInputState);
messageInput.addEventListener('blur', function () {
    recentComposerQueuedFollowup = null;
});
autoResizeTextarea();
refreshInputPathChips();

function escapeHtml(str) {
    if (!str) return '';
    return str.replace(/[&<>]/g, function(m) {
        if (m === '&') return '&amp;';
        if (m === '<') return '&lt;';
        if (m === '>') return '&gt;';
        return m;
    });
}

function escapeHtmlAttr(str) {
    return escapeHtml(String(str || '')).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function scrollToBottom(opts) {
    opts = opts || {};
    if (!chatContainer) return;
    cancelSmoothStreamFollowForHistoryLoad();
    if (opts.smooth && typeof chatContainer.scrollTo === 'function') {
        chatContainer.scrollTo({ top: chatContainer.scrollHeight, behavior: 'smooth' });
        return;
    }
    setScrollTopImmediate(chatContainer, chatContainer.scrollHeight);
    var scrollEpoch = switchSessionEpoch;
    var placedTop = chatContainer.scrollTop;
    requestAnimationFrame(function () {
        if (!chatContainer || scrollEpoch !== switchSessionEpoch) return;
        // Let deliberate reader movement win over this layout correction.
        if (Math.abs(chatContainer.scrollTop - placedTop) > 2) return;
        setScrollTopImmediate(chatContainer, chatContainer.scrollHeight);
    });
}

// 滚动位置存储
const LS_SCROLL_POSITION_PREFIX = 'myagent-scroll-';
const LS_SCROLL_ANCHOR_PREFIX = 'myagent-scroll-anchor-';
const LS_SCROLL_ANCHOR_OFFSET_PREFIX = 'myagent-scroll-anchor-offset-';

function getScrollPositionKey(sessionId) {
    return LS_SCROLL_POSITION_PREFIX + sessionId;
}

function getScrollAnchorKey(sessionId) {
    return LS_SCROLL_ANCHOR_PREFIX + sessionId;
}

function getScrollAnchorOffsetKey(sessionId) {
    return LS_SCROLL_ANCHOR_OFFSET_PREFIX + sessionId;
}

function saveScrollPosition(sessionId, scrollTop) {
    if (!sessionId) return;
    try {
        localStorage.setItem(getScrollPositionKey(sessionId), String(Math.round(scrollTop)));
    } catch (e) { /* ignore */ }
}

function saveScrollAnchorPosition(sessionId) {
    if (!chatContainer || !sessionId) return;
    try {
        if (isNearBottom(chatContainer, STREAM_CHAT_NEAR_BOTTOM_PX)) {
            localStorage.removeItem(getScrollAnchorKey(sessionId));
            localStorage.removeItem(getScrollAnchorOffsetKey(sessionId));
            return;
        }
        var rect = chatContainer.getBoundingClientRect();
        var wraps = chatContainer.querySelectorAll('.msg-wrap--user[data-event-index]');
        var best = null;
        var bestWrap = null;
        for (var i = 0; i < wraps.length; i += 1) {
            var wr = wraps[i];
            var ei = Number(wr.getAttribute('data-event-index'));
            if (!Number.isFinite(ei)) continue;
            var top = wr.getBoundingClientRect().top;
            if (top <= rect.top + 8) {
                best = ei;
                bestWrap = wr;
            }
            else if (best == null) {
                best = ei;
                bestWrap = wr;
                break;
            }
        }
        if (best != null && bestWrap) {
            localStorage.setItem(getScrollAnchorKey(sessionId), String(best));
            localStorage.setItem(
                getScrollAnchorOffsetKey(sessionId),
                String(Math.round(bestWrap.getBoundingClientRect().top - rect.top))
            );
        } else {
            localStorage.removeItem(getScrollAnchorKey(sessionId));
            localStorage.removeItem(getScrollAnchorOffsetKey(sessionId));
        }
    } catch (e) { /* ignore */ }
}

function getSavedScrollAnchorPosition(sessionId) {
    if (!sessionId) return null;
    try {
        var saved = localStorage.getItem(getScrollAnchorKey(sessionId));
        if (saved == null || saved === '') return null;
        var n = Number(saved);
        return Number.isFinite(n) ? n : null;
    } catch (e) { return null; }
}

function getSavedScrollAnchorOffset(sessionId) {
    if (!sessionId) return null;
    try {
        var saved = localStorage.getItem(getScrollAnchorOffsetKey(sessionId));
        if (saved == null || saved === '') return null;
        var n = Number(saved);
        return Number.isFinite(n) ? n : null;
    } catch (e) { return null; }
}

function getSavedScrollPosition(sessionId) {
    if (!sessionId) return null;
    try {
        var saved = localStorage.getItem(getScrollPositionKey(sessionId));
        return saved ? parseInt(saved, 10) : null;
    } catch (e) { return null; }
}

function saveChatScrollForSession(sid) {
    if (!chatContainer || !sid) return;
    saveScrollPosition(sid, chatContainer.scrollTop);
    saveScrollAnchorPosition(sid);
}

function clampChatScrollTop(y) {
    if (!chatContainer) return 0;
    const max = Math.max(0, chatContainer.scrollHeight - chatContainer.clientHeight);
    return Math.min(Math.max(0, y), max);
}

var historySmoothScrollSessionId = '';
var historyEntryScrollCancel = null;

function beginHistorySmoothScroll(sessionId) {
    endHistorySmoothScroll();
    if (typeof cancelSmoothStreamFollowForHistoryLoad === 'function') {
        cancelSmoothStreamFollowForHistoryLoad();
    }
    historySmoothScrollSessionId = String(sessionId || '');
}

function endHistorySmoothScroll(sessionId) {
    var sid = String(sessionId || '');
    if (!sid || historySmoothScrollSessionId === sid) {
        if (historyEntryScrollCancel) historyEntryScrollCancel();
        historySmoothScrollSessionId = '';
    }
}

function isHistorySmoothScrollActive() {
    return !!(
        historySmoothScrollSessionId
        && historySmoothScrollSessionId === String(currentSessionId || '')
    );
}

function startHistoryEntryScroll(sessionId) {
    beginHistorySmoothScroll(sessionId);
    var port = chatContainer, epoch = switchSessionEpoch;
    var bottom = Math.max(0, port.scrollHeight - port.clientHeight);
    if (bottom <= 0 || document.visibilityState === 'hidden'
        || (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches)) {
        setScrollTopImmediate(port, bottom);
        endHistorySmoothScroll(sessionId);
        return;
    }
    // Start near the latest result. A long transcript must not turn into a
    // multi-second flight from its first message, or delay usable history.
    var distance = Math.min(bottom, 320, port.clientHeight * 0.55);
    var startedAt = performance.now(), raf = 0, stopped = false;
    var inputs = ['wheel', 'touchstart', 'pointerdown', 'keydown'];
    function stop() {
        if (stopped) return;
        stopped = true;
        if (raf) cancelAnimationFrame(raf);
        inputs.forEach(function (name) { port.removeEventListener(name, stop); });
        if (historyEntryScrollCancel === stop) {
            historyEntryScrollCancel = null;
            historySmoothScrollSessionId = '';
        }
    }
    function step(now) {
        if (stopped) return;
        if (epoch !== switchSessionEpoch || sessionId !== currentSessionId || port !== chatContainer) {
            stop();
            return;
        }
        var progress = Math.min(1, Math.max(0, (now - startedAt) / 260));
        var target = Math.max(0, port.scrollHeight - port.clientHeight);
        if (isSessionRunning(sessionId) || (typeof isServerStreamActive === 'function' && isServerStreamActive(sessionId))) {
            setScrollTopImmediate(port, target);
            stop();
            return;
        }
        setScrollTopImmediate(port, target - distance * Math.pow(1 - progress, 3));
        if (progress >= 1) {
            if (typeof uiPerformance !== 'undefined') uiPerformance.sample(sessionId, 'history.entryAnimation', now - startedAt);
            stop();
        }
        else raf = requestAnimationFrame(step);
    }
    historyEntryScrollCancel = stop;
    inputs.forEach(function (name) { port.addEventListener(name, stop, { passive: true }); });
    setScrollTopImmediate(port, bottom - distance);
    raf = requestAnimationFrame(step);
}

/**
 * @param {string} sessionId
 * @param {'saved-or-bottom'|'saved-smooth-or-bottom'|'bottom'|'smooth-bottom'|'entry-bottom'} mode
 */
function applyChatScrollAfterHistoryLoad(sessionId, mode) {
    if (!chatContainer || !sessionId) return;
    if (mode === 'smooth-bottom') beginHistorySmoothScroll(sessionId);
    else endHistorySmoothScroll();
    var running = isSessionRunning(sessionId)
        || (typeof isServerStreamActive === 'function' && isServerStreamActive(sessionId));

    // Running sessions always show the newest generated content.
    if (running) {
        endHistorySmoothScroll(sessionId);
        if (typeof scrollCurrentRunningProcessToBottom === 'function') {
            scrollCurrentRunningProcessToBottom(sessionId);
        }
        streamChatNearBottom = true;
        streamProcNearBottom = true;
        liveAutoFollow = true;
        scrollToBottom();
        return;
    }

    if (mode === 'entry-bottom') {
        streamChatNearBottom = true;
        streamProcNearBottom = true;
        liveAutoFollow = true;
        startHistoryEntryScroll(sessionId);
        return;
    }

    if (mode === 'saved-or-bottom' || mode === 'saved-smooth-or-bottom') {
        var smoothRestore = mode === 'saved-smooth-or-bottom';
        var savedPosition = getSavedScrollPosition(sessionId);
        var savedAnchor = getSavedScrollAnchorPosition(sessionId);
        var savedAnchorOffset = getSavedScrollAnchorOffset(sessionId);
        if (savedAnchor != null && typeof scrollToUserTurnOrLoadOlder === 'function') {
            requestAnimationFrame(function () {
                if (sessionId !== currentSessionId) return;
                void scrollToUserTurnOrLoadOlder(savedAnchor, {
                    silent: true,
                    allowFullReload: false,
                    maxOlderLoads: 2,
                    instant: !smoothRestore,
                    viewportOffset: savedAnchorOffset,
                }).then(function (ok) {
                    if (ok || sessionId !== currentSessionId || !chatContainer) return;
                    if (savedPosition !== null && Number.isFinite(Number(savedPosition))) {
                        var fallbackTop = clampChatScrollTop(Number(savedPosition));
                        if (smoothRestore && typeof chatContainer.scrollTo === 'function') {
                            chatContainer.scrollTo({ top: fallbackTop, behavior: 'smooth' });
                        } else {
                            setScrollTopImmediate(chatContainer, fallbackTop);
                        }
                        streamChatNearBottom = isNearBottom(chatContainer, STREAM_CHAT_NEAR_BOTTOM_PX);
                        liveAutoFollow = streamChatNearBottom;
                    } else {
                        scrollToBottom();
                    }
                });
            });
            streamChatNearBottom = false;
            streamProcNearBottom = true;
            liveAutoFollow = false;
            return;
        }
        if (savedPosition !== null && Number.isFinite(Number(savedPosition))) {
            var targetTop = clampChatScrollTop(Number(savedPosition));
            if (smoothRestore && typeof chatContainer.scrollTo === 'function') {
                chatContainer.scrollTo({ top: targetTop, behavior: 'smooth' });
            } else {
                setScrollTopImmediate(chatContainer, targetTop);
            }
            streamChatNearBottom = isNearBottom(chatContainer, STREAM_CHAT_NEAR_BOTTOM_PX);
            streamProcNearBottom = true;
            liveAutoFollow = streamChatNearBottom;
            return;
        }
    }
    
    streamChatNearBottom = true;
    streamProcNearBottom = true;
    liveAutoFollow = true;
    scrollToBottom({ smooth: mode === 'smooth-bottom' });
}

window.addEventListener('beforeunload', function () {
    saveChatScrollForSession(currentSessionId);
});
document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'hidden') saveChatScrollForSession(currentSessionId);
    else if (typeof reconcileRunStateFromServer === 'function') {
        void reconcileRunStateFromServer({ silent: true });
    }
    updateUiPresenceActive();
});

var uiPresenceToken = null;
var uiPresenceHeartbeatTimer = null;
function getUiPresenceToken() {
    if (uiPresenceToken) return uiPresenceToken;
    var KEY = 'myagent-ui-presence-token';
    try {
        var stored = sessionStorage.getItem(KEY);
        if (stored) {
            uiPresenceToken = stored;
            return stored;
        }
    } catch (e) { /* private mode / storage disabled */ }
    uiPresenceToken = 'ui-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
    try {
        sessionStorage.setItem(KEY, uiPresenceToken);
    } catch (e) { /* best effort */ }
    return uiPresenceToken;
}
function getUiPresenceActive() {
    return document.visibilityState === 'visible' && document.hasFocus();
}
function updateUiPresenceActive() {
    sendUiPresence('update');
}
function sendUiPresence(action) {
    var token = getUiPresenceToken();
    var payload = JSON.stringify({
        action: action,
        token: token,
        active: getUiPresenceActive(),
        desktop: !!window.sugarAgentDesktop,
        session_id: typeof currentSessionId === 'string' ? currentSessionId : ''
    });
    try {
        var blob = new Blob([payload], { type: 'application/json' });
        if (navigator.sendBeacon('/api/ui-presence', blob)) return;
    } catch (e) { /* fall through to keepalive fetch */ }
    try {
        fetch('/api/ui-presence', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: payload,
            keepalive: true,
            credentials: 'same-origin'
        }).catch(function () { /* page is closing; best effort */ });
    } catch (e) { /* ignore */ }
}
function registerUiPresence() {
    sendUiPresence('register');
    stopUiPresenceHeartbeat();
    uiPresenceHeartbeatTimer = setTimeout(registerUiPresence, 10000);
}
function stopUiPresenceHeartbeat() {
    if (uiPresenceHeartbeatTimer) {
        clearTimeout(uiPresenceHeartbeatTimer);
        uiPresenceHeartbeatTimer = null;
    }
}
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', registerUiPresence);
} else {
    registerUiPresence();
}
window.addEventListener('pagehide', function () {
    stopUiPresenceHeartbeat();
    sendUiPresence('unregister');
});
window.addEventListener('pageshow', function () {
    registerUiPresence();
    if (typeof reconcileRunStateFromServer === 'function') {
        void reconcileRunStateFromServer({ silent: true });
    }
});
window.addEventListener('focus', function () {
    if (typeof reconcileRunStateFromServer === 'function') {
        void reconcileRunStateFromServer({ silent: true });
    }
    updateUiPresenceActive();
});
window.addEventListener('blur', function () {
    updateUiPresenceActive();
});

// 「选择」= 已创建的工作目录下拉（session-management.js::renderWelcomeSessionDirectoryMenu），
// 右侧文件夹图标 = 系统「选择文件夹」对话框（原「选择 >」的行为）。
const WELCOME_HTML = `<div class="welcome" role="status"><div class="welcome-icon" aria-hidden="true"><img src="/assets/sugar-logo.png" alt="" draggable="false"></div><strong>开始一段新的对话</strong><p>在左侧侧栏新建或选择会话。Enter 发送，Ctrl+Enter / Shift+Enter 换行。</p><div class="welcome-session-directory" role="group" aria-label="本会话工作目录" hidden>${window.MyAgentIcons.svg('folder', 'welcome-session-directory-icon')}<div class="welcome-session-directory-copy"><span class="welcome-session-directory-caption">会话工作目录</span><span class="welcome-session-directory-name" data-welcome-session-directory-name>默认工作目录</span><span class="welcome-session-directory-path" data-welcome-session-directory-path data-i18n-skip="1"></span></div><div class="welcome-session-directory-actions"><div class="sidebar-popup welcome-session-directory-popup" data-welcome-session-directory-menu-wrap><button type="button" class="welcome-session-directory-picker" data-popup-trigger aria-haspopup="menu" aria-expanded="false" aria-label="选择已创建的工作目录" data-ui-tip="选择已创建的工作目录"><span>选择</span>${(window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('keyboard_arrow_down') : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="keyboard_arrow_down"></span>'}</button><div class="sidebar-popup-menu welcome-session-directory-menu" role="menu" aria-label="选择已创建的工作目录" data-welcome-session-directory-menu></div></div><button type="button" class="welcome-session-directory-browse" data-welcome-session-directory-browse aria-label="选择文件夹" data-ui-tip="选择文件夹">${window.MyAgentIcons.svg('folder-open')}</button></div></div></div>`;

function historyLoadScrollsToBottom(sessionId, mode) {
    if (mode === 'bottom') return true;
    if (mode === 'saved-or-bottom' || mode === 'saved-smooth-or-bottom') {
        var savedAnchor = getSavedScrollAnchorPosition(sessionId);
        if (savedAnchor != null) return false;
        var savedPosition = getSavedScrollPosition(sessionId);
        if (savedPosition !== null && Number.isFinite(Number(savedPosition))) return false;
    }
    return true;
}

function waitForHistoryImageLayout(sessionId, mode, root) {
    if ((mode !== 'smooth-bottom' && mode !== 'bottom' && mode !== 'entry-bottom') || !root || sessionId !== currentSessionId) {
        return Promise.resolve(true);
    }
    var images = Array.prototype.slice.call(root.querySelectorAll('.message img'));
    if (mode === 'entry-bottom' || mode === 'bottom') {
        images.forEach(function (img) {
            if (img.getAttribute('data-workspace-image-sized') === '1'
                || (img.dataset && img.dataset.attachmentDeferred === '1')
                || (Number(img.getAttribute('width')) > 0 && Number(img.getAttribute('height')) > 0)
                || (img.complete && img.naturalWidth > 0)) return;
            // Unknown/slow images get a stable frame before showing history.
            // Neither metadata HTTP calls nor image decode may gate the text.
            img.setAttribute('data-history-image-fallback', '1');
        });
        return Promise.resolve(true);
    }
    var pending = images.filter(function (img) {
        // Durable thumbnails reserve their dimensions without downloading
        // offscreen originals. Their eventual decode cannot change the layout.
        if (img.dataset && img.dataset.attachmentDeferred === '1') return false;
        // 冷加载的消息流仍处于隐藏状态，lazy 图片不会可靠地开始请求。
        // 历史置底前先拿到固有尺寸，避免图片迟到后把最新结果挤出视口。
        img.loading = 'eager';
        if (img.getAttribute('data-workspace-image-sized') === '1') return false;
        return !img.complete;
    });
    if (!pending.length) {
        return new Promise(function (resolve) {
            requestAnimationFrame(function () {
                requestAnimationFrame(function () { resolve(sessionId === currentSessionId); });
            });
        });
    }
    return new Promise(function (resolve) {
        var settled = false;
        var remaining = pending.length;
        var listeners = [];
        var timeout = 0;
        function cleanup() {
            if (timeout) clearTimeout(timeout);
            listeners.forEach(function (entry) {
                entry.img.removeEventListener('load', entry.done);
                entry.img.removeEventListener('error', entry.done);
            });
        }
        function finish(imagesReady) {
            if (settled) return;
            settled = true;
            cleanup();
            requestAnimationFrame(function () {
                requestAnimationFrame(function () {
                    resolve(!!imagesReady && sessionId === currentSessionId);
                });
            });
        }
        // 慢图或坏图不能无限阻塞打开会话；超时后由调用方降级为即时到底。
        timeout = setTimeout(function () {
            pending.forEach(function (img) {
                // 无法预先取得尺寸的外链图使用固定画框；图片迟到或失败时都不再改变布局。
                img.setAttribute('data-history-image-fallback', '1');
            });
            finish(false);
        }, 2400);
        pending.forEach(function (img) {
            var entry = { img: img, done: null };
            entry.done = function () {
                if (settled) return;
                img.removeEventListener('load', entry.done);
                img.removeEventListener('error', entry.done);
                remaining -= 1;
                if (remaining <= 0) finish(true);
            };
            listeners.push(entry);
            img.addEventListener('load', entry.done);
            img.addEventListener('error', entry.done);
            // complete 可能在筛选和绑定事件之间变为 true。
            if (img.complete) entry.done();
        });
    });
}

function waitForChatScrollAfterHistoryLoad(sessionId, mode) {
    if (!chatContainer || !sessionId) return Promise.resolve(false);
    if (sessionId !== currentSessionId) return Promise.resolve(false);
    var scrollEpoch = switchSessionEpoch;
    if (mode === 'smooth-bottom') {
        return new Promise(function (resolve) {
            var settled = false;
            var raf = 0;
            var startedAt = performance.now();
            var lastMovementAt = startedAt;
            var lastTop = chatContainer.scrollTop;
            var retargetCount = 0;
            var userEvents = ['wheel', 'touchstart', 'pointerdown'];
            function isRunningNow() {
                try {
                    if (typeof isSessionRunning === 'function' && isSessionRunning(sessionId)) return true;
                    if (typeof isServerStreamActive === 'function' && isServerStreamActive(sessionId)) return true;
                } catch (e) {}
                return false;
            }
            function cleanup(reachedBottom) {
                if (settled) return;
                settled = true;
                if (raf) cancelAnimationFrame(raf);
                chatContainer.removeEventListener('scrollend', onScrollEnd);
                userEvents.forEach(function (eventName) {
                    chatContainer.removeEventListener(eventName, onUserInterrupt);
                });
                if (scrollEpoch === switchSessionEpoch) endHistorySmoothScroll(sessionId);
                resolve(!!reachedBottom);
            }
            function isAtBottom() {
                if (!chatContainer) return false;
                var maxTop = Math.max(0, chatContainer.scrollHeight - chatContainer.clientHeight);
                return maxTop - chatContainer.scrollTop <= 2;
            }
            function onScrollEnd() {
                if (sessionId !== currentSessionId || scrollEpoch !== switchSessionEpoch) {
                    cleanup(false);
                    return;
                }
                if (isRunningNow()) {
                    if (chatContainer) setScrollTopImmediate(chatContainer, chatContainer.scrollHeight);
                    cleanup(true);
                    return;
                }
                if (isAtBottom()) {
                    cleanup(true);
                    return;
                }
                if (retargetCount < 1) {
                    retargetCount += 1;
                    lastMovementAt = performance.now();
                    chatContainer.scrollTo({ top: chatContainer.scrollHeight, behavior: 'smooth' });
                }
            }
            function onUserInterrupt() {
                cleanup(false);
            }
            function check(now) {
                if (settled) return;
                if (!chatContainer || sessionId !== currentSessionId || scrollEpoch !== switchSessionEpoch) {
                    cleanup(false);
                    return;
                }
                var top = chatContainer.scrollTop;
                if (Math.abs(top - lastTop) > 0.5) {
                    lastTop = top;
                    lastMovementAt = now;
                }
                if (isAtBottom() && now - lastMovementAt >= 96) {
                    cleanup(true);
                    return;
                }
                if (isRunningNow()) {
                    if (chatContainer) setScrollTopImmediate(chatContainer, chatContainer.scrollHeight);
                    cleanup(true);
                    return;
                }
                if (!isAtBottom() && now - lastMovementAt >= 180 && retargetCount < 1) {
                    retargetCount += 1;
                    lastMovementAt = now;
                    chatContainer.scrollTo({ top: chatContainer.scrollHeight, behavior: 'smooth' });
                }
                if (now - startedAt >= 3200) {
                    cleanup(isAtBottom());
                    return;
                }
                raf = requestAnimationFrame(check);
            }
            chatContainer.addEventListener('scrollend', onScrollEnd);
            userEvents.forEach(function (eventName) {
                chatContainer.addEventListener(eventName, onUserInterrupt, { passive: true });
            });
            raf = requestAnimationFrame(check);
        });
    }
    if (historyLoadScrollsToBottom(sessionId, mode)) {
        if (document.visibilityState === 'hidden') return Promise.resolve(true);
        return new Promise(function (resolve) {
            var frame = 0, timer = 0, settled = false;
            function finish() {
                if (settled) return;
                settled = true;
                if (frame) cancelAnimationFrame(frame);
                if (timer) clearTimeout(timer);
                resolve(true);
            }
            // Background/occluded windows can suspend animation frames.
            timer = setTimeout(finish, 80);
            frame = requestAnimationFrame(finish);
        });
    }
    return Promise.resolve(false);
}

function syncWelcomeSessionDirectory(root, workDirOverride) {
    const scope = root || getVisibleChatStream() || chatContainer;
    const card = scope && scope.querySelector
        ? scope.querySelector('.welcome-session-directory')
        : null;
    if (!card) return;
    const isDraft = (typeof currentSessionId === 'undefined') || !currentSessionId;
    card.hidden = !isDraft;
    if (!isDraft) return;

    const hasWorkDirOverride = typeof workDirOverride === 'string';
    const pendingWorkDir = (typeof pendingNewSession !== 'undefined' && pendingNewSession)
        ? String(pendingNewSession.workDir || (pendingNewSession.session && pendingNewSession.session.work_dir) || '').trim()
        : '';
    const selectedPath = hasWorkDirOverride
        ? workDirOverride.trim()
        : ((typeof newSessionWorkDirTarget === 'function')
            ? (String(newSessionWorkDirTarget() || '').trim() || pendingWorkDir)
            : pendingWorkDir);
    const defaultPath = (typeof window !== 'undefined') ? String(window.__WORK_DIR__ || '').trim() : '';
    const path = selectedPath || defaultPath;
    const parts = path.replace(/[\\/]+$/, '').split(/[\\/]+/).filter(Boolean);
    const normalizeWorkDir = function (value) {
        const normalized = String(value || '').replace(/\\/g, '/').replace(/\/+$/, '');
        return /^[a-z]:\//i.test(normalized) ? normalized.toLowerCase() : normalized;
    };
    const isDefaultPath = !selectedPath
        || (!!defaultPath && normalizeWorkDir(selectedPath) === normalizeWorkDir(defaultPath));
    const name = isDefaultPath ? '默认工作目录' : (parts[parts.length - 1] || selectedPath);
    const nameNode = card.querySelector('[data-welcome-session-directory-name]');
    const pathNode = card.querySelector('[data-welcome-session-directory-path]');
    if (nameNode) {
        if (!isDefaultPath) {
            nameNode.removeAttribute('data-ui-runtime-text');
            nameNode.setAttribute('data-i18n-skip', '1');
            nameNode.textContent = name;
        } else {
            nameNode.removeAttribute('data-i18n-skip');
            if (typeof setUiRuntimeText === 'function') setUiRuntimeText(nameNode, name);
            else nameNode.textContent = name;
        }
    }
    if (pathNode) {
        pathNode.textContent = path;
        pathNode.title = path;
    }
    // 卡片每次重建都要重新接线：下拉开关 / 键盘与「选择文件夹」按钮。
    if (typeof bindWelcomeSessionDirectoryCard === 'function') {
        bindWelcomeSessionDirectoryCard(card);
    }
    if (typeof translateUiNode === 'function') translateUiNode(card);
}

function setWelcome() {
    resetSessionHistoryPaging();
    const vs = getVisibleChatStream();
    if (vs) {
        emptyChatStreamKeepingStrip(vs);
        vs.insertAdjacentHTML('beforeend', WELCOME_HTML);
    } else {
        chatContainer.innerHTML = '';
        ensureVisibleChatStreamSlot();
        const vs2 = getVisibleChatStream();
        if (vs2) vs2.insertAdjacentHTML('beforeend', WELCOME_HTML);
        else chatContainer.innerHTML = WELCOME_HTML;
    }
    if (typeof syncWelcomeSessionDirectory === 'function') {
        syncWelcomeSessionDirectory(vs || getVisibleChatStream() || chatContainer);
    }
    rebuildToc();
}

function stripWelcome(ctx) {
    const root = (ctx && ctx.stream) ? ctx.stream : (getVisibleChatStream() || chatContainer);
    if (root) root.querySelector('.welcome')?.remove();
}

function pathJoinBaseName(baseDir, name) {
    if (!baseDir) return name || '';
    if (!name) return baseDir;
    var d = String(baseDir).replace(/[\\/]+$/, '');
    var useBack = d.indexOf('\\') !== -1;
    return d + (useBack ? '\\' : '/') + name;
}

/** 将「工作区绝对路径」转为 file:// URL（Windows / Unix）；分段编码以支持空格、中文等。 */
function fileUrlFromFsPath(fsPath) {
    var norm = String(fsPath || '').replace(/\\/g, '/');
    if (/^\/\//.test(norm)) return 'file:' + norm.replace(/\//g, '/');
    var encRest = function (rel) {
        if (!rel) return '';
        return rel.split('/').map(function (seg) {
            return encodeURIComponent(seg);
        }).join('/');
    };
    if (/^[A-Za-z]:\//.test(norm)) {
        return 'file:///' + norm.slice(0, 3) + encRest(norm.slice(3));
    }
    return 'file:///' + encRest(norm.replace(/^\/+/, ''));
}

/**
 * 助手常写「保存至：📄 /报告.md」——以 / 开头表示相对工作区根目录的路径（非 URL）。
 */
function joinWorkDirAndRelativeSlashPath(workDir, slashPath) {
    var rel = String(slashPath || '').replace(/^\/+/, '');
    if (!rel || !workDir) return null;
    var d = String(workDir).replace(/[\\/]+$/, '');
    var useBack = d.indexOf('\\') !== -1;
    var segs = rel.split(/\/+/).filter(Boolean);
    if (!segs.length) return null;
    var tail = segs.join(useBack ? '\\' : '/');
    return d + (useBack ? '\\' : '/') + tail;
}

function trimTrailingPathPunct(s) {
    var t = String(s || '').trim();
    var closerPairs = {
        ')': '(',
        ']': '[',
        '\uFF09': '\uFF08',
        '\u3011': '\u3010'
    };
    var changed = true;
    while (changed && t) {
        changed = false;
        var withoutPunct = t.replace(/[，。、；：』」\.,;:!?'" ]+$/g, '').trimEnd();
        if (withoutPunct !== t) {
            t = withoutPunct;
            changed = true;
        }
        var close = t.charAt(t.length - 1);
        var open = closerPairs[close];
        if (!open) continue;
        var openCount = 0;
        var closeCount = 0;
        for (var i = 0; i < t.length; i += 1) {
            if (t.charAt(i) === open) openCount += 1;
            else if (t.charAt(i) === close) closeCount += 1;
        }
        if (closeCount > openCount) {
            t = t.slice(0, -1).trimEnd();
            changed = true;
        }
    }
    return t;
}

function stripPathWrappingQuotes(s) {
    var t = String(s || '').trim();
    if (t.length >= 2) {
        var a = t.charAt(0);
        var b = t.charAt(t.length - 1);
        if ((a === '"' && b === '"') || (a === "'" && b === "'") || (a === '`' && b === '`')) {
            return t.slice(1, -1).trim();
        }
    }
    return t;
}

function stripPathLineSuffix(s) {
    var t = String(s || '').trim();
    return t.replace(new RegExp('(\\.(' + LINKIFY_EXT_FRAGMENT + ')):(\\d+)(?::\\d+)?$', 'i'), '.$2');
}

function decodePathPercentEscapes(s) {
    var t = String(s || '');
    if (t.indexOf('%') < 0) return t;
    return t.replace(/(?:%[0-9A-Fa-f]{2})+/g, function (part) {
        try {
            return decodeURIComponent(part);
        } catch (e) {
            return part;
        }
    });
}

function cleanPathTokenForLink(s) {
    var t = linkifyNormalizePathToken(String(s || '').trim());
    if (!/^https?:\/\//i.test(t)) t = decodePathPercentEscapes(t);
    if (!t) return '';
    var a = t.charAt(0);
    var b = t.charAt(t.length - 1);
    if (t.length >= 2 && ((a === '"' && b === '"') || (a === "'" && b === "'") || (a === '`' && b === '`'))) {
        return stripPathLineSuffix(trimTrailingPathPunct(t.slice(1, -1).trim()));
    }
    return stripPathLineSuffix(stripPathWrappingQuotes(trimTrailingPathPunct(t)));
}

/** 统一全角标点/数字等，便于识别「．xlsx」「路径：／」等变体 */
function linkifyNormalizePathToken(s) {
    return String(s || '')
        .replace(/\uFF0F/g, '/')
        .replace(/\uFF3C/g, '\\')
        .replace(/\uFF1A/g, ':')
        .replace(/\uFF0E/g, '.')
        .replace(/[\u2018\u2019\u201B\u2032\uFF07]/g, "'")
        .replace(/[\u201C\u201D\u201E\u2033\uFF02]/g, '"');
}

/** 可链转「工作区下文件」的已知后缀（与 linkify / 虚拟路径规则共用） */
var LINKIFY_EXT_FRAGMENT = (
    'md|markdown|txt|py|jsx?|tsx?|mjs|cjs|json|ya?ml|toml|xml|html?|htm|css|s?css|less|sass|scss|' +
    'xlsx?|xlsm?|xlsb?|xlt|csv|tsv|ods|numbers|et|' +
    'pdf|docx?|docm?|dotx?|rtf|odt|pages|' +
    'pptx?|pptm?|potx?|odp|key|' +
    'png|jpe?g|gif|webp|svg|ico|bmp|tiff?|heic|avif|jfif|raw|' +
    'zip|7z|rar|gz|tgz|tar|bz2|xz|lz4|zst|' +
    'mp3|mp4|m4a|aac|flac|wav|ogg|webm|mov|avi|mkv|' +
    'log|ini|env|cfg|conf|properties|plist|' +
    'sh|bash|zsh|fish|bat|cmd|ps1|' +
    'rs|go|java|kt|kts|swift|scala|rb|php|pl|pm|' +
    '[ch]pp?|cc|hh|mm|hpp|cs|fs|fsx|vb|' +
    'vue|svelte|elm|dart|ex|exs|erl|hrl|' +
    'ipynb|rmd|qmd|tex|bib|cls|sty|rst|adoc|org|' +
    'sql|graphql|proto|thrift|cmake|gradle|mk|' +
    'wasm|wat|lock|patch|diff|rej|har|drawio|vsix|' +
    'sqlite3?|db|duckdb|mdb|accdb|parquet|feather|arrow|orc|ndjson|' +
    'ttf|otf|woff2?|eot|apk|ipa|exe|msi|dmg|iso|pkg|deb|rpm|bin|so|dylib|dll|lib|o|a|map|' +
    'epub|mobi|azw3|chm|cert|pem|crt|cer|pub|asc|p12|pfx|keystore'
);

var _linkifyKnownExtRe = null;
function linkifyKnownExtRegex() {
    if (!_linkifyKnownExtRe) {
        _linkifyKnownExtRe = new RegExp('\\.(' + LINKIFY_EXT_FRAGMENT + ')\\b', 'i');
    }
    return _linkifyKnownExtRe;
}

/**
 * 以 / 开头的「工作区相对路径」是否做成可点击链接。
 * 仅允许带常见文件后缀的路径，避免 ARPU/DOU/MOU、日期 2024/01 等内联斜杠被当成目录。
 * （仍排除明显的 POSIX/Git Bash 根路径，以免误链。）
 */
function workspaceRelativePathAutoLinkOk(slashPath) {
    var t = linkifyNormalizePathToken(String(slashPath || '').trim());
    if (!t || t.charAt(0) !== '/' || t.charAt(1) === '/') return false;
    var posixTop = /^\/(mingw\d*|usr|bin|etc|proc|dev|sys|opt|var|run|lib|lib64|snap|sbin|boot|srv|tmp|media|mnt)(\/|$)/i;
    var msysDrive = /^\/[a-z](\/|$)/i;
    var webish = /^\/(api|v\d+|static|assets|node_modules)(\/|$)/i;
    if (posixTop.test(t) || msysDrive.test(t) || webish.test(t)) return false;
    return linkifyKnownExtRegex().test(t);
}

function workspaceRelativePathNoSlashAutoLinkOk(relPath) {
    var t = linkifyNormalizePathToken(String(relPath || '').trim());
    if (!t || t.charAt(0) === '/' || t.charAt(0) === '\\' || /^https?:\/\//i.test(t)) return false;
    if (/^([A-Za-z]):[\\/]/.test(t) || /^\\\\/.test(t)) return false;
    if (!/[\\/]/.test(t)) return false;
    if (/[<>:'"|\r\n]/.test(t)) return false;
    if (/(^|[\\/])\.{1,2}([\\/]|$)/.test(t)) return false;
    return linkifyKnownExtRegex().test(t);
}

function workspaceRelFromNormalizedAbs(absNorm, workDir) {
    if (!absNorm || !workDir) return null;
    var base = String(workDir).replace(/\\/g, '/').replace(/\/+$/, '');
    var absLower = absNorm.toLowerCase();
    var baseLower = base.toLowerCase();
    if (absLower === baseLower) return '';
    if (absLower.indexOf(baseLower + '/') === 0) {
        return absNorm.slice(base.length).replace(/^\/+/, '');
    }
    return null;
}

function workspaceRelFromForeignWorkspaceAbs(absNorm, workDir) {
    if (!absNorm || !workDir) return null;
    var baseName = String(workDir || '').replace(/\\/g, '/').replace(/\/+$/, '').split('/').filter(Boolean).pop();
    if (!baseName) return null;
    var parts = String(absNorm || '').replace(/\\/g, '/').split('/').filter(Boolean);
    for (var i = parts.length - 2; i >= 0; i -= 1) {
        if (parts[i].toLowerCase() === baseName.toLowerCase()) {
            return parts.slice(i + 1).join('/');
        }
    }
    return null;
}

function stripWorkspaceRootPrefixFromRelPath(relPath) {
    var t = String(relPath || '').replace(/\\/g, '/').replace(/^\/+/, '');
    // 路径根 = 当前会话的工作目录（getActiveWorkDir 取不到时回退全局默认目录）
    var w = getActiveWorkDir();
    var baseName = String(w || '').replace(/\\/g, '/').replace(/\/+$/, '').split('/').filter(Boolean).pop();
    if (baseName && t.toLowerCase().indexOf(baseName.toLowerCase() + '/') === 0) {
        return t.slice(baseName.length + 1);
    }
    return t;
}

/** 标题栏与侧栏：工作目录绝对路径与会话 ID（工作目录取该会话自己的 work_dir） */
function buildSessionWorkspaceSubtitle(sessionId) {
    var sess = (sessionId && typeof sessionStore !== 'undefined' && sessionStore)
        ? sessionStore.get(sessionId)
        : null;
    var w = (sess && typeof sess.work_dir === 'string' && sess.work_dir)
        ? sess.work_dir
        : getActiveWorkDir();
    if (!sessionId) return w || '';
    if (w) {
        var workspaceLink = '<a href="#" data-workspace-open="' + w + '" class="msg-link-workspace-open" style="color:inherit;text-decoration:inherit;cursor:pointer;" data-ui-tip="打开工作目录">' + w + '</a>';
        var sessionPath = 'sessions/' + sessionId;
        var sessionLink = '<a href="#" data-workspace-open="' + sessionPath + '" class="msg-link-workspace-open" style="color:inherit;text-decoration:inherit;cursor:pointer;" data-ui-tip="打开会话目录">' + sessionId + '</a>';
        return workspaceLink + ' | ' + sessionLink;
    }
    return String(sessionId);
}

/** 侧栏每条会话标题下方：最近一次用户提问（服务端字段 last_user_preview） */
function formatSessionListSubtitle(sess) {
    if (!sess) return '暂无提问';
    var t = sess.last_user_preview != null ? String(sess.last_user_preview).trim() : '';
    return t || '暂无提问';
}

/** 侧栏每条会话标题下方第二行：最后修改日期时间 */
function sessionListUiEnglish() {
    return (document.documentElement && document.documentElement.getAttribute('data-language') === 'en')
        || String(localStorage.getItem('myagent-language') || '') === 'en';
}

function localizeSessionPlaceholderName(name) {
    var s = String(name == null ? '' : name);
    if (sessionListUiEnglish()) {
        if (s === '新会话' || s === '新对话' || s === '新建对话') return 'New session';
        if (s === '未命名') return 'Untitled';
        return s;
    }
    if (s === 'New session' || s === 'New chat') return '新会话';
    if (s === 'Untitled') return '未命名';
    return s;
}

/** 会话活动时间戳（毫秒）；缺失或不可解析时返回 0。 */
function sessionActivityTimestampMs(sess) {
    if (!sess) return 0;
    var raw = sess.last_activity_at || sess.updated_at || sess.created_at || '';
    var ts = Date.parse(String(raw));
    if (!Number.isFinite(ts)) {
        var numeric = Number(raw);
        if (Number.isFinite(numeric) && numeric > 0) ts = numeric;
    }
    return (Number.isFinite(ts) && ts > 0) ? ts : 0;
}

/** 相对时间文案（时间戳版；now 可注入——侧栏共享时钟一次采样、所有行共用同一基准）。 */
function formatSessionListRelativeTimeFromTs(ts, nowMs) {
    if (!ts) return '';
    var english = sessionListUiEnglish();
    var diff = (typeof nowMs === 'number' ? nowMs : Date.now()) - ts;
    if (diff < 0) diff = 0;
    var minute = 60000;
    var hour = 60 * minute;
    var day = 24 * hour;
    if (diff < minute) return english ? 'now' : '刚刚';
    if (diff < hour) {
        var mins = Math.floor(diff / minute);
        return english ? (mins + 'm') : (mins + '分钟');
    }
    if (diff < day) {
        var hours = Math.floor(diff / hour);
        return english ? (hours + 'h') : (hours + '小时');
    }
    if (diff < 30 * day) {
        var days = Math.floor(diff / day);
        return english ? (days + 'd') : (days + '天');
    }
    if (diff < 365 * day) {
        var months = Math.floor(diff / (30 * day));
        return english ? (months + 'mo') : (months + '个月');
    }
    var years = Math.floor(diff / (365 * day));
    return english ? (years + 'y') : (years + '年');
}

/** 侧栏行列尾的相对时间（DSH 风格：刚刚 / 3分钟 / 2小时 / 1天 / 3个月 / 2年）。 */
function formatSessionListRelativeTime(sess) {
    return formatSessionListRelativeTimeFromTs(sessionActivityTimestampMs(sess));
}

function formatSessionListDate(sess) {
    var ts = sessionActivityTimestampMs(sess);
    if (!ts) return '';
    var d = new Date(ts);
    var now = new Date();
    var english = sessionListUiEnglish();
    var pad = function (v) { return String(v).padStart(2, '0'); };
    var time = pad(d.getHours()) + ':' + pad(d.getMinutes());
    if (d.toDateString() === now.toDateString()) return (english ? 'Today ' : '今天 ') + time;
    var yesterday = new Date(now.getTime() - 86400000);
    if (d.toDateString() === yesterday.toDateString()) return (english ? 'Yesterday ' : '昨天 ') + time;
    if (english) {
        var months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
        var yearSuffix = d.getFullYear() === now.getFullYear() ? '' : (' ' + d.getFullYear());
        return months[d.getMonth()] + ' ' + d.getDate() + yearSuffix + ' ' + time;
    }
    var prefix = d.getFullYear() === now.getFullYear() ? '' : (d.getFullYear() + '年');
    return prefix + (d.getMonth() + 1) + '月' + d.getDate() + '日 ' + time;
}

function sessionDateIcon() {
    return window.MyAgentIcons
        ? window.MyAgentIcons.icon('schedule', 'session-date-ico')
        : '<span class="ms-icon session-date-ico" aria-hidden="true" data-i18n-skip="1" data-icon="schedule"></span>';
}

function buildSessionItemTooltipFromParts(name, dateLine, question) {
    var english = sessionListUiEnglish();
    var lines = [];
    lines.push((english ? 'Session: ' : '会话名称：') + String(name == null ? '' : name));
    if (dateLine) lines.push((english ? 'Time: ' : '时间：') + dateLine);
    lines.push((english ? 'Last question: ' : '最近提问：') + String(question == null ? '' : question));
    return lines.join('\n');
}

function buildSessionItemTooltip(sess) {
    if (!sess) return '';
    var english = sessionListUiEnglish();
    var name = localizeSessionPlaceholderName(sess.name);
    var dateLine = formatSessionListDate(sess);
    var question = sess.last_user_preview != null ? String(sess.last_user_preview).trim() : '';
    return buildSessionItemTooltipFromParts(
        name || (english ? 'Untitled' : '未命名'),
        dateLine,
        question || (english ? 'No questions yet' : '暂无提问')
    );
}

/** 与服务端 _normalize_sidebar_preview_text 对齐：折叠空白、180 字符、省略号 */
function normalizeSidebarPreviewText(text, maxLen) {
    maxLen = maxLen || 180;
    var s = String(text || '').trim();
    if (!s) return '';
    var oneLine = s.split(/\s+/).join(' ');
    if (oneLine.length > maxLen) return oneLine.slice(0, maxLen - 1) + '\u2026';
    return oneLine;
}

/** 发送后立即更新侧栏「最近提问」（与服务器摘要规则一致）；稍后 refreshSingleSessionRow 仍会校正 */
function updateSidebarLastUserPreviewImmediate(sessionId, questionText) {
    if (!sessionId || !sessionsList) return;
    var nameEl = sessionsList.querySelector('.session-name[data-id="' + sessionId + '"]');
    var div = nameEl && nameEl.closest('.session-item');
    if (!div) return;
    var wsEl = div.querySelector('.session-last-query');
    if (!wsEl) return;
    var line = normalizeSidebarPreviewText(questionText, 180);
    if (!line) line = '暂无提问';
    wsEl.textContent = line;
    var dateEl = div.querySelector('.session-item-date');
    var dateLine = '';
    if (dateEl) {
        dateLine = formatSessionListRelativeTime({ last_activity_at: new Date().toISOString() });
        if (dateLine) {
            dateEl.textContent = dateLine;
        } else {
            dateEl.textContent = '';
        }
    }
    var nameText = nameEl ? (nameEl.getAttribute('data-original') || nameEl.textContent || '') : '';
    nameText = localizeSessionPlaceholderName(nameText);
    var itemTip = buildSessionItemTooltipFromParts(nameText, dateLine, line);
    div.setAttribute('data-ui-tip', itemTip);
    bindUiHoverTip(div);
}

/* 子代理寻址页的读数补取只做一次：标题栏每次侧栏刷新都会重绘，若没有读数就
   反复发起请求会变成后台轮询；真正产生读数时 SSE 的 context_tokens 会回填。 */
var addressedContextFetchRequested = Object.create(null);

function updateSessionTitle() {
    const br = document.getElementById('breadcrumb-text');
    const sub = document.getElementById('breadcrumb-sub');
    if (!br || !sub) return;
    if (typeof backgroundTaskUi !== 'undefined') backgroundTaskUi.noteCurrentSession(currentSessionId);
    // 防御：寻址态标记还在，但寻址栈已空（例如返回父会话时 switchSession 提前
    // 返回、没走到重渲染）→ 强制刷掉旧面包屑，避免残留地址栏。
    var addressingActive = typeof subagentAddressing !== 'undefined' && subagentAddressing
        && subagentAddressing.current();
    if (br.dataset && br.dataset.addressing === 'child' && !addressingActive) {
        // 防御：寻址栈已空 → 强制刷掉残留的面包屑与标记
        delete br.dataset.addressing;
        br.textContent = '';
    } else if (br.dataset && br.dataset.addressing === 'child') {
        // 仍在寻址态：先清标记，让 renderSubagentAddressedTitle 重建
        delete br.dataset.addressing;
    }
    if (!currentSessionId) {
        br.textContent = '未选择会话';
        sub.textContent = '';
        if (typeof subagentCatalogUi !== 'undefined' && subagentCatalogUi) {
            // 新建会话/未选择会话：上一会话的子代理胶囊必须立即撤下，
            // 否则会残留到新会话标题行（用户反馈：创建的新会话一开始也有子代理图标）。
            subagentCatalogUi.hideTrigger();
        }
        if (typeof syncTitlebarSessionMenu === 'function') syncTitlebarSessionMenu(null);
        setContextTokenLabel(null, null);
        return;
    }
    // 子代理会话寻址：标题栏显示「返回 chip + 子会话名」，不再显示普通会话菜单
    if (typeof renderSubagentAddressedTitle === 'function' && renderSubagentAddressedTitle(br, sub)) {
        // 子会话有自己的上下文读数，标题栏就是它的表头。这里绝不能固定
        // 置空：侧栏每次刷新都会走 updateSessionTitle，清掉后没有任何路径
        // 再回填，子代理页右上角就永远停在「— / —」。改为按当前（子）会话
        // 的缓存重绘；确实没有读数时该函数自己会退化成空值。
        if (typeof applyContextTokenLabelForCurrentSession === 'function') {
            applyContextTokenLabelForCurrentSession();
            if (typeof scheduleContextTokensAfterPaint === 'function'
                && !selectContextTokens(currentSessionId)
                && !addressedContextFetchRequested[currentSessionId]) {
                addressedContextFetchRequested[currentSessionId] = true;
                // 子会话的读数通常由历史快照带入；缺失时按会话打开的新鲜度
                // 窗口补取一次（内部有 TTL 与在途去重）。
                scheduleContextTokensAfterPaint(currentSessionId);
            }
        } else {
            setContextTokenLabel(null, null);
        }
        return;
    }
    const sess = selectCurrentSession();
    const el = document.querySelector('.session-name[data-id="' + currentSessionId + '"]');
    const raw = sess && sess.name != null ? String(sess.name) : (el ? (el.getAttribute('data-original') || el.textContent || '') : '');
    const name = localizeSessionPlaceholderName((raw && raw.trim()) ? raw.trim() : 'Session');
    br.textContent = name;
    sub.innerHTML = buildSessionWorkspaceSubtitle(currentSessionId);
    if (typeof subagentCatalogUi !== 'undefined' && subagentCatalogUi) {
        const titleRow = br.closest('.breadcrumb-title-row') || br.parentNode;
        subagentCatalogUi.renderTrigger(titleRow, currentSessionId);
        subagentCatalogUi.noteCurrentSession(currentSessionId);
    }
    if (typeof subagentComposerUi !== 'undefined' && subagentComposerUi) {
        subagentComposerUi.syncComposer();
    }
    if (typeof syncTitlebarSessionMenu === 'function') syncTitlebarSessionMenu(sess || { id: currentSessionId, name: raw });
    initUiHoverTips(sub);
}

/**
 * 子代理会话寻址下的标题渲染：显示「返回 chip + 子会话名」，副标题给出
 * 子会话 id；返回按钮点击回到父会话（父会话的滚动位置由既有 stash/restore 恢复）。
 */
function renderSubagentAddressedTitle(br, sub) {
    var info = (typeof subagentAddressing !== 'undefined' && subagentAddressing)
        ? subagentAddressing.current()
        : null;
    if (!info) return false;
    var childId = String(info.childSessionId || '');
    var parentId = String(info.parentSessionId || '');
    var parentSess = null;
    if (typeof sessionStore !== 'undefined' && sessionStore && sessionStore.get) {
        parentSess = sessionStore.get(parentId);
    }
    var parentName = (parentSess && parentSess.name)
        ? String(parentSess.name)
        : (String(info.parentTitle || '') || parentId.slice(0, 12));
    var childName = String(info.title || '').trim() || childId.slice(0, 12);

    br.textContent = '';
    var backChip = document.createElement('button');
    backChip.type = 'button';
    backChip.className = 'breadcrumb-back-chip';
    backChip.setAttribute('data-addressing-back', '1');
    backChip.setAttribute('aria-label', '返回父会话');
    backChip.setAttribute('data-ui-tip', '返回：' + parentName);
    backChip.innerHTML = ((window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('chevron_left', 'breadcrumb-back-ico') : '<span class="ms-icon breadcrumb-back-ico" aria-hidden="true" data-i18n-skip="1" data-icon="chevron_left"></span>');
    backChip.appendChild(document.createTextNode(parentName));
    backChip.addEventListener('click', function (event) {
        event.preventDefault();
        event.stopPropagation();
        if (typeof subagentAddressing !== 'undefined' && subagentAddressing) {
            void subagentAddressing.returnToParent();
        }
    });
    var separator = document.createElement('span');
    separator.className = 'breadcrumb-addressing-sep';
    separator.setAttribute('aria-hidden', 'true');
    separator.textContent = '/';
    var childTitle = document.createElement('span');
    childTitle.className = 'breadcrumb-addressing-name';
    childTitle.textContent = childName;
    br.appendChild(backChip);
    br.appendChild(separator);
    br.appendChild(childTitle);

    if (typeof subagentCatalogUi !== 'undefined' && subagentCatalogUi) {
        const titleRow = br.closest('.breadcrumb-title-row') || br.parentNode;
        subagentCatalogUi.renderTrigger(titleRow, parentId);
    }
    if (typeof subagentComposerUi !== 'undefined' && subagentComposerUi) {
        subagentComposerUi.syncComposer();
    }
    sub.textContent = 'subagent ' + childId;
    br.dataset.addressing = 'child';
    if (typeof syncTitlebarSessionMenu === 'function') syncTitlebarSessionMenu(null);
    initUiHoverTips(br);
    return true;
}

function ensureMermaidInitialized(api) {
    var mermaidApi = api || window.mermaid;
    if (mermaidInitialized || !mermaidApi) return;
    try {
        var light = document.documentElement.classList.contains('theme-light');
        mermaidApi.initialize({
            startOnLoad: false,
            theme: light ? 'neutral' : 'dark',
            securityLevel: 'loose',
            themeVariables: {
                fontSize: '11px',
                fontFamily: getComputedStyle(document.body).fontFamily,
            },
            flowchart: { htmlLabels: true, curve: 'basis' },
            sequence: { useMaxWidth: true },
        });
        mermaidInitialized = true;
    } catch (e) { /* ignore */ }
}

/**
 * flowchart 节点 E[文本] 内若含 <br> 且又含裸引号 "，Mermaid 10.9 会报 got 'STR'。
 * 将此类标签整体包成 ["..."] 并转义内部 ASCII 引号。
 */
function fixFlowchartBracketLabelsWithLineBreak(text) {
    return text.replace(/\[[^\]\n\r]*<br\s*\/?[^\]\n\r]*\]/gi, function (match) {
        var inner = match.slice(1, -1);
        var s = inner.trim();
        if (!s) return match;
        if (s.charAt(0) === '"' && s.charAt(s.length - 1) === '"') return match;
        var escaped = s.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
        return '["' + escaped + '"]';
    });
}

/** 未用引号包裹的 [] 节点里出现裸 " 时同样会触发词法错误 */
function fixFlowchartBracketLabelsWithRawQuotes(text) {
    return text.replace(/\[[^\]\n\r]*"[^\]\n\r]*\]/g, function (match) {
        var inner = match.slice(1, -1);
        var s = inner.trim();
        if (!s) return match;
        if (s.charAt(0) === '"' && s.charAt(s.length - 1) === '"') return match;
        var escaped = s.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
        return '["' + escaped + '"]';
    });
}

/** 去除 LLM/粘贴带来的杂讯，减少 Mermaid 10.9+ 报 Syntax error in text */
function normalizeMermaidSource(raw) {
    var t = String(raw || '')
        .replace(/^\uFEFF/, '')
        .replace(/\u200b|\u200c|\u200d/g, '')
        .replace(/\r\n/g, '\n')
        .replace(/\r/g, '\n');
    t = t.replace(/^\s*```(?:mermaid)?\s*\n/i, '');
    t = t.replace(/\n\s*```\s*$/i, '');
    t = t.replace(/[\u201C\u201D\u201E\u00AB\u00BB]/g, '"');
    t = t.replace(/<br\s*\/?>/gi, '<br/>');
    t = fixFlowchartBracketLabelsWithLineBreak(t);
    t = fixFlowchartBracketLabelsWithRawQuotes(t);
    var lines = t.split('\n');
    if (lines.length && lines[0]) {
        lines[0] = lines[0].replace(/\s*[\uFF1A：]\s*$/, '');
    }
    t = lines.map(function (line) { return line.replace(/\s+$/g, ''); }).join('\n').trim();
    return t;
}

function showMermaidRenderError(el, source, err) {
    el.classList.add('mermaid-error');
    el.removeAttribute('data-processed');
    var msg = 'Mermaid 无法解析此图';
    if (err) {
        if (typeof err === 'string') msg = err;
        else if (err.str) msg = String(err.str);
        else if (err.message) msg = String(err.message);
    }
    el.innerHTML = '<div class="mermaid-error-msg">' + escapeHtml(msg) + '</div>'
        + '<pre class="mermaid-raw">' + escapeHtml(source) + '</pre>';
}

var MERMAID_DOWNLOAD_SVG = (window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('download') : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="download"></span>';
var MERMAID_ZOOM_SVG = (window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('open_in_full') : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="open_in_full"></span>';
var mermaidZoomKeyHandler = null;

function closeMermaidZoom() {
    var root = document.getElementById('mermaid-zoom-root');
    if (!root) return;
    root.classList.remove('is-open');
    root.setAttribute('aria-hidden', 'true');
    root.innerHTML = '';
    if (mermaidZoomKeyHandler) {
        document.removeEventListener('keydown', mermaidZoomKeyHandler);
        mermaidZoomKeyHandler = null;
    }
}

function ensureMermaidZoomRoot() {
    var root = document.getElementById('mermaid-zoom-root');
    if (root) return root;
    root = document.createElement('div');
    root.id = 'mermaid-zoom-root';
    root.className = 'mermaid-zoom-overlay';
    root.setAttribute('aria-hidden', 'true');
    document.body.appendChild(root);
    return root;
}

function openMermaidZoom(sourceEl) {
    if (!sourceEl) return;
    var svg = sourceEl.querySelector('svg');
    if (!svg) return;
    var root = ensureMermaidZoomRoot();
    var clone = svg.cloneNode(true);
    clone.removeAttribute('style');
    clone.setAttribute('preserveAspectRatio', 'xMidYMid meet');
    clone.classList.add('mermaid-zoom-svg');
    root.innerHTML = '';

    var panel = document.createElement('div');
    panel.className = 'mermaid-zoom-panel';
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-modal', 'true');
    panel.setAttribute('aria-label', 'Mermaid 流程图放大预览');

    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'mermaid-zoom-close';
    closeBtn.setAttribute('aria-label', '关闭放大预览');
    closeBtn.setAttribute('data-ui-tip', '关闭');
    closeBtn.innerHTML = (window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('close') : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="close"></span>';

    var stage = document.createElement('div');
    stage.className = 'mermaid-zoom-stage';
    stage.appendChild(clone);
    panel.appendChild(closeBtn);
    panel.appendChild(stage);
    root.appendChild(panel);

    closeBtn.onclick = closeMermaidZoom;
    /* 点遮罩关闭：按下点落在面板上时不算数。浏览器把 click 派发给按下/松开
       目标的最近公共祖先——在面板里按住、拖到遮罩上松开时祖先就是遮罩，只看
       event.target 会把这次拖拽误判成「点了遮罩」而关掉预览。 */
    var pressOnContent = false;
    root.onpointerdown = function (e) { pressOnContent = e.target !== root; };
    root.onpointercancel = function () { pressOnContent = false; };
    root.onclick = function (e) {
        var dismiss = e.target === root && !pressOnContent;
        pressOnContent = false;
        if (dismiss) closeMermaidZoom();
    };
    mermaidZoomKeyHandler = function (e) {
        if (e.key === 'Escape') {
            e.preventDefault();
            closeMermaidZoom();
        }
    };
    document.addEventListener('keydown', mermaidZoomKeyHandler);
    root.classList.add('is-open');
    root.setAttribute('aria-hidden', 'false');
    initUiHoverTips(root);
    requestAnimationFrame(function () { closeBtn.focus(); });
}

function getMermaidSvgSize(svg) {
    var box = svg && svg.viewBox && svg.viewBox.baseVal ? svg.viewBox.baseVal : null;
    var w = box && box.width ? box.width : 0;
    var h = box && box.height ? box.height : 0;
    if (!w || !h) {
        var rect = svg.getBoundingClientRect ? svg.getBoundingClientRect() : null;
        w = rect && rect.width ? rect.width : w;
        h = rect && rect.height ? rect.height : h;
    }
    w = Math.max(1, Math.ceil(w || 1200));
    h = Math.max(1, Math.ceil(h || 800));
    return { width: w, height: h };
}

function triggerDownloadBlob(blob, filename) {
    if (!blob) return;
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
}

function downloadMermaidPng(sourceEl) {
    if (!sourceEl) return;
    var svg = sourceEl.querySelector('svg');
    if (!svg) return;
    var size = getMermaidSvgSize(svg);
    var clone = svg.cloneNode(true);
    clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
    clone.setAttribute('width', String(size.width));
    clone.setAttribute('height', String(size.height));
    if (!clone.getAttribute('viewBox')) clone.setAttribute('viewBox', '0 0 ' + size.width + ' ' + size.height);
    var xml = new XMLSerializer().serializeToString(clone);
    var svgBlob = new Blob([xml], { type: 'image/svg+xml;charset=utf-8' });
    var url = URL.createObjectURL(svgBlob);
    var img = new Image();
    img.onload = function () {
        try {
            var scale = Math.min(3, Math.max(1, window.devicePixelRatio || 1));
            var canvas = document.createElement('canvas');
            canvas.width = Math.ceil(size.width * scale);
            canvas.height = Math.ceil(size.height * scale);
            var ctx = canvas.getContext('2d');
            if (!ctx) throw new Error('canvas unavailable');
            ctx.scale(scale, scale);
            ctx.fillStyle = getUiThemeCanvasBackground();
            ctx.fillRect(0, 0, size.width, size.height);
            ctx.drawImage(img, 0, 0, size.width, size.height);
            canvas.toBlob(function (blob) {
                triggerDownloadBlob(blob, 'mermaid-' + new Date().toISOString().replace(/[:.]/g, '-') + '.png');
            }, 'image/png');
        } catch (e) {
            triggerDownloadBlob(svgBlob, 'mermaid-' + new Date().toISOString().replace(/[:.]/g, '-') + '.svg');
        } finally {
            URL.revokeObjectURL(url);
        }
    };
    img.onerror = function () {
        URL.revokeObjectURL(url);
        triggerDownloadBlob(svgBlob, 'mermaid-' + new Date().toISOString().replace(/[:.]/g, '-') + '.svg');
    };
    img.src = url;
}

function enhanceMermaidZoom(el) {
    if (!el || el.classList.contains('mermaid-error')) return;
    if (el.querySelector('.mermaid-zoom-btn')) return;
    if (!el.querySelector('svg')) return;
    el.classList.add('mermaid-has-zoom');
    var downloadBtn = document.createElement('button');
    downloadBtn.type = 'button';
    downloadBtn.className = 'mermaid-download-btn';
    downloadBtn.setAttribute('aria-label', '下载保存 Mermaid 流程图为图片');
    downloadBtn.setAttribute('data-ui-tip', '下载图片');
    downloadBtn.innerHTML = MERMAID_DOWNLOAD_SVG;
    downloadBtn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        downloadMermaidPng(el);
    });
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'mermaid-zoom-btn';
    btn.setAttribute('aria-label', '放大显示 Mermaid 流程图');
    btn.setAttribute('data-ui-tip', '放大显示');
    btn.innerHTML = MERMAID_ZOOM_SVG;
    btn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        openMermaidZoom(el);
    });
    el.appendChild(downloadBtn);
    el.appendChild(btn);
    initUiHoverTips(el);
}

function upgradeMermaidBlocks(root) {
    if (!root) return;
    root.querySelectorAll('pre > code').forEach(function (codeEl) {
        var cls = codeEl.getAttribute('class') || '';
        if (!/\bmermaid\b/.test(cls)) return;
        var pre = codeEl.parentNode;
        if (!pre || pre.tagName !== 'PRE') return;
        var div = document.createElement('div');
        div.className = 'mermaid';
        div.textContent = normalizeMermaidSource(codeEl.textContent || '');
        pre.parentNode.replaceChild(div, pre);
    });
}

/** 无盘符、无路径分隔符的「纯文件名 + 已知后缀」→ 相对工作区根解析 */
function makeHrefFromAutoLinkToken(s) {
    var t = cleanPathTokenForLink(s);
    if (!t) return null;
    if (/^https?:\/\//i.test(t)) return t;
    var m = /^([A-Za-z]):[\\/](.*)$/.exec(t);
    if (m) {
        var rest = (m[2] || '').replace(/\\/g, '/');
        return fileUrlFromFsPath(m[1].toUpperCase() + ':/' + rest);
    }
    if (t.charAt(0) === '/' && t.charAt(1) !== '/') {
        var unixWorkDir = getActiveWorkDir().replace(/\/+$/, '');
        if (unixWorkDir.charAt(0) === '/' && (t === unixWorkDir || t.indexOf(unixWorkDir + '/') === 0)) {
            return fileUrlFromFsPath(t);
        }
        if (!workspaceRelativePathAutoLinkOk(t)) return null;
        var w = getActiveWorkDir();
        var abs = joinWorkDirAndRelativeSlashPath(w, t);
        if (abs) return fileUrlFromFsPath(abs);
    }
    if (workspaceRelativePathNoSlashAutoLinkOk(t)) {
        var wr = getActiveWorkDir();
        if (!wr) return null;
        var absRel = pathJoinBaseName(wr, t.replace(/\\/g, '/'));
        if (absRel) return fileUrlFromFsPath(absRel);
    }
    return null;
}

/**
 * 解析为可交给 /api/open-workspace-file 的路径：工作区相对、Windows/UNC 绝对路径（均由服务端校验须在 WORK_DIR 内）。
 */
function pathTokenToWorkspaceOpenRel(token) {
    var t = cleanPathTokenForLink(token);
    if (!t || /^https?:\/\//i.test(t)) return null;
    var w = getActiveWorkDir();
    var uncFlat = t.replace(/\//g, '\\');
    if (/^\\\\([^\\]+)\\([^\\]+)/i.test(uncFlat)) {
        return uncFlat;
    }
    var win = /^([A-Za-z]):[\\/](.*)$/.exec(t);
    if (win) {
        var rest = (win[2] || '').replace(/\\/g, '/');
        var absNorm = (win[1].toUpperCase() + ':/' + rest).replace(/\/+/g, '/');
        return absNorm;
    }
    if (!w) return null;
    var slashRooted = t.replace(/\\/g, '/');
    if (slashRooted.charAt(0) === '/' && slashRooted.charAt(1) !== '/') {
        var unixRoot = String(w || '').replace(/\\/g, '/').replace(/\/+$/, '');
        if (unixRoot.charAt(0) === '/'
            && (slashRooted === unixRoot || slashRooted.indexOf(unixRoot + '/') === 0)) {
            return slashRooted;
        }
        var wDrive = /^([A-Za-z]):[\\/]/.exec(String(w || ''));
        if (wDrive) {
            var rootedAbs = (wDrive[1].toUpperCase() + ':' + slashRooted).replace(/\/+/g, '/');
            var rootedRel = workspaceRelFromNormalizedAbs(rootedAbs, w);
            if (rootedRel != null) return rootedAbs;
        }
        if (!workspaceRelativePathAutoLinkOk(slashRooted)) return null;
        return typeof workspaceAbsolutePath === 'function' ? workspaceAbsolutePath(slashRooted) : slashRooted.replace(/^\/+/, '');
    }
    if (t === '.env' && typeof window.__APP_DOTENV_PATH__ === 'string' && window.__APP_DOTENV_PATH__) {
        return window.__APP_DOTENV_PATH__;
    }
    var relPath = stripWorkspaceRootPrefixFromRelPath(t);
    if (workspaceRelativePathNoSlashAutoLinkOk(relPath)) return typeof workspaceAbsolutePath === 'function' ? workspaceAbsolutePath(relPath) : relPath;
    return null;
}

function decodeMarkdownHrefPathTarget(href) {
    var raw = String(href || '').trim();
    if (!raw) return '';
    try { raw = decodeURI(raw); } catch (e) { /* keep raw */ }
    raw = decodePathPercentEscapes(raw);
    try { raw = decodeURIComponent(raw); } catch (e2) { /* keep partially decoded raw */ }
    return stripPathWrappingQuotes(trimTrailingPathPunct(raw));
}

function markdownHrefToWorkspaceOpenRel(href) {
    var raw = decodeMarkdownHrefPathTarget(href);
    if (!raw || raw.charAt(0) === '#') return null;
    if (/^(https?|mailto|tel|javascript|data|blob):/i.test(raw)) return null;
    if (/^[A-Za-z][A-Za-z0-9+.-]*:/i.test(raw) && !/^[A-Za-z]:[\\/]/.test(raw) && !/^file:\/\//i.test(raw)) {
        return null;
    }
    var rel = pathTokenToWorkspaceOpenRel(raw);
    if (rel) return rel;
    if (/^file:\/\//i.test(raw)) {
        var fsPath = raw.replace(/^file:\/\/\/?/i, '');
        fsPath = decodePathPercentEscapes(fsPath);
        if (/^[A-Za-z]:[\\/]/.test(fsPath)) return fsPath.replace(/\\/g, '/');
        return '/' + fsPath.replace(/^\/+/, '').replace(/\\/g, '/');
    }
    if (/^[A-Za-z]:[\\/]/.test(raw) || /^\\\\/.test(raw)) return raw.replace(/\\/g, '/');
    var relative = stripWorkspaceRootPrefixFromRelPath(raw);
    return typeof workspaceAbsolutePath === 'function' ? workspaceAbsolutePath(relative) : relative;
}

function workspaceOpenDisplayLabel(original, wsRel) {
    var rel = String(wsRel || '').replace(/\\/g, '/').replace(/\/+$/, '');
    var name = rel.split('/').filter(Boolean).pop();
    if (name) return '@' + name;
    var raw = stripPathWrappingQuotes(trimTrailingPathPunct(original || ''));
    name = raw.replace(/\\/g, '/').replace(/\/+$/, '').split('/').filter(Boolean).pop();
    return name ? ('@' + name) : raw;
}

function normalizeInputPathTokenIdentity(path) {
    var s = stripPathWrappingQuotes(String(path || '').trim()).replace(/\\/g, '/').replace(/\/+$/, '');
    if (/^[A-Za-z]:\//.test(s) || /^\/\//.test(s)) return s.toLowerCase();
    return s;
}

function uniqueInputPathDisplayLabel(original, wsRel, preferredLabel) {
    var stored = stripPathWrappingQuotes(original || '');
    var storedIdentity = normalizeInputPathTokenIdentity(stored);
    if (!preferredLabel) preferredLabel = workspaceOpenDisplayLabel(original, wsRel);
    if (!preferredLabel) return '';
    if (!inputPathTokenMap[preferredLabel]
        || normalizeInputPathTokenIdentity(inputPathTokenMap[preferredLabel]) === storedIdentity) {
        return preferredLabel;
    }

    var rel = String(wsRel || '').replace(/\\/g, '/').replace(/^\/+/, '').replace(/\/+$/, '');
    var parts = rel.split('/').filter(Boolean);
    var candidates = [];
    if (parts.length >= 2) candidates.push('@' + parts.slice(-2).join('/'));
    if (parts.length >= 3) candidates.push('@' + parts.join('/'));
    candidates.push(preferredLabel + '#' + String(Object.keys(inputPathTokenMap).length + 1));

    for (var i = 0; i < candidates.length; i += 1) {
        var label = candidates[i];
        if (!inputPathTokenMap[label]
            || normalizeInputPathTokenIdentity(inputPathTokenMap[label]) === storedIdentity) {
            return label;
        }
    }
    return candidates[candidates.length - 1];
}

function workspaceOpenTipPath(original, wsRel) {
    var raw = cleanPathTokenForLink(original || '');
    if (/^[A-Za-z]:[\\/]/.test(raw) || /^\\\\/.test(raw)) return raw;
    if (raw.charAt(0) === '/' && raw.charAt(1) !== '/') return raw;
    var rel = String(wsRel || raw || '').replace(/\\/g, '/').replace(/^\/+/, '');
    if (/^[A-Za-z]:\//.test(rel) || /^\\\\/.test(rel)) return rel.replace(/\//g, '\\');
    var w = getActiveWorkDir();
    if (!w || !rel) return rel || raw;
    var joined = pathJoinBaseName(w, rel);
    return String(w).charAt(0) === '/' ? joined : joined.replace(/\//g, '\\');
}

function escapeRegExpLiteral(s) {
    return String(s || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function quotePromptPath(p) {
    var t = stripPathWrappingQuotes(String(p || '').trim());
    if (!t) return '';
    return '"' + t.replace(/"/g, '\\"') + '"';
}

function inputQuotedWindowsPathRegex() {
    return /(["'])([A-Za-z]:[\\/][^"'\r\n]+)\1/g;
}

var _inputKnownExtWinPathRe = null;
function inputKnownExtWindowsPathRegex() {
    if (!_inputKnownExtWinPathRe) {
        _inputKnownExtWinPathRe = new RegExp('(^|[\\s(（\\[])([A-Za-z]:[\\\\/][^\\r\\n"\\\'<>|]+?\\.(' + LINKIFY_EXT_FRAGMENT + '))(?=$|[\\s,，。;；:：)）\\]】])', 'gi');
    }
    _inputKnownExtWinPathRe.lastIndex = 0;
    return _inputKnownExtWinPathRe;
}

function inputSimpleWindowsPathRegex() {
    return /(^|[\s(（\[])([A-Za-z]:(?:\\|\/)(?:(?:[^\\/:*?"<>|\s\r\n]+)(?:\\|\/))*[^\\/:*?"<>|\s\r\n]+)(?=$|[\s,，。;；:：)）\]】])/g;
}

function ensureInputPathChipHost() {
    var host = document.getElementById('input-path-chips');
    if (host || !messageInput) return host;
    var wrapper = messageInput.closest ? messageInput.closest('.input-wrapper') : null;
    var panel = wrapper && wrapper.parentNode;
    if (!panel || !wrapper) return null;
    host = document.createElement('div');
    host.id = 'input-path-chips';
    host.className = 'input-path-chips';
    panel.insertBefore(host, wrapper);
    return host;
}

function clearInputPathTokens() {
    Object.keys(inputPathTokenMap).forEach(function (k) { delete inputPathTokenMap[k]; });
    refreshInputPathChips();
}

function removeInputPathToken(label) {
    if (!label || !messageInput) return;
    delete inputPathTokenMap[label];
    var text = String(messageInput.value || '');
    var re = new RegExp('(?:\\s*)' + escapeRegExpLiteral(label), 'g');
    messageInput.value = text.replace(re, '').replace(/[ \t]{2,}/g, ' ').trimStart();
    refreshInputPathChips();
    autoResizeTextarea();
    try { messageInput.focus(); } catch (e) {}
}

function removeInputPathTokenForPath(path) {
    var identity = normalizeInputPathTokenIdentity(path);
    if (!identity || !messageInput) return false;
    var label = Object.keys(inputPathTokenMap).find(function (candidate) {
        return normalizeInputPathTokenIdentity(inputPathTokenMap[candidate]) === identity;
    });
    if (!label) return false;
    removeInputPathToken(label);
    return true;
}

if (typeof window !== 'undefined') window.removeInputPathTokenForPath = removeInputPathTokenForPath;

function inputPathHasStructuredAttachment(path) {
    var picker = typeof window !== 'undefined' && window.MyAgentPathPicker;
    if (!picker || typeof picker.chatAttachments !== 'function') return false;
    var identity = normalizeInputPathTokenIdentity(path);
    if (!identity) return false;
    return picker.chatAttachments(messageInput).some(function (attachment) {
        return attachment && normalizeInputPathTokenIdentity(attachment.path) === identity;
    });
}

function refreshInputPathChips() {
    var host = ensureInputPathChipHost();
    if (!host || !messageInput) return;
    var text = String(messageInput.value || '');
    var labels = Object.keys(inputPathTokenMap).filter(function (label) {
        return label && text.indexOf(label) >= 0
            && !inputPathHasStructuredAttachment(inputPathTokenMap[label]);
    });
    if (!labels.length) {
        host.innerHTML = '';
        host.classList.remove('is-visible');
        return;
    }
    host.innerHTML = '';
    labels.forEach(function (label) {
        var stored = inputPathTokenMap[label];
        var rel = pathTokenToWorkspaceOpenRel(stored);
        if (!rel) return;
        var chip = document.createElement('span');
        chip.className = 'input-path-chip';
        var a = document.createElement('a');
        a.href = '#';
        a.className = 'input-path-chip-link msg-link-workspace-open';
        a.dataset.workspaceOpen = rel;
        a.textContent = label;
        a.setAttribute('data-ui-tip', String(stored || rel));
        var rm = document.createElement('button');
        rm.type = 'button';
        rm.className = 'input-path-chip-remove';
        rm.setAttribute('aria-label', '移除 ' + label);
        rm.setAttribute('data-ui-tip', '移除文件路径');
        rm.innerHTML = (window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('close') : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="close"></span>';
        rm.addEventListener('click', function (ev) {
            ev.preventDefault();
            ev.stopPropagation();
            removeInputPathToken(label);
        });
        chip.appendChild(a);
        chip.appendChild(rm);
        host.appendChild(chip);
    });
    host.classList.toggle('is-visible', !!host.children.length);
}

function rewriteInputWorkspacePaths() {
    if (!messageInput || inputPathRewriteGuard) return;
    var raw = String(messageInput.value || '');
    var changed = false;
    var selectionStart = messageInput.selectionStart;
    var selectionEnd = messageInput.selectionEnd;
    var selectionDirection = messageInput.selectionDirection;
    function replacePathToken(match, prefix, path) {
        var rel = pathTokenToWorkspaceOpenRel(path);
        if (!rel) return match;
        var label = uniqueInputPathDisplayLabel(path, rel, workspaceOpenDisplayLabel(path, rel));
        if (!label) return match;
        inputPathTokenMap[label] = stripPathWrappingQuotes(path);
        changed = true;
        return (prefix || '') + label;
    }
    function replacePaths(text, pattern, quoted) {
        var delta = 0;
        return text.replace(pattern, function (match, prefix, path) {
            var offset = arguments[arguments.length - 2];
            var replacement = replacePathToken(match, quoted ? '' : prefix, path);
            if (replacement === match) return match;
            var start = offset + delta + (quoted ? 0 : prefix.length);
            var end = offset + delta + match.length;
            var difference = replacement.length - match.length;
            function mapPosition(position) {
                if (position <= start) return position;
                // A position inside the replaced path lands just after its label.
                if (position < end) return offset + delta + replacement.length;
                return position + difference;
            }
            selectionStart = mapPosition(selectionStart);
            selectionEnd = mapPosition(selectionEnd);
            delta += difference;
            return replacement;
        });
    }
    var next = replacePaths(raw, inputQuotedWindowsPathRegex(), true);
    next = replacePaths(next, inputKnownExtWindowsPathRegex(), false);
    next = replacePaths(next, inputSimpleWindowsPathRegex(), false);
    if (changed && next !== raw) {
        inputPathRewriteGuard = true;
        try {
            messageInput.value = next;
            messageInput.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
        } finally {
            inputPathRewriteGuard = false;
        }
    }
    refreshInputPathChips();
}

function expandInputPathTokens(text) {
    var out = String(text || '');
    Object.keys(inputPathTokenMap)
        .sort(function (a, b) { return b.length - a.length; })
        .forEach(function (label) {
            var stored = inputPathTokenMap[label];
            if (!stored || out.indexOf(label) < 0) return;
            out = out.replace(new RegExp(escapeRegExpLiteral(label), 'g'), quotePromptPath(stored));
        });
    return out;
}

/** 整段文本是否仅为可链转的 Windows 绝对路径（用于行内 code 内路径） */
function isEntireTextNodeWindowsPath(raw) {
    var t = cleanPathTokenForLink(raw);
    if (!t) return false;
    return /^([A-Za-z]):[\\/](?:(?:[^\\/:*?"<>|\r\n]+)(?:\\|\/))*[^\\/:*?"<>|\r\n]+$/i.test(t);
}


/** 行内 code 内整段为 `/工作区相对/路径.ext` 时亦允许链转（否则反引号路径永不可点） */
function isEntireWorkspaceSlashPathLinkable(raw) {
    var t = cleanPathTokenForLink(raw);
    return workspaceRelativePathAutoLinkOk(t);
}

function isEntireWorkspaceRelativePathLinkable(raw) {
    var t = cleanPathTokenForLink(raw);
    return workspaceRelativePathNoSlashAutoLinkOk(t);
}

/** 行内 code 内整段为 UNC \\server\share\... 时允许「本机打开」链转 */
function isEntireTextNodeUncPath(raw) {
    var t = cleanPathTokenForLink(raw);
    if (!t) return false;
    var u = t.replace(/\//g, '\\');
    return /^\\\\[^\\]+\\[^\\]+(?:\\[^\\]*)*$/i.test(u);
}

var _assistMsgLinkifyRe = null;
function getAssistMsgLinkifyRegex() {
    if (!_assistMsgLinkifyRe) {
        // 「/路径」前仅排除 ASCII 字母，避免 2023/文件、中文后接 / 等无法匹配；仍可抑制 ARPU/DOU（U 为字母）
        _assistMsgLinkifyRe = new RegExp(
            '((["\'])(?:(?:[A-Za-z]:(?:\\\\|\\/)|\\\\\\\\|\\/(?![\\s\\/]))|(?=[^"\'\\r\\n]*[\\\\/]))[^"\'\\r\\n]+?\\.(?:' + LINKIFY_EXT_FRAGMENT + ')\\b\\2|' +
            'https?:\\/\\/[^\\s<>\'"]+|' +
            '\\\\\\\\(?:(?:[^\\\\\\/:*?"<>|\\r\\n]+)\\\\)+(?:[^\\\\\\/:*?"<>|\\r\\n]+)|' +
            '[A-Za-z]:(?:\\\\|\\/)(?:(?:[^\\\\/:*?"<>|\\r\\n]+)(?:\\\\|\\/))*[^\\\\/:*?"<>|\\r\\n]+|' +
            '(?<![A-Za-z])\\/(?![\\s\\/])[^\\s<>\'"]+|' +
            '(?<![A-Za-z0-9./\\\\])(?:[^\\s<>\'"/\\\\:]+(?:[\\\\/][^\\s<>\'"/\\\\:]+)+\\.(' + LINKIFY_EXT_FRAGMENT + ')\\b))',
            'gi'
        );
    }
    return _assistMsgLinkifyRe;
}

function tryLinkifyEntirePathTextNode(textNode, raw) {
    var token = String(raw || '').trim();
    if (!token) return false;
    var wsRel = pathTokenToWorkspaceOpenRel(token);
    var href = wsRel ? null : makeHrefFromAutoLinkToken(token);
    if (!wsRel && !href) return false;
    var a = document.createElement('a');
    a.className = wsRel ? 'msg-link-auto msg-link-workspace-open' : 'msg-link-auto';
    a.textContent = cleanPathTokenForLink(token) || token;
    if (wsRel) {
        a.href = '#';
        a.setAttribute('data-workspace-open', wsRel);
        a.setAttribute('data-ui-tip', workspaceOpenTipPath(token, wsRel));
        bindUiHoverTip(a);
    } else {
        a.href = href;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
    }
    textNode.parentNode.replaceChild(a, textNode);
    return true;
}

function linkifySingleTextNode(textNode) {
    var raw = textNode.nodeValue;
    if (!raw) return;
    var parent = textNode.parentElement;
    if (!parent || parent.closest('a, pre, script, style, textarea, svg')) return;
    var inInlineCode = !!parent.closest('code');
    if (inInlineCode) {
        if (!isEntireTextNodeWindowsPath(raw) && !isEntireWorkspaceSlashPathLinkable(raw) && !isEntireWorkspaceRelativePathLinkable(raw) && !isEntireTextNodeUncPath(raw)) return;
        if (tryLinkifyEntirePathTextNode(textNode, raw)) return;
    }
    var rawForLink = linkifyNormalizePathToken(raw);
    var re = getAssistMsgLinkifyRegex();
    re.lastIndex = 0;
    var parts = [];
    var last = 0;
    var m;
    while ((m = re.exec(rawForLink)) !== null) {
        var matchStart = m.index;
        var matchEnd = m.index + m[0].length;
        var qBefore = rawForLink.charAt(matchStart - 1);
        var qAfter = rawForLink.charAt(matchEnd);
        if ((qBefore === '"' || qBefore === "'") && qAfter === qBefore) {
            matchStart -= 1;
            matchEnd += 1;
        }
        if (matchStart > last) parts.push({ k: 't', s: rawForLink.slice(last, matchStart) });
        parts.push({ k: 'l', s: m[0] });
        last = matchEnd;
    }
    if (last < rawForLink.length) parts.push({ k: 't', s: rawForLink.slice(last) });
    var hasLink = false;
    for (var pi = 0; pi < parts.length; pi++) {
        if (parts[pi].k === 'l') { hasLink = true; break; }
    }
    if (!hasLink) return;
    var frag = document.createDocumentFragment();
    parts.forEach(function (p) {
        if (p.k === 't') frag.appendChild(document.createTextNode(p.s));
        else {
            var wsRel = pathTokenToWorkspaceOpenRel(p.s);
            var show = cleanPathTokenForLink(p.s);
            if (wsRel) {
                var aw = document.createElement('a');
                aw.href = '#';
                aw.setAttribute('data-workspace-open', wsRel);
                aw.className = 'msg-link-auto msg-link-workspace-open';
                aw.setAttribute('data-ui-tip', workspaceOpenTipPath(p.s, wsRel));
                bindUiHoverTip(aw);
                aw.textContent = show || p.s;
                frag.appendChild(aw);
            } else {
                var href = makeHrefFromAutoLinkToken(p.s);
                if (!href) frag.appendChild(document.createTextNode(p.s));
                else {
                    var ah = document.createElement('a');
                    ah.href = href;
                    ah.target = '_blank';
                    ah.rel = 'noopener noreferrer';
                    ah.className = 'msg-link-auto';
                    ah.textContent = show || p.s;
                    frag.appendChild(ah);
                }
            }
        }
    });
    textNode.parentNode.replaceChild(frag, textNode);
}

function upgradeWorkspacePathMarkdownLinks(root) {
    if (!root) return;
    root.querySelectorAll('span[data-ga-workspace-link]').forEach(function (span) {
        var rel = span.getAttribute('data-ga-workspace-link') || '';
        var raw = span.getAttribute('data-ga-workspace-raw') || rel;
        if (!rel) return;
        var a = document.createElement('a');
        a.href = '#';
        a.setAttribute('data-workspace-open', rel);
        a.className = 'msg-link-workspace-open';
        a.setAttribute('data-ui-tip', workspaceOpenTipPath(raw, rel));
        a.textContent = span.textContent || raw || rel;
        bindUiHoverTip(a);
        if (span.parentNode) span.parentNode.replaceChild(a, span);
    });
    root.querySelectorAll('a[href]').forEach(function (a) {
        if (!a || a.classList.contains('msg-link-workspace-open')) return;
        var href = a.getAttribute('href') || '';
        var originalPathForTip = '';
        var marker = /^#ga-workspace-path=(.+)$/i.exec(href);
        if (marker) {
            var markerValue = marker[1];
            var rawIdx = markerValue.indexOf('&raw=');
            if (rawIdx >= 0) {
                var relPart = markerValue.slice(0, rawIdx);
                var rawPart = markerValue.slice(rawIdx + 5);
                try { href = decodeURIComponent(relPart); } catch (e0) { href = relPart; }
                try { originalPathForTip = decodeURIComponent(rawPart); } catch (e1) { originalPathForTip = rawPart; }
            } else {
                try { href = decodeURIComponent(markerValue); } catch (e2) { href = markerValue; }
            }
        }
        var raw = href;
        try { raw = decodeURI(raw); } catch (e) {}
        var rel = markdownHrefToWorkspaceOpenRel(href);
        if (!rel && /^file:\/\//i.test(raw)) {
            var fsPath = raw.replace(/^file:\/\/\/?/i, '');
            try { fsPath = decodeURIComponent(fsPath); } catch (e2) {}
            if (/^[A-Za-z]:\//.test(fsPath)) rel = pathTokenToWorkspaceOpenRel(fsPath);
            else rel = pathTokenToWorkspaceOpenRel('/' + fsPath.replace(/^\/+/, ''));
        }
        if (!rel) return;
        a.href = '#';
        a.setAttribute('data-workspace-open', rel);
        a.classList.add('msg-link-workspace-open');
        a.setAttribute('data-ui-tip', workspaceOpenTipPath(originalPathForTip || raw, rel));
        bindUiHoverTip(a);
    });
}

function linkifyAssistantTextNodes(root) {
    if (!root) return;
    upgradeWorkspacePathMarkdownLinks(root);
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    var batch = [];
    var n;
    while ((n = walker.nextNode())) {
        var p = n.parentElement;
        if (!p || p.closest('a, pre, script, style, textarea, .mermaid')) continue;
        if (p.closest('code') && !isEntireTextNodeWindowsPath(n.nodeValue) && !isEntireWorkspaceSlashPathLinkable(n.nodeValue) && !isEntireWorkspaceRelativePathLinkable(n.nodeValue) && !isEntireTextNodeUncPath(n.nodeValue)) continue;
        var nv = n.nodeValue;
        var nvNorm = linkifyNormalizePathToken(nv);
        if (!nv || (!/https?:\/\/|["'][A-Za-z]:[\\/]|[A-Za-z]:[\\/]|\/\S/.test(nvNorm) && !nvNorm.startsWith('\\\\') && !linkifyKnownExtRegex().test(nvNorm))) continue;
        batch.push(n);
    }
    batch.forEach(linkifySingleTextNode);
}

function ensureExternalMessageLinksOpenInNewTab(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('a[href]').forEach(function (a) {
        if (!a || a.hasAttribute('data-workspace-open')) return;
        var href = String(a.getAttribute('href') || '').trim();
        if (!/^(https?:)?\/\//i.test(href)) return;
        a.target = '_blank';
        var rel = String(a.getAttribute('rel') || '').trim();
        var tokens = rel ? rel.split(/\s+/) : [];
        ['noopener', 'noreferrer'].forEach(function (token) {
            if (tokens.indexOf(token) < 0) tokens.push(token);
        });
        a.setAttribute('rel', tokens.join(' '));
    });
}

function scheduleMermaidRun(root) {
    registerMermaidLazy(root);
}

async function runMermaidElementOnce(el) {
    if (!el || !el.isConnected) return;
    if (el.getAttribute('data-processed') === 'true'
        || el.getAttribute('data-mermaid-loading') === 'true'
        || el.classList.contains('mermaid-error')) return;
    el.setAttribute('data-mermaid-loading', 'true');
    try {
        var mermaidApi = window.mermaid;
        if (!mermaidApi) {
            if (typeof globalThis.loadMyAgentMermaid !== 'function') {
                throw new Error('Mermaid renderer is unavailable');
            }
            mermaidApi = await globalThis.loadMyAgentMermaid();
        }
        if (!el.isConnected) return;
        ensureMermaidInitialized(mermaidApi);
        var cleaned = normalizeMermaidSource(el.textContent || '');
        if (!cleaned) return;
        el.textContent = cleaned;
        if (!el.id) el.id = 'mermaid-embed-' + (++mermaidIdSeq);
        try {
            await mermaidApi.parse(cleaned);
        } catch (errParse) {
            showMermaidRenderError(el, cleaned, errParse);
            return;
        }
        try {
            await mermaidApi.run({ nodes: [el], suppressErrors: false });
            enhanceMermaidZoom(el);
        } catch (errRun) {
            showMermaidRenderError(el, cleaned, errRun);
        }
    } catch (errLoad) {
        showMermaidRenderError(el, normalizeMermaidSource(el.textContent || ''), errLoad);
    } finally {
        el.removeAttribute('data-mermaid-loading');
    }
}

function ensureMermaidIoObserver() {
    if (mermaidIoObserver || typeof IntersectionObserver === 'undefined') return null;
    mermaidIoObserver = new IntersectionObserver(function (entries) {
        entries.forEach(function (en) {
            if (!en.isIntersecting) return;
            var el = en.target;
            if (!el.classList.contains('mermaid') || el.getAttribute('data-processed') === 'true') {
                if (mermaidIoObserver) mermaidIoObserver.unobserve(el);
                return;
            }
            if (mermaidIoObserver) mermaidIoObserver.unobserve(el);
            runMermaidElementOnce(el);
        });
    }, { root: null, rootMargin: '100px 0px 160px 0px', threshold: 0 });
    return mermaidIoObserver;
}

function registerMermaidLazy(root) {
    if (!root) return;
    var nodes = Array.from(root.querySelectorAll('.mermaid:not([data-processed]):not(.mermaid-error)'));
    if (!nodes.length) return;
    var obs = ensureMermaidIoObserver();
    if (!obs) {
        requestAnimationFrame(function () {
            (async function () {
                for (var i = 0; i < nodes.length; i += 1) {
                    await runMermaidElementOnce(nodes[i]);
                }
            })();
        });
        return;
    }
    nodes.forEach(function (el) {
        try {
            obs.observe(el);
        } catch (e) {
            runMermaidElementOnce(el);
        }
    });
}

function wrapMessageTables(container) {
    if (!container) return;
    container.querySelectorAll('table').forEach(function (table) {
        var parent = table.parentElement;
        if (parent && parent.classList && parent.classList.contains('msg-table-scroll')) return;
        var wrap = document.createElement('div');
        wrap.className = 'msg-table-scroll';
        if (table.parentNode) table.parentNode.insertBefore(wrap, table);
        wrap.appendChild(table);
    });
}

function unwrapMarkdownDelTags(container) {
    if (!container) return;
    container.querySelectorAll('del').forEach(function (el) {
        var parent = el.parentNode;
        if (!parent) return;
        while (el.firstChild) parent.insertBefore(el.firstChild, el);
        parent.removeChild(el);
    });
}

function enhanceAssistantMessageContent(div) {
    if (!div) return;
    unwrapMarkdownDelTags(div);
    wrapMessageTables(div);
    upgradeMermaidBlocks(div);
    linkifyAssistantTextNodes(div);
    upgradeWorkspaceMedia(div);
    ensureExternalMessageLinksOpenInNewTab(div);
    scheduleMermaidRun(div);
}

let markedOptionsApplied = false;
function stripMarkdownPathLinkWrapper(s) {
    var t = String(s || '').trim();
    var changed = true;
    var pairs = [
        ['**', '**'],
        ['__', '__'],
        ['~~', '~~'],
        ['`', '`'],
        ['*', '*'],
        ['_', '_'],
        ['"', '"'],
        ["'", "'"],
        ['“', '”'],
        ['‘', '’']
    ];
    while (changed && t.length >= 2) {
        changed = false;
        for (var i = 0; i < pairs.length; i += 1) {
            var open = pairs[i][0];
            var close = pairs[i][1];
            if (t.length > open.length + close.length && t.indexOf(open) === 0 && t.slice(-close.length) === close) {
                t = t.slice(open.length, t.length - close.length).trim();
                changed = true;
                break;
            }
        }
    }
    return t;
}

function normalizeExplicitMarkdownPathLinkMatch(match, label, dest) {
    var cleanLabel = stripMarkdownPathLinkWrapper(label);
    var rawDest = String(dest || '').trim();
    // A regular CommonMark destination may be followed by a quoted title.
    // It is already valid Markdown and must not be mistaken for one path with spaces.
    if (/^(?:<[^>\r\n]+>|\S+)\s+(?:"[^"\r\n]*"|'[^'\r\n]*'|\([^\)\r\n]*\))$/.test(rawDest)) return match;
    var angleWrapped = rawDest.length >= 2 && rawDest.charAt(0) === '<' && rawDest.charAt(rawDest.length - 1) === '>';
    var cleanDest = angleWrapped
        ? rawDest.slice(1, -1).trim()
        : stripMarkdownPathLinkWrapper(rawDest);
    if (!cleanDest || !markdownHrefToWorkspaceOpenRel(cleanDest)) return match;
    // Quotes around a destination are parsed by CommonMark as a title when the
    // path contains spaces. Angle destinations preserve spaces and parentheses
    // while still giving Marked a normal link/image token.
    var needsAngleWrapper = angleWrapped || /[\s()<>]/.test(cleanDest);
    var markdownDest = needsAngleWrapper
        ? '<' + cleanDest.replace(/\\/g, '%5C').replace(/</g, '%3C').replace(/>/g, '%3E') + '>'
        : cleanDest;
    return '[' + cleanLabel + '](' + markdownDest + ')';
}

function findExplicitMarkdownLabelEnd(src, start) {
    var depth = 0;
    for (var i = start; i < src.length; i += 1) {
        var ch = src.charAt(i);
        if (ch === '\\') {
            i += 1;
            continue;
        }
        if (ch === '[') depth += 1;
        else if (ch === ']') {
            depth -= 1;
            if (depth === 0) return i;
        }
    }
    return -1;
}

function findExplicitMarkdownDestinationEnd(src, openParen) {
    var depth = 1;
    var quote = '';
    var inAngle = false;
    for (var i = openParen + 1; i < src.length; i += 1) {
        var ch = src.charAt(i);
        if (quote) {
            if (ch === quote) quote = '';
            continue;
        }
        if (inAngle) {
            if (ch === '>') inAngle = false;
            continue;
        }
        var beforeQuote = src.slice(openParen + 1, i);
        var quoteCanOpen = !beforeQuote.trim() || /\s/.test(src.charAt(i - 1));
        if (quoteCanOpen && (ch === '"' || ch === "'" || ch === '\u201c' || ch === '\u2018')) {
            quote = ch === '\u201c' ? '\u201d' : (ch === '\u2018' ? '\u2019' : ch);
            continue;
        }
        if (ch === '<') {
            inAngle = true;
            continue;
        }
        if (ch === '(') depth += 1;
        else if (ch === ')') {
            depth -= 1;
            if (depth === 0) return i;
        }
    }
    return -1;
}

function normalizeExplicitMarkdownPathLinksByScan(text) {
    var src = String(text || '');
    var out = '';
    var copiedUntil = 0;
    var pos = 0;
    while (pos < src.length) {
        var start = src.indexOf('[', pos);
        if (start < 0) break;
        var labelEnd = findExplicitMarkdownLabelEnd(src, start);
        if (labelEnd < 0 || src.charAt(labelEnd + 1) !== '(') {
            pos = start + 1;
            continue;
        }
        var destEnd = findExplicitMarkdownDestinationEnd(src, labelEnd + 1);
        if (destEnd < 0) {
            pos = start + 1;
            continue;
        }
        var match = src.slice(start, destEnd + 1);
        var label = src.slice(start + 1, labelEnd);
        var dest = src.slice(labelEnd + 2, destEnd);
        var normalized = normalizeExplicitMarkdownPathLinkMatch(match, label, dest);
        if (normalized !== match) {
            out += src.slice(copiedUntil, start) + normalized;
            copiedUntil = destEnd + 1;
        }
        pos = destEnd + 1;
    }
    return out + src.slice(copiedUntil);
}

function normalizeExplicitMarkdownPathLinksInPlainText(text) {
    var normalized = String(text || '')
        .replace(/([`*_~]{1,2})\[([^\]\r\n]+)\]\(([^)\r\n]+)\)\1/g, function (match, wrap, label, dest) {
            return normalizeExplicitMarkdownPathLinkMatch(match, label, dest);
        })
        .replace(/([`*_~]{1,2})\[([^\]\r\n]+)\]\1\(([^)\r\n]+)\)/g, function (match, wrap, label, dest) {
            return normalizeExplicitMarkdownPathLinkMatch(match, label, dest);
        })
        .replace(/\[([^\]\r\n]+)\]([`*_~]{1,2})\(([^)\r\n]+)\)\2/g, function (match, label, wrap, dest) {
            return normalizeExplicitMarkdownPathLinkMatch(match, label, dest);
        });
    return normalizeExplicitMarkdownPathLinksByScan(normalized);
}

function normalizeExplicitMarkdownPathLinksOutsideFences(text) {
    var src = String(text || '');
    var out = '';
    var buf = '';
    var inFence = false;
    var fenceMarker = '';
    var lineStart = true;
    function flushPlain() {
        if (buf) {
            out += normalizeExplicitMarkdownPathLinksInPlainText(buf);
            buf = '';
        }
    }
    for (var i = 0; i < src.length; i += 1) {
        var ch = src.charAt(i);
        var rest = src.slice(i);
        if (lineStart) {
            var fence = /^([ \t]{0,3})(`{3,}|~{3,})/.exec(rest);
            if (fence) {
                flushPlain();
                var fenceText = fence[0];
                var marker = fence[2].charAt(0);
                if (!inFence) {
                    inFence = true;
                    fenceMarker = marker;
                } else if (marker === fenceMarker) {
                    inFence = false;
                    fenceMarker = '';
                }
                out += fenceText;
                i += fenceText.length - 1;
                lineStart = false;
                continue;
            }
        }
        if (inFence) out += ch;
        else buf += ch;
        lineStart = ch === '\n' || ch === '\r';
    }
    flushPlain();
    return out;
}

function escapeMarkdownSingleTildes(text) {
    var src = String(text || '');
    var out = '';
    var inFence = false;
    var fenceMarker = '';
    var inCode = false;
    var lineStart = true;
    for (var i = 0; i < src.length; i += 1) {
        var ch = src.charAt(i);
        var rest = src.slice(i);
        if (lineStart) {
            var fence = /^([ \t]{0,3})(`{3,}|~{3,})/.exec(rest);
            if (fence) {
                var marker = fence[2].charAt(0);
                if (!inFence) {
                    inFence = true;
                    fenceMarker = marker;
                } else if (marker === fenceMarker) {
                    inFence = false;
                    fenceMarker = '';
                }
            }
        }
        if (!inFence && ch === '`') {
            var tickEnd = i + 1;
            while (tickEnd < src.length && src.charAt(tickEnd) === '`') tickEnd += 1;
            out += src.slice(i, tickEnd);
            i = tickEnd - 1;
            inCode = !inCode;
            lineStart = false;
            continue;
        }
        if (!inFence && !inCode && ch === '~') {
            out += '&#126;';
        } else {
            out += ch;
        }
        lineStart = ch === '\n' || ch === '\r';
    }
    return out;
}

function renderMarkdown(text, options) {
    if (!text) return '';
    var markdownParser = globalThis.marked;
    if (!markdownParser || typeof markdownParser.parse !== 'function') {
        return '<pre class="markdown-fallback">' + escapeHtml(String(text)) + '</pre>';
    }
    if (!markedOptionsApplied) {
        markedOptionsApplied = true;
        try {
            markdownParser.setOptions({ breaks: true, mangle: false, headerIds: false });
            configureWorkspaceMarkdownRenderer(markdownParser);
        } catch (e) { /* ignore */ }
    }
    var source = String(text);
    var mathItems = null;
    if (options && options.unicodeMath && typeof replaceMarkdownMathWithUnicode === 'function') {
        // Final cards show formulas as Unicode math instead of raw TeX. The scan
        // runs before Markdown parsing, so `_` / `*` inside a formula cannot turn
        // into emphasis; code spans and fences are skipped.
        var mathResult = replaceMarkdownMathWithUnicode(source);
        source = mathResult.text;
        mathItems = mathResult.items;
    }
    try {
        var html = markdownParser.parse(escapeMarkdownSingleTildes(normalizeExplicitMarkdownPathLinksOutsideFences(source)), { mangle: false, headerIds: false });
        if (mathItems && mathItems.length && typeof restoreUnicodeMathPlaceholders === 'function') {
            html = restoreUnicodeMathPlaceholders(html, mathItems);
        }
        return html;
    } catch (e) {
        return '<pre class="markdown-fallback">' + escapeHtml(String(text)) + '</pre>';
    }
}

const THINK_OPEN_TAG = '<think>';
const THINK_CLOSE_TAG = '</think>';

function appendThinkReasoning(parts, text) {
    var t = String(text || '').trim();
    if (t) parts.push(t);
}

function findTagOutsideBackticks(text, tag, start) {
    var src = String(text || '');
    var target = String(tag || '').toLowerCase();
    var lower = src.toLowerCase();
    var i = Math.max(0, Number(start) || 0);
    var codeTickLen = 0;
    while (i < src.length) {
        if (src.charAt(i) === '`') {
            var j = i + 1;
            while (j < src.length && src.charAt(j) === '`') j += 1;
            var runLen = j - i;
            if (!codeTickLen) codeTickLen = runLen;
            else if (runLen >= codeTickLen) codeTickLen = 0;
            i = j;
            continue;
        }
        if (!codeTickLen && lower.slice(i, i + target.length) === target) return i;
        i += 1;
    }
    return -1;
}

function removeTagOutsideBackticks(text, tag) {
    var src = String(text || '');
    var out = '';
    var pos = 0;
    while (pos < src.length) {
        var idx = findTagOutsideBackticks(src, tag, pos);
        if (idx < 0) {
            out += src.slice(pos);
            break;
        }
        out += src.slice(pos, idx);
        pos = idx + String(tag || '').length;
    }
    return out;
}

function splitThinkTagsForUi(raw) {
    var text = String(raw || '');
    var reasoning = [];
    var content = '';
    var pos = 0;
    while (pos < text.length) {
        var openIdx = findTagOutsideBackticks(text, THINK_OPEN_TAG, pos);
        if (openIdx < 0) {
            content += text.slice(pos);
            break;
        }
        content += text.slice(pos, openIdx);
        var bodyStart = openIdx + THINK_OPEN_TAG.length;
        var closeIdx = findTagOutsideBackticks(text, THINK_CLOSE_TAG, bodyStart);
        if (closeIdx < 0) {
            appendThinkReasoning(reasoning, text.slice(bodyStart));
            pos = text.length;
            break;
        }
        appendThinkReasoning(reasoning, text.slice(bodyStart, closeIdx));
        pos = closeIdx + THINK_CLOSE_TAG.length;
    }
    return {
        content: content,
        reasoning: reasoning.join('\n\n'),
        changed: reasoning.length > 0 || content !== text,
    };
}

function stripOrphanThinkCloseForFinalCard(raw) {
    return removeTagOutsideBackticks(raw, THINK_CLOSE_TAG);
}

function tagSuffixPrefixLen(text, tag) {
    var max = Math.min(String(text || '').length, tag.length - 1);
    for (var n = max; n > 0; n -= 1) {
        if (tag.indexOf(text.slice(text.length - n)) === 0) return n;
    }
    return 0;
}

function feedThinkTaggedResponseDelta(llmState, delta) {
    var l = llmState || {};
    if (!l.llmThinkTagMode) l.llmThinkTagMode = 'response';
    if (typeof l.llmThinkTagAllowLeading !== 'boolean') l.llmThinkTagAllowLeading = true;
    l.llmThinkTagCarry = (l.llmThinkTagCarry || '') + String(delta || '');
    var out = [];
    while (l.llmThinkTagCarry) {
        if (l.llmThinkTagMode === 'reasoning') {
            var closeIdx = findTagOutsideBackticks(l.llmThinkTagCarry, THINK_CLOSE_TAG, 0);
            if (closeIdx >= 0) {
                var reasoningText = l.llmThinkTagCarry.slice(0, closeIdx);
                if (reasoningText) out.push({ part: 'reasoning', text: reasoningText });
                l.llmThinkTagCarry = l.llmThinkTagCarry.slice(closeIdx + THINK_CLOSE_TAG.length);
                l.llmThinkTagMode = 'response';
                continue;
            }
            var lowerReasoning = l.llmThinkTagCarry.toLowerCase();
            var keepReasoning = tagSuffixPrefixLen(lowerReasoning, THINK_CLOSE_TAG);
            var emitReasoning = keepReasoning ? l.llmThinkTagCarry.slice(0, l.llmThinkTagCarry.length - keepReasoning) : l.llmThinkTagCarry;
            l.llmThinkTagCarry = l.llmThinkTagCarry.slice(emitReasoning.length);
            if (emitReasoning) out.push({ part: 'reasoning', text: emitReasoning });
            break;
        }
        var openIdx = findTagOutsideBackticks(l.llmThinkTagCarry, THINK_OPEN_TAG, 0);
        if (openIdx >= 0 && l.llmThinkTagAllowLeading && !l.llmThinkTagCarry.slice(0, openIdx).trim()) {
            var responseText = l.llmThinkTagCarry.slice(0, openIdx);
            if (responseText) out.push({ part: 'response', text: responseText });
            l.llmThinkTagCarry = l.llmThinkTagCarry.slice(openIdx + THINK_OPEN_TAG.length);
            l.llmThinkTagMode = 'reasoning';
            continue;
        }
        var lowerResponse = l.llmThinkTagCarry.toLowerCase();
        var keepResponse = l.llmThinkTagAllowLeading ? tagSuffixPrefixLen(lowerResponse, THINK_OPEN_TAG) : 0;
        var emitResponse = keepResponse ? l.llmThinkTagCarry.slice(0, l.llmThinkTagCarry.length - keepResponse) : l.llmThinkTagCarry;
        l.llmThinkTagCarry = l.llmThinkTagCarry.slice(emitResponse.length);
        if (emitResponse) {
            out.push({ part: 'response', text: emitResponse });
            if (emitResponse.trim()) l.llmThinkTagAllowLeading = false;
        }
        break;
    }
    return out;
}

function flushThinkTagCarry(ctx) {
    if (!ctx || !ctx.llm || !ctx.llm.llmThinkTagCarry) return;
    var l = ctx.llm;
    if (l.llmThinkTagMode === 'reasoning') l.llmPendingReasoningDelta = (l.llmPendingReasoningDelta || '') + l.llmThinkTagCarry;
    else {
        l.llmPendingResponseDelta = (l.llmPendingResponseDelta || '') + l.llmThinkTagCarry;
        if (String(l.llmThinkTagCarry || '').trim()) l.llmThinkTagAllowLeading = false;
    }
    l.llmThinkTagCarry = '';
}

const TRACE_ROW = {
    'log-entry':   { label: '信息', c: 'feed--log' },
    'tool-call':   { label: '工具', c: 'feed--tool' },
    'error-log':   { label: '错误', c: 'feed--err' },
    'llm-response':{ label: '回复', c: 'feed--llm2' },
    'llm-reasoning':{ label: '思考', c: 'feed--llm' },
    'compact-summary': { label: '压缩', c: 'feed--cmp' },
    'context-trim': { label: '裁剪', c: 'feed--trim' },
    'context-summary': { label: '压缩', c: 'feed--cmp' },
    'key-context': { label: '要点', c: 'feed--key' },
    'plugin-extension': { label: '扩展', c: 'feed--plugin-extension' },
    'context-injection': { label: '上下文', c: 'feed--context-injection' },
    'user-steer':  { label: '追问', c: 'feed--answer' },
    'status':      { label: '状态', c: 'feed--st' },
};

const envKeepLines = Number(window.__UI_LOG_TRUNCATE_KEEP_LINES__);
const LOG_TRUNCATE_KEEP_LINES = Number.isFinite(envKeepLines) && envKeepLines > 0 ? Math.floor(envKeepLines) : 100;
const LOG_TRUNCATE_HEAD_LINES = LOG_TRUNCATE_KEEP_LINES;
const LOG_TRUNCATE_TAIL_LINES = LOG_TRUNCATE_KEEP_LINES;
const LOG_TRUNCATE_HEAD_CHARS = 12000;
const LOG_TRUNCATE_TAIL_CHARS = 12000;

function reactGenerationForContext(ctx) {
    return Math.max(0, Math.floor(Number(ctx && ctx.reactGeneration) || 0));
}

function toolCallDraftKey(ctx, parsed) {
    var generation = reactGenerationForContext(ctx);
    var ri = parsed && parsed.react_iter != null ? String(parsed.react_iter) : '';
    var idx = parsed && parsed.tool_call_index != null ? String(parsed.tool_call_index) : (parsed && parsed.index != null ? String(parsed.index) : '0');
    return generation + ':' + ri + ':' + idx;
}

function ensureToolStreamRenderState(ctx) {
    if (!ctx) return null;
    if (!ctx._toolStreamRenderState) {
        ctx._toolStreamRenderState = {
            draftRows: new Map(),
            rowsById: new Map(),
            pendingRows: new Map(),
            flushRaf: 0,
        };
    }
    return ctx._toolStreamRenderState;
}

function rememberToolStreamRow(ctx, row, draftKey, toolCallId) {
    var state = ensureToolStreamRenderState(ctx);
    if (!state || !row) return;
    if (draftKey) state.draftRows.set(String(draftKey), row);
    if (toolCallId) state.rowsById.set(String(toolCallId), row);
}

function discardPendingToolRowRender(ctx, row) {
    var state = ctx && ctx._toolStreamRenderState;
    if (state && row) state.pendingRows.delete(row);
}

function scheduleToolRowRender(ctx, row, runSessionId, kind, parsed) {
    var state = ensureToolStreamRenderState(ctx);
    if (!state || !row) return;
    if (kind === 'draft' && (replayingMessages || (parsed && parsed.replayed_snapshot))) {
        state.pendingRows.delete(row);
        var sc = row.querySelector('.feed-chunk-scroller');
        if (ctx.llm) cancelExecutionLlmReveal(ctx, sc);
        if (sc) writeToolCallLlmText(sc, row.dataset.pendingToolName, row.dataset.pendingToolArgs);
        if (!replayingMessages) scrollContentAreaIfFollow(ctx, runSessionId, 'text');
        return;
    }
    if (kind === 'draft' && !replayingMessages && !(parsed && parsed.replayed_snapshot)
        && ctx.llm && typeof isSmoothStreamActive === 'function' && isSmoothStreamActive()) {
        state.pendingRows.delete(row);
        var sc = row.querySelector('.feed-chunk-scroller');
        if (sc) queueToolCallLlmReveal(ctx, sc, row.dataset.pendingToolName, row.dataset.pendingToolArgs, runSessionId);
        var chunk = row.querySelector('.feed-chunk');
        if (chunk) chunk.classList.add('is-streaming');
        return;
    }
    state.pendingRows.set(row, {
        kind: kind,
        parsed: parsed || {},
        runSessionId: runSessionId,
    });
    if (state.flushRaf) return;
    state.flushRaf = requestAnimationFrame(function () {
        state.flushRaf = 0;
        var pending = Array.from(state.pendingRows.entries());
        state.pendingRows.clear();
        var startedAt = performance.now();
        pending.forEach(function (entry) {
            var targetRow = entry[0];
            var opts = entry[1] || {};
            if (!targetRow || !targetRow.isConnected) return;
            if (opts.kind === 'draft') {
                if (targetRow.getAttribute('data-tool-pending') === '1') return;
                var toolName = targetRow.dataset.pendingToolName || '';
                var argsRaw = targetRow.dataset.pendingToolArgs || '';
                var sc = targetRow.querySelector('.feed-chunk-scroller');
                if (ctx.llm) cancelExecutionLlmReveal(ctx, sc);
                if (sc) writeToolCallLlmText(sc, toolName, argsRaw);
                if (!replayingMessages) scrollContentAreaIfFollow(ctx, opts.runSessionId, 'text');
                return;
            }
            var event = opts.parsed || {};
            var commandText = formatToolPendingLine(
                event.tool,
                event.args,
                targetRow.dataset.commandPreview || ''
            );
            setToolRowText(targetRow, commandText, ctx, opts.runSessionId);
        });
        if (typeof uiPerformance !== 'undefined') {
            const metricSessionId = pending[0]?.[1]?.runSessionId || runSessionId || currentSessionId;
            uiPerformance.sample(metricSessionId, 'toolStream.flush', performance.now() - startedAt);
            uiPerformance.count(metricSessionId, 'toolStream.rowsRendered', pending.length);
        }
    });
}

function findToolDraftRow(ctx, parsed) {
    var key = toolCallDraftKey(ctx, parsed);
    if (!key) return null;
    var state = ensureToolStreamRenderState(ctx);
    var cached = state && state.draftRows.get(key);
    if (cached && cached.isConnected) return cached;
    if (cached) state.draftRows.delete(key);
    var body = getProcessBody(ctx);
    if (!body || typeof CSS === 'undefined' || !CSS.escape) return null;
    try {
        var row = body.querySelector('.feed-item.feed--tool[data-tool-draft-key="' + CSS.escape(key) + '"]');
        if (row) rememberToolStreamRow(ctx, row, key, row.getAttribute('data-tool-call-id'));
        return row;
    } catch (e) { return null; }
}

function deltaDedupeKey(ctx, parsed, scope) {
    if (!parsed || parsed.delta_seq == null) return '';
    var ds = Number(parsed.delta_seq);
    if (!Number.isFinite(ds) || ds <= 0) return '';
    var ss = Number(parsed.stream_seq || 0);
    var ri = parsed.react_iter != null ? String(parsed.react_iter) : '';
    var part = String(scope || parsed.type || '');
    var id = String(parsed.tool_call_id || parsed.id || parsed.index || parsed.tool_call_index || '');
    return reactGenerationForContext(ctx) + ':' + part + ':' + (Number.isFinite(ss) ? Math.floor(ss) : 0) + ':' + ri + ':' + id + ':' + Math.floor(ds);
}

function hasSeenStreamDelta(ctx, parsed, scope) {
    if (!ctx) return false;
    var key = deltaDedupeKey(ctx, parsed, scope);
    if (!key) return false;
    if (!ctx._seenStreamDeltaKeys) ctx._seenStreamDeltaKeys = new Set();
    if (ctx._seenStreamDeltaKeys.has(key)) return true;
    ctx._seenStreamDeltaKeys.add(key);
    return false;
}

function setToolRowText(row, text, ctx, runSessionId) {
    if (!row) return;
    var sc = row._toolStreamScroller;
    if (!sc || !sc.isConnected) {
        sc = row.querySelector('.feed-chunk-scroller');
        row._toolStreamScroller = sc;
    }
    if (sc) {
        if (ctx && ctx.llm) cancelExecutionLlmReveal(ctx, sc);
        var nextText = text == null ? '' : String(text);
        if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, nextText);
        else sc.textContent = nextText;
    }
    var ch = row._toolStreamChunk;
    if (!ch || !ch.isConnected) {
        ch = row.querySelector('.feed-chunk');
        row._toolStreamChunk = ch;
    }
    if (ch) {
        // 工具条目流式生成时也放开高度限制
        ch.classList.add('is-streaming');
        refreshFeedChunkOverflow(ch);
    }
    // 遵守自动跟随，不强制拖拽
    if (!replayingMessages) scrollContentAreaIfFollow(ctx, runSessionId, 'text');
}

function discardEmptyTemporaryProcessGroup(agg, ctx) {
    if (!agg || agg.dataset.temporaryStatusGroup !== '1') return false;
    var body = agg.querySelector('.process-aggregate-body');
    if (!body || body.children.length) return false;
    if (typeof smoothFollowController !== 'undefined') smoothFollowController.cancel(body);
    if (agg._processHeightMutationObserver) agg._processHeightMutationObserver.disconnect();
    if (agg._processHeightResizeObserver) agg._processHeightResizeObserver.disconnect();
    if (agg._processHeightUiRaf) cancelAnimationFrame(agg._processHeightUiRaf);
    if (ctx && ctx.currentProcessGroup === agg) ctx.currentProcessGroup = null;
    agg.remove();
    return true;
}

// 移除临时状态消息（移除整个 feed-item 条目）
function removeTemporaryStatus(ctx) {
    // Cleanup must never create a new process group. Terminal signals can be
    // delivered more than once (final, run_finished, and [DONE]).
    if (!ctx) return;
    var stream = ctx.stream;
    var tracked = ctx._temporaryStatusScroller;
    if (tracked && !tracked.isConnected) {
        ctx._temporaryStatusScroller = null;
        tracked = null;
    }
    var streamTracked = stream && stream._temporaryStatusScrollers;
    var hasStreamTracked = !!(streamTracked && streamTracked.size > 0);
    var body = getExistingProcessBody(ctx);
    // Fast O(1) exit on the token hot path when no temporary status is active.
    if (!tracked && !hasStreamTracked && (!body || (body.dataset && body.dataset.hasTemporaryStatus !== '1'))) {
        return;
    }
    var bodies = new Set();
    if (body) bodies.add(body);
    var collectNode = function (node) {
        if (!node || !node.isConnected) return;
        if (stream && typeof stream.contains === 'function' && !stream.contains(node)) return;
        var nodeBody = node.closest ? node.closest('.process-aggregate-body') : null;
        if (nodeBody) bodies.add(nodeBody);
        else {
            var orphanRow = node.closest ? node.closest('.feed-item') : null;
            if (orphanRow) { unregisterProcessAggregateRow(orphanRow); orphanRow.remove(); }
            else if (node.remove) node.remove();
        }
    };
    collectNode(tracked);
    if (hasStreamTracked) {
        streamTracked.forEach(collectNode);
        streamTracked.clear();
    }
    bodies.forEach(function (existingBody) {
        existingBody.querySelectorAll('[data-temporary-status="1"]').forEach(function(el) {
            var row = el.closest ? el.closest('.feed-item') : null;
            if (row) { unregisterProcessAggregateRow(row); row.remove(); }
            else el.remove();
        });
        if (existingBody.dataset) delete existingBody.dataset.hasTemporaryStatus;
        // Group selection may already have moved to the authoritative record.
        // Remove an abandoned placeholder frame, while keeping the active
        // empty group available for the real row that is about to be appended.
        var owner = existingBody.closest('.process-aggregate');
        if (owner !== ctx.currentProcessGroup && typeof discardEmptyTemporaryProcessGroup === 'function') {
            discardEmptyTemporaryProcessGroup(owner, ctx);
        }
    });
    ctx._temporaryStatusScroller = null;
}

// A thinking/reconnect heartbeat represents one piece of transient state, not
// a new process item. Reuse the existing tail row so repeated heartbeats do not
// remove and recreate DOM nodes (which also retriggers aggregate height and
// scroll observers).
function upsertTemporaryStatus(ctx, content, runSessionId) {
    if (!ctx) return null;
    var body = getExistingProcessBody(ctx);
    var scroller = ctx._temporaryStatusScroller;
    if (!scroller || !scroller.isConnected) {
        scroller = body ? body.querySelector('[data-temporary-status="1"]') : null;
    }
    var row = scroller && scroller.closest ? scroller.closest('.feed-item') : null;
    var lastRow = body ? getLastProcessFeedItem(body) : null;
    if (scroller && row && row === lastRow) {
        var nextText = String(content == null ? '' : content);
        var currentText = typeof getUiRuntimeText === 'function'
            ? getUiRuntimeText(scroller)
            : String(scroller.textContent || '');
        if (currentText !== nextText) {
            if (typeof setUiRuntimeText === 'function') setUiRuntimeText(scroller, nextText);
            else scroller.textContent = nextText;
            var chunk = scroller.closest('.feed-chunk');
            if (chunk) refreshFeedChunkOverflow(chunk);
        }
        if (body && body.dataset) body.dataset.hasTemporaryStatus = '1';
        if (ctx.stream) {
            if (!ctx.stream._temporaryStatusScrollers) ctx.stream._temporaryStatusScrollers = new Set();
            ctx.stream._temporaryStatusScrollers.add(scroller);
        }
        ctx._temporaryStatusScroller = scroller;
        return scroller;
    }
    removeTemporaryStatus(ctx);
    scroller = appendLog(ctx, content, 'status', runSessionId);
    if (scroller) {
        scroller.dataset.temporaryStatus = '1';
        var scrollerBody = scroller.closest ? scroller.closest('.process-aggregate-body') : null;
        if (scrollerBody && scrollerBody.dataset) scrollerBody.dataset.hasTemporaryStatus = '1';
        var owner = scroller.closest('.process-aggregate');
        if (owner) owner.dataset.temporaryStatusGroup = '1';
        if (ctx.stream) {
            if (!ctx.stream._temporaryStatusScrollers) ctx.stream._temporaryStatusScrollers = new Set();
            ctx.stream._temporaryStatusScrollers.add(scroller);
        }
        ctx._temporaryStatusScroller = scroller;
    }
    return scroller;
}

function appendToolCallDelta(ctx, parsed, runSessionId) {
    if (hasSeenStreamDelta(ctx, parsed, 'tool_call_delta')) return;
    var key = toolCallDraftKey(ctx, parsed);
    if (!key) return;
    var hasDeltaContent = !!(parsed.name_delta || parsed.arguments_delta);
    var row = findToolDraftRow(ctx, parsed);
    if (!row) {
        var so = hasDeltaContent ? {} : { keepTemporaryStatus: true };
        if (parsed.react_iter != null && Number.isFinite(Number(parsed.react_iter))) so.reactIter = Number(parsed.react_iter);
        var scNew = createProcessFeedRow(ctx, 'tool-call', '工具调用生成中...', so, runSessionId, '');
        row = scNew && scNew.closest ? scNew.closest('.feed-item') : null;
        if (row) {
            row.setAttribute('data-tool-draft-key', key);
            rememberToolStreamRow(ctx, row, key, '');
        }
    }
    if (!row) return;
    // A valid call may start executing before the provider finishes emitting
    // metadata-only deltas. Never let those late deltas revert the row to
    // "generating" or create a duplicate draft.
    if (row.getAttribute('data-tool-pending') === '1') return;
    if (parsed.id) row.dataset.pendingToolCallId = String(parsed.id);
    if (hasDeltaContent) removeTemporaryStatus(ctx);

    // Tool-call generation should still reveal the process group; only the later
    // "executing" placeholder should avoid forcing expand/collapse changes.
    if (row.dataset.toolDraftActivated !== '1') {
        row.dataset.toolDraftActivated = '1';
        var agg = row.closest('.process-aggregate');
        if (agg && agg.classList.contains('is-collapsed')) {
            agg.classList.remove('is-collapsed');
            var topN = agg.querySelector('.process-aggregate-top');
            if (topN) topN.setAttribute('aria-expanded', 'true');
        }
    }
    
    // 重连快照携带累计字段，不能作为新增量再追加。
    if (parsed.replayed_snapshot) {
        row.dataset.pendingToolName = '';
        row.dataset.pendingToolArgs = '';
    }
    // 累积工具名称和参数
    if (parsed.name_delta) {
        row.dataset.pendingToolName = (row.dataset.pendingToolName || '') + String(parsed.name_delta);
    }
    if (parsed.arguments_delta) {
        row.dataset.pendingToolArgs = (row.dataset.pendingToolArgs || '') + String(parsed.arguments_delta);
    }
    
    scheduleToolRowRender(ctx, row, runSessionId, 'draft', parsed);
}

function removeAbortedToolDraftRows(ctx, ev) {
    // Like temporary-status cleanup, this may run after the final response has
    // already sealed the process group, so only inspect an existing body.
    var body = getExistingProcessBody(ctx);
    if (!body) return;
    var iter = ev && ev.react_iter != null && Number.isFinite(Number(ev.react_iter))
        ? Math.max(1, Math.floor(Number(ev.react_iter)))
        : null;
    var runId = String((ev && (ev.run_id || ev.runId)) || '');
    var hasScopedAbort = !!(iter != null || runId || (ev && ev.react_generation != null));
    var generation = ev && ev.react_generation != null && Number.isFinite(Number(ev.react_generation))
        ? Math.max(0, Math.floor(Number(ev.react_generation)))
        : (hasScopedAbort ? reactGenerationForContext(ctx) : null);
    var rows = body.querySelectorAll('.feed-item.feed--tool[data-tool-draft-key], .feed-item.feed--tool[data-tool-pending="1"]');
    rows.forEach(function (row) {
        if (iter != null) {
            var rowIter = Number(row.getAttribute('data-react-iter'));
            if (!Number.isFinite(rowIter) || Math.floor(rowIter) !== iter) return;
        }
        if (generation != null) {
            var rowGeneration = Math.max(0, Math.floor(Number(row.getAttribute('data-react-generation')) || 0));
            if (rowGeneration !== generation) return;
        }
        var rowRunId = String(row.getAttribute('data-run-id') || '');
        if (runId && rowRunId && rowRunId !== runId) return;
        var state = ctx && ctx._toolStreamRenderState;
        discardPendingToolRowRender(ctx, row);
        if (ctx && ctx.llm) cancelExecutionLlmReveal(ctx, row.querySelector('.feed-chunk-scroller'));
        if (state) {
            var draftKey = row.getAttribute('data-tool-draft-key');
            var toolCallId = row.getAttribute('data-tool-call-id');
            if (draftKey) state.draftRows.delete(draftKey);
            if (toolCallId) state.rowsById.delete(toolCallId);
        }
        unregisterProcessAggregateRow(row);
        row.remove();
    });
    var agg = body.closest('.process-aggregate');
    if (agg) refreshAggregateStatsSmart(agg);
}

function formatToolCommandLine(tool, args, commandPreview) {
    if (commandPreview != null && String(commandPreview).trim()) return String(commandPreview).trim();
    var name = String(tool || 'tool');
    var a = args && typeof args === 'object' && !Array.isArray(args) ? args : {};
    function j(v) { try { return JSON.stringify(v); } catch (e) { return String(v); } }
    function pair(k, v) {
        if ((k === 'content' || k === 'contents' || k === 'patch') && typeof v === 'string' && v.length > 240) v = '<' + v.length + ' chars>';
        return j(k) + ': ' + j(v);
    }
    var preferred = ['path','target_directory','file_path','directory','root','command','args','url','start_line','end_line','pattern','query','search','replace','old_string','new_string','workdir','timeout_ms','login','working_dir','timeout','temporary','patch','content','contents'];
    var keys = [];
    // 路径参数去重：只保留第一个存在的路径参数
    var pathKeys = ['path', 'target_directory', 'file_path', 'directory', 'root'];
    var firstPathKey = null;
    pathKeys.forEach(function (k) {
        if (!firstPathKey && Object.prototype.hasOwnProperty.call(a, k)) firstPathKey = k;
    });
    preferred.forEach(function (k) {
        if (Object.prototype.hasOwnProperty.call(a, k)) {
            if (pathKeys.indexOf(k) >= 0) {
                if (k === firstPathKey) keys.push(k);
            } else {
                keys.push(k);
            }
        }
    });
    Object.keys(a).sort().forEach(function (k) { if (keys.indexOf(k) < 0) keys.push(k); });
    if (name === 'run_shell') {
        var b = {};
        Object.keys(a).forEach(function (k) { b[k] = a[k]; });
        var cmd = b.command != null ? String(b.command) : '';
        if (Array.isArray(b.args) && b.args.length) cmd += ' ' + b.args.map(function (x) { return String(x); }).join(' ');
        b.command = cmd.trim();
        delete b.args;
        a = b;
        keys = [];
        preferred.forEach(function (k) { if (Object.prototype.hasOwnProperty.call(a, k)) keys.push(k); });
        Object.keys(a).sort().forEach(function (k) { if (keys.indexOf(k) < 0) keys.push(k); });
    }
    return name + '(' + keys.map(function (k) { return pair(k, a[k]); }).join(', ') + ')';
}

function formatToolDraftLine(tool, argumentsRaw) {
    return tool ? String(tool) + '(' + String(argumentsRaw || '') + '\n生成中...' : '工具调用生成中...';
}

function writeToolCallLlmText(scroller, tool, argumentsRaw) {
    var row = scroller.closest('.feed-item');
    if (row && row.hasAttribute && row.hasAttribute('data-smooth-trace-layout-owned')
        && typeof cancelSmoothTraceLayoutAnimation === 'function') cancelSmoothTraceLayoutAnimation(row);
    scroller._llmToolName = String(tool || '');
    scroller._llmToolArgs = String(argumentsRaw || '');
    var text = formatToolDraftLine(scroller._llmToolName, scroller._llmToolArgs);
    if (typeof setUiRuntimeText === 'function') setUiRuntimeText(scroller, text, true);
    else if (scroller.textContent !== text) scroller.textContent = text;
    var chunk = scroller.closest('.feed-chunk');
    if (chunk) {
        chunk.classList.toggle('is-streaming', true);
        refreshFeedChunkOverflow(chunk);
    }
}

function formatToolPendingLine(tool, args, commandPreview) {
    var cmd = commandPreview != null ? String(commandPreview).trim() : '';
    if (!cmd) return '执行中...';
    return cmd + '\n执行中...';
}

function formatToolDoneLine(tool, args, result, commandPreview) {
    return formatToolCommandLine(tool, args, commandPreview) + '\n执行结果\n' + String(result != null ? result : '');
}

function rootSessionIdForRenderedNode(row, runSessionId) {
    if (row && row.closest) {
        var stream = row.closest('.chat-stream');
        if (stream) {
            var owner = String(stream.dataset.sessionId || stream.dataset.cacheSessionId || '');
            if (owner) return owner;
            if (stream.id === 'chat-stream' && currentSessionId) return String(currentSessionId);
        }
    }
    return String(runSessionId || currentSessionId || '');
}

function findToolCallRow(ctx, toolCallId) {
    var tid = toolCallId != null ? String(toolCallId) : '';
    if (!tid) return null;
    var state = ensureToolStreamRenderState(ctx);
    var cached = state && state.rowsById.get(tid);
    if (cached && cached.isConnected) return cached;
    if (cached) state.rowsById.delete(tid);
    var roots = [];
    if (ctx && ctx.stream && typeof ctx.stream.querySelector === 'function') roots.push(ctx.stream);
    var body = getExistingProcessBody(ctx);
    if (body && roots.indexOf(body) < 0) roots.push(body);
    for (var i = 0; i < roots.length; i += 1) {
        if (typeof CSS !== 'undefined' && CSS.escape) {
            try {
                var selector = '.feed-item.feed--tool[data-tool-call-id="' + CSS.escape(tid) + '"]';
                var row = roots[i].querySelector(selector);
                if (row) {
                    rememberToolStreamRow(ctx, row, row.getAttribute('data-tool-draft-key'), tid);
                    return row;
                }
            } catch (e) { /* fall through to attribute comparison */ }
        }
        if (typeof roots[i].querySelectorAll === 'function') {
            var rows = roots[i].querySelectorAll('.feed-item.feed--tool[data-tool-call-id]');
            for (var j = 0; j < rows.length; j += 1) {
                if (String(rows[j].getAttribute('data-tool-call-id') || '') === tid) {
                    rememberToolStreamRow(ctx, rows[j], rows[j].getAttribute('data-tool-draft-key'), tid);
                    return rows[j];
                }
            }
        }
    }
    return null;
}

function preferredToolPendingCommandPreview(row, parsed) {
    var incoming = parsed && parsed.command_preview != null
        ? String(parsed.command_preview).trim()
        : '';
    var existing = row && row.dataset && row.dataset.commandPreview
        ? String(row.dataset.commandPreview).trim()
        : '';
    if (!incoming) return existing;
    if (!existing) return incoming;
    // Session recovery creates a compact `ask_user` placeholder.  A resumed
    // tool_pending event carries the full call; keep whichever preview has
    // more information so a late compact event cannot downgrade the row.
    return incoming.length >= existing.length ? incoming : existing;
}

function appendToolPendingRow(ctx, parsed, runSessionId) {
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    // A durable human-interaction record can restore a placeholder before the
    // ephemeral tool_pending event is replayed.  tool_call_id is the stable
    // identity across those two representations; the draft key is only a
    // fallback for provider deltas that do not have an id yet.
    var draft = findToolCallRow(ctx, parsed.tool_call_id);
    if (draft && draft.getAttribute('data-event-committed') === '1') {
        if (typeof attachHumanInteractionCardsForToolCall === 'function') {
            attachHumanInteractionCardsForToolCall(ctx && ctx.stream, parsed.tool_call_id);
        }
        return;
    }
    if (!draft) draft = findToolDraftRow(ctx, parsed);
    var commandPreview = preferredToolPendingCommandPreview(draft, parsed);
    var line = formatToolPendingLine(parsed.tool, parsed.args, commandPreview);
    var so = null;
    if (parsed.react_iter != null && Number.isFinite(Number(parsed.react_iter))) so = { reactIter: Number(parsed.react_iter) };
    if (draft) {
        discardPendingToolRowRender(ctx, draft);
        if (ctx && ctx.llm) cancelExecutionLlmReveal(ctx, draft.querySelector('.feed-chunk-scroller'));
        if (parsed.tool_call_id != null && String(parsed.tool_call_id) !== '') draft.setAttribute('data-tool-call-id', String(parsed.tool_call_id));
        draft.setAttribute('data-tool-draft-key', toolCallDraftKey(ctx, parsed));
        rememberToolStreamRow(ctx, draft, toolCallDraftKey(ctx, parsed), parsed.tool_call_id);
        draft.setAttribute('data-react-generation', String(reactGenerationForContext(ctx)));
        if (so) {
            var restoredReactIter = Math.max(1, Math.floor(so.reactIter));
            draft.setAttribute('data-react-iter', String(restoredReactIter));
            var draftAggregate = draft.closest ? draft.closest('.process-aggregate') : null;
            var draftAggregateState = draftAggregate ? ensureProcessAggregateState(draftAggregate) : null;
            if (draftAggregateState && restoredReactIter > draftAggregateState.maxReactIter) {
                draftAggregateState.maxReactIter = restoredReactIter;
            }
        }
        if (ctx && ctx.runId) draft.setAttribute('data-run-id', String(ctx.runId));
        draft.setAttribute('data-tool-pending', '1');
        draft.dataset.commandPreview = commandPreview;
        var draftScroller = draft.querySelector('.feed-chunk-scroller');
        if (draftScroller) {
            if (typeof setUiRuntimeText === 'function') setUiRuntimeText(draftScroller, line);
            else draftScroller.textContent = line;
        }
        var draftChunk = draft.querySelector('.feed-chunk');
        if (draftChunk) {
            draftChunk.classList.remove('is-streaming');
            refreshFeedChunkOverflow(draftChunk);
        }
        if (!replayingMessages) scrollContentAreaIfFollow(ctx, runSessionId, 'text');
        if (typeof attachHumanInteractionCardsForToolCall === 'function') {
            attachHumanInteractionCardsForToolCall(ctx && ctx.stream, parsed.tool_call_id);
        }
        return;
    }
    var sc = createProcessFeedRow(ctx, 'tool-call', line, so, runSessionId, parsed.tool_call_id);
    var row = sc && sc.closest ? sc.closest('.feed-item') : null;
    if (row) {
        row.setAttribute('data-tool-draft-key', toolCallDraftKey(ctx, parsed));
        row.setAttribute('data-tool-pending', '1');
        row.dataset.commandPreview = commandPreview;
        rememberToolStreamRow(ctx, row, toolCallDraftKey(ctx, parsed), parsed.tool_call_id);
        var chunk = row.querySelector('.feed-chunk');
        if (chunk) {
            chunk.classList.remove('is-streaming');
            refreshFeedChunkOverflow(chunk);
        }
        if (typeof attachHumanInteractionCardsForToolCall === 'function') {
            attachHumanInteractionCardsForToolCall(ctx && ctx.stream, parsed.tool_call_id);
        }
    }
}

function appendToolCommandDelta(ctx, parsed, runSessionId) {
    if (hasSeenStreamDelta(ctx, parsed, 'tool_command_delta')) return;
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    var tid = parsed.tool_call_id != null ? String(parsed.tool_call_id) : '';
    if (!tid) return;
    var row = findToolCallRow(ctx, tid);
    if (!row) return;
    row.dataset.commandPreview = (row.dataset.commandPreview || '') + String(parsed.delta || '');
    scheduleToolRowRender(ctx, row, runSessionId, 'command', parsed);
}
function upsertToolCallResult(ctx, parsed, runSessionId) {
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    var tid = parsed.tool_call_id != null ? String(parsed.tool_call_id) : '';
    var body = getProcessBody(ctx);
    var row = findToolCallRow(ctx, tid);
    if (!row) row = findToolDraftRow(ctx, parsed);
    var rowBody = row && row.closest ? row.closest('.process-aggregate-body') : null;
    if (rowBody) body = rowBody;
    var cmdPreview = parsed.command_preview;
    if ((!cmdPreview || !String(cmdPreview).trim()) && row && row.dataset.commandPreview) cmdPreview = row.dataset.commandPreview;
    var rawContent = parsed.raw_content != null ? String(parsed.raw_content) : '';
    var text = rawContent ? rawContent : formatToolDoneLine(parsed.tool, parsed.args, parsed.result, cmdPreview);
    if (row) {
        discardPendingToolRowRender(ctx, row);
        if (ctx && ctx.llm) cancelExecutionLlmReveal(ctx, row.querySelector('.feed-chunk-scroller'));
        var renderState = ctx && ctx._toolStreamRenderState;
        var completedDraftKey = row.getAttribute('data-tool-draft-key');
        if (renderState && completedDraftKey) renderState.draftRows.delete(completedDraftKey);
        row._toolCallEvent = parsed;
        renderDurableAttachmentImages(row, parsed.attachments || []);
        if (tid) row.setAttribute('data-tool-call-id', tid);
        row.removeAttribute('data-tool-draft-key');
        row.removeAttribute('data-tool-pending');
        row.setAttribute('data-event-committed', '1');
        row.dataset.commandPreview = cmdPreview != null ? String(cmdPreview) : '';
        rememberToolStreamRow(ctx, row, '', tid);
        var sc = row.querySelector('.feed-chunk-scroller');
        if (sc) {
            if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, text);
            else sc.textContent = text;
        }
        var ch = row.querySelector('.feed-chunk');
        if (ch) refreshFeedChunkOverflow(ch);
        var agg = body.closest('.process-aggregate');
        unregisterProcessAggregateRow(row);
        registerProcessAggregateRow(agg, row);
        refreshAggregateStatsSmart(agg);
        if (!replayingMessages) scrollContentAreaIfFollow(ctx, runSessionId, 'text');
        if (typeof attachHumanInteractionCardsForToolCall === 'function') {
            attachHumanInteractionCardsForToolCall(ctx && ctx.stream, tid);
        }
        autoCollapseToolRowAfterResult(row);
        document.dispatchEvent(new CustomEvent('myagent:tool-call-rendered', {
            detail: {
                event: parsed,
                row: row,
                aggregate: body && body.closest ? body.closest('.process-aggregate') : null,
                sessionId: runSessionId || currentSessionId || '',
                rootSessionId: rootSessionIdForRenderedNode(row, runSessionId),
            },
        }));
        return;
    }
    var ri = uiEventReactIter(parsed);
    var so = null;
    if (ri != null && Number.isFinite(Number(ri))) so = { reactIter: ri };
    var scNew = createProcessFeedRow(ctx, 'tool-call', text, so, runSessionId, tid);
    var newRow = scNew && scNew.closest ? scNew.closest('.feed-item') : null;
    if (newRow && tid && typeof attachHumanInteractionCardsForToolCall === 'function') {
        attachHumanInteractionCardsForToolCall(ctx && ctx.stream, tid);
    }
    if (newRow) {
        rememberToolStreamRow(ctx, newRow, '', tid);
        newRow._toolCallEvent = parsed;
        var newAgg = newRow.closest('.process-aggregate');
        unregisterProcessAggregateRow(newRow);
        registerProcessAggregateRow(newAgg, newRow);
        refreshAggregateStatsSmart(newAgg);
        renderDurableAttachmentImages(newRow, parsed.attachments || []);
        autoCollapseToolRowAfterResult(newRow);
        document.dispatchEvent(new CustomEvent('myagent:tool-call-rendered', {
            detail: {
                event: parsed,
                row: newRow,
                aggregate: body && body.closest ? body.closest('.process-aggregate') : null,
                sessionId: runSessionId || currentSessionId || '',
                rootSessionId: rootSessionIdForRenderedNode(newRow, runSessionId),
            },
        }));
    }
}

function autoCollapseToolRowAfterResult(row) {
    if (!row || row.dataset.manualToggle === '1') return;
    if (row.querySelector('.human-interaction-card[data-kind="approval"][data-status="pending"]')) return;
    row.classList.add('is-collapsed');
    var btn = row.querySelector('.feed-row-collapse');
    if (btn) {
        btn.setAttribute('aria-expanded', 'false');
        btn.setAttribute('aria-label', '展开工具行');
    }
}

/** 去掉首尾「空白行」（整行仅空格/制表也不保留），保留首行正文缩进与中间空行 */
function trimSurroundingBlankLines(raw) {
    var text = (raw == null) ? '' : String(raw);
    if (!text) return text;
    var lines = text.split('\n');
    var start = 0;
    var end = lines.length;
    while (start < end && lines[start].trim() === '') start++;
    while (end > start && lines[end - 1].trim() === '') end--;
    if (start >= end) return '';
    return lines.slice(start, end).join('\n');
}

function truncateLogTextForUi(raw) {
    const text = (raw == null) ? '' : String(raw);
    if (!text) return text;
    const lines = text.split('\n');
    if (lines.length > LOG_TRUNCATE_HEAD_LINES + LOG_TRUNCATE_TAIL_LINES) {
        const head = lines.slice(0, LOG_TRUNCATE_HEAD_LINES).join('\n');
        const tail = lines.slice(-LOG_TRUNCATE_TAIL_LINES).join('\n');
        const omitted = lines.length - LOG_TRUNCATE_HEAD_LINES - LOG_TRUNCATE_TAIL_LINES;
        return head + '\n\n... [中间省略 ' + omitted + ' 行] ...\n\n' + tail;
    }
    if (text.length > LOG_TRUNCATE_HEAD_CHARS + LOG_TRUNCATE_TAIL_CHARS) {
        const head = text.slice(0, LOG_TRUNCATE_HEAD_CHARS);
        const tail = text.slice(-LOG_TRUNCATE_TAIL_CHARS);
        const omitted = text.length - LOG_TRUNCATE_HEAD_CHARS - LOG_TRUNCATE_TAIL_CHARS;
        return head + '\n\n... [中间省略约 ' + omitted + ' 字符] ...\n\n' + tail;
    }
    return text;
}

function reactFeedPhase(type) {
    if (type === 'llm-reasoning') return 0;
    if (type === 'llm-response') return 1;
    if (type === 'tool-call') return 2;
    return null;
}

function appendProcessRowBeforePendingAppendSteer(body, row, type) {
    if (!body || !row) return;
    // An accepted append-mode follow-up is the visual boundary between the
    // current round and the next one.  Keep its pending row at the tail while
    // the current LLM/tool round finishes; once the server commits user_steer,
    // data-steer-pending is removed and subsequent rows naturally append below.
    if (type !== 'user-steer') {
        var pendingAppendSteer = body.lastElementChild;
        if (!pendingAppendSteer || !pendingAppendSteer.matches(
            '.feed-item[data-log-type="user-steer"]'
            + '[data-steer-mode="append"][data-steer-pending="1"]'
        )) pendingAppendSteer = null;
        if (pendingAppendSteer) {
            body.insertBefore(row, pendingAppendSteer);
            return;
        }
    }
    body.appendChild(row);
}

function appendMonotonicProcessRow(body, row, type) {
    appendProcessRowBeforePendingAppendSteer(body, row, type);
}

function insertReactOrderedFeedRow(body, row, type, reactIter, reactGeneration) {
    var phase = reactFeedPhase(type);
    var iter = Number(reactIter);
    if (phase == null || !Number.isFinite(iter)) {
        appendMonotonicProcessRow(body, row, type);
        return;
    }
    iter = Math.max(1, Math.floor(iter));
    var generation = Math.max(0, Math.floor(Number(reactGeneration) || 0));
    row.setAttribute('data-react-iter', String(iter));
    row.setAttribute('data-react-generation', String(generation));
    // Page-local generations can differ after an older page is prepended.
    // Durable execution birth sequences share one order across every page/run.
    var birthSeq = Number(row.getAttribute('data-execution-first-seq'));
    var canUseTail = true;
    if (birthSeq > 0) {
        if (body._executionOrderTailSeq == null) {
            var executionRows = body.querySelectorAll('.feed-item[data-execution-first-seq]');
            body._executionOrderTailSeq = Array.from(executionRows).reduce(function (max, item) {
                return Math.max(max, Number(item.getAttribute('data-execution-first-seq')) || 0);
            }, 0);
        }
        canUseTail = birthSeq >= body._executionOrderTailSeq;
        body._executionOrderTailSeq = Math.max(body._executionOrderTailSeq, birthSeq);
    }
    var orderKey = [generation, iter, phase];
    var tailKey = body._reactOrderTailKey;
    if (canUseTail && (!tailKey || generation > tailKey[0]
        || (generation === tailKey[0] && (iter > tailKey[1]
            || (iter === tailKey[1] && phase >= tailKey[2]))))) {
        appendProcessRowBeforePendingAppendSteer(body, row, type);
        body._reactOrderTailKey = orderKey;
        return;
    }
    var rows = body.querySelectorAll('.feed-item[data-react-iter]');
    for (var i = 0; i < rows.length; i += 1) {
        var existing = rows[i];
        var existingPhase = reactFeedPhase(existing.getAttribute('data-log-type'));
        var existingIter = Number(existing.getAttribute('data-react-iter'));
        var existingGeneration = Math.max(0, Number(existing.getAttribute('data-react-generation')) || 0);
        if (existingPhase == null || !Number.isFinite(existingIter)) continue;
        var existingBirthSeq = Number(existing.getAttribute('data-execution-first-seq'));
        if (generation !== existingGeneration && birthSeq > 0 && existingBirthSeq > 0
            && row.getAttribute('data-run-id') === existing.getAttribute('data-run-id')) {
            if (existingBirthSeq > birthSeq) { body.insertBefore(row, existing); return; }
            continue;
        }
        if (existingGeneration > generation
            || (existingGeneration === generation
                && (existingIter > iter || (existingIter === iter && existingPhase > phase)))) {
            body.insertBefore(row, existing);
            return;
        }
    }
    appendProcessRowBeforePendingAppendSteer(body, row, type);
    body._reactOrderTailKey = orderKey;
}

function feedRowCollapseAriaLabel(row, collapsed) {
    var noun = row && row.classList && row.classList.contains('feed--llm')
        ? '思考'
        : (row && row.classList && row.classList.contains('feed--llm2') ? '回答' : '工具行');
    return (collapsed ? '展开' : '收起') + noun;
}

function syncFeedRowCollapseButton(row) {
    if (!row) return;
    var collapsed = row.classList.contains('is-collapsed');
    var button = row.querySelector('.feed-row-collapse');
    if (!button) return;
    button.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    button.setAttribute('aria-label', feedRowCollapseAriaLabel(row, collapsed));
}

function toggleCollapsibleFeedRow(row, manual) {
    if (!row) return;
    row.classList.toggle('is-collapsed');
    if (manual) row.dataset.manualToggle = '1';
    syncFeedRowCollapseButton(row);
}

function autoCollapseLlmReasoningRow(row) {
    if (!row || !row.classList.contains('feed--llm') || row.dataset.manualToggle === '1') return;
    var collapse = function () {
        row.classList.add('is-collapsed');
        syncFeedRowCollapseButton(row);
    };
    if (row.isConnected && row.getAttribute('data-llm-live-row') === '1') {
        mutateSmoothTraceRowHeight(row, collapse);
    } else {
        collapse();
    }
}

function createProcessFeedRow(ctx, type, initialText, streamOpts, runSessionId, toolCallIdOpt) {
    streamOpts = streamOpts || {};
    if (type == null) type = 'log-entry';
    stripWelcome(ctx);
    if (!streamOpts.historyHydrate && !streamOpts.keepTemporaryStatus
        && typeof removeTemporaryStatus === 'function'
        && (typeof replayingMessages === 'undefined' || !replayingMessages)) {
        removeTemporaryStatus(ctx);
    }
    const body = getProcessBody(ctx);
    if (!body) return;
    const meta = TRACE_ROW[type] || TRACE_ROW['log-entry'];
    const row = document.createElement('div');
    row.className = 'feed-item ' + meta.c;
    row.setAttribute('data-log-type', type);
    var rowGeneration = streamOpts.reactGeneration != null
        ? Math.max(0, Number(streamOpts.reactGeneration) || 0) : reactGenerationForContext(ctx);
    var rowRunId = streamOpts.runId || (ctx && ctx.runId);
    row.setAttribute('data-react-generation', String(rowGeneration));
    if (rowRunId) row.setAttribute('data-run-id', String(rowRunId));
    if (toolCallIdOpt != null && String(toolCallIdOpt) !== '') row.setAttribute('data-tool-call-id', String(toolCallIdOpt));
    var isReasoningRow = type === 'llm-reasoning';
    var rowCanCollapse = type === 'tool-call' || isReasoningRow;
    var initialCollapseLabel = isReasoningRow ? '收起思考' : '收起工具行';
    var rowCollapseBtn = rowCanCollapse
        ? '<button type="button" class="feed-row-collapse" aria-expanded="true" aria-label="' + initialCollapseLabel + '">'
            + '<span class="ms-icon feed-row-collapse-chevron" aria-hidden="true" data-i18n-skip="1" data-icon="keyboard_arrow_up"></span></button>'
        : '';
    row.innerHTML = '<div class="feed-row">'
        + '<span class="feed-label">' + meta.label + '</span>'
        + '<div class="feed-chunk">'
        + '<div class="feed-chunk-scroller"></div></div>'
        + rowCollapseBtn
        + '</div>';
    const chunk = row.querySelector('.feed-chunk');
    const sc = row.querySelector('.feed-chunk-scroller');
    if (isReasoningRow) chunk.classList.add('expanded');
    if (rowCanCollapse) {
        const collapseBtn = row.querySelector('.feed-row-collapse');
        if (collapseBtn) {
            collapseBtn.addEventListener('click', function (e) {
                e.preventDefault();
                e.stopPropagation();
                toggleCollapsibleFeedRow(row, true);
            });
        }
    }
    var txtForUi = initialText;
    if (type === 'llm-reasoning' || type === 'llm-response') txtForUi = trimSurroundingBlankLines(txtForUi);
    if (type === 'llm-response') row._processBriefRawText = String(txtForUi || '');
    // Folding clips the view; tool arguments and output keep their full body.
    var initialUiText = type === 'llm-reasoning' || type === 'llm-response' || type === 'tool-call'
        ? (txtForUi == null ? '' : String(txtForUi)) : truncateLogTextForUi(txtForUi);
    if (type === 'status' || type === 'error-log' || type === 'tool-call'
        || type === 'compact-summary' || type === 'context-trim'
        || type === 'context-summary' || type === 'key-context') {
        if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, initialUiText);
        else sc.textContent = initialUiText;
    } else {
        sc.textContent = initialUiText;
    }
    if (streamOpts.streaming && (isReasoningRow || type === 'llm-response')) {
        chunk.classList.add('is-streaming');
        row.setAttribute('data-llm-live-row', '1');
    }
    if (type === 'llm-reasoning' && !streamOpts.streaming) autoCollapseLlmReasoningRow(row);
    bindFeedChunkInteraction(chunk);
    bindFeedChunkScrollChain(sc);
    if (Number(streamOpts.firstRuntimeSeq) > 0) row.dataset.executionFirstSeq = String(streamOpts.firstRuntimeSeq);
    insertReactOrderedFeedRow(body, row, type, streamOpts.reactIter, rowGeneration);
    if (typeof translateUiNode === 'function') translateUiNode(row);
    var isHistoryHydrate = !!(
        replayingMessages || streamOpts.historyHydrate
        || (ctx && ctx.currentTurn && ctx.currentTurn.dataset.processLoading === '1')
    );
    var isInitialLiveStatusRow = !isHistoryHydrate && type === 'status'
        && body.querySelectorAll('.feed-item[data-log-type="status"]').length === 1;
    /* 流式行（llm-reasoning / llm-response）插入时还是空行：插入动画把行高动画到
       「空行高度」，动画期间 overflow:clip 会把随后流入的文字裁掉，动画结束的同一
       帧整行再跳高（窄栏实测裁切 289px、释放瞬间单帧跳 440px，行内文字与下方内容
       一起被甩动）。这类行不做插入高度动画，让行高直接跟随内容。 */
    var isLiveStreamRow = !!(streamOpts.streaming
        && (isReasoningRow || type === 'llm-response' || type === 'context-summary'));
    if (!isHistoryHydrate && !isInitialLiveStatusRow && !isLiveStreamRow) {
        animateSmoothTraceRowInsertion(row);
    }
    if (isInitialLiveStatusRow) finishStreamScrollIfFollow(ctx, runSessionId);
    if (type === 'error-log') {
        var errHint = document.createElement('div');
        errHint.className = 'feed-error-contact-hint';
        errHint.textContent = '如需帮助或反馈，请联系GitHub @sugarfreeecho';
        body.appendChild(errHint);
    }
    const agg = body.closest('.process-aggregate');
    registerProcessAggregateRow(agg, row);
    if (streamOpts.reactIter != null && Number.isFinite(Number(streamOpts.reactIter))) {
        var ri = Math.max(1, Math.floor(Number(streamOpts.reactIter)));
        bumpAggregateMaxReactIter(agg, ri);
    }
    if (!replayingMessages && agg && agg.classList.contains('is-collapsed')) {
        updateProcessBrief(agg);
    }
    else if (!replayingMessages) requestAnimationFrame(function () { scheduleFeedChunkOverflowRefresh(chunk); });
    if (!replayingMessages) refreshAggregateStatsSmart(agg);
    if (!streamOpts.streaming && !isInitialLiveStatusRow && !streamOpts.suppressFollow) scrollContentAreaIfFollow(ctx, runSessionId);
    return sc;
}

function appendLlmStreamDelta(ctx, ev, runSessionId) {
    if (!ctx || !ctx.llm) return;
    // 收到 reasoning/content 增量时，移除"正在思考中..."条目
    removeTemporaryStatus(ctx);
    const l = ctx.llm;
    const iter = ev.react_iter;
    const seq = Number(ev.stream_seq || 0);
    if (Number.isFinite(seq) && seq > 0) {
        if (l.llmDeltaLastSeq !== null && seq < l.llmDeltaLastSeq) finalizeLlmStreamChunks(ctx);
        l.llmDeltaLastSeq = seq;
    }
    const part = ev.type === 'llm_reasoning_delta' ? 'reasoning' : 'response';
    if (hasSeenStreamDelta(ctx, ev, 'llm_' + part)) return;
    const delta = String(ev.delta || '');
    if (!delta) return;
    const replayedSnapshot = !!ev.replayed_snapshot;
    if (replayedSnapshot && part === 'response') {
        l.llmThinkTagMode = 'response';
        l.llmThinkTagCarry = '';
        l.llmThinkTagAllowLeading = true;
    }
    if (iter != null) {
        var body0 = getProcessBody(ctx);
        if (body0) bumpAggregateMaxReactIter(body0.closest('.process-aggregate'), iter);
    }
    const streamOpt = { streaming: true };
    if (iter != null && Number.isFinite(Number(iter))) streamOpt.reactIter = Number(iter);
    var pieces = part === 'response' ? feedThinkTaggedResponseDelta(l, delta) : [{ part: 'reasoning', text: delta }];
    var responseStarted = pieces.some(function (piece) {
        return piece && piece.part !== 'reasoning' && String(piece.text || '') !== '';
    });
    if (responseStarted) finalizeActiveLlmReasoningRow(ctx);
    for (var pi = 0; pi < pieces.length; pi += 1) {
        var piece = pieces[pi] || {};
        var piecePart = piece.part === 'reasoning' ? 'reasoning' : 'response';
        var pieceText = String(piece.text || '');
        if (!pieceText) continue;
        if (piecePart === 'reasoning') {
        if (l.llmStreamReasoningScroller && !l.llmStreamReasoningScroller.isConnected) {
            l.llmStreamReasoningScroller = null;
        }
        if (l.llmStreamReasoningIter !== iter) {
            flushLlmDeltaText(ctx);
            l.llmStreamReasoningIter = iter;
            var existingReasoning = findExistingLlmFeedRow(ctx, 'llm-reasoning', Number.isFinite(Number(iter)) ? Math.max(1, Math.floor(Number(iter))) : null, { liveOnly: true });
            l.llmStreamReasoningScroller = existingReasoning
                ? existingReasoning.querySelector('.feed-chunk-scroller')
                : createProcessFeedRow(ctx, 'llm-reasoning', '', streamOpt, runSessionId);
        }
        if (!l.llmStreamReasoningScroller) {
            var recoveredReasoning = findExistingLlmFeedRow(ctx, 'llm-reasoning', Number.isFinite(Number(iter)) ? Math.max(1, Math.floor(Number(iter))) : null, { liveOnly: true });
            l.llmStreamReasoningScroller = recoveredReasoning
                ? recoveredReasoning.querySelector('.feed-chunk-scroller')
                : createProcessFeedRow(ctx, 'llm-reasoning', '', streamOpt, runSessionId);
        }
        if (!l.llmStreamReasoningScroller) return;
        if (replayedSnapshot) {
            l.llmPendingReasoningDelta = '';
            writeLlmStreamText(l.llmStreamReasoningScroller, pieceText, 'reasoning');
        } else {
            l.llmPendingReasoningDelta = (l.llmPendingReasoningDelta || '') + pieceText;
        }
        } else {
        if (l.llmStreamResponseScroller && !l.llmStreamResponseScroller.isConnected) {
            l.llmStreamResponseScroller = null;
        }
        if (l.llmStreamResponseIter !== iter) {
            flushLlmDeltaText(ctx);
            l.llmStreamResponseIter = iter;
            var existingResponse = findExistingLlmFeedRow(ctx, 'llm-response', Number.isFinite(Number(iter)) ? Math.max(1, Math.floor(Number(iter))) : null, { liveOnly: true });
            l.llmStreamResponseScroller = existingResponse
                ? existingResponse.querySelector('.feed-chunk-scroller')
                : createProcessFeedRow(ctx, 'llm-response', '', streamOpt, runSessionId);
        }
        if (!l.llmStreamResponseScroller) {
            var recoveredResponse = findExistingLlmFeedRow(ctx, 'llm-response', Number.isFinite(Number(iter)) ? Math.max(1, Math.floor(Number(iter))) : null, { liveOnly: true });
            l.llmStreamResponseScroller = recoveredResponse
                ? recoveredResponse.querySelector('.feed-chunk-scroller')
                : createProcessFeedRow(ctx, 'llm-response', '', streamOpt, runSessionId);
        }
        if (!l.llmStreamResponseScroller) return;
        if (replayedSnapshot) {
            l.llmPendingResponseDelta = '';
            writeLlmStreamText(l.llmStreamResponseScroller, pieceText, 'response');
        } else {
            l.llmPendingResponseDelta = (l.llmPendingResponseDelta || '') + pieceText;
        }
        }
    }
    scheduleLlmDeltaFlush(ctx, runSessionId);
}

function finalizeActiveLlmReasoningRow(ctx) {
    var l = ctx && ctx.llm;
    var scroller = l && l.llmStreamReasoningScroller;
    if (!scroller || !scroller.isConnected) return;
    flushLlmDeltaText(ctx);
    var row = scroller.closest ? scroller.closest('.feed-item.feed--llm') : null;
    var chunk = row && row.querySelector ? row.querySelector('.feed-chunk') : null;
    if (chunk) {
        chunk.classList.remove('is-streaming');
        scheduleFeedChunkOverflowRefresh(chunk);
    }
    autoCollapseLlmReasoningRow(row);
    l.llmStreamReasoningScroller = null;
    l.llmStreamReasoningIter = null;
}

function upsertLlmFeedRow(ctx, content, logType, runSessionId, reactIter) {
    if (!ctx) return null;
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    if (logType === 'llm-response') {
        var split = splitThinkTagsForUi(content);
        if (split.reasoning && split.reasoning.trim()) upsertLlmFeedRow(ctx, split.reasoning, 'llm-reasoning', runSessionId, reactIter);
        content = split.content;
    }
    var ri = reactIter != null && Number.isFinite(Number(reactIter)) ? Math.max(1, Math.floor(Number(reactIter))) : null;
    var rawText = trimSurroundingBlankLines(String(content || ''));
    if (!rawText.trim()) return null;
    var existing = findExistingLlmFeedRow(ctx, logType, ri);
    if (existing) {
        // Drain the old reveal buffer before installing the authoritative text.
        if (ctx.llm) resetLlmState(ctx);
        var sc = existing.querySelector('.feed-chunk-scroller');
        var ch = existing.querySelector('.feed-chunk');
        if (logType === 'llm-response') existing._processBriefRawText = rawText;
        if (sc) writeLlmStreamText(sc, rawText, logType === 'llm-response' ? 'response' : 'reasoning');
        if (ch) {
            ch.classList.remove('is-streaming');
            scheduleFeedChunkOverflowRefresh(ch);
        }
        existing.removeAttribute('data-llm-live-row');
        existing.setAttribute('data-event-committed', '1');
        if (logType === 'llm-reasoning') autoCollapseLlmReasoningRow(existing);
        removeDuplicateLlmFeedRows(ctx, existing, logType, ri);
        var agg = existing.closest && existing.closest('.process-aggregate');
        if (agg) {
            refreshAggregateStatsSmart(agg);
            if (!ctx.currentProcessGroup || !ctx.currentProcessGroup.isConnected) ctx.currentProcessGroup = agg;
        }
        scrollContentAreaIfFollow(ctx, runSessionId, 'text');
        return sc;
    }
    if (ctx.llm) resetLlmState(ctx);
    return appendLog(ctx, content, logType, runSessionId, ri);
}

function findExistingLlmFeedRow(ctx, logType, reactIter, opts) {
    if (!ctx) return null;
    opts = opts || {};
    var selector = '.feed-item[data-log-type="' + logType + '"]';
    selector += '[data-react-generation="' + reactGenerationForContext(ctx) + '"]';
    if (reactIter != null) selector += '[data-react-iter="' + reactIter + '"]';
    else selector += '[data-llm-live-row="1"]';
    if (opts.liveOnly) selector += '[data-llm-live-row="1"]';
    var roots = [];
    if (ctx.currentProcessGroup && ctx.currentProcessGroup.isConnected) {
        // react_iter restarts at 1 for a replacement run. Once a new process
        // block exists, never reuse an identically numbered LLM row from an
        // older block or reasoning and response will be split across runs.
        roots.push(ctx.currentProcessGroup);
    } else if (!replayingMessages && ctx.stream && ctx.stream.querySelectorAll) {
        roots.push(ctx.stream);
    }
    for (var r = 0; r < roots.length; r += 1) {
        var matches = roots[r].querySelectorAll(selector);
        if (matches && matches.length) {
            var runId = String(ctx.runId || '');
            for (var i = matches.length - 1; i >= 0; i -= 1) {
                if (!runId || String(matches[i].getAttribute('data-run-id') || '') === runId) {
                    return matches[i];
                }
            }
        }
    }
    return null;
}

function removeDuplicateLlmFeedRows(ctx, keepRow, logType, reactIter) {
    if (!ctx || !ctx.stream || !ctx.stream.querySelectorAll || !keepRow) return;
    var selector = '.feed-item[data-log-type="' + logType + '"]';
    selector += '[data-react-generation="' + reactGenerationForContext(ctx) + '"]';
    if (reactIter != null) selector += '[data-react-iter="' + reactIter + '"]';
    var rows = ctx.stream.querySelectorAll(selector);
    if (!rows || rows.length <= 1) return;
    rows.forEach(function (row) {
        if (ctx.runId && String(row.getAttribute('data-run-id') || '') !== String(ctx.runId)) return;
        if (row !== keepRow && row.getAttribute('data-llm-live-row') === '1') {
            unregisterProcessAggregateRow(row);
            row.remove();
        }
    });
}

function parseMessageTimestamp(value) {
    if (value == null || value === '') return null;
    if (typeof value === 'number' && isFinite(value)) {
        return new Date(value > 100000000000 ? value : value * 1000);
    }
    var d = new Date(String(value));
    return isNaN(d.getTime()) ? null : d;
}

function formatUserMessageTimestamp(value) {
    var d = parseMessageTimestamp(value);
    if (!d) return '';
    try {
        return new Intl.DateTimeFormat(undefined, {
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
            timeZoneName: 'short',
            hour12: false,
        }).format(d);
    } catch (e) {
        return d.toLocaleString();
    }
}

function refreshUserMessageTimes(root) {
    var scope = root || document;
    if (!scope || !scope.querySelectorAll) return;
    scope.querySelectorAll('.user-message-time[data-created-at]').forEach(function (el) {
        var raw = el.getAttribute('data-created-at') || '';
        var txt = formatUserMessageTimestamp(raw);
        if (txt && el.textContent !== txt) el.textContent = txt;
    });
}

function appendMessage(ctx, role, content, meta, runSessionId) {
    meta = meta || {};
    // 消息时间自动刷新由统一节拍器的共享任务负责（见 session-management 的 ensureSidebarTextTimesAutoRefresh）。
    if (typeof ensureSidebarTextTimesAutoRefresh === 'function') ensureSidebarTextTimesAutoRefresh();
    stripWelcome(ctx);
    if (role === 'user' && meta.eventIndex != null && Number.isFinite(Number(meta.eventIndex))) {
        var streamRoot = (ctx && ctx.stream) || chatContainer;
        var existingUser = null;
        if (streamRoot && streamRoot.querySelector && typeof CSS !== 'undefined' && CSS.escape) {
            try {
                existingUser = streamRoot.querySelector('.msg-wrap--user[data-event-index="' + CSS.escape(String(meta.eventIndex)) + '"]');
            } catch (e) { existingUser = null; }
        }
        if (existingUser) {
            var existingMessage = existingUser.querySelector('.message');
            var rawStrExisting = content == null ? '' : String(content);
            if (existingMessage && messageRawMarkdown.get(existingUser) !== rawStrExisting) {
                messageRawMarkdown.set(existingUser, rawStrExisting);
                existingMessage.textContent = rawStrExisting;
                linkifyAssistantTextNodes(existingMessage);
                renderUserMessageContent(existingUser, existingMessage, rawStrExisting, linkifyAssistantTextNodes);
            }
            if (meta.runtimeSeq != null && Number.isFinite(Number(meta.runtimeSeq)) && Number(meta.runtimeSeq) > 0) {
                existingUser.setAttribute('data-runtime-seq', String(Math.floor(Number(meta.runtimeSeq))));
            }
            if (meta.runtimeEventType) {
                existingUser.setAttribute('data-runtime-event-type', String(meta.runtimeEventType));
            }
            if (meta.createdAt || meta.created_at || meta.timestamp) {
                existingUser.setAttribute('data-created-at', String(meta.createdAt || meta.created_at || meta.timestamp));
            }
            if (!replayingMessages) rebuildToc({ localOnly: true });
            renderDurableAttachmentImages(existingUser, meta.attachments || []);
            return existingUser;
        }
    }
    const wrap = document.createElement('div');
    wrap.className = 'msg-wrap msg-wrap--' + (role === 'user' ? 'user' : 'assistant');
    if (role === 'assistant') wrap.classList.add('msg-wrap--answer-frame');
    if (meta.eventIndex != null) wrap.setAttribute('data-event-index', String(meta.eventIndex));
    if (meta.runtimeSeq != null && Number.isFinite(Number(meta.runtimeSeq)) && Number(meta.runtimeSeq) > 0) {
        wrap.setAttribute('data-runtime-seq', String(Math.floor(Number(meta.runtimeSeq))));
    }
    if (meta.runtimeEventType) {
        wrap.setAttribute('data-runtime-event-type', String(meta.runtimeEventType));
    }
    if (meta.truncateBeforeSeq != null && Number.isFinite(Number(meta.truncateBeforeSeq)) && Number(meta.truncateBeforeSeq) > 0) {
        wrap.setAttribute('data-truncate-before-seq', String(Math.floor(Number(meta.truncateBeforeSeq))));
    }
    var tTrunc = meta.turnTruncateIdx;
    if (tTrunc == null) { if (role === 'user' && meta.eventIndex != null) tTrunc = meta.eventIndex; }
    if (tTrunc != null && tTrunc >= 0) wrap.setAttribute('data-truncate-from', String(tTrunc));
    if (role === 'user') {
        if (meta.eventIndex != null && meta.eventIndex >= 0) {
            wrap.id = 'user-msg-' + meta.eventIndex;
        } else {
            const n = (ctx.stream || chatContainer).querySelectorAll('.msg-wrap--user').length;
            wrap.id = 'user-msg-' + n;
        }
    }
    const div = document.createElement('div');
    div.className = 'message ' + (role === 'user' ? 'user' : 'assistant');
    var rawStr = content == null ? '' : String(content);
    var displayStr = rawStr;
    if (role === 'assistant') {
        var assistantSplit = splitThinkTagsForUi(rawStr);
        displayStr = stripOrphanThinkCloseForFinalCard(assistantSplit.content);
    }
    messageRawMarkdown.set(wrap, displayStr);
    if (role === 'user') {
        if (userMessageShouldCollapse(rawStr)) {
            wrap.classList.add('has-turn-process');
            div.classList.add('is-collapsible');
            // 方案 C：内容始终是原文，折叠只是裁剪 + 渐隐
            var ful = document.createElement('div');
            ful.className = 'user-msg-full';
            if (typeof renderSelectedSkillsUiMessage === 'function') renderSelectedSkillsUiMessage(ful, rawStr, linkifyAssistantTextNodes);
            else {
                ful.textContent = rawStr;
                linkifyAssistantTextNodes(ful);
            }
            div.appendChild(ful);
            if (typeof buildUserMessageCollapseToggle === 'function') {
                div.appendChild(buildUserMessageCollapseToggle(wrap));
            }
        } else {
            div.textContent = rawStr;
            linkifyAssistantTextNodes(div);
        }
    } else if (role === 'assistant' && meta.uiRuntimeText && typeof setUiRuntimeText === 'function') {
        // System terminal statuses are plain text, not model markdown. Keep
        // their source in the runtime i18n store so language toggles restore
        // the original Chinese text exactly.
        setUiRuntimeText(div, displayStr);
    } else {
        // The assistant branch is the result Final card: formulas render as
        // Unicode math. User messages and plugin panels keep the plain pipeline.
        div.innerHTML = renderMarkdown(displayStr, role === 'assistant' ? { unicodeMath: true } : null);
        enhanceAssistantMessageContent(div);
    }
    wrap.appendChild(div);
    if (role === 'user') {
        var createdAt = meta.createdAt || meta.created_at || meta.timestamp || new Date().toISOString();
        wrap.setAttribute('data-created-at', String(createdAt));
    }
    if (role === 'user' && !div.classList.contains('is-collapsible')) {
        renderUserMessageContent(wrap, div, rawStr, linkifyAssistantTextNodes);
    }
    renderDurableAttachmentImages(wrap, meta.attachments || []);
    attachMessageToolbar(wrap, role);
    (ctx.stream || chatContainer).appendChild(wrap);
    if (role === 'assistant') {
        if (ctx.currentProcessGroup) {
            ctx.currentProcessGroup._processFinalResponseComparable = normalizeProcessBriefComparableText(displayStr);
            if (ctx.currentProcessGroup.isConnected) {
                ctx.currentProcessGroup.classList.add('is-collapsed');
                const ttop = ctx.currentProcessGroup.querySelector('.process-aggregate-top');
                if (ttop) ttop.setAttribute('aria-expanded', 'false');
                updateProcessBrief(ctx.currentProcessGroup);
            }
        }
        sealProcessGroup(ctx);
    }
    if (role === 'user' && !replayingMessages) rebuildToc({ localOnly: true });
    if (!replayingMessages) {
        if (role === 'user') scrollChatToBottomIfFollow(runSessionId, { force: true });
        else {
            cancelSmoothStreamFollowForFinal(ctx);
            scrollChatToBottomIfFollow(runSessionId, {});
        }
    }
}

function handleTraceChunkClick(e) {
    if (e) e.stopPropagation();
    this.classList.toggle('expanded');
    var self = this;
    requestAnimationFrame(function () {
        refreshFeedChunkOverflow(self);
        registerMermaidLazy(self);
    });
}

function handleToolRowChunkClick(e) {
    if (e) e.stopPropagation();
    var row = this.closest ? this.closest('.feed-item') : null;
    if (!row) return;
    toggleCollapsibleFeedRow(row, true);
}

function handleLlmRowChunkClick(e) {
    if (e) e.stopPropagation();
    var row = this.closest ? this.closest('.feed-item') : null;
    if (!row) return;
    toggleCollapsibleFeedRow(row, true);
}

function bindFeedChunkInteraction(ch) {
    ch.removeEventListener('click', handleTraceChunkClick);
    ch.removeEventListener('click', handleToolRowChunkClick);
    ch.removeEventListener('click', handleLlmRowChunkClick);
    // 压缩行内的思考由 details 控制开合，文本本身可直接选择。
    if (ch.closest('.context-summary-reasoning')) return;
    // Tool rows use the row-level fold (feed-row-collapse) as their single
    // collapse affordance; clicking the command text toggles the same fold.
    // Keep the content-height expand for LLM/log/etc. rows.
    var row = ch.closest ? ch.closest('.feed-item') : null;
    if (row && row.classList.contains('feed--context-injection')) return;
    if (row && row.classList.contains('feed--tool')) {
        ch.addEventListener('click', handleToolRowChunkClick);
        return;
    }
    if (row && row.classList.contains('feed--llm')) {
        ch.addEventListener('click', handleLlmRowChunkClick);
        return;
    }
    ch.addEventListener('click', handleTraceChunkClick);
}

function bindExistingLogInteractions(root) {
    const el = root || getVisibleChatStream() || chatContainer;
    if (!el) return;
    el.querySelectorAll('.feed-chunk').forEach(function (ch) {
        bindFeedChunkInteraction(ch);
        const sc = ch.querySelector('.feed-chunk-scroller');
        if (sc) bindFeedChunkScrollChain(sc);
    });
    el.querySelectorAll('.process-aggregate').forEach(function (agg) {
        bindProcessAggregateInteractions(agg);
    });
    el.querySelectorAll('.process-aggregate-brief').forEach(bindProcessBriefScrollChain);
}

function finalizeExistingLogLayout(root) {
    const el = root || getVisibleChatStream() || chatContainer;
    if (!el) return;
    el.querySelectorAll('.feed-chunk').forEach(function (ch) {
        scheduleFeedChunkOverflowRefresh(ch);
    });
    el.querySelectorAll('.process-aggregate').forEach(function (agg) {
        bindProcessAggregateHeightButton(agg);
        if (agg.classList.contains('is-collapsed')) updateProcessBrief(agg);
        refreshAggregateStatsSmart(agg);
    });
}

function bindExistingLogs(root) {
    bindExistingLogInteractions(root);
    finalizeExistingLogLayout(root);
}

function appendLog(ctx, content, type, runSessionId, reactIter) {
    if (type == null) type = 'log-entry';
    const tStr = (content == null) ? '' : String(content);
    if ((type === 'llm-reasoning' || type === 'llm-response') && !trimSurroundingBlankLines(tStr).trim()) return null;
    var so = null;
    if (reactIter != null && Number.isFinite(Number(reactIter))) so = { reactIter: Number(reactIter) };
    return createProcessFeedRow(ctx, type, tStr, so, runSessionId);
}

function getLastProcessFeedItem(body) {
    if (!body || !body.querySelectorAll) return null;
    var rows = body.querySelectorAll('.feed-item');
    return rows && rows.length ? rows[rows.length - 1] : null;
}

function appendModelSwitchStatus(ctx, event, runSessionId) {
    if (!ctx) return null;
    var content = String((event && event.content) || '').trim();
    if (!content) return null;
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    var sc = ctx._modelSwitchStatusScroller;
    var body = getProcessBody(ctx);
    var lastRow = getLastProcessFeedItem(body);
    var row = sc && sc.isConnected && sc.closest ? sc.closest('.feed-item') : null;
    var canReuse = !!(row && row === lastRow && row.getAttribute('data-model-switch-status') === '1');
    if (!canReuse && lastRow && lastRow.getAttribute('data-model-switch-status') === '1') {
        sc = lastRow.querySelector('.feed-chunk-scroller');
        row = lastRow;
        canReuse = !!(sc && sc.isConnected);
    }
    if (!canReuse) {
        sc = appendLog(ctx, content, 'status', runSessionId);
        var newRow = sc && sc.closest ? sc.closest('.feed-item') : null;
        if (newRow) newRow.setAttribute('data-model-switch-status', '1');
        ctx._modelSwitchStatusScroller = sc;
        return sc;
    }
    var prev = (typeof getUiRuntimeText === 'function' ? getUiRuntimeText(sc) : String(sc.textContent || '')).trim();
    if (prev.indexOf(content) < 0) {
        var merged = truncateLogTextForUi(prev ? (prev + '\n' + content) : content);
        if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, merged);
        else sc.textContent = merged;
    }
    var ch = sc.closest && sc.closest('.feed-chunk');
    if (ch) {
        refreshFeedChunkOverflow(ch);
        requestAnimationFrame(function () { refreshFeedChunkOverflow(ch); });
    }
    scrollContentAreaIfFollow(ctx, runSessionId, 'text');
    return sc;
}

function flushProgressDeltaText(ctx, logType, opts) {
    if (!ctx || !ctx.progressStream) return;
    var st = ctx.progressStream[logType];
    if (!st) return;
    if (st.flushRaf) {
        cancelAnimationFrame(st.flushRaf);
        st.flushRaf = 0;
    }
    if (st.pending && st.scroller && st.scroller.isConnected) {
        var modelText = ['context-summary-reasoning', 'context-summary', 'key-context'].indexOf(logType) >= 0;
        var row = st.scroller.closest('.feed-item');
        if (modelText && row && row.hasAttribute && row.hasAttribute('data-smooth-trace-layout-owned')
            && typeof cancelSmoothTraceLayoutAnimation === 'function') cancelSmoothTraceLayoutAnimation(row);
        var smooth = opts && opts.smooth === true && modelText;
        var take = smooth
            ? takeSmoothTextPrefix(st.pending, computeSmoothRevealCount(st.pending.length, opts.dtMs || 16.67))
            : {segment: st.pending, rest: ''};
        var current = typeof getUiRuntimeText === 'function' ? getUiRuntimeText(st.scroller) : String(st.scroller.textContent || '');
        var merged = truncateLogTextForUi(current + take.segment);
        if (logType === 'context-summary-reasoning') {
            var node = st.scroller.firstChild;
            if (node && node === st.scroller.lastChild && node.nodeType === 3 && merged.indexOf(current) === 0) {
                node.appendData(merged.slice(current.length));
            } else st.scroller.textContent = merged;
        }
        else if (typeof setUiRuntimeText === 'function') setUiRuntimeText(st.scroller, merged, true);
        else st.scroller.textContent = merged;
        var ch = st.scroller.closest('.feed-chunk');
        if (ch) refreshFeedChunkOverflow(ch);
        st.pending = take.rest;
    } else {
        st.pending = '';
    }
    if (!st.pending) st.revealLastTs = 0;
}

function finalizeProgressStreamChunks(ctx) {
    if (!ctx) return;
    finishCompressionReasoning(ctx);
    var types = ctx.progressStream ? Object.keys(ctx.progressStream) : [];
    for (var i = 0; i < types.length; i += 1) flushProgressDeltaText(ctx, types[i]);
    var streamRoot = ctx.stream;
    if (streamRoot) {
        streamRoot.querySelectorAll('.feed-item .feed-chunk.is-streaming').forEach(function (ch) {
            ch.classList.remove('is-streaming');
            refreshFeedChunkOverflow(ch);
        });
    }
    ctx.progressStream = {};
}

function discardProgressStreamChunks(ctx) {
    if (!ctx) return;
    var streamRoot = ctx.stream;
    var chunks = [];
    var types = ctx.progressStream ? Object.keys(ctx.progressStream) : [];
    for (var i = 0; i < types.length; i += 1) {
        var st = ctx.progressStream[types[i]];
        if (!st) continue;
        if (st.flushRaf) cancelAnimationFrame(st.flushRaf);
        var chunk = st.scroller && st.scroller.closest ? st.scroller.closest('.feed-chunk') : null;
        if (chunk && chunks.indexOf(chunk) < 0) chunks.push(chunk);
    }
    if (streamRoot) {
        streamRoot.querySelectorAll(
            '.feed-item[data-log-type="context-trim"] .feed-chunk.is-streaming, '
            + '.feed-item[data-log-type="context-summary"] .feed-chunk.is-streaming, '
            + '.feed-item[data-log-type="key-context"] .feed-chunk.is-streaming'
        ).forEach(function (chunk) {
            if (chunks.indexOf(chunk) < 0) chunks.push(chunk);
        });
    }
    chunks.forEach(function (chunk) {
        var row = chunk.closest('.feed-item');
        if (!row || !row.parentNode) return;
        if (row.getAttribute('data-log-type') !== 'context-summary') {
            row.remove();
            return;
        }
        // 同一压缩行还包含状态和已结束的思考；只清理当前活动草稿。
        var reasoning = chunk.closest('.context-summary-reasoning');
        if (reasoning) reasoning.remove();
        else {
            var sc = chunk.querySelector('.feed-chunk-scroller');
            var raw = typeof getUiRuntimeText === 'function' ? getUiRuntimeText(sc) : (sc.textContent || '');
            var head = typeof sc._contextProgressBodyOffset === 'number'
                ? raw.slice(0, sc._contextProgressBodyOffset).trim() : '';
            if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, head);
            else sc.textContent = head;
            sc._contextProgressBodyOffset = head.length;
            chunk.classList.remove('is-streaming');
            refreshFeedChunkOverflow(chunk);
        }
        var summary = row.querySelector('.feed-chunk-scroller');
        if (!row.querySelector('.context-summary-reasoning') && !summary.textContent.trim()) row.remove();
    });
    ctx.progressStream = {};
    if (ctx.progressScrollers) {
        var reasoningScroller = ctx.progressScrollers['context-summary-reasoning'];
        var reasoning = reasoningScroller && reasoningScroller.closest('.context-summary-reasoning');
        if (reasoning) reasoning.removeAttribute('data-compression-live');
        delete ctx.progressScrollers['context-summary-reasoning'];
        ['context-trim', 'context-summary', 'key-context'].forEach(function (type) {
            var scroller = ctx.progressScrollers[type];
            if (!scroller || !scroller.isConnected) delete ctx.progressScrollers[type];
        });
    }
}

function scheduleProgressDeltaFlush(ctx, runSessionId, logType) {
    if (!ctx || !ctx.progressStream) return;
    var st = ctx.progressStream[logType];
    if (!st || st.flushRaf) return;
    st.flushRaf = requestAnimationFrame(function (now) {
        st.flushRaf = 0;
        var smooth = !replayingMessages && typeof isSmoothStreamActive === 'function' && isSmoothStreamActive();
        var dtMs = smooth && st.revealLastTs > 0
            ? smoothStreamClamp(now - st.revealLastTs, 1, 120) : 16.67;
        st.revealLastTs = now;
        flushProgressDeltaText(ctx, logType, {smooth: smooth, dtMs: dtMs});
        followStreamProcessScroll(ctx, runSessionId, 'text');
        if (st.pending) scheduleProgressDeltaFlush(ctx, runSessionId, logType);
    });
}

/** Reuse progress rows only while this compaction remains at the feed tail. */
function prepareContextProgressRows(ctx) {
    if (!ctx) return;
    var tail = ctx.contextProgressTailRow;
    if (!tail) return;
    var next = tail.nextElementSibling;
    // An append-mode follow-up stays after the active execution until it is
    // consumed. It does not split a compression into one row per delta.
    var onlyPendingSteer = next && !next.nextElementSibling && next.matches(
        '.feed-item[data-log-type="user-steer"][data-steer-mode="append"][data-steer-pending="1"]'
    );
    if (tail.isConnected && tail.parentNode === getProcessBody(ctx) && (!next || onlyPendingSteer)) return;
    finalizeProgressStreamChunks(ctx);
    ctx.progressScrollers = {};
    ctx.contextProgressTailRow = null;
    resetKeyContextStreamFilter(ctx);
}

/** 每次压缩的各阶段共用各自一条 feed，后续压缩在执行过程末尾新建。 */
function ensureProgressScroller(ctx, logType, runSessionId) {
    if (!ctx) return null;
    prepareContextProgressRows(ctx);
    if (!ctx.progressScrollers) ctx.progressScrollers = {};
    var sc = ctx.progressScrollers[logType];
    if (sc && sc.isConnected) return sc;
    sc = appendLog(ctx, '', logType, runSessionId);
    if (sc) {
        ctx.progressScrollers[logType] = sc;
        ctx.contextProgressTailRow = sc.closest('.feed-item');
    }
    return sc;
}

/** 思考和摘要共用一条压缩行，重试的思考使用各自可折叠的区块。 */
function createCompressionReasoningScroller(ctx, runSessionId) {
    var summary = ensureProgressScroller(ctx, 'context-summary', runSessionId);
    if (!summary) return null;
    var row = summary.closest('.feed-item');
    var content = row.querySelector('.context-summary-content');
    if (!content) {
        content = document.createElement('div');
        content.className = 'context-summary-content';
        var summaryChunk = summary.closest('.feed-chunk');
        summaryChunk.parentNode.insertBefore(content, summaryChunk);
        content.appendChild(summaryChunk);
    }
    var reasoning = document.createElement('details');
    reasoning.className = 'context-summary-reasoning';
    reasoning.open = true;
    reasoning.setAttribute('data-compression-live', '1');
    reasoning.innerHTML = '<summary>思考</summary><div class="feed-chunk expanded is-streaming">'
        + '<div class="feed-chunk-scroller"></div></div>';
    var sc = reasoning.querySelector('.feed-chunk-scroller');
    bindFeedChunkScrollChain(sc);
    reasoning.addEventListener('toggle', function () {
        refreshFeedChunkOverflow(sc.closest('.feed-chunk'));
        scrollContentAreaIfFollow(ctx, runSessionId, 'text');
    });
    content.appendChild(reasoning);
    if (typeof translateUiNode === 'function') translateUiNode(reasoning.querySelector('summary'));
    return sc;
}

/** 压缩推理只在当前执行过程的压缩行内显示，与主模型思考状态独立。 */
function appendCompressionReasoningDelta(ctx, event, runSessionId) {
    if (!ctx || !event || !event.delta) return;
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    prepareContextProgressRows(ctx);
    var logType = 'context-summary-reasoning';
    if (!ctx.progressScrollers) ctx.progressScrollers = {};
    if (!ctx.progressStream) ctx.progressStream = {};
    var sc = ctx.progressScrollers[logType];
    if (!sc || !sc.isConnected) {
        sc = createCompressionReasoningScroller(ctx, runSessionId);
        if (!sc) return;
        ctx.progressScrollers[logType] = sc;
    }
    var st = ctx.progressStream[logType];
    if (!st) {
        st = { scroller: sc, pending: '', flushRaf: 0 };
        ctx.progressStream[logType] = st;
    }
    if (event.replayed_snapshot) {
        // 重连快照是累计全文；覆盖旧预览，不能再追加一次。
        if (st.flushRaf) cancelAnimationFrame(st.flushRaf);
        st.flushRaf = 0;
        st.pending = '';
        sc.textContent = '';
    }
    var chunk = sc.closest('.feed-chunk');
    if (chunk) chunk.classList.add('is-streaming');
    st.pending += String(event.delta);
    if (event.replayed_snapshot || replayingMessages) flushProgressDeltaText(ctx, logType);
    else scheduleProgressDeltaFlush(ctx, runSessionId, logType);
}

function finishCompressionReasoning(ctx, requestEnded) {
    if (!ctx) return;
    var logType = 'context-summary-reasoning';
    finalizeProgressStreamForType(ctx, logType);
    var sc = ctx.progressScrollers && ctx.progressScrollers[logType];
    if (sc && sc.isConnected) {
        var reasoning = sc.closest('.context-summary-reasoning');
        if (reasoning && !reasoning._compressionReasoningFinished) {
            reasoning.open = false;
            reasoning._compressionReasoningFinished = true;
        }
        if (requestEnded !== false && reasoning) reasoning.removeAttribute('data-compression-live');
    }
    // 正文开始时保留引用；请求结束后下一轮/重试在同一压缩行内新建思考区。
    if (requestEnded !== false && ctx.progressScrollers) delete ctx.progressScrollers[logType];
}

/** 落盘正文：替换流式段或追加到状态行后，与刷新后 ui_events 回放一致 */
function applyProgressPersistedBody(ctx, content, logType, runSessionId) {
    if (!ctx) return;
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    prepareContextProgressRows(ctx);
    var text = String(content || '').trim();
    if (!text) return;
    var st = ctx.progressStream && ctx.progressStream[logType];
    finalizeProgressStreamForType(ctx, logType);
    var sc = ensureProgressScroller(ctx, logType, runSessionId);
    if (!sc) return;
    var bodyOffset = st && typeof st.bodyOffset === 'number' ? st.bodyOffset : sc._contextProgressBodyOffset;
    var prevTxt = typeof getUiRuntimeText === 'function' ? getUiRuntimeText(sc) : (sc.textContent || '');
    var head = (typeof bodyOffset === 'number' ? prevTxt.slice(0, bodyOffset) : prevTxt).trim();
    var prefix = head ? head + '\n\n' : '';
    var merged = prefix + text;
    sc._contextProgressBodyOffset = prefix.length;
    var persistedText = truncateLogTextForUi(merged);
    if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, persistedText);
    else sc.textContent = persistedText;
    var chSet = sc.closest('.feed-chunk');
    if (chSet) {
        chSet.classList.remove('is-streaming');
        refreshFeedChunkOverflow(chSet);
        requestAnimationFrame(function () { refreshFeedChunkOverflow(chSet); });
    }
    ctx.progressScrollers[logType] = sc;
    scrollContentAreaIfFollow(ctx, runSessionId, 'text');
}

/** 压缩/要点执行端输出：在同一 feed 内流式追加正文（不另起 feed 块） */
function appendProgressStreamDelta(ctx, delta, logType, runSessionId, opts) {
    if (!ctx || !delta) return;
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    prepareContextProgressRows(ctx);
    if (!ctx.progressStream) ctx.progressStream = {};
    var piece = String(delta);
    if (!piece) return;
    var sc = ensureProgressScroller(ctx, logType, runSessionId);
    if (!sc) return;
    var chunk = sc.closest('.feed-chunk');
    if (chunk) chunk.classList.add('is-streaming');
    var st = ctx.progressStream[logType];
    if (!st) {
        var sourceText = typeof getUiRuntimeText === 'function' ? getUiRuntimeText(sc) : (sc.textContent || '');
        var head = (typeof sc._contextProgressBodyOffset === 'number'
            ? sourceText.slice(0, sc._contextProgressBodyOffset) : sourceText).trim();
        var streamHead = head ? head + '\n\n' : '';
        if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, streamHead);
        else sc.textContent = streamHead;
        var bodyOffset = streamHead.length;
        sc._contextProgressBodyOffset = bodyOffset;
        st = { scroller: sc, pending: '', flushRaf: 0, bodyOffset: bodyOffset };
        ctx.progressStream[logType] = st;
    }
    if (opts && opts.snapshot) {
        if (st.flushRaf) cancelAnimationFrame(st.flushRaf);
        st.flushRaf = 0;
        st.pending = '';
        st.revealLastTs = 0;
        var sourceText = typeof getUiRuntimeText === 'function' ? getUiRuntimeText(sc) : (sc.textContent || '');
        var head = sourceText.slice(0, st.bodyOffset);
        if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, head);
        else sc.textContent = head;
    }
    st.pending += piece;
    if ((opts && opts.snapshot) || replayingMessages) flushProgressDeltaText(ctx, logType);
    else scheduleProgressDeltaFlush(ctx, runSessionId, logType);
}

/** 每个阶段只展示最新状态；更新状态时保留正在生成或已提交的正文。 */
function appendProgressLog(ctx, content, logType, runSessionId) {
    if (!ctx) return;
    var line = String(content || '');
    if (!line.trim()) return;
    if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
    var sc = ensureProgressScroller(ctx, logType, runSessionId);
    if (!sc) return;
    if (sc._contextProgressStatus === line) return;
    var st = ctx.progressStream && ctx.progressStream[logType];
    var offset = st && typeof st.bodyOffset === 'number' ? st.bodyOffset : sc._contextProgressBodyOffset;
    var previous = typeof getUiRuntimeText === 'function' ? getUiRuntimeText(sc) : (sc.textContent || '');
    var body = typeof offset === 'number' ? previous.slice(offset) : '';
    var prefix = line + (body || st ? '\n\n' : '');
    var progressText = truncateLogTextForUi(prefix + body);
    if (typeof setUiRuntimeText === 'function') setUiRuntimeText(sc, progressText);
    else sc.textContent = progressText;
    sc._contextProgressStatus = line;
    sc._contextProgressBodyOffset = prefix.length;
    if (st) st.bodyOffset = prefix.length;
    var ch = sc.closest('.feed-chunk');
    if (ch) {
        refreshFeedChunkOverflow(ch);
        requestAnimationFrame(function () { refreshFeedChunkOverflow(ch); });
    }
    scrollContentAreaIfFollow(ctx, runSessionId, 'text');
}

function finalizeProgressStreamForType(ctx, logType) {
    if (!ctx || !logType) return;
    flushProgressDeltaText(ctx, logType);
    if (ctx.progressStream && ctx.progressStream[logType]) {
        var st = ctx.progressStream[logType];
        if (st.scroller && st.scroller.isConnected) {
            var ch = st.scroller.closest('.feed-chunk');
            if (ch) {
                ch.classList.remove('is-streaming');
                refreshFeedChunkOverflow(ch);
            }
        }
        delete ctx.progressStream[logType];
    }
}
