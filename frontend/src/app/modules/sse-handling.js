const SSE_IDLE_TIMEOUT_MS = 120000;
const SSE_CONNECT_TIMEOUT_MS = 20000;
const SSE_RESUME_PROBE_TIMEOUT_MS = 20000;
const STREAM_RECONNECT_MAX_ATTEMPTS = 10;
const STREAM_RECONNECT_BASE_DELAY_MS = 500;
const STREAM_RECONNECT_MAX_DELAY_MS = 15000;
const streamReconnectStateBySession = Object.create(null);

function resetStreamReconnectState(sessionId) {
    var sid = String(sessionId || '');
    var state = streamReconnectStateBySession[sid];
    if (!state) return;
    if (state.timer) clearTimeout(state.timer);
    delete streamReconnectStateBySession[sid];
}

function streamReconnectState(sessionId) {
    var sid = String(sessionId || '');
    if (!streamReconnectStateBySession[sid]) {
        streamReconnectStateBySession[sid] = { attempts: 0, timer: null, exhausted: false };
    }
    return streamReconnectStateBySession[sid];
}

function isStreamConsuming(sessionId) {
    var sid = String(sessionId || '');
    var run = typeof getSessionRunState === 'function' ? getSessionRunState(sid) : null;
    return !!(run && run.ctx && run.ctx.streamConsuming);
}

function reportStreamReconnectExhausted(sessionId) {
    var sid = String(sessionId || '');
    var run = typeof getSessionRunState === 'function' ? getSessionRunState(sid) : null;
    var ctx = run && run.ctx;
    if (ctx && sid === String(currentSessionId || '')) {
        appendLog(ctx, '实时流恢复已停止重试（' + STREAM_RECONNECT_MAX_ATTEMPTS + ' 次）。请检查网络或服务状态后刷新页面。', 'error-log', sid);
    }
}

function sendPipelineKey(sessionId) {
    return String(sessionId || '__new_session__');
}

function isSendPipelineLocked(sessionId) {
    return !!sendPipelineLocksBySession[sendPipelineKey(sessionId)];
}

function acquireSendPipelineLock(sessionId) {
    const key = sendPipelineKey(sessionId);
    if (sendPipelineLocksBySession[key]) return null;
    const token = 'send-lock-' + Date.now() + '-' + Math.random().toString(16).slice(2);
    sendPipelineLocksBySession[key] = token;
    return { key: key, token: token };
}

function transferSendPipelineLock(lock, sessionId) {
    if (!lock || sendPipelineLocksBySession[lock.key] !== lock.token) return false;
    const nextKey = sendPipelineKey(sessionId);
    if (nextKey === lock.key) return true;
    if (sendPipelineLocksBySession[nextKey]) return false;
    delete sendPipelineLocksBySession[lock.key];
    sendPipelineLocksBySession[nextKey] = lock.token;
    lock.key = nextKey;
    return true;
}

function releaseSendPipelineLock(lock) {
    if (!lock) return;
    if (sendPipelineLocksBySession[lock.key] === lock.token) {
        delete sendPipelineLocksBySession[lock.key];
    }
}

/* ---------------------------------------------------------------------------
 * 会话级追问 dispatcher：所有显式“立即发送”共用同一 per-session 互斥链，
 * 保证同一会话同一时刻只处理一条追问，避免并发 steer 竞争。
 * ------------------------------------------------------------------------- */
function withFollowupDispatch(sessionId, fn) {
    var sid = String(sessionId || '');
    if (!sid) return Promise.resolve();
    var prev = followupDispatchChain[sid] || Promise.resolve();
    var run = function () { return Promise.resolve().then(fn); };
    // 前一条无论成功/失败都继续执行本条，避免一次失败永久堵塞后续追问。
    var next = prev.then(run, run);
    var settled = next.then(function () { return null; }, function () { return null; });
    followupDispatchChain[sid] = settled;
    settled.finally(function () {
        if (followupDispatchChain[sid] === settled) delete followupDispatchChain[sid];
    });
    return next;
}

function isFollowupDispatchBusy(sessionId) {
    return !!followupDispatchChain[String(sessionId || '')];
}

async function waitForSendPipelineIdle(sessionId, timeoutMs) {
    var sid = String(sessionId || '');
    var deadline = Date.now() + Math.max(0, Number(timeoutMs) || 0);
    while (isSendPipelineLocked(sid)) {
        if (Date.now() >= deadline) return false;
        await sleepMs(40);
    }
    return true;
}

function refreshPendingFollowupQueue(sessionId) {
    var sid = String(sessionId || '');
    if (!sid) return;
    renderFollowupQueue(sid);
}

function shouldApplySseSeqFilter(parsed) {
    if (!parsed || parsed.protocol === 'runtime_v2') return false;
    if (parsed.runtime_seq != null || parsed.runtimeSeq != null) return false;
    const type = String(parsed.type || '');
    if (type === 'context_trim_progress'
        || type === 'context_summary_progress'
        || type === 'key_context_progress'
        || type === 'context_trim_delta'
        || type === 'context_summary_delta'
        || type === 'context_summary_reasoning_delta'
        || type === 'context_summary_reasoning_end'
        || type === 'key_context_delta'
        || type === 'context_trim_body'
        || type === 'context_summary_body'
        || type === 'key_context_body') return false;
    return true;
}

function sseSequenceScope(parsed) {
    var scope = String((parsed && parsed.seq_scope) || 'legacy');
    // event_bus_seq restarts at 1 with the backend process. Keep dedupe within
    // one process while accepting the new process's first live token.
    if (scope === 'event_bus' && parsed && parsed.event_bus_epoch) {
        return scope + ':' + String(parsed.event_bus_epoch);
    }
    return scope;
}

function seedEphemeralRecoveryScope(ctx, sessionId) {
    if (!ctx) return;
    var streams = new Map();
    var records = executionRecordsBySession.get(String(sessionId || ''));
    if (records) records.forEach(function (record) {
        var runId = String(record.run_id || '');
        var streamSeq = Number(record.stream_seq || 0);
        if (runId && streamSeq > 0) streams.set(runId, Math.max(streams.get(runId) || 0, streamSeq));
    });
    ctx.recoveryStreamSeqByRunId = streams;
}

function shouldSkipRecoveredEphemeralEvent(event, ctx) {
    if (!event || !event.ephemeral || !ctx) return false;
    var executionSeq = Number(event.execution_runtime_seq || 0);
    if (executionSeq > 0 && executionSeq <= Number(ctx.lastRuntimeSeq || 0)) return true;
    // Older servers retain compression waits and sleep notices without a
    // runtime cursor. A newer recovered request in the same run proves these
    // previews are stale. Do this before they can change the process group.
    var type = String(event.type || '');
    if (type === 'runtime_resumed' || /^context_(trim|summary)_(progress|delta|reasoning_delta|reasoning_end)$/.test(type)
        || /^key_context_(progress|delta)$/.test(type)) {
        if (event.replayed_recent && type === 'runtime_resumed') return true;
        var streamSeq = Number(event.stream_seq || 0);
        var recoveredSeq = ctx.recoveryStreamSeqByRunId
            && ctx.recoveryStreamSeqByRunId.get(String(event.run_id || event.runId || ''));
        if (streamSeq > 0 && streamSeq < Number(recoveredSeq || 0)) return true;
    }
    return false;
}

function endRunForClient(sessionId, ctx, opts) {
    opts = opts || {};
    var sid = String(sessionId || '');
    if (!sid) return;
    var allowFollowupDrain = opts.drainFollowup !== false
        && getRunAbortReason(sid, ctx) !== 'user';
    // Runtime ownership is critical cleanup; rendering and other optional
    // observers below must never keep an ended reader occupying this session.
    var currentRun = getSessionRunState(sid);
    var expectedRunId = String(opts.runId || (ctx && ctx.runId) || '');
    var activeInfo = sessionStore.getActiveRunInfo(sid);
    var knownRunId = String((currentRun && currentRun.runId) || (activeInfo && (activeInfo.run_id || activeInfo.runId)) || '');
    if (expectedRunId && knownRunId && knownRunId !== expectedRunId) return;
    if (currentRun) clearSessionRunStateIfMatch(sid, expectedRunId);
    markSessionRunInactive(sid);
    resetStreamReconnectState(sid);
    if (ctx && opts.terminalEvent && typeof renderRunFailure === 'function') {
        renderRunFailure(ctx, opts.terminalEvent, sid);
    }
    var preserveInterruptedPartial = !!(
        ctx && ctx.preserveInterruptedPartial && opts.discardPartialStreams
    );
    removeTemporaryStatus(ctx);
    if (!preserveInterruptedPartial) removeAbortedToolDraftRows(ctx, {});
    if (opts.discardPartialStreams && !preserveInterruptedPartial) {
        discardLlmStreamChunks(ctx, {});
        discardProgressStreamChunks(ctx);
    } else {
        finalizeLlmStreamChunks(ctx);
        finalizeProgressStreamChunks(ctx);
    }
    if (ctx) delete ctx.preserveInterruptedPartial;
    if (opts.reconcileFinal !== false) {
        scheduleFinalVisibleAfterRunIfEnabled(sid, ctx, { delayMs: opts.finalDelayMs != null ? opts.finalDelayMs : 80 });
    }
    // Runtime V2 marks the run complete before rendering the persisted final.
    // sealProcessGroup clears currentProcessGroup, so appendMessage cannot be
    // relied on to collapse the trace afterwards (and duplicate finals skip it
    // altogether). Collapse while the terminal aggregate is still reachable.
    // 但中途 reconcile 误调 endRun 时绝不能折叠/seal，否则后续流式增量无处渲染而“卡死”。
    // 仅真终态（terminalSeen）或显式 collapseProcess:true 才允许折叠/seal。
    var isTrueTerminal = !!(ctx && ctx.terminalSeen === true) || opts.collapseProcess === true;
    var allowCollapse = isTrueTerminal && opts.collapseProcess !== false;
    if (allowCollapse) {
        var terminalAggregate = ctx && ctx.currentProcessGroup;
        if (terminalAggregate && terminalAggregate.isConnected) {
            var failed = opts.terminalEvent && opts.terminalEvent.type === 'run_failed';
            terminalAggregate.classList.toggle('is-collapsed', !failed);
            var terminalTop = terminalAggregate.querySelector('.process-aggregate-top');
            if (terminalTop) terminalTop.setAttribute('aria-expanded', failed ? 'true' : 'false');
            updateProcessBrief(terminalAggregate);
        }
        sealProcessGroup(ctx);
    }
    // The process viewport is resolved through the active run context. Finish
    // its pending row-height animation and bottom pin before clearing that
    // context, otherwise end-of-run status rows can be left below the visible
    // edge while only the outer chat viewport is snapped.
    if (liveAutoFollow && opts.scroll !== false) {
        finishStreamScrollIfFollow(ctx, sid);
    }
    syncSessionListIndicatorClasses();
    setSendButtonState();
    if (opts.syncFollowup !== false && typeof syncFollowupQueueFromServer === 'function') {
        // 终止边界必须先与服务端对账，再决定是否自动续发队首 pending。
        // 入队和普通同步本身都不具备发送权限。
        var followupSync = syncFollowupQueueFromServer(sid);
        if (allowFollowupDrain) {
            void Promise.resolve(followupSync).then(function () {
                scheduleFollowupQueueDrain(sid, opts.followupDelayMs || 0);
            }).catch(function (error) {
                // 未完成服务端对账时不能把“未知状态”当作发送许可。
                console.warn('follow-up reconciliation failed; auto-drain skipped', error);
            });
        }
    } else if (allowFollowupDrain) {
        scheduleFollowupQueueDrain(sid, opts.followupDelayMs || 0);
    }
}

var backgroundToolSyncInFlight = new Map();

async function syncBackgroundToolCompletion(sessionId) {
    var sid = String(sessionId || '');
    if (!sid || sid !== String(currentSessionId || '')) return;
    if (isStreamConsuming(sid)) return;
    if (backgroundToolSyncInFlight.has(sid)) {
        backgroundToolSyncInFlight.set(sid, 'rerun');
        return;
    }
    backgroundToolSyncInFlight.set(sid, 'running');
    try {
        while (sid === String(currentSessionId || '') && !isStreamConsuming(sid)) {
            backgroundToolSyncInFlight.set(sid, 'running');
            var savedRecovery = typeof executionRecoveryBySession !== 'undefined'
                ? executionRecoveryBySession.get(sid) : null;
            var afterRuntimeSeq = savedRecovery ? Number(savedRecovery.lastRuntimeSeq || 0) : 0;
            if (!afterRuntimeSeq) {
                if (typeof loadSessionMessages === 'function') {
                    await loadSessionMessages(sid, 'preserve', { preloadOlderIfShort: false });
                }
            } else {
                var streamUrl = '/sessions/' + encodeURIComponent(sid)
                    + '/stream?after_runtime_seq=' + encodeURIComponent(String(afterRuntimeSeq))
                    + (savedRecovery && savedRecovery.projectionVersion
                        ? '&projection_version=' + encodeURIComponent(String(savedRecovery.projectionVersion)) : '');
                var ac = new AbortController();
                var timer = setTimeout(function () { ac.abort(); }, 10000);
                try {
                    var response = await fetch(streamUrl, { cache: 'no-store', signal: ac.signal });
                    if (!response.ok || !response.body) break;
                    var reader = response.body.getReader();
                    var decoder = new TextDecoder();
                    var buffer = '';
                    var streamEl = getVisibleChatStream();
                    if (!streamEl) break;
                    var ctx = newDomContext(streamEl);
                    ctx.lastRuntimeSeq = afterRuntimeSeq;
                    var invalidated = false;
                    while (true) {
                        var chunk = await reader.read();
                        if (chunk.done) break;
                        if (sid !== String(currentSessionId || '') || isStreamConsuming(sid)) {
                            try { await reader.cancel(); } catch (_e) {}
                            break;
                        }
                        buffer += decoder.decode(chunk.value, { stream: true });
                        var lines = buffer.split('\n');
                        buffer = lines.pop() || '';
                        for (var li = 0; li < lines.length; li += 1) {
                            var line = lines[li].trim();
                            if (!line.startsWith('data:')) continue;
                            var raw = line.slice(5).trim();
                            if (!raw || raw === '[DONE]') continue;
                            var parsed = null;
                            try { parsed = JSON.parse(raw); } catch (_e) { continue; }
                            if (!parsed || typeof parsed !== 'object') continue;
                            if (parsed.type === 'history_invalidated') {
                                invalidated = true;
                                break;
                            }
                            var pos = Number(parsed.runtime_seq || parsed.execution_runtime_seq || 0);
                            if (pos > 0) {
                                ctx.lastRuntimeSeq = Math.max(Number(ctx.lastRuntimeSeq || 0), pos);
                                if (typeof executionRecoveryBySession !== 'undefined') {
                                    executionRecoveryBySession.set(sid, Object.assign(
                                        {}, executionRecoveryBySession.get(sid) || {},
                                        { lastRuntimeSeq: ctx.lastRuntimeSeq }
                                    ));
                                }
                            }
                            if (parsed.type === 'execution_update' && typeof renderExecutionRecord === 'function') {
                                var upd = Object.assign({}, parsed.update, { last_runtime_seq: parsed.runtime_seq });
                                if (!upd.run_id && parsed.run_id) upd.run_id = parsed.run_id;
                                renderExecutionRecord(ctx, updateExecutionRecord(sid, upd), sid, {
                                    snapshot: !!parsed.replayed_snapshot,
                                });
                            } else if (parsed.type === 'tool_call' && typeof renderExecutionEvent === 'function') {
                                renderExecutionEvent(ctx, parsed, sid);
                            }
                        }
                        if (invalidated) {
                            try { await reader.cancel(); } catch (_e) {}
                            if (typeof loadSessionMessages === 'function') {
                                await loadSessionMessages(sid, 'preserve', { preloadOlderIfShort: false });
                            }
                            break;
                        }
                    }
                } finally {
                    clearTimeout(timer);
                }
            }
            if (backgroundToolSyncInFlight.get(sid) !== 'rerun') break;
        }
    } catch (error) {
        if (!error || error.name !== 'AbortError') {
            console.warn('background tool completion sync failed:', error);
        }
    } finally {
        backgroundToolSyncInFlight.delete(sid);
    }
}

function applySessionTerminalNotifications(events) {
    (Array.isArray(events) ? events : []).forEach(function (event) {
        var sid = String(event && event.session_id || '');
        if (!sid) return;
        if (event.type === 'background_tool_completed') {
            if (sid !== String(currentSessionId || '') || isStreamConsuming(sid)) return;
            var savedRecords = typeof executionRecordsBySession !== 'undefined'
                ? executionRecordsBySession.get(sid) : null;
            var existing = savedRecords && event.execution_id
                ? savedRecords.get(String(event.execution_id)) : null;
            var targetSeq = Number(event.execution_runtime_seq || 0);
            if (existing && targetSeq > 0 && Number(existing.last_runtime_seq || 0) >= targetSeq
                && ['completed', 'failed', 'timed_out'].indexOf(existing.status) >= 0) {
                return;
            }
            void syncBackgroundToolCompletion(sid);
            return;
        }
        var rid = String(event && event.run_id || '');
        if (!rid || !['run_finished', 'run_failed', 'run_interrupted'].includes(event.type)) return;
        var run = getSessionRunState(sid);
        if (sessionStore.isTerminalRun(sid, rid) && (!run || run.runId !== rid)) return;
        var reduced = applySessionEvent(Object.assign({}, event, {ephemeral: true}), {
            sessionId: sid, source: 'session-changes',
        });
        if (reduced.staleTerminalIgnored) return;
        // Catching up an existing tab may replay background completions. They
        // need terminal protection, not one history/queue request per old run.
        if (!run && !getFollowupQueue(sid).length) {
            syncSessionListIndicatorClasses();
            setSendButtonState();
            return;
        }
        var ctx = run && run.ctx;
        if (ctx) {
            ctx.terminalSeen = true;
            ctx.streamCompletedSuccessfully = event.type === 'run_finished';
            if (event.cleanup_scope === 'none' || event.checkpoint_ok === false) {
                ctx.preserveInterruptedPartial = true;
            }
        }
        if (run) abortSessionRun(sid, getRunAbortReason(sid, ctx) === 'user' ? 'user' : 'reconcile-finished');
        endRunForClient(sid, ctx, {
            terminalEvent: event,
            runId: rid, drainFollowup: true, scroll: false,
            reconcileFinal: event.type === 'run_finished',
            discardPartialStreams: event.type !== 'run_finished',
        });
    });
}

async function fetchSessionEventStream(url, controller) {
    var timer = null;
    try {
        return await Promise.race([
            fetch(url, { cache: 'no-store', signal: controller.signal }),
            new Promise(function (_resolve, reject) {
                timer = setTimeout(function () {
                    var error = new Error('SSE connection timeout after ' + SSE_CONNECT_TIMEOUT_MS + 'ms');
                    error.name = 'SseConnectTimeout';
                    reject(error);
                    controller.abort();
                }, SSE_CONNECT_TIMEOUT_MS);
            }),
        ]);
    } finally {
        // Keep the run's own controller attached after the handshake: stop and
        // session switching must still be able to abort the live response body.
        if (timer !== null) clearTimeout(timer);
    }
}

async function readSseChunkWithIdleTimeout(reader, timeoutMs) {
    var timer = null;
    var activeTimeoutMs = timeoutMs;
    try {
        return await Promise.race([
            reader.read(),
            new Promise(function (_resolve, reject) {
                var armedAt = performance.now();
                var arm = function () {
                    timer = setTimeout(function () {
                        var elapsed = performance.now() - armedAt;
                        /* A heavily delayed timer means the browser/system was suspended.
                           Probe the old socket briefly after resume. A healthy stream will
                           deliver its <=15s keepalive; a half-open fetch must not retain the
                           local run slot for another full two minutes. */
                        if (elapsed > activeTimeoutMs + 15000) {
                            armedAt = performance.now();
                            activeTimeoutMs = Math.min(activeTimeoutMs, SSE_RESUME_PROBE_TIMEOUT_MS);
                            arm();
                            return;
                        }
                        var err = new Error('SSE idle timeout after ' + String(activeTimeoutMs) + 'ms');
                        err.name = 'SseIdleTimeout';
                        try { reader.cancel(err).catch(function () { /* ignore */ }); } catch (e) { /* ignore */ }
                        reject(err);
                    }, activeTimeoutMs);
                };
                arm();
            }),
        ]);
    } finally {
        if (timer) clearTimeout(timer);
    }
}

function handoffSessionStreamAfterHumanInteraction(sessionId, afterIndex) {
    var sid = String(sessionId || '');
    if (!sid || sid !== String(currentSessionId || '')) return;
    var run = typeof getSessionRunState === 'function' ? getSessionRunState(sid) : null;
    if (run && run.ctx && run.ctx.streamConsuming && run.controller) {
        markRunAbortReason(run, 'interaction-resolved-reattach');
        try { run.controller.abort(); } catch (e) { /* observer retry below owns recovery */ }
    }
    var delays = [0, 80, 240, 600, 1200];
    var tryAttach = function (attempt) {
        if (sid !== String(currentSessionId || '')) return;
        if (getSessionRunState(sid)) {
            if (attempt + 1 < delays.length) {
                setTimeout(function () { tryAttach(attempt + 1); }, delays[attempt + 1]);
            }
            return;
        }
        if (typeof attachSessionEventStream === 'function') {
            void attachSessionEventStream(sid, {
                skipInitialLoad: true,
                force: true,
                afterIndex: Math.max(0, Number(afterIndex) || 0),
            });
        }
    };
    tryAttach(0);
}

var streamHistoryRecoveryBySession = new Set();
var finalRecoveryBySession = new Map();

async function checkSessionStreamProgress(sessionId, ctx) {
    if (!ctx || !ctx.streamConsuming || sessionId !== currentSessionId || ctx.progressCheckPending) return;
    ctx.progressCheckPending = true;
    try {
        await reconcileRunStateFromServer({ silent: true });
        if (sessionId !== currentSessionId || !ctx.streamConsuming) return;
        var run = getSessionRunState(sessionId);
        if (!run || run.ctx !== ctx) {
            if (!isServerStreamActive(sessionId)) {
                await ensureFinalVisibleAfterRunIfEnabled(sessionId, ctx, {});
            }
            return;
        }
        // Keepalives prove transport activity, not delivery of durable events.
        // A quiet long-running tool is healthy unless the server has newer history.
        if (Date.now() - ctx.lastBusinessEventAt < 30000) return;
        var count = await getUiEventCount(sessionId, { preferCache: false });
        if (sessionId !== currentSessionId || getSessionRunState(sessionId) !== run) return;
        if (Number(count) > Number(ctx.streamEventIndex)) {
            console.info('stream recovery', {reason:'history-gap', sessionId:sessionId, runId:run.runId,
                clientIndex:ctx.streamEventIndex, serverCount:count, runtimeSeq:ctx.lastRuntimeSeq || 0});
            if (!ctx.lastRuntimeSeq) streamHistoryRecoveryBySession.add(sessionId);
            markRunAbortReason(run, 'stream-history-gap');
            run.controller.abort();
        }
    } catch (error) {
        console.warn('stream progress check failed:', error);
    } finally {
        ctx.progressCheckPending = false;
    }
}

async function consumeAgentSseResponse(response, runCtx, runSessionId, streamEventIdx) {
    if (!response || !response.body) throw new Error('stream response missing body');
    var ct0 = (response.headers && response.headers.get ? (response.headers.get('content-type') || '') : '').toLowerCase();
    if (!response.ok || ct0.indexOf('text/event-stream') < 0) {
        throw new Error('stream response failed: ' + (response.status || 'no status'));
    }
    if (runCtx) {
        runCtx.streamConsuming = true;
        runCtx.streamEventIndex = streamEventIdx;
        runCtx.lastBusinessEventAt = Date.now();
        // A reused context must verify each new stream instead of trusting the previous run.
        runCtx.modelBindingDirty = true;
        runCtx.modelBindingVerified = false;
        if (typeof limitBackgroundSessionStreams === 'function') limitBackgroundSessionStreams();
    }
    const progressTimer = setInterval(function () {
        void checkSessionStreamProgress(runSessionId, runCtx);
    }, 15000);
    try {
        return await consumeAgentSseResponseInner(response, runCtx, runSessionId, streamEventIdx);
    } finally {
        clearInterval(progressTimer);
        if (runCtx) runCtx.streamConsuming = false;
        var closingRun = getSessionRunState(runSessionId);
        var ownedReader = !!(runCtx && closingRun && closingRun.ctx === runCtx);
        // A local run represents this HTTP reader, not the server's execution.
        // EOF, cancellation and failed presentation hooks all release it. The
        // independent active-run snapshot continues to describe backend work.
        if (ownedReader) clearSessionRunState(runSessionId);
        if (ownedReader && runCtx.terminalSeen !== true
            && getRunAbortReason(runSessionId, runCtx) !== 'user') {
            console.info('stream recovery', {reason:'missing-terminal', sessionId:runSessionId, runtimeSeq:runCtx.lastRuntimeSeq || 0});
            if (!runCtx.lastRuntimeSeq) streamHistoryRecoveryBySession.add(runSessionId);
            setTimeout(function () {
                scheduleActiveSessionReconnect(runSessionId, { delayMs: 100, failure: true });
            }, 0);
        }
        if (typeof requestExtensionStateConvergence === 'function') {
            requestExtensionStateConvergence(runSessionId, 'stream-closed');
        }
        if (typeof noteModelBindingChanged === 'function') {
            noteModelBindingChanged(runSessionId, runCtx, 'closed');
        } else if (typeof refreshModelProfileSelectorInBackground === 'function' && runSessionId
            && runSessionId === currentSessionId) {
            /* 兜底：运行期间任何后台改绑（fallback 接管、压缩期模型调用等）都在
               流关闭后对齐一次，保证右下角选择器最终与实际绑定一致。 */
            refreshModelProfileSelectorInBackground(runSessionId, { silent: true, invalidate: true });
        }
    }
}

function requestExtensionStateConvergence(sessionId, phase) {
    var sid = String(sessionId || '').trim();
    if (!sid || typeof document === 'undefined' || typeof document.dispatchEvent !== 'function'
        || typeof CustomEvent === 'undefined') return;
    document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
        detail: { sessionId: sid, phase: String(phase || 'stream-sync') },
    }));
}

function consumeExtensionControlEvent(event, sessionId) {
    if (!event || event.control_event !== true || event.type !== 'extension_state_changed') {
        return false;
    }
    requestExtensionStateConvergence(sessionId, 'control-event');
    return true;
}

async function consumeAgentSseResponseInner(response, runCtx, runSessionId, streamEventIdx) {
    if (!response || !response.body) throw new Error('stream response missing body');
    var ct0 = (response.headers && response.headers.get ? (response.headers.get('content-type') || '') : '').toLowerCase();
    if (!response.ok || ct0.indexOf('text/event-stream') < 0) {
        throw new Error('stream response failed: ' + (response.status || 'no status'));
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    // All session streams share this deadline: independent budgets can still
    // accumulate into a long microtask chain when several chunks arrive at once.
    const streamBudget = consumeAgentSseResponseInner;
    if (!Number.isFinite(streamBudget.sliceStartedAt)) streamBudget.sliceStartedAt = Date.now();
    while (true) {
        const { done, value } = await readSseChunkWithIdleTimeout(reader, SSE_IDLE_TIMEOUT_MS);
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop();
        for (const line of lines) {
            // Catch-up can deliver many sessions' events in a single chunk.
            // Preserve their order while allowing input and navigation between
            // short slices, including branches that continue early below.
            if (Date.now() - streamBudget.sliceStartedAt >= 12) {
                if (typeof MyAgentUiTasks !== 'undefined' && MyAgentUiTasks.yieldToMain) await MyAgentUiTasks.yieldToMain();
                else await new Promise(function (resolve) { setTimeout(resolve, 0); });
                streamBudget.sliceStartedAt = Date.now();
            }
            if (line.startsWith(':')) continue;
            if (!line.startsWith('data: ')) continue;
            const data = line.slice(6);
            if (data === '[DONE]') {
                if (runCtx) runCtx.transportClosed = true;
                // Transport completion is not a run outcome.  If the terminal
                // event was lost, retain the local run and reconcile it from
                // the versioned Runtime V2 snapshot instead of guessing success.
                if (!runCtx || runCtx.terminalSeen !== true) {
                    if (typeof reconcileRunStateFromServer === 'function') {
                        void reconcileRunStateFromServer({ silent: true });
                    }
                    scheduleActiveSessionReconnect(runSessionId, { delayMs: 100, failure: true });
                }
                return streamEventIdx;
            }
            try {
                let parsed = JSON.parse(data);
                if (parsed && (parsed.type === 'sse_keepalive' || parsed.keepalive === true)) continue;
                var forwarded = parsed && parsed.ui_event ? Object.assign({}, parsed, parsed.ui_event) : parsed;
                if (forwarded && (forwarded._subagent_forward || (forwarded.agent_id
                    && (forwarded.ephemeral || forwarded.type === 'execution_update'
                        || (forwarded.session_id || forwarded.sessionId || runSessionId) !== runSessionId)))) {
                    if (typeof renderForwardedSubagentHumanInteractionEvent === 'function') {
                        renderForwardedSubagentHumanInteractionEvent(runCtx, forwarded, runSessionId);
                    }
                    if (typeof noteSubagentLifecycleFrame === 'function') noteSubagentLifecycleFrame(forwarded);
                    continue;
                }
                if (runCtx) runCtx.lastBusinessEventAt = Date.now();
                if (parsed && parsed.protocol === 'runtime_v2') {
                    const envelopeSessionId = parsed.session_id || parsed.sessionId || runSessionId;
                    if (!sessionStore.shouldAcceptSseEvent(envelopeSessionId, parsed.seq, 'runtime_v2')) continue;
                    if (parsed.skip_ui) {
                        applySkippedRuntimeV2EventMetadata(parsed, runCtx, envelopeSessionId);
                        continue;
                    }
                    const uiEvent = parsed.ui_event && typeof parsed.ui_event === 'object' ? parsed.ui_event : null;
                    if (!uiEvent) continue;
                    const runtimeSeq = parsed.runtime_seq || parsed.seq;
                    parsed = Object.assign({}, uiEvent, {
                        protocol: 'runtime_v2',
                        runtime_seq: runtimeSeq,
                        seq: parsed.seq,
                        session_id: uiEvent.session_id || envelopeSessionId,
                    });
                }
                const eventSessionId = parsed.session_id || parsed.sessionId || runSessionId;
                // Route child events before parent lifecycle reduction/cursor
                // accounting, including forwarded child terminal events.
                if (parsed._subagent_forward || (parsed.agent_id && (parsed.ephemeral
                    || parsed.type === 'execution_update' || eventSessionId !== runSessionId))) {
                    if (typeof renderForwardedSubagentHumanInteractionEvent === 'function') {
                        renderForwardedSubagentHumanInteractionEvent(runCtx, parsed, runSessionId);
                    }
                    if (typeof noteSubagentLifecycleFrame === 'function') noteSubagentLifecycleFrame(parsed);
                    continue;
                }
                // Observer-only control messages refresh extension snapshots;
                // they are not chat history and must not enter seq/cursor handling.
                if (consumeExtensionControlEvent(parsed, eventSessionId)) continue;
                if (eventSessionId === runSessionId && shouldSkipRecoveredEphemeralEvent(parsed, runCtx)) continue;
                if (shouldApplySseSeqFilter(parsed)
                    && !sessionStore.shouldAcceptSseEvent(eventSessionId, parsed.seq, sseSequenceScope(parsed))) continue;
                if (eventSessionId === runSessionId && !parsed.agent_id
                    && (parsed.type === 'run_started' || parsed.type === 'run_attached'
                        || parsed.type === 'llm_reasoning_delta' || parsed.type === 'llm_response_delta'
                        || parsed.type === 'context_summary_reasoning_delta'
                        || parsed.type === 'tool_call_delta' || parsed.type === 'tool_command_delta'
                        || parsed.type === 'tool_pending' || parsed.type === 'tool_execution_state')
                    && typeof syncRenderContextRunScope === 'function') {
                    syncRenderContextRunScope(runCtx, parsed);
                }
                if (parsed.type === 'history_invalidated') {
                    console.info('stream recovery', {reason:'projection-invalidated', sessionId:runSessionId, revision:parsed.projection_revision});
                    streamHistoryRecoveryBySession.add(runSessionId);
                    throw new Error('history projection invalidated');
                }
                var runtimePosition = Number(parsed.runtime_seq || parsed.execution_runtime_seq || 0);
                if (runCtx && eventSessionId === runSessionId && runtimePosition > 0) {
                    runCtx.lastRuntimeSeq = Math.max(Number(runCtx.lastRuntimeSeq || 0), runtimePosition);
                    if (typeof executionRecoveryBySession !== 'undefined') executionRecoveryBySession.set(String(runSessionId), Object.assign({}, executionRecoveryBySession.get(String(runSessionId)) || {}, {lastRuntimeSeq:runCtx.lastRuntimeSeq}));
                }
                if (parsed.type === 'execution_update') {
                    var executionUpdate = Object.assign({}, parsed.update, {last_runtime_seq:parsed.runtime_seq});
                    if (!executionUpdate.run_id && parsed.run_id) executionUpdate.run_id = parsed.run_id;
                    renderExecutionRecord(runCtx, updateExecutionRecord(runSessionId, executionUpdate), runSessionId, {
                        backgroundText: !parsed.replayed_snapshot && Object.prototype.hasOwnProperty.call(executionUpdate, 'output_delta'),
                        smoothText: !parsed.replayed_snapshot && ['text_delta', 'name_delta', 'arguments_delta'].some(function (key) {
                            return Object.prototype.hasOwnProperty.call(executionUpdate, key);
                        }),
                        snapshot: !!parsed.replayed_snapshot,
                    });
                    continue;
                }
                if (parsed.type === 'user_steer' && parsed.steer) {
                    var steerOpId = String(parsed.client_id || parsed.steer_id || '');
                    var optimisticSteerRow = steerOpId ? findSteerProcessRow(runCtx, steerOpId) : null;
                    var reservedSteerIndex = !!(optimisticSteerRow && optimisticSteerRow.dataset.steerEventReserved === '1');
                    var steerEventIndex = reservedSteerIndex && Number.isFinite(Number(runCtx && runCtx.lastUserEventIndex))
                        ? Number(runCtx.lastUserEventIndex)
                        : (parsed.ephemeral && Number.isFinite(Number(parsed.seq)) ? Number(parsed.seq) : streamEventIdx);
                    try {
                        applyMessageEvent(eventSessionId, parsed, steerEventIndex, 'sse');
                    } catch (eStoreSteer) {
                        console.error('store user steer event failed:', eStoreSteer);
                    }
                    removeConsumedFollowupSteer(eventSessionId, parsed);
                    // 通过 operation-id（steer_id/client_id）提交已存在的乐观 pending 行，
                    // 而非再 appendLog 一条新行，避免 append 追问出现「一条灰色 pending + 一条 committed」。
                    // Optimistic append rows are keyed by client_id before the
                    // server steer id exists, so live commit must use the same
                    // priority to update that row instead of creating a second.
                    prepareSteerProcessBoundary(runCtx, parsed.steer_mode || 'interrupt', steerOpId);
                    markSteerEventPosition(runCtx, steerEventIndex, parsed.runtime_seq || parsed.runtimeSeq);
                    if (steerOpId && typeof appendSteerProcessMessage === 'function') {
                        var committedSteerRow = appendSteerProcessMessage(
                            eventSessionId, runCtx, parsed.content || '', steerOpId,
                            String(parsed.steer_mode || 'interrupt'), false,
                            parsed.attachments || []
                        );
                        if (committedSteerRow) {
                            if (parsed.client_id) committedSteerRow.dataset.steerClientId = String(parsed.client_id);
                            if (parsed.steer_id) committedSteerRow.dataset.steerId = String(parsed.steer_id);
                            committedSteerRow.removeAttribute('data-steer-event-reserved');
                        }
                    } else {
                        appendLog(runCtx, parsed.content || '', 'user-steer', runSessionId);
                    }
                    if (!reservedSteerIndex) streamEventIdx += 1;
                    continue;
                }
                if (parsed.type === 'user') {
                    var consumedFollowup = removeConsumedFollowupSteer(eventSessionId, parsed);
                    if (consumedFollowup || parsed.queued_followup) initRunFinalTracking(runCtx);
                }
                const reduced = applySessionEvent(parsed, {
                    sessionId: eventSessionId,
                    eventIndex: parsed.ephemeral && Number.isFinite(Number(parsed.seq)) ? Number(parsed.seq) : streamEventIdx,
                    source: 'sse',
                });
                if (reduced.staleTerminalIgnored || reduced.staleLifecycleIgnored) {
                    if (!parsed.ephemeral) streamEventIdx += 1;
                    continue;
                }
                if (runCtx && runCtx.firstProcessTiming && eventSessionId === runSessionId
                    && parsed.type === 'status' && parsed.content === 'New Agent Loop Start'
                    && !parsed.replayed_snapshot && !parsed.agent_id
                    && (!parsed.run_id || parsed.run_id === runCtx.runId)) {
                    observeFirstProcessFrame(runCtx, runSessionId);
                }
                if (reduced.runStateChanged) {
                    if (parsed.type === 'run_finished' || parsed.type === 'run_interrupted' || parsed.type === 'run_failed') {
                        if (runCtx) {
                            runCtx.terminalSeen = true;
                            runCtx.streamCompletedSuccessfully = parsed.type === 'run_finished';
                        }
                        if (
                            runCtx
                            && (parsed.cleanup_scope === 'none' || parsed.checkpoint_ok === false)
                        ) {
                            runCtx.preserveInterruptedPartial = true;
                        }
                        endRunForClient(eventSessionId, runCtx, {
                            terminalEvent: parsed,
                            finalDelayMs: 80,
                            followupDelayMs: 0,
                            runId: parsed.run_id || parsed.runId || (runCtx && runCtx.runId),
                            reconcileFinal: parsed.type === 'run_finished',
                            discardPartialStreams: parsed.type !== 'run_finished',
                            drainFollowup: true,
                        });
                        if (!parsed.ephemeral) streamEventIdx += 1;
                        continue;
                    }
                    syncSessionListIndicatorClasses();
                    continue;
                }
                if (reduced.finalStateChanged) {
                    syncSessionListIndicatorClasses();
                    setSendButtonState();
                }
                if (reduced.contextStateChanged && eventSessionId === currentSessionId) {
                    if (parsed.type === 'context_tokens') {
                        applyContextTokenLabelForCurrentSession();
                        if (!parsed.ephemeral) streamEventIdx += 1;
                        continue;
                    }
                }
                if (!parsed.agent_id && typeof renderExecutionEvent === 'function' && renderExecutionEvent(runCtx, parsed, runSessionId)) {
                    if (!parsed.ephemeral) streamEventIdx += 1;
                    continue;
                }
                if (parsed.ephemeral) {
                    /* 任何携带 agent_id 的 ephemeral 都属于子 agent；不能 fall-through
                       到父 ctx 的 appendLlmStreamDelta，否则会污染主对话区。
                       只把"该子代理在活动"作为成员帧喂给目录对象层（学 dsh：不建专属事件流）。 */
                    if (parsed.agent_id) {
                        if (parsed.type === 'subagent_created' || parsed.type === 'subagent_start'
                            || parsed.type === 'subagent_finish') {
                            if (typeof noteSubagentLifecycleFrame === 'function') noteSubagentLifecycleFrame(parsed);
                            continue;
                        }
                        if (typeof noteSubagentActivity === 'function') noteSubagentActivity(parsed.agent_id, true);
                        continue;
                    }
                    if (parsed.type === 'llm_stream_aborted') {
                        removeTemporaryStatus(runCtx);
                        var preserveInterruptedPartial = parsed.cleanup_scope === 'none'
                            || parsed.checkpoint_ok === false;
                        if (runCtx) runCtx.preserveInterruptedPartial = preserveInterruptedPartial;
                        if (parsed.preserve_execution_records) {
                            var savedRecords = executionRecordsBySession.get(String(runSessionId));
                            var movedToolCalls = Object.create(null);
                            (parsed.preserve_tool_call_ids || []).forEach(function (toolCallId) {
                                movedToolCalls[String(toolCallId)] = true;
                            });
                            if (savedRecords) savedRecords.forEach(function (record) {
                                if (record.run_id === parsed.run_id && ['completed','failed','timed_out','interrupted','unknown'].indexOf(record.status) < 0) {
                                    if (movedToolCalls[String(record.tool_call_id || '')] || record.status === 'background') {
                                        var jobId = (parsed.background_job_ids || {})[record.tool_call_id];
                                        if (jobId) {
                                            record.status = 'completed';
                                            record.background_job_id = jobId;
                                            renderExecutionRecord(runCtx, record, runSessionId);
                                            return;
                                        }
                                        // The tool left this run but keeps
                                        // executing; do not label it as stopped.
                                        record.status = 'background';
                                        record.background_execution = true;
                                        renderExecutionRecord(runCtx, record, runSessionId);
                                        return;
                                    }
                                    if (['output_length','truncated_after_closed_tool_call','transport_after_closed_tool_call'].indexOf(parsed.reason) >= 0 && record.status !== 'generating') return;
                                    record.status = 'interrupted';
                                    renderExecutionRecord(runCtx, record, runSessionId);
                                }
                            });
                        }
                        discardLlmStreamChunks(runCtx, parsed);
                        if (!preserveInterruptedPartial) {
                            removeAbortedToolDraftRows(runCtx, parsed);
                            discardProgressStreamChunks(runCtx);
                        } else {
                            finalizeProgressStreamChunks(runCtx);
                        }
                        continue;
                    }
                    if (parsed.type === 'tool_approval_required') {
                        if (typeof removeTemporaryStatus === 'function') removeTemporaryStatus(runCtx);
                        finalizeLlmStreamChunks(runCtx);
                        var aidApr = parsed.approval_id != null ? String(parsed.approval_id) : '';
                        var ttlApr = parsed.title != null ? String(parsed.title) : '需要确认';
                        var msgApr = parsed.message != null ? String(parsed.message) : '';
                        var subApr = parsed.subtitle != null ? String(parsed.subtitle) : '';
                        var allowApr = false;
                        try {
                            allowApr = await openUiModal({
                                title: ttlApr,
                                subtitle: subApr,
                                message: msgApr,
                                danger: true,
                                confirmText: '允许执行',
                                cancelText: '拒绝',
                            });
                        } catch (eApr) {
                            allowApr = false;
                        }
                        try {
                            await fetch('/sessions/' + encodeURIComponent(runSessionId) + '/approvals/' + encodeURIComponent(aidApr) + '/resolve', {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({ decision: allowApr ? 'allow_once' : 'deny' }),
                            });
                        } catch (errApr) {
                            console.error('approval resolve POST failed:', errApr);
                        }
                        continue;
                    }
                    if (parsed.type === 'tool_pending') {
                        appendToolPendingRow(runCtx, parsed, runSessionId);
                        continue;
                    }
                    if (parsed.type === 'tool_call_delta') {
                        appendToolCallDelta(runCtx, parsed, runSessionId);
                        continue;
                    }
                    if (parsed.type === 'tool_command_delta') {
                        appendToolCommandDelta(runCtx, parsed, runSessionId);
                        continue;
                    }
                    if (parsed.type === 'llm_reasoning_delta' || parsed.type === 'llm_response_delta') appendLlmStreamDelta(runCtx, parsed, runSessionId);
                    else if (parsed.type === 'context_summary_reasoning_delta') appendCompressionReasoningDelta(runCtx, parsed, runSessionId);
                    else if (parsed.type === 'context_summary_reasoning_end') finishCompressionReasoning(runCtx);
                    else if (parsed.type === 'context_summary_delta') {
                        finishCompressionReasoning(runCtx, false);
                        appendProgressStreamDelta(runCtx, parsed.delta, 'context-summary', runSessionId, {snapshot: !!parsed.replayed_snapshot});
                    }
                    else if (parsed.type === 'context_summary_progress') {
                        appendProgressLog(runCtx, parsed.content, 'context-summary', runSessionId);
                    }
                    else if (parsed.type === 'key_context_delta') appendKeyContextStreamDelta(runCtx, parsed.delta, runSessionId, {snapshot: !!parsed.replayed_snapshot});
                    else if (parsed.type === 'context_tokens' && eventSessionId === currentSessionId) applyContextTokenLabelForCurrentSession();
                    else if (parsed.type === 'cache_stats' && eventSessionId === currentSessionId) applyCacheStatsFromEvent(runCtx, parsed, runSessionId);
                    else if (parsed.type === 'runtime_resumed') {
                        removeTemporaryStatus(runCtx);
                        var resumeSeconds = Math.max(0, Number(parsed.suspended_seconds || 0));
                        appendLog(
                            runCtx,
                            parsed.content || (
                                parsed.cause === 'system_sleep'
                                    ? ('检测到系统睡眠约 ' + Math.round(resumeSeconds) + ' 秒，任务已恢复')
                                    : ('检测到 Agent 进程暂停约 ' + Math.round(resumeSeconds) + ' 秒，任务已恢复')
                            ),
                            'status',
                            runSessionId
                        );
                    }
                    else if (parsed.type === 'model_profile_bound') {
                        /* fallback 接管把会话绑定改写为实际服务的模型后推来的轻量事件
                           （ephemeral，不进持久历史）：静默重取绑定，让右下角模型
                           选择器跟随，不再依赖用户点开菜单才刷新。 */
                        var boundSessionId = String(parsed.session_id || runSessionId || '');
                        if (typeof noteModelBindingChanged === 'function') {
                            noteModelBindingChanged(boundSessionId, runCtx, 'bound');
                        } else if (typeof refreshModelProfileSelectorInBackground === 'function' && boundSessionId
                            && boundSessionId === currentSessionId) {
                            refreshModelProfileSelectorInBackground(boundSessionId, { silent: true, invalidate: true });
                        }
                    }
                    else if (parsed.type === 'status') {
                        var statusContent = String(parsed.content || '');
                        if (parsed.model_switch) {
                            appendModelSwitchStatus(runCtx, parsed, runSessionId);
                            if (typeof noteModelBindingChanged === 'function') {
                                noteModelBindingChanged(runSessionId, runCtx, 'pending');
                            }
                            continue;
                        }
                        var isTemporaryStatus = statusContent.indexOf('正在思考中...') >= 0;
                        isTemporaryStatus = isTemporaryStatus || !!parsed.ephemeral || statusContent.indexOf('正在重连') >= 0;
                        if (isTemporaryStatus) upsertTemporaryStatus(runCtx, statusContent, runSessionId);
                        else appendLog(runCtx, statusContent, 'status', runSessionId);
                    }
                    continue;
                }
                if (parsed.agent_id) {
                    /* 非 ephemeral 子 agent 事件：绝不能落到 renderEvent(runCtx,...)；
                       生命周期事件喂给目录对象层作为成员帧。这类事件仍占据
                       UI 历史索引，否则长时间运行的工具会被误判为漏事件。 */
                    if (typeof noteSubagentLifecycleFrame === 'function') noteSubagentLifecycleFrame(parsed);
                    streamEventIdx += 1;
                    continue;
                }
                finalizeLlmStreamChunks(runCtx);
                if (parsed.type === 'tool_call') {
                    upsertToolCallResult(runCtx, parsed, runSessionId);
                    streamEventIdx += 1;
                    continue;
                }
                if (parsed.type === 'final') {
                    var finalStream = runCtx && runCtx.stream && runCtx.stream.isConnected ? runCtx.stream : getVisibleChatStream();
                    var finalLastUserIdx = latestVisibleUserEventIndex(finalStream);
                    if (hasDuplicateVisibleFinal(finalStream, finalLastUserIdx, parsed.content)) {
                        if (typeof removeTemporaryStatus === 'function') removeTemporaryStatus(runCtx);
                        if (eventSessionId === runSessionId) markRunFinalSeen(runCtx);
                        streamEventIdx += 1;
                        continue;
                    }
                }
                renderMessageRecord(runCtx, reduced.messageRecord || {
                    index: streamEventIdx,
                    event: parsed,
                    source: 'sse',
                }, runSessionId);
                if (parsed.type === 'final' && eventSessionId === runSessionId) markRunFinalSeen(runCtx);
                streamEventIdx += 1;
            } catch (e) {
                // The sequence filter may already have advanced. Replay durable
                // history on reconnect instead of silently losing the failed row.
                streamHistoryRecoveryBySession.add(runSessionId);
                throw e;
            } finally {
                if (runCtx) runCtx.streamEventIndex = streamEventIdx;
            }
        }
    }
    scheduleFinalVisibleAfterRunIfEnabled(runSessionId, runCtx, { delayMs: 120 });
    return streamEventIdx;
}

function latestVisibleUserEventIndex(stream) {
    var maxIdx = -1;
    if (!stream || !stream.querySelectorAll) return maxIdx;
    stream.querySelectorAll('.msg-wrap--user[data-event-index]').forEach(function (wrap) {
        var n = Number(wrap.getAttribute('data-event-index'));
        if (Number.isFinite(n)) maxIdx = Math.max(maxIdx, Math.floor(n));
    });
    return maxIdx;
}

function latestVisibleUserWrap(stream) {
    if (!stream || !stream.querySelectorAll) return null;
    var best = null;
    var bestIdx = -1;
    stream.querySelectorAll('.msg-wrap--user[data-event-index]').forEach(function (wrap) {
        var n = Number(wrap.getAttribute('data-event-index'));
        if (Number.isFinite(n) && Math.floor(n) >= bestIdx) {
            bestIdx = Math.floor(n);
            best = wrap;
        }
    });
    if (best) return best;
    var users = stream.querySelectorAll('.msg-wrap--user');
    return users.length ? users[users.length - 1] : null;
}

function seedTurnAnchorFromStream(ctx, stream) {
    if (!ctx) return;
    var wrap = latestVisibleUserWrap(stream || ctx.stream);
    if (!wrap) return;
    var idx = Number(wrap.getAttribute('data-event-index'));
    if (Number.isFinite(idx) && idx >= 0) {
        ctx.lastUserEventIndex = Math.floor(idx);
        ctx.turnRootUserEventIndex = Math.floor(idx);
    }
    var seq = Number(wrap.getAttribute('data-runtime-seq'));
    if (Number.isFinite(seq) && seq > 0) {
        ctx.lastUserRuntimeSeq = Math.floor(seq);
        ctx.turnRootUserRuntimeSeq = Math.floor(seq);
    }
}

function hasVisibleFinalAfterUser(stream, userEventIndex) {
    if (!stream || !stream.querySelectorAll) return false;
    var found = false;
    stream.querySelectorAll('.msg-wrap--assistant[data-event-index]').forEach(function (wrap) {
        if (found) return;
        var n = Number(wrap.getAttribute('data-event-index'));
        if (Number.isFinite(n) && Math.floor(n) > userEventIndex) found = true;
    });
    return found;
}

function hasDuplicateVisibleFinal(stream, userEventIndex, content) {
    if (!stream || !stream.querySelectorAll) return false;
    var expected = String(content || '').replace(/\s+/g, ' ').trim();
    if (!expected) return false;
    var found = false;
    stream.querySelectorAll('.msg-wrap--assistant[data-event-index]').forEach(function (wrap) {
        if (found) return;
        var n = Number(wrap.getAttribute('data-event-index'));
        if (!Number.isFinite(n) || Math.floor(n) <= userEventIndex) return;
        var raw = messageRawMarkdown.get(wrap);
        var actual = String(raw != null ? raw : (wrap.textContent || '')).replace(/\s+/g, ' ').trim();
        if (actual === expected) found = true;
    });
    return found;
}

function findStoredFinalAfterUser(sessionId, userEventIndex) {
    var events = [];
    try { events = selectMessageEvents(sessionId) || []; } catch (e) { events = []; }
    for (var i = events.length - 1; i >= 0; i -= 1) {
        var rec = events[i];
        if (!rec || rec.type !== 'final') continue;
        if (Number.isFinite(Number(rec.index)) && Number(rec.index) > userEventIndex) return rec;
    }
    return null;
}

function renderFinalRecordIfMissing(sessionId, ctx, stream, finalRecord, userEventIndex) {
    if (!finalRecord || !finalRecord.event || finalRecord.type !== 'final') return false;
    var content = finalRecord.event.content || '';
    if (hasVisibleFinalAfterUser(stream, userEventIndex)) return true;
    if (hasDuplicateVisibleFinal(stream, userEventIndex, content)) return true;
    var renderCtx = ctx || newDomContext(stream);
    renderCtx.stream = stream;
    seedTurnAnchorFromStream(renderCtx, stream);
    renderCtx.lastUserEventIndex = Math.max(renderCtx.lastUserEventIndex || -1, userEventIndex);
    renderMessageRecord(renderCtx, finalRecord, sessionId);
    return hasVisibleFinalAfterUser(stream, userEventIndex);
}

async function ensureFinalVisibleAfterRunIfEnabled(sessionId, ctx, opts) {
    if (!isMyAgentFeatureEnabled('finalReconcile', true)) return false;
    return ensureFinalVisibleAfterRun(sessionId, ctx, opts);
}

function markRunFinalSeen(ctx) {
    if (ctx) ctx.seenFinal = true;
}

function initRunFinalTracking(ctx) {
    if (!ctx) return;
    ctx.seenFinal = false;
    ctx.terminalSeen = false;
    ctx.transportClosed = false;
}

function scheduleFinalVisibleAfterRunIfEnabled(sessionId, ctx, opts) {
    if (!isMyAgentFeatureEnabled('finalReconcile', true)) return;
    if (ctx && ctx.seenFinal === true) return;
    setTimeout(function () {
        if (ctx && ctx.seenFinal === true) return;
        ensureFinalVisibleAfterRun(sessionId, ctx, opts).catch(function (e) {
            console.error('final reconcile failed:', e);
        });
    }, 0);
}

async function ensureFinalVisibleAfterRun(sessionId, ctx, opts) {
    opts = opts || {};
    var sid = String(sessionId || '');
    if (!sid || sid !== currentSessionId) return false;
    var stream = (ctx && ctx.stream && ctx.stream.isConnected) ? ctx.stream : getVisibleChatStream();
    if (!stream) return false;
    var lastUserIdx = latestVisibleUserEventIndex(stream);
    if (hasVisibleFinalAfterUser(stream, lastUserIdx)) return true;
    var storedFinal = findStoredFinalAfterUser(sid, lastUserIdx);
    if (storedFinal) {
        if (renderFinalRecordIfMissing(sid, ctx, stream, storedFinal, lastUserIdx)) return true;
    }
    var epoch = messageLoadEpoch;
    var ownerStream = stream;
    var runId = String(ctx && ctx.runId || '');
    var key = sid + ':' + lastUserIdx + ':' + runId + ':' + epoch;
    if (finalRecoveryBySession.has(key)) return finalRecoveryBySession.get(key);
    function stillOwnsView() {
        if (sid !== currentSessionId || epoch !== messageLoadEpoch
            || getVisibleChatStream() !== ownerStream
            || latestVisibleUserEventIndex(ownerStream) !== lastUserIdx) return false;
        var run = getSessionRunState(sid);
        return !run || run.ctx === ctx || (runId && String(run.runId || '') === runId);
    }
    var recovery = (async function () {
        var delays = [Math.max(0, Number(opts.delayMs) || 0), 300, 1000];
        for (var attempt = 0; attempt < delays.length; attempt += 1) {
            if (delays[attempt]) await sleepMs(delays[attempt]);
            if (!stillOwnsView()) return false;
            if (hasVisibleFinalAfterUser(ownerStream, lastUserIdx)) return true;
            var page;
            var recoveryController = new AbortController();
            var recoveryTimer = setTimeout(function () { recoveryController.abort(); }, 5000);
            try {
                var response = await fetchWithTimeout('/sessions/' + encodeURIComponent(sid)
                    + '/messages?turns=1&event_budget=128', { cache: 'no-store', signal: recoveryController.signal }, 5000);
                if (!response.ok) throw new Error('final history fetch failed: ' + response.status);
                page = await response.json();
            } catch (error) {
                if (attempt === delays.length - 1) throw error;
                continue;
            } finally {
                // Include body consumption, not only receipt of HTTP headers.
                clearTimeout(recoveryTimer);
            }
            if (!stillOwnsView()) return false;
            var events = Array.isArray(page) ? page : (page && page.events || []);
            var start = Array.isArray(page) ? 0 : Number(page.range_start) || 0;
            if (!Array.isArray(events)) return false;
            // A bounded tail can omit the newer user row itself. Its requested
            // turn boundary still tells us that the reply belongs to a new turn.
            if (page && Number(page.requested_range_start) > lastUserIdx) return false;
            // A new turn may have started in another tab while this fetch waited.
            if (events.some(function (event, index) {
                return event.type === 'user' && start + index > lastUserIdx;
            })) return false;
            for (var index = events.length - 1; index >= 0; index -= 1) {
                var event = events[index];
                if (event.type !== 'final' || start + index <= lastUserIdx || event.agent_id) continue;
                if (runId && event.run_id && String(event.run_id) !== runId) continue;
                var record = applyMessageEvent(sid, event, start + index, 'recovery');
                var rendered = renderFinalRecordIfMissing(sid, ctx, ownerStream, record, lastUserIdx);
                if (rendered) markRunFinalSeen(ctx);
                return rendered;
            }
        }
        return false;
    })();
    finalRecoveryBySession.set(key, recovery);
    try { return await recovery; }
    finally { finalRecoveryBySession.delete(key); }
}

var serverRecoveryObservationBySession = Object.create(null);
var serverRecoveryRequestedAtBySession = Object.create(null);

function requestServerOwnedReactRecovery(sessionId) {
    if (typeof runtimeLifecycleIsBlocked === 'function' && runtimeLifecycleIsBlocked()) return;
    var sid = String(sessionId || '');
    if (!sid) return;
    var now = Date.now();
    if (now - Number(serverRecoveryRequestedAtBySession[sid] || 0) < 5000) return;
    serverRecoveryRequestedAtBySession[sid] = now;
    void fetch('/sessions/recover?session_id=' + encodeURIComponent(sid), {
        method: 'POST',
    }).catch(function (error) {
        delete serverRecoveryRequestedAtBySession[sid];
        console.warn('恢复当前会话失败:', error);
    });
}

function observeServerOwnedReactRecovery(sessionId) {
    var sid = String(sessionId || '');
    if (!sid || serverRecoveryObservationBySession[sid]) return;
    serverRecoveryObservationBySession[sid] = (async function () {
        // The legacy heartbeat-grace fallback can start recovery well after
        // the first few seconds. Keep the observer alive long enough to
        // attach when the server's deferred pass begins, without owning work.
        var delays = [0, 120, 350, 800, 1600, 3000, 5000, 8000, 12000, 16000, 20000, 24000, 30000];
        for (var i = 0; i < delays.length; i += 1) {
            if (delays[i]) await sleepMs(delays[i]);
            if (sid !== String(currentSessionId || '')) return;
            if (i >= 5 && i % 2 === 1) requestServerOwnedReactRecovery(sid);
            if (typeof reconcileRunStateFromServer === 'function') {
                await reconcileRunStateFromServer({ silent: true });
            }
            if (sid !== String(currentSessionId || '')) return;
            if (isServerStreamActive(sid) || isSessionRunning(sid)) {
                if (typeof maybeStartStreamPollForSession === 'function') {
                    maybeStartStreamPollForSession(sid, { skipInitialLoad: true });
                }
                return;
            }
        }
    })().catch(function (error) {
        console.warn('观察后端恢复流失败:', error);
    }).finally(function () {
        delete serverRecoveryObservationBySession[sid];
    });
}

function maybeAutoResumeInterruptedReact(sessionId, sessionDetail) {
    if (typeof runtimeLifecycleIsBlocked === 'function' && runtimeLifecycleIsBlocked()) return;
    var sid = String(sessionId || '');
    var detail = sessionDetail || {};
    if (!sid || sid !== currentSessionId) return;
    if (typeof navigator !== 'undefined' && navigator.onLine === false) return;
    var pendingHuman = detail.pending_human_interactions || {};
    if (Number(pendingHuman.total || 0) > 0) return;
    if (typeof pendingHumanInteractionRecords === 'function'
        && pendingHumanInteractionRecords(sid).length > 0) return;
    if (!detail.react_auto_resume || !detail.react_can_continue || detail.run_active || detail.stream_active) return;
    if (isSessionRunning(sid)) return;
    // Recovery execution is server-owned. The browser only waits for the
    // startup/background worker to publish an active run and then attaches an
    // observer stream; it must never start a competing /continue producer.
    requestServerOwnedReactRecovery(sid);
    observeServerOwnedReactRecovery(sid);
}

window.addEventListener('online', function () {
    var sid = String(currentSessionId || '');
    if (!sid) return;
    scheduleActiveSessionReconnect(sid, { delayMs: 100, reset: true });
    setTimeout(function () { void refreshSingleSessionRow(sid); }, 250);
});

function nowPipelineMs() {
    return (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
}

// Live sends only. The second frame is an upper bound for the first
// rendering opportunity after the synchronous SSE handler inserts the group.
function observeFirstProcessFrame(ctx, sid) {
    const timing = ctx.firstProcessTiming;
    ctx.firstProcessTiming = null;
    const received = nowPipelineMs();
    reportClientPipelineStep(timing, 'send_to_status', timing.startedAt, { unix_ms: Date.now() });
    reportClientPipelineStep(timing, 'fetch_to_status', timing.fetchStartedAt);
    function active() {
        return !document.hidden && currentSessionId === sid && ctx.runId === timing.runId;
    }
    function unavailable() {
        flushClientPipelineTiming(timing, 'status_only');
    }
    if (!active() || typeof requestAnimationFrame !== 'function') {
        unavailable();
        return;
    }
    function onVisibilityChange() {
        if (document.hidden) unavailable();
    }
    document.addEventListener('visibilitychange', onVisibilityChange, { once: true });
    requestAnimationFrame(function () {
        const group = ctx.currentProcessGroup;
        requestAnimationFrame(function () {
            document.removeEventListener('visibilitychange', onVisibilityChange);
            if (timing._timingFlushed) return;
            if (!active() || !group || !group.isConnected || !group.getClientRects().length) {
                unavailable();
                return;
            }
            reportClientPipelineStep(timing, 'status_to_frame', received);
            reportClientPipelineStep(timing, 'send_to_frame', timing.startedAt, { unix_ms: Date.now() });
            flushClientPipelineTiming(timing, 'first_frame');
        });
    });
}

function isClientPipelineTerminalStep(label, step) {
    var s = String(step || '');
    var l = String(label || '');
    if (l.indexOf('client_send_pipeline') >= 0) {
        return s === 'release_send_lock';
    }
    if (l.indexOf('client_followup') >= 0) {
        return s === 'followup_restart_takeover'
            || s === 'followup_accepted_by_running_agent'
            || s === 'followup_steer_error'
            || s === 'followup_fallback_to_chat';
    }
    return /(?:final|finish|done|error|failed|cancel|release)$/i.test(s);
}

function flushClientPipelineTiming(ctx, finalStep) {
    if (!ctx || ctx._timingFlushed) return;
    var steps = ctx._timingSteps || {};
    var names = Object.keys(steps);
    if (!names.length) return;
    var now = nowPipelineMs();
    var label = String(ctx.label || 'client_pipeline_step_timing').replace(/_step_timing$/, '_timing');
    var payload = {
        label: label,
        session_id: ctx.sessionId || '',
        run_id: ctx.runId || '',
        mode: ctx.mode || '',
        total_ms: Math.max(0, Math.round(now - Number(ctx.startedAt || now))),
        final_step: finalStep || '',
        steps: steps
    };
    ctx._timingFlushed = true;
    try {
        var stepText = names.map(function (name) {
            return name + '=' + Math.max(0, Math.round(Number(steps[name] && steps[name].ms || 0))) + 'ms';
        }).join(' ');
        console.info(
            payload.label,
            'session=' + payload.session_id,
            'total=' + payload.total_ms + 'ms',
            'run_id=' + payload.run_id,
            'mode=' + payload.mode,
            stepText
        );
    } catch (e) { /* ignore */ }
    try {
        const body = JSON.stringify(payload);
        if (navigator && typeof navigator.sendBeacon === 'function') {
            const blob = new Blob([body], { type: 'application/json' });
            if (navigator.sendBeacon('/api/client_timing', blob)) return;
        }
        fetch('/api/client_timing', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: body,
            keepalive: true
        }).catch(function () { /* ignore */ });
    } catch (e) { /* ignore */ }
}

function reportClientPipelineStep(ctx, step, startedAt, extra) {
    if (!ctx || !step) return;
    const now = nowPipelineMs();
    var stepName = String(step || '');
    if (!ctx._timingSteps) ctx._timingSteps = {};
    ctx._timingSteps[stepName] = {
        ms: Math.max(0, Math.round(now - Number(startedAt || now))),
        since_start_ms: Math.max(0, Math.round(now - Number(ctx.startedAt || now))),
        extra: extra || {}
    };
    if (isClientPipelineTerminalStep(ctx.label, stepName)) flushClientPipelineTiming(ctx, stepName);
}

function applySkippedRuntimeV2EventMetadata(event, runCtx, sessionId) {
    if (!event || !event.skip_ui) return;
    const runtimeEvent = event.runtime_event && typeof event.runtime_event === 'object' ? event.runtime_event : null;
    if (!runtimeEvent || (runtimeEvent.type !== 'message_user' && runtimeEvent.type !== 'user_turn_committed')) return;
    const runtimePayload = runtimeEvent.payload && typeof runtimeEvent.payload === 'object' ? runtimeEvent.payload : null;
    if (runtimePayload && runtimePayload.operation_id) {
        // Optimistic rendering skips the duplicate bubble, not the durable
        // operation receipt. Background queues need the receipt as well.
        removeConsumedFollowupSteer(sessionId, {type:'user', operation_id:runtimePayload.operation_id});
    }
    if (runtimePayload && runtimePayload.ui_type === 'user_steer') return;
    const runtimeSeq = Number(event.runtime_seq || event.seq);
    if (!Number.isFinite(runtimeSeq) || runtimeSeq <= 0) return;
    const seqInt = Math.floor(runtimeSeq);
    if (runCtx) {
        runCtx.lastUserRuntimeSeq = seqInt;
        runCtx.turnRootUserRuntimeSeq = seqInt;
        runCtx.lastRuntimeSeq = Math.max(Number(runCtx.lastRuntimeSeq || 0), seqInt);
    }
    const eventIndex = runCtx && Number.isFinite(Number(runCtx.turnRootUserEventIndex)) && Number(runCtx.turnRootUserEventIndex) >= 0
        ? Math.floor(Number(runCtx.turnRootUserEventIndex))
        : (runCtx && Number.isFinite(Number(runCtx.lastUserEventIndex)) && Number(runCtx.lastUserEventIndex) >= 0
            ? Math.floor(Number(runCtx.lastUserEventIndex))
            : NaN);
    let wrap = null;
    let matchedByIndex = false;
    const stream = (runCtx && runCtx.stream) || (sessionId === currentSessionId ? getVisibleChatStream() : null);
    if (stream && Number.isFinite(eventIndex)) {
        try {
            wrap = stream.querySelector('.msg-wrap--user[data-event-index="' + String(eventIndex) + '"]');
            matchedByIndex = !!wrap;
        } catch (e) { wrap = null; }
    }
    if (!wrap && stream) {
        const users = stream.querySelectorAll('.msg-wrap--user');
        wrap = users.length ? users[users.length - 1] : null;
    }
    if (wrap && (matchedByIndex || !wrap.getAttribute('data-runtime-seq'))) {
        wrap.setAttribute('data-runtime-seq', String(seqInt));
    }
}

function restoreReactGenerationFromProcessGroup(ctx, processGroup) {
    if (!ctx || !processGroup || !processGroup.querySelectorAll) return 0;
    var generation = Math.max(0, Math.floor(Number(ctx.reactGeneration) || 0));
    var rows = processGroup.querySelectorAll('.feed-item[data-react-generation]');
    var generations = ctx.reactGenerationsByRunId || new Map();
    rows.forEach(function (row) {
        var value = Number(row.getAttribute('data-react-generation'));
        if (Number.isFinite(value)) {
            generation = Math.max(generation, Math.floor(value));
            var runId = String(row.getAttribute('data-run-id') || '');
            if (runId) generations.set(runId, Math.max(Number(generations.get(runId)) || 0, Math.floor(value), 0));
        }
    });
    // The server may have restarted between the last visible row and this
    // attachment. A replacement run restarts react_iter, so it must not insert
    // its first row ahead of the old run's later iterations.
    var lastRow = rows.length ? rows[rows.length - 1] : null;
    var lastRunId = lastRow ? String(lastRow.getAttribute('data-run-id') || '') : '';
    var activeRunId = String(ctx.runId || '');
    if (activeRunId && generations.has(activeRunId)) {
        generation = generations.get(activeRunId);
    } else if (lastRow && activeRunId && lastRunId && activeRunId !== lastRunId) {
        generation += 1;
    }
    if (activeRunId) generations.set(activeRunId, generation);
    ctx.reactGenerationsByRunId = generations;
    ctx.reactGeneration = generation;
    return generation;
}

var sessionStreamAttachments = new Set();

async function attachSessionEventStream(sessionId, opts) {
    opts = opts || {};
    if (!sessionId || getSessionRunState(sessionId) || sessionStreamAttachments.has(sessionId)) return;
    // A session switch replays its durable history first. Starting SSE during
    // that replay creates a local run that can cancel history hydration and
    // leave only a later follow-up/process row in the child page.
    if (sessionId === currentSessionId && sessionStore.ui && sessionStore.ui.loadingMessages) return;
    if (!opts.force && !isServerStreamActive(sessionId)) return;
    var savedRecovery = typeof executionRecoveryBySession !== 'undefined' ? executionRecoveryBySession.get(String(sessionId)) : null;
    if (savedRecovery && savedRecovery.lastRuntimeSeq && !streamHistoryRecoveryBySession.has(sessionId)) opts = Object.assign({}, opts, {skipInitialLoad:true});
    if (streamHistoryRecoveryBySession.has(sessionId)) {
        opts = Object.assign({}, opts, { skipInitialLoad: false });
        delete opts.afterIndex;
    }
    var runSessionId = sessionId;
    var requestedInfo = sessionStore.getActiveRunInfo(runSessionId) || {};
    var requestedRunId = String(requestedInfo.run_id || requestedInfo.runId || '');
    if (requestedRunId && sessionStore.isTerminalRun(runSessionId, requestedRunId)) return;
    var runCtx = null;
    var reattachFailed = false;
    sessionStreamAttachments.add(runSessionId);
    try {
        if (runSessionId !== currentSessionId) return;
        requestExtensionStateConvergence(runSessionId, 'stream-attaching');
        if (!opts.skipInitialLoad) {
            const historyLoaded = await loadSessionMessages(runSessionId, 'saved-or-bottom', { preloadOlderIfShort: true });
            if (historyLoaded === false) {
                reattachFailed = true;
                return;
            }
            if (runSessionId !== currentSessionId) return;
            streamHistoryRecoveryBySession.delete(runSessionId);
            // The rebuilt history has no ephemeral tool rows. Accept the
            // server's live-state replay even if this tab saw its seq before.
            sessionStore.resetSseSeq(runSessionId);
            // A history rebuild drops the ephemeral tool_pending rows. Re-render
            // the durable human-interaction cards so they anchor to replayed
            // tool rows instead of landing at the bottom of the stream.
            if (typeof refreshHumanInteractions === 'function') {
                void refreshHumanInteractions(runSessionId);
            }
        } else if (!Number.isFinite(Number(opts.afterIndex)) && typeof ensureLatestHistoryTailForLiveAppend === 'function') {
            var attachTailReady = await ensureLatestHistoryTailForLiveAppend(runSessionId);
            if (!attachTailReady || runSessionId !== currentSessionId) return;
        }
        // History/tail loading yields to terminal notifications and new sends.
        // An old attachment must not reclaim a closed run or overwrite a reader
        // created while that I/O was pending, even when attachment was forced.
        if (runSessionId !== currentSessionId || getSessionRunState(runSessionId)) return;
        if (requestedRunId && sessionStore.isTerminalRun(runSessionId, requestedRunId)) return;
        var currentAttachInfo = sessionStore.getActiveRunInfo(runSessionId) || {};
        var currentAttachRunId = String(currentAttachInfo.run_id || currentAttachInfo.runId || '');
        if (currentAttachRunId && sessionStore.isTerminalRun(runSessionId, currentAttachRunId)) return;
        if (!opts.force && !isServerStreamActive(runSessionId)) return;
        if (!getVisibleChatStream()) ensureVisibleChatStreamSlot();
        runCtx = newDomContext(getVisibleChatStream());
        seedTurnAnchorFromStream(runCtx, runCtx.stream);
        savedRecovery = typeof executionRecoveryBySession !== 'undefined' ? executionRecoveryBySession.get(String(sessionId)) : null;
        runCtx.lastRuntimeSeq = savedRecovery ? Number(savedRecovery.lastRuntimeSeq || 0) : 0;
        seedEphemeralRecoveryScope(runCtx, runSessionId);
        var activeInfoForAttach = sessionStore.getActiveRunInfo(runSessionId) || {};
        runCtx.runId = String(activeInfoForAttach.run_id || activeInfoForAttach.runId || '');
        runCtx.runStartedAt = activeInfoForAttach.started_at || new Date().toISOString();
        runCtx.processGroupId = savedRecovery && savedRecovery.processGroupId || '';
        var existingProcessGroup = findExecutionProcessGroup(runCtx.stream, runCtx.processGroupId, runCtx.runId);
        if (existingProcessGroup) {
            runCtx.processGroupId = existingProcessGroup.dataset.processGroupId || runCtx.processGroupId;
            runCtx.currentProcessGroup = existingProcessGroup;
            // History replay may contain interrupt generations greater than zero.
            // Restore that ordering state before appending reconnected live rows.
            restoreReactGenerationFromProcessGroup(runCtx, existingProcessGroup);
            existingProcessGroup.classList.add('is-running');
            bindProcessAggregate(existingProcessGroup);
            var activeInfo = sessionStore.getActiveRunInfo(runSessionId) || {};
            if (activeInfo.started_at) {
                applyRunStartedAtToProcessGroup(existingProcessGroup, activeInfo.started_at);
            } else if (!existingProcessGroup.dataset.procStartedAt && !existingProcessGroup.dataset.procDurationMs) {
                existingProcessGroup.dataset.procStartedAt = String(procNow());
                refreshProcessAggregateStats(existingProcessGroup);
            }
            existingProcessGroup.classList.remove('is-collapsed');
            var top = existingProcessGroup.querySelector('.process-aggregate-top');
            if (top) top.setAttribute('aria-expanded', 'true');
        }
        resetLlmState(runCtx);
        initRunFinalTracking(runCtx);
        finalizeLlmStreamChunks(runCtx);
        const ac = new AbortController();
        setSessionRunState(runSessionId, {
            controller: ac,
            ctx: runCtx,
            reattached: true,
            runId: runCtx.runId,
        });
        setSendButtonState();
        syncSessionListIndicatorClasses();
        liveAutoFollow = true;
        streamProcNearBottom = true;
        const preCount = Number.isFinite(Number(opts.afterIndex))
            ? Math.max(0, Math.floor(Number(opts.afterIndex)))
            : await getUiEventCount(runSessionId, { preferCache: true });
        const streamUrl = '/sessions/' + encodeURIComponent(runSessionId)
            + '/stream?after_index=' + encodeURIComponent(String(preCount - 1))
            + (runCtx.lastRuntimeSeq ? '&after_runtime_seq=' + encodeURIComponent(String(runCtx.lastRuntimeSeq)) : '')
            + (savedRecovery && savedRecovery.projectionVersion ? '&projection_version=' + encodeURIComponent(String(savedRecovery.projectionVersion)) : '');
        const response = await fetchSessionEventStream(streamUrl, ac);
        if (response.ok && typeof publishFollowupQueueToRun === 'function') void publishFollowupQueueToRun(runSessionId);
        await consumeAgentSseResponse(response, runCtx, runSessionId, preCount);
    } catch (error) {
        if (error && error.name === 'AbortError') return;
        reattachFailed = true;
        console.error('reattach stream failed:', error);
        const msg = (error && error.message) ? String(error.message) : String(error);
        if (runCtx && runSessionId === currentSessionId) appendLog(runCtx, '恢复实时流失败: ' + msg, 'error-log', runSessionId);
    } finally {
        sessionStreamAttachments.delete(runSessionId);
        if (typeof uiEventCountCache !== 'undefined' && typeof uiEventCountCache.invalidate === 'function') {
            uiEventCountCache.invalidate(runSessionId);
        }
        if (runCtx) {
            finalizeLlmStreamChunks(runCtx);
            finalizeProgressStreamChunks(runCtx);
        }
        if (runSessionId === currentSessionId
            && getRunAbortReason(runSessionId, runCtx) !== 'user'
            && !isServerStreamActive(runSessionId)) {
            scheduleFinalVisibleAfterRunIfEnabled(runSessionId, runCtx, { delayMs: 120 });
        }
        if (getSessionRunState(runSessionId) && getSessionRunState(runSessionId).ctx === runCtx) {
            clearSessionRunState(runSessionId);
        }
        setSendButtonState();
        syncSessionListIndicatorClasses();
        void refreshSingleSessionRow(runSessionId);
        setTimeout(function () { reconcileRunStateFromServer({ silent: true }); }, 800);
        if (reattachFailed) {
            scheduleActiveSessionReconnect(runSessionId, { delayMs: 120, failure: true });
        } else if (isServerStreamActive(runSessionId)) {
            scheduleActiveSessionReconnect(runSessionId, { delayMs: 1200 });
        } else {
            resetStreamReconnectState(runSessionId);
        }
        applyContextTokenLabelForCurrentSession();
    }
}

function scheduleActiveSessionReconnect(sessionId, opts) {
    if (typeof runtimeLifecycleIsBlocked === 'function' && runtimeLifecycleIsBlocked()) return;
    if (!isMyAgentFeatureEnabled('streamReconnect', true)) return;
    opts = opts || {};
    var sid = String(sessionId || '');
    if (!sid) return;
    if (opts.reset) resetStreamReconnectState(sid);
    if (isStreamConsuming(sid)) {
        resetStreamReconnectState(sid);
        return;
    }
    var state = streamReconnectState(sid);
    if (state.timer) return;
    if (state.exhausted || state.attempts >= STREAM_RECONNECT_MAX_ATTEMPTS) {
        if (!state.exhausted) {
            state.exhausted = true;
            reportStreamReconnectExhausted(sid);
        }
        return;
    }
    var countFailure = !!opts.failure;
    var baseDelay = Math.max(0, Number(opts.delayMs) || 0);
    var delayMs = Math.max(
        baseDelay,
        Math.min(STREAM_RECONNECT_MAX_DELAY_MS, STREAM_RECONNECT_BASE_DELAY_MS * Math.pow(2, state.attempts))
    );
    state.timer = setTimeout(async function () {
        state.timer = null;
        if (sid !== currentSessionId) return;
        if (countFailure) state.attempts += 1;
        try {
            if (typeof reconcileRunStateFromServer === 'function') {
                await reconcileRunStateFromServer({ silent: true });
            }
            if (sid !== currentSessionId) return;
            if (isStreamConsuming(sid)) {
                resetStreamReconnectState(sid);
                return;
            }
            if ((isServerStreamActive(sid) || isSessionRunning(sid)) && typeof maybeStartStreamPollForSession === 'function') {
                maybeStartStreamPollForSession(sid, { skipInitialLoad: true });
            } else {
                resetStreamReconnectState(sid);
            }
        } catch (e) {
            scheduleActiveSessionReconnect(sid, { failure: countFailure });
        }
    }, delayMs);
}

async function processRewriteTruncateAsync(pr) {
    try {
        const stream = currentSessionId === pr.sessionId ? getVisibleChatStream() : null;
        const anchor = stream ? stream.querySelector('.msg-wrap--user['
            + (Number(pr.beforeSeq) > 0 ? 'data-runtime-seq="' + String(pr.beforeSeq) : 'data-event-index="' + String(pr.before))
            + '"]') : null;
        const res = await truncateSessionOnServer(pr.before, {
            sessionId: pr.sessionId,
            beforeSeq: pr.beforeSeq,
            backup: false
        });
        if (!res || !res.ok) {
            showUiAlert({
                title: res && /^truncate_result_/.test(res.error || '') ? '裁剪结果待确认' : '截断失败',
                message: describeServerSyncFailure(res, '无法同步服务器，改写未生效。'),
                variant: 'error'
            });
            return false;
        }
        if (currentSessionId === pr.sessionId) {
            if (anchor) {
                if (activeInlineRewriteWrap === anchor) activeInlineRewriteWrap = null;
            }
        }
        applyClientHistoryTruncate(pr.sessionId, pr.before, anchor);
        return true;
    } catch (error) {
        console.error('异步截断失败:', error);
        showUiAlert({
            title: '截断失败',
            message: describeServerSyncFailure({ error: (error && error.message) || String(error) }, '无法同步服务器，改写未生效。'),
            variant: 'error'
        });
        return false;
    }
}

function getFollowupQueue(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return [];
    if (!followupQueueLoadedBySession[sid]) {
        followupQueueBySession[sid] = readStoredFollowupQueue(sid);
        followupQueueLoadedBySession[sid] = true;
    }
    if (!followupQueueBySession[sid]) followupQueueBySession[sid] = [];
    return followupQueueBySession[sid];
}

function followupQueueStorageKey(sessionId) {
    return LS_FOLLOWUP_QUEUE_PREFIX + String(sessionId || '');
}

function defaultSteerMode() {
    // Interrupt and append are merged in the composer: every follow-up sent
    // while the agent runs starts a new round immediately, and tools already
    // executing are handed to the background instead of being cancelled.
    // Legacy queue items keep their stored mode so an item admitted before
    // this change is not silently rewritten.
    return 'interrupt';
}

function normalizeStoredFollowupItem(item) {
    if (!item || typeof item !== 'object') return null;
    var text = String(item.text || '').trim();
    if (!text) return null;
    var display = String(item.display || item.text || '').trim();
    var skills = Array.isArray(item.skills)
        ? item.skills.map(function (skill) { return String(skill || '').trim(); }).filter(Boolean)
        : [];
    var attachments = Array.isArray(item.attachments)
        ? item.attachments.filter(function (attachment) {
            return attachment && String(attachment.path || '').trim();
        }).map(function (attachment) {
            return {
                path: String(attachment.path),
                name: String(attachment.name || ''),
                size: Number(attachment.size || 0),
                attachment: attachment.attachment || null,
            };
        })
        : [];
    var restoredStatus = String(item.status || '');
    if (restoredStatus === 'submitting' || restoredStatus === 'sending') restoredStatus = '';
    // A browser reload cannot resume the in-flight DELETE request. If the
    // durable steer id is known, reconcile it as accepted; otherwise restore a
    // normal pending row so the user never gets a permanently disabled item.
    if (restoredStatus === 'withdrawing') {
        restoredStatus = String(item.steerId || '') ? 'accepted' : '';
    }
    return {
        id: item.id || ('stored-followup-' + (followupQueueSeq++)),
        text: text,
        display: display || text,
        skills: skills,
        attachments: attachments,
        createdAt: Number(item.createdAt) || Date.now(),
        order: Number.isFinite(Number(item.order)) ? Number(item.order) : undefined,
        steerMode: String(item.steerMode || item.mode || defaultSteerMode()) === 'interrupt' ? 'interrupt' : 'append',
        // 恢复提交期间的 in-flight 状态：刷新/崩溃后可继续恢复，不再静默丢失。
        clientId: String(item.clientId || ''),
        steerId: String(item.steerId || ''),
        serverQueued: !!item.serverQueued,
        status: restoredStatus,
        replacementRunId: String(item.replacementRunId || ''),
        awaitingRunEnd: item.awaitingRunEnd !== false,
        // Older clients deferred every attachment. Only Ask-owned entries must
        // retain that restriction now that steer carries structured content.
        deferUntilRunEnd: !!item.deferUntilRunEnd && (!attachments.length || !!item.deferForHumanQuestion),
        deferForHumanQuestion: !!item.deferForHumanQuestion,
    };
}

// Serialize updates per browser/session so an older request cannot resurrect pins.
var attachmentPinUpdates = new Map();
function syncFollowupAttachmentPins(sessionId, items) {
    try {
        var browserId = localStorage.getItem('myagent-attachment-owner');
        if (!browserId) {
            browserId = 'browser-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
            localStorage.setItem('myagent-attachment-owner', browserId);
        }
        var scope = browserId + ':' + sessionId;
        var ids = [];
        items.forEach(function (item) { (item.attachments || []).forEach(function (attachment) {
            var ref = attachment.attachment || attachment;
            if (/^sha256:[a-f0-9]{64}$/.test(ref.attachmentId || '') && ids.indexOf(ref.attachmentId) < 0) ids.push(ref.attachmentId);
        }); });
        var previous = attachmentPinUpdates.get(scope) || Promise.resolve();
        var update = previous.catch(function () {}).then(function () {
            return fetch('/api/attachments/references', { method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ scope: scope, attachmentIds: ids }) });
        }).catch(function () { /* Local queue survives offline; restore retries the pin. */ });
        attachmentPinUpdates.set(scope, update);
        update.finally(function () { if (attachmentPinUpdates.get(scope) === update) attachmentPinUpdates.delete(scope); });
    } catch (e) { /* Storage may be disabled. Uploaded images still have a grace lease. */ }
}

function readStoredFollowupQueue(sessionId) {
    try {
        var raw = localStorage.getItem(followupQueueStorageKey(sessionId));
        if (!raw) return [];
        var arr = JSON.parse(raw);
        if (!Array.isArray(arr)) return [];
        var out = arr.map(normalizeStoredFollowupItem).filter(Boolean);
        out.forEach(function (item) {
            var n = Number(item.id);
            if (Number.isFinite(n)) followupQueueSeq = Math.max(followupQueueSeq, Math.floor(n) + 1);
        });
        if (typeof syncFollowupAttachmentPins === 'function') syncFollowupAttachmentPins(sessionId, out);
        return out;
    } catch (e) {
        return [];
    }
}

function persistFollowupQueue(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return;
    var q = followupQueueBySession[sid] || [];
    // 持久化所有非终态条目：包括 submitting/sending/accepted/restarting，
    // 这样刷新/崩溃/请求未达服务端时仍可恢复。只有 'sent'（/chat 已成功开跑）
    // 视为本地终态不再持久化；consumed/cancelled 由 takeFollowupItem 直接移除。
    var pending = q.filter(function (item) {
        var status = item && item.status ? String(item.status) : '';
        return item && item.text && status !== 'sent';
    }).map(function (item) {
        return {
            id: item.id,
            text: item.text,
            display: item.display || item.text,
            skills: Array.isArray(item.skills) ? item.skills : [],
            attachments: Array.isArray(item.attachments) ? item.attachments : [],
            createdAt: item.createdAt || Date.now(),
            order: item.order,
            steerMode: item.steerMode === 'append' ? 'append' : 'interrupt',
            clientId: item.clientId || '',
            steerId: item.steerId || '',
            serverQueued: !!item.serverQueued,
            status: item.status || '',
            replacementRunId: item.replacementRunId || '',
            awaitingRunEnd: item.awaitingRunEnd !== false,
            deferUntilRunEnd: !!item.deferUntilRunEnd,
            deferForHumanQuestion: !!item.deferForHumanQuestion,
        };
    });
    try {
        var key = followupQueueStorageKey(sid);
        if (pending.length) localStorage.setItem(key, JSON.stringify(pending));
        else localStorage.removeItem(key);
    } catch (e) { /* ignore */ }
    if (typeof syncFollowupAttachmentPins === 'function') syncFollowupAttachmentPins(sid, pending);
}

function removeStoredFollowupQueue(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return;
    delete followupQueueBySession[sid];
    delete followupQueueLoadedBySession[sid];
    delete followupManualDispatchEpochBySession[sid];
    try { localStorage.removeItem(followupQueueStorageKey(sid)); } catch (e) { /* ignore */ }
    if (typeof syncFollowupAttachmentPins === 'function') syncFollowupAttachmentPins(sid, []);
}

function inputHasSendableText() {
    if (!messageInput) return false;
    return hasSendableText(messageInput.value);
}

var followupDragState = null;
var followupDropCaret = null;
var followupDragRenderPending = false;
var followupAutoScrollState = null;
var FOLLOWUP_DRAG_TOUCH_THRESHOLD = 8;
var FOLLOWUP_DRAG_SCROLL_ZONE = 30;
var FOLLOWUP_DRAG_SCROLL_MAX_STEP = 16;

function followupQueueRows(panel) {
    if (!panel || !panel.querySelectorAll) return [];
    return Array.prototype.slice.call(panel.querySelectorAll('.followup-queue-row'));
}

function setFollowupDragActive(active) {
    var panel = document.getElementById('followup-queue-panel');
    if (!panel || !panel.classList) return;
    panel.classList.toggle('is-dragging', !!active);
}

function startFollowupDrag(sessionId, item, row, ev) {
    if (!item || item.status) return;
    if (followupDragState && followupDragState.mode === 'touch') {
        if (ev && ev.preventDefault) ev.preventDefault();
        return;
    }
    followupDragState = {
        sid: String(sessionId || ''),
        itemId: String(item.id),
        row: row,
        mode: 'html5',
        targetRow: null,
        after: false,
    };
    if (ev && ev.dataTransfer) {
        ev.dataTransfer.effectAllowed = 'move';
        try { ev.dataTransfer.setData('text/plain', String(item.id)); } catch (e) { /* ignore */ }
        // 拖影取整行：只带一个 16px 的握把字形时，用户看不出正在搬哪一条。
        try {
            if (row && row.getBoundingClientRect && ev.dataTransfer.setDragImage) {
                var rect = row.getBoundingClientRect();
                var offsetX = Math.max(0, Math.min(rect.width, ev.clientX - rect.left));
                var offsetY = Math.max(0, Math.min(rect.height, ev.clientY - rect.top));
                ev.dataTransfer.setDragImage(row, offsetX, offsetY);
            }
        } catch (e) { /* setDragImage 不可用时退回默认拖影 */ }
    }
    var draggedRow = row;
    if (typeof requestAnimationFrame === 'function') {
        // 等浏览器截完拖影再加变暗样式，否则拖影本身也是半透明的。
        requestAnimationFrame(function () {
            if (followupDragState && followupDragState.row === draggedRow && draggedRow.classList) {
                draggedRow.classList.add('is-dragging');
            }
        });
    } else if (row && row.classList) {
        row.classList.add('is-dragging');
    }
    setFollowupDragActive(true);
}

function clearFollowupDragIndicators(panel) {
    followupDropCaret = null;
    var rows = followupQueueRows(panel);
    for (var i = 0; i < rows.length; i += 1) {
        rows[i].classList.remove('is-drag-over-before');
        rows[i].classList.remove('is-drag-over-after');
    }
}

function applyFollowupDropIndicator(panel, target, placement) {
    var after = placement === 'after';
    if (followupDropCaret && followupDropCaret.row === target && followupDropCaret.after === after) return;
    clearFollowupDragIndicators(panel);
    if (!target) return;
    followupDropCaret = { row: target, after: after };
    target.classList.add(after ? 'is-drag-over-after' : 'is-drag-over-before');
}

function endFollowupDrag() {
    stopFollowupAutoScroll();
    setFollowupDragActive(false);
    var previous = followupDragState;
    if (previous && previous.row && previous.row.classList) {
        previous.row.classList.remove('is-dragging');
    }
    followupDragState = null;
    clearFollowupDragIndicators(document.getElementById('followup-queue-panel'));
    if (!previous || !followupDragRenderPending) return;
    // 拖拽期间被推迟的重绘在拖拽结束后补上，期间的数据变化不会丢。
    followupDragRenderPending = false;
    renderFollowupQueue(previous.sid);
}

function onFollowupPointerCancel(ev) {
    // 原生 HTML5 拖拽接管指针后 Chromium 会补发 pointercancel（鼠标指针也会），
    // 这不是“触摸拖拽被系统打断”。若此时清掉拖拽态，后面的 dragover 会全部
    // 提前返回、浏览器拒绝 drop，排序就会静默失效。
    var state = followupDragState;
    if (!state || state.mode !== 'touch') return;
    if (ev && ev.pointerType && ev.pointerType !== 'touch' && ev.pointerType !== 'pen') return;
    endFollowupDrag();
}

function startFollowupTouchDrag(sessionId, item, row, ev) {
    if (!item || item.status) return;
    if (followupDragState) endFollowupDrag();
    followupDragState = {
        sid: String(sessionId || ''),
        itemId: String(item.id),
        row: row,
        mode: 'touch',
        pointerId: ev.pointerId,
        active: false,
        startX: ev.clientX,
        startY: ev.clientY,
        targetRow: null,
        after: false,
    };
    try {
        if (ev.currentTarget && ev.currentTarget.setPointerCapture) {
            ev.currentTarget.setPointerCapture(ev.pointerId);
        }
    } catch (e) { /* ignore */ }
    if (ev.preventDefault) ev.preventDefault();
}

function followupEdgeScrollDelta(clientY, rect) {
    if (!rect || !rect.height) return 0;
    var zone = Math.min(FOLLOWUP_DRAG_SCROLL_ZONE, rect.height / 2);
    if (clientY < rect.top + zone) {
        var upRatio = Math.min(1, (rect.top + zone - clientY) / zone);
        return -Math.max(1, Math.round(FOLLOWUP_DRAG_SCROLL_MAX_STEP * upRatio));
    }
    if (clientY > rect.bottom - zone) {
        var downRatio = Math.min(1, (clientY - (rect.bottom - zone)) / zone);
        return Math.max(1, Math.round(FOLLOWUP_DRAG_SCROLL_MAX_STEP * downRatio));
    }
    return 0;
}

function stopFollowupAutoScroll() {
    if (!followupAutoScrollState) return;
    if (followupAutoScrollState.raf && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(followupAutoScrollState.raf);
    }
    followupAutoScrollState = null;
}

function runFollowupAutoScroll() {
    var state = followupAutoScrollState;
    if (!state) return;
    var panel = state.panel;
    if (!panel || !panel.isConnected) { followupAutoScrollState = null; return; }
    var delta = followupEdgeScrollDelta(state.clientY, panel.getBoundingClientRect());
    if (!delta) { followupAutoScrollState = null; return; }
    var before = panel.scrollTop;
    panel.scrollTop = before + delta;
    if (panel.scrollTop === before) { followupAutoScrollState = null; return; }
    state.raf = requestAnimationFrame(runFollowupAutoScroll);
}

function trackFollowupAutoScroll(panel, clientY) {
    // 指针贴住面板上下边缘时可能长时间不动，靠 rAF 循环持续滚动，
    // 否则指针静止就没有新事件，列表停住不动。
    if (!panel || typeof requestAnimationFrame !== 'function') return;
    if (!followupEdgeScrollDelta(clientY, panel.getBoundingClientRect())) {
        stopFollowupAutoScroll();
        return;
    }
    if (followupAutoScrollState && followupAutoScrollState.panel === panel) {
        followupAutoScrollState.clientY = clientY;
        return;
    }
    stopFollowupAutoScroll();
    followupAutoScrollState = {
        panel: panel,
        clientY: clientY,
        raf: requestAnimationFrame(runFollowupAutoScroll),
    };
}

function resolveFollowupDropTarget(panel, clientY, draggedRow, hitRow) {
    if (hitRow && hitRow !== draggedRow && hitRow.dataset && hitRow.dataset.reorderable === 'true') {
        var hitRect = hitRow.getBoundingClientRect();
        return { row: hitRow, placement: clientY > hitRect.top + hitRect.height / 2 ? 'after' : 'before' };
    }
    var rows = followupQueueRows(panel).filter(function (row) { return row !== draggedRow; });
    if (!rows.length) return null;
    var insertion = rows.length;
    for (var i = 0; i < rows.length; i += 1) {
        var rect = rows[i].getBoundingClientRect();
        if (clientY < rect.top + rect.height / 2) { insertion = i; break; }
    }
    // 行间 3.4px 的间隙和面板内边距都落在“没有行”的位置。按插入位吸附到最近的
    // 待发送行，插入提示出现在哪里，松手就落在哪里，不再有“有提示却放不下”的死区。
    for (var back = insertion - 1; back >= 0; back -= 1) {
        if (rows[back].dataset && rows[back].dataset.reorderable === 'true') {
            return { row: rows[back], placement: 'after' };
        }
    }
    for (var fwd = insertion; fwd < rows.length; fwd += 1) {
        if (rows[fwd].dataset && rows[fwd].dataset.reorderable === 'true') {
            return { row: rows[fwd], placement: 'before' };
        }
    }
    return null;
}

function resolveFollowupDropTargetAtPoint(panel, clientX, clientY, draggedRow) {
    var el = document.elementFromPoint ? document.elementFromPoint(clientX, clientY) : null;
    var hit = el && el.closest ? el.closest('.followup-queue-row') : null;
    return resolveFollowupDropTarget(panel, clientY, draggedRow, hit);
}

function onFollowupTouchDragMove(ev) {
    var state = followupDragState;
    if (!state || state.mode !== 'touch' || state.pointerId !== ev.pointerId) return;
    if (!state.active) {
        var dx = ev.clientX - state.startX;
        var dy = ev.clientY - state.startY;
        if (Math.abs(dx) < FOLLOWUP_DRAG_TOUCH_THRESHOLD && Math.abs(dy) < FOLLOWUP_DRAG_TOUCH_THRESHOLD) return;
        state.active = true;
        if (state.row && state.row.classList) state.row.classList.add('is-dragging');
    }
    if (ev.preventDefault) ev.preventDefault();
    var panel = document.getElementById('followup-queue-panel');
    if (!panel) return;
    trackFollowupAutoScroll(panel, ev.clientY);
    var target = resolveFollowupDropTargetAtPoint(panel, ev.clientX, ev.clientY, state.row);
    if (!target) {
        applyFollowupDropIndicator(panel, null, 'before');
        state.targetRow = null;
        return;
    }
    applyFollowupDropIndicator(panel, target.row, target.placement);
    state.targetRow = target.row;
    state.after = target.placement === 'after';
}

function onFollowupTouchDragEnd(ev) {
    var state = followupDragState;
    if (!state || state.mode !== 'touch' || state.pointerId !== ev.pointerId) return;
    var target = state.targetRow;
    var after = state.after;
    var sid = state.sid;
    var itemId = state.itemId;
    var active = state.active;
    endFollowupDrag();
    if (active && target && target.dataset && target.dataset.id) {
        moveFollowupQueueItem(sid, itemId, target.dataset.id, after ? 'after' : 'before');
    }
}

function ensureFollowupQueueHost() {
    var existing = document.getElementById('followup-queue-panel');
    if (existing) return existing;
    var panel = document.createElement('div');
    panel.id = 'followup-queue-panel';
    panel.className = 'followup-queue-panel';
    panel.setAttribute('aria-live', 'polite');
    if (!panel.dataset.dragReady) {
        panel.dataset.dragReady = '1';
        panel.addEventListener('dragover', function (e) {
            var state = followupDragState;
            if (!state || state.mode !== 'html5') return;
            trackFollowupAutoScroll(panel, e.clientY);
            var target = e.target && e.target.closest ? e.target.closest('.followup-queue-row') : null;
            if (!target || !target.dataset || !target.dataset.id
                || target.dataset.reorderable !== 'true' || target === state.row) {
                target = null;
            }
            var resolved = resolveFollowupDropTarget(panel, e.clientY, state.row, target);
            if (!resolved) {
                applyFollowupDropIndicator(panel, null, 'before');
                state.targetRow = null;
                if (e.dataTransfer) e.dataTransfer.dropEffect = 'none';
                return;
            }
            e.preventDefault();
            if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
            applyFollowupDropIndicator(panel, resolved.row, resolved.placement);
            state.targetRow = resolved.row;
            state.after = resolved.placement === 'after';
        });
        panel.addEventListener('drop', function (e) {
            var state = followupDragState;
            if (!state || state.mode !== 'html5') return;
            e.preventDefault();
            var target = e.target && e.target.closest ? e.target.closest('.followup-queue-row') : null;
            if (!target || !target.dataset || !target.dataset.id
                || target.dataset.reorderable !== 'true' || target === state.row) {
                target = null;
            }
            // 落点用与插入提示相同的一次解析：提示在哪里，松手就落在哪里。
            var resolved = resolveFollowupDropTarget(panel, e.clientY, state.row, target);
            var sid = state.sid;
            var itemId = state.itemId;
            endFollowupDrag();
            if (!resolved) return;
            moveFollowupQueueItem(sid, itemId, resolved.row.dataset.id, resolved.placement);
        });
    }
    var anchor = messageInput && messageInput.closest ? messageInput.closest('.composer-row') : null;
    var host = anchor && anchor.parentNode ? anchor.parentNode : null;
    if (host && anchor) host.insertBefore(panel, anchor);
    else document.body.appendChild(panel);
    return panel;
}

function positionFollowupQueuePanel() {
    var panel = document.getElementById('followup-queue-panel');
    if (!panel) return;
    panel.style.left = '';
    panel.style.top = '';
    panel.style.width = '';
}

function followupQueueRenderSignature(sessionId, queue) {
    var sid = String(sessionId || '');
    var running = !!(isSessionRunning(sid) || isServerStreamActive(sid));
    var humanQuestionCount = typeof pendingHumanQuestions === 'function'
        ? pendingHumanQuestions(sid).length
        : 0;
    var items = (Array.isArray(queue) ? queue : []).map(function (item) {
        return {
            id: String((item && item.id) || ''),
            status: String((item && item.status) || ''),
            serverQueued: !!(item && item.serverQueued),
            steerMode: item && item.steerMode === 'append' ? 'append' : 'interrupt',
            display: String((item && (item.display || item.text)) || ''),
            skills: Array.isArray(item && item.skills) ? item.skills.map(String) : [],
            attachments: (Array.isArray(item && item.attachments) ? item.attachments : []).map(function (attachment) {
                var ref = attachment && (attachment.attachment || attachment) || {};
                return String(ref.attachmentId || ref.name || (attachment && attachment.name) || '');
            }),
            deferUntilRunEnd: !!(item && item.deferUntilRunEnd),
            awaitingRunEnd: !!(item && item.awaitingRunEnd),
        };
    });
    return JSON.stringify({ sid: sid, running: running, humanQuestionCount: humanQuestionCount, items: items });
}

function renderFollowupQueue(sessionId) {
    var sid = String(sessionId != null ? sessionId : (currentSessionId || ''));
    var panel = ensureFollowupQueueHost();
    if (!panel) return;
    if (!sid || sid !== currentSessionId) {
        if (!currentSessionId) {
            panel.innerHTML = '';
            panel.classList.remove('is-visible');
            panel.removeAttribute('data-session-id');
            panel.removeAttribute('data-render-signature');
        }
        return;
    }
    if (followupDragState && followupDragState.sid === sid
        && followupDragState.row && followupDragState.row.isConnected) {
        // 拖拽进行中重绘会换掉正在被拖的节点，浏览器会静默取消整个拖拽；
        // 这里先记账，等 dragend 之后再补一次渲染，期间的状态变化不会丢。
        followupDragRenderPending = true;
        return;
    }
    var q = getFollowupQueue(sid);
    syncMessageInputPlaceholder();
    var renderSignature = followupQueueRenderSignature(sid, q);
    if (
        panel.dataset.sessionId === sid
        && panel.dataset.renderSignature === renderSignature
        && panel.querySelectorAll('.followup-queue-row').length === q.length
    ) {
        positionFollowupQueuePanel();
        return;
    }
    panel.innerHTML = '';
    panel.dataset.sessionId = sid;
    panel.dataset.renderSignature = renderSignature;
    panel.classList.toggle('is-visible', !!q.length);
    if (!q.length) {
        positionFollowupQueuePanel();
        return;
    }
    q.forEach(function (item, idx) {
        if (item && ['submitting', 'sending', 'accepted', 'restarting'].includes(String(item.status || ''))) {
            scheduleAcceptedFollowupWatch(sid, item.id);
        }
        var row = document.createElement('div');
        row.className = 'followup-queue-row';
        row.classList.toggle('is-sending', item.status === 'sending' || item.status === 'submitting');
        row.classList.toggle('is-accepted', item.status === 'accepted');
        row.classList.toggle('is-sent', item.status === 'sent');
        row.dataset.id = String(item.id);
        row.dataset.reorderable = item.status ? 'false' : 'true';
        // 握把把拖拽点与序号合成一个约 36×26px 的命中区：原来只有字形本身
        // （约 17×11px）那么大，必须瞄得很准才拖得动。
        var grip = document.createElement('div');
        grip.className = 'followup-queue-grip';
        grip.draggable = !item.status;
        grip.classList.toggle('is-disabled', !!item.status);
        grip.setAttribute('title', '拖拽调整顺序，或按 ↑/↓ 键');
        grip.setAttribute('aria-label', '第 ' + (idx + 1) + ' 条，共 ' + q.length + ' 条：拖拽或按上下方向键调整顺序');
        grip.setAttribute('aria-keyshortcuts', 'ArrowUp ArrowDown');
        if (item.status) {
            grip.setAttribute('aria-disabled', 'true');
        } else {
            grip.tabIndex = 0;
            grip.setAttribute('role', 'button');
        }
        var dragGlyph = document.createElement('span');
        dragGlyph.className = 'followup-queue-drag';
        dragGlyph.textContent = '⠿';
        dragGlyph.setAttribute('aria-hidden', 'true');
        var order = document.createElement('span');
        order.className = 'followup-queue-order';
        order.textContent = String(idx + 1);
        order.setAttribute('aria-hidden', 'true');
        grip.appendChild(dragGlyph);
        grip.appendChild(order);
        grip.addEventListener('dragstart', function (ev) {
            startFollowupDrag(sid, item, row, ev);
        });
        grip.addEventListener('dragend', endFollowupDrag);
        grip.addEventListener('pointerdown', function (ev) {
            if (ev.pointerType === 'touch' || ev.pointerType === 'pen') {
                startFollowupTouchDrag(sid, item, row, ev);
            }
        });
        grip.addEventListener('pointermove', onFollowupTouchDragMove);
        grip.addEventListener('pointerup', onFollowupTouchDragEnd);
        grip.addEventListener('pointercancel', onFollowupPointerCancel);
        grip.addEventListener('keydown', function (ev) {
            if (ev.altKey || ev.ctrlKey || ev.metaKey) return;
            var step = ev.key === 'ArrowUp' ? -1 : (ev.key === 'ArrowDown' ? 1 : 0);
            if (!step) return;
            ev.preventDefault();
            ev.stopPropagation();
            moveFollowupQueueItemByOffset(sid, String(item.id), step);
        });
        var text = document.createElement('div');
        text.className = 'followup-queue-text';
        var itemSkills = Array.isArray(item.skills) ? item.skills : [];
        var itemDisplay = String(item.display || item.text || '');
        var itemDetail = itemDisplay + (itemSkills.length ? ('\n\nSkill: ' + itemSkills.join('、')) : '');
        var itemAttachments = Array.isArray(item.attachments) ? item.attachments : [];
        // 文本单独一层：外层是 flex，附件缩略图要并排在文本后面，
        // 省略号只作用于文本层，避免图片把行撑成多行。
        var textLabel = document.createElement('span');
        textLabel.className = 'followup-queue-text-label';
        textLabel.textContent = itemDisplay + (itemSkills.length ? ('  · Skill: ' + itemSkills.join('、')) : '');
        text.appendChild(textLabel);
        text.setAttribute('data-ui-tip', itemDetail);
        var status = document.createElement('div');
        status.className = 'followup-queue-status';
        status.textContent = getFollowupStatusText(item);
        var sendNow = document.createElement('button');
        sendNow.type = 'button';
        sendNow.className = 'followup-queue-action followup-queue-action--icon followup-queue-send';
        sendNow.setAttribute('aria-label', '立即发送');
        sendNow.setAttribute('data-ui-tip', '立即发送');
        sendNow.innerHTML = (window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('send') : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="send"></span>';
        if (typeof bindUiHoverTip === 'function') bindUiHoverTip(sendNow);
        sendNow.disabled = !!item.status || !!(
            (typeof pendingHumanQuestions === 'function' && pendingHumanQuestions(sid).length)
            || (item.deferUntilRunEnd && (isSessionRunning(sid) || isServerStreamActive(sid)))
        );
        var undo = document.createElement('button');
        undo.type = 'button';
        undo.className = 'followup-queue-action followup-queue-action--icon followup-queue-undo';
        undo.setAttribute('aria-label', '撤回');
        undo.setAttribute('data-ui-tip', '撤回');
        undo.innerHTML = (window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('undo') : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="undo"></span>';
        if (typeof bindUiHoverTip === 'function') bindUiHoverTip(undo);
        undo.disabled = item.status === 'sent' || item.status === 'withdrawing';
        sendNow.addEventListener('click', function (ev) {
            ev.preventDefault();
            void sendFollowupNow(String(item.id), sid, { manual: true });
        });
        undo.addEventListener('click', function (ev) {
            ev.preventDefault();
            withdrawFollowup(String(item.id));
        });
        row.appendChild(grip);
        row.appendChild(text);
        row.appendChild(status);
        row.appendChild(sendNow);
        row.appendChild(undo);
        panel.appendChild(row);
        if (typeof renderFollowupAttachmentThumbs === 'function') {
            renderFollowupAttachmentThumbs(text, itemAttachments);
        }
        if (typeof initUiHoverTips === 'function') initUiHoverTips(row);
    });
    positionFollowupQueuePanel();
    if (typeof scrollChatToBottomIfFollow === 'function') {
        scrollChatToBottomIfFollow(sid, {});
    }
}

function getFollowupStatusText(item) {
    var status = item && item.status ? String(item.status) : '';
    if (status === 'withdrawing') return '撤回中';
    if (status === 'submitting') return '提交中';
    if (status === 'accepted') return item && item.steerMode === 'append' ? '已追加，等待下一轮' : '已接收，等待插入';
    if (status === 'restarting') return '正在接管当前任务';
    if (status === 'sending') return '发送中';
    if (status === 'sent') return '已发送';
    if (item && item.serverQueued) return '已排队，当前回答完成后继续';
    return '待发送';
}

function publishFollowupQueueToRun(sessionId) {
    var sid = String(sessionId || '');
    if (!sid || (!isSessionRunning(sid) && !isServerStreamActive(sid))
        || (typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid))) return Promise.resolve();
    getFollowupQueue(sid).forEach(function (item) {
        if (!item.status && item.awaitingRunEnd !== false) {
            item.clientId = item.clientId || ('followup-' + item.id + '-' + Date.now() + '-' + Math.random().toString(36).slice(2));
        }
    });
    persistFollowupQueue(sid);
    return withFollowupDispatch(sid, async function () {
        var pending = getFollowupQueue(sid).filter(function (item) {
            return !item.status && item.awaitingRunEnd !== false;
        });
        if (!pending.length) return;
        try {
            var active = getSessionRunState(sid);
            // Once the POST starts, withdrawal must cancel by client_id even
            // if the server receipt never makes it back to this dispatcher.
            pending.forEach(function (item) { item.queueRegistrationPending = true; });
            var response = await fetch('/sessions/' + encodeURIComponent(sid) + '/followup_queue', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({source_run_id: active && active.runId || '', items: pending.map(function (item) {
                    return {client_id: item.clientId, message: item.text, ui_content: item.display || item.text,
                        selected_skills: item.skills || [], attachments: item.attachments || [], mode: item.steerMode};
                })}),
            });
            var payload = await response.json();
            if (!response.ok || !payload.ok) throw new Error(payload.error || 'queue registration failed');
            (payload.items || []).forEach(function (serverItem) {
                var local = getFollowupQueue(sid).find(function (item) { return item.clientId === serverItem.client_id; });
                if (!local) return;
                local.steerId = String(serverItem.id || '');
                local.serverQueued = !!serverItem.after_turn;
                if (serverItem.state === 'consumed') takeFollowupItem(sid, local.id);
            });
        } catch (error) {
            // Keep the durable local queue for reconciliation/retry at the terminal boundary.
            console.warn('follow-up queue registration failed:', error);
        } finally {
            pending.forEach(function (item) { item.queueRegistrationPending = false; });
            persistFollowupQueue(sid);
            renderFollowupQueue(sid);
        }
    });
}

function appendFollowupQueueItem(sessionId, text, display, selectedSkills, attachments) {
    const sid = String(sessionId || '');
    if (!sid || !hasSendableText(text)) return null;
    const item = {
        id: followupQueueSeq++,
        text: String(text),
        display: String(display || text),
        skills: Array.isArray(selectedSkills) ? selectedSkills.slice() : [],
        attachments: Array.isArray(attachments) ? attachments.slice() : [],
        createdAt: Date.now(),
        steerMode: defaultSteerMode(),
        awaitingRunEnd: isSessionRunning(sid) || isServerStreamActive(sid),
    };
    getFollowupQueue(sid).push(item);
    persistFollowupQueue(sid);
    renderFollowupQueue(sid);
    setSendButtonState();
    if (typeof publishFollowupQueueToRun === 'function') void publishFollowupQueueToRun(sid);
    return item;
}

function buildSelectedSkillsDisplayMessage(rawMessage, selectedSkills) {
    var message = String(rawMessage || '');
    var names = Array.isArray(selectedSkills)
        ? selectedSkills.map(function (skill) { return String(skill || '').trim(); }).filter(Boolean)
        : [];
    if (!names.length) return message;
    var suffix = '\n\nActivated Skill: ' + names.join(', ');
    return message.endsWith(suffix) ? message : message + suffix;
}

function isSubagentComposerSession(sessionId) {
    var sid = String(sessionId || '');
    if (!sid) return false;
    var top = typeof subagentAddressing !== 'undefined' && subagentAddressing
        && typeof subagentAddressing.current === 'function'
        ? subagentAddressing.current() : null;
    if (top && String(top.childSessionId || '') === sid) return true;
    if (typeof subagentCatalogStore !== 'undefined' && subagentCatalogStore
        && typeof subagentCatalogStore.getAddress === 'function'
        && subagentCatalogStore.getAddress(sid)) return true;
    var session = sessionStore.get(sid);
    return !!(session && (session.parent_id || session.parent_session_id || session.is_subagent));
}

function enqueueCurrentInputAsFollowup(options) {
    options = options || {};
    if (!options.pendingQuestion && !isMyAgentFeatureEnabled('followupRestart', false)
        && !isSubagentComposerSession(currentSessionId)) return false;
    if (isChatFileUploadBusy()) return false;
    const sid = currentSessionId;
    if (!sid) return false;
    rewriteInputWorkspacePaths();
    const visibleMessage = messageInput.value;
    const rawMessage = expandInputPathTokens(visibleMessage);
    if (!hasSendableText(rawMessage)) return false;
    var selectedSkills = [];
    if (typeof window.consumeSelectedSkillsForSend === 'function') {
        selectedSkills = window.consumeSelectedSkillsForSend();
    }
    var rememberedAttachments = window.MyAgentPathPicker
        && typeof window.MyAgentPathPicker.chatAttachments === 'function'
        ? window.MyAgentPathPicker.chatAttachments(messageInput)
        : [];
    var attachments = rememberedAttachments.filter(function (attachment) {
            return attachment && attachment.path && rawMessage.indexOf(String(attachment.path)) >= 0;
        });
    var omittedAttachments = rememberedAttachments.filter(function (attachment) {
        return attachment && attachment.path && !attachments.some(function (attached) {
            return String(attached.path) === String(attachment.path);
        });
    });
    if (omittedAttachments.length && window.MyAgentPathPicker
            && typeof window.MyAgentPathPicker.cleanupChatUploads === 'function') {
        void window.MyAgentPathPicker.cleanupChatUploads(omittedAttachments);
    }
    var item = appendFollowupQueueItem(sid, rawMessage, visibleMessage, selectedSkills, attachments);
    if (!item) return false;
    if (isSubagentComposerSession(sid)) {
        item.steerMode = 'append';
        persistFollowupQueue(sid);
    }
    recentComposerQueuedFollowup = { sessionId: sid, itemId: String(item.id) };
    if (options.pendingQuestion) {
        item.awaitingRunEnd = true;
        item.deferUntilRunEnd = true;
        item.deferForHumanQuestion = true;
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
    }
    if (attachments.length && window.MyAgentPathPicker
            && typeof window.MyAgentPathPicker.clearChatAttachments === 'function') {
        window.MyAgentPathPicker.clearChatAttachments(messageInput);
    }
    messageInput.value = '';
    persistInputDraft(sid, '');
    clearInputPathTokens();
    autoResizeTextarea();
    // appendFollowupQueueItem() refreshed the button while the composer still
    // contained the follow-up. Refresh again after clearing it so the active
    // run exposes "Stop", rather than leaving a stale "Follow up" label.
    setSendButtonState();
    return true;
}

function rollbackOptimisticUserEvent(sessionId, eventIndex) {
    const sid = String(sessionId || '');
    const before = Math.max(0, Number(eventIndex) || 0);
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
    if (sid !== currentSessionId) return;
    const anchor = document.querySelector('.msg-wrap--user[data-event-index="' + String(before) + '"]');
    if (anchor) removeMessagesFromNode(anchor);
    rebuildToc({ localOnly: true });
}

function takeFollowupItem(sessionId, itemId) {
    var q = getFollowupQueue(sessionId);
    var idx = q.findIndex(function (item) { return String(item.id) === String(itemId); });
    if (idx < 0) return null;
    var item = q.splice(idx, 1)[0] || null;
    persistFollowupQueue(sessionId);
    return item;
}

function moveFollowupQueueItem(sessionId, itemId, targetId, placement) {
    var sid = String(sessionId || '');
    var q = getFollowupQueue(sid);
    var from = q.findIndex(function (item) { return item && String(item.id) === String(itemId); });
    var to = q.findIndex(function (item) { return item && String(item.id) === String(targetId); });
    if (from < 0 || to < 0 || from === to) return false;
    if (q[from].status || q[to].status) return false;

    // Reorder only the pending slots.  In-flight rows remain at their exact
    // array indexes while pending rows move around them.
    var pendingIndexes = [];
    var pendingItems = [];
    q.forEach(function (entry, idx) {
        if (entry && !entry.status) {
            pendingIndexes.push(idx);
            pendingItems.push(entry);
        }
    });
    var pendingFrom = pendingItems.findIndex(function (entry) { return String(entry.id) === String(itemId); });
    var pendingTo = pendingItems.findIndex(function (entry) { return String(entry.id) === String(targetId); });
    if (pendingFrom < 0 || pendingTo < 0 || pendingFrom === pendingTo) return false;
    var item = pendingItems.splice(pendingFrom, 1)[0];
    var insertAt = pendingTo;
    if (pendingFrom < pendingTo) {
        insertAt = pendingTo - 1;
        if (placement === 'after') insertAt = pendingTo;
    } else if (placement === 'after') {
        insertAt = pendingTo + 1;
    }
    pendingItems.splice(insertAt, 0, item);
    pendingIndexes.forEach(function (queueIndex, idx) {
        q[queueIndex] = pendingItems[idx];
    });
    q.forEach(function (entry, idx) {
        if (entry) entry.order = idx;
    });
    persistFollowupQueue(sid);
    renderFollowupQueue(sid);
    if (typeof publishFollowupQueueToRun === 'function') void publishFollowupQueueToRun(sid);
    return true;
}

function focusFollowupQueueGrip(sessionId, itemId) {
    var panel = document.getElementById('followup-queue-panel');
    if (!panel || panel.dataset.sessionId !== String(sessionId || '')) return;
    var row = panel.querySelector('.followup-queue-row[data-id="' + String(itemId) + '"]');
    var grip = row ? row.querySelector('.followup-queue-grip') : null;
    if (grip && typeof grip.focus === 'function') {
        try { grip.focus(); } catch (e) { /* ignore */ }
    }
}

function moveFollowupQueueItemByOffset(sessionId, itemId, delta) {
    var sid = String(sessionId || '');
    // 键盘排序只在待发送行之间移动，与服务端在途行的固定槽位保持一致。
    var pending = getFollowupQueue(sid).filter(function (entry) {
        return entry && !entry.status;
    });
    var index = -1;
    for (var i = 0; i < pending.length; i += 1) {
        if (String(pending[i].id) === String(itemId)) { index = i; break; }
    }
    if (index < 0) return false;
    var next = index + (delta < 0 ? -1 : 1);
    if (next < 0 || next >= pending.length) return false;
    var moved = moveFollowupQueueItem(sid, itemId, String(pending[next].id), delta < 0 ? 'before' : 'after');
    // 重排会整体重建面板，焦点必须显式还回同一条追问的握把，才能连续按键。
    if (moved) focusFollowupQueueGrip(sid, itemId);
    return moved;
}

function withdrawFollowup(itemId) {
    const sid = currentSessionId;
    var q = getFollowupQueue(sid);
    var pendingItem = q.find(function (entry) { return String(entry.id) === String(itemId); });
    if (!pendingItem || pendingItem.status === 'withdrawing') return;
    var needsCancel = pendingItem.queueRegistrationPending || pendingItem.serverQueued
        || !!pendingItem.steerId || pendingItem.steerInFlight
        || ['submitting', 'sending', 'accepted', 'restarting'].includes(pendingItem.status);
    if (needsCancel) {
        // Promotion can clear serverQueued while the POST is in flight. Keep
        // the cancellation intent until the dispatcher has the final receipt.
        pendingItem.cancelRequested = true;
        pendingItem.status = 'withdrawing';
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        void withFollowupDispatch(sid, async function () {
            try {
                if (!getFollowupQueue(sid).includes(pendingItem)) return;
                await cancelSteerMessage(sid, pendingItem);
                var withdrawn = takeFollowupItem(sid, itemId);
                if (withdrawn) returnFollowupToInput(sid, withdrawn);
            } catch (error) {
                pendingItem.cancelRequested = false;
                pendingItem.status = 'sending';
                persistFollowupQueue(sid);
                renderFollowupQueue(sid);
                appendLogVisible('未能确认追问已撤回: ' + ((error && error.message) || String(error)), 'error-log');
                // HTTP failures can also resolve without a snapshot.
                scheduleAcceptedFollowupWatch(sid, itemId);
                await syncFollowupQueueFromServer(sid).catch(function () {});
            }
        });
        return;
    }
    const item = takeFollowupItem(sid, itemId);
    if (!item) return;
    returnFollowupToInput(sid, item);
}

function returnFollowupToInput(sid, item) {
    removePendingSteerFromProcess(sid, item);
    /* 回填必须用「实际提交的原文」item.text：display 只是输入框里的 @基名 胶囊标签，
       而标签→真实路径的映射在入队时已随 clearInputPathTokens() 清空，用 display 回填
       会让下一次发送真的把 "@文件名" 发出去（路径被吞）。item.text 里是展开后的真实路径，
       回到输入框后会被 rewriteInputWorkspacePaths() 重新变成胶囊并重建映射。 */
    const returned = String(item.text || item.display || '');
    if (sid !== currentSessionId) {
        const backgroundDraft = Object.prototype.hasOwnProperty.call(draftBySession, sid)
            ? String(draftBySession[sid] || '')
            : String(readStoredInputDraft(sid) || '');
        const nextDraft = backgroundDraft.trim() ? (returned + '\n' + backgroundDraft) : returned;
        persistInputDraft(sid, nextDraft);
        if (typeof window.setSelectedSkillsForSession === 'function') {
            window.setSelectedSkillsForSession(sid, item.skills || []);
        }
        renderFollowupQueue(sid);
        return;
    }
    const existing = String(messageInput.value || '');
    messageInput.value = existing.trim() ? (returned + '\n' + existing) : returned;
    if (typeof window.setSelectedSkillsForCurrentSession === 'function') {
        window.setSelectedSkillsForCurrentSession(item.skills || []);
    }
    if (window.MyAgentPathPicker
            && typeof window.MyAgentPathPicker.addChatAttachments === 'function') {
        window.MyAgentPathPicker.addChatAttachments(messageInput, item.attachments || []);
    }
    rewriteInputWorkspacePaths();
    persistInputDraft(sid, messageInput.value);
    autoResizeTextarea();
    renderFollowupQueue(sid);
    setSendButtonState();
    messageInput.focus();
}

function findSteerProcessRow(ctx, operationId) {
    var key = String(operationId || '');
    if (!ctx || !key || typeof getProcessBody !== 'function') return null;
    var body = getProcessBody(ctx);
    if (!body || !body.querySelectorAll) return null;
    var rows = body.querySelectorAll('.feed-item[data-steer-operation-id]');
    for (var i = 0; i < rows.length; i += 1) {
        if (String(rows[i].dataset.steerOperationId || '') === key
            || String(rows[i].dataset.steerClientId || '') === key
            || String(rows[i].dataset.steerId || '') === key) return rows[i];
    }
    return null;
}

function commitPendingSteerProcessRow(sessionId, item, serverItem) {
    var sid = String(sessionId || '');
    if (!sid || !item) return null;
    var run = getSessionRunState(sid);
    var ctx = run && run.ctx;
    var row = item.pendingProcessRow && item.pendingProcessRow.isConnected
        ? item.pendingProcessRow
        : findSteerProcessRow(ctx, item.clientId || item.steerId || '');
    var content = String((serverItem && (serverItem.ui_content || serverItem.content)) || item.display || item.text || '');
    if (!row && ctx) {
        row = appendSteerProcessMessage(
            sid, ctx, content, item.clientId || item.steerId || '',
            item.steerMode || (serverItem && serverItem.mode) || 'interrupt', false,
            item.attachments || []
        );
    }
    if (!row) return null;
    var scroller = row.querySelector('.feed-chunk-scroller');
    if (scroller && content.trim()) scroller.textContent = truncateLogTextForUi(content);
    row.dataset.steerCommitted = '1';
    row.removeAttribute('data-steer-pending');
    if (item.clientId) row.dataset.steerClientId = String(item.clientId);
    if (item.steerId) row.dataset.steerId = String(item.steerId);
    item.pendingProcessRow = row;
    return row;
}

function appendSteerProcessMessage(sessionId, ctx, content, operationId, steerMode, pending, attachments) {
    var sid = String(sessionId || '');
    var key = String(operationId || '');
    if (!sid || !ctx || !key) return null;
    var existing = findSteerProcessRow(ctx, key);
    if (existing) {
        if (!pending) {
            if (typeof removeTemporaryStatus === 'function' && (typeof replayingMessages === 'undefined' || !replayingMessages)) removeTemporaryStatus(ctx);
            var existingScroller = existing.querySelector('.feed-chunk-scroller');
            if (existingScroller && String(content || '').trim()) {
                existingScroller.textContent = truncateLogTextForUi(String(content || ''));
            }
            existing.dataset.steerCommitted = '1';
            existing.removeAttribute('data-steer-pending');
        }
        renderDurableAttachmentImages(existing.querySelector('.feed-chunk-scroller') || existing, attachments);
        return existing;
    }
    var scroller = appendLog(ctx, String(content || ''), 'user-steer', sid);
    var row = scroller && scroller.closest ? scroller.closest('.feed-item') : null;
    if (!row) return null;
    row.dataset.steerOperationId = key;
    row.dataset.steerMode = steerMode === 'append' ? 'append' : 'interrupt';
    if (pending) row.dataset.steerPending = '1';
    else row.dataset.steerCommitted = '1';
    renderDurableAttachmentImages(scroller || row, attachments);
    return row;
}

function appendPendingSteerToProcess(sessionId, item) {
    var sid = String(sessionId || '');
    if (!sid || !item || item.steerMode !== 'append') return null;
    var run = getSessionRunState(sid);
    var ctx = run && run.ctx;
    if (!ctx) return null;
    var row = appendSteerProcessMessage(
        sid,
        ctx,
        buildSelectedSkillsDisplayMessage(item.display || item.text || '', item.skills || []),
        item.clientId || item.steerId || '',
        'append',
        true,
        item.attachments || []
    );
    if (row) {
        if (item.clientId) row.dataset.steerClientId = String(item.clientId);
        if (item.steerId) row.dataset.steerId = String(item.steerId);
        item.pendingProcessRow = row;
    }
    return row;
}

function prepareSteerProcessBoundary(ctx, steerMode, operationId) {
    if (!ctx || String(steerMode || 'interrupt') !== 'interrupt') return;
    var key = String(operationId || '');
    if (key && String(ctx.lastInterruptSteerOperationId || '') === key) return;
    // An interrupt starts a new logical ReAct generation, but remains in the
    // same execution-process aggregate.  Generation-aware row keys preserve
    // ordering when react_iter restarts at 1.
    finalizeLlmStreamChunks(ctx);
    finalizeProgressStreamChunks(ctx);
    resetLlmState(ctx);
    ctx.reactGeneration = Math.max(0, Number(ctx.reactGeneration) || 0) + 1;
    if (key) ctx.lastInterruptSteerOperationId = key;
}

function markSteerEventPosition(ctx, eventIndex, runtimeSeq) {
    if (!ctx) return;
    if (Number.isFinite(Number(eventIndex))) {
        ctx.lastUserEventIndex = Math.max(
            Number.isFinite(Number(ctx.lastUserEventIndex)) ? Number(ctx.lastUserEventIndex) : -1,
            Math.floor(Number(eventIndex))
        );
    }
    if (Number.isFinite(Number(runtimeSeq)) && Number(runtimeSeq) > 0) {
        ctx.lastUserRuntimeSeq = Math.floor(Number(runtimeSeq));
    }
}

function removePendingSteerFromProcess(sessionId, item) {
    var sid = String(sessionId || '');
    if (!sid || !item || item.steerMode !== 'append') return;
    var run = getSessionRunState(sid);
    var row = item.pendingProcessRow && item.pendingProcessRow.isConnected
        ? item.pendingProcessRow
        : findSteerProcessRow(run && run.ctx, item.clientId || item.steerId || '');
    if (row && row.dataset.steerPending === '1' && row.dataset.steerCommitted !== '1') row.remove();
}

async function sendSteerMessage(sessionId, text, clientId, selectedSkills, uiContent, steerMode, attachments) {
    if (typeof runtimeLifecycleIsBlocked === 'function' && runtimeLifecycleIsBlocked()) return false;
    var activeRun = getSessionRunState(sessionId);
    var activeInfo = sessionStore.getActiveRunInfo(sessionId);
    var sourceRunId = String((activeInfo && (activeInfo.run_id || activeInfo.runId))
        || (activeRun && activeRun.runId) || '');
    var r = await fetch('/sessions/' + encodeURIComponent(sessionId) + '/steer', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            message: text,
            client_id: clientId || '',
            selected_skills: selectedSkills || [],
            attachments: Array.isArray(attachments) ? attachments : [],
            ui_content: uiContent || text,
            source_run_id: sourceRunId,
            mode: steerMode === 'append' ? 'append' : 'interrupt',
        }),
    });
    var j = await r.json().catch(function () {
        return { ok: false, error: 'steer failed' };
    });
    if (!r.ok || !j.ok) throw new Error((j && j.error) || 'steer failed');
    return j;
}

function sleepMs(ms) {
    return new Promise(function (resolve) {
        setTimeout(resolve, Math.max(0, Number(ms) || 0));
    });
}

async function refreshFollowupRunState(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return;
    try {
        if (typeof reconcileRunStateFromServer === 'function') {
            await reconcileRunStateFromServer({ silent: true });
        }
    } catch (e) { /* ignore */ }
    try {
        scheduleActiveSessionReconnect(sid, { delayMs: 0 });
    } catch (e2) { /* ignore */ }
}

async function cancelSteerMessage(sessionId, item) {
    var r = await fetch('/sessions/' + encodeURIComponent(sessionId) + '/steer', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            steer_id: (item && item.steerId) || '',
            client_id: (item && item.clientId) || '',
        }),
    });
    var j = await r.json().catch(function () {
        return { ok: false, error: 'cancel steer failed' };
    });
    if (!r.ok || !j.ok) throw new Error((j && j.error) || 'cancel steer failed');
    return j;
}

async function fetchSteerStatus(sessionId, item) {
    var steerId = String(item && item.steerId || '');
    if (!sessionId || !steerId) return null;
    var r = await fetch('/sessions/' + encodeURIComponent(sessionId) + '/steer/' + encodeURIComponent(steerId), { cache: 'no-store' });
    var j = await r.json().catch(function () { return null; });
    if (!r.ok || !j || !j.ok) return null;
    return j.item || null;
}

async function recoverSteerForRestart(sessionId, item) {
    var steerId = String(item && item.steerId || '');
    if (!sessionId || !steerId) return null;
    var r = await fetch('/sessions/' + encodeURIComponent(sessionId) + '/steer/' + encodeURIComponent(steerId) + '/recover', {
        method: 'POST',
    });
    var j = await r.json().catch(function () { return null; });
    return r.ok && j && j.ok ? (j.item || null) : null;
}

async function syncFollowupQueueFromServer(sessionId) {
    var sid = String(sessionId || '');
    if (!sid || followupServerSyncInFlight[sid]) return followupServerSyncInFlight[sid] || null;
    followupServerSyncInFlight[sid] = fetch('/sessions/' + encodeURIComponent(sid) + '/steer?include_terminal=true', { cache: 'no-store' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (payload) {
            if (!payload || !payload.ok || !Array.isArray(payload.items)) return;
            var q = getFollowupQueue(sid);
            var pendingIds = new Set();
            payload.items.forEach(function (serverItem, serverIndex) {
                var steerId = String(serverItem.id || '');
                var clientId = String(serverItem.client_id || '');
                var state = String(serverItem.state || 'queued');
                var isTerminal = state === 'consumed' || state === 'cancelled' || state === 'failed';
                if (steerId && !isTerminal) pendingIds.add(steerId);
                var local = q.find(function (entry) {
                    return (steerId && String(entry.steerId || '') === steerId)
                        || (clientId && String(entry.clientId || '') === clientId);
                });
                if (!local && !isTerminal) {
                    local = {
                        id: 'server-' + (steerId || clientId || Date.now()),
                        text: String(serverItem.raw_content || serverItem.content || ''),
                        display: String(serverItem.ui_content || serverItem.content || ''),
                        skills: serverItem.selected_skills || [],
                        attachments: serverItem.attachments || [],
                        order: serverItem.after_turn ? serverIndex : undefined,
                        clientId: clientId,
                        steerId: steerId,
                        createdAt: Math.round(Number(serverItem.created_at || 0) * 1000) || Date.now(),
                        steerMode: String(serverItem.mode || '') === 'append' ? 'append' : 'interrupt',
                    };
                    q.push(local);
                }
                if (!local) return;
                if (state === 'failed' || state === 'cancelled') {
                    var failedIndex = q.indexOf(local);
                    if (failedIndex >= 0) q.splice(failedIndex, 1);
                    returnFollowupToInput(sid, local);
                    return;
                }
                if (state === 'consumed') {
                    if (!serverItem.after_turn) commitPendingSteerProcessRow(sid, local, serverItem);
                    var terminalIndex = q.indexOf(local);
                    if (terminalIndex >= 0) q.splice(terminalIndex, 1);
                    return;
                }
                local.steerId = steerId || local.steerId;
                local.clientId = clientId || local.clientId;
                local.replacementRunId = String(serverItem.replacement_run_id || local.replacementRunId || '');
                local.steerMode = String(serverItem.mode || local.steerMode || '') === 'append' ? 'append' : 'interrupt';
                local.serverQueued = !!serverItem.after_turn;
                if (local.cancelRequested) return;
                if (local.serverQueued) {
                    if (local.status !== 'withdrawing') local.status = state === 'claimed' ? 'accepted' : '';
                    return;
                }
                local.status = state === 'restarting' ? 'restarting' : 'accepted';
                if (local.steerMode === 'append' && (state === 'queued' || state === 'claimed')) {
                    // Rebuild the transient tail anchor after refresh/reattach.
                    // The durable user_steer event will commit this same row.
                    appendPendingSteerToProcess(sid, local);
                }
            });
            for (var i = q.length - 1; i >= 0; i -= 1) {
                var entry = q[i];
                if (entry.steerId && (entry.status === 'accepted' || entry.status === 'restarting') && !pendingIds.has(String(entry.steerId))) {
                    q.splice(i, 1);
                }
            }
            q.sort(function (a, b) {
                var aOrder = Number(a.order);
                var bOrder = Number(b.order);
                var aHas = Number.isFinite(aOrder);
                var bHas = Number.isFinite(bOrder);
                if (aHas && bHas) return aOrder - bOrder;
                if (aHas) return -1;
                if (bHas) return 1;
                return Number(a.createdAt || 0) - Number(b.createdAt || 0);
            });
            persistFollowupQueue(sid);
            renderFollowupQueue(sid);
            q.forEach(function (entry) {
                if (entry && entry.steerId && (entry.status === 'accepted' || entry.status === 'restarting')) {
                    scheduleAcceptedFollowupWatch(sid, entry.id);
                }
            });
        })
        .finally(function () { delete followupServerSyncInFlight[sid]; });
    return followupServerSyncInFlight[sid];
}

function removeConsumedFollowupSteer(sessionId, ev) {
    const sid = String(sessionId || '');
    if (!sid || !ev || (!ev.steer && !ev.queued_followup && !(ev.type === 'user' && ev.operation_id))) return false;
    var steerId = String(ev.steer_id || ev.operation_id || '');
    var clientId = String(ev.client_id || '');
    if (!steerId && !clientId) return false;
    var q = getFollowupQueue(sid);
    var item = q.find(function (entry) {
        return (clientId && String(entry.clientId || '') === clientId)
            || (steerId && String(entry.steerId || '') === steerId);
    });
    if (!item) return false;
    takeFollowupItem(sid, item.id);
    renderFollowupQueue(sid);
    // 只发起一次门禁检查：活跃 run 会直接拦截；若终止事件先到、consumed 后到，
    // 则允许已经结束的这一轮继续 FIFO 队首。
    scheduleFollowupQueueDrain(sid, 0);
    return true;
}

function isFollowupAutoDrainReady(sessionId) {
    var sid = String(sessionId || '');
    return !!sid
        && !(typeof pendingHumanQuestions === 'function' && pendingHumanQuestions(sid).length)
        && !(typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid))
        && !isSessionRunning(sid)
        && !isServerStreamActive(sid)
        && !isSendPipelineLocked(sid)
        && !isFollowupDispatchBusy(sid);
}

function cancelFollowupQueueDrain(sessionId) {
    var sid = String(sessionId || '');
    var existing = sid && followupDrainTimers[sid];
    if (!existing) return;
    clearTimeout(existing.timer);
    delete followupDrainTimers[sid];
}

function scheduleFollowupQueueDrain(sessionId, delayMs) {
    var sid = String(sessionId || '');
    if (!sid) return;
    var delay = Math.max(0, Number(delayMs) || 0);
    var dueAt = Date.now() + delay;
    var existing = followupDrainTimers[sid];
    if (existing && existing.dueAt <= dueAt) return;
    if (existing) clearTimeout(existing.timer);
    var timer = setTimeout(function () {
        var current = followupDrainTimers[sid];
        if (!current || current.timer !== timer) return;
        delete followupDrainTimers[sid];
        drainFollowupQueue(sid);
    }, delay);
    followupDrainTimers[sid] = { timer: timer, dueAt: dueAt };
}

function drainFollowupQueue(sessionId) {
    var sid = String(sessionId || '');
    if (!sid) return;
    if (!isFollowupAutoDrainReady(sid)) {
        // 活跃 run 会在自己的终止边界重新启动 drain；这里只重试瞬时的锁/dispatcher 竞争。
        if ((typeof pendingHumanQuestions === 'function' && pendingHumanQuestions(sid).length)
            || isSessionRunning(sid)
            || isServerStreamActive(sid)
            || (typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid))) return;
        scheduleFollowupQueueDrain(sid, 120);
        return;
    }
    var q = getFollowupQueue(sid);
    if (!q.length) { renderFollowupQueue(sid); return; }
    var item = q[0];
    if (!item || item.status) { renderFollowupQueue(sid); return; }
    // 一个终止边界最多尝试一条。失败后 sendFollowupNow 会恢复 pending；
    // 不在这里循环重试，避免网络错误造成请求风暴或重复执行。
    void Promise.resolve(sendFollowupNow(item.id, sid, { autoAfterRun: true }))
        .catch(function (error) {
            console.error('follow-up auto-drain failed:', error);
        });
}

function markFollowupQueueManualOnly(sessionId) {
    var sid = String(sessionId || '');
    if (!sid) return;
    cancelFollowupQueueDrain(sid);
    var q = getFollowupQueue(sid);
    q.forEach(function (item) {
        if (item) item.awaitingRunEnd = false;
    });
    persistFollowupQueue(sid);
    renderFollowupQueue(sid);
}

/**
 * 终止边界解除「等本轮结束」限制。
 * deferUntilRunEnd 只在有待回答问题入队时置真，此前没有任何清除路径：
 * 该问题解决后条目仍带着这个标记，而「立即发送」在 run 仍被判为活跃时
 * 会因它被禁用，表现为点了没反应、消息一直停在 pending。
 * 有未回答问题时保持限制，其余情况在 run 结束时放开。
 */
function releaseFollowupRunEndDeferral(sessionId) {
    var sid = String(sessionId || '');
    if (!sid) return;
    if (typeof pendingHumanQuestions === 'function' && pendingHumanQuestions(sid).length) return;
    var q = getFollowupQueue(sid);
    var changed = false;
    q.forEach(function (item) {
        if (!item) return;
        if (item.deferUntilRunEnd) {
            item.deferUntilRunEnd = false;
            changed = true;
        }
        if (item.deferForHumanQuestion) {
            item.deferForHumanQuestion = false;
            changed = true;
        }
    });
    if (!changed) return;
    persistFollowupQueue(sid);
    renderFollowupQueue(sid);
}

function recoverFollowupQueueDrainsFromSessionSnapshot(previousActiveIds, currentActiveIds) {
    var previous = previousActiveIds instanceof Set ? previousActiveIds : new Set(previousActiveIds || []);
    var current = currentActiveIds instanceof Set ? currentActiveIds : new Set(currentActiveIds || []);
    var candidates = new Set();
    previous.forEach(function (sid) {
        sid = String(sid || '');
        if (sid && !current.has(sid)) candidates.add(sid);
    });
    if (!followupSnapshotRecoveryInitialized) {
        followupSnapshotRecoveryInitialized = true;
        try {
            for (var i = 0; i < localStorage.length; i += 1) {
                var key = String(localStorage.key(i) || '');
                if (key.indexOf(LS_FOLLOWUP_QUEUE_PREFIX) !== 0) continue;
                var sid = key.slice(LS_FOLLOWUP_QUEUE_PREFIX.length);
                if (sid && !current.has(sid)) candidates.add(sid);
            }
        } catch (e) { /* localStorage may be unavailable */ }
    }
    candidates.forEach(function (sid) {
        if (current.has(sid)
            || (typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid))) return;
        var q = getFollowupQueue(sid);
        var hasDeferred = q.some(function (item) {
            return item && (item.deferUntilRunEnd || item.deferForHumanQuestion);
        });
        var waiting = q.some(function (item) {
            return item && !item.status && item.awaitingRunEnd !== false;
        });
        if (!waiting && !hasDeferred) return;
        void Promise.resolve(syncFollowupQueueFromServer(sid)).then(function () {
            if (!isSessionRunning(sid) && !isServerStreamActive(sid)) {
                releaseFollowupRunEndDeferral(sid);
                if (waiting) scheduleFollowupQueueDrain(sid, 0);
            }
        }).catch(function (error) {
            console.warn('background follow-up reconciliation failed', error);
        });
    });
}

function scheduleAcceptedFollowupWatch(sid, itemId) {
    var watchKey = String(sid || '') + ':' + String(itemId || '');
    if (followupWatchTimers[watchKey]) return;
    followupWatchTimers[watchKey] = setTimeout(function () {
        delete followupWatchTimers[watchKey];
        var queued = getFollowupQueue(sid).find(function (entry) {
            return String(entry.id) === String(itemId);
        });
        if (!queued || !['submitting', 'sending', 'accepted', 'restarting'].includes(String(queued.status || ''))) return;
        if (queued.serverQueued) {
            void syncFollowupQueueFromServer(sid);
            return;
        }
        // Recovery can start a replacement /chat, so it participates in the
        // same per-session dispatcher as manual and automatic sends.
        void withFollowupDispatch(sid, async function () {
            await refreshFollowupRunState(sid);
            var latest = getFollowupQueue(sid).find(function (entry) {
                return String(entry.id) === String(itemId);
            });
            if (!latest || latest.cancelRequested) return;
            var serverItem = latest.steerId ? await fetchSteerStatus(sid, latest) : null;
            // A request may have reached the server immediately before refresh,
            // leaving only client_id locally. Reconcile first, then resolve the
            // authoritative steer state without creating another operation.
            if (!serverItem && latest.clientId) {
                await syncFollowupQueueFromServer(sid);
                latest = getFollowupQueue(sid).find(function (entry) {
                    return String(entry.id) === String(itemId);
                });
                if (!latest) return;
                if (latest.steerId) serverItem = await fetchSteerStatus(sid, latest);
            }
            if (latest.cancelRequested) return;
            var serverState = String(serverItem && serverItem.state || '');
            if (latest.steerMode === 'append'
                && (serverState === 'queued' || serverState === 'claimed')) {
                appendPendingSteerToProcess(sid, latest);
            }
            if (serverState === 'consumed') {
                commitPendingSteerProcessRow(sid, latest, serverItem);
                takeFollowupItem(sid, itemId);
                renderFollowupQueue(sid);
                refreshPendingFollowupQueue(sid);
                scheduleFollowupQueueDrain(sid, 0);
                return;
            }
            if (serverState === 'cancelled' || serverState === 'failed') {
                var failed = takeFollowupItem(sid, itemId);
                if (failed) returnFollowupToInput(sid, failed);
                return;
            }
            if (!serverItem && (latest.status === 'submitting' || latest.status === 'sending')) {
                if (latest.steerInFlight || isSessionRunning(sid) || isServerStreamActive(sid) || isSendPipelineLocked(sid)) {
                    scheduleAcceptedFollowupWatch(sid, itemId);
                    return;
                }
                // No local activity and no authoritative server operation: the
                // previous attempt was orphaned. Restore a durable pending row.
                latest.status = '';
                persistFollowupQueue(sid);
                renderFollowupQueue(sid);
                refreshPendingFollowupQueue(sid);
                return;
            }
            if (['queued', 'interrupting', 'claimed', 'deferred'].includes(serverState) && !isSessionRunning(sid) && !isServerStreamActive(sid)) {
                var recovered = await recoverSteerForRestart(sid, latest);
                if (latest.cancelRequested) return;
                if (recovered && recovered.state === 'restarting') {
                    latest.status = 'restarting';
                    latest.replacementRunId = String(recovered.replacement_run_id || '');
                    persistFollowupQueue(sid);
                    renderFollowupQueue(sid);
                }
                scheduleAcceptedFollowupWatch(sid, itemId);
                return;
            }
            if (serverState === 'restarting' && isSubagentComposerSession(sid)) {
                // The server owns the child lifecycle. It will requeue a stale
                // takeover while task() is still running, or keep restarting
                // only after that task has actually ended.
                var childRecovery = await recoverSteerForRestart(sid, latest);
                if (latest.cancelRequested) return;
                if (childRecovery && childRecovery.state !== 'restarting') {
                    latest.status = 'accepted';
                    latest.replacementRunId = '';
                    persistFollowupQueue(sid);
                    renderFollowupQueue(sid);
                    scheduleAcceptedFollowupWatch(sid, itemId);
                    return;
                }
            }
            if (serverState === 'restarting' && !isSessionRunning(sid) && !isServerStreamActive(sid) && !latest.restartRecoveryAttempted) {
                latest.restartRecoveryAttempted = true;
                latest.replacementRunId = String(serverItem && serverItem.replacement_run_id || latest.replacementRunId || '');
                persistFollowupQueue(sid);
                var restarted = await startFollowupChat({
                    message: latest.text,
                    displayMessage: latest.display || latest.text,
                    selectedSkills: latest.skills || [],
                    attachments: latest.attachments || [],
                    fromQueue: true,
                    sessionId: sid,
                    forceStart: true,
                    preserveInput: true,
                    asSteer: true,
                    steerId: latest.steerId,
                    steerClientId: latest.clientId,
                    steerMode: latest.steerMode,
                    clientRunId: latest.replacementRunId,
                });
                if (restarted) {
                    takeFollowupItem(sid, itemId);
                    renderFollowupQueue(sid);
                } else {
                    latest.restartRecoveryAttempted = false;
                    persistFollowupQueue(sid);
                    scheduleAcceptedFollowupWatch(sid, itemId);
                }
                return;
            }
            if (isSessionRunning(sid) || isServerStreamActive(sid)) {
                scheduleActiveSessionReconnect(sid, { delayMs: 0 });
                scheduleActiveSessionReconnect(sid, { delayMs: 1200 });
            }
            scheduleAcceptedFollowupWatch(sid, itemId);
        }).catch(function () {
            scheduleAcceptedFollowupWatch(sid, itemId);
        });
    }, 1200);
}

async function ensureQueuedFollowupRegistered(sid, item) {
    if (item.serverQueued && item.steerId) return true;
    item.clientId = item.clientId || ('followup-' + item.id + '-' + Date.now() + '-' + Math.random().toString(36).slice(2));
    persistFollowupQueue(sid);
    var response = await fetch('/sessions/' + encodeURIComponent(sid) + '/followup_queue', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({items: [{client_id: item.clientId, message: item.text,
            ui_content: item.display || item.text, selected_skills: item.skills || [],
            attachments: item.attachments || [], mode: item.steerMode}]}),
    });
    var payload = await response.json();
    if (!response.ok || !payload.ok) throw new Error(payload.error || 'queue registration failed');
    var operation = payload.items && payload.items[0];
    if (!operation) throw new Error('queue operation missing');
    if (operation.state === 'consumed') {
        takeFollowupItem(sid, item.id);
        renderFollowupQueue(sid);
        scheduleFollowupQueueDrain(sid, 0);
        return false;
    }
    item.steerId = String(operation.id || '');
    item.serverQueued = !!operation.after_turn;
    persistFollowupQueue(sid);
    return item.serverQueued && operation.state === 'queued';
}

// Resolve as soon as /chat has been accepted and its SSE stream is ready. The
// long-running sendMessage promise continues consuming the stream in the
// background, while the dispatcher is released for genuine in-run steers.
function startFollowupChat(options) {
    return new Promise(function (resolve) {
        var settled = false;
        var finish = function (started) {
            if (settled) return;
            settled = true;
            resolve(!!started);
        };
        var opts = Object.assign({}, options || {});
        var priorStarted = opts.onRunStarted;
        opts.onRunStarted = function (info) {
            if (typeof priorStarted === 'function') {
                try { priorStarted(info); } catch (e) { /* callback is observational */ }
            }
            finish(true);
        };
        var completion;
        try {
            completion = Promise.resolve(sendMessage(opts));
        } catch (e) {
            finish(false);
            return;
        }
        completion.then(function (result) {
            finish(result === true);
        }, function () {
            finish(false);
        });
    });
}

function isFollowupAutoDispatchSuperseded(sessionId, dispatchEpoch) {
    var sid = String(sessionId || '');
    if (!sid || dispatchEpoch == null) return false;
    return Number(followupManualDispatchEpochBySession[sid] || 0) !== Number(dispatchEpoch);
}

async function isSessionAutoResumePending(sessionId, allowPaused) {
    var sid = String(sessionId || '');
    if (!sid) return true;
    if (sid === String(currentSessionId || '')
        && typeof suppressTocDuringSessionLoad !== 'undefined' && suppressTocDuringSessionLoad) {
        scheduleFollowupQueueDrain(sid, 1000);
        return true;
    }
    try {
        var response = await fetch('/sessions/' + encodeURIComponent(sid), { cache: 'no-store' });
        if (!response.ok) throw new Error('session state unavailable');
        var detail = await response.json();
        if (!detail || !detail.queued_followup_state) throw new Error('queue start state unavailable');
        if (detail.react_auto_resume && typeof maybeAutoResumeInterruptedReact === 'function') {
            maybeAutoResumeInterruptedReact(sid, detail);
        }
        if (detail.queued_followup_state === 'recovering') {
            // Recovery belongs to the server for every session, including
            // background sessions and orphans not reconciled into interrupted yet.
            if (typeof requestServerOwnedReactRecovery === 'function') requestServerOwnedReactRecovery(sid);
            if (sid === String(currentSessionId || '') && typeof observeServerOwnedReactRecovery === 'function') {
                observeServerOwnedReactRecovery(sid);
            }
        }
        if (allowPaused && detail.queued_followup_state === 'paused'
            && detail.pending_human_interactions && Number(detail.pending_human_interactions.total) === 0
            && !detail.run_active && !detail.stream_active && !detail.react_auto_resume) return false;
        if (detail.run_active || detail.stream_active || detail.react_auto_resume
            || detail.queued_followup_state !== 'ready') {
            if (detail.run_active || detail.stream_active
                || ['busy', 'recovering', 'unknown'].includes(detail.queued_followup_state)) {
                scheduleFollowupQueueDrain(sid, 1000);
            }
            return true;
        }
        return false;
    } catch (e) {
        // A failed read proves neither completion nor permission to send.
        scheduleFollowupQueueDrain(sid, 1000);
        return true;
    }
}

async function sendQueuedFollowupAsChat(sessionId, item, itemId, dispatchEpoch, manualStart) {
    if (typeof runtimeLifecycleIsBlocked === 'function' && runtimeLifecycleIsBlocked()) return false;
    var sid = String(sessionId || '');
    if (!sid || !item) return false;
    if (isFollowupAutoDispatchSuperseded(sid, dispatchEpoch)) return false;
    if (isSessionRunning(sid) || isServerStreamActive(sid)) {
        item.awaitingRunEnd = true;
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        return false;
    }
    if (await isSessionAutoResumePending(sid, manualStart)) {
        // A process-restarted session must resume its previous run before any
        // queued follow-up may start a new ordinary /chat turn.
        item.awaitingRunEnd = true;
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        return false;
    }
    if (item.cancelRequested) return false;
    var previousAwaitingRunEnd = item.awaitingRunEnd;
    item.awaitingRunEnd = false;
    item.status = 'sending';
    persistFollowupQueue(sid);
    renderFollowupQueue(sid);
    var started = false;
    try {
        var lockReady = await waitForSendPipelineIdle(sid, 4000);
        if (item.cancelRequested) return false;
        if (isFollowupAutoDispatchSuperseded(sid, dispatchEpoch)) {
            item.status = '';
            item.awaitingRunEnd = previousAwaitingRunEnd;
            persistFollowupQueue(sid);
            renderFollowupQueue(sid);
            return false;
        }
        if (!lockReady || isSendPipelineLocked(sid)) {
            item.status = '';
            item.awaitingRunEnd = true;
            persistFollowupQueue(sid);
            renderFollowupQueue(sid);
            scheduleFollowupQueueDrain(sid, 120);
            return false;
        }
        if (typeof ensureQueuedFollowupRegistered === 'function' && !await ensureQueuedFollowupRegistered(sid, item)) {
            item.status = '';
            persistFollowupQueue(sid);
            return false;
        }
        // Registration and lock waits can overlap recovery. Revalidate after
        // those awaits, then let /chat enforce the same durable boundary.
        if (await isSessionAutoResumePending(sid, manualStart)
            || item.cancelRequested
            || isSessionRunning(sid) || isServerStreamActive(sid)
            || (typeof pendingHumanQuestions === 'function' && pendingHumanQuestions(sid).length)
            || (!manualStart && typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid))
            || isFollowupAutoDispatchSuperseded(sid, dispatchEpoch)) {
            item.awaitingRunEnd = true;
            return false;
        }
        started = await startFollowupChat({
            message: item.text,
            displayMessage: item.display || item.text,
            selectedSkills: item.skills || [],
            attachments: item.attachments || [],
            fromQueue: true,
            sessionId: sid,
            forceStart: false,
            queuedFollowup: !!item.serverQueued,
            manualQueuedFollowup: !!manualStart,
            steerId: item.serverQueued ? item.steerId : '',
        });
        if (started) {
            takeFollowupItem(sid, itemId);
            renderFollowupQueue(sid);
            return true;
        }
        // If recovery won the final race at /chat, keep the operation pending
        // and wait for its completed turn rather than dropping the queue entry.
        await isSessionAutoResumePending(sid, manualStart);
        return false;
    } finally {
        if (!started && !item.cancelRequested) {
            item.status = '';
            if (!isFollowupAutoDispatchSuperseded(sid, dispatchEpoch)) item.awaitingRunEnd = true;
            persistFollowupQueue(sid);
            renderFollowupQueue(sid);
        }
    }
}

async function sendFollowupNowImpl(itemId, sessionId, options) {
    options = options || {};
    const followupTimingStartedAt = nowPipelineMs();
    const followupTimingCtx = {
        label: 'client_followup_step_timing',
        sessionId: sessionId || currentSessionId || '',
        runId: '',
        mode: 'followup',
        startedAt: followupTimingStartedAt
    };
    let _followupStepStart = followupTimingStartedAt;
    const sid = String(sessionId || currentSessionId || '');
    if (!sid) return;
    followupTimingCtx.sessionId = sid;
    var q = getFollowupQueue(sid);
    var idx = q.findIndex(function (item) { return String(item.id) === String(itemId); });
    if (idx < 0) return;
    const item = q[idx];
    if (!item) return;
    if ((typeof pendingHumanQuestions === 'function' && pendingHumanQuestions(sid).length)
        || (item.deferUntilRunEnd && (isSessionRunning(sid) || isServerStreamActive(sid)))) {
        item.awaitingRunEnd = true;
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        return false;
    }
    item.steerMode = item.steerMode === 'append' ? 'append' : 'interrupt';
    followupTimingCtx.mode = 'followup_' + item.steerMode;
    if (idx !== 0) {
        var moved = q.splice(idx, 1)[0];
        q.unshift(moved);
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        idx = 0;
    }
    if (['submitting', 'sending', 'accepted', 'restarting', 'sent', 'withdrawing'].includes(String(item.status || ''))) {
        return;
    }
    if (options.autoAfterRun) {
        return sendQueuedFollowupAsChat(sid, item, itemId, options.autoDispatchEpoch);
    }
    if (item.serverQueued && !isSessionRunning(sid) && !isServerStreamActive(sid)) {
        return sendQueuedFollowupAsChat(sid, item, itemId, options.autoDispatchEpoch, options.manual === true);
    }
    item.awaitingRunEnd = false;
    item.clientId = item.clientId || ('followup-' + item.id + '-' + Date.now());
    item.status = 'submitting';
    persistFollowupQueue(sid);
    renderFollowupQueue(sid);
    reportClientPipelineStep(followupTimingCtx, 'followup_prepare_item', _followupStepStart, {
        itemId: itemId,
        running: isSessionRunning(sid)
    });
    try {
        _followupStepStart = nowPipelineMs();
        item.steerInFlight = true;
        var steerResult = await sendSteerMessage(
            sid,
            item.text,
            item.clientId,
            item.skills || [],
            item.display || item.text,
            item.steerMode,
            item.attachments || []
        );
        item.steerInFlight = false;
        item.steerId = steerResult && steerResult.item && steerResult.item.id ? String(steerResult.item.id) : item.steerId || '';
        item.serverQueued = !!(steerResult && steerResult.item && steerResult.item.after_turn);
        if (steerResult && steerResult.item && steerResult.item.mode) {
            item.steerMode = String(steerResult.item.mode) === 'append' ? 'append' : 'interrupt';
        }
        reportClientPipelineStep(followupTimingCtx, 'followup_send_steer', _followupStepStart, {
            restart: !!(steerResult && steerResult.restart),
            steerId: item.steerId || ''
        });
        if (item.cancelRequested) return;
        if (steerResult && steerResult.restart && isMyAgentFeatureEnabled('followupRestart', false)) {
            _followupStepStart = nowPipelineMs();
            var previousRun = getSessionRunState(sid);
            if (previousRun) abortSessionRun(sid, 'followup-restart');
            markSessionRunInactive(sid);
            // The server has created a durable replacement operation, but the
            // replacement /chat has not started yet. Keep it persisted and
            // watcher-visible until the new stream is actually accepted.
            item.status = 'restarting';
            item.replacementRunId = String(steerResult.replacement_run_id || '');
            persistFollowupQueue(sid);
            renderFollowupQueue(sid);
            setSendButtonState();
            syncSessionListIndicatorClasses();
            reportClientPipelineStep(followupTimingCtx, 'followup_restart_takeover', _followupStepStart, {
                hadPreviousRun: !!previousRun
            });
            var restartLockReady = await waitForSendPipelineIdle(sid, 4000);
            if (item.cancelRequested) return;
            if (!restartLockReady || isSendPipelineLocked(sid)) {
                appendLogVisible('追问接管已保留，等待发送通道释放。', 'error-log');
                scheduleAcceptedFollowupWatch(sid, itemId);
                return;
            }
            var restartStarted = await startFollowupChat({
                message: item.text,
                displayMessage: item.display || item.text,
                selectedSkills: item.skills || [],
                attachments: item.attachments || [],
                fromQueue: true,
                sessionId: sid,
                forceStart: true,
                preserveInput: true,
                asSteer: true,
                steerId: item.steerId,
                steerClientId: item.clientId,
                steerMode: item.steerMode,
                clientRunId: String(steerResult.replacement_run_id || ''),
            });
            if (restartStarted) {
                takeFollowupItem(sid, itemId);
                renderFollowupQueue(sid);
            } else {
                item.restartRecoveryAttempted = false;
                persistFollowupQueue(sid);
                renderFollowupQueue(sid);
                scheduleAcceptedFollowupWatch(sid, itemId);
            }
            return;
        }
        item.status = 'accepted';
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        if (item.steerMode === 'append') {
            appendPendingSteerToProcess(sid, item);
        }
        reportClientPipelineStep(followupTimingCtx, 'followup_accepted_by_running_agent', followupTimingStartedAt, {
            steerId: item.steerId || ''
        });
        scheduleAcceptedFollowupWatch(sid, itemId);
        return;
    } catch (e) {
        reportClientPipelineStep(followupTimingCtx, 'followup_steer_error', _followupStepStart, {
            error: (e && e.message) ? String(e.message) : String(e)
        });
        item.steerInFlight = false;
        if (item.cancelRequested) return;
        var msg = (e && e.message) ? String(e.message) : String(e);
        var canFallbackToChat = /session is not running/i.test(msg);
        if (canFallbackToChat && !item.steerRetryAfterSync) {
            item.steerRetryAfterSync = true;
            item.status = 'submitting';
            persistFollowupQueue(sid);
            renderFollowupQueue(sid);
            await refreshFollowupRunState(sid);
            await sleepMs(250);
            if (item.cancelRequested) return;
            if (isSessionRunning(sid) || isServerStreamActive(sid)) {
                try {
                    item.steerInFlight = true;
                    var retrySteerResult = await sendSteerMessage(
                        sid,
                        item.text,
                        item.clientId,
                        item.skills || [],
                        item.display || item.text,
                        item.steerMode,
                        item.attachments || []
                    );
                    item.steerInFlight = false;
                    item.steerId = retrySteerResult && retrySteerResult.item && retrySteerResult.item.id ? String(retrySteerResult.item.id) : item.steerId || '';
                    item.serverQueued = !!(retrySteerResult && retrySteerResult.item && retrySteerResult.item.after_turn);
                    if (item.cancelRequested) return;
                    if (retrySteerResult && retrySteerResult.item && retrySteerResult.item.mode) {
                        item.steerMode = String(retrySteerResult.item.mode) === 'append' ? 'append' : 'interrupt';
                    }
                    item.status = 'accepted';
                    persistFollowupQueue(sid);
                    renderFollowupQueue(sid);
                    if (item.steerMode === 'append') {
                        appendPendingSteerToProcess(sid, item);
                    }
                    reportClientPipelineStep(followupTimingCtx, 'followup_steer_retry_after_sync', _followupStepStart, {
                        steerId: item.steerId || ''
                    });
                    scheduleAcceptedFollowupWatch(sid, itemId);
                    return;
                } catch (retryError) {
                    item.steerInFlight = false;
                    if (item.cancelRequested) return;
                    msg = (retryError && retryError.message) ? String(retryError.message) : String(retryError);
                    canFallbackToChat = /session is not running/i.test(msg);
                }
            }
        }
        if (!canFallbackToChat) {
            await syncFollowupQueueFromServer(sid);
            var reconciled = getFollowupQueue(sid).find(function (entry) {
                return String(entry.id) === String(item.id);
            });
            if (reconciled && reconciled.steerId && (reconciled.status === 'accepted' || reconciled.status === 'restarting')) {
                scheduleAcceptedFollowupWatch(sid, itemId);
                return;
            }
            if (item.cancelRequested) return;
            item.status = '';
            persistFollowupQueue(sid);
            renderFollowupQueue(sid);
            appendLogVisible('追问插入失败: ' + msg, 'error-log');
            return;
        }
    }
    markSessionRunInactive(sid);
    if (typeof sessionStore !== 'undefined') sessionStore.setStreamActive(sid, false);
    // 降级 /chat 前必须等待发送锁释放，否则 sendMessage 会因锁未释放而静默返回，
    // 随后定时器无条件删除条目 → 表现为「点了立即发送却没反应」「发送后内容被删」。
    var lockAcquired = await waitForSendPipelineIdle(sid, 4000);
    if (item.cancelRequested) return;
    if (!lockAcquired || isSendPipelineLocked(sid)) {
        // 锁迟迟未释放：恢复为 pending，交由后续 drain 或手动重试，绝不删除。
        item.status = '';
        item.steerInFlight = false;
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        appendLogVisible('追问暂未发出（发送通道繁忙），已保留待重试: ' + msg, 'error-log');
        refreshPendingFollowupQueue(sid);
        return;
    }
    if (await isSessionAutoResumePending(sid)) {
        item.status = '';
        item.steerInFlight = false;
        item.awaitingRunEnd = true;
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        return;
    }
    if (item.cancelRequested) return;
    item.status = 'sending';
    persistFollowupQueue(sid);
    renderFollowupQueue(sid);
    reportClientPipelineStep(followupTimingCtx, 'followup_fallback_to_chat', followupTimingStartedAt);
    var chatStarted = await startFollowupChat({
        message: item.text,
        displayMessage: item.display || item.text,
        selectedSkills: item.skills || [],
        attachments: item.attachments || [],
        fromQueue: true,
        sessionId: sid,
        forceStart: true,
    });
    if (chatStarted) {
        // /chat 已成功开跑，追问作为普通用户轮次发出，删除队列项。
        takeFollowupItem(sid, itemId);
        renderFollowupQueue(sid);
    } else {
        // /chat 未真正开跑：恢复为 pending，保留条目，交由 drain 重试。
        item.status = '';
        item.steerInFlight = false;
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
        appendLogVisible('追问降级发送未成功，已保留待重试: ' + msg, 'error-log');
        refreshPendingFollowupQueue(sid);
    }
    return;
}

/* 会话级互斥：所有显式立即发送共用同一 dispatcher 链，防止并发 steer 竞争。 */
async function sendFollowupNow(itemId, sessionId, options) {
    options = options || {};
    const sid = String(sessionId || currentSessionId || '');
    if (!sid) return;
    var dispatchOptions = Object.assign({}, options);
    var observedManualEpoch = Number(followupManualDispatchEpochBySession[sid] || 0);
    if (options.manual) {
        recentComposerQueuedFollowup = null;
        observedManualEpoch += 1;
        followupManualDispatchEpochBySession[sid] = observedManualEpoch;
        cancelFollowupQueueDrain(sid);
        var q = getFollowupQueue(sid);
        var idx = q.findIndex(function (item) { return String(item.id) === String(itemId); });
        if (idx < 0) return;
        if (idx > 0) q.unshift(q.splice(idx, 1)[0]);
        q[0].awaitingRunEnd = false;
        persistFollowupQueue(sid);
        renderFollowupQueue(sid);
    }
    dispatchOptions.autoDispatchEpoch = observedManualEpoch;
    return withFollowupDispatch(sid, function () {
        if (dispatchOptions.autoAfterRun
            && isFollowupAutoDispatchSuperseded(sid, dispatchOptions.autoDispatchEpoch)) return false;
        return sendFollowupNowImpl(itemId, sid, dispatchOptions);
    });
}

async function sendMessage(options) {
    if (typeof runtimeLifecycleIsBlocked === 'function' && runtimeLifecycleIsBlocked()) {
        renderRuntimeLifecycle();
        return;
    }
    options = options || {};
    if (!options.fromQueue && !options.fromInlineRewrite && isChatFileUploadBusy()) return;
    const clientPipelineStartedAt = nowPipelineMs();
    let clientTimingCtx = {
        label: 'client_send_pipeline_step_timing',
        sessionId: options.sessionId || currentSessionId || '',
        runId: '',
        mode: options.asSteer ? 'followup_steer' : (options.fromQueue ? 'followup_queue' : (options.fromInlineRewrite ? 'inline_rewrite' : 'chat')),
        startedAt: clientPipelineStartedAt
    };
    let _clientStepStart = clientPipelineStartedAt;
    /* 立即快照「提交会话」：之后所有 await 都不能改变它，避免用户在 await 空隙切走后消息发到新会话。
       关键不变式：runSessionId === submitSessionId 全程恒等。 */
    const submitSessionIdInitial = options.sessionId || currentSessionId;
    if (!options.fromQueue && !options.fromInlineRewrite) rewriteInputWorkspacePaths();
    const visibleMessage = options.message != null ? String(options.message) : messageInput.value;
    /* fromQueue 的文本在入队时已展开为真实路径；fromInlineRewrite 仍要过一遍标签展开，
       否则改写编辑器里沿用的 @基名 会被原样发出（路径被吞）。 */
    const rawMessage = options.fromQueue ? visibleMessage : expandInputPathTokens(visibleMessage);
    if (!hasSendableText(rawMessage)) return;
    if ((isSessionRunning(submitSessionIdInitial)
        || (options.queuedFollowup && isServerStreamActive(submitSessionIdInitial))) && !options.forceStart) return;
    /* 在任何异步检查和可消费 UI 状态之前上锁，所有发送入口共享同一会话互斥。 */
    _clientStepStart = nowPipelineMs();
    const sendPipelineLock = acquireSendPipelineLock(submitSessionIdInitial);
    if (!sendPipelineLock) return;
    let submittedRunCtx = null;
    let submittedRunSessionId = submitSessionIdInitial;
    let optimisticRunState = null;
    try {
    messageLoadEpoch += 1;
    reportClientPipelineStep(clientTimingCtx, 'acquire_send_lock', _clientStepStart);
    if (options.forceStart && submitSessionIdInitial) {
        var previousRun = getSessionRunState(submitSessionIdInitial);
        if (previousRun) abortSessionRun(submitSessionIdInitial, 'followup-restart');
    }
    if (submitSessionIdInitial && typeof ensureLatestHistoryTailForLiveAppend === 'function') {
        var sendTailReady = await ensureLatestHistoryTailForLiveAppend(submitSessionIdInitial);
        if (!sendTailReady) {
            showUiAlert({
                title: '无法发送',
                message: '当前页面正在查看较早历史，且未能恢复最新历史尾部。请重试。',
                variant: 'error'
            });
            return;
        }
    }
    var selectedSkillsForRun = [];
    var consumeSelectedSkillsAfterLock = false;
    if (Array.isArray(options.selectedSkills)) {
        selectedSkillsForRun = options.selectedSkills.map(function (skill) { return String(skill || '').trim(); }).filter(Boolean);
    } else if (!options.fromQueue && !options.fromInlineRewrite && typeof window.consumeSelectedSkillsForSend === 'function') {
        consumeSelectedSkillsAfterLock = true;
    }

    if (consumeSelectedSkillsAfterLock) {
        try {
            selectedSkillsForRun = window.consumeSelectedSkillsForSend();
        } catch (e) {
            selectedSkillsForRun = [];
        }
    }
    var uiBaseMessage = options.displayMessage != null ? String(options.displayMessage) : rawMessage;
    var displayMessage = buildSelectedSkillsDisplayMessage(uiBaseMessage, selectedSkillsForRun);
    reportClientPipelineStep(clientTimingCtx, 'preflight_checks', _clientStepStart, {
        forceStart: !!options.forceStart,
        fromQueue: !!options.fromQueue,
        fromInlineRewrite: !!options.fromInlineRewrite,
        asSteer: !!options.asSteer
    });
    _clientStepStart = nowPipelineMs();
    const clientRunId = options.clientRunId || ((window.crypto && window.crypto.randomUUID)
        ? window.crypto.randomUUID()
        : ('run-' + Date.now() + '-' + Math.random().toString(16).slice(2)));
    clientTimingCtx.runId = clientRunId;
    const ac = new AbortController();
    optimisticRunState = {
        controller: ac,
        ctx: null,
        runId: clientRunId,
        optimistic: true,
        submitted: false,
        suppressFollowupButton: true
    };
    // Publish before rewrite truncation, session creation, event-count reads,
    // or any other network await so every send path flips in the same frame.
    if (submitSessionIdInitial) {
        if (typeof clearSessionStreamStopSuppress === 'function') clearSessionStreamStopSuppress(submitSessionIdInitial);
        // A new foreground turn acknowledges the previous completion. Queued
        // turns intentionally keep it so the sidebar can show completed work
        // while the next queued turn is running.
        if (!options.fromQueue) clearSessionUnreadState(submitSessionIdInitial);
        setSessionRunState(submitSessionIdInitial, optimisticRunState);
    } else {
        optimisticNewSessionRun = optimisticRunState;
    }
    setSendButtonState();
    syncSessionListIndicatorClasses();
    reportClientPipelineStep(clientTimingCtx, 'publish_optimistic_run_state', _clientStepStart);
    if (pendingRewriteTruncate && pendingRewriteTruncate.sessionId === submitSessionIdInitial) {
        _clientStepStart = nowPipelineMs();
        const pendingRewrite = pendingRewriteTruncate;
        const truncated = await processRewriteTruncateAsync(pendingRewrite);
        reportClientPipelineStep(clientTimingCtx, 'pending_rewrite_truncate', _clientStepStart, { ok: !!truncated });
        if (!truncated) {
            pendingRewriteTruncate = null;
            return;
        }
        pendingRewriteTruncate = null;
        uiEventCountCache.updateFromServer(submitSessionIdInitial, pendingRewrite.before);
        if (ac.signal.aborted) return;
    }
    hideRewriteUndoToast();

    const userSentAt = new Date().toISOString();

    let submitSessionId = submitSessionIdInitial;
    if (!submitSessionId) {
        _clientStepStart = nowPipelineMs();
        submitSessionId = await materializeNewSession();
        clientTimingCtx.sessionId = submitSessionId || clientTimingCtx.sessionId;
        reportClientPipelineStep(clientTimingCtx, 'materialize_new_session', _clientStepStart, { ok: !!submitSessionId });
        if (!submitSessionId) return;
        if (!transferSendPipelineLock(sendPipelineLock, submitSessionId)) return;
        if (ac.signal.aborted) return;
        if (optimisticNewSessionRun === optimisticRunState) optimisticNewSessionRun = null;
        setSessionRunState(submitSessionId, optimisticRunState);
        setSendButtonState();
        syncSessionListIndicatorClasses();
    }
    clientTimingCtx.sessionId = submitSessionId || clientTimingCtx.sessionId;
    const runSessionId = submitSessionId;
    submittedRunSessionId = runSessionId;
    if (typeof clearSessionStreamStopSuppress === 'function') clearSessionStreamStopSuppress(runSessionId);
    reportClientPipelineStep(clientTimingCtx, 'prepare_client_run_id', _clientStepStart);
    _clientStepStart = nowPipelineMs();
    let preCount = await getUiEventCount(submitSessionId, {
        preferCache: true,
        maxAgeMs: 10000,
        signal: ac.signal,
        timeoutMs: 5000
    });
    if (ac.signal.aborted) return;
    const existingStreamForIndex = (submitSessionId === currentSessionId) ? getVisibleChatStream() : null;
    if (existingStreamForIndex) {
        existingStreamForIndex.querySelectorAll('.msg-wrap--user[data-event-index]').forEach(function (wrap) {
            const n = Number(wrap.getAttribute('data-event-index'));
            if (Number.isFinite(n)) preCount = Math.max(preCount, Math.floor(n) + 1);
        });
    }
    reportClientPipelineStep(clientTimingCtx, 'resolve_ui_event_count', _clientStepStart, { preCount: preCount });
    _clientStepStart = nowPipelineMs();
    if (sessionStore && typeof sessionStore.resetSseSeq === 'function') {
        sessionStore.resetSseSeq(runSessionId);
    }
    reportClientPipelineStep(clientTimingCtx, 'prepare_sse_sequence_state', _clientStepStart);

    /* 用户在 createNewSession / getUiEventCount 期间切走：
       后台仍然发起 /chat（消息已属于 runSessionId），但不要往当前可见 stream 画用户气泡。 */
    const switchedAway = currentSessionId !== runSessionId;
    let runCtx;
    if (switchedAway) {
        const offscreen = document.createElement('div');
        offscreen.className = 'chat-stream is-offscreen';
        offscreen.dataset.partialBackgroundRun = '1';
        if (typeof offscreenRoot !== 'undefined' && offscreenRoot) offscreenRoot.appendChild(offscreen);
        runCtx = newDomContext(offscreen);
    } else {
        if (!getVisibleChatStream()) ensureVisibleChatStreamSlot();
        runCtx = newDomContext(getVisibleChatStream());
    }
    _clientStepStart = nowPipelineMs();
    submittedRunCtx = runCtx;
    runCtx.runId = clientRunId;
    initRunFinalTracking(runCtx);
    runCtx.runStartedAt = userSentAt;
    runCtx.lastUserEventIndex = preCount;
    if (options.asSteer) {
        seedTurnAnchorFromStream(runCtx, runCtx.stream);
        runCtx.lastUserEventIndex = preCount;
    } else {
        runCtx.lastUserRuntimeSeq = undefined;
        runCtx.turnRootUserEventIndex = preCount;
        runCtx.turnRootUserRuntimeSeq = undefined;
    }
    resetLlmState(runCtx);
    finalizeLlmStreamChunks(runCtx);
    sealProcessGroup(runCtx);
    optimisticRunState.ctx = runCtx;
    optimisticRunState.optimistic = false;
    setSessionRunState(runSessionId, optimisticRunState);
    setSendButtonState();
    syncSessionListIndicatorClasses();
    reportClientPipelineStep(clientTimingCtx, 'prepare_run_context', _clientStepStart, { switchedAway: !!switchedAway });
    _clientStepStart = nowPipelineMs();
    const renderAsSteer = !!options.asSteer;
    /* 乐观气泡必须与刷新后的历史事件同源：先收集本轮附件，再把耐久图片引用
       同时交给事件存储和消息渲染。否则图片卡片要等历史回放（刷新/重连）才出现。 */
    const rememberedAttachments = Array.isArray(options.attachments)
        ? options.attachments
        : (window.MyAgentPathPicker
            && typeof window.MyAgentPathPicker.chatAttachments === 'function'
            ? window.MyAgentPathPicker.chatAttachments(messageInput, runSessionId)
            : []);
    const attachmentsForRun = rememberedAttachments.filter(function (item) {
        return item && item.path && rawMessage.indexOf(String(item.path)) >= 0;
    });
    const optimisticAttachments = attachmentsForRun
        .map(function (item) { return item && item.attachment; })
        .filter(function (ref) {
            return !!(ref && /^sha256:[a-f0-9]{64}$/.test(ref.attachmentId || ''));
        });
    if (!renderAsSteer) {
        applySessionEvent({ type: 'user', content: displayMessage, created_at: userSentAt, attachments: optimisticAttachments }, {
            sessionId: runSessionId,
            eventIndex: preCount,
            source: 'local-send',
        });
    }
    uiEventCountCache.updateFromServer(runSessionId, preCount + 1);
    if (!switchedAway) {
        liveAutoFollow = true;
        streamChatNearBottom = true;
        streamProcNearBottom = true;
        if (renderAsSteer) {
            var optimisticSteerClientId = String(options.steerClientId || '');
            var optimisticSteerId = String(options.steerId || '');
            var optimisticSteerOpId = optimisticSteerClientId || optimisticSteerId || clientRunId;
            var optimisticSteerMode = String(options.steerMode || 'interrupt') === 'append' ? 'append' : 'interrupt';
            prepareSteerProcessBoundary(runCtx, optimisticSteerMode, optimisticSteerOpId);
            var optimisticSteerRow = appendSteerProcessMessage(
                runSessionId, runCtx, displayMessage, optimisticSteerOpId,
                optimisticSteerMode, true, optimisticAttachments
            );
            if (optimisticSteerRow) {
                optimisticSteerRow.dataset.steerEventReserved = '1';
                if (optimisticSteerClientId) optimisticSteerRow.dataset.steerClientId = optimisticSteerClientId;
                if (optimisticSteerId) optimisticSteerRow.dataset.steerId = optimisticSteerId;
            }
        } else {
            appendMessage(runCtx, 'user', displayMessage, {
                eventIndex: preCount,
                turnTruncateIdx: preCount,
                createdAt: userSentAt,
                attachments: optimisticAttachments,
            }, runSessionId);
        }
        if (!options.fromQueue && !options.preserveInput) {
            messageInput.value = '';
            persistInputDraft(runSessionId, '');
            clearInputPathTokens();
            autoResizeTextarea();
            setSendButtonState();
        }
    }
    optimisticRunState.suppressFollowupButton = false;
    setSendButtonState();
    updateSidebarLastUserPreviewImmediate(runSessionId, displayMessage);
    lastUserMessageBySession[runSessionId] = displayMessage;
    reportClientPipelineStep(clientTimingCtx, 'local_user_render', _clientStepStart, { renderAsSteer: !!renderAsSteer, switchedAway: !!switchedAway });
    _clientStepStart = nowPipelineMs();
    const formData = new FormData();
    formData.append('message', rawMessage);
    var omittedAttachments = rememberedAttachments.filter(function (item) {
        return item && item.path && !attachmentsForRun.some(function (attached) {
            return String(attached.path) === String(item.path);
        });
    });
    if (omittedAttachments.length && window.MyAgentPathPicker
            && typeof window.MyAgentPathPicker.cleanupChatUploads === 'function') {
        void window.MyAgentPathPicker.cleanupChatUploads(omittedAttachments);
    }
    if (attachmentsForRun.length) {
        formData.append('attachments', JSON.stringify(attachmentsForRun));
    }
    if (!Array.isArray(options.attachments) && window.MyAgentPathPicker
            && typeof window.MyAgentPathPicker.clearChatAttachments === 'function') {
        window.MyAgentPathPicker.clearChatAttachments(messageInput, runSessionId);
    }
    // The backend owns durable UI-message decoration. Sending the undecorated
    // value keeps the optimistic row and the reloaded history identical.
    formData.append('ui_message', uiBaseMessage);
    formData.append('session_id', runSessionId);
    formData.append('client_run_id', clientRunId);
    formData.append('stream_protocol', 'runtime_v2');
    if (options.fromQueue) formData.append('preserve_unread_result', 'true');
    formData.append(
        'ui_language',
        (document.documentElement && document.documentElement.getAttribute('data-language'))
            || localStorage.getItem('myagent-language')
            || 'zh-CN'
    );
    if (selectedSkillsForRun && selectedSkillsForRun.length) {
        formData.append('selected_skills', JSON.stringify(selectedSkillsForRun));
    }
    if (renderAsSteer) formData.append('followup_steer', 'true');
    if (renderAsSteer && options.steerId) formData.append('steer_id', String(options.steerId));
    if (options.queuedFollowup && options.steerId) {
        formData.append('queued_followup', 'true');
        if (options.manualQueuedFollowup) formData.append('queued_followup_manual', 'true');
        formData.append('steer_id', String(options.steerId));
    }
    /* 发送后优先使用本轮 API usage/cache_stats 刷新 token；缺少 usage 时仍保留上一快照。 */
    if (!switchedAway) applyContextTokenLabelForCurrentSession();
    let streamEventIdx = preCount + 1;
    let streamDisconnectedUnexpectedly = false;
    let chatAcceptedByServer = false;
    if (!options.fromQueue) messageInput._myAgentInFlightUploads = attachmentsForRun.slice();
    try {
        reportClientPipelineStep(clientTimingCtx, 'build_form_data', _clientStepStart, { followupSteer: !!renderAsSteer });
        _clientStepStart = nowPipelineMs();
        optimisticRunState.submitted = true;
        runCtx.firstProcessTiming = {
            label: 'client_first_process_timing', sessionId: runSessionId,
            runId: clientRunId, mode: clientTimingCtx.mode, startedAt: clientPipelineStartedAt,
            fetchStartedAt: _clientStepStart
        };
        reportClientPipelineStep(runCtx.firstProcessTiming, 'send_to_fetch', clientPipelineStartedAt);
        let response = null;
        for (let migrationAttempt = 0; migrationAttempt < 120; migrationAttempt += 1) {
            response = await fetch('/chat', { method: 'POST', body: formData, signal: ac.signal });
            if (response.status !== 425) break;
            const pending = await response.json().catch(function () { return null; });
            if (!pending || pending.reason !== 'runtime_migration_pending') break;
            if (migrationAttempt >= 119) {
                rollbackOptimisticUserEvent(runSessionId, preCount);
                throw new Error('Runtime V2 migration timed out');
            }
            const retryMs = Math.max(100, Math.min(Number(pending.retry_after_ms) || 250, 1000));
            await new Promise(function (resolve) { setTimeout(resolve, retryMs); });
        }
        reportClientPipelineStep(clientTimingCtx, 'fetch_chat_response_headers', _clientStepStart, { status: response && response.status });
        _clientStepStart = nowPipelineMs();
        if (response.status === 409) {
            streamDisconnectedUnexpectedly = true;
            rollbackOptimisticUserEvent(runSessionId, preCount);
            var keepAttachmentsForRetry = !!options.fromQueue;
            if (!options.fromQueue && isMyAgentFeatureEnabled('followupRestart', false)) {
                keepAttachmentsForRetry = !!appendFollowupQueueItem(
                    runSessionId,
                    rawMessage,
                    displayMessage,
                    selectedSkillsForRun,
                    attachmentsForRun
                );
            } else if (!options.fromQueue && runSessionId === currentSessionId) {
                /* 回填发送原文而不是输入框里的 @基名 标签：此刻标签映射已被清空，
                   塞回标签会让用户再发一次时丢掉路径。rewriteInputWorkspacePaths()
                   会把真实路径重新变成胶囊并重建映射，显示形态不变。 */
                messageInput.value = rawMessage;
                rewriteInputWorkspacePaths();
                if (attachmentsForRun.length && window.MyAgentPathPicker
                        && typeof window.MyAgentPathPicker.addChatAttachments === 'function') {
                    window.MyAgentPathPicker.addChatAttachments(messageInput, attachmentsForRun);
                }
                persistInputDraft(runSessionId, messageInput.value);
                if (typeof window.setSelectedSkillsForCurrentSession === 'function') {
                    window.setSelectedSkillsForCurrentSession(selectedSkillsForRun);
                }
                autoResizeTextarea();
                keepAttachmentsForRetry = true;
            }
            if (!keepAttachmentsForRetry && attachmentsForRun.length && window.MyAgentPathPicker
                    && typeof window.MyAgentPathPicker.cleanupChatUploads === 'function') {
                void window.MyAgentPathPicker.cleanupChatUploads(attachmentsForRun);
            }
            if (!options.fromQueue) delete messageInput._myAgentInFlightUploads;
            scheduleActiveSessionReconnect(runSessionId, { delayMs: 0, failure: true });
            return false;
        }
        var responseContentType = String(response.headers && response.headers.get
            ? (response.headers.get('content-type') || '')
            : '').toLowerCase();
        chatAcceptedByServer = !!(response.ok && responseContentType.indexOf('text/event-stream') >= 0);
        if (chatAcceptedByServer && !options.fromQueue) delete messageInput._myAgentInFlightUploads;
        if (response.ok && responseContentType.indexOf('text/event-stream') >= 0
            && typeof options.onRunStarted === 'function') {
            try {
                options.onRunStarted({ sessionId: runSessionId, runId: clientRunId });
            } catch (onStartedError) {
                console.error('run start callback failed:', onStartedError);
            }
        }
        if (response.ok && typeof publishFollowupQueueToRun === 'function') void publishFollowupQueueToRun(runSessionId);
        streamEventIdx = await consumeAgentSseResponse(response, runCtx, runSessionId, streamEventIdx);
        if (!runCtx || runCtx.terminalSeen !== true) {
            streamDisconnectedUnexpectedly = true;
        }
        reportClientPipelineStep(clientTimingCtx, 'consume_sse_until_done', _clientStepStart, { streamEventIdx: streamEventIdx });
        return true;
    } catch (error) {
        reportClientPipelineStep(clientTimingCtx, 'chat_fetch_or_sse_error', _clientStepStart, { error: (error && error.message) ? String(error.message) : String(error) });
        if (!chatAcceptedByServer && !options.fromQueue && attachmentsForRun.length
                && window.MyAgentPathPicker
                && typeof window.MyAgentPathPicker.cleanupChatUploads === 'function') {
            void window.MyAgentPathPicker.cleanupChatUploads(attachmentsForRun);
        }
        if (!options.fromQueue) delete messageInput._myAgentInFlightUploads;
        if (error.name === 'AbortError') {
            if (getRunAbortReason(runSessionId, runCtx) === 'user') appendLog(runCtx, '任务已中断', 'status', runSessionId);
        }
        else {
            console.error('请求失败:', error);
            streamDisconnectedUnexpectedly = true;
            const msg = (error && error.message) ? String(error.message) : String(error);
            appendLog(runCtx, '请求失败: ' + msg, 'error-log', runSessionId);
        }
        return false;
    } finally {
        _clientStepStart = nowPipelineMs();
        if (typeof uiEventCountCache !== 'undefined' && typeof uiEventCountCache.invalidate === 'function') {
            uiEventCountCache.invalidate(runSessionId);
        }
        if (getSessionRunState(runSessionId) === optimisticRunState) {
            clearSessionRunStateIfMatch(runSessionId, clientRunId);
        }
        finalizeLlmStreamChunks(runCtx);
        finalizeProgressStreamChunks(runCtx);
        if (!switchedAway && runSessionId === currentSessionId && getRunAbortReason(runSessionId, runCtx) !== 'user') {
            scheduleFinalVisibleAfterRunIfEnabled(runSessionId, runCtx, { delayMs: 120 });
        }
        if (liveAutoFollow && !switchedAway) {
            finishStreamScrollIfFollow(runCtx, runSessionId);
        }
        if (streamDisconnectedUnexpectedly && runSessionId === currentSessionId && getRunAbortReason(runSessionId, runCtx) !== 'user') {
            scheduleActiveSessionReconnect(runSessionId, { delayMs: 500, failure: true });
            scheduleActiveSessionReconnect(runSessionId, { delayMs: 2500, failure: true });
        } else {
            resetStreamReconnectState(runSessionId);
        }
        if (runSessionId !== currentSessionId) {
            const el = runCtx.stream;
            const reusableCompletedCache = !!(
                el && el.parentNode
                && !switchedAway
                && !streamDisconnectedUnexpectedly
                && getRunAbortReason(runSessionId, runCtx) !== 'user'
                && runCtx.streamCompletedSuccessfully === true
                && runCtx.seenFinal === true
                && el.dataset.partialBackgroundRun !== '1'
                && el.dataset.cacheSessionId === String(runSessionId)
                && el.dataset.sessionLoadFailed !== '1'
            );
            if (reusableCompletedCache) {
                el.dataset.sessionLoadOk = '1';
                delete el.dataset.sessionLoading;
                delete el.dataset.sessionLoadFailed;
                if (typeof cacheOrderTouch === 'function') cacheOrderTouch(runSessionId);
                if (typeof trimCachedSessionStreams === 'function') trimCachedSessionStreams();
            } else {
                // A partial background projection may coexist with an older
                // cached stream for this session. Both are stale after this
                // run, so invalidate the registered cache as well as runCtx.
                if (typeof discardCachedSessionStream === 'function') {
                    discardCachedSessionStream(runSessionId);
                }
                if (el && el.parentNode) el.remove();
            }
        }
        setSendButtonState();
        syncSessionListIndicatorClasses();
        void refreshSingleSessionRow(runSessionId);
        applyContextTokenLabelForCurrentSession();
        reportClientPipelineStep(clientTimingCtx, 'finalize_visible_state', _clientStepStart, {
            disconnected: !!streamDisconnectedUnexpectedly,
            currentSession: runSessionId === currentSessionId
        });
    }
    } finally {
        _clientStepStart = nowPipelineMs();
        if (optimisticNewSessionRun === optimisticRunState) optimisticNewSessionRun = null;
        if (optimisticRunState && optimisticRunState.submitted === false && submittedRunSessionId) {
            clearSessionRunStateIfMatch(submittedRunSessionId, optimisticRunState.runId);
        }
        releaseSendPipelineLock(sendPipelineLock);
        var stoppedByUser = getRunAbortReason(submittedRunSessionId, submittedRunCtx) === 'user'
            || (optimisticRunState && optimisticRunState.abortReason === 'user');
        reportClientPipelineStep(clientTimingCtx, 'release_send_lock', _clientStepStart, {
            stoppedByUser: !!stoppedByUser,
            fromQueue: !!options.fromQueue
        });
        setSendButtonState();
        syncSessionListIndicatorClasses();
        if (submittedRunSessionId && typeof scheduleSessionNameRecheck === 'function') {
            scheduleSessionNameRecheck(submittedRunSessionId, {
                baseline: (sessionStore.get(submittedRunSessionId) || {}).name || '',
            });
        }
        if (!stoppedByUser && getFollowupQueue(submittedRunSessionId).length) {
            renderFollowupQueue(submittedRunSessionId);
        }
    }
}

function readComposerActionState() {
    const sessionId = currentSessionId;
    const running = isSessionRunning(sessionId);
    const uploadBusy = isChatFileUploadBusy();
    const sendable = hasSendableText(messageInput.value);
    return {
        sessionId: sessionId,
        running: running,
        uploadBusy: uploadBusy,
        sendable: sendable,
        pendingQuestion: sendable && !uploadBusy
            && typeof pendingHumanQuestions === 'function'
            && pendingHumanQuestions(sessionId).length > 0,
        activeRun: running ? getSessionRunState(sessionId) : null,
    };
}

function queueComposerBehindPendingQuestion(state) {
    if (!state.pendingQuestion || !state.sendable || state.uploadBusy) return false;
    return enqueueCurrentInputAsFollowup({ pendingQuestion: true });
}

function dispatchComposerAction(allowStop) {
    const state = readComposerActionState();
    if (state.uploadBusy) return false;
    if (!state.sessionId && optimisticNewSessionRun) {
        if (allowStop) pauseCurrentRun();
        return false;
    }
    if (!allowStop && !state.sendable && state.sessionId) {
        const queue = getFollowupQueue(state.sessionId);
        const recent = recentComposerQueuedFollowup;
        recentComposerQueuedFollowup = null;
        const preferredPending = recent && recent.sessionId === state.sessionId
            ? queue.find(function (item) {
                return item && !item.status && String(item.id) === recent.itemId;
            })
            : null;
        const pendingToSend = preferredPending || queue.find(function (item) {
            return item && !item.status;
        });
        if (pendingToSend) {
            void sendFollowupNow(String(pendingToSend.id), state.sessionId, { manual: true });
            return true;
        }
    }
    if (queueComposerBehindPendingQuestion(state)) return true;
    if (state.running) {
        const canQueueFollowup = (isMyAgentFeatureEnabled('followupRestart', false)
            || isSubagentComposerSession(state.sessionId))
            && state.sendable
            && !state.uploadBusy
            && !(state.activeRun && state.activeRun.suppressFollowupButton);
        if (canQueueFollowup) return enqueueCurrentInputAsFollowup();
        if (allowStop) pauseCurrentRun();
        return false;
    }
    void sendMessage();
    return true;
}

messageInput.addEventListener('keydown', function onComposerInputKeydown(e) {
    if (isInputMethodComposing(e) || e.key !== 'Enter') return;
    // Ctrl+Enter → 插入换行（跨浏览器兼容）
    if (e.ctrlKey && !e.shiftKey && !e.metaKey && !e.altKey) {
        insertTextareaNewline(this, e);
        syncComposerInputState();
        return;
    }
    // 带修饰键的 Enter 保留为编辑操作；纯 Enter 才提交。
    if (!isInputSubmitShortcut(e, 'chat')) return;
    e.preventDefault();
    dispatchComposerAction(false);
});
// 捕获阶段也记录嵌套滚动区的阅读意图；真正补页仍由主视口到达顶部触发。
chatContainer.addEventListener('wheel', function (e) {
    if (e.deltaY < 0) enableHistoryAutoLoadForReader();
}, { capture: true, passive: true });
chatContainer.addEventListener('wheel', function (e) {
    if (e.deltaY < 0 && !e.defaultPrevented) maybeAutoLoadOlderHistory();
}, { passive: true });
chatContainer.addEventListener('touchstart', enableHistoryAutoLoadForReader, { capture: true, passive: true });
chatContainer.addEventListener('pointerdown', enableHistoryAutoLoadForReader, { capture: true, passive: true });
chatContainer.addEventListener('keydown', function (e) {
    if (e.target && e.target.closest && e.target.closest('input, textarea, [contenteditable="true"]')) return;
    if (e.key === 'ArrowUp' || e.key === 'PageUp' || e.key === 'Home') {
        enableHistoryAutoLoadForReader();
        maybeAutoLoadOlderHistory();
    }
});
chatContainer.addEventListener('scroll', function () {
    refreshLiveAutoFollowPins();
    scheduleTocActiveUpdate();
    maybeAutoLoadOlderHistory();
}, { passive: true });
sendBtn.addEventListener('click', function () {
    dispatchComposerAction(true);
});
window.addEventListener('resize', positionFollowupQueuePanel);
window.addEventListener('scroll', positionFollowupQueuePanel, true);
(function bindRewriteUndo() {
    const toast = document.getElementById('rewrite-undo-toast');
    const btn = toast && toast.querySelector('.rewrite-undo-btn');
    if (!btn) return;
    btn.addEventListener('click', async function (e) {
        e.preventDefault();
        if (!rewriteUndoState) { hideRewriteUndoToast(); return; }
        const s = rewriteUndoState;
        if (s.type === 'rewrite_pending') {
            const prevIn = (s.data && s.data.prevInput != null) ? s.data.prevInput : '';
            messageInput.value = prevIn;
            rewriteInputWorkspacePaths();
            autoResizeTextarea();
            messageInput.focus();
            pendingRewriteTruncate = null;
            hideRewriteUndoToast();
            return;
        }
        if (s.type === 'input' && s.data) {
            messageInput.value = s.data.prev;
            rewriteInputWorkspacePaths();
            autoResizeTextarea();
            messageInput.focus();
            hideRewriteUndoToast();
            return;
        }
        if (s.type === 'tail' && s.data && s.data.sessionId && s.data.tail && s.data.tail.length) {
            try {
                const r = await historyOperationJson(
                    '/sessions/' + encodeURIComponent(s.data.sessionId) + '/append_ui_events',
                    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ events: s.data.tail }) },
                    45000
                );
                if (!r || !r.ok) { alert('撤销失败，请重试。'); return; }
                if (s.data.sessionId === currentSessionId) {
                    showLoading();
                    try {
                        await loadSessionMessages(s.data.sessionId, 'bottom', { full: true });
                    } finally {
                        hideLoading();
                    }
                }
            } catch (err) { console.error(err); alert('撤销失败，请重试。'); return; }
        }
        hideRewriteUndoToast();
    });
})();
initUiHoverTips(document);
