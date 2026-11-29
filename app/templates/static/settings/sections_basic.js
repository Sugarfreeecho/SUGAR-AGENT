/* ═══════════════════════════════════════════════════════════════════════
   设置中心 · 分区（一）：常规 / 模型 / 技能
   ═══════════════════════════════════════════════════════════════════════ */
(function () {
  'use strict';
  const A = window.MyAgentSettings;
  const { t, esc, api, W, icon, toast, reportError, askConfirm, openDialog, closeDialog, dialogValue, reload } = A;

  const LS = {
    theme: 'myagent-theme', font: 'myagent-font-level', list: 'myagent-session-list-mode',
    groupby: 'myagent-session-group-by',
    perm: 'myagent-new-session-permission-mode', model: 'myagent-new-session-model-profile',
  };
  const readLS = (key, fallback) => {
    try { const v = localStorage.getItem(key); return v === null ? fallback : v; } catch (e) { return fallback; }
  };
  const writeLS = (key, value) => { try { localStorage.setItem(key, value); } catch (e) { /* ignore */ } };

  const themeValue = () => {
    const raw = readLS(LS.theme, 'light');
    return raw === 'deep-dark' ? 'dark' : (raw === 'purple' || raw === 'dark') ? 'purple' : 'light';
  };
  const applyUiPrefs = () => {
    const root = document.documentElement;
    const theme = themeValue();
    root.classList.remove('theme-light', 'theme-dark', 'theme-purple');
    root.classList.add(theme === 'dark' ? 'theme-dark' : theme === 'purple' ? 'theme-purple' : 'theme-light');
    A.applyStFontSize(A.storedFontPx());
  };

  /* ── 字号：px 为准，同时维护旧的 0/1/2 档位键（老读者不受影响）────────── */
  const levelForPx = (px) => {
    const hit = A.FONT_LEVEL_PX.indexOf(px);
    if (hit >= 0) return hit;
    return px <= 15 ? 0 : (px <= 16 ? 1 : 2);
  };
  const updateStepperLimits = (px) => {
    const each = (sel, fn) => Array.prototype.forEach.call(document.querySelectorAll(sel), fn);
    each('[data-act="font-up"]', (b) => { b.disabled = px >= A.FONT_MAX; });
    each('[data-act="font-down"]', (b) => { b.disabled = px <= A.FONT_MIN; });
  };
  const setFontSize = (px) => {
    const next = A.clampFont(Math.round(px));
    A.setPrefs({ fontPx: String(next), font: String(levelForPx(next)) });
    A.applyStFontSize(next);
    const input = document.querySelector('[data-act="font-size-input"]');
    if (input && input.value !== String(next)) input.value = String(next);
    updateStepperLimits(next);
    return next;
  };

  /* ── 常规 ───────────────────────────────────────────────────────────── */
  A.registerSection({
    id: 'general', icon: 'general', zh: '常规', en: 'General', mode: 'instant',
    zhSub: '界面和两个常用默认值，改完立即生效。', enSub: 'Appearance and everyday defaults. Applied instantly.',
    async load() {
      const [modelResult, permissionResult] = await Promise.allSettled([api('/api/model_profiles'), api('/api/security/permissions')]);
      const profiles = modelResult.status === 'fulfilled' ? modelResult.value.profiles || [] : [];
      const defaultPermission = permissionResult.status === 'fulfilled' ? permissionResult.value.mode || 'ask_for_approval' : 'ask_for_approval';
      return {
        profiles,
        theme: themeValue(),
        fontPx: A.storedFontPx(),
        list: readLS(LS.list, 'detailed') === 'compact' ? 'compact' : 'detailed',
        groupby: readLS(LS.groupby, 'time') === 'workdir' ? 'workdir' : 'time',
        lang: A.lang,
        perm: readLS(LS.perm, '') || defaultPermission,
        model: readLS(LS.model, ''),
      };
    },
    render(d) {
      const themeOpts = [
        { v: 'light', t: t('浅色', 'Light') },
        { v: 'purple', t: t('紫色', 'Purple') },
        { v: 'dark', t: t('深色', 'Dark') },
      ];
      const permLabel = Object.fromEntries(A.permissionOptions().map((option) => [option.v, option.t]));
      const profileOptions = d.profiles.map((p) => '<option value="' + esc(p.id) + '"' + (d.model === p.id ? ' selected' : '') + '>' +
        esc(p.name || p.model) + '</option>').join('');
      return W.card(t('界面', 'Interface'), t('与聊天页共享', 'Shared with chat'),
        W.row(t('界面风格', 'Theme'), '', W.seg('theme', d.theme, themeOpts)) +
        W.row(t('字号', 'Font size'),
          t(A.FONT_MIN + '–' + A.FONT_MAX + ' px，可直接输入数字，或点右侧箭头逐级调',
            'Type a value (' + A.FONT_MIN + '–' + A.FONT_MAX + ' px) or use the arrows'),
          W.fontStepper(d.fontPx)) +
        W.row(t('会话列表', 'Session list'), '', W.seg('list', d.list, [{ v: 'compact', t: t('紧凑', 'Compact') }, { v: 'detailed', t: t('详细', 'Detailed') }])) +
        W.row(t('会话分组', 'Session grouping'), '', W.seg('groupby', d.groupby, [{ v: 'time', t: t('按时间', 'By time') }, { v: 'workdir', t: t('按工作目录', 'By workspace folder') }])) +
        W.row(t('语言', 'Language'), '', W.seg('lang', d.lang, [{ v: 'zh', t: '中文' }, { v: 'en', t: 'English' }]))) +
        W.card(t('新会话默认', 'New-session defaults'), t('只影响以后新建的会话', 'New sessions only'),
          W.row(t('权限模式', 'Permission mode'),
            d.perm ? permLabel[d.perm] || d.perm : t('跟随聊天页设置', 'Follows the chat page'),
            W.seg('perm', d.perm || 'ask_for_approval', A.permissionOptions()), 'lg') +
          W.row(t('模型档案', 'Model profile'), t('列表第一项为默认', 'First item is the default'),
            '<select class="st-input" data-act="select" data-key="model" style="width:192px">' +
            '<option value="">' + t('跟随列表第一项', 'Follow first item') + '</option>' + profileOptions + '</select>')) +
        W.note(t('权限模式的详细含义见「安全与权限」。', 'See Security for what each mode means.'));
    },
    onSeg(key, value) {
      if (key === 'lang') {
        const next = value === 'en' ? 'en' : 'zh';
        A.setPref('lang', next === 'en' ? 'en' : 'zh-CN');   /* 宿主聊天页同步切语言 */
        setTimeout(() => window.location.reload(), 50);      /* 先让偏好消息发出去，再重载本页以重刷文案 */
        return;
      }
      if (key === 'theme') {
        A.setPref('theme', value === 'dark' ? 'deep-dark' : value === 'purple' ? 'purple' : 'light');
        applyUiPrefs();
        toast(t('主题已切换', 'Theme switched'));
        reload();
        return;
      }
      if (key === 'list') { A.setPref('list', value === 'compact' ? 'compact' : 'detailed'); toast(t('会话列表已切换', 'Session list updated')); reload(); return; }
      if (key === 'groupby') { A.setPref('groupby', value === 'workdir' ? 'workdir' : 'time'); toast(t('会话分组已切换', 'Session grouping updated')); reload(); return; }
      if (key === 'perm') { writeLS(LS.perm, value); A.notifyHostPrefs(); toast(t('新会话默认权限已保存', 'Default permission saved')); reload(); return; }
    },
    /* 边输边生效：空串先不动，等离焦 / 回车时由 after() 里的 commit 规范化 */
    onFontInput(raw) {
      const n = parseInt(raw, 10);
      if (isNaN(n)) return;
      setFontSize(n);
    },
    onAction(act, el) {
      if (act === 'font-up') { toast(t('字号：', 'Font size: ') + setFontSize(A.storedFontPx() + 1) + ' px'); return; }
      if (act === 'font-down') { toast(t('字号：', 'Font size: ') + setFontSize(A.storedFontPx() - 1) + ' px'); return; }
      if (act !== 'select') return;
      if (el.dataset.key === 'model') {
        if (el.value) writeLS(LS.model, el.value); else { try { localStorage.removeItem(LS.model); } catch (e) { /* ignore */ } }
        toast(t('默认模型已保存', 'Default model saved'));
      }
    },
    after(root) {
      const input = root.querySelector('[data-act="font-size-input"]');
      if (!input) return;
      let last = A.storedFontPx();
      updateStepperLimits(last);
      const commit = () => {
        const raw = String(input.value || '').trim();
        if (raw === '') { input.value = String(last); return; }   /* 清空就退回上一个有效值 */
        const next = setFontSize(parseInt(raw, 10));
        if (next !== last) { last = next; toast(t('字号：', 'Font size: ') + next + ' px'); }
      };
      input.addEventListener('blur', commit);
      input.addEventListener('change', commit);
      input.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') { ev.preventDefault(); commit(); input.blur(); }
      });
    },
  });

  /* ── 模型 ───────────────────────────────────────────────────────────── */
  /* Chat Completions 对外按 AI SDK 的写法叫 openai-completions；后端
     （llm.transport / model_profiles）会把它归一到 openai-compatible 存档。 */
  const LLM_TYPES = ['openai-completions', 'openai-responses', 'anthropic'];
  const DEFAULT_BASE_URL = 'http://models.ascend.huawei.com/v1';
  /* 华为域名没有上报窗口时的默认值：200K 窗口 / 180K 压缩阈值 / 20K 输出。 */
  const HUAWEI_LIMITS = { model_context_window: 200000, context_window: 180000, max_output_tokens: 20000 };
  const REASONING_EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'];

  function llmTypeForUi(raw) {
    const key = String(raw || '').trim().toLowerCase();
    if (key === 'openai-compatible' || key === 'openai_compatible' || key === 'openai'
      || key === 'compatible' || key === 'chat-completions' || key === 'local') return 'openai-completions';
    return LLM_TYPES.indexOf(key) >= 0 ? key : 'openai-completions';
  }

  function isHuaweiBaseUrl(url) {
    const text = String(url || '').trim();
    if (!text) return false;
    try {
      const host = new URL(text).hostname.toLowerCase();
      return ['huawei.com', 'huaweicloud.com', 'myhuaweicloud.com']
        .some((domain) => host === domain || host.endsWith('.' + domain));
    } catch (error) {
      return /huawei/i.test(text);
    }
  }

  function huaweiLimitDefaults(url) {
    const apply = isHuaweiBaseUrl(url);
    return {
      model_context_window: apply ? String(HUAWEI_LIMITS.model_context_window) : '',
      context_window: apply ? String(HUAWEI_LIMITS.context_window) : '',
      max_output_tokens: apply ? String(HUAWEI_LIMITS.max_output_tokens) : '',
    };
  }

  /* 连通性探测的判定词表与着色。后端只回 state，中英文案留在前端，
     免得改一个字也要跑一趟 Python。 */
  const CONNECT_STATE_ZH = {
    available: '可用', throttled: '暂时限流', region: '地区受限',
    auth: '认证失败', unavailable: '不可用', rejected: '请求被拒', unknown: '未知',
  };
  const CONNECT_STATE_EN = {
    available: 'Reachable', throttled: 'Rate-limited', region: 'Region-blocked',
    auth: 'Auth failed', unavailable: 'Unavailable', rejected: 'Request rejected', unknown: 'Unknown',
  };
  function connectStateText(state) {
    return t(CONNECT_STATE_ZH[state] || '未知', CONNECT_STATE_EN[state] || 'Unknown');
  }
  function connectKind(state) {
    if (state === 'available') return 'ok';
    if (state === 'throttled' || state === 'region') return 'warn';
    return 'err';
  }
  function describeConnectivity(probe) {
    // 总耗时用不换行空格绑住数字：220px 的控件列放不下一整行时，
    // 折行应该发生在「·」后面，而不是把「总」和「1180ms」拆成两行。
    const total = t('总', 'total') + '\u00a0' + (probe.latency_ms || 0) + 'ms';
    const timing = probe.state === 'available'
      ? ' · ' + t('首字 ', 'first token ') + (probe.ttft_ms || 0) + 'ms · ' + total
      : ' · ' + (probe.http_status ? 'HTTP ' + probe.http_status + ' · ' : '') + total;
    return connectStateText(probe.state) + timing;
  }
  function renderConnectivity(host, probe) {
    if (!host) return;
    const detail = String(probe.detail || '').trim();
    host.innerHTML = W.status(connectKind(probe.state), esc(describeConnectivity(probe))) +
      (detail ? '<div class="st-hint" style="margin-top:2px">' + esc(detail) + '</div>' : '');
  }

  function modelField(label, hint, control, required) {
    const status = required ? 'required' : 'optional';
    return W.row(esc(label) + ' <span class="st-field-status ' + status + '" data-field-status="' + status + '">' +
      (required ? t('必填', 'Required') : t('选填', 'Optional')) + '</span>', hint, control);
  }

  function modelJson(field, label) {
    const text = dialogValue(field);
    let value;
    try { value = JSON.parse(text || '{}'); }
    catch (error) { throw new Error(label + t('必须是有效 JSON', ' must be valid JSON')); }
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      throw new Error(label + t('必须是 JSON 对象', ' must be a JSON object'));
    }
    return value;
  }

  function modelDialog(profile) {
    const p = profile || {};
    const isNew = !profile;
    /* 新档案：API 地址预填当前向导用的华为 ascend 网关，窗口/阈值/输出按域名给默认值。 */
    const initialBaseUrl = String(p.base_url || DEFAULT_BASE_URL);
    const autoLimits = isNew ? huaweiLimitDefaults(initialBaseUrl) : null;
    const selectedEffort = REASONING_EFFORTS.includes(p.reasoning_effort) ? p.reasoning_effort : 'high';
    let capabilityAutomatic = p.capability_source !== 'manual';
    const capabilityText = A.lang === 'en' && p.capability_description_en
      ? p.capability_description_en : p.capability_description || '';
    openDialog({
      title: isNew ? t('添加模型', 'Add model') : t('编辑模型', 'Edit model') + ' · ' + (p.name || p.model),
      sub: isNew
        ? t('API 地址、密钥和模型名称必填；其他选填，可保持默认。', 'Endpoint, API key and model name are required; other fields are optional.')
        : t('API 地址和模型名称必填；已配置的密钥可留空保留。其他字段按标识填写。', 'Endpoint and model name are required; leave a configured key empty to keep it.'),
      okText: t('保存', 'Save'),
      body:
        modelField(t('API 类型', 'API type'), t('按服务商要求选择协议', 'Select the protocol required by your provider'),
          '<select class="st-input" data-field="llm_type">' +
          LLM_TYPES.map((v) => '<option value="' + v + '"' + (llmTypeForUi(p.llm_type) === v ? ' selected' : '') + '>' + v + '</option>').join('') +
          '</select>', true) +
        modelField(t('API 地址', 'API base URL'), t('模型服务的接口地址', 'Model service endpoint'),
          '<input class="st-input" data-field="base_url" value="' + esc(initialBaseUrl) + '" placeholder="' + esc(DEFAULT_BASE_URL) + '">', true) +
        modelField('API Key', p.api_key_set ? t('已配置，留空表示不修改', 'Configured — leave empty to keep') : t('密钥只写，保存后不再回显', 'Write-only'),
          '<input class="st-input" type="password" data-field="api_key" placeholder="' + (p.api_key_set ? '••••••' : 'sk-…') + '">', !p.api_key_set) +
        modelField(t('模型名称', 'Model name'), t('实际发送给接口的 model', 'Sent as the "model" field'),
          '<div class="st-model-field-stack">' +
            '<input class="st-input" data-field="model" value="' + esc(p.model || '') + '">' +
            '<div class="st-model-connect-row">' +
              W.btn(t('从接口获取', 'Fetch'), 'model-fetch') +
              W.btn(t('测试连通', 'Test'), 'model-connect') +
            '</div>' +
            '<div class="st-hint" data-model-test-status role="status"></div>' +
          '</div>', true) +
        W.adv(t('高级设置', 'Advanced'),
          modelField(t('方案名称', 'Profile name'), t('留空使用模型名称', 'Defaults to model name'), '<input class="st-input" data-field="name" value="' + esc(p.name || '') + '">') +
          modelField(t('模型总窗口', 'Model window limit'), '', '<input class="st-input" data-field="model_context_window" value="' + esc(p.model_context_window || (autoLimits ? autoLimits.model_context_window : '')) + '">' +
            W.btn(t('探测窗口', 'Probe limit'), 'model-probe')) +
          modelField(t('上下文长度（压缩阈值）', 'Context length (compaction threshold)'), t('达到此长度时压缩上下文；留空保留现有值或使用默认值', 'Compact at this length; keep existing value or default when empty'), '<input class="st-input" data-field="context_window" value="' + esc(p.context_window || (autoLimits ? autoLimits.context_window : '')) + '" placeholder="180000">') +
          modelField(t('输出上限', 'Max output'), '', '<input class="st-input" data-field="max_output_tokens" value="' + esc(p.max_output_tokens || (autoLimits ? autoLimits.max_output_tokens : '')) + '" placeholder="20000">') +
          modelField(t('温度', 'Temperature'), '', '<input class="st-input" data-field="temperature" value="' + esc(p.temperature == null ? '' : p.temperature) + '" placeholder="0.7">') +
          modelField(t('推理强度', 'Reasoning effort'), t('默认开启思考；强度取决于模型支持', 'Thinking is enabled by default; supported effort varies by model'),
            '<select class="st-input" data-field="reasoning_effort">' + REASONING_EFFORTS.map((value) => '<option value="' + value + '"' +
              (selectedEffort === value ? ' selected' : '') + '>' + value + '</option>').join('') + '</select>') +
          modelField('Responses ' + t('隐私', 'privacy'), t('禁止服务端存储，固定发送 store=false', 'Disable server storage (store=false)'),
            '<input type="checkbox" data-field="responses_store_disabled"' + (p.responses_store_disabled ? ' checked' : '') + '>') +
          modelField('System prompt', '', '<select class="st-input" data-field="system_prompt_mode">' +
            ['auto', 'merge', 'preserve'].map((v) => '<option value="' + v + '"' + ((p.system_prompt_mode || 'auto') === v ? ' selected' : '') + '>' + v + '</option>').join('') + '</select>') +
          modelField(t('多模态', 'Multimodal'), t('auto 按模型表识别；enabled 手动指定；disabled 关闭', 'Auto: model table; enabled: manual; disabled: off'),
            '<select class="st-input" data-field="multimodal_mode">' + ['auto', 'enabled', 'disabled'].map((v) => '<option value="' + v + '"' +
              ((p.multimodal_mode || 'auto') === v ? ' selected' : '') + '>' + v + '</option>').join('') + '</select>') +
          modelField(t('输入类型', 'Input modalities'), '', ['text', 'image', 'audio', 'video', 'file'].map((v) =>
            '<label><input type="checkbox" data-input-modality="' + v + '"' +
            ((p.configured_input_modalities || ['text']).indexOf(v) >= 0 ? ' checked' : '') + '> ' + v + '</label>').join(' ')) +
          modelField(t('能力说明', 'Capabilities'), t('自动生成内容已填入；可修改或恢复自动', 'Automatic description is shown; edit it or restore automatic mode'),
            '<div class="st-model-field-stack"><textarea class="st-input" data-field="capability_description" placeholder="' +
            t('模型表暂无能力信息，可自行填写', 'No model-table metadata; enter a description') + '">' + esc(capabilityText) + '</textarea>' +
            W.btn(t('恢复自动', 'Restore automatic'), 'model-capability-auto', 'sm text') + '</div>') +
          modelField(t('额外请求头 JSON', 'Extra headers JSON'), t('JSON 对象；留空或 {} 表示不添加请求头', 'JSON object; empty or {} adds no custom headers'),
            '<textarea class="st-input st-mono" data-field="headers_json" spellcheck="false">' + esc(JSON.stringify(p.headers || {}, null, 2)) + '</textarea>') +
          modelField(t('额外请求体 JSON', 'Extra body JSON'), t('JSON 对象；用于接口额外参数', 'JSON object for additional request parameters'),
            '<textarea class="st-input st-mono" data-field="extra_body_json" spellcheck="false">' + esc(p.extra_body_json || '{}') + '</textarea>')) +
        '<div data-model-probe-status role="status"></div>',
      onOk: async () => {
        const model = dialogValue('model');
        const baseUrl = dialogValue('base_url');
        if (!model) { toast(t('请填写模型名称', 'Model name is required'), true); return true; }
        if (!baseUrl) { toast(t('请填写 API 地址', 'API base URL is required'), true); return true; }
        const payload = { model, base_url: baseUrl, id: p.id, name: dialogValue('name') || model, llm_type: dialogValue('llm_type') || 'openai-completions' };
        const key = dialogValue('api_key');
        if (!key && !p.api_key_set) { toast(t('请填写 API Key', 'API key is required'), true); return true; }
        if (key) payload.api_key = key;
        const cw = dialogValue('context_window'); if (cw) payload.context_window = Number(cw);
        const mo = dialogValue('max_output_tokens'); if (mo) payload.max_output_tokens = Number(mo);
        const windowLimit = dialogValue('model_context_window'); if (windowLimit) payload.model_context_window = Number(windowLimit);
        const temp = dialogValue('temperature'); payload.temperature = temp === '' ? '' : Number(temp);
        payload.thinking_mode = 'enabled';
        payload.reasoning_effort = dialogValue('reasoning_effort');
        payload.system_prompt_mode = dialogValue('system_prompt_mode');
        payload.multimodal_mode = dialogValue('multimodal_mode');
        payload.input_modalities = Array.from(document.querySelectorAll('#st-dlg-body [data-input-modality]:checked')).map((el) => el.dataset.inputModality);
        payload.capability_description = dialogValue('capability_description');
        if (capabilityAutomatic) payload.capability_description = '';
        payload.headers = modelJson('headers_json', t('额外请求头', 'Extra headers'));
        const extraBody = modelJson('extra_body_json', t('额外请求体', 'Extra body'));
        payload.extra_body_json = Object.keys(extraBody).length ? dialogValue('extra_body_json') : '';
        payload.responses_store_disabled = document.querySelector('#st-dlg-body [data-field="responses_store_disabled"]').checked;
        await api('/api/model_profiles', { method: 'POST', body: payload });
        toast(t('已保存并生效', 'Saved'));
        reload();
      },
      onSeg: () => false,
    });
    const body = document.getElementById('st-dlg-body');
    body.querySelectorAll('.st-row').forEach((row, index) => {
      const label = row.querySelector('.st-label');
      label.id = 'st-model-label-' + index;
      const required = !!row.querySelector('[data-field-status="required"]');
      row.querySelectorAll('[data-field]').forEach((field) => {
        field.setAttribute('aria-labelledby', label.id);
        field.required = required;
        field.setAttribute('aria-required', String(required));
      });
    });
    /* 新建档案时随 API 地址切换默认窗口：只覆盖自动填进去的值，用户手改过的保持不动。 */
    if (isNew) {
      const baseInput = body.querySelector('[data-field="base_url"]');
      let appliedLimits = autoLimits;
      baseInput.addEventListener('change', () => {
        const nextLimits = huaweiLimitDefaults(baseInput.value);
        ['model_context_window', 'context_window', 'max_output_tokens'].forEach((field) => {
          const input = body.querySelector('[data-field="' + field + '"]');
          if (!input) return;
          const current = String(input.value || '').trim();
          if (current === '' || current === appliedLimits[field]) input.value = nextLimits[field];
        });
        appliedLimits = nextLimits;
      });
    }
    const capability = body.querySelector('[data-field="capability_description"]');
    let capabilityEpoch = 0, capabilityTimer = null;
    capability.addEventListener('input', () => { capabilityAutomatic = false; capabilityEpoch++; });
    const updateCapability = async () => {
      if (!capabilityAutomatic) return;
      const epoch = ++capabilityEpoch;
      try {
        const response = await api('/api/model_profiles/capabilities', { method: 'POST', body: {
          model: dialogValue('model'), name: dialogValue('name'), context_window: Number(dialogValue('context_window')) || 0,
        } });
        if (epoch !== capabilityEpoch || !capabilityAutomatic || !capability.isConnected) return;
        const data = response.capabilities || {};
        capability.value = (A.lang === 'en' ? data.capability_description_en : data.capability_description) || '';
      } catch (error) { if (epoch === capabilityEpoch && capability.isConnected) reportError(error); }
    };
    ['model', 'name', 'context_window'].forEach((field) => {
      body.querySelector('[data-field="' + field + '"]').addEventListener('input', () => {
        capabilityEpoch++;
        clearTimeout(capabilityTimer);
        capabilityTimer = setTimeout(updateCapability, 200);
      });
    });
    body.querySelector('[data-act="model-capability-auto"]').addEventListener('click', () => {
      capabilityAutomatic = true;
      clearTimeout(capabilityTimer);
      updateCapability();
    });
    const probeBtn = body && body.querySelector('[data-act="model-probe"]');
    if (probeBtn) probeBtn.addEventListener('click', async () => {
      const status = body.querySelector('[data-model-probe-status]');
      probeBtn.disabled = true;
      status.textContent = t('正在探测…', 'Probing…');
      try {
        const response = await api('/api/model_profiles/probe', { method: 'POST', body: {
          profile_id: p.id || '',
          base_url: dialogValue('base_url'), api_key: dialogValue('api_key'), model: dialogValue('model'),
          llm_type: dialogValue('llm_type'), model_context_window: dialogValue('model_context_window'),
        } });
        const result = response.model || {};
        const limit = body.querySelector('[data-field="model_context_window"]');
        if (result.model_context_window || result.context_window) {
          limit.value = String(result.model_context_window || result.context_window);
          limit.dataset.autoValue = limit.value;
        }
        const detail = String(result.probe_error || '').trim();
        status.textContent = detail ? t('上下文探测失败，已使用列表/默认窗口：', 'Context probe failed; using listed/default window: ') + detail
          : result.probe_attempted === false ? t('已读取列表/默认窗口；填写密钥后可探测接口。', 'Using listed/default limits; provide a key to probe the endpoint.')
            : t('探测完成', 'Probe completed');
      } catch (error) { status.textContent = String(error.message || error); }
      finally { probeBtn.disabled = false; }
    });
    const connectBtn = body && body.querySelector('[data-act="model-connect"]');
    if (connectBtn) connectBtn.addEventListener('click', async () => {
      const status = body.querySelector('[data-model-test-status]');
      const model = dialogValue('model');
      const baseUrl = dialogValue('base_url');
      if (!model) { toast(t('请填写模型名称', 'Model name is required'), true); return; }
      if (!baseUrl) { toast(t('请填写 API 地址', 'API base URL is required'), true); return; }
      let headers = {};
      let extraBody = {};
      try {
        headers = modelJson('headers_json', t('额外请求头', 'Extra headers'));
        extraBody = modelJson('extra_body_json', t('额外请求体', 'Extra body'));
      } catch (error) { toast(String(error.message || error), true); return; }
      connectBtn.disabled = true;
      if (status) status.innerHTML = W.status('warn', esc(t('正在测试…', 'Testing…')));
      try {
        const response = await api('/api/model_profiles/connectivity', { method: 'POST', body: {
          id: p.id, base_url: baseUrl, api_key: dialogValue('api_key'), model: model,
          llm_type: dialogValue('llm_type'), headers: headers, extra_body: extraBody,
        } });
        renderConnectivity(status, response.probe || {});
      } catch (error) {
        if (status) status.innerHTML = W.status('err', esc(String(error.message || error)));
      } finally { connectBtn.disabled = false; }
    });
    const fetchBtn = body && body.querySelector('[data-act="model-fetch"]');
    /* ── 「从接口获取」：模型列表放进自绘菜单，筛选框属于菜单本身 ─────────────
       旧做法是给「模型名称」输入框挂 <datalist>：浏览器会拿框里已有的文字去筛
       选项，编辑已有档案时框里本来就填着模型名，列表几乎被筛空；而且真正能筛
       的地方是模型名称框，用户没法在列表里搜。现在筛选框独立在菜单里，模型名
       称框只负责最终取值。 */
    const modelInput = body.querySelector('[data-field="model"]');
    let modelMenu = null;
    let discoveredModels = [];

    function closeModelMenu() {
      if (!modelMenu) return;
      document.removeEventListener('pointerdown', onModelMenuOutside, true);
      window.removeEventListener('resize', placeModelMenu);
      body.removeEventListener('scroll', placeModelMenu);
      modelMenu.remove();
      modelMenu = null;
    }
    function placeModelMenu() {
      if (!modelMenu || modelMenu.hidden || !modelInput) return;
      const MARGIN = 12, GAP = 6;
      const rect = modelInput.getBoundingClientRect();
      const width = Math.max(rect.width, 300);
      modelMenu.style.width = width + 'px';
      modelMenu.style.left = Math.max(MARGIN, Math.min(rect.left, window.innerWidth - width - MARGIN)) + 'px';
      /* 高度必须先松开上一次的上限再量：否则收缩过一次后就再也长不回去。
         模型名称框在档案弹窗里靠近窗口底部，写死 288px 的列表会直接顶出可视区，
         底部选项和脚注都看不见，所以这里按上下真实剩余空间决定朝哪边、能有多高。 */
      modelMenu.style.maxHeight = '';
      const natural = modelMenu.offsetHeight || 288;
      const below = window.innerHeight - rect.bottom - GAP - MARGIN;
      const above = rect.top - GAP - MARGIN;
      /* 下方放不下整张菜单、且上方更宽裕时向上翻；两边都不够就压到放得下的高度 */
      const openUp = below < natural && above > below;
      const room = Math.max(openUp ? above : below, 0);
      const height = Math.min(natural, Math.max(room, 96), window.innerHeight - MARGIN * 2);
      modelMenu.style.maxHeight = height + 'px';
      const top = openUp ? rect.top - GAP - height : rect.bottom + GAP;
      modelMenu.style.top = Math.max(MARGIN, Math.min(top, window.innerHeight - MARGIN - height)) + 'px';
    }
    function onModelMenuOutside(event) {
      if (!modelMenu) return;
      if (modelMenu.contains(event.target)) return;
      if (modelInput && modelInput.contains(event.target)) return;
      if (fetchBtn && fetchBtn.contains(event.target)) return;
      closeModelMenu();
    }
    function pickDiscoveredModel(id) {
      if (!modelInput) return;
      modelInput.value = id;
      /* 走一遍 input 事件，能力说明等联动逻辑照常刷新 */
      modelInput.dispatchEvent(new Event('input', { bubbles: true }));
      closeModelMenu();
      modelInput.focus();
    }
    function renderDiscoveredModels(keyword) {
      if (!modelMenu) return;
      const host = modelMenu.querySelector('[data-model-list]');
      const needle = String(keyword || '').trim().toLowerCase();
      const rows = discoveredModels.filter((m) => !needle || String(m.id || '').toLowerCase().indexOf(needle) >= 0);
      host.innerHTML = rows.length
        ? rows.map((m) => '<button type="button" class="st-model-option" role="option" data-model-id="' + esc(m.id) + '">' +
            '<span class="st-model-option-name">' + esc(m.id) + '</span>' +
            (m.context_window ? '<span class="st-model-option-meta">' + esc(String(m.context_window)) + ' ctx</span>' : '') +
          '</button>').join('')
        : '<div class="st-model-menu-empty">' + esc(t('没有匹配的模型', 'No matching models')) + '</div>';
      const count = modelMenu.querySelector('[data-model-count]');
      if (count) count.textContent = rows.length + ' / ' + discoveredModels.length;
      /* 筛完列表变短了，高度上限和上下朝向都要跟着重算，别留下半屏空白 */
      placeModelMenu();
    }
    function openModelMenu(models) {
      discoveredModels = models;
      if (!modelMenu) {
        modelMenu = document.createElement('div');
        modelMenu.className = 'st-model-menu';
        modelMenu.innerHTML =
          '<div class="st-model-menu-search">' + icon('search', 13) +
            '<input type="text" data-model-filter autocomplete="off" spellcheck="false" placeholder="' +
            esc(t('筛选模型…', 'Filter models…')) + '" aria-label="' + esc(t('筛选模型', 'Filter models')) + '">' +
          '</div>' +
          '<div class="st-model-menu-list" data-model-list role="listbox"></div>' +
          '<div class="st-model-menu-foot"><span data-model-hint></span><span data-model-count></span></div>';
        body.appendChild(modelMenu);
        modelMenu.querySelector('[data-model-filter]').addEventListener('input', (event) => renderDiscoveredModels(event.target.value));
        modelMenu.addEventListener('click', (event) => {
          const option = event.target.closest('[data-model-id]');
          if (option) pickDiscoveredModel(option.dataset.modelId);
        });
        modelMenu.addEventListener('keydown', (event) => {
          if (event.key === 'Escape') {
            event.preventDefault();
            closeModelMenu();
            if (modelInput) modelInput.focus();
            return;
          }
          if (event.key === 'Enter') {
            event.preventDefault();
            const first = modelMenu.querySelector('[data-model-id]');
            if (first) pickDiscoveredModel(first.dataset.modelId);
          }
        });
        document.addEventListener('pointerdown', onModelMenuOutside, true);
        window.addEventListener('resize', placeModelMenu);
        body.addEventListener('scroll', placeModelMenu);
      }
      const hint = modelMenu.querySelector('[data-model-hint]');
      if (hint) {
        hint.textContent = p.api_key_set && !dialogValue('api_key')
          ? t('使用已保存的密钥', 'Using the saved key') : '';
      }
      const filter = modelMenu.querySelector('[data-model-filter]');
      if (filter) filter.value = '';
      renderDiscoveredModels('');
      modelMenu.hidden = false;
      placeModelMenu();
      requestAnimationFrame(() => { if (filter) filter.focus(); });
    }

    if (fetchBtn) {
      fetchBtn.addEventListener('click', async () => {
        const baseUrl = dialogValue('base_url');
        if (!baseUrl) { toast(t('请先填写 API 地址', 'Fill the API base URL first'), true); return; }
        fetchBtn.disabled = true;
        fetchBtn.textContent = t('获取中…', 'Fetching…');
        try {
          /* 编辑已有档案且没重新填密钥时带上 profile_id：后端用存档里的那份，
             不必为了列一次模型再敲一遍 Key（留空发请求就是那个 401 的来源）。 */
          const res = await api('/api/model_profiles/discover', {
            method: 'POST',
            body: { base_url: baseUrl, api_key: dialogValue('api_key'), profile_id: p.id || '' },
          });
          const models = res.models || [];
          if (!models.length) { toast(t('接口没有返回模型', 'No models returned'), true); return; }
          openModelMenu(models);
        } catch (err) { reportError(err); } finally {
          fetchBtn.disabled = false;
          fetchBtn.textContent = t('从接口获取', 'Fetch');
        }
      });
    }
  }

  /* ── 模型档案排序：拖手柄 / ↑↓ 键（旧「高级设置」页的 drag-drop 平移过来）───── */
  const GRIP_SVG = '<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">' +
    '<circle cx="6" cy="4" r="1.25"/><circle cx="10" cy="4" r="1.25"/>' +
    '<circle cx="6" cy="8" r="1.25"/><circle cx="10" cy="8" r="1.25"/>' +
    '<circle cx="6" cy="12" r="1.25"/><circle cx="10" cy="12" r="1.25"/></svg>';
  let profileDrag = null;
  const profileAnimations = new WeakMap();

  function animateProfileRows(rows, before) {
    const after = new Map(rows.map((row) => [row, row.getBoundingClientRect()]));
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    rows.forEach((row) => {
      const prev = before.get(row);
      if (!prev) return;
      const dy = prev.top - after.get(row).top;
      if (!dy) return;
      profileAnimations.set(row, row.animate([
        { transform: 'translateY(' + dy + 'px)' }, { transform: 'none' },
      ], { duration: 160, easing: 'cubic-bezier(.2,.8,.2,1)' }));
    });
  }

  function wireProfileReorder(root, d) {
    const list = root.querySelector('[data-profile-list]');
    if (!list) return;
    const rows = () => Array.from(list.children);
    const domIds = () => rows().map((row) => row.dataset.profileId);
    let savedIds = domIds(), pendingIds = null, saving = false, saveTimer = null;
    let dragFrame = null, dragY = 0;
    const syncOrder = () => {
      const byId = new Map((d.profiles || []).map((profile) => [String(profile.id), profile]));
      d.profiles = domIds().map((id, index) => {
        const profile = byId.get(id);
        if (profile) profile.priority = index + 1;
        return profile;
      }).filter(Boolean);
      if (list.isConnected) window.__lastProfiles = d.profiles;
      rows().forEach((row, index) => { row.querySelector('[data-profile-default]').hidden = index !== 0; });
    };
    const restore = (ids = savedIds) => {
      const all = rows();
      const before = new Map(all.map((row) => [row, row.getBoundingClientRect()]));
      all.forEach((row) => { const animation = profileAnimations.get(row); if (animation) animation.cancel(); });
      const byId = new Map(all.map((row) => [row.dataset.profileId, row]));
      ids.forEach((id) => { if (byId.has(id)) list.appendChild(byId.get(id)); });
      animateProfileRows(all, before);
      syncOrder();
    };
    const savePending = async () => {
      if (saving || !pendingIds) return;
      const ids = pendingIds;
      pendingIds = null;
      if (JSON.stringify(ids) === JSON.stringify(savedIds)) return;
      saving = true;
      list.setAttribute('aria-busy', 'true');
      try {
        await api('/api/model_profiles/reorder', { method: 'POST', body: { ordered_ids: ids } });
        savedIds = ids;
        if (!pendingIds && list.isConnected) toast(t('顺序已保存', 'Order saved'));
      } catch (error) {
        pendingIds = null;
        restore();
        if (list.isConnected) reportError(error);
      } finally {
        saving = false;
        list.removeAttribute('aria-busy');
        if (pendingIds) savePending();
      }
    };
    const persist = (ids) => {
      pendingIds = ids;
      clearTimeout(saveTimer);
      saveTimer = setTimeout(savePending, 120);
    };
    const moveRow = (row, target, after) => {
      if (row === target || (after ? row.previousElementSibling === target : row.nextElementSibling === target)) return;
      const all = rows();
      const before = new Map(all.map((r) => [r, r.getBoundingClientRect()]));
      all.forEach((r) => { const animation = profileAnimations.get(r); if (animation) animation.cancel(); });
      if (after) list.insertBefore(row, target.nextSibling);
      else list.insertBefore(row, target);
      animateProfileRows(all, before);
      syncOrder();
    };
    const moveDraggedRow = () => {
      dragFrame = null;
      if (!profileDrag || profileDrag.row.parentNode !== list) return;
      const others = rows().filter((row) => row !== profileDrag.row);
      const top = list.getBoundingClientRect().top + list.clientTop;
      const target = others.find((row) => dragY < top + row.offsetTop + row.offsetHeight / 2);
      if (target) moveRow(profileDrag.row, target, false);
      else if (others.length) moveRow(profileDrag.row, others[others.length - 1], true);
    };

    rows().forEach((row) => {
      const handle = row.querySelector('.st-drag-handle');
      if (!handle) return;
      handle.draggable = true;
      handle.addEventListener('dragstart', (ev) => {
        profileDrag = { row, dropped: false, beforeIds: domIds() };
        row.classList.add('is-dragging');
        if (!ev.dataTransfer) return;
        ev.dataTransfer.effectAllowed = 'move';
        try { ev.dataTransfer.setData('text/plain', row.dataset.profileId || ''); } catch (e) { /* ignore */ }
        if (!ev.dataTransfer.setDragImage) return;
        const rect = row.getBoundingClientRect();
        const ox = Math.max(0, Math.min(rect.width, (ev.clientX || rect.left) - rect.left));
        const oy = Math.max(0, Math.min(rect.height, (ev.clientY || rect.top) - rect.top));
        try { ev.dataTransfer.setDragImage(row, ox, oy); } catch (e) { /* ignore */ }
      });
      handle.addEventListener('dragend', () => {
        const state = profileDrag;
        if (dragFrame !== null) cancelAnimationFrame(dragFrame);
        dragFrame = null;
        profileDrag = null;
        if (!state) return;
        state.row.classList.remove('is-dragging');
        if (!state.dropped) { restore(state.beforeIds); return; }
        const ids = domIds();
        if (JSON.stringify(ids) !== JSON.stringify(state.beforeIds)) persist(ids);
      });
      handle.addEventListener('keydown', (ev) => {
        const up = ev.key === 'ArrowUp';
        const down = ev.key === 'ArrowDown';
        if (!up && !down) return;
        ev.preventDefault();
        const all = rows();
        const index = all.indexOf(row);
        const target = up ? index - 1 : index + 1;
        if (index < 0 || target < 0 || target >= all.length) return;
        moveRow(row, all[target], !up);
        handle.focus({ preventScroll: true });
        const ids = domIds();
        persist(ids);
      });
    });

    list.addEventListener('dragover', (ev) => {
      if (!profileDrag || profileDrag.row.parentNode !== list) return;
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move';
      dragY = ev.clientY;
      if (dragFrame === null) dragFrame = requestAnimationFrame(moveDraggedRow);
    });
    list.addEventListener('drop', (ev) => {
      if (!profileDrag || profileDrag.row.parentNode !== list) return;
      ev.preventDefault();
      if (dragFrame !== null) { cancelAnimationFrame(dragFrame); moveDraggedRow(); }
      profileDrag.dropped = true;
    });
  }

  A.registerSection({
    id: 'models', icon: 'model', zh: '模型', en: 'Models', mode: 'instant',
    zhSub: '点开关可临时停用；列表第一项是新会话默认。', enSub: 'Toggle to disable; the first row is the default.',
    async load() { return api('/api/model_profiles'); },
    render(d) {
      const profiles = d.profiles || [];
      const rows = profiles.map((p, i) =>
        '<div class="st-lrow st-profile-row" data-profile-id="' + esc(p.id) + '">' +
          '<button type="button" class="st-drag-handle" aria-label="' + esc(t('拖动排序', 'Drag to reorder')) +
            '" title="' + esc(t('拖动调整顺序，或选中后按 ↑ / ↓', 'Drag to reorder, or focus and press ↑ / ↓')) + '">' +
            GRIP_SVG + '</button>' +
          '<div class="st-li-main">' +
            '<div class="st-li-t">' + esc(p.name || p.model) + '<span data-profile-default' + (i === 0 ? '' : ' hidden') + '>' + W.chip(t('默认', 'Default')) + '</span>' +
              (p.enabled === false ? ' ' + W.chip(t('已停用', 'Off')) : '') + '</div>' +
            '<div class="st-li-s">model <span class="st-mono">' + esc(p.model) + '</span>' +
              (p.context_window ? ' · ctx ' + p.context_window : '') +
              (p.max_output_tokens ? ' · out ' + p.max_output_tokens : '') +
              (p.base_url ? ' · ' + esc(p.base_url) : '') + '</div>' +
          '</div>' +
          '<div class="st-li-act">' +
            W.sw('profile:' + p.id, p.enabled !== false) +
            '<button type="button" class="st-btn sm text" data-act="model-connect-row" data-id="' + esc(p.id) + '">' + t('测试', 'Test') + '</button>' +
            '<button type="button" class="st-btn sm text" data-act="model-edit" data-id="' + esc(p.id) + '">' + t('编辑', 'Edit') + '</button>' +
            '<button type="button" class="st-btn sm text danger" data-act="model-del" data-id="' + esc(p.id) + '" data-name="' + esc(p.name || p.model) + '">' + t('删除', 'Delete') + '</button>' +
          '</div>' +
        '</div>').join('');
      return W.card(t('模型档案', 'Model profiles'), t('越靠上优先级越高，可拖动排序', 'Higher rows win — drag to reorder'),
        (rows ? '<div class="st-profile-list" data-profile-list>' + rows + '</div>' : '') ||
          W.empty(t('还没有模型，点「添加模型」开始。', 'No models yet — click Add model.')),
        W.btn(t('添加模型', 'Add model'), 'model-add', 'primary')) +
        W.note(t('模型档案保存在 <span class="st-mono">.config/model_profiles.json</span>；密钥只写不回显。' +
          '拖左侧手柄调整优先级，也可以选中手柄后按 <span class="st-mono">↑</span> / <span class="st-mono">↓</span>。',
          'Profiles live in <span class="st-mono">.config/model_profiles.json</span>; keys are write-only. ' +
          'Drag the handle — or focus it and press <span class="st-mono">↑</span> / <span class="st-mono">↓</span> — to change priority.'));
    },
    onToggle(key, on) {
      if (key.indexOf('profile:') !== 0) return;
      const id = key.slice('profile:'.length);
      api('/api/model_profiles/' + encodeURIComponent(id) + '/enabled', { method: 'POST', body: { enabled: on } })
        .then(() => toast(on ? t('已启用', 'Enabled') : t('已停用', 'Disabled')))
        .catch((err) => { reportError(err); reload(); });
    },
    onAction(act, el) {
      if (act === 'model-add') { modelDialog(null); return; }
      if (act === 'model-edit') {
        const profiles = window.__lastProfiles || [];
        const target = profiles.filter((p) => p.id === el.dataset.id)[0];
        modelDialog(target || { id: el.dataset.id });
        return;
      }
      if (act === 'model-connect-row') {
        const label = el.textContent;
        el.disabled = true;
        el.textContent = t('测试中…', 'Testing…');
        api('/api/model_profiles/connectivity', { method: 'POST', body: { id: el.dataset.id } })
          .then((res) => {
            const probe = (res && res.probe) || {};
            const detail = String(probe.detail || '').trim();
            toast(describeConnectivity(probe) + (detail ? ' · ' + detail : ''), connectKind(probe.state) !== 'ok');
          })
          .catch(reportError)
          .finally(() => { el.disabled = false; el.textContent = label; });
        return;
      }
      if (act === 'model-del') {
        const name = el.dataset.name;
        askConfirm(t('删除模型档案「', 'Delete profile "') + name + t('」？', '"?' ), () => {
          api('/api/model_profiles/' + encodeURIComponent(el.dataset.id), { method: 'DELETE' })
            .then(() => { toast(t('已删除', 'Deleted')); reload(); })
            .catch(reportError);
        });
      }
    },
    after(root, d) {
      window.__lastProfiles = (d && d.profiles) || [];
      wireProfileReorder(root, d);
      /* 欢迎页「立即配置首个模型」带 add=1 进来：渲染完直接弹添加模型对话框。 */
      if (A.consumeAutoAddModel && A.consumeAutoAddModel()) modelDialog(null);
    },
  });

  /* ── 技能 ───────────────────────────────────────────────────────────── */
  /* 批量安装队列：逐个走 /api/skills/install；遇到同名就把冲突块画在对话框里等用户选
     「覆盖 / 改名 / 取消本次」，选完继续下一个。 */
  let skillQueue = null;
  let skillPendingDrop = null;
  const RENAME_FIELD = 'renameTo';

  function renderSkillConflict(conflict, label) {
    const body = document.getElementById('st-dlg-body');
    if (!body) return;
    const block = document.createElement('div');
    block.className = 'st-skill-conflict';
    block.innerHTML = W.row(t('技能已存在', 'Skill already exists'),
      t('同名技能已在技能目录里，选择怎么继续。', 'A skill with this name is already installed — choose how to continue.'),
      '<div class="st-skill-conflict-actions">' +
        '<button type="button" class="st-btn sm" data-act="skill-conflict" data-mode="overwrite">' +
          t('覆盖', 'Overwrite') + '「' + esc(label || '') + '」</button>' +
        '<button type="button" class="st-btn sm" data-act="skill-conflict" data-mode="rename">' +
          t('改名安装', 'Install under new name') + '</button>' +
        '<button type="button" class="st-btn sm text danger" data-act="skill-conflict" data-mode="cancel">' +
          t('取消本次', 'Skip this one') + '</button>' +
        '<input class="st-input" data-field="' + RENAME_FIELD + '" value="' + esc((conflict && conflict.suggested) || '') + '" ' +
          'placeholder="' + t('新名字', 'New name') + '">' +
      '</div>');
    body.appendChild(block);
    body.scrollTop = body.scrollHeight;
    const okBtn = document.getElementById('st-dlg-ok');
    if (okBtn) okBtn.disabled = true;
  }

  function clearSkillConflict() {
    const body = document.getElementById('st-dlg-body');
    if (body) {
      const block = body.querySelector('.st-skill-conflict');
      if (block) block.remove();
    }
    const okBtn = document.getElementById('st-dlg-ok');
    if (okBtn) okBtn.disabled = false;
  }

  function conflictChoice(mode, el) {
    if (mode !== 'rename') return { mode: mode };
    const body = document.getElementById('st-dlg-body');
    const input = body && body.querySelector('[data-field="' + RENAME_FIELD + '"]');
    return { mode: 'rename', rename_to: input ? input.value.trim() : '' };
  }

  async function runSkillQueue() {
    const queue = skillQueue;
    while (queue && queue.index < queue.paths.length) {
      const path = queue.paths[queue.index];
      try {
        const result = await api('/api/skills/install', { method: 'POST', body: { source: path, kind: queue.kind } });
        queue.results.push({ ok: true, name: result.name || path });
      } catch (error) {
        const conflict = error && error.payload && error.payload.conflict;
        if (conflict && conflict.name) {
          queue.pending = { path: path, conflict: conflict };
          renderSkillConflict(conflict, conflict.name);
          return true;   // 对话框留着，等冲突块上的按钮
        }
        queue.results.push({ ok: false, name: path, error: (error && error.message) || String(error) });
      }
      queue.index += 1;
    }
    finishSkillQueue();
    return false;
  }

  function finishSkillQueue() {
    const queue = skillQueue;
    skillQueue = null;
    if (!queue) return;
    const installed = queue.results.filter((item) => item.ok).length;
    const failed = queue.results.filter((item) => !item.ok);
    if (installed) {
      toast(queue.results.length > 1
        ? t('已安装 ', 'Installed ') + installed + t(' 个技能', ' skills')
        : t('已安装技能', 'Skill installed'));
    }
    if (failed.length) {
      reportError(new Error(t('失败 ', 'Failed ') + failed.length + t(' 个：', ': ')
        + failed.map((item) => (item.name ? item.name + '（' + item.error + '）' : item.error)).join('；')));
    }
    // 队列跑完就收掉对话框（无论成功与否；冲突块上的按钮走完也回到这里）
    closeDialog();
    reload();
  }

  /** 拖入触发的冲突：包已经在内存里，选定后就地重试（package_import.js 调用）。 */
  function askSkillConflictOnDrop(conflict) {
    return new Promise((resolve) => {
      clearSkillConflict();
      renderSkillConflict(conflict, conflict && conflict.name);
      skillPendingDrop = { resolve: resolve };
    });
  }

  function settleSkillConflict(mode, el) {
    const pending = skillQueue && skillQueue.pending;
    if (pending && skillQueue) {
      const choice = conflictChoice(mode, el);
      const path = pending.path;
      const kind = skillQueue.kind;
      skillQueue.pending = null;
      clearSkillConflict();
      if (choice.mode === 'cancel') {
        skillQueue.results.push({ ok: false, name: path, cancelled: true, error: t('已取消', 'Cancelled') });
        skillQueue.index += 1;
        runSkillQueue().then((keep) => { if (keep !== true) closeDialog(); });
        return;
      }
      api('/api/skills/install', {
        method: 'POST',
        body: { source: path, kind: kind, on_conflict: choice.mode, rename_to: choice.rename_to || '' },
      })
        .then((result) => { skillQueue.results.push({ ok: true, name: result.name || path }); })
        .catch((error) => {
          skillQueue.results.push({ ok: false, name: path, error: (error && error.message) || String(error) });
        })
        .then(() => {
          skillQueue.index += 1;
          return runSkillQueue();
        })
        .then((keep) => { if (keep !== true) closeDialog(); })
        .catch(reportError);
      return;
    }
    if (skillPendingDrop) {
      const resolver = skillPendingDrop.resolve;
      skillPendingDrop = null;
      clearSkillConflict();
      resolver(conflictChoice(mode, el));
    }
  }

  function skillDialog() {
    if (window.MyAgentPackageImport && window.MyAgentPackageImport.registerConflictResolver) {
      window.MyAgentPackageImport.registerConflictResolver('skills', askSkillConflictOnDrop);
    }
    let source = 'dir';
    const build = () => (
      W.row(t('安装来源', 'Source'), '', W.seg('skillSrc', source, [
        { v: 'dir', t: t('本地目录', 'Folder') },
        { v: 'zip', t: t('压缩包', 'Archive') },
        { v: 'git', t: t('Git 地址', 'Git URL') },
      ])) +
      W.row(source === 'git' ? t('仓库地址', 'Repository') : t('路径', 'Path'),
        t('技能文件夹里需要有 SKILL.md；支持批量：每行一个路径', 'The folder must contain SKILL.md — batch: one path per line'),
        '<div class="st-package-source" data-package-kind="skills" data-package-resolve="skills">' +
          (source === 'git'
            ? '<input class="st-input" data-field="source" placeholder="https://github.com/…/my-skill.git">'
            : '<textarea class="st-input st-skill-sources" data-field="source" rows="2" spellcheck="false" placeholder="' +
              (source === 'zip' ? 'D:\\downloads\\my-skill.zip' : 'D:\\skills\\my-skill') + '"></textarea>' +
              '<button type="button" class="st-btn sm" data-browse-kind="' + (source === 'zip' ? 'file' : 'directory') + '" ' +
              'data-browse-field="source" data-browse-multiple="1">' + t('浏览…', 'Browse…') + '</button>') +
          '<span class="st-muted st-package-hint">' + t('可一次拖入多个技能目录 / 压缩包；也可把多个路径粘到上面（每行一个）',
            'Drop several skill folders/archives at once, or paste several paths (one per line)') + '</span></div>') +
      '<div class="st-divider"><span>' + t('或', 'or') + '</span></div>' +
      W.row(t('新建技能', 'Create new'), t('会在技能目录生成 SKILL.md 骨架', 'Creates a SKILL.md skeleton'),
        '<input class="st-input" data-field="name" placeholder="pdf-report">') +
      W.row(t('一句话描述', 'One-line description'), t('决定 Agent 什么时候用它', 'When the agent should use it'),
        '<input class="st-input" data-field="description" placeholder="' + t('读取 PDF 并生成摘要报告', 'Read PDFs and summarize') + '">')
    );
    openDialog({
      title: t('添加技能', 'Add skill'),
      sub: t('安装一个现成的技能，或者新建一个空技能。', 'Install an existing skill, or create an empty one.'),
      okText: t('添加', 'Add'),
      body: build(),
      onSeg(key, value) {
        if (key !== 'skillSrc') return false;
        const currentValue = dialogValue('source');
        source = value;
        const body = document.getElementById('st-dlg-body');
        body.innerHTML = build();
        const input = body.querySelector('[data-field="source"]');
        if (input) input.value = currentValue;
        A.enhancePaths(body);
        return true;
      },
      onOk: async () => {
        const name = dialogValue('name');
        const description = dialogValue('description');
        const src = dialogValue('source');
        if (name) {
          await api('/api/skills/create', { method: 'POST', body: { name, description } });
          toast(t('已新建技能', 'Skill created'));
          reload();
          return;
        }
        if (!src) { toast(t('请填写路径或技能名称', 'Provide a path or a skill name'), true); return true; }
        /* 批量：一行一个路径；git 地址一行一个仓库。 */
        const paths = String(src).split(/[\r\n;]+/).map((item) => item.trim()).filter(Boolean);
        skillQueue = { paths: paths, kind: source, index: 0, results: [] };
        return await runSkillQueue();
      },
    });
  }

  A.registerSection({
    id: 'skills', icon: 'skills', zh: '技能', en: 'Skills', mode: 'instant',
    zhSub: '开着就能用，关掉后 Agent 不再使用该技能。', enSub: 'Enabled skills are available to the agent.',
    async load() { return api('/api/skills'); },
    render(d) {
      const skills = d.skills || [];
      /* 说明不进列表：名字上挂浮框，悬停/聚焦才显示完整 description */
      const rows = skills.map((s) => W.lrow(W.tip(esc(s.name), s.description || '', 'st-mono'), '',
        (s.enabled === false ? W.chip(t('已停用', 'Off')) : W.chip(t('已启用', 'On'))) +
        W.sw('skill:' + s.name, s.enabled !== false) +
        '<button type="button" class="st-btn sm text danger" data-act="skill-del" data-name="' + esc(s.name) + '">' +
          t('移除', 'Remove') + '</button>',
        s.name + ' ' + (s.description || ''))).join('');
      return W.search(t('搜索技能', 'Search skills'), A.search) +
        W.card(t('已安装技能', 'Installed skills'),
          t('技能是带 SKILL.md 的文件夹 · 悬停技能名看说明', 'A skill is a folder with SKILL.md — hover a name for its description'),
          rows || W.empty(t('没有匹配的技能', 'No matching skill')),
          W.btn(t('添加技能', 'Add skill'), 'skill-add', 'primary')) +
        '<div data-search-empty hidden>' + W.empty(t('没有匹配的技能', 'No matching skill')) + '</div>' +
        W.note(t('每个技能必须含 <span class="st-mono">SKILL.md</span>，且 frontmatter 里要有 name 和 description，否则会被忽略。',
          'Each skill needs <span class="st-mono">SKILL.md</span> with name and description in its frontmatter.'));
    },
    onSearch() { A.filterSearchRows(); },
    onToggle(key, on) {
      if (key.indexOf('skill:') !== 0) return;
      const name = key.slice('skill:'.length);
      api('/api/skills/' + encodeURIComponent(name) + '/enabled', { method: 'POST', body: { enabled: on } })
        .then(() => toast(on ? t('已启用', 'Enabled') : t('已停用', 'Disabled')))
        .catch((err) => { reportError(err); reload(); });
    },
    onAction(act, el) {
      if (act === 'skill-add') { skillDialog(); return; }
      if (act === 'skill-conflict') { settleSkillConflict(el && el.getAttribute('data-mode'), el); return; }
      if (act === 'skill-del') {
        const name = el && el.getAttribute('data-name');
        if (!name) return;
        askConfirm(
          t('移除技能「', 'Remove skill “') + name + t('」？该技能目录会被删除，不可恢复。', '”? Its folder is deleted permanently.'),
          () => {
            api('/api/skills/' + encodeURIComponent(name), { method: 'DELETE' })
              .then(() => { toast(t('已移除技能', 'Skill removed')); reload(); })
              .catch(reportError);
          }
        );
      }
    },
  });
})();
