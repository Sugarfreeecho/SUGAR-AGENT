/**
 * Dock chrome glyphs backed by the shared Material Symbols Rounded subset.
 */
/* eslint-disable */
function dockMsIcon(name, className) {
    return globalThis.MyAgentIcons && globalThis.MyAgentIcons.icon
        ? globalThis.MyAgentIcons.icon(name, className)
        : '<span class="ms-icon' + (className ? ' ' + className : '') + '" aria-hidden="true" data-i18n-skip="1" data-icon="' + name + '"></span>';
}
const DOCK_ICON_SPLIT = dockMsIcon('splitscreen_right');
const DOCK_ICON_FULLSCREEN = dockMsIcon('fullscreen');
const DOCK_ICON_EXIT_FULLSCREEN = dockMsIcon('fullscreen_exit');
const DOCK_ICON_PANEL_OPEN = dockMsIcon('right_panel_open', 'dock-expand-icon');
const DOCK_ICON_PANEL_CLOSE = dockMsIcon('right_panel_close', 'dock-collapse-icon');
