/** HTTP(S) browser UI with iframe and desktop guest carriers. */
function dockBrowserMsIcon(name) {
    if (typeof dockMsIcon === 'function') return dockMsIcon(name);
    if (globalThis.MyAgentIcons && globalThis.MyAgentIcons.icon) return globalThis.MyAgentIcons.icon(name);
    return '<span class="ms-icon" aria-hidden="true" data-i18n-skip="1" data-icon="' + name + '"></span>';
}
const DOCK_BROWSER_ICON = dockBrowserMsIcon('language');
const DOCK_BROWSER_TOOL_ICONS = {
    back: dockBrowserMsIcon('arrow_back'),
    forward: dockBrowserMsIcon('arrow_forward'),
    reload: dockBrowserMsIcon('refresh'),
    go: dockBrowserMsIcon('subdirectory_arrow_left'),
    external: dockBrowserMsIcon('open_in_new'),
};
function dockParseBrowserAddress(value) {
    const input = String(value || '').trim();
    if (!input || input.length > 16384) return null;
    try {
        const explicit = /^[a-z][a-z\d+.-]*:(?!\d+(?:[/?#]|$))/i.test(input);
        const url = new URL(explicit ? input : 'https://' + input);
        if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null;
        const app = new URL(location.href);
        if (url.origin === app.origin || (url.port === app.port && ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname))) return null;
        return url;
    } catch { return null; }
}

class DockBrowserPage {
    constructor(initialUrl, workspace, changed) {
        this.changed = changed;
        this.workspace = workspace;
        this.title = dockPageText('浏览器', 'Browser');
        this.history = [];
        this.index = -1;
        this.unknown = false;
        this.disposed = false;
        this.epoch = 0;
        this.bridge = globalThis.sugarAgentDesktop?.browser;
        this.element = document.createElement('div');
        this.element.className = 'dock-browser-page';
        const form = document.createElement('form');
        form.className = 'dock-browser-toolbar';
        const button = (icon, zh, en, action) => {
            const item = document.createElement('button');
            item.type = 'button'; item.className = 'dock-browser-tool';
            item.innerHTML = DOCK_BROWSER_TOOL_ICONS[icon]; item.title = dockPageText(zh, en);
            item.setAttribute('aria-label', item.title); item.addEventListener('click', action);
            form.appendChild(item); return item;
        };
        this.back = button('back', '后退', 'Back', () => this.navigateHistory(-1));
        this.forward = button('forward', '前进', 'Forward', () => this.navigateHistory(1));
        this.reloadButton = button('reload', '刷新', 'Reload', () => this.reload());
        this.addressBox = document.createElement('div');
        this.addressBox.className = 'dock-browser-address-box';
        this.address = document.createElement('input');
        this.address.className = 'dock-browser-address';
        this.address.type = 'text'; this.address.placeholder = dockPageText('输入网址', 'Enter a URL');
        this.address.autocomplete = 'off'; this.address.spellcheck = false;
        this.address.setAttribute('autocapitalize', 'off'); this.address.setAttribute('inputmode', 'url');
        this.address.setAttribute('aria-label', this.address.placeholder);
        this.addressChanged = document.createElement('span');
        this.addressChanged.className = 'dock-browser-address-changed';
        this.addressChanged.textContent = dockPageText('地址已变化', 'Address changed');
        this.addressBox.append(this.address, this.addressChanged);
        form.appendChild(this.addressBox);
        const go = button('go', '前往', 'Go', () => this.load(this.address.value));
        go.classList.add('dock-browser-address-go');
        this.addressBox.appendChild(go);
        this.external = button('external', '在系统浏览器中打开', 'Open in system browser', () => {
            if (!this.current || this.unknown) return;
            if (globalThis.sugarAgentDesktop?.openExternal) globalThis.sugarAgentDesktop.openExternal(this.current);
            else window.open(this.current, '_blank', 'noopener,noreferrer');
        });
        form.addEventListener('submit', event => { event.preventDefault(); this.load(this.address.value); });
        this.notice = document.createElement('div');
        this.notice.className = 'dock-browser-notice'; this.notice.setAttribute('role', 'status');
        this.viewport = document.createElement('div');
        this.viewport.className = 'dock-browser-viewport';
        this.placeholder = document.createElement('div');
        this.placeholder.className = 'dock-browser-placeholder';
        const globe = document.createElement('span');
        globe.className = 'dock-browser-placeholder-icon'; globe.innerHTML = DOCK_BROWSER_ICON;
        this.placeholderText = document.createElement('span');
        this.placeholderText.setAttribute('role', 'status');
        this.placeholder.append(globe, this.placeholderText);
        this.viewport.appendChild(this.placeholder);
        this.element.append(form, this.viewport, this.notice);
        this.updateControls();
        this.setLoading(false);
        if (initialUrl) this.load(initialUrl);
    }

    setLoading(loading) {
        this.placeholder.hidden = Boolean(this.current) && !loading;
        this.placeholderText.textContent = loading ? dockPageText('正在加载网页…', 'Loading page…')
            : dockPageText('输入网址开始浏览', 'Enter a URL to browse');
    }

    async load(value, historyIndex) {
        const url = dockParseBrowserAddress(value);
        if (!url) {
            this.notice.textContent = dockPageText('请输入有效的 HTTP(S) 地址，不能访问应用自身或包含账号密码',
                'Use an HTTP(S) URL without credentials or the application address');
            return;
        }
        this.current = url.href; this.unknown = false; this.address.value = url.href;
        this.notice.textContent = ''; this.setLoading(true);
        this.title = url.hostname; this.changed();
        if (!this.bridge) {
            if (historyIndex === undefined) {
                this.history.splice(this.index + 1);
                this.history.push(url.href); this.index = this.history.length - 1;
            } else this.index = historyIndex;
            this.createIframe(url.href);
        } else {
            try {
                const frame = await this.ensureGuest();
                if (!frame || this.disposed || this.current !== url.href) return;
                await frame.loadURL(url.href);
            } catch (error) {
                if (!this.disposed && this.current === url.href && error?.code !== 'ERR_ABORTED') {
                    this.setLoading(false);
                    this.notice.textContent = dockPageText('网页加载失败：', 'Page failed: ') + error.message;
                }
            }
        }
        this.updateControls();
    }

    createIframe(url) {
        this.frame?.remove();
        const frame = document.createElement('iframe');
        frame.title = this.title; frame.referrerPolicy = 'no-referrer';
        // Popups route through the explicit external action; no top navigation is granted.
        frame.setAttribute('sandbox', 'allow-scripts allow-forms');
        let loads = 0;
        frame.addEventListener('load', () => {
            if (this.disposed || frame !== this.frame) return;
            this.setLoading(false);
            if (++loads > 1) {
                this.unknown = true;
                this.notice.textContent = dockPageText('页面已导航，当前地址不可读取；刷新返回地址栏中的网址。',
                    'The page navigated; its address is unavailable. Reload returns to the displayed URL.');
            }
            this.updateControls();
        });
        frame.addEventListener('error', () => {
            if (this.disposed || frame !== this.frame) return;
            this.setLoading(false);
            this.notice.textContent = dockPageText('页面加载失败，可在系统浏览器中打开', 'Page failed; open it in the system browser');
        });
        this.notice.textContent = dockPageText('网页可能限制嵌入；无法显示时请在系统浏览器中打开。',
            'Some sites block embedding. Use the system browser if the page cannot be displayed.');
        frame.src = url; this.frame = frame; this.viewport.appendChild(frame);
    }

    ensureGuest() {
        if (this.frame) return Promise.resolve(this.frame);
        if (this.pending) return this.pending;
        const epoch = ++this.epoch;
        this.pending = (async () => {
            const reservation = await this.bridge.acquire(this.workspace);
            if (this.disposed || epoch !== this.epoch) { await this.bridge.release(reservation.lease); return null; }
            this.lease = reservation.lease;
            const frame = document.createElement('webview');
            frame.setAttribute('partition', reservation.partition);
            frame.setAttribute('allowpopups', '');
            frame.setAttribute('src', 'about:blank#' + reservation.lease);
            this.frame = frame;
            // A page asking for a new window keeps the page you are reading: the
            // target opens in the second pane (see dockRightOpenBrowser `split`).
            this.unsubscribe = this.bridge.onOpenRequested(reservation.lease, url => dockRightOpenBrowser(url, { split: true }));
            const ready = new Promise((resolve, reject) => {
                const timer = setTimeout(() => reject(new Error('Browser startup timed out')), 15000);
                this.cancelReady = () => { clearTimeout(timer); resolve(null); };
                frame.addEventListener('dom-ready', () => { clearTimeout(timer); this.cancelReady = null; resolve(frame); }, { once: true });
            });
            const observe = () => {
                if (this.disposed || frame !== this.frame) return;
                try {
                    const url = dockParseBrowserAddress(frame.getURL());
                    if (url) {
                        if (!this.firstDocument) { frame.clearHistory(); this.firstDocument = true; }
                        this.current = url.href; this.address.value = url.href;
                        this.title = frame.getTitle() || url.hostname;
                        this.notice.textContent = ''; this.changed();
                    }
                    this.updateControls();
                } catch { /* A newly attached guest has no readable navigation state yet. */ }
            };
            for (const name of ['did-navigate', 'did-navigate-in-page', 'page-title-updated', 'did-stop-loading']) frame.addEventListener(name, observe);
            frame.addEventListener('did-start-loading', () => { if (!this.disposed && frame === this.frame) this.setLoading(true); });
            frame.addEventListener('did-stop-loading', () => { if (!this.disposed && frame === this.frame) this.setLoading(false); });
            frame.addEventListener('did-fail-load', event => {
                if (!this.disposed && frame === this.frame && event.isMainFrame && event.errorCode !== -3) {
                    this.setLoading(false);
                    this.notice.textContent = dockPageText('网页加载失败：', 'Page failed: ') + event.errorDescription;
                }
            });
            frame.addEventListener('render-process-gone', () => {
                this.setLoading(false);
                this.notice.textContent = dockPageText('浏览器进程已退出，点击刷新重试', 'Browser exited; reload to retry');
                this.dropGuest();
            });
            this.viewport.appendChild(frame);
            try { return await ready; }
            catch (error) { await this.dropGuest(); throw error; }
        })().finally(() => { this.pending = null; });
        return this.pending;
    }

    navigateHistory(delta) {
        if (this.bridge) {
            try { if (delta < 0) this.frame?.goBack(); else this.frame?.goForward(); } catch { /* Guest may have closed. */ }
        } else if (!this.unknown && this.history[this.index + delta]) this.load(this.history[this.index + delta], this.index + delta);
    }

    reload() {
        if (!this.current) return;
        if (this.bridge && this.frame) { try { this.frame.reload(); } catch { this.load(this.current); } }
        else this.load(this.current, this.index);
    }

    updateControls() {
        let back = false, forward = false;
        if (this.bridge && this.frame) {
            try { back = this.frame.canGoBack(); forward = this.frame.canGoForward(); } catch { /* Guest is starting. */ }
        } else if (!this.unknown) { back = this.index > 0; forward = this.index >= 0 && this.index < this.history.length - 1; }
        this.back.disabled = !back; this.forward.disabled = !forward;
        this.reloadButton.disabled = !this.current;
        this.external.disabled = !this.current || this.unknown;
        this.addressBox.classList.toggle('is-unknown', this.unknown);
        this.addressChanged.hidden = !this.unknown;
    }

    async dropGuest() {
        const lease = this.lease;
        this.lease = null; this.epoch++;
        this.cancelReady?.(); this.cancelReady = null;
        this.unsubscribe?.(); this.unsubscribe = null;
        this.frame?.remove(); this.frame = null; this.firstDocument = false;
        if (lease) await this.bridge.release(lease).catch(error => console.warn('Browser release failed', error));
    }

    dispose() { this.disposed = true; this.dropGuest(); }
}

function dockRightOpenBrowser(value = '', options = {}) {
    if (value && !dockParseBrowserAddress(value)) return false;
    dockRightEnsureMounted();
    const surfaceId = dockRightSurfaceKey(currentSessionId) || DOCK_APP_SURFACE_KEY;
    // `split`: the link came from inside the column, so it opens beside the page
    // it came from instead of replacing it. The new pane's seed page is replaced
    // rather than left as a second tab next to the link.
    let paneId = options.paneId;
    let replaceTab = options.replaceTab;
    if (paneId === undefined && options.split) {
        let createdPane;
        dockActionSplitPane(surfaceId, undefined, dockRightSeed(), id => { createdPane = id; }, DOCK_RIGHT_AREA);
        const layout = createdPane ? dockSurfaceOf(surfaceId, DOCK_RIGHT_AREA)?.layout : null;
        const pane = layout && layout.nodes ? layout.nodes[createdPane] : null;
        if (pane) {
            paneId = createdPane;
            if (pane.tabs && pane.tabs.length === 1) replaceTab = pane.tabs[0];
        }
    }
    const request = { url: value, workspace: typeof getActiveWorkDir === 'function' ? getActiveWorkDir() : '',
        sessionId: String(currentSessionId || ''), nonce: String(options.presentationId || crypto.randomUUID()) };
    dockRightState.sessionId = surfaceId;
    dockActionOpenContent(surfaceId, { kind: 'browser', title: String(options.title || dockPageText('浏览器', 'Browser')).slice(0, 100),
        contentId: 'myagent-browser://page/' + encodeURIComponent(JSON.stringify(request)),
        paneId: replaceTab === undefined ? paneId : undefined,
        replaceTab, revealIfOpened: !!options.presentationId }, dockRightSeed(), null, DOCK_RIGHT_AREA);
    dockRightEnsureWidthMode(surfaceId); dockRightRender();
    return true;
}

function dockBrowserPageBody(tab) {
    let request;
    try { request = JSON.parse(decodeURIComponent(tab.contentId.slice('myagent-browser://page/'.length))); }
    catch { return dockRightNote(dockPageText('浏览器页面地址无效', 'Invalid browser page address')); }
    return dockRightPageHost.seat(tab, changed => new DockBrowserPage(request.url,
        request.workspace || 'session:' + request.sessionId, changed));
}
