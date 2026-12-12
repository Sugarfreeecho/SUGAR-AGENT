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
    return raw === 'paper' ? 'paper' : raw === 'deep-dark' ? 'dark' : (raw === 'purple' || raw === 'dark') ? 'purple' : 'light';
  };
  const applyUiPrefs = () => {
    const root = document.documentElement;
    const theme = themeValue();
    root.classList.remove('theme-light', 'theme-dark', 'theme-purple', 'theme-paper');
    /* 「护眼」叠在浅色档上：theme-light 提供组件规则，theme-paper 只换颜色。 */
    if (theme === 'paper') root.classList.add('theme-light', 'theme-paper');
    else root.classList.add(theme === 'dark' ? 'theme-dark' : theme === 'purple' ? 'theme-purple' : 'theme-light');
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
      const providers = Array.isArray(modelResult.status === 'fulfilled' && modelResult.value.providers) ? modelResult.value.providers : [];
      const profiles = modelResult.status === 'fulfilled' ? modelResult.value.profiles || [] : [];
      const defaultPermission = permissionResult.status === 'fulfilled' ? permissionResult.value.mode || 'ask_for_approval' : 'ask_for_approval';
      return {
        providers,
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
        { v: 'paper', t: t('护眼', 'Paper') },
      ];
      const permLabel = Object.fromEntries(A.permissionOptions().map((option) => [option.v, option.t]));
      const multiProvider = new Set((d.profiles || []).map((p) => p.provider_name || '').filter(Boolean)).size > 1;
      const profileOptions = d.profiles.map((p) => {
        const label = (p.name || p.model) + (multiProvider && p.provider_name ? ' · ' + p.provider_name : '');
        return '<option value="' + esc(p.id) + '"' + (d.model === p.id ? ' selected' : '') + '>' +
          esc(label) + '</option>';
      }).join('');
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
        A.setPref('theme', value === 'paper' ? 'paper' : value === 'dark' ? 'deep-dark' : value === 'purple' ? 'purple' : 'light');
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
  const NEW_PROVIDER_VALUE = '__new__';
  /* 华为域名没有上报窗口时的默认值：200K 窗口 / 180K 压缩阈值 / 20K 输出。 */
  const HUAWEI_LIMITS = { model_context_window: 200000, context_window: 180000, max_output_tokens: 20000 };
  const REASONING_EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'];

  function llmTypeForUi(raw) {
    const key = String(raw || '').trim().toLowerCase();
    if (key === 'openai-compatible' || key === 'openai_compatible' || key === 'openai'
      || key === 'compatible' || key === 'chat-completions' || key === 'local') return 'openai-completions';
    return LLM_TYPES.indexOf(key) >= 0 ? key : 'openai-completions';
  }

  function normalizeBaseUrlForUi(url) {
    const text = String(url || '').trim().replace(/\/+$/, '');
    return text.endsWith('/models') ? text.slice(0, -'/models'.length) : text;
  }

  function inferProviderNameForUi(baseUrl) {
    const base = normalizeBaseUrlForUi(baseUrl);
    if (!base) return t('默认服务商', 'Default provider');
    if (isHuaweiBaseUrl(base)) return t('华为 Ascend', 'Huawei Ascend');
    try {
      const parsed = new URL(base);
      const host = parsed.hostname.toLowerCase();
      if (host === '127.0.0.1' || host === 'localhost' || host === '::1') {
        if (/^\/accounts\/[a-f0-9]{24}\/v1\/?$/.test(parsed.pathname)) return t('ChatGPT 订阅', 'ChatGPT Subscription');
        return t('本地服务', 'Local') + ' (' + host + (parsed.port ? ':' + parsed.port : '') + ')';
      }
      const known = [
        ['openai.com', 'OpenAI'], ['anthropic.com', 'Anthropic'], ['deepseek.com', 'DeepSeek'],
        ['openrouter.ai', 'OpenRouter'], ['generativelanguage.googleapis.com', 'Google Gemini'],
        ['dashscope.aliyuncs.com', t('阿里云百炼', 'DashScope')],
        ['volces.com', t('火山方舟', 'Volcengine Ark')], ['volcengine.com', t('火山方舟', 'Volcengine Ark')],
        ['moonshot.cn', 'Moonshot'], ['moonshot.ai', 'Moonshot'],
        ['bigmodel.cn', t('智谱 AI', 'Zhipu AI')], ['siliconflow.cn', 'SiliconFlow'],
        ['x.ai', 'xAI'], ['groq.com', 'Groq'], ['mistral.ai', 'Mistral'],
      ];
      for (let i = 0; i < known.length; i += 1) {
        if (host === known[i][0] || host.endsWith('.' + known[i][0])) return known[i][1];
      }
      return host || base;
    } catch (error) {
      return base;
    }
  }

  function normalizeModelCatalog(data) {
    const profiles = Array.isArray(data && data.profiles) ? data.profiles.filter(Boolean) : [];
    const rawProviders = Array.isArray(data && data.providers) ? data.providers.filter(Boolean) : [];
    const providers = rawProviders.map((prov) => Object.assign({}, prov));
    const byId = new Map(providers.map((prov) => [String(prov.id || ''), prov]));
    const fallbackByKey = new Map();
    const groupsMap = new Map(providers.map((prov) => [String(prov.id || ''), { provider: prov, profiles: [] }]));

    profiles.forEach((profile) => {
      let pid = String(profile.provider_id || '').trim();
      if (pid && groupsMap.has(pid)) {
        groupsMap.get(pid).profiles.push(profile);
        return;
      }
      const base = normalizeBaseUrlForUi(profile.base_url);
      const key = base;
      let prov = fallbackByKey.get(key);
      if (!prov) {
        pid = pid || ('implicit-ui-' + fallbackByKey.size);
        prov = {
          id: pid,
          name: String(profile.provider_name || inferProviderNameForUi(base)),
          base_url: base,
          api_key_set: !!profile.api_key_set,
          headers: {},
          extra_body_json: '',
          implicit: true,
          model_count: 0,
        };
        fallbackByKey.set(key, prov);
        if (!byId.has(prov.id)) {
          byId.set(prov.id, prov);
          providers.push(prov);
          groupsMap.set(prov.id, { provider: prov, profiles: [] });
        }
      }
      groupsMap.get(prov.id).profiles.push(profile);
    });

    const groups = providers.map((prov) => {
      const group = groupsMap.get(String(prov.id || '')) || { provider: prov, profiles: [] };
      prov.model_count = group.profiles.length;
      return group;
    });
    return { providers, profiles, groups };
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

  function wireDialogFieldA11y(body) {
    if (!body) return;
    body.querySelectorAll('.st-row').forEach((row, index) => {
      const label = row.querySelector('.st-label');
      if (!label) return;
      label.id = 'st-model-label-' + index;
      const required = !!row.querySelector('[data-field-status="required"]');
      row.querySelectorAll('[data-field]').forEach((field) => {
        field.setAttribute('aria-labelledby', label.id);
        field.required = required;
        field.setAttribute('aria-required', String(required));
      });
    });
  }

  function providerDialog(provider) {
    const prov = provider || {};
    const isNew = !provider || !prov.id;
    const initialBaseUrl = String(prov.base_url || DEFAULT_BASE_URL);
    openDialog({
      title: isNew ? t('添加服务商', 'Add provider') : t('编辑服务商', 'Edit provider') + ' · ' + (prov.name || prov.base_url),
      sub: isNew
        ? t('先配置服务商的 API 地址、密钥和公共请求参数，后续可在同一服务商下添加不同协议的模型。',
          'Configure endpoint, API key, and shared request parameters once; models under this provider can use any API type.')
        : t('修改服务商的 API 地址、密钥或请求头/请求体后，其下所有模型会自动同步生效。',
          'Updates to endpoint, API key, headers, or extra body apply to all models under this provider.'),
      okText: t('保存', 'Save'),
      body:
        modelField(t('服务商名称', 'Provider name'), t('留空则按 API 地址自动识别', 'Auto-detected from endpoint if empty'),
          '<input class="st-input" data-field="name" value="' + esc(prov.name || '') + '" placeholder="' + esc(t('例如：华为 Ascend / DeepSeek', 'e.g. OpenAI / DeepSeek')) + '">') +
        modelField(t('API 地址', 'API base URL'), t('该服务商下所有模型共用的接口地址', 'Shared API endpoint for models under this provider'),
          '<input class="st-input" data-field="base_url" value="' + esc(initialBaseUrl) + '" placeholder="' + esc(DEFAULT_BASE_URL) + '">', true) +
        modelField('API Key', prov.api_key_set ? t('已配置，留空表示不修改', 'Configured — leave empty to keep') : t('密钥只写，保存后不再回显；本地无鉴权服务可留空', 'Write-only; leave empty for keyless local endpoints'),
          '<input class="st-input" type="password" data-field="api_key" placeholder="' + (prov.api_key_set ? '••••••' : 'sk-…') + '">', false) +
        W.adv(t('高级设置', 'Advanced'),
          modelField(t('额外请求头 JSON', 'Extra headers JSON'),
            t('JSON 对象；自动应用于该服务商下所有模型，留空或 {} 表示不添加', 'JSON object applied to all models under this provider; empty or {} adds none'),
            '<textarea class="st-input st-mono" data-field="headers_json" spellcheck="false">' + esc(JSON.stringify(prov.headers || {}, null, 2)) + '</textarea>') +
          modelField(t('额外请求体 JSON', 'Extra body JSON'),
            t('JSON 对象；自动附加到该服务商下所有模型的请求体，留空或 {} 表示不添加', 'JSON object merged into requests for all models under this provider'),
            '<textarea class="st-input st-mono" data-field="extra_body_json" spellcheck="false">' + esc(prov.extra_body_json || '{}') + '</textarea>')),
      onOk: async () => {
        const baseUrl = dialogValue('base_url');
        if (!baseUrl) { toast(t('请填写 API 地址', 'API base URL is required'), true); return true; }
        const key = dialogValue('api_key');
        const headers = modelJson('headers_json', t('额外请求头', 'Extra headers'));
        const extraBody = modelJson('extra_body_json', t('额外请求体', 'Extra body'));
        const payload = {
          id: prov.id || '',
          name: dialogValue('name'),
          base_url: baseUrl,
          headers,
          extra_body_json: Object.keys(extraBody).length ? dialogValue('extra_body_json') : '',
        };
        if (key) payload.api_key = key;
        await api('/api/model_providers', { method: 'POST', body: payload });
        toast(isNew ? t('服务商已添加', 'Provider added') : t('服务商已保存并同步生效', 'Provider saved'));
        reload();
      },
      onSeg: () => false,
    });
    wireDialogFieldA11y(document.getElementById('st-dlg-body'));
  }

  function shortLlmTypeLabel(raw) {
    const full = llmTypeForUi(raw);
    if (full === 'openai-completions') return 'completions';
    if (full === 'openai-responses') return 'responses';
    return full;
  }

  function formatTokenShort(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n >= 1000000) return String(Math.round((n / 1000000) * 10) / 10).replace(/\.0$/, '') + 'M';
    if (n >= 1000) return String(Math.round((n / 1000) * 10) / 10).replace(/\.0$/, '') + 'K';
    return String(Math.round(n));
  }

  const UI_ICONS = {
    plus: '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M8 3v10M3 8h10"/></svg>',
    up: '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.5 10 8 6.5 11.5 10"/></svg>',
    down: '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.5 6 8 9.5 11.5 6"/></svg>',
    edit: '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.3 2.7a1.5 1.5 0 0 1 2.1 2.1L6.2 12l-2.9.8.8-2.9 7.2-7.2Z"/></svg>',
    trash: '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.8 4.4h10.4M6 4.4V3.1a.9.9 0 0 1 .9-.9h2.2a.9.9 0 0 1 .9.9v1.3M4.4 4.4l.6 8.3a1 1 0 0 0 1 .9h4a1 1 0 0 0 1-.9l.6-8.3"/></svg>',
  };

  function renderProviderSummaryHtml(provider) {
    if (!provider) return '';
    const headerCount = provider.headers && typeof provider.headers === 'object' ? Object.keys(provider.headers).length : 0;
    const hasExtraBody = !!String(provider.extra_body_json || '').trim();
    return '<div class="st-provider-summary-main">' +
      '<div class="st-provider-summary-meta">' +
        '<span class="st-key-dot ' + (provider.api_key_set ? 'is-ok' : 'is-warn') + '"><i></i>' +
          esc(provider.api_key_set ? t('已配置密钥', 'Key saved') : t('未配置密钥', 'No key')) + '</span>' +
        (headerCount ? '<span class="st-proto-tag">' + headerCount + t(' 请求头', ' headers') + '</span>' : '') +
        (hasExtraBody ? '<span class="st-proto-tag">' + t('自定义请求体', 'Extra body') + '</span>' : '') +
      '</div>' +
      '<div class="st-provider-summary-url st-mono" title="' + esc(provider.base_url || '') + '">' + esc(provider.base_url || '') + '</div>' +
    '</div>' +
    '<button type="button" class="st-btn sm text" data-act="model-edit-provider">' + t('编辑服务商', 'Edit provider') + '</button>';
  }

  function modelDialog(profile, options) {
    const p = profile || {};
    const opts = options || {};
    const isNew = !profile;
    const providers = (window.__lastProviders || []).slice();
    const providerMap = new Map(providers.map((item) => [String(item.id || ''), item]));

    let initialProviderId = NEW_PROVIDER_VALUE;
    if (opts.forceNewProvider) {
      initialProviderId = NEW_PROVIDER_VALUE;
    } else if (opts.providerId && providerMap.has(String(opts.providerId))) {
      initialProviderId = String(opts.providerId);
    } else if (!isNew && p.provider_id && providerMap.has(String(p.provider_id))) {
      initialProviderId = String(p.provider_id);
    } else if (providers.length) {
      initialProviderId = String(providers[0].id);
    }

    const activeProvider = () => (initialProviderId !== NEW_PROVIDER_VALUE ? providerMap.get(initialProviderId) || null : null);
    const initialProvider = activeProvider();
    /* 新档案：按当前服务商或默认华为 ascend 网关推导窗口默认值。 */
    const initialBaseUrl = String((initialProvider && initialProvider.base_url) || p.base_url || DEFAULT_BASE_URL);
    const autoLimits = isNew ? huaweiLimitDefaults(initialBaseUrl) : null;
    const selectedEffort = REASONING_EFFORTS.includes(p.reasoning_effort) ? p.reasoning_effort : 'high';
    let capabilityAutomatic = p.capability_source !== 'manual';
    const capabilityText = A.lang === 'en' && p.capability_description_en
      ? p.capability_description_en : p.capability_description || '';

    const providerSelectOptions = providers.map((prov) =>
      '<option value="' + esc(prov.id) + '"' + (initialProviderId === String(prov.id) ? ' selected' : '') + '>' +
        esc(prov.name || prov.base_url) + '</option>'
    ).join('') +
      '<option value="' + NEW_PROVIDER_VALUE + '"' + (initialProviderId === NEW_PROVIDER_VALUE ? ' selected' : '') + '>' +
        esc(t('+ 新建服务商…', '+ New provider…')) + '</option>';

    const dialogSub = () => {
      const prov = providerMap.get(dialogValue('provider_id') || initialProviderId);
      if (prov) {
        return isNew
          ? t('将复用「', 'Reusing credentials from "') + (prov.name || prov.base_url) + t('」的 API 与密钥，选择协议并填写模型名称即可。', '" — choose API type and enter the model name.')
          : t('API 地址、密钥及公共请求头/请求体由所属服务商统一管理；模型可独立选择 API 类型。', 'Endpoint, key, headers and extra body are managed by the provider; each model chooses its own API type.');
      }
      return t('填写新服务商的 API 地址、密钥，以及模型的 API 类型和模型名称；其他选填。',
        'Enter the new provider endpoint and API key, plus the model API type and name.');
    };

    openDialog({
      title: isNew ? t('添加模型', 'Add model') : t('编辑模型', 'Edit model') + ' · ' + (p.name || p.model),
      sub: dialogSub(),
      okText: t('保存', 'Save'),
      body:
        modelField(t('所属服务商', 'Provider'), t('同服务商下的模型共用 API 地址、密钥和请求头/体', 'Models under a provider share endpoint, key, headers and extra body'),
          '<select class="st-input" data-field="provider_id">' + providerSelectOptions + '</select>', true) +
        '<div class="st-provider-summary" data-provider-summary' + (initialProvider ? '' : ' hidden') + '>' +
          renderProviderSummaryHtml(initialProvider) + '</div>' +
        '<div class="st-new-provider-fields" data-new-provider-fields' + (initialProvider ? ' hidden' : '') + '>' +
          modelField(t('服务商名称', 'Provider name'), t('留空则按 API 地址自动识别', 'Auto-detected from endpoint if empty'),
            '<input class="st-input" data-field="provider_name" value="' + esc((!initialProvider && p.provider_name) || '') + '" placeholder="' + esc(t('例如：华为 Ascend / DeepSeek', 'e.g. OpenAI / DeepSeek')) + '">') +
          modelField(t('API 地址', 'API base URL'), t('模型服务的接口地址', 'Model service endpoint'),
            '<input class="st-input" data-field="base_url" value="' + esc(p.base_url || DEFAULT_BASE_URL) + '" placeholder="' + esc(DEFAULT_BASE_URL) + '">', true) +
          modelField('API Key', p.api_key_set && !initialProvider ? t('已配置，留空表示不修改', 'Configured — leave empty to keep') : t('密钥只写，保存后不再回显', 'Write-only'),
            '<input class="st-input" type="password" data-field="api_key" placeholder="' + (p.api_key_set && !initialProvider ? '••••••' : 'sk-…') + '">', !(p.api_key_set && !initialProvider)) +
        '</div>' +
        modelField(t('API 类型', 'API type'), t('按该模型使用的接口协议选择', 'Select the protocol used by this model'),
          '<select class="st-input" data-field="llm_type">' +
          LLM_TYPES.map((v) => '<option value="' + v + '"' + (llmTypeForUi(p.llm_type) === v ? ' selected' : '') + '>' + v + '</option>').join('') +
          '</select>', true) +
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
          modelField(t('并发上限', 'Concurrency limit'),
            t('同时使用此模型的最大并发会话数；留空或 0 表示不限制，达到上限后新会话本轮自动切换后续模型',
              'Max concurrent sessions using this model; empty or 0 means unlimited, overflowing turns switch to the next model'),
            '<input class="st-input" type="number" min="0" step="1" data-field="max_concurrent_sessions" value="' +
              esc(Number(p.max_concurrent_sessions) > 0 ? p.max_concurrent_sessions : '') +
              '" placeholder="' + esc(t('不限', 'Unlimited')) + '">') +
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
            W.btn(t('恢复自动', 'Restore automatic'), 'model-capability-auto', 'sm text') + '</div>')) +
        '<div data-model-probe-status role="status"></div>',
      onOk: async () => {
        const model = dialogValue('model');
        if (!model) { toast(t('请填写模型名称', 'Model name is required'), true); return true; }
        const chosenProviderId = dialogValue('provider_id') || NEW_PROVIDER_VALUE;
        const llmType = dialogValue('llm_type') || 'openai-completions';
        let finalProviderId = '';
        let baseUrl = '';
        let key = '';

        if (chosenProviderId !== NEW_PROVIDER_VALUE && providerMap.has(chosenProviderId)) {
          finalProviderId = chosenProviderId;
          const prov = providerMap.get(chosenProviderId);
          baseUrl = String(prov.base_url || '');
        } else {
          baseUrl = dialogValue('base_url');
          if (!baseUrl) { toast(t('请填写 API 地址', 'API base URL is required'), true); return true; }
          key = dialogValue('api_key');
          if (!key && !(p.api_key_set && !initialProvider)) { toast(t('请填写 API Key', 'API key is required'), true); return true; }
          const provPayload = {
            name: dialogValue('provider_name'),
            base_url: baseUrl,
          };
          if (key) provPayload.api_key = key;
          const createdProvider = await api('/api/model_providers', { method: 'POST', body: provPayload });
          finalProviderId = String((createdProvider && createdProvider.provider && createdProvider.provider.id) || '');
        }

        const payload = {
          id: p.id,
          model,
          name: dialogValue('name') || model,
          llm_type: llmType,
          base_url: baseUrl,
        };
        if (finalProviderId) payload.provider_id = finalProviderId;
        else if (key) payload.api_key = key;
        const cw = dialogValue('context_window'); if (cw) payload.context_window = Number(cw);
        const mo = dialogValue('max_output_tokens'); if (mo) payload.max_output_tokens = Number(mo);
        const windowLimit = dialogValue('model_context_window'); if (windowLimit) payload.model_context_window = Number(windowLimit);
        const rawConcurrency = dialogValue('max_concurrent_sessions');
        if (rawConcurrency !== '') {
          if (!/^\d+$/.test(rawConcurrency)) {
            toast(t('并发上限必须为非负整数', 'Concurrency limit must be a non-negative integer'), true);
            return true;
          }
          payload.max_concurrent_sessions = Number(rawConcurrency);
        } else {
          payload.max_concurrent_sessions = 0;
        }
        const temp = dialogValue('temperature'); payload.temperature = temp === '' ? '' : Number(temp);
        payload.thinking_mode = 'enabled';
        payload.reasoning_effort = dialogValue('reasoning_effort');
        payload.system_prompt_mode = dialogValue('system_prompt_mode');
        payload.multimodal_mode = dialogValue('multimodal_mode');
        payload.input_modalities = Array.from(document.querySelectorAll('#st-dlg-body [data-input-modality]:checked')).map((el) => el.dataset.inputModality);
        payload.capability_description = dialogValue('capability_description');
        if (capabilityAutomatic) payload.capability_description = '';
        payload.responses_store_disabled = document.querySelector('#st-dlg-body [data-field="responses_store_disabled"]').checked;
        await api('/api/model_profiles', { method: 'POST', body: payload });
        toast(t('已保存并生效', 'Saved'));
        reload();
      },
      onSeg: () => false,
    });
    const body = document.getElementById('st-dlg-body');
    wireDialogFieldA11y(body);

    const providerSelect = body.querySelector('[data-field="provider_id"]');
    const providerSummary = body.querySelector('[data-provider-summary]');
    const newProviderFields = body.querySelector('[data-new-provider-fields]');
    const baseInput = body.querySelector('[data-field="base_url"]');
    let appliedLimits = autoLimits;

    const selectedProvider = () => {
      const value = providerSelect ? providerSelect.value : initialProviderId;
      return value && value !== NEW_PROVIDER_VALUE ? (providerMap.get(value) || null) : null;
    };
    const effectiveBaseUrl = () => {
      const prov = selectedProvider();
      return prov ? String(prov.base_url || '') : dialogValue('base_url');
    };
    const effectiveLlmType = () => dialogValue('llm_type') || 'openai-completions';
    const syncAutoLimits = (url) => {
      if (!isNew || !appliedLimits) return;
      const nextLimits = huaweiLimitDefaults(url);
      ['model_context_window', 'context_window', 'max_output_tokens'].forEach((field) => {
        const input = body.querySelector('[data-field="' + field + '"]');
        if (!input) return;
        const current = String(input.value || '').trim();
        if (current === '' || current === appliedLimits[field]) input.value = nextLimits[field];
      });
      appliedLimits = nextLimits;
    };
    const syncProviderUi = () => {
      const prov = selectedProvider();
      if (providerSummary) {
        providerSummary.hidden = !prov;
        if (prov) providerSummary.innerHTML = renderProviderSummaryHtml(prov);
      }
      if (newProviderFields) newProviderFields.hidden = !!prov;
      const subEl = document.getElementById('st-dlg-sub');
      if (subEl) subEl.textContent = dialogSub();
      syncAutoLimits(effectiveBaseUrl());
    };
    if (providerSelect) providerSelect.addEventListener('change', syncProviderUi);
    if (providerSummary) {
      providerSummary.addEventListener('click', (event) => {
        const editBtn = event.target.closest('[data-act="model-edit-provider"]');
        if (!editBtn) return;
        const prov = selectedProvider();
        if (prov) providerDialog(prov);
      });
    }
    if (isNew && baseInput) {
      baseInput.addEventListener('change', () => {
        if (!selectedProvider()) syncAutoLimits(baseInput.value);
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
      const prov = selectedProvider();
      probeBtn.disabled = true;
      status.textContent = t('正在探测…', 'Probing…');
      try {
        const response = await api('/api/model_profiles/probe', { method: 'POST', body: {
          provider_id: prov ? prov.id : '',
          profile_id: p.id || '',
          base_url: effectiveBaseUrl(),
          api_key: prov ? '' : dialogValue('api_key'),
          model: dialogValue('model'),
          llm_type: effectiveLlmType(),
          model_context_window: dialogValue('model_context_window'),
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
      const prov = selectedProvider();
      const model = dialogValue('model');
      const baseUrl = effectiveBaseUrl();
      if (!model) { toast(t('请填写模型名称', 'Model name is required'), true); return; }
      if (!baseUrl) { toast(t('请填写 API 地址', 'API base URL is required'), true); return; }
      connectBtn.disabled = true;
      if (status) status.innerHTML = W.status('warn', esc(t('正在测试…', 'Testing…')));
      try {
        const response = await api('/api/model_profiles/connectivity', { method: 'POST', body: {
          id: p.id,
          provider_id: prov ? prov.id : '',
          base_url: baseUrl,
          api_key: prov ? '' : dialogValue('api_key'),
          model: model,
          llm_type: effectiveLlmType(),
        } });
        renderConnectivity(status, response.probe || {});
      } catch (error) {
        if (status) status.innerHTML = W.status('err', esc(String(error.message || error)));
      } finally { connectBtn.disabled = false; }
    });
    const fetchBtn = body && body.querySelector('[data-act="model-fetch"]');
    /* ── 「从接口获取」：模型列表放进自绘菜单，筛选框属于菜单本身 ───────────── */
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
      modelMenu.style.maxHeight = '';
      const natural = modelMenu.offsetHeight || 288;
      const below = window.innerHeight - rect.bottom - GAP - MARGIN;
      const above = rect.top - GAP - MARGIN;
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
      const prov = selectedProvider();
      const hint = modelMenu.querySelector('[data-model-hint]');
      if (hint) {
        hint.textContent = (prov && prov.api_key_set)
          ? t('使用当前服务商已保存的密钥', 'Using the provider’s saved key')
          : (p.api_key_set && !dialogValue('api_key') ? t('使用已保存的密钥', 'Using the saved key') : '');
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
        const prov = selectedProvider();
        const baseUrl = effectiveBaseUrl();
        if (!baseUrl) { toast(t('请先填写 API 地址', 'Fill the API base URL first'), true); return; }
        fetchBtn.disabled = true;
        fetchBtn.textContent = t('获取中…', 'Fetching…');
        try {
          const res = await api('/api/model_profiles/discover', {
            method: 'POST',
            body: {
              provider_id: prov ? prov.id : '',
              base_url: baseUrl,
              api_key: prov ? '' : dialogValue('api_key'),
              llm_type: effectiveLlmType(),
              profile_id: p.id || '',
            },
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

  /* ── 模型档案排序：拖手柄 / ↑↓ 键（支持按服务商分组内的实时排序 + 服务商整体排序） ── */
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
    const lists = Array.from(root.querySelectorAll('[data-profile-list]'));
    if (!lists.length) return;
    const allRows = () => Array.from(root.querySelectorAll('[data-profile-list] > [data-profile-id]'));
    const allDomIds = () => allRows().map((row) => row.dataset.profileId);
    let savedIds = allDomIds(), pendingIds = null, saving = false, saveTimer = null;

    const syncOrder = () => {
      const byId = new Map((d.profiles || []).map((profile) => [String(profile.id), profile]));
      d.profiles = allDomIds().map((id, index) => {
        const profile = byId.get(id);
        if (profile) profile.priority = index + 1;
        return profile;
      }).filter(Boolean);
      if (root.isConnected) window.__lastProfiles = d.profiles;
      allRows().forEach((row, index) => {
        const badge = row.querySelector('[data-profile-default]');
        if (badge) badge.hidden = index !== 0;
      });
    };

    const setListsBusy = (busy) => {
      lists.forEach((list) => {
        if (busy) list.setAttribute('aria-busy', 'true');
        else list.removeAttribute('aria-busy');
      });
    };

    const restoreList = (list, ids) => {
      const all = Array.from(list.children);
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
      setListsBusy(true);
      try {
        await api('/api/model_profiles/reorder', { method: 'POST', body: { ordered_ids: ids } });
        savedIds = ids;
        if (!pendingIds && root.isConnected) toast(t('顺序已保存', 'Order saved'));
      } catch (error) {
        pendingIds = null;
        lists.forEach((list) => {
          const listSet = new Set(Array.from(list.children).map((row) => row.dataset.profileId));
          restoreList(list, savedIds.filter((id) => listSet.has(id)));
        });
        if (root.isConnected) reportError(error);
      } finally {
        saving = false;
        setListsBusy(false);
        if (pendingIds) savePending();
      }
    };
    const persist = (ids) => {
      pendingIds = ids;
      clearTimeout(saveTimer);
      saveTimer = setTimeout(savePending, 120);
    };

    root.__persistProfileOrder = () => {
      syncOrder();
      persist(allDomIds());
    };

    lists.forEach((list) => {
      const rows = () => Array.from(list.children);
      const domIds = () => rows().map((row) => row.dataset.profileId);
      let dragFrame = null, dragY = 0;

      const restore = (ids = savedIds) => restoreList(list, ids);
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
          if (JSON.stringify(ids) !== JSON.stringify(state.beforeIds)) persist(allDomIds());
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
          persist(allDomIds());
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
    });
  }

  A.registerSection({
    id: 'models', icon: 'model', zh: '模型', en: 'Models', mode: 'instant',
    zhSub: '先按服务商配置 API 与密钥，再在服务商下添加模型；排在最前的可用模型是新会话默认。',
    enSub: 'Configure providers (endpoint & API key) first, then add models under them; the first enabled model is default.',
    async load() { return api('/api/model_profiles'); },
    render(d) {
      const catalog = normalizeModelCatalog(d);
      let globalIndex = 0;
      const multipleGroups = catalog.groups.length > 1;
      const groupsHtml = catalog.groups.map((group, groupIndex) => {
        const prov = group.provider;
        const headerCount = prov.headers && typeof prov.headers === 'object' ? Object.keys(prov.headers).length : 0;
        const hasExtraBody = !!String(prov.extra_body_json || '').trim();
        const modelRows = group.profiles.map((p) => {
          const isFirst = globalIndex === 0;
          globalIndex += 1;
          const ctxText = formatTokenShort(p.context_window);
          const outText = formatTokenShort(p.max_output_tokens);
          const maxConc = Number(p.max_concurrent_sessions) || 0;
          const activeConc = Number(p.active_concurrent_sessions) || 0;
          const concText = maxConc > 0
            ? (activeConc > 0 ? t('并发 ', 'conc ') + activeConc + '/' + maxConc : t('并发 ', 'max ') + maxConc)
            : '';
          const fullProto = llmTypeForUi(p.llm_type);
          const metaParts = [
            '<span class="st-proto-tag is-sm" title="' + esc(fullProto) + '">' + esc(shortLlmTypeLabel(fullProto)) + '</span>',
            '<span class="st-mono">' + esc(p.model) + '</span>',
            ctxText ? esc(ctxText) + ' ctx' : '',
            outText ? esc(outText) + ' out' : '',
            concText ? esc(concText) : '',
          ].filter(Boolean);
          const metaTitle = [
            fullProto,
            p.model,
            p.context_window ? 'ctx ' + p.context_window : '',
            p.max_output_tokens ? 'out ' + p.max_output_tokens : '',
            maxConc > 0 ? t('并发上限 ', 'concurrency limit ') + (activeConc > 0 ? activeConc + '/' + maxConc : maxConc) : '',
          ].filter(Boolean).join(' · ');
          const isOff = p.enabled === false;
          return '<div class="st-lrow st-profile-row" data-profile-id="' + esc(p.id) + '"' + (isOff ? ' data-disabled="1"' : '') + '>' +
            '<button type="button" class="st-drag-handle" aria-label="' + esc(t('拖动排序', 'Drag to reorder')) +
              '" title="' + esc(t('拖动调整顺序，或选中后按 ↑ / ↓', 'Drag to reorder, or focus and press ↑ / ↓')) + '">' +
              GRIP_SVG + '</button>' +
            '<div class="st-li-main">' +
              '<div class="st-li-t">' +
                '<span class="st-profile-name" title="' + esc(p.name || p.model) + '">' + esc(p.name || p.model) + '</span>' +
                '<span data-profile-default' + (isFirst ? '' : ' hidden') + '><span class="st-chip is-default">' + t('默认', 'Default') + '</span></span>' +
                (isOff ? '<span class="st-chip is-muted">' + t('已停用', 'Off') + '</span>' : '') +
              '</div>' +
              '<div class="st-li-s st-profile-meta" title="' + esc(metaTitle) + '">' + metaParts[0] + ' ' + metaParts.slice(1).join(' <span class="st-dot">·</span> ') + '</div>' +
            '</div>' +
            '<div class="st-li-act">' +
              W.sw('profile:' + p.id, !isOff) +
              '<button type="button" class="st-btn sm text" data-act="model-connect-row" data-id="' + esc(p.id) + '">' + t('测试', 'Test') + '</button>' +
              '<button type="button" class="st-btn sm text" data-act="model-edit" data-id="' + esc(p.id) + '">' + t('编辑', 'Edit') + '</button>' +
              '<button type="button" class="st-btn sm text st-danger-subtle" data-act="model-del" data-id="' + esc(p.id) + '" data-name="' + esc(p.name || p.model) + '">' + t('删除', 'Delete') + '</button>' +
            '</div>' +
          '</div>';
        }).join('');

        const orderButtons = multipleGroups
          ? '<span class="st-provider-order">' +
              '<button type="button" class="st-icon-btn" data-act="provider-move-up" data-provider-id="' + esc(prov.id) + '"' +
                (groupIndex === 0 ? ' disabled' : '') + ' aria-label="' + esc(t('上移服务商', 'Move provider up')) + '" title="' + esc(t('上移服务商优先级', 'Move provider up')) + '">' + UI_ICONS.up + '</button>' +
              '<button type="button" class="st-icon-btn" data-act="provider-move-down" data-provider-id="' + esc(prov.id) + '"' +
                (groupIndex === catalog.groups.length - 1 ? ' disabled' : '') + ' aria-label="' + esc(t('下移服务商', 'Move provider down')) + '" title="' + esc(t('下移服务商优先级', 'Move provider down')) + '">' + UI_ICONS.down + '</button>' +
            '</span>'
          : '';

        const countText = group.profiles.length + t(' 个模型', group.profiles.length === 1 ? ' model' : ' models');
        const extraTags = [
          headerCount ? headerCount + t(' 请求头', ' headers') : '',
          hasExtraBody ? t('请求体', 'extra body') : '',
        ].filter(Boolean).join(' · ');
        return '<section class="st-card st-provider-group" data-provider-id="' + esc(prov.id) + '">' +
          '<div class="st-provider-head">' +
            '<div class="st-provider-top">' +
              '<div class="st-provider-title">' +
                '<span class="st-provider-name" title="' + esc(prov.name || prov.base_url) + '">' + esc(prov.name || prov.base_url) + '</span>' +
              '</div>' +
              '<div class="st-provider-acts">' +
                orderButtons +
                '<button type="button" class="st-btn sm' + (group.profiles.length ? '' : ' primary') + '" data-act="provider-add-model" data-provider-id="' + esc(prov.id) + '">' +
                  UI_ICONS.plus + '<span>' + t('添加模型', 'Add model') + '</span></button>' +
                '<button type="button" class="st-icon-btn" data-act="provider-edit" data-provider-id="' + esc(prov.id) + '" aria-label="' + esc(t('编辑服务商', 'Edit provider')) + '" title="' + esc(t('编辑服务商', 'Edit provider')) + '">' + UI_ICONS.edit + '</button>' +
                '<button type="button" class="st-icon-btn st-danger-subtle" data-act="provider-del" data-provider-id="' + esc(prov.id) + '" data-name="' + esc(prov.name || prov.base_url) + '" data-count="' + group.profiles.length + '" aria-label="' + esc(t('删除服务商', 'Delete provider')) + '" title="' + esc(t('删除服务商', 'Delete provider')) + '">' + UI_ICONS.trash + '</button>' +
              '</div>' +
            '</div>' +
            '<div class="st-provider-meta">' +
              '<span class="st-key-dot ' + (prov.api_key_set ? 'is-ok' : 'is-warn') + '"><i></i>' +
                esc(prov.api_key_set ? t('已配置密钥', 'Key saved') : t('未配置密钥', 'No key')) + '</span>' +
              '<span class="st-dot">·</span>' +
              '<span class="st-provider-url st-mono" title="' + esc(prov.base_url || '') + '">' + esc(prov.base_url || '') + '</span>' +
              '<span class="st-dot">·</span>' +
              '<span class="st-provider-count">' + esc(countText) +
                (extraTags ? ' · ' + esc(extraTags) : '') + '</span>' +
            '</div>' +
          '</div>' +
          '<div class="st-provider-models">' +
            (modelRows
              ? '<div class="st-profile-list" data-profile-list data-provider-id="' + esc(prov.id) + '">' + modelRows + '</div>'
              : '<div class="st-provider-empty">' + esc(t('暂无模型，点击右上角「添加模型」即可复用当前 API 与密钥。',
                'No models yet — click Add model above to reuse this endpoint and key.')) + '</div>') +
          '</div>' +
        '</section>';
      }).join('');

      const summary = catalog.groups.length
        ? catalog.groups.length + t(' 个服务商', catalog.groups.length === 1 ? ' provider' : ' providers') +
          ' · ' + catalog.profiles.length + t(' 个模型', catalog.profiles.length === 1 ? ' model' : ' models')
        : t('按服务商分组配置', 'Grouped by provider');

      const toolbar = '<div class="st-models-toolbar">' +
        '<span class="st-models-summary">' + esc(summary) + '</span>' +
        '<div class="st-models-toolbar-acts">' +
          W.btn(t('添加服务商', 'Add provider'), 'provider-add') +
          W.btn(t('添加模型', 'Add model'), 'model-add', 'primary') +
        '</div>' +
      '</div>';

      const bodyHtml = groupsHtml
        ? '<div class="st-provider-groups" data-provider-groups>' + groupsHtml + '</div>'
        : '<div class="st-card">' + W.empty(t('还没有服务商或模型，点「添加服务商」或「添加模型」开始。', 'No providers or models yet — click Add provider or Add model.')) + '</div>';

      return toolbar + bodyHtml +
        W.note(t('模型档案保存在 <span class="st-mono">.config/model_profiles.json</span>；密钥保存在服务商下且只写不回显。' +
          '同服务商下新增模型无需重复填写 API 与密钥；拖左侧手柄（或选中按 <span class="st-mono">↑</span> / <span class="st-mono">↓</span>）可调整优先级。',
          'Profiles live in <span class="st-mono">.config/model_profiles.json</span>; keys are stored per provider and write-only. ' +
          'Add models under a provider without re-entering credentials, and drag handles (or press <span class="st-mono">↑</span> / <span class="st-mono">↓</span>) to change priority.'));
    },
    onToggle(key, on) {
      if (key.indexOf('profile:') !== 0) return;
      const id = key.slice('profile:'.length);
      api('/api/model_profiles/' + encodeURIComponent(id) + '/enabled', { method: 'POST', body: { enabled: on } })
        .then(() => toast(on ? t('已启用', 'Enabled') : t('已停用', 'Disabled')))
        .catch((err) => { reportError(err); reload(); });
    },
    onAction(act, el) {
      if (act === 'provider-add') { providerDialog(null); return; }
      if (act === 'provider-edit') {
        const providers = window.__lastProviders || [];
        const target = providers.find((item) => String(item.id) === String(el.dataset.providerId));
        if (target) providerDialog(target);
        return;
      }
      if (act === 'provider-add-model') {
        modelDialog(null, { providerId: el.dataset.providerId });
        return;
      }
      if (act === 'provider-move-up' || act === 'provider-move-down') {
        const container = document.querySelector('[data-provider-groups]');
        const group = el.closest('.st-provider-group');
        if (!container || !group) return;
        const sibling = act === 'provider-move-up' ? group.previousElementSibling : group.nextElementSibling;
        if (!sibling) return;
        if (act === 'provider-move-up') container.insertBefore(group, sibling);
        else container.insertBefore(sibling, group);
        const groups = Array.from(container.querySelectorAll('.st-provider-group'));
        groups.forEach((node, idx) => {
          const up = node.querySelector('[data-act="provider-move-up"]');
          const down = node.querySelector('[data-act="provider-move-down"]');
          if (up) up.disabled = idx === 0;
          if (down) down.disabled = idx === groups.length - 1;
        });
        const root = document.getElementById('st-body');
        if (root && typeof root.__persistProfileOrder === 'function') root.__persistProfileOrder();
        return;
      }
      if (act === 'provider-del') {
        const name = el.dataset.name || '';
        const count = Number(el.dataset.count || 0);
        const msg = count > 0
          ? t('删除服务商「', 'Delete provider "') + name + t('」及其下 ', '" and its ') + count + t(' 个模型档案？', ' model profiles?')
          : t('删除服务商「', 'Delete provider "') + name + t('」？', '"?');
        askConfirm(msg, () => {
          const query = count > 0 ? '?delete_models=1' : '';
          api('/api/model_providers/' + encodeURIComponent(el.dataset.providerId) + query, { method: 'DELETE' })
            .then(() => { toast(t('已删除服务商', 'Provider deleted')); reload(); })
            .catch(reportError);
        });
        return;
      }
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
      const catalog = normalizeModelCatalog(d);
      window.__lastProviders = catalog.providers;
      window.__lastProfiles = catalog.profiles;
      wireProfileReorder(root, d);
      /* 欢迎页「立即配置首个模型」带 add=1 进来：渲染完直接弹添加模型对话框（新建服务商模式）。 */
      if (A.consumeAutoAddModel && A.consumeAutoAddModel()) modelDialog(null, { forceNewProvider: true });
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
