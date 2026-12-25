/* ═══════════════════════════════════════════════════════════════════════
   设置中心 · 外壳（注册表 / 导航 / i18n / 主题 / API / 组件 / 弹窗）
   SugarAgent · /settings
   ═══════════════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  const BOOT = window.__MYAGENT_SETTINGS__ || {};
  /* 内嵌模式：由聊天页浮层用 iframe 打开（齿轮入口），点「返回聊天」= 关浮层。
     后端会下发 embedded，但页面自己也认 iframe —— 不依赖后端是否已重启。 */
  function isFramed() {
    try { return window.self !== window.top; } catch (e) { return true; }
  }
  const EMBEDDED = !!BOOT.embedded || isFramed();
  const SECTIONS = [];
  let sectionCleanup = null;
  const LS_LANG = 'myagent-language';
  const LS_THEME = 'myagent-theme';
  const LS_FONT = 'myagent-font-level';
  const LS_FONT_PX = 'myagent-font-size-px';
  /* 字号轴：学 DSH 的整数 px 步进（那边 12–17），这里按 SugarAgent 现状把上限放到 20 */
  const FONT_MIN = 12;
  const FONT_MAX = 20;
  const FONT_DEFAULT = 16;
  const FONT_LEVEL_PX = [14, 16, 17];   /* 旧三档 0/1/2 的像素值，用于迁移 */

  const clampFont = (px) => Math.max(FONT_MIN, Math.min(FONT_MAX, px));
  const storedFontPx = () => {
    const raw = parseInt(localStorage.getItem(LS_FONT_PX), 10);
    if (!isNaN(raw)) return clampFont(raw);
    const level = parseInt(localStorage.getItem(LS_FONT), 10);
    return FONT_LEVEL_PX[isNaN(level) || level < 0 || level > 2 ? 1 : level] || FONT_DEFAULT;
  };

  const state = {
    lang: localStorage.getItem(LS_LANG) === 'en' ? 'en' : 'zh',
    section: BOOT.section || 'general',
    dirty: false,
    dirtyMessage: '',
    data: {},        /* 分区数据缓存：sectionId -> payload */
    dialog: null,    /* 当前弹窗 */
    confirm: null,
  };

  const t = (zh, en) => (state.lang === 'zh' ? zh : en);
  const permissionOptions = () => [
    { v: 'ask_for_approval', t: t('请求批准', 'Ask for approval') },
    { v: 'approve_for_me', t: t('替我审批', 'Approve for me') },
    { v: 'full_access', t: t('完全访问权限', 'Full access') },
  ];
  function enhancePaths(root) {
    if (window.MyAgentPathPicker) window.MyAgentPathPicker.scan(root);
    if (window.MyAgentPackageImport) window.MyAgentPackageImport.bind(root);
  }
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.prototype.slice.call((root || document).querySelectorAll(sel));

  /* ── 图标：统一使用本地裁剪的 Material Symbols Rounded（wght 300，悬停实心） ── */
  const ICONS = {
    schedules: 'event_repeat',
    general: 'settings',
    model: 'neurology',
    skills: 'auto_awesome',
    plugins: 'extension',
    hooks: 'webhook',
    mcp: 'dns',
    security: 'verified_user',
    env: 'tag',
    path: 'folder_open',
    usage: 'bar_chart',
    chevron: 'chevron_right',
    chevronDown: 'keyboard_arrow_down',
    search: 'search',
  };
  const icon = (key, size) => {
    const name = ICONS[key] || (/^[a-z0-9_]+$/.test(String(key || '')) ? String(key) : ICONS.general);
    const px = size || 17;
    return '<span class="ms-icon st-ico" style="--ms-size:' + px + 'px" aria-hidden="true" data-i18n-skip="1" data-icon="' + name + '"></span>';
  };

  /* ── API ─────────────────────────────────────────────────────────────── */
  async function api(path, options) {
    const opts = Object.assign({ credentials: 'same-origin', headers: {} }, options || {});
    const cache = window.MyAgentResourceCache;
    const reading = !opts.method || opts.method.toUpperCase() === 'GET';
    if (reading && cache && cache.supports(path)) return cache.get(path);
    if (opts.body !== undefined && typeof opts.body !== 'string') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(path, opts);
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) {
      const msg = (data && (data.error || data.detail)) || ('HTTP ' + res.status);
      const error = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
      // 结构化冲突（技能已存在 → 409 conflict）等要靠 payload 决定下一步
      error.payload = data;
      error.status = res.status;
      throw error;
    }
    if (data && data.ok === false) throw new Error(data.error || t('请求失败', 'Request failed'));
    if (!reading && cache) cache.invalidate();
    if (!reading && (path.endsWith('/enabled') && path.startsWith('/api/plugins/') || path === '/api/extensions/reload')) {
      window.parent.postMessage({ type: 'myagent:plugins-changed' }, window.location.origin);
    }
    return data || {};
  }

  /* ── 组件 ────────────────────────────────────────────────────────────── */
  const W = {
    card: (title, hint, inner, actions) => '<div class="st-card">' +
      (title ? '<div class="st-card-head"><span class="st-t">' + title + '</span>' +
        (hint ? '<span class="st-h">' + hint + '</span>' : '') +
        '<span class="st-acts">' + (actions || '') + '</span></div>' : '') + inner + '</div>',
    row: (label, hint, ctl, cls, searchText) => '<div class="st-row ' + (cls || '') + '"' +
      (searchText == null ? '' : ' data-search-text="' + esc(searchText) + '"') + '>' +
      '<div><div class="st-label">' + label + '</div>' + (hint ? '<div class="st-hint">' + hint + '</div>' : '') + '</div>' +
      '<div class="st-ctl">' + ctl + '</div></div>',
    lrow: (title, sub, acts, searchText) => '<div class="st-lrow"' +
      (searchText == null ? '' : ' data-search-text="' + esc(searchText) + '"') + '><div class="st-li-main">' +
      '<div class="st-li-t">' + title + '</div>' + (sub ? '<div class="st-li-s">' + sub + '</div>' : '') +
      '</div><div class="st-li-act">' + (acts || '') + '</div></div>',
    seg: (key, value, options) => '<div class="st-seg">' + options.map((o) =>
      '<button type="button" data-act="seg" data-key="' + key + '" data-val="' + esc(o.v) + '" class="' +
      (String(value) === String(o.v) ? 'is-on' : '') + '">' + o.t + '</button>').join('') + '</div>',
    sw: (key, on, attrs) => '<button type="button" class="st-sw' + (on ? ' is-on' : '') + '" data-act="toggle" data-key="' +
      esc(key) + '" role="switch" aria-checked="' + (on ? 'true' : 'false') + '" ' + (attrs || '') + '></button>',
    btn: (label, act, kind, attrs) => '<button type="button" class="st-btn ' + (kind || '') + '" data-act="' +
      (act || 'noop') + '" ' + (attrs || '') + '>' + label + '</button>',
    chip: (text) => '<span class="st-chip">' + text + '</span>',
    status: (kind, text) => '<span class="st-status ' + kind + '"><i></i>' + text + '</span>',
    /* 悬停/聚焦浮框：详情类的字段（如技能说明）不该在列表里铺开，挂在这里按需看 */
    tip: (label, text, cls) => '<span class="st-tip-target' + (cls ? ' ' + cls : '') + '" tabindex="0" data-tip="' +
      esc(text || '') + '">' + label + '</span>',
    /* 字号步进器（学 DSH FontSizeRow）：药丸里是可输入的数值，右侧悬浮上下箭头，尾巴跟 px 单位 */
    fontStepper: (px) => '<span class="st-stepper">' +
      '<input class="st-stepper-input" data-act="font-size-input" type="text" inputmode="numeric" autocomplete="off" spellcheck="false" ' +
        'aria-label="' + esc(t('字号（px）', 'Font size (px)')) + '" value="' + esc(String(px)) + '">' +
      '<span class="st-stepper-arrows">' +
        '<button type="button" class="st-stepper-arrow" data-act="font-up" aria-label="' + esc(t('增大字号', 'Increase font size')) + '">' +
          '<span class="ms-icon" style="--ms-size:13px" aria-hidden="true" data-i18n-skip="1" data-icon="keyboard_arrow_up"></span>' +
        '</button>' +
        '<button type="button" class="st-stepper-arrow" data-act="font-down" aria-label="' + esc(t('减小字号', 'Decrease font size')) + '">' +
          '<span class="ms-icon" style="--ms-size:13px" aria-hidden="true" data-i18n-skip="1" data-icon="keyboard_arrow_down"></span>' +
        '</button>' +
      '</span></span><span class="st-unit">px</span>',
    input: (key, value, ph, type, attrs) => '<input class="st-input" type="' + (type || 'text') + '" data-field="' + esc(key) +
      '" value="' + esc(value == null ? '' : value) + '" placeholder="' + esc(ph || '') + '"' + (attrs ? ' ' + attrs : '') + '>',
    note: (html) => '<div class="st-note">' + html + '</div>',
    empty: (text) => '<div class="st-empty">' + text + '</div>',
    adv: (title, inner, open) => '<details class="st-adv"' + (open ? ' open' : '') + '><summary>' +
      '<span class="ms-icon st-caret" style="--ms-size:15px" aria-hidden="true" data-i18n-skip="1" data-icon="chevron_right"></span>' +
      title + '</summary><div class="st-inner">' + inner + '</div></details>',
    search: (placeholder, value) => '<div class="st-search">' + icon('search', 14) +
      '<input data-act="search" placeholder="' + esc(placeholder) + '" value="' + esc(value || '') + '"></div>',
  };

  /* ── 公共自绘浮层列表 & 原生 select 增强（统一深色主题与键盘导航） ──── */
  let selectUid = 0;
  let bodySelectCleanup = null;
  let dialogSelectCleanup = null;

  function wireListboxPopover(cfg) {
    const { trigger, pop, list, optionSelector, search, onOpen, onSelect, closeOthers, maxHeight = 280 } = cfg;
    if (!trigger || !pop || !list) return { open() {}, close() {}, place() {}, destroy() {} };
    const place = () => {
      if (pop.hidden) return;
      const rect = trigger.getBoundingClientRect();
      const margin = 8, gap = 6;
      const spaceBelow = window.innerHeight - rect.bottom - margin;
      const spaceAbove = rect.top - margin;
      const openUp = spaceBelow < Math.min(220, maxHeight) && spaceAbove > spaceBelow;
      pop.classList.toggle('is-up', openUp);
      pop.style.position = 'fixed';
      pop.style.minWidth = Math.min(Math.max(rect.width, 140), window.innerWidth - margin * 2) + 'px';
      pop.style.maxHeight = Math.max(120, Math.min(maxHeight, (openUp ? spaceAbove : spaceBelow) - gap)) + 'px';
      if (openUp) {
        pop.style.top = 'auto';
        pop.style.bottom = Math.max(margin, window.innerHeight - rect.top + gap) + 'px';
      } else {
        pop.style.bottom = 'auto';
        pop.style.top = Math.max(margin, rect.bottom + gap) + 'px';
      }
      pop.style.left = '';
      pop.style.right = Math.max(margin, window.innerWidth - rect.right) + 'px';
      const box = pop.getBoundingClientRect();
      if (box.left < margin) {
        pop.style.right = 'auto';
        pop.style.left = margin + 'px';
      }
    };
    const close = () => {
      pop.hidden = true;
      trigger.setAttribute('aria-expanded', 'false');
    };
    const open = () => {
      if (trigger.disabled) return;
      if (closeOthers) closeOthers(pop);
      if (onOpen) onOpen();
      pop.hidden = false;
      trigger.setAttribute('aria-expanded', 'true');
      place();
      if (search) {
        search.focus();
      } else {
        requestAnimationFrame(() => {
          const active = list.querySelector('[aria-selected="true"]') || list.querySelector(optionSelector);
          if (active) active.focus();
        });
      }
    };
    const onTrigger = (event) => {
      if (event.type === 'keydown' && !['Enter', ' ', 'ArrowDown'].includes(event.key)) return;
      event.preventDefault();
      if (pop.hidden) open(); else close();
    };
    const onList = (event) => {
      const option = event.target.closest(optionSelector);
      if (option && onSelect) onSelect(option);
    };
    const onKey = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        close();
        trigger.focus();
        return;
      }
      if (event.key === 'Enter') {
        if (search && event.target === search) {
          event.preventDefault();
          event.stopPropagation();
          const first = list.querySelector(optionSelector);
          if (first && onSelect) onSelect(first);
          return;
        }
        const option = event.target.closest(optionSelector);
        if (option) {
          event.preventDefault();
          event.stopPropagation();
          if (onSelect) onSelect(option);
        }
        return;
      }
      if (event.key === ' ' && (!search || event.target !== search)) {
        const option = event.target.closest(optionSelector);
        if (option) {
          event.preventDefault();
          if (onSelect) onSelect(option);
        }
        return;
      }
      if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
      const options = Array.from(list.querySelectorAll(optionSelector));
      if (!options.length) return;
      const index = options.indexOf(document.activeElement);
      const next = event.key === 'ArrowDown'
        ? Math.min(options.length - 1, index + 1)
        : Math.max(0, index < 0 ? 0 : index - 1);
      options[next].focus();
      event.preventDefault();
    };
    const outside = (event) => {
      if (!pop.hidden && !pop.contains(event.target) && !trigger.contains(event.target)) close();
    };
    const onScroll = (event) => {
      if (pop.hidden) return;
      if (event.target && pop.contains(event.target)) return;
      const rect = trigger.getBoundingClientRect();
      if (rect.bottom < 0 || rect.top > window.innerHeight) close(); else place();
    };
    trigger.addEventListener('click', onTrigger);
    trigger.addEventListener('keydown', onTrigger);
    list.addEventListener('click', onList);
    pop.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', outside, true);
    document.addEventListener('scroll', onScroll, true);
    window.addEventListener('resize', place);
    return {
      open, close, place,
      destroy() {
        trigger.removeEventListener('click', onTrigger);
        trigger.removeEventListener('keydown', onTrigger);
        list.removeEventListener('click', onList);
        pop.removeEventListener('keydown', onKey);
        document.removeEventListener('pointerdown', outside, true);
        document.removeEventListener('scroll', onScroll, true);
        window.removeEventListener('resize', place);
      },
    };
  }

  function enhanceSelects(root) {
    if (!root) return () => {};
    const cleanups = [];
    const closeAll = (except) => {
      root.querySelectorAll('[data-select-pop]').forEach((pop) => {
        if (pop !== except) pop.hidden = true;
      });
      root.querySelectorAll('[data-select-trigger]').forEach((btn) => {
        const pop = btn.nextElementSibling;
        btn.setAttribute('aria-expanded', String(!!(pop && !pop.hidden)));
      });
    };
    Array.from(root.querySelectorAll('select')).forEach((select) => {
      if (select.dataset.stSelectEnhanced === '1' || select.hasAttribute('data-native-select')) return;
      const parent = select.parentNode;
      if (!parent) return;
      const name = select.dataset.field || select.dataset.ud || select.dataset.key || ('sel-' + (++selectUid));
      const wrap = document.createElement('span');
      wrap.className = 'st-select' + (select.classList.contains('sm') ? ' sm' : '') +
        (select.style.width || select.classList.contains('sm') ? '' : ' is-full');
      wrap.setAttribute('data-select-wrap', name);
      if (select.style.width) {
        wrap.style.width = select.style.width;
        select.style.width = '';
      }
      parent.insertBefore(wrap, select);
      select.dataset.stSelectEnhanced = '1';
      select.classList.add('st-select-native');
      select.tabIndex = -1;
      select.setAttribute('aria-hidden', 'true');

      const trigger = document.createElement('button');
      trigger.type = 'button';
      trigger.className = 'st-select-trigger';
      trigger.setAttribute('data-select-trigger', name);
      trigger.setAttribute('aria-haspopup', 'listbox');
      trigger.setAttribute('aria-expanded', 'false');
      if (select.getAttribute('aria-label')) trigger.setAttribute('aria-label', select.getAttribute('aria-label'));
      trigger.disabled = !!select.disabled;
      const label = document.createElement('span');
      label.setAttribute('data-select-label', name);
      label.textContent = select.options[select.selectedIndex]?.text || '';
      trigger.appendChild(label);
      trigger.insertAdjacentHTML('beforeend', icon('chevronDown', 12));
      wrap.appendChild(trigger);

      const pop = document.createElement('div');
      pop.className = 'st-select-pop';
      pop.setAttribute('data-select-pop', name);
      pop.hidden = true;
      const list = document.createElement('div');
      list.className = 'st-select-list';
      list.setAttribute('role', 'listbox');
      list.setAttribute('data-select-list', name);
      pop.appendChild(list);
      wrap.appendChild(pop);
      wrap.appendChild(select);

      const render = () => {
        list.innerHTML = Array.from(select.options).map((option) =>
          '<button type="button" role="option" aria-selected="' + (option.selected ? 'true' : 'false') +
          '" class="st-select-option' + (option.selected ? ' is-on' : '') + '" data-select-value="' + esc(option.value) + '">' +
          esc(option.text) + '</button>'
        ).join('');
      };
      const sync = () => {
        label.textContent = select.options[select.selectedIndex]?.text || '';
        trigger.disabled = !!select.disabled;
        if (!pop.hidden) render();
      };
      const popover = wireListboxPopover({
        trigger, pop, list, optionSelector: '[data-select-value]', closeOthers: closeAll,
        onOpen() {
          trigger.disabled = !!select.disabled;
          render();
        },
        onSelect(option) {
          const next = option.dataset.selectValue;
          if (select.value !== next) {
            select.value = next;
            select.dispatchEvent(new Event('input', { bubbles: true }));
            select.dispatchEvent(new Event('change', { bubbles: true }));
          }
          sync();
          popover.close();
          trigger.focus();
        },
      });
      select.addEventListener('change', sync);
      cleanups.push(() => {
        popover.destroy();
        select.removeEventListener('change', sync);
      });
    });
    return () => cleanups.forEach((fn) => fn());
  }

  /* ── 提示 / 确认 / 弹窗 ──────────────────────────────────────────────── */
  let toastTimer = null;
  /* 悬停浮框：一个单例气泡，跟随 [data-tip] 的目标定位（超出视口会翻到上方） */
  let tipEl = null;
  function ensureTip() {
    if (!tipEl) {
      tipEl = document.createElement('div');
      tipEl.className = 'st-tip';
      tipEl.hidden = true;
      document.body.appendChild(tipEl);
    }
    return tipEl;
  }
  function showTip(target) {
    const text = target && target.getAttribute ? target.getAttribute('data-tip') : '';
    const el = ensureTip();
    if (!text) { el.hidden = true; return; }
    el.textContent = text;
    el.hidden = false;
    const rect = target.getBoundingClientRect();
    const box = el.getBoundingClientRect();
    const left = Math.max(8, Math.min(rect.left, window.innerWidth - box.width - 8));
    let top = rect.bottom + 8;
    if (top + box.height > window.innerHeight - 8) top = Math.max(8, rect.top - box.height - 8);
    el.style.left = left + 'px';
    el.style.top = top + 'px';
  }
  function hideTip() { if (tipEl) tipEl.hidden = true; }
  function toast(message, isError) {
    const el = $('#st-toast');
    el.textContent = message;
    el.classList.toggle('err', !!isError);
    el.classList.add('is-on');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('is-on'), isError ? 3200 : 1800);
  }
  function reportError(err) {
    console.error(err);
    toast(t('操作失败：', 'Failed: ') + (err && err.message ? err.message : err), true);
  }

  function askConfirm(message, onOk) {
    state.confirm = onOk;
    $('#st-cf-body').textContent = message;
    $('#st-confirm').hidden = false;
  }

  function openDialog(cfg) {
    if (dialogSelectCleanup) { dialogSelectCleanup(); dialogSelectCleanup = null; }
    if (state.dialog && state.dialog.cleanup) state.dialog.cleanup();
    state.dialog = cfg;
    $('#st-dlg-title').textContent = cfg.title || '';
    $('#st-dlg-sub').textContent = cfg.sub || '';
    $('#st-dlg-sub').hidden = !cfg.sub;
    $('#st-dlg-body').innerHTML = cfg.body || '';
    $('#st-dlg-ok').textContent = cfg.okText || t('保存', 'Save');
    $('#st-dialog [data-act="dlg-cancel"]').textContent = cfg.cancelText || t('取消', 'Cancel');
    $('#st-dialog').hidden = false;
    if (cfg.after) {
      const cleanup = cfg.after($('#st-dlg-body'));
      if (typeof cleanup === 'function') cfg.cleanup = cleanup;
    }
    enhancePaths($('#st-dlg-body'));
    dialogSelectCleanup = enhanceSelects($('#st-dlg-body'));
  }
  function closeDialog(force) {
    if (force !== true && state.dialog && state.dialog.beforeClose && !state.dialog.beforeClose()) return false;
    if (dialogSelectCleanup) { dialogSelectCleanup(); dialogSelectCleanup = null; }
    if (state.dialog && state.dialog.cleanup) state.dialog.cleanup();
    state.dialog = null;
    /* 弹窗里可能挂着自绘浮层（模型列表菜单），关窗时一并收掉 */
    const floating = $('#st-dlg-body .st-model-menu');
    if (floating) floating.remove();
    $('#st-dialog').hidden = true;
  }
  function dialogValue(field) {
    const el = $('[data-field="' + field + '"]', $('#st-dlg-body'));
    return el ? el.value.trim() : '';
  }

  /* ── 遮罩点击关闭：按下点落在遮罩内部的内容上时不算数 ──────────────────
     浏览器把 click 派发给「按下目标」和「松开目标」的最近公共祖先：在窗口里
     按住鼠标、拖到遮罩上再松开时，这个祖先恰好就是遮罩，只判断 event.target
     就会把一次拖拽误判成「点了遮罩」而关掉窗口。
     所以这里记下按下起点：只要它落在遮罩的子元素（窗口内容）上，随后落到遮罩
     上的 click 一律忽略。真正从遮罩上按下又松开的点击照旧关闭；没有 pointerdown
     的程序化 click（脚本 / 无障碍入口）保持原行为。 */
  function bindBackdropDismiss(backdrop, onDismiss) {
    if (!backdrop) return;
    let pressOnContent = false;
    backdrop.addEventListener('pointerdown', (event) => {
      pressOnContent = event.button === 0 && event.target !== backdrop;
    });
    backdrop.addEventListener('pointercancel', () => { pressOnContent = false; });
    backdrop.addEventListener('click', (event) => {
      const dismissed = event.target === backdrop && !pressOnContent;
      pressOnContent = false;
      if (dismissed) onDismiss(event);
    });
  }

  /* ── 脏值 / 保存条 ───────────────────────────────────────────────────── */
  function setDirty(dirty, message) {
    state.dirty = !!dirty;
    state.dirtyMessage = message || '';
    updateFooter();
  }
  function updateFooter() {
    const section = current();
    const explicit = !!(section && section.mode === 'explicit');
    $('#st-footer').hidden = !explicit;
    if (!explicit) return;
    /* 显式保存的分区：保存条常驻，脏值优先提示 */
    $('#st-dirty-msg').textContent = state.dirty
      ? (state.dirtyMessage || t('有未保存的更改', 'Unsaved changes'))
      : t('改完点「保存」才会写入', 'Click Save to apply changes');
  }

  /* ── 主题 / 字体（与聊天页共用同一批 localStorage 键） ───────────────── */
  function applyThemeFromStorage() {
    const raw = localStorage.getItem(LS_THEME);
    const root = document.documentElement;
    root.classList.remove('theme-light', 'theme-dark', 'theme-purple', 'theme-paper');
    if (raw === 'paper') root.classList.add('theme-light', 'theme-paper');
    else if (raw === 'deep-dark') root.classList.add('theme-dark');
    else if (raw === 'purple') root.classList.add('theme-purple');
    else if (raw === 'dark') root.classList.add('theme-purple');
    else root.classList.add('theme-light');
    applyFontFromStorage();
  }
  function applyFontFromStorage() {
    applyStFontSize(storedFontPx());
  }
  /* 设置中心自己的文字尺度跟着字号轴走：比正文低 2px 为基准，其余档位保持原先的相对关系 */
  function applyStFontSize(px) {
    const fpx = clampFont(px);
    const base = Math.max(11, fpx - 2);
    const root = document.documentElement;
    root.setAttribute('data-font-size', String(fpx));
    root.style.setProperty('--st-fs', base + 'px');
    root.style.setProperty('--st-fs-lg', fpx + 'px');
    root.style.setProperty('--st-fs-sm', Math.max(10, base - 1) + 'px');
    root.style.setProperty('--st-fs-xs', Math.max(9, base - 2) + 'px');
  }

  /* ── 导航 / 分区渲染 ────────────────────────────────────────────────── */
  function current() { return SECTIONS.filter((s) => s.id === state.section)[0] || SECTIONS[0]; }

  function renderNav() {
    $('#st-nav-list').innerHTML = SECTIONS.map((s) => '<button type="button" class="st-cell' +
      (s.id === state.section ? ' is-on' : '') + '" data-act="nav" data-id="' + esc(s.id) + '">' +
      icon(s.icon) + '<span class="st-lbl">' + esc(t(s.zh, s.en)) + '</span></button>').join('');
    if (window.MyAgentUiTasks && window.MyAgentResourceCache) {
      const catalogs = { models: '/api/model_profiles', skills: '/api/skills',
        hooks: '/api/extensions', plugins: '/api/plugins/catalog', mcp: '/api/mcp/tools' };
      $('#st-nav-list').querySelectorAll('[data-id]').forEach(button => {
        const path = catalogs[button.dataset.id];
        if (path) window.MyAgentUiTasks.bindIntent(button, path, () => window.MyAgentResourceCache.get(path));
      });
    }
  }

  let searchTimer = null;
  let sectionLoadEpoch = 0;
  let sectionInteractionRevision = 0;

  function filterSearchRows() {
    const body = $('#st-body');
    const q = String(state.search || '').toLowerCase();
    const rows = Array.from(body.querySelectorAll('[data-search-text]'));
    rows.forEach((row) => { row.hidden = !!q && row.dataset.searchText.toLowerCase().indexOf(q) < 0; });
    body.querySelectorAll('.st-card').forEach((card) => {
      const items = Array.from(card.querySelectorAll('[data-search-text]'));
      card.hidden = items.length > 0 && items.every((row) => row.hidden);
    });
    const empty = body.querySelector('[data-search-empty]');
    if (empty) empty.hidden = !rows.length || rows.some((row) => !row.hidden);
  }

  function canLeaveSettings() {
    if (state.dialog && state.dialog.beforeClose && !state.dialog.beforeClose()) return false;
    if (document.querySelector('[data-plugin-settings-frame][data-dirty="true"]')) {
      return window.confirm(t('有未保存的更改，仍要离开吗？', 'Unsaved changes. Leave anyway?'));
    }
    return !state.dirty || !current() || current().mode !== 'explicit' ||
      window.confirm(t('有未保存的更改，仍要离开吗？', 'Unsaved changes. Leave anyway?'));
  }

  async function showSection(id, options) {
    const section = SECTIONS.filter((s) => s.id === id)[0];
    if (!section) return;
    if (!options || !options.force) {
      if (!canLeaveSettings()) return;
    }
    const previousSection = state.section;
    if (previousSection !== id) closeDialog(true);
    const loadEpoch = ++sectionLoadEpoch;
    const body = $('#st-body');
    // Retain a complete instant section on reopen. Explicit forms still reload
    // after the close/discard guard so unsaved values cannot reappear.
    const retained = !!(options && options.optimistic && previousSection === id &&
      ['general', 'models', 'skills', 'hooks', 'plugins'].includes(id) &&
      section.mode === 'instant' && !section.pluginOwned && state.data[id] &&
      !state.data[id].__error && body.querySelector('.st-card'));
    const previousData = state.data[id];
    const interactionRevision = sectionInteractionRevision;
    if (options && options.force && !options.reuseCache && window.MyAgentResourceCache) window.MyAgentResourceCache.invalidate(null, false);
    if (!retained && bodySelectCleanup) { bodySelectCleanup(); bodySelectCleanup = null; }
    if (!retained && sectionCleanup) { sectionCleanup(); sectionCleanup = null; }
    clearTimeout(searchTimer);
    hideTip();
    state.section = id;
    state.dirty = false;
    /* 只有真正换分区才清搜索词：分区内的 reload()（搜索补全、增删改后刷新）必须留着它，
       否则「技能 / 环境变量」的搜索框一敲字就被自己清空，看着像搜索坏了。 */
    if (previousSection !== id) state.search = '';
    if (location.hash !== '#' + id) {
      try { history.replaceState(null, '', '#' + id); } catch (e) { location.hash = id; }
    }
    if (!retained) renderNav();
    $('#st-title').textContent = t(section.zh, section.en);
    $('#st-sub').textContent = t(section.zhSub || '', section.enSub || '');
    updateFooter();
    if (!retained) body.innerHTML = '<div class="st-empty">' + t('加载中…', 'Loading…') + '</div>';
    body.setAttribute('aria-busy', 'true');
    let data = state.data[id];
    try {
      if (section.load) {
        const load = () => loadEpoch === sectionLoadEpoch ? section.load() : previousData;
        data = await (retained && window.MyAgentUiTasks ? window.MyAgentUiTasks.afterPaint(load) : load());
      }
    } catch (err) {
      data = { __error: err };
    }
    if (loadEpoch !== sectionLoadEpoch || state.section !== id) return;
    body.removeAttribute('aria-busy');
    if (retained) {
      if (data && data.__error) {
        toast(t('刷新失败，暂时显示上次内容', 'Refresh failed; showing previous content'), true);
        return;
      }
      // A background reply must not destroy a new edit, search focus or dialog.
      if (state.dirty || state.dialog || interactionRevision !== sectionInteractionRevision) return;
      if (JSON.stringify(data) === JSON.stringify(previousData)) return;
      if (bodySelectCleanup) { bodySelectCleanup(); bodySelectCleanup = null; }
      if (sectionCleanup) { sectionCleanup(); sectionCleanup = null; }
    }
    state.data[id] = data;
    if (data && data.__error) {
      body.innerHTML = W.note('<b>' + t('加载失败', 'Failed to load') + '：</b>' + esc(data.__error.message || data.__error) +
        '<br>' + t('若这是首次使用，请先完成配置向导。', 'If this is a fresh install, finish the setup wizard first.'));
      return;
    }
    try {
      body.innerHTML = section.render(data);
    } catch (err) {
      console.error(err);
      body.innerHTML = W.note('<b>' + t('这个分区渲染失败了', 'This section failed to render') + '：</b>' +
        esc(err && err.message ? err.message : err));
      return;
    }
    body.scrollTop = 0;
    if (section.after) {
      const cleanup = await section.after(body, data);
      if (typeof cleanup === 'function') {
        if (loadEpoch === sectionLoadEpoch) sectionCleanup = cleanup;
        else cleanup();
      }
    }
    if (loadEpoch !== sectionLoadEpoch || state.section !== id) return;
    enhancePaths(body);
    if (bodySelectCleanup) { bodySelectCleanup(); bodySelectCleanup = null; }
    bodySelectCleanup = enhanceSelects(body);
    if (section.onSearch) section.onSearch(state.search || '');
  }

  function reload() {
    return showSection(state.section, { force: true });
  }

  /* ── 全局事件 ───────────────────────────────────────────────────────── */
  function bindShell() {
    $('#st-body').addEventListener('pointerdown', () => { sectionInteractionRevision++; }, true);
    $('#st-body').addEventListener('input', () => { sectionInteractionRevision++; }, true);
    $('#st-body').addEventListener('keydown', () => { sectionInteractionRevision++; }, true);
    /* 遮罩关闭只认「从遮罩上按下」的点击，拖拽误关在这里根治 */
    bindBackdropDismiss($('#st-confirm'), askConfirmHide);
    bindBackdropDismiss($('#st-dialog'), closeDialog);

    document.addEventListener('click', (event) => {
      const el = event.target.closest('[data-act]');
      if (!el) return;
      const act = el.dataset.act;
      if (act === 'nav') { showSection(el.dataset.id); return; }
      if (act === 'cf-cancel') { askConfirmHide(); return; }
      if (act === 'cf-ok') { const fn = state.confirm; askConfirmHide(); if (fn) fn(); return; }
      if (act === 'dlg-cancel') { closeDialog(); return; }
      if (act === 'dlg-ok') {
        const cfg = state.dialog;
        if (!cfg) return;
        Promise.resolve()
          .then(() => cfg.onOk && cfg.onOk())
          .then((keep) => { if (keep !== true) closeDialog(true); })
          .catch(reportError);
        return;
      }
      if (act === 'seg') {
        if (state.dialog && state.dialog.onSeg && state.dialog.onSeg(el.dataset.key, el.dataset.val)) return;
        const handler = current() && current().onSeg;
        if (handler && handler(el.dataset.key, el.dataset.val, el)) return;
        return;
      }
      if (act === 'toggle') {
        const on = !el.classList.contains('is-on');
        el.classList.toggle('is-on', on);
        el.setAttribute('aria-checked', String(on));
        const handler = current() && current().onToggle;
        if (handler) handler(el.dataset.key, on, el);
        return;
      }
      if (act === 'select' && el.tagName === 'SELECT') return;
      const section = current();
      if (section && section.onAction) section.onAction(act, el);
    });

    document.addEventListener('change', (event) => {
      const el = event.target;
      if (el && el.matches && el.matches('select[data-act="select"]')) {
        const section = current();
        if (section && section.onAction) section.onAction('select', el);
      }
    });

    document.addEventListener('input', (event) => {
      const el = event.target;
      if (el.matches('[data-act="search"]')) {
        state.search = el.value;
        const section = current();
        if (section && section.onSearch) {
          clearTimeout(searchTimer);
          searchTimer = setTimeout(() => {
            if (current() === section) section.onSearch(state.search);
          }, 150);
        }
        return;
      }
      if (el.matches('[data-act="font-size-input"]')) {
        /* 只留数字，边输边生效（离焦/回车时由分区把值规范化） */
        const cleaned = String(el.value || '').replace(/[^0-9]/g, '').slice(0, 2);
        if (cleaned !== el.value) el.value = cleaned;
        const section = current();
        if (section && section.onFontInput) section.onFontInput(cleaned);
        return;
      }
      if (el.closest('#st-body')) {
        const section = current();
        if (section && section.mode === 'explicit') setDirty(true, section.dirtyMessage && t(section.dirtyMessage[0], section.dirtyMessage[1]));
      }
    });

    $('#st-back').addEventListener('click', () => { leaveSettings(); });

    /* 悬停 / 聚焦浮框（事件委托，动态渲染的内容也生效） */
    document.addEventListener('mouseover', (event) => {
      const el = event.target && event.target.closest ? event.target.closest('[data-tip]') : null;
      if (el) showTip(el); else hideTip();
    });
    document.addEventListener('mouseout', (event) => {
      const el = event.target && event.target.closest ? event.target.closest('[data-tip]') : null;
      if (el) hideTip();
    });
    document.addEventListener('focusin', (event) => {
      const el = event.target && event.target.closest ? event.target.closest('[data-tip]') : null;
      if (el) showTip(el);
    });
    document.addEventListener('focusout', () => { hideTip(); });
    document.addEventListener('scroll', () => { hideTip(); }, true);

    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      if (!$('#st-confirm').hidden) { event.preventDefault(); askConfirmHide(); }
      else if (!$('#st-dialog').hidden) { event.preventDefault(); closeDialog(); }
      else if (EMBEDDED) { event.preventDefault(); leaveSettings(); }
    });
    if (EMBEDDED) {
      document.documentElement.classList.add('st-embedded');
      const stage = document.querySelector('.st-stage');
      if (stage) bindBackdropDismiss(stage, leaveSettings);
    }
    $('#st-lang').addEventListener('click', () => {
      if (!canLeaveSettings()) return;
      state.lang = state.lang === 'zh' ? 'en' : 'zh';
      localStorage.setItem(LS_LANG, state.lang === 'en' ? 'en' : 'zh-CN');
      document.documentElement.lang = state.lang === 'en' ? 'en' : 'zh-CN';
      syncTopButtons();
      renderNav();
      showSection(state.section, { force: true, reuseCache: true });
    });
    $('#st-footer').addEventListener('click', (event) => {
      const el = event.target.closest('[data-act]');
      if (!el) return;
      if (el.dataset.act === 'discard') { setDirty(false); showSection(state.section, { force: true }); }
      if (el.dataset.act === 'save') {
        const section = current();
        if (section && section.save) {
          Promise.resolve(section.save(state.data[section.id]))
            .then(() => { setDirty(false); toast(t('已保存并生效', 'Saved')); return showSection(section.id, { force: true }); })
            .catch(reportError);
        }
      }
    });
    window.addEventListener('hashchange', () => {
      const id = location.hash.replace('#', '').split('?')[0];
      if (id && id !== state.section) showSection(id);
    });
  }
  function askConfirmHide() { state.confirm = null; $('#st-confirm').hidden = true; }

  function leaveSettings(options) {
    if (!canLeaveSettings()) return false;
    sectionLoadEpoch++;
    if (bodySelectCleanup) { bodySelectCleanup(); bodySelectCleanup = null; }
    if (sectionCleanup) { sectionCleanup(); sectionCleanup = null; }
    closeDialog(true);
    askConfirmHide();
    setDirty(false);
    if (EMBEDDED) {
      if (!options || options.notifyHost !== false) {
        try { window.parent.postMessage({ type: 'myagent:settings-close' }, window.location.origin); } catch (e) { /* ignore */ }
      }
      return true;
    }
    window.location.href = '/';
  }

  document.addEventListener('click', event => {
    const link = event.target.closest?.('a[href]');
    if (!link) return;
    const url = new URL(link.href, location.href);
    const match = url.origin === location.origin && /^\/plugins\/([a-z0-9][a-z0-9._-]{0,127})$/.exec(url.pathname);
    if (!match) return;
    event.preventDefault();
    const embedded = SECTIONS.find(section => section.pluginOwned && section.embeddedPage
      && section.id.startsWith('plugin:' + match[1] + ':'));
    if (embedded) { showSection(embedded.id); return; }
    if (EMBEDDED) {
      if (!leaveSettings({ notifyHost: false })) return;
      window.parent.postMessage({ type: 'myagent:settings-open-plugin', pluginId: match[1] }, location.origin);
    } else if (canLeaveSettings()) window.location.href = '/?open_plugin=' + encodeURIComponent(match[1]);
  });

  /* 偏好（主题 / 字号 / 会话列表 / 语言）实时回推给宿主聊天页，边改边变 */
  function notifyHostPrefs() {
    if (!EMBEDDED) return;
    const read = (key) => { try { return localStorage.getItem(key); } catch (e) { return null; } };
    const prefs = {
      theme: read('myagent-theme'),
      font: read('myagent-font-level'),
      fontPx: read('myagent-font-size-px'),
      list: read('myagent-session-list-mode'),
      groupby: read('myagent-session-group-by'),
      lang: read('myagent-language'),
      permissionMode: read('myagent-new-session-permission-mode') || '',
    };
    try { window.parent.postMessage({ type: 'myagent:settings-prefs', prefs }, window.location.origin); } catch (e) { /* ignore */ }
  }

  /* 与聊天页共用的偏好键：写 localStorage 的同时立刻回推宿主 —— 浮层开着也能看到背景实时变化 */
  const PREF_KEYS = {
    theme: 'myagent-theme',
    font: 'myagent-font-level',
    fontPx: 'myagent-font-size-px',
    list: 'myagent-session-list-mode',
    groupby: 'myagent-session-group-by',
    lang: 'myagent-language',
  };
  function setPref(name, value) {
    const patch = {};
    patch[name] = value;
    setPrefs(patch);
  }
  /* 一次写多个偏好只回推一次（字号同时要落 px 与新档位映射） */
  function setPrefs(patch) {
    Object.keys(patch || {}).forEach((name) => {
      const key = PREF_KEYS[name] || name;
      const value = patch[name];
      try {
        if (value === null || value === undefined || value === '') localStorage.removeItem(key);
        else localStorage.setItem(key, value);
      } catch (e) { /* ignore */ }
    });
    notifyHostPrefs();
  }

  function syncTopButtons() {
    const backBtn = $('#st-back');
    if (backBtn) {
      const backLabel = EMBEDDED ? t('关闭设置', 'Close settings') : t('返回聊天', 'Back to chat');
      backBtn.innerHTML = '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="' + (EMBEDDED ? 'close' : 'arrow_back') + '"></span>';
      backBtn.setAttribute('aria-label', backLabel);
      backBtn.title = backLabel;
    }
    const langBtn = $('#st-lang');
    if (langBtn) {
      const langLabel = state.lang === 'en' ? 'Switch to Chinese' : '切换为英文';
      langBtn.innerHTML = '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="translate"></span>';
      langBtn.setAttribute('aria-label', langLabel);
      langBtn.title = t('切换语言', 'Switch language');
    }
  }

  /* ── 对外接口 ───────────────────────────────────────────────────────── */
  window.MyAgentSettings = {
    registerSection(def) { SECTIONS.push(def); },
    replacePluginSections(definitions) {
      for (let index = SECTIONS.length - 1; index >= 0; index--) {
        if (SECTIONS[index].pluginOwned) SECTIONS.splice(index, 1);
      }
      SECTIONS.push(...definitions);
      renderNav();
      if (state.section.startsWith('plugin:') && !SECTIONS.some((section) => section.id === state.section)) showSection('plugins', { force: true });
    },
    t, esc, api, W, icon, toast, reportError, askConfirm, openDialog, closeDialog, dialogValue, enhancePaths, wireListboxPopover, enhanceSelects, permissionOptions,
    setDirty, setDirtyMessage(zh, en) { state.dirtyMessage = t(zh, en); updateFooter(); },
    reload, showSection, notifyHostPrefs, setPref, setPrefs, filterSearchRows,
    requestClose: leaveSettings,
    /* 欢迎页「立即配置首个模型」：模型分区渲染后自动弹出添加模型对话框（只消费一次）。 */
    consumeAutoAddModel() {
      if (!BOOT.autoAddModel) return false;
      BOOT.autoAddModel = false;
      return true;
    },
    storedFontPx, applyStFontSize, clampFont, FONT_MIN, FONT_MAX, FONT_DEFAULT, FONT_LEVEL_PX,
    get lang() { return state.lang; },
    get search() { return state.search || ''; },
    get currentSection() { return state.section; },
    boot() {
      applyThemeFromStorage();
      document.documentElement.lang = state.lang === 'en' ? 'en' : 'zh-CN';
      syncTopButtons();
      $('#st-dirty-msg').textContent = t('有未保存的更改', 'Unsaved changes');
      $('#st-cf-title').textContent = t('确认操作', 'Confirm');
      $('#st-dlg-title').textContent = '';
      bindShell();
      const hash = location.hash.replace('#', '').split('?')[0];
      const initial = SECTIONS.some((s) => s.id === hash) ? hash : hash.startsWith('plugin:') ? 'plugins' : state.section;
      showSection(SECTIONS.some((s) => s.id === initial) ? initial : SECTIONS[0].id, { force: true, reuseCache: true });
      if (this.loadPluginSections) {
        const epoch = sectionLoadEpoch;
        this.loadPluginSections().then(() => {
          if (epoch === sectionLoadEpoch && hash.startsWith('plugin:') && SECTIONS.some((s) => s.id === hash)) showSection(hash, { force: true, reuseCache: true });
        }).catch((error) => console.warn('Plugin settings unavailable', error));
      }
    },
    bootSection: BOOT,
  };
})();
