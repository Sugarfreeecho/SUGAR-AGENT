/**
 * Sidebar favourites are a first-level directory: favourited sessions leave the
 * normal time / workdir groups and appear only in `sections.favorites`.
 *
 * Run: node tests/session-favorites.test.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../src/app/state/session-selectors.js', import.meta.url), 'utf8');
const sessions = [
    { id: 'favorite', name: 'Favorite', favorite: true, pinned: true, last_activity_at: '2026-11-01T00:00:00Z' },
    { id: 'normal', name: 'Normal', last_activity_at: '2026-11-02T00:00:00Z' },
    { id: 'archived-favorite', name: 'Archived favorite', favorite: true, archived: true, last_activity_at: '2026-10-01T00:00:00Z' },
];
const context = vm.createContext({
    console,
    sessionStore: {
        list: () => sessions,
        archivedList: () => [sessions[2]],
        archivedCount: 1,
    },
    localStorage: { getItem: () => null, setItem: () => {} },
    document: {},
    window: {},
});
vm.runInContext(source, context);

const ids = (list) => list.map((session) => session.id);
const sections = context.selectSessionSections();
assert.equal(ids(sections.favorites).join(','), 'favorite');
assert.equal(ids(sections.normal).join(','), 'normal');
assert.equal(sections.showFavoritesSection, true);
assert.equal(
    sections.normalGroups.some((group) => group.sessions.some((session) => session.id === 'favorite')),
    false,
    'a favourite must not be repeated in the normal time groups',
);
assert.equal(
    sections.favorites.some((session) => session.id === 'archived-favorite'),
    false,
    'an archived favourite stays in the archive directory',
);

context.setSessionListSearchQuery('normal');
const filtered = context.selectSessionSections();
assert.equal(ids(filtered.favorites).join(','), '');
assert.equal(ids(filtered.normal).join(','), 'normal');

// Directory spy: when normal section is absent, merge the first section toggle
// into the static header (no transparent blank gap) and localize English labels.
const smSrc = readFileSync(new URL('../src/app/modules/session-management.js', import.meta.url), 'utf8');
const i18nSrc = readFileSync(new URL('../src/app/modules/i18n.js', import.meta.url), 'utf8');
for (const key of ['收藏', '收藏夹列表', '归档目录列表', '展开收藏夹', '折叠收藏夹', '展开归档目录', '折叠归档目录']) {
    assert.ok(i18nSrc.includes(`'${key}':`), `missing i18n translation key: ${key}`);
}
const spySlice = smSrc.slice(
    smSrc.indexOf('var activeSessionDirectoryKey'),
    smSrc.indexOf('/* 索引重建完成后直接重载'),
);
const makeEl = (classes = []) => {
    const cls = new Set(classes);
    const attrs = new Map();
    return {
        textContent: '',
        dataset: {},
        classList: {
            add: (c) => cls.add(c),
            remove: (c) => cls.delete(c),
            contains: (c) => cls.has(c),
            toggle: (c, force) => {
                if (force === undefined) { if (cls.has(c)) cls.delete(c); else cls.add(c); }
                else if (force) cls.add(c);
                else cls.delete(c);
            },
        },
        setAttribute: (k, v) => attrs.set(k, String(v)),
        getAttribute: (k) => attrs.get(k),
        getBoundingClientRect: () => ({ top: 101 }),
    };
};
const favToggle = makeEl(['session-section-toggle']);
const favCount = makeEl(['session-section-count']);
favCount.textContent = '3';
favToggle.querySelector = (sel) => (sel === '.session-section-count' ? favCount : null);
const favSec = makeEl(['session-section']);
favSec.querySelector = (sel) => (sel === '.session-section-toggle' ? favToggle : null);
const head = makeEl();
const labelEl = makeEl();
const countEl = makeEl();
const headToggle = makeEl();
let hasNormal = false;
const sessionsList = {
    scrollTop: 0,
    getBoundingClientRect: () => ({ top: 100 }),
    addEventListener: () => {},
    querySelector(sel) {
        if (sel === '.session-section[data-section="normal"]') return hasNormal ? makeEl() : null;
        if (sel === '.session-section[data-section="favorites"]') return favSec;
        return null;
    },
};
const spyCtx = vm.createContext({
    console,
    uiLanguage: 'en',
    translateUiString: (s) => ({ '收藏': 'Favorites', '收藏夹列表': 'Favorites list', '折叠收藏夹': 'Collapse favorites', '会话': 'Sessions' }[s] || s),
    sessionsList,
    sessionSectionExpanded: () => true,
    syncSessionViewMenu: () => {},
    window: { addEventListener: () => {} },
    document: {
        addEventListener: () => {},
        getElementById(id) {
            if (id === 'session-list-head') return head;
            if (id === 'session-head-label') return labelEl;
            if (id === 'session-head-count') return countEl;
            if (id === 'session-head-toggle') return headToggle;
            return null;
        },
    },
});
vm.runInContext(spySlice, spyCtx);
spyCtx.updateSessionDirectorySpy();
assert.equal(spyCtx.activeSessionDirectoryKey, 'favorites');
assert.equal(favToggle.classList.contains('is-head-merged'), true);
assert.equal(favToggle.classList.contains('is-scrolled-under'), false);
assert.equal(labelEl.textContent, 'Favorites');
assert.equal(headToggle.getAttribute('aria-label'), 'Favorites list');
hasNormal = true;
spyCtx.updateSessionDirectorySpy();
assert.equal(spyCtx.activeSessionDirectoryKey, 'normal');
assert.equal(favToggle.classList.contains('is-head-merged'), false);
sessionsList.scrollTop = 120;
spyCtx.updateSessionDirectorySpy();
assert.equal(spyCtx.activeSessionDirectoryKey, 'favorites');
assert.equal(favToggle.classList.contains('is-scrolled-under'), true);

console.log('Session favourites: first-level partition, archive exclusion, directory spy and i18n passed.');
