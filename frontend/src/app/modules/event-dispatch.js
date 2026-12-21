function renderPluginContextInjection(ctx, event, runSessionId) {
    if (!event || event.type !== 'context_injection') return false;
    const snapshot = event.context || {};
    const identity = String(event.runtime_seq || (snapshot.digest + ':' + snapshot.sampled_at));
    const existing = ctx.stream && [...ctx.stream.querySelectorAll('[data-plugin-context-id]')]
        .some(row => row.dataset.pluginContextId === identity);
    if (existing) return true;
    const scroller = appendLog(ctx, '', 'context-injection', runSessionId);
    const row = scroller && scroller.closest('.feed-item');
    if (!row) return true;
    row.dataset.pluginContextId = identity;
    const label = row.querySelector('.feed-label');
    if (label) label.remove();
    const english = document.documentElement.lang.startsWith('en');
    const details = document.createElement('details');
    details.className = 'plugin-context-disclosure';
    const summary = document.createElement('summary');
    const icon = document.createElement('span');
    icon.className = 'plugin-context-icon';
    // DSH ui-primitives regular context-injection glyph.
    icon.innerHTML = '<svg viewBox="0 0 16 16" fill="none" aria-hidden="true" stroke-width="1"><path d="M5 2.5H3.5C3.23478 2.5 2.98043 2.60536 2.79289 2.79289C2.60536 2.98043 2.5 3.23478 2.5 3.5V13.5C2.5 13.7652 2.60536 14.0196 2.79289 14.2071C2.98043 14.3946 3.23478 14.5 3.5 14.5H12.5C12.7652 14.5 13.0196 14.3946 13.2071 14.2071C13.3946 14.0196 13.5 13.7652 13.5 13.5V3.5C13.5 3.23478 13.3946 2.98043 13.2071 2.79289C13.0196 2.60536 12.7652 2.5 12.5 2.5H11M8 .5V7.5M5.5 5L8 7.5L10.5 5M5.5 11H10.5" stroke="currentColor"/></svg>';
    const title = document.createElement('span');
    title.textContent = english ? 'Context injection' : '上下文注入';
    const sources = document.createElement('span');
    sources.className = 'plugin-context-sources';
    const sections = Array.isArray(snapshot.sections) ? snapshot.sections : [];
    sources.textContent = snapshot.cleared ? (english ? 'Cleared' : '已清除')
        : sections.map(source => (source.plugin_name || source.plugin_id) + ' · ' + source.title).join(' / ');
    if (!sections.length && !snapshot.cleared && (snapshot.omitted || []).length) {
        sources.textContent = english ? 'Omitted by context budget' : '已按上下文预算省略';
    }
    const budget = document.createElement('span');
    budget.className = 'plugin-context-tokens';
    budget.textContent = '≈' + Number(snapshot.estimated_tokens || 0) + ' tokens';
    summary.append(icon, title, sources, budget);
    const body = document.createElement('div');
    body.className = 'plugin-context-body';
    if ((snapshot.omitted || []).length) {
        const omitted = document.createElement('div');
        omitted.className = 'plugin-context-notice';
        omitted.textContent = english ? 'Some contributions were omitted by the context budget.' : '部分资料已按上下文预算省略。';
        body.appendChild(omitted);
    }
    for (const section of sections) {
        if (!section.stale && !section.truncated) continue;
        const notice = document.createElement('div');
        notice.className = 'plugin-context-notice';
        notice.textContent = (section.plugin_name || section.plugin_id) + ' · ' + section.title + '：'
            + (section.stale ? (english ? 'Last known state; collection unavailable. ' : '采集暂不可用，沿用上次状态。') : '')
            + (section.truncated ? (english ? 'Content truncated.' : '内容已截断。') : '');
        body.appendChild(notice);
    }
    const text = document.createElement('pre');
    text.textContent = String(event.content || '');
    body.appendChild(text);
    details.append(summary, body);
    scroller.replaceChildren(details);
    return true;
}

function applyPluginExtensionEventView(row, event) {
    if (!row || !event || typeof globalThis.resolvePluginExtensionEvent !== 'function') return;
    var view = globalThis.resolvePluginExtensionEvent(event);
    if (!view || !view.handled || view.pending) {
        row.hidden = true;
        return;
    }
    if (view.hidden) {
        row.remove();
        return;
    }
    row.hidden = false;
    row.classList.remove(
        'feed--plugin-neutral',
        'feed--plugin-info',
        'feed--plugin-success',
        'feed--plugin-warning',
        'feed--plugin-danger'
    );
    row.classList.add('feed--plugin-' + String(view.variant || 'neutral'));
    var label = row.querySelector('.feed-label');
    var content = row.querySelector('.feed-chunk-scroller');
    if (label) label.textContent = String(view.title || 'Extension');
    if (content) content.textContent = String(view.content || view.description || '');
    if (view.description) row.title = String(view.description);
}

function renderPluginExtensionEvent(ctx, event, runSessionId) {
    if (!event || event.type !== 'extension_event') return false;
    if (typeof globalThis.resolvePluginExtensionEvent !== 'function') return true;
    var view = globalThis.resolvePluginExtensionEvent(event);
    if (!view || !view.handled || view.hidden) return true;
    var scroller = appendLog(ctx, '', 'plugin-extension', runSessionId);
    var row = scroller && scroller.closest ? scroller.closest('.feed-item') : null;
    if (!row) return true;
    row._pluginExtensionEvent = event;
    row.dataset.pluginId = String(event.plugin_id || '');
    row.dataset.extensionEventName = String(event.event_name || '');
    applyPluginExtensionEventView(row, event);
    return true;
}

document.addEventListener('myagent:plugin-ui-ready', function () {
    document.querySelectorAll('.feed-item.feed--plugin-extension').forEach(function (row) {
        if (row._pluginExtensionEvent) applyPluginExtensionEventView(row, row._pluginExtensionEvent);
    });
});

function seedRenderContextRunGenerations(ctx, events, executionRecords) {
    if (!ctx) return;
    var generations = ctx.reactGenerationsByRunId || new Map();
    var executions = ctx.reactGenerationsByExecutionId || new Map();
    var maximum = generations.size ? Math.max.apply(null, Array.from(generations.values())) : -1;
    var currentRunId = '', generation = 0;
    var facts = (events || []).concat(executionRecords || []).map(function (event) {
        return {event:event, seq:Number(event.first_runtime_seq || event.runtime_seq || event.execution_runtime_seq || 0) || Infinity};
    });
    facts.sort(function (a, b) { return a.seq - b.seq; }).forEach(function (fact) {
        var event = fact.event;
        var runId = String(event.run_id || event.runId || '');
        if (runId) {
            if (!generations.has(runId)) generations.set(runId, ++maximum);
            if (runId !== currentRunId) generation = generations.get(runId);
            currentRunId = runId;
        }
        if (event.type === 'user_steer' && String(event.steer_mode || 'interrupt') === 'interrupt') {
            generation = ++maximum;
        }
        if (event.execution_id && !executions.has(String(event.execution_id))) {
            executions.set(String(event.execution_id), generation);
        }
    });
    ctx.reactGenerationsByRunId = generations;
    ctx.reactGenerationsByExecutionId = executions;
}

function syncRenderContextRunScope(ctx, event) {
    if (!ctx || !event) return 0;
    var generation = Math.max(0, Number(ctx.reactGeneration) || 0);
    var eventRunId = String(event.run_id || event.runId || '');
    if (!eventRunId) return generation;
    var generations = ctx.reactGenerationsByRunId;
    if (!generations) {
        generations = ctx.reactGenerationsByRunId = new Map();
        // A reattached context starts empty while its DOM already has history.
        // Recover every run's identity, including rows restored from drafts.
        if (ctx.stream && ctx.stream.querySelectorAll) {
            ctx.stream.querySelectorAll('.feed-item[data-run-id][data-react-generation]').forEach(function (row) {
                var id = String(row.getAttribute('data-run-id') || '');
                var value = Number(row.getAttribute('data-react-generation'));
                if (id && Number.isFinite(value) && !generations.has(id)) generations.set(id, Math.max(0, value));
            });
        }
    }
    var currentRunId = String(ctx.runId || '');
    if (currentRunId && !generations.has(currentRunId)) generations.set(currentRunId, generation);
    if (eventRunId === currentRunId && generations.get(currentRunId) < generation) {
        // Interrupt steer can advance the logical generation within one run.
        generations.set(currentRunId, generation);
    }
    if (!generations.has(eventRunId)) {
        var maximum = Math.max.apply(null, [generation].concat(Array.from(generations.values())));
        generations.set(eventRunId, generations.size ? maximum + 1 : generation);
    }
    var eventGeneration = generations.get(eventRunId);
    // Replayed older records retain their original place and must not replace
    // the active run or reset its live stream state.
    if (!currentRunId || eventGeneration >= generation) {
        if (currentRunId && currentRunId !== eventRunId && ctx.llm) resetLlmState(ctx);
        ctx.runId = eventRunId;
        ctx.reactGeneration = eventGeneration;
    }
    return eventGeneration;
}

function renderEvent(ctx, event, eventIndex, runSessionId, renderOptions) {
    if (event && event.type === 'show_user' && typeof renderShowUserEvent === 'function') {
        renderShowUserEvent(ctx, event, runSessionId, renderOptions);
        return;
    }
    if (!event || typeof event !== 'object') return;
    if (event.type === 'lifecycle_changed' && typeof acceptRuntimeLifecycleOperation === 'function') {
        acceptRuntimeLifecycleOperation(event.operation, { source: renderOptions?.source || 'event',
            replayed: !!(event.replayed_recent || event.replayed_snapshot) });
        return;
    }
    syncRenderContextRunScope(ctx, event);
    var eventSessionId = runSessionId || currentSessionId || '';
    document.dispatchEvent(new CustomEvent('myagent:ui-event', {
        detail: {
            event: event,
            eventIndex: eventIndex,
            sessionId: eventSessionId,
            rootSessionId: typeof rootSessionIdForRenderedNode === 'function'
                ? rootSessionIdForRenderedNode(ctx && ctx.stream, eventSessionId)
                : eventSessionId,
        },
    }));
    if (event.type === 'permission_mode_changed') {
        if (typeof renderPermissionMode === 'function') renderPermissionMode(event);
        return;
    }
    if (typeof isHumanInteractionEventType === 'function' && isHumanInteractionEventType(event.type)) {
        renderHumanInteractionEvent(ctx, event, eventSessionId);
        return;
    }
    if (renderPluginExtensionEvent(ctx, event, eventSessionId)) return;
    if (event.type === 'extension_state_changed') {
        document.dispatchEvent(new CustomEvent('myagent:extension-state-changed', {
            detail: {
                sessionId: eventSessionId,
                pluginId: String(event.plugin_id || ''),
                namespace: String(event.namespace || ''),
            },
        }));
        return;
    }
    if (eventSessionId && !event.__storeApplied) {
        applyMessageEvent(eventSessionId, event, eventIndex, replayingMessages ? 'history' : 'stream');
    }
    if (renderPluginContextInjection(ctx, event, eventSessionId)) return;
    if (event.type === 'user') {
        if (typeof eventIndex === 'number' && eventIndex >= 0) {
            ctx.lastUserEventIndex = eventIndex;
            ctx.turnRootUserEventIndex = eventIndex;
        }
        var userRuntimeSeq = Number(event.runtime_seq || event.runtimeSeq);
        if (Number.isFinite(userRuntimeSeq) && userRuntimeSeq > 0) {
            ctx.lastUserRuntimeSeq = Math.floor(userRuntimeSeq);
            ctx.turnRootUserRuntimeSeq = Math.floor(userRuntimeSeq);
        } else {
            ctx.lastUserRuntimeSeq = undefined;
            ctx.turnRootUserRuntimeSeq = undefined;
        }
        sealProcessGroup(ctx);
        appendMessage(ctx, 'user', event.content || '', {
            attachments: event.attachments || [],
            eventIndex: eventIndex,
            turnTruncateIdx: eventIndex,
            runtimeSeq: event.runtime_seq || event.runtimeSeq,
            createdAt: event.created_at || event.createdAt || event.timestamp,
        }, runSessionId);
    } else if (event.type === 'user_steer') {
        var steerOperationId = event.client_id || event.steer_id || '';
        if (typeof prepareSteerProcessBoundary === 'function') {
            prepareSteerProcessBoundary(ctx, event.steer_mode || 'interrupt', steerOperationId);
        }
        if (typeof markSteerEventPosition === 'function') {
            markSteerEventPosition(ctx, eventIndex, event.runtime_seq || event.runtimeSeq);
        }
        if (typeof appendSteerProcessMessage === 'function' && (event.client_id || event.steer_id)) {
            appendSteerProcessMessage(
                eventSessionId,
                ctx,
                event.content || '',
                steerOperationId,
                event.steer_mode || 'interrupt',
                false,
                event.attachments || []
            );
        } else {
            var steerScroller = appendLog(ctx, event.content || '', 'user-steer', runSessionId);
            renderDurableAttachmentImages(steerScroller, event.attachments || []);
        }
    } else if (event.type === 'final') {
        var finalStream = ctx && ctx.stream ? ctx.stream : getVisibleChatStream();
        // Mark the last llm-response trace row as the final answer so its
        // collapsed height gets the special 2.5-line treatment.
        if (finalStream && finalStream.querySelectorAll) {
            var finalAnswerRows = finalStream.querySelectorAll('.feed-item[data-log-type="llm-response"]');
            if (finalAnswerRows.length) finalAnswerRows[finalAnswerRows.length - 1].classList.add('feed--final');
        }
        var ctxUserIdx = (ctx && Number.isFinite(Number(ctx.lastUserEventIndex)) && Number(ctx.lastUserEventIndex) >= 0)
            ? Math.floor(Number(ctx.lastUserEventIndex))
            : -1;
        var userIdx = ctxUserIdx >= 0 ? ctxUserIdx : latestVisibleUserEventIndex(finalStream);
        if (typeof hasDuplicateVisibleFinal === 'function' && hasDuplicateVisibleFinal(finalStream, userIdx, event.content)) return;
        var turnRootIdx = (ctx && Number.isFinite(Number(ctx.turnRootUserEventIndex)) && Number(ctx.turnRootUserEventIndex) >= 0)
            ? Math.floor(Number(ctx.turnRootUserEventIndex))
            : -1;
        var turnRootSeq = (ctx && Number.isFinite(Number(ctx.turnRootUserRuntimeSeq)) && Number(ctx.turnRootUserRuntimeSeq) > 0)
            ? Math.floor(Number(ctx.turnRootUserRuntimeSeq))
            : NaN;
        if (turnRootIdx < 0 || !Number.isFinite(turnRootSeq)) {
            var fallbackUserWrap = typeof latestVisibleUserWrap === 'function' ? latestVisibleUserWrap(finalStream) : null;
            if (fallbackUserWrap) {
                if (turnRootIdx < 0) {
                    var fbIdx = Number(fallbackUserWrap.getAttribute('data-event-index'));
                    if (Number.isFinite(fbIdx) && fbIdx >= 0) turnRootIdx = Math.floor(fbIdx);
                }
                if (!Number.isFinite(turnRootSeq)) {
                    var fbSeq = Number(fallbackUserWrap.getAttribute('data-runtime-seq'));
                    if (Number.isFinite(fbSeq) && fbSeq > 0) turnRootSeq = Math.floor(fbSeq);
                }
            }
        }
        if (turnRootIdx < 0 && userIdx >= 0) turnRootIdx = userIdx;
        if (!Number.isFinite(turnRootSeq) && ctx && Number.isFinite(Number(ctx.lastUserRuntimeSeq)) && Number(ctx.lastUserRuntimeSeq) > 0) {
            turnRootSeq = Math.floor(Number(ctx.lastUserRuntimeSeq));
        }
        var finalContent = event.content || '';
        if (typeof splitThinkTagsForUi === 'function') {
            var finalThinkSplit = splitThinkTagsForUi(finalContent);
            if (finalThinkSplit.reasoning && finalThinkSplit.reasoning.trim()) {
                upsertLlmFeedRow(ctx, finalThinkSplit.reasoning, 'llm-reasoning', runSessionId, uiEventReactIter(event));
            }
        }
        appendMessage(ctx, 'assistant', finalContent, {
            eventIndex: eventIndex,
            turnTruncateIdx: turnRootIdx >= 0 ? turnRootIdx : undefined,
            runtimeSeq: event.runtime_seq || event.runtimeSeq,
            runtimeEventType: event.runtime_event_type || event.runtimeEventType,
            truncateBeforeSeq: Number.isFinite(turnRootSeq) && turnRootSeq > 0 ? turnRootSeq : undefined,
            uiRuntimeText: typeof isUiRuntimeFinalText === 'function' && isUiRuntimeFinalText(finalContent),
        }, runSessionId);
    } else if (event.type === 'process_metrics') {
        applyProcessMetricsFromEvent(ctx, event);
    } else if (event.type === 'cache_stats') {
        applyCacheStatsFromEvent(ctx, event, runSessionId);
    } else if (event.type === 'tool_call') {
        // Replay through the same upsert path as live SSE so the tool row
        // carries data-tool-call-id. Pending approval cards rendered earlier in
        // the replay can then be anchored into that row by
        // attachAllHumanInteractionCards().
        upsertToolCallResult(ctx, event, runSessionId);
    } else if (event.type === 'validate_final') {
        appendLog(ctx, '验证：' + event.result + (event.reason ? '\n' + event.reason : ''), 'status', runSessionId);
    } else if (event.type === 'llm_reasoning') {
        upsertLlmFeedRow(ctx, event.content || '', 'llm-reasoning', runSessionId, uiEventReactIter(event));
    } else if (event.type === 'llm_response') {
        upsertLlmFeedRow(ctx, event.content || '', 'llm-response', runSessionId, uiEventReactIter(event));
    } else if (event.type === 'llm_history_rollup' || event.type === 'compact_summary') {
        appendLog(ctx, String(event.content || ''), 'compact-summary', runSessionId);
    } else if (event.type === 'context_trim_progress') {
        appendProgressLog(ctx, event.content, 'context-trim', runSessionId);
    } else if (event.type === 'context_summary_progress') {
        appendProgressLog(ctx, event.content, 'context-summary', runSessionId);
    } else if (event.type === 'context_summary_reasoning_delta') {
        appendCompressionReasoningDelta(ctx, event, runSessionId);
    } else if (event.type === 'context_summary_reasoning_end') {
        finishCompressionReasoning(ctx);
    } else if (event.type === 'context_summary_delta') {
        finishCompressionReasoning(ctx, false);
        appendProgressStreamDelta(ctx, event.delta, 'context-summary', runSessionId, {snapshot: !!event.replayed_snapshot});
    } else if (event.type === 'context_summary_body') {
        finishCompressionReasoning(ctx, false);
        applyProgressPersistedBody(ctx, event.content, 'context-summary', runSessionId);
    } else if (event.type === 'key_context_progress') {
        var keyProg = String(event.content || '');
        if (keyProg.indexOf('正在根据对话更新要点') >= 0) {
            finalizeProgressStreamForType(ctx, 'context-summary');
            resetKeyContextStreamFilter(ctx);
        }
        appendProgressLog(ctx, keyProg, 'key-context', runSessionId);
    } else if (event.type === 'key_context_delta') {
        appendKeyContextStreamDelta(ctx, event.delta, runSessionId, {snapshot: !!event.replayed_snapshot});
    } else if (event.type === 'key_context_body') {
        applyProgressPersistedBody(ctx, event.content, 'key-context', runSessionId);
    } else if (event.type === 'run_failed') {
        renderRunFailure(ctx, event, runSessionId);
        sealProcessGroup(ctx);
    } else if (event.type === 'error') {
        appendLog(ctx, String(event.content || ''), 'error-log', runSessionId);
    } else if (event.type === 'status') {
        var statusContent = String(event.content || '');
        if (event.model_switch) {
            appendModelSwitchStatus(ctx, event, runSessionId);
            if (typeof noteModelBindingChanged === 'function') {
                noteModelBindingChanged(runSessionId, ctx, 'pending');
            }
            return;
        }
        if (statusContent.indexOf('【上下文窗口已满，开始压缩】') >= 0 || statusContent.indexOf('【上下文压缩已完成】') >= 0) {
            finalizeProgressStreamChunks(ctx);
            resetKeyContextStreamFilter(ctx);
        }
        if (event.compress_progress) {
            var legacyLogType = 'context-trim';
            if (statusContent.indexOf('【上下文摘要】') >= 0) legacyLogType = 'context-summary';
            else if (statusContent.indexOf('【要点】') >= 0) legacyLogType = 'key-context';
            appendProgressLog(ctx, statusContent, legacyLogType, runSessionId);
            return;
        }
        // 临时状态消息处理：标记"正在思考中..."为临时状态
        var isTemporaryStatus = statusContent.indexOf('正在思考中...') >= 0;
        if (isTemporaryStatus) upsertTemporaryStatus(ctx, statusContent, runSessionId);
        else appendLog(ctx, statusContent, 'status', runSessionId);
    } else if (event.type === 'auto_review_status') {
        renderAutoReviewStatusEvent(ctx, event, runSessionId);
    } else if (event.type === 'approval_required') {
        var leg = (event.tool_name ? String(event.tool_name) + ' ' : '') + (event.message || '');
        appendLog(ctx, '[历史/旧版事件] ' + leg.trim(), 'status', runSessionId);
    } else if (event.type === 'warning') {
        appendLog(ctx, String(event.content || ''), 'status', runSessionId);
    } else {
        var fallbackContent = String(event.content || '');
        if (fallbackContent.trim()) appendLog(ctx, fallbackContent, 'log-entry', runSessionId);
    }
}
