/* Global lifecycle state survives the backend connection it observes. */
var runtimeLifecycle = { operation:null, instanceId:'', uiToken:'', offlineAt:0, submitting:false, serverDraining:false, supervisorUnavailable:false,
    timer:null, busy:false, signature:'', dismissed:'', error:'' };

function runtimeLifecycleIsBlocked() {
    var operation = runtimeLifecycle.operation;
    return runtimeLifecycle.serverDraining || (!!operation && ['authorized','checkpointed','draining','stopping','starting','recovering'].includes(operation.phase));
}
function runtimeLifecycleStorageKey() { return 'myagent-lifecycle:' + location.origin; }
function dismissRuntimeLifecycleOperation() {
    if (!runtimeLifecycle.operation) return;
    runtimeLifecycle.dismissed = runtimeLifecycle.operation.restart_id;
    try { sessionStorage.setItem(runtimeLifecycleStorageKey() + ':dismissed', runtimeLifecycle.dismissed); } catch (_) { /* retain memory */ }
    renderRuntimeLifecycle();
}
function acceptRuntimeLifecycleOperation(operation, options) {
    if (!operation || !operation.restart_id || !operation.phase || operation.phase === 'awaiting_confirmation') return false;
    options = options || {};
    // Chat history and SSE replay are not evidence of a new lifecycle change.
    // The status endpoint restores pending work independently of chat history.
    if (options.replayed || (options.source && !['event','sse','status','restore'].includes(options.source))) return false;
    var previous = runtimeLifecycle.operation;
    if (previous && previous.restart_id === operation.restart_id && Number(previous.revision) > Number(operation.revision)) return false;
    if (previous && previous.restart_id !== operation.restart_id && Number(previous.created_at) > Number(operation.created_at)) return false;
    var sameOperation = previous && previous.restart_id === operation.restart_id;
    // Initial snapshots contain recent outcomes as well as active requests.
    // Only a completion of an operation this page was tracking is a new result.
    if (['completed','denied','cancelled'].includes(operation.phase)
        && (options.source === 'restore' || (options.source === 'status' && !sameOperation))) {
        runtimeLifecycle.dismissed = operation.restart_id;
    }
    runtimeLifecycle.operation = operation;
    try { sessionStorage.setItem(runtimeLifecycleStorageKey(), JSON.stringify(operation)); } catch (_) { /* retain memory */ }
    if (runtimeLifecycleIsBlocked() && typeof persistInputDraft === 'function' && typeof messageInput !== 'undefined') {
        persistInputDraft(currentSessionId || '', messageInput.value);
    }
    renderRuntimeLifecycle();
    return true;
}
function runtimeLifecycleText(operation) {
    if (runtimeLifecycle.submitting) return '正在发起服务重启';
    if (runtimeLifecycle.supervisorUnavailable) return '重启状态待核实：监督器暂不可用';
    if (runtimeLifecycle.offlineAt && runtimeLifecycleIsBlocked() && operation.phase !== 'failed') return '正在等待服务重新连接';
    return ({authorized:'已批准，正在保存任务状态', checkpointed:'任务已保存，正在交接重启',
        draining:'正在保存并停止运行任务', stopping:'正在重启服务', starting:'正在等待新服务启动',
        recovering:'服务已启动，正在同步任务状态', completed:'服务已重启',
        cancelled:'重启请求已取消', failed:'重启未完成'})[operation.phase] || '正在核实服务状态';
}
function lifecycleElement(tag, className, text) {
    var element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
}
function buildLifecycleCard(operation) {
    var card = lifecycleElement('section','runtime-lifecycle-card');
    card.dataset.restartId = operation.restart_id;
    card.setAttribute('role','status'); card.setAttribute('aria-live','polite');
    card.appendChild(lifecycleElement('strong','',runtimeLifecycleText(operation)));
    card.appendChild(lifecycleElement('span','runtime-lifecycle-clock'));
    var details = lifecycleElement('details','runtime-lifecycle-details');
    details.open = operation.phase === 'failed';
    details.appendChild(lifecycleElement('summary','','查看重启原因与影响'));
    details.appendChild(lifecycleElement('p','',operation.reason || '用户请求重启服务'));
    if (operation.change_summary) details.appendChild(lifecycleElement('p','',operation.change_summary));
    var impact = operation.impact || {};
    details.appendChild(lifecycleElement('p','','当前影响：' + Number(impact.running_tasks || 0) + ' 个运行任务、'
        + Number(impact.background_jobs || 0) + ' 个后台命令、' + Number(impact.terminals || 0) + ' 个终端。'));
    details.appendChild(lifecycleElement('p','','运行任务将保存进度后按策略恢复；后台命令和终端会中断。'));
    card.appendChild(details);
    [operation.error,runtimeLifecycle.error,operation.recovery_summary].filter(Boolean).forEach(function(text) {
        card.appendChild(lifecycleElement('p','runtime-lifecycle-note',text));
    });
    if (runtimeLifecycle.supervisorUnavailable) card.appendChild(lifecycleElement('p','runtime-lifecycle-note',
        '尚未确认重启结果。请查看日志，必要时退出并重新打开完整应用。'));
    var actions = lifecycleElement('div','runtime-lifecycle-actions');
    function button(label, callback, primary) {
        var item = lifecycleElement('button',primary ? 'runtime-lifecycle-primary' : '',label);
        item.type = 'button'; item.disabled = runtimeLifecycle.submitting;
        item.addEventListener('click',callback); actions.appendChild(item);
    }
    if (operation.phase === 'failed' || runtimeLifecycle.offlineAt || runtimeLifecycle.supervisorUnavailable) {
        button('重试连接',function() { void refreshRuntimeLifecycle(); });
        if (operation.phase === 'failed') button('重新重启',function() { void requestRuntimeRestartAgain(); },true);
        if (window.sugarAgentDesktop && window.sugarAgentDesktop.openLogs) button('查看日志',function() { void window.sugarAgentDesktop.openLogs(); });
    }
    if (['completed','denied','cancelled','failed'].includes(operation.phase)) {
        var dismissBtn = lifecycleElement('button','runtime-lifecycle-dismiss');
        dismissBtn.type = 'button'; dismissBtn.disabled = runtimeLifecycle.submitting;
        dismissBtn.setAttribute('aria-label','收起');
        dismissBtn.setAttribute('data-ui-tip','收起');
        dismissBtn.title = '收起';
        dismissBtn.innerHTML = (window.MyAgentIcons && window.MyAgentIcons.icon) ? window.MyAgentIcons.icon('close') : '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="close"></span>';
        dismissBtn.addEventListener('click',dismissRuntimeLifecycleOperation);
        actions.appendChild(dismissBtn);
    }
    if (actions.childElementCount) card.appendChild(actions);
    return card;
}
function renderRuntimeLifecycle() {
    var operation = runtimeLifecycle.operation;
    if (!operation) return;
    document.documentElement.classList.toggle('runtime-restarting',runtimeLifecycleIsBlocked());
    var signature = [operation.restart_id,operation.revision,runtimeLifecycle.submitting,!!runtimeLifecycle.offlineAt,
        runtimeLifecycle.error,runtimeLifecycle.dismissed,runtimeLifecycle.supervisorUnavailable].join(':');
    if (signature !== runtimeLifecycle.signature) {
        runtimeLifecycle.signature = signature;
        var panel = document.getElementById('runtime-lifecycle-panel');
        if (!panel) { panel = lifecycleElement('aside','runtime-lifecycle-panel'); panel.id = 'runtime-lifecycle-panel'; document.body.appendChild(panel); }
        panel.replaceChildren(); panel.hidden = runtimeLifecycle.dismissed === operation.restart_id;
        if (!panel.hidden) panel.appendChild(buildLifecycleCard(operation));
    }
    var waited = runtimeLifecycle.offlineAt ? Math.floor((Date.now() - runtimeLifecycle.offlineAt) / 1000) : 0;
    document.querySelectorAll('.runtime-lifecycle-clock').forEach(function(element) {
        element.textContent = waited ? ' · 已等待 ' + waited + ' 秒' + (waited > 180 ? '，状态仍待核实' : '') : '';
    });
}
async function lifecycleFetch(path,options) {
    var controller = new AbortController();
    var timer = setTimeout(function() { controller.abort(); },5000);
    try {
        var response = await fetch(path,Object.assign({cache:'no-store'},options || {},{signal:controller.signal}));
        var payload = await response.json();
        if (!response.ok) throw new Error(payload.error || '服务暂不可用');
        return payload;
    } finally { clearTimeout(timer); }
}
async function requestRuntimeRestartAgain() {
    if (runtimeLifecycle.submitting) return;
    runtimeLifecycle.submitting = true; runtimeLifecycle.error = ''; renderRuntimeLifecycle();
    try {
        var payload = await lifecycleFetch('/api/lifecycle/restarts', {method:'POST',
            headers:{'Content-Type':'application/json','X-MyAgent-Lifecycle-UI':runtimeLifecycle.uiToken},
            body:JSON.stringify({reason:'用户在重启失败后重新重启服务'})});
        runtimeLifecycle.offlineAt = 0;
        runtimeLifecycle.error = '';
        acceptRuntimeLifecycleOperation(payload.operation);
    } catch(error) { runtimeLifecycle.error = error.message; }
    finally { runtimeLifecycle.submitting = false; runtimeLifecycle.signature = ''; renderRuntimeLifecycle(); }
}
async function refreshRuntimeLifecycle() {
    if (runtimeLifecycle.busy) return;
    runtimeLifecycle.busy = true;
    try {
        var query = runtimeLifecycle.operation && runtimeLifecycleIsBlocked() ? '?restart_id=' + encodeURIComponent(runtimeLifecycle.operation.restart_id) : '';
        var payload = await lifecycleFetch('/api/lifecycle/status' + query);
        runtimeLifecycle.uiToken = payload.ui_token || '';
        var changed = runtimeLifecycle.instanceId && runtimeLifecycle.instanceId !== payload.instance_id;
        var operation = (payload.operations || [])[0];
        if (operation && operation.phase === 'completed' && operation.expected_new_instance_id !== payload.instance_id) {
            var previous = runtimeLifecycle.operation;
            if (previous && previous.restart_id === operation.restart_id
                && !['completed','denied','cancelled','failed'].includes(previous.phase)) throw new Error('服务实例身份尚未核实');
            // A result from an older instance is history, not this connection's
            // completion. It must not prevent observing the current service.
            operation = null;
        }
        runtimeLifecycle.instanceId = payload.instance_id;
        runtimeLifecycle.offlineAt = 0;
        runtimeLifecycle.serverDraining = !!payload.draining;
        runtimeLifecycle.supervisorUnavailable = payload.restart_available === false && operation
            && ['authorized','checkpointed','draining','stopping','starting','recovering'].includes(operation.phase);
        if (operation) acceptRuntimeLifecycleOperation(operation, {source:'status'});
        if (changed && payload.ready) {
            if (typeof reconcileRunStateFromServer === 'function') void reconcileRunStateFromServer({silent:true});
            if (typeof currentSessionId !== 'undefined' && currentSessionId && typeof switchSession === 'function') void switchSession(currentSessionId,{forceReload:true});
        }
    } catch(_) {
        if (runtimeLifecycle.operation && runtimeLifecycleIsBlocked() && !runtimeLifecycle.offlineAt) runtimeLifecycle.offlineAt = Date.now();
    } finally {
        runtimeLifecycle.busy = false; renderRuntimeLifecycle(); clearTimeout(runtimeLifecycle.timer);
        runtimeLifecycle.timer = setTimeout(refreshRuntimeLifecycle,runtimeLifecycleIsBlocked() ? 1000 : (document.hidden ? 8000 : 3000));
    }
}
function initRuntimeLifecycle() {
    try {
        runtimeLifecycle.dismissed = sessionStorage.getItem(runtimeLifecycleStorageKey() + ':dismissed') || '';
        var saved = JSON.parse(sessionStorage.getItem(runtimeLifecycleStorageKey()) || 'null');
        if (saved && Date.now()/1000 - Number(saved.created_at) < 86400) acceptRuntimeLifecycleOperation(saved, {source:'restore'});
    } catch(_) { /* no saved request */ }
    if (window.sugarAgentDesktop && window.sugarAgentDesktop.onLifecycleStatus) {
        window.sugarAgentDesktop.onLifecycleStatus(function(operation) {
            if (operation && operation.phase === 'completed') void refreshRuntimeLifecycle();
            else acceptRuntimeLifecycleOperation(operation);
        });
    }
    window.addEventListener('online',function() { void refreshRuntimeLifecycle(); });
    void refreshRuntimeLifecycle();
}
