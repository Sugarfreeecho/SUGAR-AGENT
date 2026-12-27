"""Guards for desktop runtime dependency manifests.

croniter and tzdata are imported by app/session_control/scheduling.py at
runtime. If they are missing from packaging/requirements.desktop.txt the
packaged runtime drops them from runtime-manifest.json and cron triggers fail
with ModuleNotFoundError after installing/upgrading.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_REQUIREMENTS = ROOT / "packaging" / "requirements.desktop.txt"
APP_REQUIREMENTS = ROOT / "app" / "requirements.txt"
PREPARE_SCRIPTS = [
    ROOT / "packaging" / "scripts" / "prepare-payload.mjs",
    ROOT / "packaging" / "scripts" / "prepare-payload-macos.mjs",
]


def _requirement_lines(path):
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            lines.append(line)
    return lines


def _by_name(lines):
    result = {}
    for line in lines:
        match = re.match(r"^([A-Za-z0-9._-]+)(.*)$", line)
        assert match, line
        name = match.group(1).lower().replace("_", "-")
        result[name] = line
    return result


def test_desktop_requirements_include_scheduler_dependencies():
    requirements = _by_name(_requirement_lines(DESKTOP_REQUIREMENTS))
    assert requirements.get("croniter") == "croniter==6.0.0"
    assert requirements.get("tzdata") == "tzdata>=2025.2"


def test_scheduler_dependency_constraints_match_app_requirements():
    app = _by_name(_requirement_lines(APP_REQUIREMENTS))
    desktop = _by_name(_requirement_lines(DESKTOP_REQUIREMENTS))
    for name in ("croniter", "tzdata"):
        assert name in app, f"{name} missing from app/requirements.txt"
        assert desktop.get(name) == app[name]


def test_prepare_payload_self_checks_import_scheduler_dependencies():
    for script in PREPARE_SCRIPTS:
        text = script.read_text(encoding="utf-8")
        assert '"croniter"' in text, script.name
        assert '"tzdata"' in text, script.name
