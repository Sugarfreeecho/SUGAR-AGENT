from pathlib import Path
import shutil
import subprocess
import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_frontend_consumes_notification_activation_target():
    session = (ROOT / "frontend/src/app/modules/session-management.js").read_text(encoding="utf-8")
    host = (ROOT / "frontend/src/app/modules/dock/embedder/page-host.js").read_text(encoding="utf-8")

    assert "payload.activation_target" in session
    assert "applyUiActivationTarget(activationTarget" in session
    assert "triggerFocusRuntimeStatusRefresh" in session
    assert "function applyUiActivationTarget" in host
    assert "open_plugin" in host and "open_page" in host and "open_settings" in host
    assert "myagent:plugin-ui-ready" in host
    assert "myagent:session-change" in host
    assert "DOCK_ACTIVATION_SETTINGS_SECTION" in host


def test_desktop_shell_and_toast_share_target_parameter_names():
    electron = (ROOT / "packaging/electron/main.js").read_text(encoding="utf-8")
    notify = (ROOT / "packaging/electron/notifications.js").read_text(encoding="utf-8")
    toast = (ROOT / "app/notify_ui_closed.ps1").read_text(encoding="utf-8")

    for source in (electron, notify):
        assert "plugin" in source and "page" in source and "section" in source
        assert "open_plugin" in source or "plugin_id" in source
    assert "SUGARAGENT_NOTIFY_PLUGIN" in toast
    assert "SUGARAGENT_NOTIFY_PAGE" in toast
    assert "SUGARAGENT_NOTIFY_SECTION" in toast
    assert "$safeLaunchUri" in toast


def test_frontend_activation_target_validation_and_ready_state():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const full = fs.readFileSync('frontend/src/app/modules/dock/embedder/page-host.js', 'utf8');
const start = full.indexOf('const DOCK_ACTIVATION_PLUGIN_ID');
const slice = full.slice(start);

const listeners = new Map();
const openedSettings = [];
const openedPlugins = [];

const ctx = vm.createContext({
    console,
    setTimeout: () => 0,
    URL,
    location: { href: 'http://127.0.0.1:8192/?open_settings=plugin:disabled:main' },
    history: { state: null, replaceState: () => {} },
    initialDeepLinkSession: 'old-session',
    currentSessionId: 'active-session',
    dockPluginPages: new Map([['demo:console', { pluginId: 'demo', id: 'console' }]]),
    document: {
        addEventListener(name, fn) {
            const arr = listeners.get(name) || [];
            arr.push(fn);
            listeners.set(name, arr);
        },
        dispatch(name) {
            for (const fn of (listeners.get(name) || [])) fn();
        },
    },
    openSettingsCenter(section, opts) {
        openedSettings.push({ section, opts });
        return true;
    },
    dockRightOpenPluginPage(pluginId, opts) {
        if (pluginId === 'demo') {
            openedPlugins.push({ pluginId, opts });
            return true;
        }
        return false;
    },
});
ctx.globalThis = ctx;
ctx.__myAgentPluginUiReady = true;
ctx.__myAgentPluginSettingsSections = new Set(['plugin:demo:accounts']);

vm.runInContext(slice, ctx);

// 1. Invalid section rejected without opening settings center.
assert.equal(ctx.applyUiActivationTarget({ kind: 'settings', section: 'javascript:alert(1)' }), false);
assert.equal(openedSettings.length, 0);

// 2. Disabled plugin settings section rejected once plugin UI is ready.
assert.equal(ctx.applyUiActivationTarget({ kind: 'settings', section: 'plugin:disabled:main' }), false);
assert.equal(openedSettings.length, 0);

// 3. Enabled plugin settings section waits for matching session, then opens.
assert.equal(ctx.applyUiActivationTarget(
    { kind: 'settings', section: 'plugin:demo:accounts' },
    { sessionId: 'target-session' },
), false);
assert.equal(openedSettings.length, 0);
ctx.currentSessionId = 'target-session';
ctx.document.dispatch('myagent:session-change');
assert.equal(openedSettings.length, 1);
assert.equal(openedSettings[0].section, 'plugin:demo:accounts');

// 4. Untargeted-session notification does NOT fall back to stale initialDeepLinkSession.
ctx.currentSessionId = '';
assert.equal(ctx.applyUiActivationTarget({ kind: 'plugin', plugin_id: 'demo', page_id: 'console' }), true);
assert.equal(openedPlugins.length, 1);
assert.equal(openedPlugins[0].opts.sessionId, '');

// 5. Disabled plugin target clears pending immediately when plugin UI is already ready.
assert.equal(ctx.applyUiActivationTarget({ kind: 'plugin', plugin_id: 'gone', page_id: 'main' }), false);
ctx.document.dispatch('myagent:session-change');
assert.equal(openedPlugins.length, 1);
"""
    result = subprocess.run(
        [node, "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
