import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_host_site_dir_defaults_to_config_python_site(tmp_path, monkeypatch):
    from host_site import host_site_dir

    monkeypatch.delenv("AGENT_HOST_SITE_DIR", raising=False)
    assert host_site_dir(tmp_path) == tmp_path.resolve() / ".config" / "python-site"


def test_host_site_dir_honours_env_override(tmp_path, monkeypatch):
    from host_site import host_site_dir

    override = tmp_path / "custom-site"
    monkeypatch.setenv("AGENT_HOST_SITE_DIR", str(override))
    assert host_site_dir(tmp_path) == override.resolve()


def test_ensure_host_site_on_path_is_idempotent_and_importable(tmp_path, monkeypatch):
    from host_site import ensure_host_site_on_path, host_site_dir

    monkeypatch.delenv("AGENT_HOST_SITE_DIR", raising=False)
    package = tmp_path / ".config" / "python-site" / "owner_extra_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")

    directory = ensure_host_site_on_path(tmp_path)
    ensure_host_site_on_path(tmp_path)

    assert directory.is_dir()
    matches = [
        item for item in sys.path
        if Path(item or ".").resolve() == directory
    ]
    assert len(matches) == 1

    import importlib

    module = importlib.import_module("owner_extra_pkg")
    assert module.VALUE == 42
    sys.path[:] = [item for item in sys.path if Path(item or ".").resolve() != host_site_dir(tmp_path)]
    sys.modules.pop("owner_extra_pkg", None)


def test_in_process_plugin_dependencies_land_in_host_site(tmp_path, monkeypatch):
    from plugins import PluginInstaller

    host_site = tmp_path / "host-site"
    monkeypatch.setenv("AGENT_HOST_SITE_DIR", str(host_site))

    source = tmp_path / "source"
    manifest = {
        "schema_version": 1,
        "id": "demo.host",
        "name": "Host Demo",
        "version": "1.0.0",
        "dependencies": {"python": {"packages": ["demo-extra>=1"]}},
    }
    (source / ".myagent-plugin").mkdir(parents=True)
    (source / ".myagent-plugin" / "plugin.json").write_text(
        json.dumps(manifest, indent=2),
        encoding="utf-8",
    )
    (source / "plugin.py").write_text("plugin = object()\n", encoding="utf-8")

    calls = []

    def runner(command, cwd, timeout):
        calls.append(list(command))
        return subprocess.CompletedProcess(list(command), 0, "", "")

    installer = PluginInstaller([tmp_path / "installed"], runner=runner)
    installer.install(source)
    result = installer.install_dependencies("demo.host")

    assert [item["type"] for item in result["operations"]] == ["python_host_packages"]
    assert result["operations"][0]["target"] == str(host_site)
    pip_call = next(command for command in calls if command[1:3] == ["-m", "pip"])
    assert "--target" in pip_call
    assert str(host_site) in pip_call
    assert not (tmp_path / "installed" / "demo.host" / ".myagent-runtime").exists()
