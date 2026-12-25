/**
 * The right details column: dsh's third column, built on the same dock engine
 * and renderer as the main split view.
 *
 * dsh divides the page into three parts — the session list on the left, the
 * conversation in the middle, and a details column on the right that opens from
 * a button at the conversation header's top-right corner and shows the file
 * tree, document previews, and file-change history. This module is that column:
 *
 *   - it mounts a dock surface in an area of its own (`right`), so its layouts
 *     are per session and completely separate from the main split view's;
 *   - it pushes the workspace (the column takes width; the conversation gives
 *     it up) and covers the viewport in fullscreen, which narrow screens use;
 *   - it ships three built-in page types, plus resource viewers:
 *       `files`     — the workspace tree            (/api/workspace-files)
 *       `document`  — one file's content           (images/media/text via the
 *                                                    workspace endpoints)
 *       `changes`   — the session's file changes   (the `ui.changes` payloads
 *                                                    already in the session's
 *                                                    history, with the same
 *                                                    undo/restore routes the
 *                                                    Change Review plugin uses)
 *   - opening a file from the tree lands in a `document` tab, exactly as dsh's
 *     tree opens `dsh-resource://file/…` addresses in its preview types.
 *
 * The column's width is draggable and remembered per browser; its surfaces stay
 * memory-only like dsh's.
 */

/** The area id this column's surfaces live under. */
const DOCK_RIGHT_AREA = 'right';

/** localStorage key for the column width. */
const DOCK_RIGHT_WIDTH_KEY = 'myagent-dock-rightbar-width';

/** Default column width in pixels. */
const DOCK_RIGHT_WIDTH_DEFAULT = 460;

/** Smallest and largest column widths in pixels. */
const DOCK_RIGHT_WIDTH_MIN = 320;
const DOCK_RIGHT_WIDTH_MAX = 960;

/** An expanded column must leave the workspace at least this many pixels of
    usable width; a narrower window keeps the column collapsed instead
    (feedback: a half-screen snap must not squeeze the workspace into a sliver).
    560 → 372 (2026-11): the chat column reflows (message column 68cqi, composer
    side controls fold to the narrow layout) well below the old floor, so the
    floor now sits at roughly two thirds of 560 and the details column can grow
    about a third wider before the workspace gives way. */
const DOCK_RIGHT_WORKSPACE_FLOOR = 372;

/** How much of the session history the change list scans, in pages of 500 events. */
const DOCK_RIGHT_CHANGE_PAGE_LIMIT = 500;
const DOCK_RIGHT_CHANGE_PAGE_MAX = 8;

/** Address prefix resource viewers claim. */
const DOCK_RIGHT_FILE_PREFIX = 'myagent-resource://file/';

/** Text reads are capped here; the endpoint truncates and says so. */
const DOCK_RIGHT_TEXT_MAX_BYTES = 200000;

/** The dsh-style refresh glyph (28px circle, 15px arrow) used by every page head. */
const DOCK_ICON_REFRESH = '<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M13.2 8a5.2 5.2 0 1 1-1.62-3.76" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" fill="none"/><path d="M13.4 2.6v3.1h-3.1" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>';

/** Session-overview glyph, verbatim from dsh `ui-primitives` `IconChecklistOutline14`. */
const DOCK_ICON_OVERVIEW = '<svg viewBox="0 0 14 14" fill="none" aria-hidden="true"><path d="M13.3277 9.69629V10.976H7.28086V9.69629H13.3277Z" fill="currentColor"/><path d="M13.3277 2.97256V4.25225H7.28086V2.97256H13.3277Z" fill="currentColor"/><path d="M4.64512 10.336C4.64505 9.62755 4.07081 9.05322 3.3623 9.05322C2.65386 9.05329 2.07956 9.62759 2.07949 10.336C2.07949 11.0445 2.65382 11.6188 3.3623 11.6188C4.07085 11.6188 4.64512 11.0446 4.64512 10.336ZM5.92559 10.336C5.92559 11.7515 4.77777 12.8993 3.3623 12.8993C1.94689 12.8993 0.799805 11.7515 0.799805 10.336C0.799871 8.92066 1.94693 7.7736 3.3623 7.77354C4.77773 7.77354 5.92552 8.92062 5.92559 10.336Z" fill="currentColor"/><path d="M4.64531 3.6123C4.6453 2.90382 4.07098 2.32949 3.3625 2.32949C2.65403 2.32951 2.0797 2.90383 2.07969 3.6123C2.07969 4.32079 2.65402 4.8951 3.3625 4.89512C4.07099 4.89512 4.64531 4.3208 4.64531 3.6123ZM5.925 3.6123C5.925 5.02772 4.77792 6.1748 3.3625 6.1748C1.9471 6.17479 0.8 5.02771 0.8 3.6123C0.800013 2.19691 1.9471 1.04982 3.3625 1.0498C4.77791 1.0498 5.92499 2.1969 5.925 3.6123Z" fill="currentColor"/></svg>';

/** The shared open-folder action glyph used when revealing a file's parent directory. */
const DOCK_ICON_REVEAL = window.MyAgentIcons.svg('folder-open');

/** Suffixes rendered as an inline image. Mirrors the backend's viewable image set. */
const DOCK_RIGHT_IMAGE_SUFFIXES = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg', 'ico', 'avif', 'jfif', 'tif', 'tiff'];

/** Suffixes rendered with a media element. */
const DOCK_RIGHT_AUDIO_SUFFIXES = ['mp3', 'wav', 'ogg', 'oga', 'm4a', 'aac', 'flac', 'opus', 'weba'];
const DOCK_RIGHT_VIDEO_SUFFIXES = ['mp4', 'webm', 'ogv', 'mov', 'm4v', 'mkv'];

/** Suffixes rendered as a sandboxed web page (with a source toggle). */
const DOCK_RIGHT_HTML_SUFFIXES = ['html', 'htm'];

/** Suffixes rendered as a document (rich markdown, with a source toggle). */
const DOCK_RIGHT_MD_SUFFIXES = ['md', 'markdown'];

/** Suffixes that go straight to the system app: never read as text (feedback #5). */
const DOCK_RIGHT_BINARY_SUFFIXES = ['pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'odt', 'ods', 'epub', 'zip', '7z', 'rar', 'gz', 'tar', 'exe', 'msi', 'dll', 'so', 'dylib', 'bin', 'pyc', 'class', 'jar', 'woff', 'woff2', 'ttf', 'otf', 'eot', 'db', 'sqlite', 'mp3', 'wav', 'flac', 'aac', 'ogg', 'mp4', 'mov', 'mkv', 'avi'];

/** The column's private state. */
const dockRightState = {
    host: null,
    sash: null,
    surface: null,
    floats: null,
    button: null,
    sessionId: null,
    width: DOCK_RIGHT_WIDTH_DEFAULT,
    preferredWidth: DOCK_RIGHT_WIDTH_DEFAULT,
    manualFullscreen: new Set(),
    lastWidth: 0,
    tabState: Object.create(null),
    dragging: false,
    revealFrame: null,
};

/** Plugin-fed child-agent rows and pending deep links, retained even before the page opens. */
const dockRightChangeReviewRows = new Map();
const dockRightChangeReviewFocus = new Map();

/** The column's rendered strings; the i18n observer translates them in English. */
function dockRightLabels() {
    return {
        toggle: '详情栏',
        open: '打开侧边栏',
        openAria: '打开右侧边栏',
        close: '收起侧边栏',
        fullscreen: '全屏显示',
        exitFullscreen: '退出全屏',
        guide: '开始',
        guideFiles: '工作区文件',
        guideFilesDesc: '浏览会话工作区的文件',
        guideChanges: '修改历史',
        guideChangesDesc: '查看本会话的文件改动',
        newTab: '新建窗口',
        preview: '网页预览',
        viewSource: '查看源码',
        viewPreview: '预览网页',
        previewDoc: '预览文档',
        reveal: '打开文件目录',
        files: '工作区文件',
        document: '文件内容',
        changes: '修改历史',
        refresh: '刷新',
        openSystem: '在系统应用中打开',
        loading: '正在载入…',
        loadFailed: '载入失败',
        emptyDir: '（空目录）',
        emptyChanges: '本会话暂无文件改动',
        emptyTurnChanges: '本轮暂无文件改动',
        scopeSession: '会话总览',
        turnFallback: '未命名提问',
        noLineStats: '未统计行数',
        undoAll: '全部撤销',
        restoreAll: '全部恢复',
        undoing: '正在撤销…',
        restoring: '正在恢复…',
        allUndone: '已全部撤销',
        allRestored: '已全部恢复',
        taskRunningReview: '任务和子任务全部结束后才可撤销或恢复',
        unsupported: '此文件类型暂不支持内嵌预览，可在系统应用中打开。',
        textUnavailable: '文本接口尚不可用（需重启服务加载新接口），可在系统应用中打开。',
        previewUnavailable: '预览接口尚不可用（需重启服务加载新接口），可在系统应用中打开。',
        truncated: '文本过长，仅显示前 200 KB。',
        previewApprox: '内嵌预览为简化还原，版式与字体可能与原文件略有差异。',
        previewTable: '预览表格',
        documentTruncated: '文档内容过长，仅显示前面部分。',
        slidesTruncated: '幻灯片过多，仅显示前 60 页。',
        rowsTruncated: '表格较大，仅显示部分行列。',
        columnsTruncated: '表格列过多，仅显示前 60 列。',
        sheetsTruncated: '工作表过多，仅显示前 24 个。',
        mediaSkipped: '部分图片过大，未嵌入预览。',
        emptyDocument: '文档没有可显示的内容。',
        pdfPreview: 'PDF 预览',
        previousSlide: '上一页',
        nextSlide: '下一页',
        jumpSlide: '跳转到指定页',
        slidePreview: '幻灯片预览',
        hiddenSheet: '隐藏工作表',
        undo: '撤销',
        restore: '恢复',
        undone: '已撤销',
        restored: '已恢复',
        fileSize: '大小',
        diff: '差分',
        added: '新增',
        removed: '删除',
        modified: '修改',
        renamed: '重命名',
    };
}

/** The labels the surface/float renderers read (split, chips, drop zones). */
function dockRightSurfaceLabels() {
    return {
        emptyPane: '此面板暂无内容',
        splitPane: '左右分屏',
        splitPaneDisabled: '分栏数量已达上限',
        splitPaneNarrow: '栏宽不足，拖宽侧边栏后再分栏',
        // Exact dsh glyph (dock frame with the divider at its centre).
        splitIconSVG: DOCK_ICON_SPLIT,
        closeTab: '关闭标签',
        addTab: '新建窗口',
        duplicateTab: '复制标签',
        refreshTab: '刷新',
        dockFloat: '收回到侧边栏',
        closeFloat: '关闭浮窗',
        dropZone: { center: '移入此面板', left: '分屏到左侧', right: '分屏到右侧' },
    };
}

/** One label. */
function dockRightText(key) {
    const labels = dockRightLabels();
    return labels[key] || key;
}

/** The suffix of a path, lower-case and without the dot. */
function dockRightSuffix(path) {
    const text = String(path || '');
    const index = text.lastIndexOf('.');
    if (index < 0 || index === text.length - 1) return '';
    return text.slice(index + 1).toLowerCase();
}

/** A human size. */
function dockRightSize(bytes) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value < 0) return '';
    if (value < 1024) return value + ' B';
    if (value < 1024 * 1024) return (value / 1024).toFixed(1) + ' KB';
    if (value < 1024 * 1024 * 1024) return (value / (1024 * 1024)).toFixed(1) + ' MB';
    return (value / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
}

/** The workspace-relative form of an absolute path, when it is inside the workspace. */
function dockRightRelPath(path) {
    const text = String(path || '');
    const root = String(getActiveWorkDir() || '').replace(/\\/g, '/').replace(/\/+$/, '');
    const normalized = text.replace(/\\/g, '/');
    const compare = /^[A-Za-z]:/.test(root) ? normalized.toLowerCase() : normalized;
    const base = /^[A-Za-z]:/.test(root) ? root.toLowerCase() : root;
    return base && compare.startsWith(base + '/') ? normalized.slice(root.length + 1) : text;
}

/** The basename of a path. */
function dockRightBasename(path) {
    const text = String(path || '').replace(/\\/g, '/');
    const index = text.lastIndexOf('/');
    return index < 0 ? text : text.slice(index + 1);
}

let dockRightCacheBustSeq = 0;

/** Monotonic cache-buster so consecutive refreshes within the same millisecond never collide. */
function dockRightCacheBust() {
    dockRightCacheBustSeq += 1;
    return String(Date.now()) + '-' + String(dockRightCacheBustSeq);
}

/** Normalize slashes and dot segments while preserving Windows drive, UNC, and POSIX roots. */
function dockRightNormalizePathString(rawPath) {
    const text = String(rawPath || '').trim().replace(/\\/g, '/');
    if (!text) return '';
    let prefix = '';
    let body = text;
    const drive = /^([A-Za-z]:)(\/|$)/.exec(body);
    if (drive) {
        prefix = drive[1] + '/';
        body = body.slice(drive[0].length);
    } else if (body.startsWith('//')) {
        prefix = '//';
        body = body.slice(2);
    } else if (body.startsWith('/')) {
        prefix = '/';
        body = body.slice(1);
    }
    const parts = [];
    const rawParts = body.split('/');
    for (let i = 0; i < rawParts.length; i += 1) {
        const segment = rawParts[i];
        if (!segment || segment === '.') continue;
        if (segment === '..') {
            if (parts.length > 0 && parts[parts.length - 1] !== '..') parts.pop();
            else if (!prefix) parts.push('..');
            continue;
        }
        parts.push(segment);
    }
    return prefix + parts.join('/');
}

/** Decode a `myagent-resource://file/…` address to its normalized workspace/native path. */
function dockRightFilePathFromAddress(address, context) {
    const text = String(address || '');
    if (!text.startsWith(DOCK_RIGHT_FILE_PREFIX)) return '';
    let raw = text.slice(DOCK_RIGHT_FILE_PREFIX.length);
    try { raw = decodeURIComponent(raw); } catch (error) { /* keep raw */ }
    const cleaned = dockRightNormalizePathString(raw);
    if (!cleaned) return '';
    const ctx = context || (typeof getWorkspaceRequestContext === 'function' ? getWorkspaceRequestContext() : undefined);
    const resolved = typeof workspaceAbsolutePath === 'function' ? workspaceAbsolutePath(cleaned, ctx) : cleaned;
    return dockRightNormalizePathString(resolved);
}

/** Case-aware comparison key for two normalized file paths (Windows paths are case-insensitive). */
function dockRightFileCompareKey(normalizedPath) {
    const text = String(normalizedPath || '');
    if (!text) return '';
    return (/^[A-Za-z]:\//.test(text) || text.startsWith('//')) ? text.toLowerCase() : text;
}

/**
 * Remember one page's scroll position per tab, so switching tabs away and
 * back lands where the reader left it (feedback #4). The positions live in
 * the tab's state object, next to the body's other bookkeeping.
 */
function dockRightTrackScroll(tabId, el) {
    if (!el) return;
    const state = dockRightState.tabState[tabId] || (dockRightState.tabState[tabId] = {});
    const apply = () => {
        if (!state.scroll) return;
        el.scrollTop = state.scroll.y;
        el.scrollLeft = state.scroll.x;
    };
    // Re-attached by the surface on every commit that shows this body again:
    // the browser drops a detached scroller's position, so the body carries
    // its own restore hook (feedback #4).
    el.__dockRestore = apply;
    if (state.scroll) requestAnimationFrame(apply);
    el.addEventListener('scroll', () => {
        state.scroll = { x: el.scrollLeft, y: el.scrollTop };
    }, { passive: true });
    return state;
}

/** A JSON fetch with its own deadline, so a stalled request cannot wedge a scan. */
async function dockRightFetchJSON(url, timeoutMs, options) {
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const outerSignal = options && options.signal;
    const abort = () => { if (controller) controller.abort(); };
    if (outerSignal) {
        if (outerSignal.aborted) abort();
        else outerSignal.addEventListener('abort', abort, { once: true });
    }
    const timer = setTimeout(() => {
        if (controller) {
            try { controller.abort(); } catch (error) { /* ignore */ }
        }
    }, Math.max(1000, Number(timeoutMs) || 15000));
    try {
        const fetchOptions = { cache: 'no-store' };
        if (controller) fetchOptions.signal = controller.signal;
        const response = await fetch(url, fetchOptions);
        let data = null;
        try { data = await response.json(); } catch (error) { data = null; }
        return { response: response, data: data };
    } finally {
        clearTimeout(timer);
        if (outerSignal) outerSignal.removeEventListener('abort', abort);
    }
}

/** A small per-category glyph for the file tree, in dsh's spirit (feedback #6). */
function dockRightFileIcon(name) {
    const ext = dockRightSuffix(name);
    const groups = [
        { test: ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg', 'ico', 'avif', 'jfif', 'tif', 'tiff'], color: '#61afef',
          body: '<rect x="2.5" y="3" width="11" height="10" rx="2" fill="none" stroke="currentColor" stroke-width="1.3"/><circle cx="6" cy="6.6" r="1.15" fill="currentColor"/><path d="M4 11.4l2.6-2.6 1.9 1.8 2.2-2.2 2.3 2.3" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"/>' },
        { test: ['js', 'mjs', 'cjs', 'ts', 'tsx', 'jsx', 'py', 'css', 'scss', 'html', 'htm', 'sh', 'ps1', 'bat', 'java', 'go', 'rs', 'c', 'cpp', 'h'], color: '#c678dd',
          body: '<path d="M6 4.2L3.2 8l2.8 3.8M10 4.2L12.8 8 10 11.8" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>' },
        { test: ['json', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'lock'], color: '#e5c07b',
          body: '<path d="M6.4 3.4C4.9 3.4 5 5.4 5 6.6c0 1-1 1.2-1.4 1.4.4.2 1.4.4 1.4 1.4 0 1.2-.1 3.2 1.4 3.2M9.6 3.4c1.5 0 1.4 2 1.4 3.2 0 1 1 1.2 1.4 1.4-.4.2-1.4.4-1.4 1.4 0 1.2.1 3.2-1.4 3.2" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>' },
        { test: ['doc', 'docx', 'rtf', 'odt'], color: '#4f86e8',
          body: '<rect x="2.8" y="2.6" width="10.4" height="10.8" rx="1.8" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M5.2 5.6h5.6M5.2 8h5.6M5.2 10.4h3.4" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>' },
        { test: ['xls', 'xlsx', 'xlsm', 'ods'], color: '#3aa675',
          body: '<rect x="2.8" y="2.8" width="10.4" height="10.4" rx="1.8" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M2.8 6.4h10.4M2.8 9.8h10.4M6.4 2.8v10.4" stroke="currentColor" stroke-width="1.15"/>' },
        { test: ['ppt', 'pptx', 'odp'], color: '#e0854a',
          body: '<rect x="2.4" y="3.4" width="11.2" height="8" rx="1.6" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M6.6 5.9l3.6 1.9-3.6 1.9z" fill="currentColor"/>' },
        { test: ['md', 'markdown', 'txt', 'rst', 'log', 'csv', 'tsv'], color: '#98c379',
          body: '<rect x="2.5" y="3" width="11" height="10" rx="2" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M5 6.2h6M5 8.4h6M5 10.6h3.6" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>' },
        { test: ['pdf'], color: '#e06c75',
          body: '<rect x="2.5" y="3" width="11" height="10" rx="2" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M5.2 11V5.4h2a1.6 1.6 0 010 3.2h-2" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round"/>' },
    ];
    let hit = groups.find((group) => group.test.indexOf(ext) >= 0);
    const color = hit ? hit.color : 'var(--text-tertiary)';
    const body = hit ? hit.body
        : '<path d="M4.6 2.8h4.2L12 6v7.2H4.6z" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M8.8 2.8V6H12" fill="none" stroke="currentColor" stroke-width="1.3"/>';
    return '<svg class="dock-files-icon" viewBox="0 0 16 16" aria-hidden="true" style="color:' + color + '">' + body + '</svg>';
}

/** The folder glyph for the tree's directories. */
const DOCK_FOLDER_ICON = window.MyAgentIcons.svg('folder', 'dock-files-icon');

/** The card a file that cannot be shown inline falls back to: open it in the system app. */
function dockRightSystemCard(rel, context) {
    const wrap = document.createElement('div');
    wrap.className = 'dock-doc-fallback';
    const note = document.createElement('div');
    note.className = 'dock-note';
    note.textContent = dockRightText('unsupported');
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'dock-link-button';
    open.textContent = dockRightText('openSystem');
    open.addEventListener('click', () => {
        void dockRightOpenSystemPath(rel, context);
    });
    wrap.appendChild(note);
    wrap.appendChild(open);
    return wrap;
}

/** Suffixes the column shows inline as text; everything else goes to the system app. */
const DOCK_RIGHT_TEXT_SUFFIXES = ['md', 'markdown', 'txt', 'log', 'csv', 'tsv', 'json', 'jsonl', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'conf', 'env', 'py', 'js', 'mjs', 'cjs', 'ts', 'tsx', 'jsx', 'html', 'htm', 'css', 'scss', 'less', 'sql', 'sh', 'bash', 'zsh', 'bat', 'cmd', 'ps1', 'psm1', 'c', 'cc', 'cpp', 'h', 'hpp', 'java', 'go', 'rs', 'rb', 'php', 'pl', 'lua', 'r', 'swift', 'kt', 'gradle', 'gitignore', 'editorconfig'];

/** Whether a workspace path should open as text in the details column. */
function dockRightIsTextPath(path) {
    const suffix = dockRightSuffix(path);
    if (!suffix) return false;
    if (DOCK_RIGHT_BINARY_SUFFIXES.indexOf(suffix) >= 0) return false;
    if (DOCK_RIGHT_IMAGE_SUFFIXES.indexOf(suffix) >= 0) return false;
    if (DOCK_RIGHT_AUDIO_SUFFIXES.indexOf(suffix) >= 0 || DOCK_RIGHT_VIDEO_SUFFIXES.indexOf(suffix) >= 0) return false;
    return DOCK_RIGHT_TEXT_SUFFIXES.indexOf(suffix) >= 0;
}

/**
 * The shared "open a file" policy for the app: text and previewable documents
 * (PDF / Word / PowerPoint / Excel) open in the details column, everything
 * else goes to the system app — the same rule the tree's click follows.
 * Session file links call this through `MyAgentDock`.
 */
function dockRightOpenPathSmart(pathValue) {
    const rel = String(pathValue || '');
    if (!rel) return;
    if (dockRightIsTextPath(rel) || dockRightCanPreviewPath(rel)) {
        dockRightOpenResource(DOCK_RIGHT_FILE_PREFIX + encodeURIComponent(rel));
        return;
    }
    void dockRightOpenSystemPath(rel);
}

function dockRightOpenSystemPath(rel, context) {
    return openWorkspaceLocalPath(rel, false, { context }).then(data => {
        if (!data || !data.ok) throw new Error((data && data.error) || '无法打开文件');
    }).catch(error => {
        if (typeof showOpenFileFeedback === 'function') showOpenFileFeedback('无法打开：' + error.message);
    });
}

/** The seed thunk for this column: an emptied pane is backfilled with its "start" page. */
function dockRightSeed() {
    return () => ({ kind: 'guide', contentId: dockPageAddress('guide'), title: dockRightText('guide') });
}

// ── mount ────────────────────────────────────────────────────────────────────

/** Build the column's DOM and views; idempotent. */
function dockRightEnsureMounted() {
    if (dockRightState.host) return;
    const app = document.querySelector('.app');
    const main = document.querySelector('.main');
    if (!app || !main) return;

    const host = document.createElement('aside');
    host.className = 'dock-rightbar is-collapsed';
    host.setAttribute('data-dock-rightbar', '1');
    host.setAttribute('aria-label', dockRightText('toggle'));
    host.setAttribute('aria-hidden', 'true');
    host.inert = true;
    host.style.setProperty('--dock-rightbar-width', dockRightState.width + 'px');

    const sash = document.createElement('div');
    sash.className = 'dock-rightbar-sash';
    sash.setAttribute('role', 'separator');
    sash.setAttribute('aria-orientation', 'vertical');
    sash.setAttribute('aria-label', '拖动调整详情栏宽度');
    sash.addEventListener('pointerdown', (event) => dockRightStartResize(event));
    sash.addEventListener('dblclick', () => {
        dockRightState.preferredWidth = DOCK_RIGHT_WIDTH_DEFAULT;
        dockRightState.width = dockRightClampWidth(DOCK_RIGHT_WIDTH_DEFAULT);
        dockRightApplyWidth();
        try { localStorage.setItem(DOCK_RIGHT_WIDTH_KEY, String(DOCK_RIGHT_WIDTH_DEFAULT)); } catch (error) { /* ignore */ }
    });
    host.appendChild(sash);

    if (app.lastElementChild === main) app.appendChild(host);
    else app.insertBefore(host, main.nextSibling);

    dockRightState.host = host;
    dockRightState.sash = sash;
    dockRightState.lastWidth = window.innerWidth;
    dockRightLoadWidth();

    const labels = dockRightSurfaceLabels();
    dockRightState.surface = new DockSurfaceView({
        root: host,
        labels: labels,
        renderTab: (tab) => dockRightRenderTabBody(tab),
        renderTabTitle: dockRightRenderTabTitle,
        // `+` opens a fresh "start" page in that pane, exactly like dsh: a
        // pane may hold one start page, so the control hides once it has one.
        canAddTab: (paneId) => {
            const surface = dockRightState.sessionId ? dockSurfaceOf(dockRightState.sessionId, DOCK_RIGHT_AREA) : null;
            return !!surface && dockPanePage(surface.layout, paneId, 'guide') === undefined;
        },
        canCloseTab: () => true,
        // Only plugin pages / the plugin catalogue can refresh themselves.
        canRefreshTab: dockRightCanRefreshTab,
        // Two panes is the column's ceiling: with two already open the split
        // control hides (below), so a dead button never lingers (feedback #8).
        canSplitSurface: () => {
            const surface = dockRightState.sessionId ? dockSurfaceOf(dockRightState.sessionId, DOCK_RIGHT_AREA) : null;
            return !!surface && dockPaneIds(surface.layout).length < 2;
        },
        // dsh's right column hides the split control while it cannot act
        // (`hideSplitWhenBlocked`), rather than leaving a dead button.
        hideSplitWhenBlocked: true,
        dropZones: 'horizontal',
        minPaneFraction: DOCK_PRODUCT_MIN_FRACTION,
        intents: dockRightIntents(),
        onRoom: () => {},
        onTabRemoved: (tabId) => dockRightDisposeTab(tabId),
        chrome: dockRightBuildChrome(),
    });
    dockRightState.surface.mount();
    dockRightState.floats = new DockFloatLayerView({
        root: host,
        labels: labels,
        intents: dockRightIntents(),
        renderTab: (tab) => dockRightRenderTabBody(tab),
        renderTabTitle: dockRightRenderTabTitle,
        canCloseTab: () => true,
        canRefreshTab: dockRightCanRefreshTab,
    });
    dockRightState.floats.mount();

    dockRightPageHost = new DockRetainedPages(host);

    const sidebar = document.getElementById('sidebar');
    if (sidebar && typeof ResizeObserver === 'function') {
        dockRightState.sidebarObserver = new ResizeObserver(() => {
            dockRightState.finishResize?.();
            dockRightEnsureWidthMode(dockRightState.sessionId);
            dockRightRender();
        });
        dockRightState.sidebarObserver.observe(sidebar);
    }

    dockRightEnsureButton();
    dockRightRegisterTabs();
    if (!dockRightState.viewportHooked) {
        dockRightState.viewportHooked = true;
        window.addEventListener('resize', () => {
            dockRightState.finishResize?.();
            const width = window.innerWidth;
            const narrowed = width < Number(dockRightState.lastWidth || width);
            dockRightState.lastWidth = width;
            if (!dockRightExpanded()) return;
            // A window that just got narrower keeps the column out of the way:
            // when the open column would squeeze the workspace below its floor
            // it collapses (a half-screen snap stays collapsed).
            if (width >= 768 && narrowed && dockRightState.sessionId && dockRightWouldCrushWorkspace()) {
                const surface = dockSurfaceOf(dockRightState.sessionId, DOCK_RIGHT_AREA);
                if (surface && surface.layout.mode !== 'fullscreen') {
                    dockActionToggleExpanded(dockRightState.sessionId, dockRightSeed(), DOCK_RIGHT_AREA);
                    dockRightRender();
                    return;
                }
            }
            // Restore a usable push width, preserving a user's explicit fullscreen.
            dockRightEnsureWidthMode(dockRightState.sessionId);
            dockRightRender();
        }, { passive: true });
    }
}

/** The column's surface-wide controls: fullscreen and collapse. */
function dockRightBuildChrome() {
    const wrap = document.createElement('div');
    wrap.className = 'dock-chrome-controls';
    const fullscreenButton = document.createElement('button');
    fullscreenButton.type = 'button';
    fullscreenButton.className = 'dock-icon-button';
    fullscreenButton.setAttribute('data-dock-rightbar-fullscreen', '1');
    fullscreenButton.innerHTML = DOCK_ICON_FULLSCREEN;
    fullscreenButton.addEventListener('click', () => {
        const sessionId = dockRightState.sessionId;
        if (!sessionId) return;
        const surface = dockSurfaceOf(sessionId, DOCK_RIGHT_AREA);
        if (!surface) return;
        // Fullscreen is a snap, not a slide: the column goes straight to the
        // viewport (and straight back). The push-mode open/close animation is
        // untouched.
        const host = dockRightState.host;
        dockRightState.finishResize?.();
        if (host) host.classList.add('is-instant');
        if (surface.layout.mode === 'fullscreen') dockRightState.manualFullscreen.delete(sessionId);
        else dockRightState.manualFullscreen.add(sessionId);
        dockRightEnsureWidthMode(sessionId);
        dockRightRender();
        if (host) {
            requestAnimationFrame(() => requestAnimationFrame(() => host.classList.remove('is-instant')));
        }
    });
    const collapseButton = document.createElement('button');
    collapseButton.type = 'button';
    collapseButton.className = 'dock-icon-button';
    collapseButton.setAttribute('data-dock-rightbar-collapse', '1');
    collapseButton.setAttribute('aria-label', dockRightText('close'));
    // The collapse glyph is the panel icon mirrored, exactly like dsh's.
    collapseButton.innerHTML = DOCK_EXPAND_ICON;
    collapseButton.addEventListener('click', () => dockRightToggle());
    wrap.appendChild(fullscreenButton);
    wrap.appendChild(collapseButton);
    return wrap;
}

/**
 * The header corner button that opens the column, the same control dsh puts in
 * `conversation.session.header.corner`: an icon-only 28px circle holding the
 * left sidebar's panel glyph mirrored (the divider on the right), shown only
 * while the column is collapsed — an open column costs the header nothing.
 * The glyph is the icon primitive's path, inlined because this page has no
 * icon library.
 */
const DOCK_EXPAND_ICON = '<svg class="dock-expand-icon" viewBox="0 0 16 16" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path fill-rule="evenodd" clip-rule="evenodd" fill="currentColor" d="M9.67272 0.522841C10.8339 0.522841 11.76 0.522714 12.4963 0.602493C13.2453 0.683657 13.8789 0.854248 14.4264 1.25197C14.7504 1.48739 15.0355 1.77247 15.2709 2.0965C15.6686 2.64394 15.8392 3.27758 15.9204 4.02655C16.0002 4.7629 16 5.68895 16 6.85014V9.14986C16 10.3111 16.0002 11.2371 15.9204 11.9735C15.8392 12.7224 15.6686 13.3561 15.2709 13.9035C15.0355 14.2275 14.7504 14.5126 14.4264 14.748C13.8789 15.1458 13.2453 15.3163 12.4963 15.3975C11.76 15.4773 10.8339 15.4772 9.67272 15.4772H6.3273C5.16611 15.4772 4.24006 15.4773 3.50371 15.3975C2.75474 15.3163 2.1211 15.1458 1.57366 14.748C1.24963 14.5126 0.964549 14.2275 0.729131 13.9035C0.331407 13.3561 0.160817 12.7224 0.0796529 11.9735C-0.000126137 11.2371 1.25338e-09 10.3111 1.25338e-09 9.14986V6.85014C1.25329e-09 5.68895 -0.000126137 4.7629 0.0796529 4.02655C0.160817 3.27758 0.331407 2.64394 0.729131 2.0965C0.964549 1.77247 1.24963 1.48739 1.57366 1.25197C2.1211 0.854248 2.75474 0.683657 3.50371 0.602493C4.24006 0.522714 5.16611 0.522841 6.3273 0.522841H9.67272ZM5.54303 1.88715V14.1118C5.78636 14.1128 6.04709 14.1169 6.3273 14.1169H9.67272C10.8639 14.1169 11.7032 14.1164 12.3493 14.0465C12.9824 13.9779 13.3497 13.8494 13.6268 13.6482C13.8354 13.4966 14.0195 13.3125 14.1711 13.1039C14.3723 12.8268 14.5007 12.4595 14.5693 11.8264C14.6393 11.1803 14.6398 10.341 14.6398 9.14986V6.85014C14.6398 5.65896 14.6393 4.81967 14.5693 4.1736C14.5007 3.54048 14.3723 3.17318 14.1711 2.89609C14.0195 2.68747 13.8354 2.50337 13.6268 2.35179C13.3497 2.1506 12.9824 2.02212 12.3493 1.95353C11.7032 1.88358 10.8639 1.88307 9.67272 1.88307H6.3273C6.04709 1.88307 5.78636 1.8862 5.54303 1.88715ZM4.1828 1.91166C3.99125 1.9216 3.8148 1.93577 3.65076 1.95353C3.01764 2.02212 2.65034 2.1506 2.37325 2.35179C2.16463 2.50337 1.98052 2.68747 1.82895 2.89609C1.62776 3.17318 1.49928 3.54048 1.43069 4.1736C1.36074 4.81967 1.36023 5.65896 1.36023 6.85014V9.14986C1.36023 10.341 1.36074 11.1803 1.43069 11.8264C1.49928 12.4595 1.62776 12.8268 1.82895 13.1039C1.98052 13.3125 2.16463 13.4966 2.37325 13.6482C2.65034 13.8494 3.01764 13.9779 3.65076 14.0465C3.81478 14.0642 3.99127 14.0774 4.1828 14.0873V1.91166Z"/></svg>';

function dockRightEnsureButton() {
    if (dockRightState.button && dockRightState.button.isConnected) return;
    const right = document.querySelector('.titlebar-right');
    if (!right) return;
    const button = document.createElement('button');
    button.type = 'button';
    button.id = 'dock-rightbar-toggle-btn';
    button.className = 'dock-expand-btn';
    button.setAttribute('aria-label', dockRightText('openAria'));
    button.setAttribute('title', dockRightText('open'));
    button.innerHTML = DOCK_EXPAND_ICON;
    button.addEventListener('click', () => dockRightToggle());
    // The header's own corner, past the utilities' edge (the seat's last slot).
    right.appendChild(button);
    dockRightState.button = button;
}

/** Restore the remembered column width. */
function dockRightLoadWidth() {
    let width = DOCK_RIGHT_WIDTH_DEFAULT;
    try {
        const saved = parseInt(localStorage.getItem(DOCK_RIGHT_WIDTH_KEY), 10);
        if (Number.isFinite(saved)) width = saved;
    } catch (error) { /* ignore */ }
    dockRightState.preferredWidth = Math.max(DOCK_RIGHT_WIDTH_MIN, Math.min(DOCK_RIGHT_WIDTH_MAX, width));
    dockRightState.width = dockRightClampWidth(dockRightState.preferredWidth);
    dockRightApplyWidth();
}

/** Would an expanded column leave the workspace below its usable floor? */
function dockRightWorkspaceWidth() {
    const app = document.querySelector('.app');
    const appWidth = app ? app.clientWidth : (window.innerWidth || 0);
    let reserved = 0;
    const sidebar = document.getElementById('sidebar');
    if (sidebar) {
        const rect = sidebar.getBoundingClientRect();
        if (rect.width > 0) reserved += rect.width;
    }
    const sash = document.getElementById('sash');
    if (sash) {
        const rect = sash.getBoundingClientRect();
        if (rect.width > 0) reserved += rect.width;
    }
    return Math.max(0, appWidth - reserved);
}

function dockRightWouldCrushWorkspace() {
    return dockRightWorkspaceWidth() - dockRightState.width < DOCK_RIGHT_WORKSPACE_FLOOR;
}

function dockRightCanPush() {
    return window.innerWidth >= 768
        && dockRightWorkspaceWidth() >= DOCK_RIGHT_WORKSPACE_FLOOR + DOCK_RIGHT_WIDTH_MIN;
}

/** Every open/restore path uses the same available-space and mode constraints. */
function dockRightEnsureWidthMode(sessionId) {
    dockRightState.width = dockRightClampWidth(dockRightState.preferredWidth);
    dockRightApplyWidth();
    if (!sessionId) return;
    const surface = dockSurfaceOf(sessionId, DOCK_RIGHT_AREA);
    if (!surface || !surface.layout.expanded) return;
    const mode = !dockRightCanPush() || dockRightState.manualFullscreen.has(sessionId) ? 'fullscreen' : 'push';
    if (surface.layout.mode !== mode) {
        dockActionSetMode(sessionId, mode, dockRightSeed(), DOCK_RIGHT_AREA);
    }
}

/** Clamp a width to the column's bounds and the viewport. */
function dockRightClampWidth(width) {
    const viewport = Math.max(0, window.innerWidth || DOCK_RIGHT_WIDTH_MAX);
    const max = Math.max(DOCK_RIGHT_WIDTH_MIN, Math.min(DOCK_RIGHT_WIDTH_MAX,
        Math.floor(viewport * 0.72), Math.floor(dockRightWorkspaceWidth() - DOCK_RIGHT_WORKSPACE_FLOOR)));
    return Math.max(DOCK_RIGHT_WIDTH_MIN, Math.min(max, Math.round(Number(width) || DOCK_RIGHT_WIDTH_DEFAULT)));
}

/** Write the width onto the element. */
function dockRightApplyWidth() {
    const host = dockRightState.host;
    const width = dockRightState.width + 'px';
    if (host && host.style.getPropertyValue('--dock-rightbar-width') !== width) {
        host.style.setProperty('--dock-rightbar-width', width);
    }
}

/** Drag the sash to resize the column. */
function dockRightStartResize(event) {
    if (event.button !== 0 || !dockRightExpanded() || !dockRightCanPush()
        || dockRightState.host.classList.contains('is-fullscreen')) return;
    event.preventDefault();
    dockRightState.finishResize?.();
    const sash = dockRightState.sash;
    const pointerId = event.pointerId;
    const startX = event.clientX;
    const startWidth = dockRightState.width;
    dockRightState.dragging = true;
    dockRightState.host.classList.add('is-resizing');
    document.body.classList.add('dock-right-resizing');
    let active = true;
    let stop = () => {};
    const onMove = (moved) => {
        if (moved.pointerType === 'mouse' && moved.buttons === 0) { finish(); return; }
        dockRightState.width = dockRightClampWidth(startWidth - (moved.clientX - startX));
        dockRightState.preferredWidth = dockRightState.width;
        dockRightApplyWidth();
    };
    const onLost = (lost) => { if (lost.pointerId === pointerId) finish(); };
    function finish() {
        if (!active) return;
        active = false;
        stop();
        sash.removeEventListener('lostpointercapture', onLost);
        window.removeEventListener('blur', finish);
        dockRightState.finishResize = null;
        dockRightState.dragging = false;
        dockRightState.host.classList.remove('is-resizing');
        document.body.classList.remove('dock-right-resizing');
        if (sash.hasPointerCapture?.(pointerId)) sash.releasePointerCapture(pointerId);
        try { localStorage.setItem(DOCK_RIGHT_WIDTH_KEY, String(dockRightState.preferredWidth)); } catch (error) { /* ignore */ }
        if (dockRightState.surface) dockRightState.surface.remeasure();
    }
    dockRightState.finishResize = finish;
    stop = dockFollowPointer(sash, pointerId, { move: onMove, up: finish, cancel: finish });
    sash.addEventListener('lostpointercapture', onLost);
    window.addEventListener('blur', finish);
}

// ── intents and rendering ────────────────────────────────────────────────────

/**
 * The refresh hook behind a tab, or null when the page has none.
 * Retained pages (plugin frames, browser pages, `show_user` file documents)
 * expose `reload`; inline document tabs and the plugin catalogue expose
 * `__dockRefresh`. Only tabs with a real hook offer 刷新 in the tab menu.
 */
function dockRightTabRefresh(tabId) {
    const surfaceId = dockRightState.sessionId;
    const surface = surfaceId ? dockSurfaceOf(surfaceId, DOCK_RIGHT_AREA) : null;
    const tab = surface && surface.layout && surface.layout.tabs ? surface.layout.tabs[tabId] : null;
    if (!tab) return null;
    const page = dockRightPageHost?.page(surfaceId, tabId);
    if (page && typeof page.reload === 'function') return () => page.reload();
    // Docked panes cache bodies by tab id; floating panes rebuild one body per panel.
    const pane = dockFindTabPane(surface.layout, tabId);
    const dockedBody = dockRightState.surface && dockRightState.surface.tabBodies
        ? dockRightState.surface.tabBodies[tabId] : null;
    const floatEntry = pane && pane.host === 'float'
        ? dockRightState.floats?.entries?.[pane.id]
        : Object.values(dockRightState.floats?.entries || {}).find(entry => entry.tabId === tabId);
    const floatBody = floatEntry && floatEntry.body ? floatEntry.body.firstElementChild : null;
    const bodies = pane && pane.host === 'float' ? [floatBody, dockedBody] : [dockedBody, floatBody];
    for (const body of bodies) {
        const hook = body && (body.__dockRefresh || body.__dockRefreshPlugins);
        if (typeof hook === 'function') return () => hook();
    }
    return null;
}

/** Whether the tab menu should offer 刷新 for this tab. */
function dockRightCanRefreshTab(tabId) {
    return !!dockRightTabRefresh(tabId);
}

/** Settled intent results for the column, routed into the `right` area's store. */
function dockRightIntents() {
    const redraw = () => dockRightRender();
    const session = () => dockRightState.sessionId;
    return {
        // Refresh never touches the layout: the page reloads in place.
        refreshTab: (tabId) => { dockRightTabRefresh(tabId)?.(); },
        focusTab: (tabId) => { if (dockActionFocusTab(session(), tabId, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        focusPane: (paneId) => { if (dockActionFocusPane(session(), paneId, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        splitPane: (paneId) => { if (dockActionSplitPane(session(), paneId, dockRightSeed(), null, DOCK_RIGHT_AREA)) redraw(); },
        // `+`: a fresh start page in that pane — the "new empty window".
        addTab: (paneId) => dockRightOpenPageKind('guide', undefined, paneId),
        closeTab: (tabId) => { if (dockActionCloseTab(session(), tabId, dockRightSeed(), DOCK_RIGHT_AREA)) { dockRightDisposeTab(tabId); redraw(); } },
        duplicateTab: (tabId) => { if (dockActionDuplicateTab(session(), tabId, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        floatTab: (tabId, rect) => { if (dockActionFloatTab(session(), tabId, rect, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        unfloatPane: (paneId) => { if (dockActionUnfloatPane(session(), paneId, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        moveFloat: (paneId, x, y) => { if (dockActionMoveFloat(session(), paneId, x, y, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        resizeFloat: (paneId, rect) => { if (dockActionResizeFloat(session(), paneId, rect, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        placeTab: (tabId, toPaneId, index) => { if (dockActionPlaceTab(session(), tabId, toPaneId, index, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        dropTab: (tabId, paneId, zone) => { if (dockActionDropTab(session(), tabId, paneId, zone, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
        resizeSplit: (splitId, sizes) => { if (dockActionResizeSplit(session(), splitId, sizes, dockRightSeed(), DOCK_RIGHT_AREA)) redraw(); },
    };
}

/** Whether the column is shown. */
function dockRightExpanded() {
    const surface = dockRightState.sessionId ? dockSurfaceOf(dockRightState.sessionId, DOCK_RIGHT_AREA) : null;
    return !!(surface && surface.layout.expanded);
}

/**
 * Open the column for the current session, or collapse it. Opening a collapsed
 * column that still holds tabs only re-expands it — the earlier code asked for
 * the files page and, seeing it already there, planned nothing at all, which
 * made the second click a no-op. Only an empty column is seeded with a page.
 */
function dockRightToggle() {
    // A subagent view toggles the parent session's column (see the key above).
    const sessionId = dockRightSurfaceKey(currentSessionId) || DOCK_APP_SURFACE_KEY;
    if (!sessionId) return;
    dockRightEnsureMounted();
    if (!dockRightState.host) return;
    dockActionOpen(sessionId, DOCK_RIGHT_AREA);
    const surface = dockSurfaceOf(sessionId, DOCK_RIGHT_AREA);
    dockRightState.sessionId = sessionId;
    if (surface.layout.expanded) {
        dockActionToggleExpanded(sessionId, dockRightSeed(), DOCK_RIGHT_AREA);
        dockRightRender();
        return;
    }
    const hasTabs = Object.keys(surface.layout.tabs).length > 0;
    if (hasTabs) {
        dockActionSetExpanded(sessionId, true, dockRightSeed(), DOCK_RIGHT_AREA);
    } else {
        dockActionOpenContent(sessionId, {
            kind: 'guide',
            contentId: dockPageAddress('guide'),
            title: dockRightText('guide'),
            revealIfOpened: false,
        }, dockRightSeed(), null, DOCK_RIGHT_AREA);
    }
    dockRightEnsureWidthMode(sessionId);
    dockRightRender();
}

/** Show or hide the column and sync everything the current snapshot implies. */
function dockRightRender() {
    const host = dockRightState.host;
    if (!host) return;
    const sessionId = dockRightState.sessionId;
    dockRightEnsureWidthMode(sessionId);
    const surface = sessionId ? dockSurfaceOf(sessionId, DOCK_RIGHT_AREA) : null;
    dockRightPageHost?.schedule();
    if (dockRightState.renderedSurfaceId !== sessionId) {
        // Tab ids are minted independently in each surface. Release the old
        // bodies before a new session reuses those ids and their state slots.
        dockRightState.finishResize?.();
        Object.keys(dockRightState.tabState).forEach(dockRightDisposeTab);
        dockRightState.renderedSurfaceId = sessionId;
        if (dockRightState.surface) dockRightState.surface.tabBodies = Object.create(null);
        if (dockRightState.floats) {
            Object.values(dockRightState.floats.entries).forEach(entry => entry.el.remove());
            dockRightState.floats.entries = Object.create(null);
        }
    }
    const expanded = !!(surface && surface.layout.expanded);
    const fullscreen = !!(expanded && surface.layout.mode === 'fullscreen');
    if (!expanded || fullscreen) dockRightState.finishResize?.();
    host.classList.toggle('is-fullscreen', fullscreen);
    host.setAttribute('aria-hidden', expanded ? 'false' : 'true');
    host.inert = !expanded;
    if (expanded) {
        // Let a newly mounted zero-width column paint once before revealing it;
        // otherwise the browser coalesces both states and skips the transition.
        if (host.classList.contains('is-collapsed') && dockRightState.revealFrame === null) {
            dockRightState.revealFrame = requestAnimationFrame(() => {
                dockRightState.revealFrame = null;
                if (dockRightExpanded()) host.classList.remove('is-collapsed');
            });
        }
    } else {
        if (dockRightState.revealFrame !== null) cancelAnimationFrame(dockRightState.revealFrame);
        dockRightState.revealFrame = null;
        host.classList.add('is-collapsed');
    }
    if (dockRightState.button) {
        // dsh's original behaviour (restored on request): the corner button is
        // the way in, shown only while the column is collapsed.
        dockRightState.button.hidden = expanded;
        dockRightState.button.setAttribute('aria-pressed', expanded ? 'true' : 'false');
        dockRightState.button.title = dockRightText('open');
    }
    if (!surface || !expanded) {
        if (dockRightState.surface && surface) dockRightState.surface.sync(surface.layout);
        return;
    }
    if (dockRightState.surface) {
        dockRightState.surface.intents = dockRightIntents();
        dockRightState.surface.sync(surface.layout);
    }
    if (dockRightState.floats) {
        dockRightState.floats.intents = dockRightIntents();
        dockRightState.floats.sync(surface.layout);
    }
    const fullscreenButton = host.querySelector('[data-dock-rightbar-fullscreen]');
    if (fullscreenButton) {
        fullscreenButton.hidden = fullscreen && !dockRightCanPush();
        fullscreenButton.setAttribute('aria-label', fullscreen ? dockRightText('exitFullscreen') : dockRightText('fullscreen'));
        fullscreenButton.innerHTML = fullscreen ? DOCK_ICON_EXIT_FULLSCREEN : DOCK_ICON_FULLSCREEN;
    }
}

/**
 * The surface key for a session: a subagent's addressed view belongs to its
 * parent session, so entering or leaving a child keeps the parent column's
 * state (open, on the same page) instead of collapsing it.
 */
function dockRightSurfaceKey(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return sid;
    try {
        if (typeof subagentAddressing !== 'undefined' && subagentAddressing
            && typeof subagentAddressing.current === 'function') {
            const info = subagentAddressing.current();
            if (info && String(info.childSessionId) === sid && info.parentSessionId) {
                return String(info.parentSessionId);
            }
        }
    } catch (error) { /* ignore */ }
    try {
        if (typeof subagentCatalogStore !== 'undefined' && subagentCatalogStore
            && typeof subagentCatalogStore.getAddress === 'function') {
            const address = subagentCatalogStore.getAddress(sid);
            if (address && address.parentSessionId) return String(address.parentSessionId);
        }
    } catch (error) { /* ignore */ }
    return sid;
}

/** The session-switch hook: show the entering session's own column surface. */
function dockRightHandleSessionSwitch(sessionId) {
    if (!dockRightState.host) return;
    // History loads may finish out of order. Only the active identity owns
    // this shared column, including the empty identity used by a new draft.
    const workSessionId = String(currentSessionId || '');
    if (String(sessionId || '') !== workSessionId) return;
    const workDir = typeof getActiveWorkDir === 'function' ? getActiveWorkDir() : '';
    const workspaceChanged = dockRightState.workSessionId !== workSessionId || dockRightState.workDir !== workDir;
    dockRightState.workSessionId = workSessionId;
    dockRightState.workDir = workDir;
    const sid = dockRightSurfaceKey(workSessionId) || DOCK_APP_SURFACE_KEY;
    if (dockRightState.sessionId !== sid) {
        dockRightState.sessionId = sid;
        dockRightRender();
    } else if (workspaceChanged) {
        // Reload only the entering/shared surface, never the departing tree
        // using the next session's workspace context.
        dockRightState.host.querySelectorAll('[data-dock-files]').forEach((page) => {
            if (page.__dockWorkspaceReload) page.__dockWorkspaceReload();
        });
    }
}

/**
 * Follow the committed session identity synchronously, before history loads
 * or list rendering. A draft has no active list row but still owns a surface.
 */
function dockRightWatchSessions() {
    if (dockRightState.sessionWatch) return;
    dockRightState.sessionWatch = () => dockRightHandleSessionSwitch(
        typeof currentSessionId === 'undefined' ? null : currentSessionId);
    document.addEventListener('myagent:session-change', dockRightState.sessionWatch);
    dockRightState.sessionWatch();
}

// ── tab bodies ───────────────────────────────────────────────────────────────

/** The body for one tab of this column. */
function dockRightRenderTabBody(tab) {
    const renderer = dockTabRegistry.bodyFor(tab.kind);
    if (typeof renderer === 'function') {
        if (dockTabRegistry.get(tab.kind)?.keepMounted) {
            return dockRightPageHost.seat(tab, () => {
                const element = renderer(tab);
                const page = { element, dispose: () => element.__dockDispose?.(),
                    setVisible: visible => element.__dockVisibility?.(visible) };
                if (typeof element.__dockRefresh === 'function') page.reload = () => element.__dockRefresh();
                return page;
            });
        }
        return renderer(tab);
    }
    const fallback = document.createElement('div');
    fallback.className = 'dock-unknown-tab';
    fallback.textContent = tab.title || tab.kind;
    return fallback;
}

/** Register the column's built-in page types. Called once at mount. */
function dockRightRegisterTabs() {
    if (dockRightState.registered) return;
    dockRightState.registered = true;
    const register = (definition) => {
        try {
            dockTabRegistry.register(definition);
        } catch (error) {
            console.warn('dock details tab registration skipped', definition && definition.id, error && error.message);
        }
    };
    register({
        id: 'myagent.details.guide',
        kind: 'guide',
        priority: 'builtin',
        title: () => dockRightText('guide'),
        body: dockRightGuideBody,
    });
    register({
        id: 'myagent.details.files',
        kind: 'files',
        priority: 'builtin',
        title: () => dockRightText('files'),
        body: dockRightFilesBody,
    });
    register({
        id: 'myagent.details.document',
        kind: 'document',
        priority: 'builtin',
        patterns: ['myagent-resource://file/**'],
        canOpen: () => true,
        title: (address) => dockRightBasename(decodeURIComponent(String(address).slice(DOCK_RIGHT_FILE_PREFIX.length)) || 'file'),
        body: dockRightDocumentBody,
    });
    register({
        id: 'myagent.details.changes',
        kind: 'changes',
        priority: 'builtin',
        title: () => dockRightText('changes'),
        body: dockRightChangesBody,
    });
    register({ id: 'myagent.details.plugin-page', kind: 'plugin-page', priority: 'builtin',
        patterns: ['myagent-plugin://page/**'], title: () => 'Plugin', body: dockPluginPageBody });
    register({ id: 'myagent.details.plugins', kind: 'plugins', priority: 'builtin',
        title: () => dockPageText('插件', 'Plugins'), body: dockPluginCatalogBody });
    register({ id: 'myagent.details.browser', kind: 'browser', priority: 'builtin',
        title: () => dockPageText('浏览器', 'Browser'), body: dockBrowserPageBody });
}

// ── files page ───────────────────────────────────────────────────────────────

/**
 * The "start" page: the column's home and the pane's fallback. Closing the
 * last tab never collapses the column — the settle step re-seeds this page —
 * and opening the column for the first time lands here, exactly like dsh's
 * guide page (feedback #3 and #7).
 */
function dockRightGuideBody(tab) {
    const el = document.createElement('div');
    el.className = 'dock-guide';
    el.setAttribute('data-dock-guide', tab.id);
    const glyph = document.createElement('div');
    glyph.className = 'dock-guide-glyph';
    glyph.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9.2" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M15.6 8.4l-2.2 5-5 2.2 2.2-5z" fill="currentColor"/></svg>';
    const entries = document.createElement('div');
    entries.className = 'dock-guide-entries';
    const cards = [
        { label: dockRightText('guideFiles'), desc: dockRightText('guideFilesDesc'), icon: DOCK_FOLDER_ICON, kind: 'files' },
        { label: dockRightText('guideChanges'), desc: dockRightText('guideChangesDesc'), icon: dockRightFileIcon('changes.md'), kind: 'changes' },
        { label: dockPageText('浏览器', 'Browser'), desc: dockPageText('打开网页或本地开发服务', 'Browse websites and local services'), icon: DOCK_BROWSER_ICON, kind: 'browser' },
        { label: dockPageText('插件', 'Plugins'), desc: dockPageText('查看插件提供的页面', 'Explore pages from your plugins'), icon: DOCK_PLUGIN_ICON, kind: 'plugins' },
    ];
    for (let i = 0; i < cards.length; i += 1) {
        const card = document.createElement('button');
        card.type = 'button';
        card.className = 'dock-guide-card';
        card.setAttribute('data-dock-guide-entry', cards[i].kind);
        const icon = document.createElement('span');
        icon.className = 'dock-guide-card-icon';
        icon.innerHTML = cards[i].icon;
        const text = document.createElement('span');
        text.className = 'dock-guide-card-text';
        const title = document.createElement('span');
        title.className = 'dock-guide-card-title';
        title.textContent = cards[i].label;
        const desc = document.createElement('span');
        desc.className = 'dock-guide-card-desc';
        desc.textContent = cards[i].desc;
        text.appendChild(title);
        text.appendChild(desc);
        card.appendChild(icon);
        card.appendChild(text);
        card.addEventListener('click', () => {
            if (cards[i].kind === 'browser') dockRightOpenBrowser('', { replaceTab: tab.id });
            else dockRightOpenPageKind(cards[i].kind, tab.id);
        });
        entries.appendChild(card);
    }
    el.appendChild(glyph);
    el.appendChild(entries);
    return el;
}

/** Match DSH's browser title glyph in both docked and floating panels. */
function dockRightRenderTabTitle(tab) {
    const text = dockRightPageHost ? dockRightPageHost.title(tab) : tab.title;
    const icon = tab.kind === 'browser' ? DOCK_BROWSER_ICON
        : ['plugins', 'plugin-page'].includes(tab.kind) ? DOCK_PLUGIN_ICON : '';
    if (!icon) return text;
    const title = document.createElement('span');
    title.className = 'dock-page-title';
    const glyph = document.createElement('span');
    glyph.className = 'dock-page-title-icon'; glyph.innerHTML = icon;
    const label = document.createElement('span');
    label.className = 'dock-page-title-label'; label.textContent = text;
    title.append(glyph, label);
    return title;
}

/** Open one of the column's pages (guide entries, `+`, the public API) in a pane. */
function dockRightOpenPageKind(kind, replaceTab, paneId, revealIfOpened) {
    dockRightEnsureMounted();
    const sessionId = dockRightSurfaceKey(dockRightState.sessionId || currentSessionId);
    if (!sessionId) return;
    const address = dockPageAddress(String(kind));
    const definition = dockTabRegistry.get(String(kind));
    dockActionOpenContent(sessionId, {
        kind: String(kind),
        contentId: address,
        title: definition ? dockTitleOf(definition, address) : String(kind),
        replaceTab: replaceTab,
        paneId: paneId,
        revealIfOpened: Boolean(revealIfOpened),
    }, dockRightSeed(), null, DOCK_RIGHT_AREA);
    dockRightState.sessionId = sessionId;
    dockRightEnsureWidthMode(sessionId);
    dockRightRender();
}

/** The workspace tree page. */
function dockRightFilesBody(tab) {
    let loadId = 0;
    let loadController = null;
    const el = document.createElement('div');
    el.className = 'dock-files';
    el.setAttribute('data-dock-files', tab.id);
    // dsh's files page keeps a path bar under the strip: the current root on
    // the left (its absolute path) and its refresh control at the right edge.
    const pathRow = document.createElement('div');
    pathRow.className = 'dock-files-pathrow';
    const pathLabel = document.createElement('span');
    pathLabel.className = 'dock-files-path';
    pathLabel.setAttribute('data-dock-files-path', '1');
    pathLabel.textContent = '';
    const refresh = document.createElement('button');
    refresh.type = 'button';
    refresh.className = 'dock-icon-button dock-files-refresh';
    refresh.setAttribute('data-dock-files-refresh', '1');
    refresh.setAttribute('aria-label', dockRightText('refresh'));
    refresh.title = dockRightText('refresh');
    refresh.innerHTML = DOCK_ICON_REFRESH;
    pathRow.appendChild(pathLabel);
    pathRow.appendChild(refresh);
    const tree = document.createElement('div');
    tree.className = 'dock-files-tree';
    const reload = () => {
        if (loadController) loadController.abort();
        loadController = new AbortController();
        const version = ++loadId;
        tree.replaceChildren();
        void dockRightLoadDir(tree, '', 0, { context: getWorkspaceRequestContext(),
            signal: loadController.signal,
            isCurrent: () => version === loadId, onRoot: (root) => { pathLabel.textContent = root; } });
    };
    refresh.addEventListener('click', reload);
    el.__dockWorkspaceReload = reload;
    el.appendChild(pathRow);
    el.appendChild(tree);
    const state = dockRightTrackScroll(tab.id, tree);
    if (state) state.dispose = () => { loadId++; loadController?.abort(); };
    el.__dockRestore = tree.__dockRestore;
    reload();
    return el;
}

/** Load one directory level into `container`, recursively expandable. */
async function dockRightLoadDir(container, dir, depth, options) {
    const loading = document.createElement('div');
    loading.className = 'dock-note';
    loading.textContent = dockRightText('loading');
    container.appendChild(loading);
    try {
        const result = await dockRightFetchJSON(
            workspaceApiUrl('/api/workspace-files', { dir: dir || '' }, options && options.context), 15000, options);
        const response = result.response;
        const data = result.data;
        if (options && options.isCurrent && !options.isCurrent()) return;
        if (!response.ok || !data || data.ok !== true || !Array.isArray(data.files)) {
            throw new Error((data && data.error) || ('HTTP ' + response.status));
        }
        loading.remove();
        if (options && typeof options.onRoot === 'function' && data.root) options.onRoot(String(data.root));
        const rows = data.files.slice().sort((left, right) => {
            const leftDir = left.kind === 'directory' ? 0 : 1;
            const rightDir = right.kind === 'directory' ? 0 : 1;
            if (leftDir !== rightDir) return leftDir - rightDir;
            return String(left.name).localeCompare(String(right.name), 'zh-Hans-CN');
        });
        if (rows.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'dock-note';
            empty.textContent = dockRightText('emptyDir');
            container.appendChild(empty);
            return;
        }
        for (let i = 0; i < rows.length; i += 1) container.appendChild(dockRightFileRow(rows[i], depth, options));
    } catch (error) {
        if (options && ((options.signal && options.signal.aborted) || (options.isCurrent && !options.isCurrent()))) return;
        loading.textContent = dockRightText('loadFailed') + ': ' + (error && error.message ? error.message : error);
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'dock-icon-button';
        retry.textContent = dockRightText('refresh');
        retry.addEventListener('click', () => {
            loading.remove();
            void dockRightLoadDir(container, dir, depth, options);
        });
        loading.appendChild(retry);
    }
}

/** One row of the tree: a directory that expands, or a file that opens. */
function dockRightFileRow(item, depth, options) {
    const wrap = document.createElement('div');
    wrap.className = 'dock-files-node';
    const isDir = item.kind === 'directory';
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'dock-files-row' + (isDir ? ' dock-files-row--dir' : '');
    row.style.paddingLeft = (8 + depth * 14) + 'px';
    row.setAttribute('data-rel', item.rel);
    row.title = item.path || item.rel;
    const marker = document.createElement('span');
    marker.className = 'dock-files-marker';
    if (isDir) {
        marker.classList.add('dock-files-marker--dir');
        marker.innerHTML = '<span class="dock-files-caret">▸</span>' + DOCK_FOLDER_ICON;
    }
    else {
        marker.classList.add('dock-files-marker--icon');
        marker.innerHTML = dockRightFileIcon(item.name);
    }
    const name = document.createElement('span');
    name.className = 'dock-files-name';
    name.textContent = item.name;
    row.appendChild(marker);
    row.appendChild(name);
    if (!isDir && Number.isFinite(Number(item.size))) {
        const size = document.createElement('span');
        size.className = 'dock-files-size';
        size.textContent = dockRightSize(item.size);
        row.appendChild(size);
    }
    wrap.appendChild(row);
    if (!isDir) {
        row.addEventListener('click', () => dockRightOpenResource(DOCK_RIGHT_FILE_PREFIX + encodeURIComponent(item.path || item.rel)));
        return wrap;
    }
    const children = document.createElement('div');
    children.className = 'dock-files-children is-collapsed';
    children.setAttribute('aria-hidden', 'true');
    children.inert = true;
    row.setAttribute('aria-expanded', 'false');
    let loaded = false;
    row.addEventListener('click', () => {
        const expanding = children.classList.contains('is-collapsed');
        children.classList.toggle('is-collapsed', !expanding);
        children.setAttribute('aria-hidden', expanding ? 'false' : 'true');
        children.inert = !expanding;
        row.setAttribute('aria-expanded', expanding ? 'true' : 'false');
        const caret = marker.querySelector('.dock-files-caret');
        if (caret) caret.textContent = expanding ? '▾' : '▸';
        if (expanding && !loaded) {
            loaded = true;
            void dockRightLoadDir(children, item.rel, depth + 1, options);
        }
    });
    wrap.appendChild(children);
    return wrap;
}

/** Find an already-opened tab for a resource claim, matching file tabs by canonical path as well. */
function dockRightFindExistingResourceTab(layout, claim, normalizedFilePath) {
    if (!layout || !claim) return undefined;
    const exact = dockFindContentTab(layout, claim.contentId, claim.kind);
    if (exact !== undefined) return exact;
    const targetKey = normalizedFilePath ? dockRightFileCompareKey(normalizedFilePath) : '';
    if (!targetKey) return undefined;
    const order = dockPaneIds(layout).concat(layout.floats || []);
    for (let i = 0; i < order.length; i += 1) {
        const pane = dockGetPane(layout, order[i]);
        for (let j = 0; j < pane.tabs.length; j += 1) {
            const tabId = pane.tabs[j];
            const tab = layout.tabs[tabId];
            if (!tab || tab.kind !== claim.kind) continue;
            const tabPath = dockRightFilePathFromAddress(tab.contentId);
            if (tabPath && dockRightFileCompareKey(tabPath) === targetKey) return tabId;
        }
    }
    return undefined;
}

/** Whether a tab already has a mounted/cached body that `dockRightRender` will reuse instead of rebuilding. */
function dockRightHasLiveTabBody(surfaceId, layout, tabId) {
    if (!tabId || !layout || !layout.tabs || !layout.tabs[tabId]) return false;
    if (dockRightPageHost?.page(surfaceId, tabId)) return true;
    if (dockRightState.renderedSurfaceId !== surfaceId) return false;
    const pane = dockFindTabPane(layout, tabId);
    if (pane && pane.host === 'float') {
        const entry = dockRightState.floats?.entries?.[pane.id];
        return !!(entry && entry.tabId === tabId && entry.body && entry.body.firstElementChild);
    }
    return !!(dockRightState.surface && dockRightState.surface.tabBodies && dockRightState.surface.tabBodies[tabId]);
}

/** Open a resource address in the column (expanding it), focusing and refreshing it if already open. */
function dockRightOpenResource(address) {
    dockRightEnsureMounted();
    const sessionId = dockRightSurfaceKey(dockRightState.sessionId || currentSessionId);
    if (!sessionId) return;
    const rawAddress = String(address || '');
    const isFileAddress = rawAddress.startsWith(DOCK_RIGHT_FILE_PREFIX);
    const normalizedFilePath = isFileAddress ? dockRightFilePathFromAddress(rawAddress) : '';
    const resolvedAddress = normalizedFilePath
        ? DOCK_RIGHT_FILE_PREFIX + encodeURIComponent(normalizedFilePath)
        : rawAddress;
    let claim;
    try {
        claim = dockTabRegistry.claim(resolvedAddress);
    } catch (error) {
        console.warn('dock details: no tab type claims', address, error && error.message);
        return;
    }
    const existingLayout = dockSurfaceExists(sessionId, DOCK_RIGHT_AREA)
        ? dockSurfaceOf(sessionId, DOCK_RIGHT_AREA).layout : null;
    const existingTabId = dockRightFindExistingResourceTab(existingLayout, claim, normalizedFilePath);
    const hadLiveBody = existingTabId ? dockRightHasLiveTabBody(sessionId, existingLayout, existingTabId) : false;
    const targetContentId = existingTabId && existingLayout.tabs[existingTabId]
        ? existingLayout.tabs[existingTabId].contentId
        : claim.contentId;
    let settledTabId;
    dockActionOpenContent(sessionId, {
        kind: claim.kind,
        contentId: targetContentId,
        title: claim.title,
    }, dockRightSeed(), (tabId) => { settledTabId = tabId; }, DOCK_RIGHT_AREA);
    dockRightState.sessionId = sessionId;
    dockRightEnsureWidthMode(sessionId);
    dockRightRender();
    if (existingTabId && settledTabId === existingTabId && hadLiveBody) {
        dockRightTabRefresh(settledTabId)?.();
    }
}

// ── document page ────────────────────────────────────────────────────────────

/** One file's content: image, media, text, PDF or an office preview. */
function dockRightDocumentBody(tab) {
    const el = document.createElement('div');
    el.className = 'dock-doc';
    el.setAttribute('data-dock-document', tab.id);
    // show_user supplies a canonical native path. Its viewer uses the file's
    // own directory, independently of the chat workspace (which may be gone).
    const localFile = tab.localFilePath ? String(tab.localFilePath).replace(/\\/g, '/') : '';
    const context = localFile ? { work_dir: localFile.replace(/[^/]*$/, '') } : getWorkspaceRequestContext();
    let decodedContentPath = String(tab.contentId || '').slice(DOCK_RIGHT_FILE_PREFIX.length);
    try { decodedContentPath = decodeURIComponent(decodedContentPath); } catch (error) { /* keep raw */ }
    const rel = localFile || workspaceAbsolutePath(decodedContentPath, context);
    el.setAttribute('data-dock-file-rel', rel);
    const suffix = dockRightSuffix(rel);
    const state = { abort: null, released: false, rel: rel, suffix: suffix, context };
    dockRightState.tabState[tab.id] = state;

    const head = document.createElement('div');
    head.className = 'dock-doc-head';
    const name = document.createElement('span');
    name.className = 'dock-doc-name';
    name.textContent = dockRightBasename(rel) || rel;
    name.title = rel;
    const refresh = document.createElement('button');
    refresh.type = 'button';
    refresh.className = 'dock-icon-button dock-doc-refresh';
    refresh.setAttribute('data-dock-doc-refresh', '1');
    refresh.setAttribute('aria-label', dockRightText('refresh'));
    refresh.title = dockRightText('refresh');
    refresh.innerHTML = DOCK_ICON_REFRESH;
    const reveal = document.createElement('button');
    reveal.type = 'button';
    reveal.className = 'dock-icon-button dock-doc-reveal';
    reveal.setAttribute('data-dock-doc-reveal', '1');
    reveal.setAttribute('aria-label', dockRightText('reveal'));
    reveal.title = dockRightText('reveal');
    reveal.innerHTML = DOCK_ICON_REVEAL;
    reveal.addEventListener('click', () => {
        void openWorkspaceLocalPath(rel, true, { context })
            .then((data) => {
                if (typeof showOpenFileFeedback === 'function') {
                    if (data && data.ok) showOpenFileFeedback('已打开文件目录');
                    else showOpenFileFeedback('无法打开文件目录：' + ((data && data.error) || '服务未就绪'));
                }
            })
            .catch(() => {
                if (typeof showOpenFileFeedback === 'function') showOpenFileFeedback('无法打开文件目录：无法连接服务');
            });
    });
    const openSystem = document.createElement('button');
    openSystem.type = 'button';
    openSystem.className = 'dock-link-button';
    openSystem.textContent = dockRightText('openSystem');
    openSystem.addEventListener('click', () => {
        void dockRightOpenSystemPath(rel, context);
    });
    // The refresh control keeps the head's far right corner on every page;
    // the system-open action sits beside the title instead (it ran between
    // the name and the corner and pushed the refresh icon into the middle).
    head.appendChild(name);
    head.appendChild(openSystem);
    head.appendChild(reveal);
    head.appendChild(refresh);
    const content = document.createElement('div');
    content.className = 'dock-doc-content';
    el.appendChild(head);
    el.appendChild(content);
    // Preview branches manage their own padding; every other branch keeps the
    // page's default gutter (a tab re-used after a slide deck would otherwise
    // keep the deck's edge-to-edge padding).
    content.style.padding = '';

    const bindRefresh = (handler) => {
        refresh.addEventListener('click', handler);
        el.__dockRefresh = handler;
    };

    if (DOCK_RIGHT_IMAGE_SUFFIXES.indexOf(suffix) >= 0) {
        const image = document.createElement('img');
        image.className = 'dock-doc-image';
        image.alt = name.textContent;
        image.src = workspaceApiUrl('/api/workspace-image', { rel: rel }, context);
        image.addEventListener('error', () => {
            content.replaceChildren(dockRightSystemCard(rel, context));
        });
        content.appendChild(image);
        bindRefresh(() => {
            if (image.parentNode !== content) content.replaceChildren(image);
            image.src = workspaceApiUrl('/api/workspace-image', { rel: rel, _: dockRightCacheBust() }, context);
        });
    } else if (DOCK_RIGHT_AUDIO_SUFFIXES.indexOf(suffix) >= 0 || DOCK_RIGHT_VIDEO_SUFFIXES.indexOf(suffix) >= 0) {
        const media = document.createElement(DOCK_RIGHT_VIDEO_SUFFIXES.indexOf(suffix) >= 0 ? 'video' : 'audio');
        media.className = 'dock-doc-media';
        media.controls = true;
        media.src = workspaceApiUrl('/api/workspace-media', { rel: rel }, context);
        content.appendChild(media);
        bindRefresh(() => {
            media.src = workspaceApiUrl('/api/workspace-media', { rel: rel, _: dockRightCacheBust() }, context);
            try { media.load(); } catch (error) { /* ignore */ }
        });
    } else if (dockRightPreviewKind(rel) === 'pdf') {
        // The browser's own viewer keeps PDF text, links and zoom; the asset
        // route serves the file inline, so no PDF engine ships with the app.
        el.__dockRefresh = dockRightRenderPdfPreview(content, state, refresh);
    } else if (dockRightPreviewKind(rel)) {
        // Word / PowerPoint / Excel: the backend parses the package into
        // escaped HTML and layout data, images arrive part by part.
        el.__dockRefresh = dockRightRenderOfficePreview(content, state, refresh);
    } else if (DOCK_RIGHT_BINARY_SUFFIXES.indexOf(suffix) >= 0) {
        // Feedback #5: a non-text file goes straight to the system-app card
        // instead of showing mojibake.
        content.appendChild(dockRightSystemCard(rel, context));
        refresh.disabled = true;
    } else if (DOCK_RIGHT_HTML_SUFFIXES.indexOf(suffix) >= 0) {
        // HTML renders as a page by default — sandboxed iframe, its own
        // origin, sibling assets resolved through /api/workspace-assets/ —
        // with a one-click switch to the source view.
        let mode = 'preview';
        const toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'dock-link-button dock-doc-source-toggle';
        toggle.setAttribute('data-dock-doc-source-toggle', '1');
        const assetUrl = workspaceAssetUrl(rel, context);
        const renderPreview = () => {
            mode = 'preview';
            if (state.abort) {
                try { state.abort.abort(); } catch (error) { /* ignore */ }
                state.abort = null;
            }
            content.style.padding = '0';
            const frame = document.createElement('iframe');
            frame.className = 'dock-doc-frame';
            frame.setAttribute('data-dock-doc-frame', '1');
            frame.setAttribute('sandbox', 'allow-scripts');
            frame.setAttribute('referrerpolicy', 'no-referrer');
            frame.title = name.textContent;
            frame.src = assetUrl + '?_=' + dockRightCacheBust();
            content.replaceChildren(frame);
            toggle.textContent = dockRightText('viewSource');
        };
        const renderSource = () => {
            mode = 'source';
            content.style.padding = '';
            void dockRightLoadText(content, state);
            toggle.textContent = dockRightText('viewPreview');
        };
        toggle.addEventListener('click', () => {
            if (mode === 'preview') renderSource();
            else renderPreview();
        });
        head.insertBefore(toggle, openSystem);
        bindRefresh(() => {
            if (mode === 'preview') renderPreview();
            else void dockRightLoadText(content, state);
        });
        renderPreview();
    } else if (DOCK_RIGHT_MD_SUFFIXES.indexOf(suffix) >= 0) {
        // Markdown renders through the app's own pipeline (`renderMarkdown`,
        // the same parser the chat uses), so documents look identical in the
        // column and the timeline; a toggle keeps the raw source one click away.
        const baseDir = String(rel).replace(/[^/\\]*$/, '');
        const assetBase = workspaceAssetUrl(baseDir, context);
        let mode = 'rendered';
        const toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'dock-link-button dock-doc-source-toggle';
        toggle.setAttribute('data-dock-doc-source-toggle', '1');
        const resolveRelative = (text) => String(text).replace(
            /(!?\[[^\]]*\]\()(?!(?:[a-z][a-z0-9+.-]*:|\/|#))([^)]+)(\))/gi,
            (whole, head, target, tail) => head + assetBase + target.split(/[\\/]/).map(encodeURIComponent).join('/') + tail,
        );
        const renderDoc = async () => {
            mode = 'rendered';
            if (state.abort) {
                try { state.abort.abort(); } catch (error) { /* ignore */ }
            }
            const controller = typeof AbortController === 'function' ? new AbortController() : null;
            state.abort = controller;
            content.style.padding = '';
            content.replaceChildren(dockRightNote(dockRightText('loading')));
            try {
                const scanned = await dockRightFetchJSON(workspaceApiUrl('/api/workspace-file-text', {
                    rel: rel,
                    max_bytes: String(DOCK_RIGHT_TEXT_MAX_BYTES),
                }, context), 15000, controller ? { signal: controller.signal } : undefined);
                const data = scanned.data;
                if (state.released || state.abort !== controller) return;
                if (!scanned.response.ok || !data || data.ok !== true) {
                    throw new Error((data && data.error) || ('HTTP ' + scanned.response.status));
                }
                const body = document.createElement('div');
                body.className = 'dock-doc-markdown';
                body.setAttribute('data-dock-doc-markdown', '1');
                const html = typeof renderMarkdown === 'function'
                    ? renderMarkdown(resolveRelative(String(data.text || '')))
                    : null;
                if (html === null) {
                    throw new Error(dockRightText('loadFailed'));
                }
                body.innerHTML = html;
                content.replaceChildren(body);
                if (data.truncated) content.appendChild(dockRightNote(dockRightText('truncated')));
                toggle.textContent = dockRightText('viewSource');
            } catch (error) {
                if (state.released || state.abort !== controller || (error && error.name === 'AbortError')) return;
                content.replaceChildren(dockRightNote(dockRightText('loadFailed') + ': ' + (error && error.message ? error.message : error)));
            }
        };
        const renderSource = () => {
            mode = 'source';
            content.style.padding = '';
            void dockRightLoadText(content, state);
            toggle.textContent = dockRightText('previewDoc');
        };
        toggle.addEventListener('click', () => {
            if (mode === 'rendered') renderSource();
            else void renderDoc();
        });
        head.insertBefore(toggle, openSystem);
        bindRefresh(() => {
            if (mode === 'rendered') void renderDoc();
            else void dockRightLoadText(content, state);
        });
        void renderDoc();
    } else {
        void dockRightLoadText(content, state);
        bindRefresh(() => { void dockRightLoadText(content, state); });
    }
    dockRightTrackScroll(tab.id, content);
    el.__dockRestore = content.__dockRestore;
    return el;
}

/** Read a text file into a `<pre>`. */
async function dockRightLoadText(content, state) {
    if (state.abort) {
        try { state.abort.abort(); } catch (error) { /* ignore */ }
    }
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    state.abort = controller;
    const loading = dockRightNote(dockRightText('loading'));
    content.replaceChildren(loading);
    try {
        const fetchOptions = { cache: 'no-store' };
        if (controller) fetchOptions.signal = controller.signal;
        const response = await fetch(workspaceApiUrl('/api/workspace-file-text', {
            rel: state.rel,
            max_bytes: String(DOCK_RIGHT_TEXT_MAX_BYTES),
        }, state.context), fetchOptions);
        const data = await response.json().catch(() => null);
        if (state.released || state.abort !== controller) return;
        if (!response.ok || !data || data.ok !== true) {
            if (response.status === 404 || response.status === 405 || response.status === 501) {
                content.replaceChildren(dockRightNote(dockRightText('textUnavailable')));
                return;
            }
            throw new Error((data && data.error) || ('HTTP ' + response.status));
        }
        const text = String(data.text || '');
        const replacements = (text.match(/\uFFFD/g) || []).length;
        if (replacements > 0 && replacements > text.length * 0.02) {
            // Undecodable bytes: this is not a text file after all; hand it to
            // the system app instead of displaying replacement glyphs.
            content.replaceChildren(dockRightSystemCard(state.rel, state.context));
            return;
        }
        const pre = document.createElement('pre');
        pre.className = 'dock-doc-text';
        pre.textContent = text;
        const nodes = [pre];
        if (data.truncated) nodes.push(dockRightNote(dockRightText('truncated')));
        content.replaceChildren.apply(content, nodes);
    } catch (error) {
        if (state.released || state.abort !== controller || (error && error.name === 'AbortError')) return;
        content.replaceChildren(dockRightNote(dockRightText('loadFailed') + ': ' + (error && error.message ? error.message : error)));
    }
}

/** A quiet note line. */
function dockRightNote(text) {
    const note = document.createElement('div');
    note.className = 'dock-note';
    note.textContent = text;
    return note;
}

// ── changes page ─────────────────────────────────────────────────────────────

/**
 * Official turn boundary: a non-follow-up `user` event starts a turn; `user_steer`
 * remains inside it. Every review row is assigned to the latest such boundary.
 */
function dockRightChangesBody(tab) {
    const el = document.createElement('div');
    el.className = 'dock-changes';
    el.setAttribute('data-dock-changes', tab.id);
    const sessionId = dockRightSurfaceKey(dockRightState.sessionId || currentSessionId);
    const state = {
        changeReview: true,
        sessionId: sessionId,
        rows: new Map(),
        turns: new Map(),
        turnTokens: new Map(),
        selectedTurnId: null,
        latestTurnId: null,
        scope: 'turn',
        focusRequest: dockRightChangeReviewFocus.get(String(sessionId || '')) || null,
        expandedChanges: new Set(),
        renderedChanges: new Map(),
        renderedTurns: new Map(),
        reviewRunning: dockRightReviewRunning(),
        released: false,
        listener: null,
        abort: new AbortController(),
        loaded: false,
        status: '',
        statusError: false,
    };
    dockRightState.tabState[tab.id] = state;

    const head = document.createElement('div');
    head.className = 'dock-changes-head';
    const title = document.createElement('span');
    title.className = 'dock-changes-title';
    title.textContent = dockRightText('changes');
    const refresh = document.createElement('button');
    refresh.type = 'button';
    refresh.className = 'dock-icon-button dock-changes-refresh';
    refresh.setAttribute('data-dock-changes-refresh', '1');
    refresh.setAttribute('aria-label', dockRightText('refresh'));
    refresh.title = dockRightText('refresh');
    refresh.innerHTML = DOCK_ICON_REFRESH;
    head.append(title, refresh);

    const controls = document.createElement('div');
    controls.className = 'dock-changes-scope';
    const turnSelect = document.createElement('select');
    turnSelect.className = 'dock-turn-select';
    turnSelect.setAttribute('aria-label', '选择轮次');
    turnSelect.setAttribute('data-dock-changes-scope', 'turn');
    const sessionScope = document.createElement('button');
    sessionScope.type = 'button';
    sessionScope.className = 'dock-scope-pill';
    sessionScope.setAttribute('data-dock-changes-scope', 'session');
    sessionScope.setAttribute('aria-label', dockRightText('scopeSession'));
    sessionScope.title = dockRightText('scopeSession');
    sessionScope.innerHTML = DOCK_ICON_OVERVIEW;
    controls.append(turnSelect, sessionScope);

    const status = document.createElement('div');
    status.className = 'dock-change-status';
    status.setAttribute('role', 'status');
    status.setAttribute('aria-live', 'polite');
    const list = document.createElement('div');
    list.className = 'dock-changes-list';
    el.append(head, controls, status, list);
    dockRightTrackScroll(tab.id, list);
    el.__dockRestore = list.__dockRestore;

    const turnRows = (turnId) => Array.from(state.rows.values()).filter((row) => (
        String(row._turnId || '') === String(turnId || '')
        && (row._reverted || row.effective !== false)
    )).sort((left, right) => String(left.path).localeCompare(String(right.path)));

    const addTurn = (id, preview, createdAt, token) => {
        const key = String(id === undefined || id === null ? '' : id);
        if (!key) return null;
        const old = state.turns.get(key) || {};
        const row = {
            id: key,
            preview: String(preview || old.preview || '').replace(/\s+/g, ' ').trim(),
            createdAt: createdAt || old.createdAt || '',
            token: String(token || old.token || ''),
        };
        state.turns.set(key, row);
        if (row.token) state.turnTokens.set(row.token, key);
        return row;
    };

    const accept = (raw, at, turnId, originSessionId) => {
        if (!raw || !raw.path) return;
        const token = String(raw._turnToken || raw.turn_id || '');
        let resolvedTurn = String(raw._turnId || turnId || '');
        if (token && state.turnTokens.has(token)) resolvedTurn = state.turnTokens.get(token);
        if (!resolvedTurn) resolvedTurn = String(state.selectedTurnId || '');
        if (resolvedTurn && !state.turns.has(resolvedTurn)) addTurn(resolvedTurn, '', '', token);
        const origin = String(raw._sessionId || originSessionId || state.sessionId || '');
        const key = String(raw.snapshot_id || (origin + '\0' + resolvedTurn + '\0' + String(raw.path).toLowerCase()));
        const previous = state.rows.get(key);
        if (previous && Number(previous.revision || 0) > Number(raw.revision || 0)) return;
        state.rows.set(key, Object.assign({}, previous || {}, raw, {
            at: at === undefined ? Number((previous || {}).at || 0) : at,
            _turnId: resolvedTurn,
            _turnToken: token,
            _sessionId: origin,
            _reverted: raw.reverted === true || raw.effective === false || raw._reverted === true,
        }));
    };
    state.acceptExternal = (payload) => {
        const rows = payload && Array.isArray(payload.rows) ? payload.rows : [];
        for (let i = 0; i < rows.length; i += 1) accept(rows[i], undefined, rows[i]._turnId, rows[i]._sessionId);
        render();
    };

    const resolveFocus = () => {
        const focus = state.focusRequest;
        if (!focus) return;
        let turnId = String(focus.turnId === undefined ? '' : focus.turnId);
        const token = String(focus.turnToken || '');
        if (token && state.turnTokens.has(token)) turnId = state.turnTokens.get(token);
        if (turnId && state.turns.has(turnId)) {
            state.scope = 'turn';
            state.selectedTurnId = turnId;
        }
    };

    const render = () => {
        if (state.released) return;
        state.reviewRunning = dockRightReviewRunning();
        const scrollTop = list.scrollTop;
        resolveFocus();
        const turns = Array.from(state.turns.values()).sort((left, right) => Number(left.id) - Number(right.id));
        if (!state.selectedTurnId && turns.length) state.selectedTurnId = turns[turns.length - 1].id;
        turnSelect.replaceChildren();
        for (let i = 0; i < turns.length; i += 1) {
            const option = document.createElement('option');
            option.value = turns[i].id;
            const preview = turns[i].preview || dockRightText('turnFallback');
            option.textContent = '第 ' + (i + 1) + ' 轮 · ' + (preview.length > 42 ? preview.slice(0, 42) + '…' : preview);
            option.selected = state.scope === 'turn' && turns[i].id === String(state.selectedTurnId || '');
            turnSelect.appendChild(option);
        }
        turnSelect.disabled = turns.length === 0;
        turnSelect.classList.toggle('is-active', state.scope === 'turn');
        sessionScope.classList.toggle('is-active', state.scope === 'session');
        status.textContent = state.status || '';
        status.classList.toggle('is-error', Boolean(state.statusError));
        list.setAttribute('data-dock-selected-turn', String(state.selectedTurnId || ''));
        list.setAttribute('data-dock-session', String(state.sessionId || ''));

        let visibleTurns = state.scope === 'session'
            ? turns.slice().reverse()
            : turns.filter((turn) => turn.id === String(state.selectedTurnId || ''));
        visibleTurns = visibleTurns.filter((turn) => turnRows(turn.id).length > 0);
        const groups = [];
        if (!visibleTurns.length) {
            groups.push(dockRightNote(state.scope === 'turn' ? dockRightText('emptyTurnChanges') : dockRightText('emptyChanges')));
        } else {
            for (let i = 0; i < visibleTurns.length; i += 1) {
                const turnIndex = turns.findIndex((turn) => turn.id === visibleTurns[i].id);
                groups.push(dockRightChangeGroup(visibleTurns[i], turnIndex, turnRows(visibleTurns[i].id), state, render));
            }
        }
        dockRightSyncChangeChildren(list, groups);

        list.scrollTop = scrollTop;
        const focus = state.focusRequest;
        if (!focus) return;
        const selector = focus.snapshotId
            ? '[data-dock-snapshot-id="' + CSS.escape(String(focus.snapshotId)) + '"]'
            : focus.path ? '[data-dock-change-path="' + CSS.escape(String(focus.path)) + '"]' : '';
        const target = selector ? list.querySelector(selector) : null;
        if (target) {
            const body = target.querySelector('.dock-change-body');
            const toggle = target.querySelector('.dock-change-toggle');
            if (typeof target.__dockSetExpanded === 'function') target.__dockSetExpanded(true);
            else {
                if (body) { body.classList.add('is-open'); body.setAttribute('aria-hidden', 'false'); }
                if (toggle) { toggle.classList.add('is-open'); toggle.setAttribute('aria-expanded', 'true'); }
            }
            if (toggle) toggle.focus({ preventScroll: true });
            requestAnimationFrame(() => {
                if (state.released || !target.isConnected) return;
                // Scroll only this list: scrolling ancestors while the column
                // slides in pulls the entire app sideways and changes its reveal.
                const targetRect = target.getBoundingClientRect();
                const listRect = list.getBoundingClientRect();
                list.scrollTop += targetRect.top - listRect.top
                    - (list.clientHeight - targetRect.height) / 2;
            });
            state.focusRequest = null;
            dockRightChangeReviewFocus.delete(String(state.sessionId || ''));
        } else if (!focus.snapshotId && !focus.path && state.selectedTurnId) {
            state.focusRequest = null;
            dockRightChangeReviewFocus.delete(String(state.sessionId || ''));
        }
    };
    state.render = render;

    const mergeCachedRows = () => {
        const cached = dockRightChangeReviewRows.get(String(state.sessionId || ''));
        if (!cached) return;
        cached.forEach((row) => accept(row, undefined, row._turnId, row._sessionId));
    };

    const load = async () => {
        if (state.released) return;
        try {
            const pages = [];
            let before = null;
            for (let page = 0; page < DOCK_RIGHT_CHANGE_PAGE_MAX; page += 1) {
                const params = new URLSearchParams({
                    limit: String(DOCK_RIGHT_CHANGE_PAGE_LIMIT), turns: '50', event_budget: '5000', include_aux: 'false',
                });
                if (before !== null) params.set('before_index', String(before));
                const scanned = await dockRightFetchJSON('/sessions/' + encodeURIComponent(state.sessionId)
                    + '/history_snapshot?' + params.toString(), 20000, { signal: state.abort.signal });
                const response = scanned.response;
                const data = scanned.data;
                if (state.released) return;
                if (!response.ok || !data || data.ok !== true) throw new Error((data && data.error) || ('HTTP ' + response.status));
                const pageData = data.messages && typeof data.messages === 'object' ? data.messages : {};
                pages.push({ start: Number(pageData.range_start) || 0, events: Array.isArray(pageData.events) ? pageData.events : [] });
                const indexedTurns = Array.isArray(data.user_turns) ? data.user_turns : [];
                for (let i = 0; i < indexedTurns.length; i += 1) {
                    addTurn(indexedTurns[i].event_index, indexedTurns[i].preview, indexedTurns[i].created_at, indexedTurns[i].turn_id);
                }
                const start = Number(pageData.range_start);
                if (!pageData.has_older || !Number.isFinite(start) || start <= 0) break;
                before = start;
            }
            pages.sort((left, right) => left.start - right.start);
            let currentTurnId = '';
            const reviewStates = new Map();
            for (let p = 0; p < pages.length; p += 1) {
                const events = pages[p].events;
                for (let i = 0; i < events.length; i += 1) {
                    const event = events[i] || {};
                    const at = pages[p].start + i;
                    // `user_steer` deliberately does not enter this branch.
                    if (event.type === 'user') {
                        currentTurnId = String(at);
                        addTurn(currentTurnId, event.content, event.created_at, event.turn_id);
                    }
                    if (event.type === 'file_changes_reverted') {
                        (event.snapshot_ids || []).forEach((id) => reviewStates.set(String(id), true));
                    } else if (event.type === 'file_changes_restored') {
                        (event.snapshot_ids || []).forEach((id) => reviewStates.set(String(id), false));
                    }
                    const ui = event.ui;
                    const changes = ui && Array.isArray(ui.changes) ? ui.changes : [];
                    for (let j = 0; j < changes.length; j += 1) accept(changes[j], at, currentTurnId, state.sessionId);
                }
            }
            mergeCachedRows();
            state.rows.forEach((row) => {
                const snapshotId = String(row.snapshot_id || '');
                if (!reviewStates.has(snapshotId)) return;
                const isReverted = reviewStates.get(snapshotId) === true;
                row._reverted = isReverted;
                row.reverted = isReverted;
                row.effective = !isReverted;
            });
            const sortedTurns = Array.from(state.turns.values()).sort((left, right) => Number(left.id) - Number(right.id));
            if (sortedTurns.length) state.latestTurnId = sortedTurns[sortedTurns.length - 1].id;
            if (!state.selectedTurnId && sortedTurns.length) state.selectedTurnId = sortedTurns[sortedTurns.length - 1].id;
            state.loadTries = 0;
            state.loaded = true;
            render();
        } catch (error) {
            if (state.released) return;
            state.loadTries = (state.loadTries || 0) + 1;
            if (state.loadTries <= 2) { setTimeout(() => { void load(); }, 400); return; }
            console.warn('[dock details] changes load failed', error);
            list.replaceChildren(dockRightNote(dockRightText('loadFailed') + ': ' + (error && error.message ? error.message : error)));
        }
    };

    turnSelect.addEventListener('change', () => {
        state.scope = 'turn';
        state.selectedTurnId = turnSelect.value;
        render();
    });
    sessionScope.addEventListener('click', () => { state.scope = 'session'; render(); });
    refresh.addEventListener('click', () => {
        state.rows.clear(); state.turns.clear(); state.turnTokens.clear(); state.latestTurnId = null;
        state.loadTries = 0; state.loaded = false; state.status = '';
        void load();
    });
    state.listener = (event) => {
        const detail = event && event.detail ? event.detail : {};
        const ownerSessionId = String(detail.rootSessionId || detail.sessionId || '');
        if (ownerSessionId && ownerSessionId !== String(state.sessionId)) return;
        const incoming = detail.event || {};
        if (incoming.type === 'user') {
            const id = String(Number.isFinite(Number(detail.eventIndex)) ? Number(detail.eventIndex) : Date.now());
            addTurn(id, incoming.content, incoming.created_at, incoming.turn_id);
            state.latestTurnId = id;
            if (!state.selectedTurnId) state.selectedTurnId = id;
            render();
            return;
        }
        if (incoming.type === 'run_started' || incoming.type === 'run_finished'
            || incoming.type === 'run_failed' || incoming.type === 'run_cancelled') {
            requestAnimationFrame(render);
            return;
        }
        if (incoming.type === 'file_changes_reverted' || incoming.type === 'file_changes_restored') {
            dockRightMarkChangeRows(incoming.snapshot_ids || [], incoming.type === 'file_changes_reverted', state);
            render();
            return;
        }
        const changes = incoming.ui && Array.isArray(incoming.ui.changes) ? incoming.ui.changes : [];
        for (let i = 0; i < changes.length; i += 1) accept(changes[i], undefined, state.latestTurnId, detail.sessionId);
        if (changes.length) render();
    };
    document.addEventListener('myagent:ui-event', state.listener);
    // SSE terminal handling seals the process without always going through
    // renderEvent. Keep action locks in sync with that boundary as well.
    const reviewStream = document.getElementById('chat-stream');
    let reviewStateFrame = null;
    const reviewStateObserver = reviewStream && typeof MutationObserver === 'function'
        ? new MutationObserver((mutations) => {
            if (state.released || reviewStateFrame !== null) return;
            const changed = mutations.some((mutation) => {
                if (mutation.type === 'attributes') return mutation.target.matches('.process-aggregate');
                if (mutation.target !== reviewStream) return false;
                return [...mutation.addedNodes, ...mutation.removedNodes].some((node) => (
                    node.nodeType === 1 && (node.matches('.process-aggregate') || node.querySelector('.process-aggregate'))
                ));
            });
            if (!changed) return;
            reviewStateFrame = requestAnimationFrame(() => {
                reviewStateFrame = null;
                if (!state.released && dockRightReviewRunning() !== state.reviewRunning) render();
            });
        }) : null;
    if (reviewStateObserver) reviewStateObserver.observe(reviewStream, {
        attributes: true, attributeFilter: ['class'], childList: true, subtree: true,
    });
    state.dispose = () => {
        if (reviewStateObserver) reviewStateObserver.disconnect();
        if (reviewStateFrame !== null) cancelAnimationFrame(reviewStateFrame);
    };
    mergeCachedRows();
    render();
    void load();
    setTimeout(() => { if (!state.released && !state.loaded) void load(); }, 2000);
    return el;
}

function dockRightReviewRunning() {
    const stream = document.getElementById('chat-stream');
    return Boolean(stream && stream.querySelector('.process-aggregate.is-running'));
}

function dockRightReviewSummary(rows) {
    let added = 0; let removed = 0; let omitted = 0;
    rows.filter((row) => !row._reverted).forEach((row) => {
        if (Number.isFinite(Number(row.added)) && Number.isFinite(Number(row.removed))) {
            added += Number(row.added); removed += Number(row.removed);
        } else if (row.diff_omitted_reason !== 'directory') omitted += 1;
    });
    return rows.length + ' 个文件 · +' + added + ' −' + removed + (omitted ? ' · ' + omitted + ' 个未统计' : '');
}

function dockRightOmittedReason(row) {
    const reason = String(row.diff_omitted_reason || '');
    const labels = {
        directory: '目录结构改动，无逐行差分', binary: '二进制文件，无逐行差分',
        too_many_lines: '文件超过 20,000 行，已省略逐行差分',
        too_complex: '改动过于复杂，已省略逐行差分；仍可撤销',
        snapshot_missing: '未保存基线内容，无法预览或撤销',
        too_large_bytes: '文件超过 1 MiB，已省略逐行差分',
    };
    const before = row.before || {}; const after = row.after || {};
    return (labels[reason] || dockRightText('diff')) + ' · '
        + dockRightSize(before.bytes || 0) + ' / ' + (before.lines || 0) + ' 行 → '
        + dockRightSize(after.bytes || 0) + ' / ' + (after.lines || 0) + ' 行';
}

/** Keep unchanged review nodes attached, including their nested scroll/selection. */
function dockRightSyncChangeChildren(parent, children) {
    let cursor = parent.firstChild;
    for (const child of children) {
        if (child === cursor) cursor = cursor.nextSibling;
        else parent.insertBefore(child, cursor);
    }
    while (cursor) {
        const next = cursor.nextSibling;
        parent.removeChild(cursor);
        cursor = next;
    }
}

function dockRightChangeGroup(turn, turnIndex, rows, state, rerender) {
    const cached = state.renderedTurns.get(turn.id);
    if (cached) {
        cached.update(turn, turnIndex, rows);
        return cached.section;
    }
    const section = document.createElement('section');
    section.className = 'dock-change-turn';
    section.setAttribute('data-dock-turn-id', turn.id);
    const head = document.createElement('div');
    head.className = 'dock-change-turn-head';
    const copy = document.createElement('div');
    copy.className = 'dock-change-turn-copy';
    const name = document.createElement('strong');
    const preview = document.createElement('span');
    const summary = document.createElement('span');
    summary.className = 'dock-change-turn-summary';
    copy.append(name, preview, summary);
    const actions = document.createElement('div');
    actions.className = 'dock-change-turn-actions';
    let active = []; let reverted = [];
    const undoAll = document.createElement('button');
    undoAll.type = 'button'; undoAll.className = 'dock-link-button'; undoAll.textContent = dockRightText('undoAll');
    const restoreAll = document.createElement('button');
    restoreAll.type = 'button'; restoreAll.className = 'dock-link-button'; restoreAll.textContent = dockRightText('restoreAll');
    undoAll.addEventListener('click', () => { void dockRightBulkChangeAction(active, 'undo', state, rerender); });
    restoreAll.addEventListener('click', () => { void dockRightBulkChangeAction(reverted, 'restore', state, rerender); });
    actions.append(undoAll, restoreAll);
    head.append(copy, actions);
    const update = (nextTurn, nextIndex, nextRows) => {
        name.textContent = '第 ' + (nextIndex + 1) + ' 轮';
        preview.textContent = nextTurn.preview || dockRightText('turnFallback');
        preview.title = nextTurn.preview || '';
        summary.textContent = dockRightReviewSummary(nextRows);
        active = nextRows.filter((row) => !row._reverted && row.undoable !== false && row.diff_omitted_reason !== 'snapshot_missing');
        reverted = nextRows.filter((row) => row._reverted && row.undoable !== false && row.diff_omitted_reason !== 'snapshot_missing');
        const running = state.reviewRunning;
        undoAll.hidden = active.length === 0; undoAll.disabled = running;
        restoreAll.hidden = reverted.length === 0; restoreAll.disabled = running;
        undoAll.title = restoreAll.title = running ? dockRightText('taskRunningReview') : '';
        dockRightSyncChangeChildren(section, [head, ...nextRows.map((row) => dockRightChangeRow(row, state, rerender))]);
    };
    state.renderedTurns.set(turn.id, { section, update });
    update(turn, turnIndex, rows);
    return section;
}

/** One complete change row: path, counts/omission, diff, reverted state and action. */
function dockRightChangeRow(row, state, rerender) {
    const expandKey = String(row.snapshot_id || row.path || '');
    const cacheKey = String(row._sessionId || '') + '\0' + expandKey;
    const cached = state && state.renderedChanges && state.renderedChanges.get(cacheKey);
    if (cached) { cached.update(row); return cached.item; }
    const item = document.createElement('article');
    item.className = 'dock-change' + (row._reverted ? ' is-reverted' : '');
    item.setAttribute('data-dock-snapshot-id', String(row.snapshot_id || ''));
    item.setAttribute('data-dock-change-path', String(row.path || ''));
    item.__myagentContextDiff = String(row.diff || '');
    const head = document.createElement('div'); head.className = 'dock-change-head';
    const toggle = document.createElement('button');
    toggle.type = 'button'; toggle.className = 'dock-change-toggle'; toggle.textContent = '›';
    toggle.setAttribute('aria-expanded', 'false');
    const name = document.createElement('span');
    name.className = 'dock-change-name'; name.title = row.path;
    // The outer RTL box clips the beginning; isolate the path's normal order.
    const pathText = document.createElement('bdi'); pathText.dir = 'ltr'; pathText.textContent = String(row.path || '');
    name.appendChild(pathText);
    const stats = document.createElement('span'); stats.className = 'dock-change-stats';
    let statsSignature = '';
    const action = document.createElement('button');
    action.type = 'button'; action.className = 'dock-link-button dock-change-action';
    action.textContent = row._reverted ? dockRightText('restore') : dockRightText('undo');
    action.addEventListener('click', (event) => {
        event.stopPropagation();
        void dockRightRunChangeAction([row], row._reverted ? 'restore' : 'undo', state, rerender);
    });
    head.append(toggle, name, stats, action);
    const body = document.createElement('div'); body.className = 'dock-change-body'; body.setAttribute('aria-hidden', 'true');
    let diffText = row.diff ? String(row.diff) : '';
    let diffLines = null;
    let diffPre = null; let nextDiffLine = 0; let diffFrame = null;
    const ensureBody = () => {
        if (diffText) {
            if (!diffLines) diffLines = diffText.split('\n');
            if (!diffPre) {
                diffPre = document.createElement('pre'); diffPre.className = 'dock-change-diff';
                body.replaceChildren(diffPre);
            }
        } else {
            if (!body.firstChild || diffPre) body.replaceChildren(dockRightNote(dockRightOmittedReason(row)));
            else body.firstChild.textContent = dockRightOmittedReason(row);
            diffPre = null;
        }
    };
    const renderDiffChunk = () => {
        diffFrame = null;
        if (!diffPre || !body.classList.contains('is-open') || !body.isConnected) return;
        const fragment = document.createDocumentFragment();
        const end = Math.min(diffLines.length, nextDiffLine + 240);
        for (; nextDiffLine < end; nextDiffLine += 1) {
            const text = diffLines[nextDiffLine];
            const line = diffPre.children[nextDiffLine] || document.createElement('span');
            const file = text.startsWith('+++') || text.startsWith('---');
            const prefix = text.charAt(0);
            const className = 'dock-diff-line' + (file ? ' is-file' : prefix === '+' ? ' is-added' : prefix === '-' ? ' is-removed' : prefix === '@' ? ' is-hunk' : '');
            if (line.className !== className) line.className = className;
            if (line.textContent !== text + '\n') line.textContent = text + '\n';
            if (!line.parentNode) fragment.appendChild(line);
        }
        diffPre.appendChild(fragment);
        if (nextDiffLine >= diffLines.length) {
            for (let i = 0; i < 240 && diffPre.children.length > diffLines.length; i += 1) diffPre.lastChild.remove();
        }
        scheduleDiffRender();
    };
    const scheduleDiffRender = () => {
        if (diffLines && diffPre && diffFrame === null
            && (nextDiffLine < diffLines.length || diffPre.children.length > diffLines.length)) {
            diffFrame = requestAnimationFrame(renderDiffChunk);
        }
    };
    const setExpanded = (opening) => {
        if (state && state.expandedChanges) {
            if (opening) state.expandedChanges.add(expandKey);
            else state.expandedChanges.delete(expandKey);
        }
        ensureBody();
        body.classList.toggle('is-open', opening);
        body.setAttribute('aria-hidden', opening ? 'false' : 'true');
        toggle.classList.toggle('is-open', opening);
        toggle.setAttribute('aria-expanded', opening ? 'true' : 'false');
        // Restored rows are still detached here; render once the list is mounted.
        if (opening) scheduleDiffRender();
        if (!opening && diffFrame !== null) { cancelAnimationFrame(diffFrame); diffFrame = null; }
    };
    const toggleBody = () => setExpanded(!body.classList.contains('is-open'));
    toggle.addEventListener('click', (event) => { event.stopPropagation(); toggleBody(); });
    head.addEventListener('click', (event) => { if (event.target !== action) toggleBody(); });
    item.append(head, body);
    item.__dockSetExpanded = setExpanded;
    const update = (nextRow) => {
        row = nextRow; // Actions must use the current revision/reverted state.
        const running = state && typeof state.reviewRunning === 'boolean' ? state.reviewRunning : dockRightReviewRunning();
        item.classList.toggle('is-reverted', Boolean(row._reverted));
        item.setAttribute('data-dock-change-path', String(row.path || ''));
        if (pathText.textContent !== String(row.path || '')) pathText.textContent = String(row.path || '');
        name.title = row.path;
        action.textContent = row._reverted ? dockRightText('restore') : dockRightText('undo');
        action.disabled = running || row.undoable === false || row.diff_omitted_reason === 'snapshot_missing';
        action.title = running ? dockRightText('taskRunningReview') : '';
        const before = row.before || {}; const after = row.after || {};
        const nextStats = JSON.stringify([row.added, row.removed, Boolean(row._reverted), row.diff_omitted_reason,
            before.bytes, before.lines, after.bytes, after.lines]);
        if (nextStats !== statsSignature) {
            statsSignature = nextStats;
            stats.replaceChildren();
            stats.title = '';
            if (Number.isFinite(Number(row.added)) && Number.isFinite(Number(row.removed))) {
                const added = document.createElement('span'); added.className = 'dock-change-added'; added.textContent = '+' + Number(row.added);
                const removed = document.createElement('span'); removed.className = 'dock-change-removed'; removed.textContent = '−' + Number(row.removed);
                stats.append(added, removed);
            } else { stats.textContent = dockRightText('noLineStats'); stats.title = dockRightOmittedReason(row); }
            if (row._reverted) {
                const tag = document.createElement('span'); tag.className = 'dock-change-reverted'; tag.textContent = dockRightText('undone');
                stats.appendChild(tag);
            }
        }
        const nextText = row.diff ? String(row.diff) : '';
        if (nextText !== diffText) {
            diffText = nextText; diffLines = null; nextDiffLine = 0;
            item.__myagentContextDiff = nextText;
        }
        if (body.classList.contains('is-open')) {
            ensureBody();
            scheduleDiffRender();
        }
    };
    update(row);
    if (state && state.expandedChanges && state.expandedChanges.has(expandKey)) setExpanded(true);
    if (state && state.renderedChanges) state.renderedChanges.set(cacheKey, { item, update });
    return item;
}

function dockRightOperationId(action) {
    return globalThis.crypto && typeof globalThis.crypto.randomUUID === 'function'
        ? globalThis.crypto.randomUUID() : action + '-' + Date.now() + '-' + Math.random();
}

function dockRightMarkChangeRows(snapshotIds, reverted, onlyState) {
    const ids = new Set((snapshotIds || []).map(String));
    const states = onlyState ? [onlyState] : Object.values(dockRightState.tabState).filter((state) => state && state.changeReview);
    states.forEach((state) => state.rows.forEach((row) => {
        if (ids.has(String(row.snapshot_id || ''))) {
            row._reverted = reverted; row.reverted = reverted; row.effective = !reverted;
        }
    }));
    states.forEach((state) => {
        if (state !== onlyState && typeof state.render === 'function') state.render();
    });
    dockRightChangeReviewRows.forEach((rows) => rows.forEach((row) => {
        if (ids.has(String(row.snapshot_id || ''))) {
            row._reverted = reverted; row.reverted = reverted; row.effective = !reverted;
        }
    }));
}

async function dockRightRunChangeAction(rows, action, state, rerender) {
    if (!rows.length || dockRightReviewRunning()) return;
    state.status = action === 'undo' ? dockRightText('undoing') : dockRightText('restoring');
    state.statusError = false; rerender();
    const groups = new Map();
    rows.forEach((row) => {
        const sid = String(row._sessionId || state.sessionId || '');
        if (!groups.has(sid)) groups.set(sid, []);
        groups.get(sid).push(row);
    });
    const changed = [];
    try {
        for (const [sid, group] of groups.entries()) {
            const response = await fetch('/sessions/' + encodeURIComponent(sid) + '/change-reviews/' + action, {
                method: 'POST', credentials: 'same-origin', cache: 'no-store',
                headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    snapshot_ids: group.map((row) => row.snapshot_id), operation_id: dockRightOperationId(action),
                }),
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok || data.ok !== true) {
                const paths = Array.isArray(data.paths) && data.paths.length ? '\n' + data.paths.join('\n') : '';
                throw new Error(String(data.error || ('HTTP ' + response.status)) + paths);
            }
            changed.push.apply(changed, data.snapshot_ids || group.map((row) => row.snapshot_id));
        }
        dockRightMarkChangeRows(changed, action === 'undo');
        state.status = rows.length > 1
            ? (action === 'undo' ? dockRightText('allUndone') : dockRightText('allRestored'))
            : (action === 'undo' ? dockRightText('undone') : dockRightText('restored'));
        document.dispatchEvent(new CustomEvent('myagent:change-review-state', {
            detail: { snapshotIds: changed, reverted: action === 'undo' },
        }));
    } catch (error) {
        state.status = String(error && error.message ? error.message : error); state.statusError = true;
    }
    rerender();
}

async function dockRightBulkChangeAction(rows, action, state, rerender) {
    if (!rows.length) return;
    await dockRightRunChangeAction(rows, action, state, rerender);
}

/** Keep plugin-owned child-agent rows available to the built-in details page. */
function dockRightRegisterChangeReviewRows(payload) {
    const sessionId = String(payload && payload.sessionId || dockRightSurfaceKey(dockRightState.sessionId || currentSessionId) || '');
    const incoming = payload && Array.isArray(payload.rows) ? payload.rows : [];
    if (!sessionId || !incoming.length) return;
    let cached = dockRightChangeReviewRows.get(sessionId);
    if (!cached) { cached = new Map(); dockRightChangeReviewRows.set(sessionId, cached); }
    incoming.forEach((row) => {
        if (!row || !row.path) return;
        const key = String(row._sessionId || '') + '\0' + String(row.snapshot_id || row.path);
        const previous = cached.get(key);
        if (!previous || Number(previous.revision || 0) <= Number(row.revision || 0)) cached.set(key, Object.assign({}, row));
    });
    Object.values(dockRightState.tabState).forEach((state) => {
        if (state && state.changeReview && String(state.sessionId || '') === sessionId
            && typeof state.acceptExternal === 'function') state.acceptExternal(payload);
    });
}

/** Expand the details column, open Modification History, and deep-link to a turn/file. */
function dockRightOpenChangeReview(options) {
    const sessionId = String(dockRightSurfaceKey(dockRightState.sessionId || currentSessionId) || '');
    if (!sessionId) return;
    const focus = Object.assign({}, options || {});
    dockRightChangeReviewFocus.set(sessionId, focus);
    Object.values(dockRightState.tabState).forEach((state) => {
        if (state && state.changeReview && String(state.sessionId || '') === sessionId) {
            state.focusRequest = focus;
            state.scope = 'turn';
            if (typeof state.render === 'function') state.render();
        }
    });
    dockRightOpenPageKind('changes', undefined, undefined, true);
    if (!dockRightExpanded()) {
        dockRightToggle();
    } else {
        dockRightEnsureWidthMode(sessionId);
        dockRightRender();
    }
}

/** Release whatever a tab's body started. */
function dockRightDisposeTab(tabId) {
    const state = dockRightState.tabState[tabId];
    if (!state) return;
    state.released = true;
    state.dispose?.();
    if (state.listener) document.removeEventListener('myagent:ui-event', state.listener);
    if (state.abort) {
        try { state.abort.abort(); } catch (error) { /* ignore */ }
    }
    delete dockRightState.tabState[tabId];
}

// ── init ─────────────────────────────────────────────────────────────────────

/** Wire the column's session hook and expose its public API. */
function dockRightInit() {
    if (typeof document === 'undefined') return;
    dockRightEnsureMounted();
    dockSyncPluginPages(globalThis.__myagentPluginPageContributions || []);
    dockInitPageNavigation();
    dockRightWatchSessions();
    if (typeof switchSession === 'function' && !dockRightState.switchWrapped) {
        dockRightState.switchWrapped = true;
        const original = switchSession;
        switchSession = async function dockRightWrappedSwitchSession(sessionId, opts) {
            const result = await original(sessionId, opts);
            try {
                if (result !== false) dockRightHandleSessionSwitch(sessionId);
            } catch (error) {
                console.warn('dock details column switch failed', error);
            }
            return result;
        };
    }
    globalThis.MyAgentDock = Object.assign(globalThis.MyAgentDock || {}, {
            /** Register one content type; the column renders tabs it claims. */
            registerTabType: (definition) => dockRegisterPageType(definition),
            /** Validated plugin pages and HTTP(S) browser pages share the column. */
            syncPluginPages: (rows) => dockSyncPluginPages(rows),
            openPluginPage: (pluginId, options) => dockRightOpenPluginPage(String(pluginId), options),
            openBrowser: (url, options) => dockRightOpenBrowser(url, options),
            /** Host-owned show_user text/image views, scoped to the visible chat. */
            openPresentation: (request) => {
                if (!request || typeof request.contentId !== 'string' || !request.contentId.startsWith('myagent-user://presentation/')) return false;
                dockRightEnsureMounted();
                const surfaceId = dockRightSurfaceKey(currentSessionId);
                if (!surfaceId) return false;
                const existingLayout = dockSurfaceExists(surfaceId, DOCK_RIGHT_AREA)
                    ? dockSurfaceOf(surfaceId, DOCK_RIGHT_AREA).layout : null;
                const existingTabId = existingLayout
                    ? dockFindContentTab(existingLayout, request.contentId, 'user-presentation') : undefined;
                const hadLiveBody = existingTabId ? dockRightHasLiveTabBody(surfaceId, existingLayout, existingTabId) : false;
                let settledTabId;
                dockRightState.sessionId = surfaceId;
                dockActionOpenContent(surfaceId, { kind: 'user-presentation', contentId: request.contentId,
                    title: String(request.title || '').slice(0, 100), revealIfOpened: true },
                    dockRightSeed(), (tabId) => { settledTabId = tabId; }, DOCK_RIGHT_AREA);
                dockRightEnsureWidthMode(surfaceId); dockRightRender();
                if (existingTabId && settledTabId === existingTabId && hadLiveBody) {
                    const page = dockRightPageHost?.page(surfaceId, settledTabId);
                    if (page && page.element && page.element.hasAttribute('data-dock-document')) {
                        dockRightTabRefresh(settledTabId)?.();
                    }
                }
                return true;
            },
            openTab: (kind, options = {}) => kind === 'browser'
                ? dockRightOpenBrowser(options.url || options.params?.url || '', options)
                : dockRightOpenPageKind(kind, options.replaceTab, options.paneId, true),
            /** Open a resource address (`myagent-resource://<type>/…`) in the column. */
            openResource: (address) => dockRightOpenResource(String(address || '')),
            /** Switch the app to another session; its own column state follows. */
            openSession: (sessionId) => {
                const sid = String(sessionId || '');
                if (!sid || typeof switchSession !== 'function') return undefined;
                // Keep the hook as a fallback for callers that provide their
                // own switchSession implementation. It accepts only the
                // committed identity, so an older completion is harmless.
                return Promise.resolve(switchSession(sid)).then((result) => {
                    try {
                        if (result !== false) dockRightHandleSessionSwitch(sid);
                    } catch (error) {
                        console.warn('dock details column switch failed', error);
                    }
                    return result;
                });
            },
            /** Open (or keep) the details column. */
            openDetails: () => {
                dockRightEnsureMounted();
                if (!dockRightExpanded()) dockRightToggle();
                else dockRightRender();
            },
            /** Collapse the details column. */
            closeDetails: () => {
                if (dockRightExpanded() && dockRightState.sessionId) {
                    dockActionToggleExpanded(dockRightState.sessionId, dockRightSeed(), DOCK_RIGHT_AREA);
                    dockRightRender();
                }
            },
            /** Toggle the details column. */
            toggleDetails: () => dockRightToggle(),
            /** Open one of the column's pages by kind ('guide' | 'files' | 'changes'). */
            openDetailsTab: (kind) => kind === 'browser' ? dockRightOpenBrowser() : dockRightOpenPageKind(String(kind)),
            /** Open Modification History at a specific official user turn/file. */
            openChangeReview: (options) => dockRightOpenChangeReview(options),
            /** Feed child-agent review rows into the session-level details page. */
            registerChangeReviewRows: (payload) => dockRightRegisterChangeReviewRows(payload),
            /** Open a file in the column by workspace-relative path. */
            openDetailsFile: (rel) => dockRightOpenResource(DOCK_RIGHT_FILE_PREFIX + encodeURIComponent(String(rel || ''))),
            /** The tree's open policy: text in the column, anything else in the system app. */
            openPathSmart: (pathValue) => dockRightOpenPathSmart(String(pathValue || '')),
            /** Whether a path would open inline (text) rather than through the system app. */
            isTextPath: (pathValue) => dockRightIsTextPath(String(pathValue || '')),
            /** Whether a path has an inline PDF / office preview. */
            isPreviewPath: (pathValue) => dockRightCanPreviewPath(String(pathValue || '')),
            /** The surface key a session resolves to (a subagent maps to its parent). */
            surfaceKey: (sessionId) => dockRightSurfaceKey(String(sessionId || '')),
            /** The details column's state, for tests and plugins. */
            detailsState: () => {
                const surface = dockRightState.sessionId ? dockSurfaceOf(dockRightState.sessionId, DOCK_RIGHT_AREA) : null;
                return surface ? surface.layout : null;
            },
            /** The current session id, for scripts and tests. */
            sessionId: () => (typeof currentSessionId === 'string' ? currentSessionId : null),
    });
    document.dispatchEvent(new CustomEvent('myagent:dock-ready', { detail: { api: globalThis.MyAgentDock } }));
}

if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', dockRightInit);
    else dockRightInit();
}
