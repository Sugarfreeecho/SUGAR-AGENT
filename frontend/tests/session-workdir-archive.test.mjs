/**
 * Workdir grouping keeps archived sessions inside their own folder groups and
 * still respects the archive filter (`hide` / `show` / `only`).
 *
 * Run: node tests/session-workdir-archive.test.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../src/app/state/session-selectors.js', import.meta.url), 'utf8');
const sessions = [
    { id: 'live-a', name: 'Live A', work_dir: 'D:\\proj\\alpha', work_dir_label: 'alpha', last_activity_at: '2026-11-20T00:00:00Z' },
    { id: 'live-b', name: 'Live B', work_dir: 'D:\\proj\\beta', last_activity_at: '2026-11-19T00:00:00Z' },
];
const archived = [
    { id: 'old-a', name: 'Old A', archived: true, work_dir: 'D:\\proj\\alpha', work_dir_label: 'alpha', last_activity_at: '2026-09-01T00:00:00Z' },
    { id: 'old-default', name: 'Old default', archived: true, work_dir_is_default: true, last_activity_at: '2026-08-01T00:00:00Z' },
];
const storage = new Map([['myagent-session-group-by', 'workdir']]);
const context = vm.createContext({
    console,
    sessionStore: {
        list: () => sessions,
        archivedList: () => archived,
        archivedCount: archived.length,
    },
    localStorage: {
        getItem: (key) => (storage.has(key) ? storage.get(key) : null),
        setItem: (key, value) => { storage.set(key, String(value)); },
    },
    document: {},
    window: {},
});
vm.runInContext(source, context);

const ids = (list) => list.map((session) => session.id).join(',');
const groupById = (groups, key) => groups.find((group) => group.key === key);
const root = (groups) => groups.map((group) => group.sessions.map((session) => session.id).join(',')).join('|');
const ALPHA = 'workdir:d:\\proj\\alpha';
const BETA = 'workdir:d:\\proj\\beta';
const DEFAULT = 'workdir:__default__';

// 1) 默认「隐藏已归档」：归档会话不进入分组，归档区段也不渲染。
let sections = context.selectSessionSections();
assert.equal(sections.archivedInWorkDirGroups, false);
assert.equal(sections.showArchivedSection, false);
assert.equal(ids(sections.normalGroups.flatMap((group) => group.sessions)), 'live-a,live-b');
assert.equal(sections.normalCount, 2);

// 2) 「全部」：归档会话回到各自工作目录分组，不再单独成区。
storage.set('myagent-session-archive-filter', 'show');
sections = context.selectSessionSections();
assert.equal(sections.archivedInWorkDirGroups, true);
assert.equal(sections.showArchivedSection, false, 'merged mode must not render the archived section twice');
assert.equal(ids(groupById(sections.normalGroups, ALPHA).sessions), 'live-a,old-a');
assert.equal(ids(groupById(sections.normalGroups, BETA).sessions), 'live-b');
assert.equal(ids(groupById(sections.normalGroups, DEFAULT).sessions), 'old-default');
assert.equal(sections.normalCount, 4);
assert.equal(root(sections.normalGroups), 'live-a,old-a|live-b|old-default');
assert.equal(sections.archived.length, 2, 'the archive data itself stays available');

// 3) 「仅已归档」：分组只由归档会话构成，常规会话不出现。
storage.set('myagent-session-archive-filter', 'only');
sections = context.selectSessionSections();
assert.equal(sections.archivedInWorkDirGroups, true);
assert.equal(sections.showArchivedSection, false);
assert.equal(sections.showNormalSection, true);
assert.equal(root(sections.normalGroups), 'old-a|old-default');
assert.equal(sections.normalCount, 2);

// 4) 时间分组保持原样：归档会话仍在独立的「归档目录」区段。
storage.set('myagent-session-group-by', 'time');
sections = context.selectSessionSections();
assert.equal(sections.archivedInWorkDirGroups, false);
assert.equal(sections.showArchivedSection, true);
assert.equal(ids(sections.archived), 'old-a,old-default');
assert.equal(
    sections.normalGroups.some((group) => group.sessions.some((session) => session.archived)),
    false,
    'time groups must not absorb archived sessions',
);

console.log('Workdir groups + archived sessions: merge, filter and time-mode fallback passed.');
