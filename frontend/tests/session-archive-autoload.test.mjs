/**
 * Regression test for archive pagination & auto-loading:
 * 1. Reaching EOF with a mismatched X-Archived-Count (e.g. 5 visible rows vs
 *    header 6) must mark archivedExhausted and stop hasMoreArchivedSessions(),
 *    even across subsequent /sessions/state snapshots.
 * 2. Workdir-merged mode (5-item folder cap), active search, and in-flight
 *    loads must never trigger maybeAutoLoadMoreArchivedSessions() loops.
 *
 * Run: node tests/session-archive-autoload.test.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const storeSource = readFileSync(new URL('../src/app/state/session-store.js', import.meta.url), 'utf8');
const actionsSource = readFileSync(new URL('../src/app/state/session-actions.js', import.meta.url), 'utf8');
const renderersSource = readFileSync(new URL('../src/app/state/session-renderers.js', import.meta.url), 'utf8');

// 1) Store exhaustion & snapshot reconciliation
{
    const ctx = vm.createContext({
        console,
        Date,
        Map,
        Set,
        Object,
        Array,
        Number,
        String,
        Math,
        document: { dispatchEvent: () => {} },
        CustomEvent: function CustomEvent(type, init) { this.type = type; this.detail = init?.detail; },
        currentSessionId: null,
        composerDraftRevision: 0,
    });
    vm.runInContext(storeSource + '\nglobalThis.sessionStore = sessionStore;', ctx);
    vm.runInContext(actionsSource, ctx);

    const fiveArchived = Array.from({ length: 5 }, (_, i) => ({
        id: `arch-${i}`,
        name: `Archived ${i}`,
        archived: true,
    }));

    // Server returned only 5 items for limit=40 (EOF), while reporting totalCount=6.
    ctx.sessionStore.setArchivedLoaded(fiveArchived, {
        visibleCount: 20,
        totalCount: 6,
        exhausted: true,
    });
    assert.equal(ctx.sessionStore.archivedVisibleCount, 5);
    assert.equal(ctx.sessionStore.archivedCount, 5);
    assert.equal(ctx.sessionStore.hasMoreArchivedSessions(), false);

    // Subsequent snapshot still carrying the stale count (6) must not re-open the loop.
    ctx.applySessionSnapshot({ sessions: [], archived_count: 6 });
    assert.equal(ctx.sessionStore.archivedCount, 5);
    assert.equal(ctx.sessionStore.hasMoreArchivedSessions(), false);

    // A snapshot with include_archived=true must reconcile to the actual archived rows.
    ctx.applySessionSnapshot({ sessions: fiveArchived, archived_count: 6, include_archived: true });
    assert.equal(ctx.sessionStore.archivedCount, 5);
    assert.equal(ctx.sessionStore.hasMoreArchivedSessions(), false);

    // If a new session is later archived on the server (count grows to 7 > 6),
    // exhaustion clears so the newly archived session can be fetched.
    ctx.applySessionSnapshot({ sessions: [], archived_count: 7 });
    assert.equal(ctx.sessionStore.archivedExhausted, false);
    assert.equal(ctx.sessionStore.archivedCount, 7);
    assert.equal(ctx.sessionStore.hasMoreArchivedSessions(), true);
}

// 2) Auto-loader guards in session-renderers.js
{
    let clicks = 0;
    let loading = false;
    let searchQuery = '';
    const rafCallbacks = [];

    function makeSection(sectionName, collapsed, merged) {
        const section = {
            dataset: { section: sectionName },
            classList: { contains: (cls) => cls === 'is-collapsed' && collapsed },
        };
        const btn = {
            disabled: false,
            dataset: merged ? { merged: '1' } : {},
            closest: (sel) => (sel === '.session-section' ? section : null),
            click: () => { clicks += 1; },
        };
        return btn;
    }

    let currentBtn = null;
    const sessionsList = {
        scrollHeight: 300,
        scrollTop: 0,
        clientHeight: 600, // distanceToBottom === -300 <= 32
        querySelector: (sel) => (sel === '.session-archive-load-btn' ? currentBtn : null),
        addEventListener: () => {},
    };

    const ctx = vm.createContext({
        console,
        window: { MyAgentIcons: { svg: () => '' } },
        document: {},
        sessionsList,
        requestAnimationFrame: (fn) => rafCallbacks.push(fn),
        isArchivedSessionsLoading: () => loading,
        getSessionListSearchQuery: () => searchQuery,
        sessionStore: {
            archivedLoaded: true,
            hasMoreArchivedSessions: () => true,
        },
    });
    vm.runInContext(renderersSource, ctx);

    // Workdir-merged button inside normal section must NEVER auto-click.
    currentBtn = makeSection('normal', false, true);
    ctx.maybeAutoLoadMoreArchivedSessions();
    assert.equal(clicks, 0, 'merged workdir button must not auto-click');

    // Dedicated archived section while collapsed must not auto-click.
    currentBtn = makeSection('archived', true, false);
    ctx.maybeAutoLoadMoreArchivedSessions();
    assert.equal(clicks, 0, 'collapsed archive section must not auto-click');

    // Dedicated archived section while search is active must not auto-click.
    currentBtn = makeSection('archived', false, false);
    searchQuery = 'foo';
    ctx.maybeAutoLoadMoreArchivedSessions();
    assert.equal(clicks, 0, 'active search must not auto-click');
    searchQuery = '';

    // Dedicated archived section while a load/prefetch is in flight must not auto-click.
    loading = true;
    ctx.maybeAutoLoadMoreArchivedSessions();
    assert.equal(clicks, 0, 'in-flight load must not auto-click');
    loading = false;

    // Dedicated expanded archived section near bottom when idle DOES auto-click once.
    ctx.maybeAutoLoadMoreArchivedSessions();
    assert.equal(clicks, 1, 'expanded archived section near bottom should auto-click');
}

console.log('Archive pagination exhaustion & auto-load guard tests passed.');
