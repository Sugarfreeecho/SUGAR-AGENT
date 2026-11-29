from __future__ import annotations

import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_frontend_applies_runtime_metadata_for_atomic_user_turn() -> None:
    source = (ROOT / "frontend/src/app/modules/sse-handling.js").read_text(encoding="utf-8")

    assert "runtimeEvent.type !== 'message_user'" in source
    assert "runtimeEvent.type !== 'user_turn_committed'" in source
