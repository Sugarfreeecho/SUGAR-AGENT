/**
 * Initial layout state builder for a docking surface.
 *
 * Embedders hold layout state in their own store (see embedder/surface-store.js)
 * and drive transitions through planner.js and operations.js.
 *
 * This builder holds no host concepts: what a seeded tab contains arrives as
 * a factory, and a tab's `kind` is an opaque string.
 */

/**
 * The state a surface starts in: collapsed, one docked pane, and whatever tab
 * `makeInitialTab` supplies.
 *
 * The first tab belongs to the initial state rather than to an operation, so
 * expanding and collapsing never accumulates copies of it.
 * @param {{next:Function}} minter Id source this surface's sequence will keep using.
 * @param {Function} [makeInitialTab] Builds the starting tab; omit for an empty pane.
 * @param {string} [mode] Starting presentation; the embedder's product default.
 * @returns {object} the collapsed single-pane starting state.
 */
function dockCreateInitialState(minter, makeInitialTab, mode) {
    const paneId = minter.next(DOCK_PANE_PREFIX);
    const initial = makeInitialTab === undefined ? undefined : makeInitialTab(minter.next(DOCK_TAB_PREFIX));
    const pane = {
        kind: 'pane',
        id: paneId,
        host: 'dock',
        tabs: initial === undefined ? [] : [initial.id],
        activeTabId: initial === undefined ? undefined : initial.id,
        rect: undefined,
    };
    const nodes = {};
    nodes[paneId] = pane;
    const tabs = {};
    if (initial !== undefined) tabs[initial.id] = initial;
    return {
        nodes: nodes,
        tabs: tabs,
        rootId: paneId,
        floats: [],
        activePaneId: paneId,
        expanded: false,
        mode: mode === undefined ? 'push' : mode,
    };
}
