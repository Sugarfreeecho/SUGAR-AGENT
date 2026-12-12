from pathlib import Path

import agent_tools
import python_runtime


def test_source_run_prefers_repository_bundled_python(monkeypatch, tmp_path):
    bundled = tmp_path / "python"
    bundled.mkdir()
    (bundled / "python.exe").touch()

    monkeypatch.setattr(agent_tools, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(agent_tools.sys, "frozen", False, raising=False)
    monkeypatch.setattr(agent_tools.platform, "system", lambda: "Windows")

    assert agent_tools._bundled_subprocess_python_bin_dir() == str(bundled)


def test_source_run_falls_back_when_repository_python_is_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_tools, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(agent_tools.sys, "frozen", False, raising=False)
    monkeypatch.setattr(agent_tools.platform, "system", lambda: "Windows")

    assert agent_tools._bundled_subprocess_python_bin_dir() is None


def test_bundled_python_precedes_current_interpreter(monkeypatch, tmp_path):
    bundled = tmp_path / "python"
    scripts = bundled / "Scripts"
    scripts.mkdir(parents=True)
    (bundled / "python.exe").touch()
    current = tmp_path / "system" / "python.exe"
    current.parent.mkdir()
    current.touch()

    monkeypatch.setattr(agent_tools, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(agent_tools.sys, "frozen", False, raising=False)
    monkeypatch.setattr(agent_tools.sys, "executable", str(current))
    monkeypatch.setattr(agent_tools.platform, "system", lambda: "Windows")

    assert agent_tools._shell_path_prepend_dirs() == [
        str(bundled),
        str(scripts),
        str(current.parent),
    ]


def test_agent_environment_prefers_bundled_python(monkeypatch, tmp_path):
    bundled = tmp_path / "python"
    scripts = bundled / "Scripts"
    scripts.mkdir(parents=True)
    executable = bundled / "python.exe"
    executable.touch()
    monkeypatch.setattr(python_runtime, "_is_windows", lambda: True)
    env = {"PATH": str(tmp_path / "system")}

    python_runtime.configure_agent_python_environment(env, tmp_path)

    assert env["AGENT_PYTHON_EXE"] == str(executable.resolve())
    assert env["PATH"].split(python_runtime.os.pathsep)[:2] == [str(bundled.resolve()), str(scripts)]


def test_agent_environment_falls_back_to_running_python(monkeypatch, tmp_path):
    current = tmp_path / "system" / "python.exe"
    current.parent.mkdir()
    current.touch()
    monkeypatch.setattr(python_runtime, "_is_windows", lambda: True)
    monkeypatch.setattr(python_runtime.sys, "executable", str(current))
    env = {"PATH": ""}

    python_runtime.configure_agent_python_environment(env, tmp_path)

    assert env["AGENT_PYTHON_EXE"] == str(current.resolve())
    assert env["PATH"].split(python_runtime.os.pathsep)[0] == str(current.parent.resolve())


def test_agent_environment_prepends_bundled_node_macos_layout(monkeypatch, tmp_path):
    py_bin = tmp_path / "python" / "bin"
    py_bin.mkdir(parents=True)
    py_exe = py_bin / "python3"
    py_exe.touch()
    node_dir = tmp_path / "node"
    node_dir.mkdir()
    node_exe = node_dir / "node"
    node_exe.touch()
    monkeypatch.setattr(python_runtime, "_is_windows", lambda: False)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}

    python_runtime.configure_agent_python_environment(env, tmp_path)

    assert env["AGENT_PYTHON_EXE"] == str(py_exe.resolve())
    assert python_runtime.bundled_node(tmp_path) == node_exe.resolve()
    parts = env["PATH"].split(python_runtime.os.pathsep)
    assert parts[:2] == [str(py_bin.resolve()), str(node_dir.resolve())]


def test_agent_environment_prepends_node_home_before_bundled_node(monkeypatch, tmp_path):
    bundled_py = tmp_path / "python"
    bundled_py.mkdir()
    (bundled_py / "python.exe").touch()
    bundled_node_dir = tmp_path / "node"
    bundled_node_dir.mkdir()
    (bundled_node_dir / "node.exe").touch()
    custom_node_dir = tmp_path / "custom-node"
    custom_node_dir.mkdir()
    custom_node_exe = custom_node_dir / "node.exe"
    custom_node_exe.touch()
    monkeypatch.setattr(python_runtime, "_is_windows", lambda: True)
    env = {"PATH": str(tmp_path / "system"), "NODE_HOME": str(custom_node_dir)}

    python_runtime.configure_agent_python_environment(env, tmp_path)

    assert python_runtime.preferred_node(tmp_path, env) == custom_node_exe.resolve()
    parts = env["PATH"].split(python_runtime.os.pathsep)
    assert parts[:3] == [
        str(bundled_py.resolve()),
        str(custom_node_dir.resolve()),
        str(bundled_node_dir.resolve()),
    ]


def test_plugin_worker_env_and_node_runtime_use_bundled_node(monkeypatch, tmp_path):
    from plugins import runtime as plugin_runtime
    from plugins.models import PluginDefinition, PluginRuntimeSpec

    node_dir = tmp_path / "node"
    node_dir.mkdir()
    node_exe = node_dir / ("node.exe" if python_runtime._is_windows() else "node")
    node_exe.touch()
    plugin_root = tmp_path / "demo-plugin"
    plugin_root.mkdir()
    entry = plugin_root / "entry.mjs"
    entry.write_text("export default {}\n", encoding="utf-8")

    monkeypatch.setattr(plugin_runtime, "preferred_node", lambda env=None: node_exe.resolve())
    monkeypatch.setattr(plugin_runtime.shutil, "which", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    plugin = PluginDefinition(
        plugin_id="demo-node",
        name="demo-node",
        namespace="demo-node",
        version="0.1.0",
        description="",
        author="test",
        source_format="native",
        root=plugin_root,
        manifest_path=plugin_root / "plugin.json",
        runtime=PluginRuntimeSpec(
            runtime_type="node",
            entrypoint=entry,
            adapter="native",
        ),
    )
    worker = plugin_runtime._PersistentPluginWorker(plugin, storage_root=tmp_path / "storage")
    command, env = worker._command_and_environment()

    assert command[0] == str(node_exe.resolve())
    assert env["PATH"].split(python_runtime.os.pathsep)[0] == str(node_dir.resolve())
