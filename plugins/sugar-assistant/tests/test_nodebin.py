"""Tests for bundled Node resolution across sugar-assistant login, CLI, and sidecar."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from sugar_assistant import cli, nodebin  # noqa: E402
from sugar_assistant.channels.base import AdapterError  # noqa: E402
from sugar_assistant.channels.sidecar import SidecarChannel, SidecarSpec  # noqa: E402


def test_node_bin_prefers_sugar_node_override(tmp_path):
    custom = tmp_path / "custom-node"
    custom.touch()
    assert nodebin.node_bin({"SUGAR_NODE": str(custom), "PATH": ""}) == str(custom)


def test_node_bin_uses_node_home_directory(tmp_path):
    node_dir = tmp_path / "node-home"
    node_dir.mkdir()
    exe_name = "node.exe" if nodebin.os.name == "nt" else "node"
    exe = node_dir / exe_name
    exe.touch()
    assert nodebin.node_bin({"NODE_HOME": str(node_dir), "PATH": ""}) == str(exe)


def test_node_bin_finds_bundled_node_from_runtime_python(monkeypatch, tmp_path):
    runtime_py = tmp_path / "python" / "bin" / "python3"
    runtime_py.parent.mkdir(parents=True)
    runtime_py.touch()
    bundled_node = tmp_path / "node" / "node"
    bundled_node.parent.mkdir(parents=True)
    bundled_node.touch()

    monkeypatch.setattr(nodebin.sys, "executable", str(runtime_py))
    monkeypatch.setattr(nodebin, "__file__", str(tmp_path / "unrelated" / "nodebin.py"))
    assert nodebin.node_bin({"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}) == str(bundled_node.resolve())


def test_node_bin_falls_back_to_path_then_literal(monkeypatch, tmp_path):
    monkeypatch.setattr(nodebin, "_bundled_node", lambda: "")
    monkeypatch.setattr(nodebin.shutil, "which", lambda name, path=None: "/opt/node/bin/node" if path else None)
    assert nodebin.node_bin({"PATH": "/opt/node/bin"}) == "/opt/node/bin/node"
    assert nodebin.node_bin({"PATH": ""}) == "node"


def test_sidecar_spec_uses_node_bin_by_default(monkeypatch):
    monkeypatch.setattr("sugar_assistant.channels.sidecar.node_bin", lambda: "/runtime/node/node")
    spec = SidecarSpec(name="wechat", script="/tmp/wechat.mjs")
    assert spec.argv() == ["/runtime/node/node", "/tmp/wechat.mjs"]

    explicit = SidecarSpec(name="fake", script="/tmp/fake.py", node=sys.executable)
    assert explicit.argv() == [sys.executable, "/tmp/fake.py"]

    cmd_spec = SidecarSpec(name="feishu", command=[sys.executable, "-m", "worker"])
    assert cmd_spec.argv() == [sys.executable, "-m", "worker"]


def test_sidecar_channel_reports_resolved_node_on_file_not_found(monkeypatch):
    monkeypatch.setattr("sugar_assistant.channels.sidecar.node_bin", lambda: "/missing/runtime/node")
    channel = SidecarChannel(SidecarSpec(name="wechat", script="/tmp/wechat.mjs"))
    with pytest.raises(AdapterError) as exc_info:
        asyncio.run(channel.start(lambda _inb: asyncio.sleep(0)))
    assert "/missing/runtime/node" in str(exc_info.value)


def test_cli_login_uses_node_bin(monkeypatch):
    calls: list[list[str]] = []

    def fake_popen(cmd, **_kwargs):
        calls.append(list(cmd))
        return object()

    class _FakeStore:
        def log(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(cli, "node_bin", lambda: "/runtime/node/node")
    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cli, "store", lambda: _FakeStore())

    cli.wechat_login_start()
    cli.qq_login_start()

    assert calls[0][0] == "/runtime/node/node"
    assert calls[0][1].endswith("wechat-login.mjs")
    assert calls[1][0] == "/runtime/node/node"
    assert calls[1][1].endswith("qq-login.mjs")
    assert calls[1][2] == "--web"


def test_host_login_start_uses_node_bin_and_clears_message_on_failure(monkeypatch):
    saved_modules = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "sugar_assistant" or name.startswith("sugar_assistant.") or name == "sugarstate"
    }
    try:
        spec = importlib.util.spec_from_file_location("test_sugar_assistant_host", PLUGIN_ROOT / "host.py")
        assert spec is not None and spec.loader is not None
        host_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(host_mod)

        captured_routers = []

        class _DummyApp:
            routes: list = []

            def include_router(self, router):
                captured_routers.append(router)

        host_mod.install(_DummyApp(), None, None)
        assert captured_routers
        router = captured_routers[0]
        routes = {route.path: route.endpoint for route in router.routes}

        seen_cmds: list[tuple[str, ...]] = []

        async def fake_exec(*args, **_kwargs):
            seen_cmds.append(tuple(str(a) for a in args))
            raise FileNotFoundError(2, "No such file or directory", str(args[0]))

        monkeypatch.setattr(host_mod, "node_bin", lambda: "/runtime/node/node")
        monkeypatch.setattr(host_mod.asyncio, "create_subprocess_exec", fake_exec)

        wx = asyncio.run(routes["/api/sugar-assistant/login/wechat/start"]())
        assert seen_cmds[0][0] == "/runtime/node/node"
        assert wx["phase"] == "failed"
        assert wx["message"] == ""
        assert "No such file or directory" in wx["error"]

        qq = asyncio.run(routes["/api/sugar-assistant/login/qq/start"]())
        assert seen_cmds[1][0] == "/runtime/node/node"
        assert qq["phase"] == "failed"
        assert qq["message"] == ""
        assert "No such file or directory" in qq["error"]
    finally:
        for name in list(sys.modules):
            if name == "sugar_assistant" or name.startswith("sugar_assistant.") or name == "sugarstate":
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
