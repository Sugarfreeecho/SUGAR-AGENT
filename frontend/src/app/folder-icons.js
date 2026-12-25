/**
 * Shared Material Symbols Rounded icon helper used by the chat UI, Dock,
 * path picker, and chat-injected plugins.
 * Keeps legacy semantic aliases (`folder`, `folder-open`, `folder-plus`, `file`, `paperclip`)
 * mapped to standard Material Symbols ligatures so identical actions look alike.
 */
const ALIASES = Object.freeze({
    folder: 'folder',
    'folder-open': 'folder_open',
    'folder-plus': 'drive_folder_upload',
    file: 'description',
    paperclip: 'attach_file',
});

function sanitizeClassName(className) {
    return className ? String(className).replace(/[^a-zA-Z0-9 _-]/g, '').trim() : '';
}

function sanitizeLigature(name) {
    const raw = String(name || '').trim();
    const mapped = ALIASES[raw] || raw;
    return /^[a-z0-9_]+$/.test(mapped) ? mapped : 'folder';
}

function icon(name, className) {
    const ligature = sanitizeLigature(name);
    const extra = sanitizeClassName(className);
    const cls = extra ? 'ms-icon ' + extra : 'ms-icon';
    return '<span class="' + cls + '" aria-hidden="true" data-i18n-skip="1" data-icon="' + ligature + '"></span>';
}

function svg(name, className) {
    return icon(name, className);
}

function mount(root) {
    const scope = root || document;
    if (!scope || !scope.querySelectorAll) return;
    const nodes = [];
    if (scope.matches && scope.matches('[data-app-icon]')) nodes.push(scope);
    scope.querySelectorAll('[data-app-icon]').forEach((node) => nodes.push(node));
    nodes.forEach((node) => {
        node.innerHTML = icon(node.getAttribute('data-app-icon'));
        node.removeAttribute('data-app-icon');
    });
}

if (typeof window !== 'undefined') {
    window.MyAgentIcons = Object.freeze({ icon, svg, mount });
}
