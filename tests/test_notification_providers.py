import asyncio

import pytest

from app import notification_providers


@pytest.fixture(autouse=True)
def isolated_providers(monkeypatch):
    monkeypatch.setattr(notification_providers, "_providers", {})


def test_legacy_provider_receives_session_notification_without_extra_argument():
    received = []

    def legacy(title, message):
        received.append((title, message))

    notification_providers.register_notification_provider("legacy", legacy)
    failures = asyncio.run(notification_providers.notify_user("SugarAgent", "Completed", "session-1"))

    assert failures == []
    assert received == [("SugarAgent", "Completed")]


def test_provider_internal_type_error_is_not_retried_and_other_providers_continue():
    received = []

    def broken(title, message, session_id):
        received.append("broken")
        raise TypeError("provider implementation failed")

    async def modern(title, message, session_id):
        received.append(session_id)

    notification_providers.register_notification_provider("broken", broken)
    notification_providers.register_notification_provider("modern", modern)
    failures = asyncio.run(notification_providers.notify_user("SugarAgent", "Completed", "session-1"))

    assert failures == ["broken: provider implementation failed"]
    assert received == ["broken", "session-1"]


def test_selecting_native_channel_does_not_send_to_other_providers():
    received = []
    notification_providers.register_notification_provider("desktop", lambda title, message: received.append("desktop"))
    notification_providers.register_notification_provider("other", lambda *args: received.append("other"))
    failures = asyncio.run(notification_providers.notify_user("Title", "Body", "s1", provider_ids=("desktop",)))
    assert failures == [] and received == ["desktop"]
    assert asyncio.run(notification_providers.notify_user("Title", "Body", provider_ids=())) == []
    assert received == ["desktop"]


def test_navigation_target_reaches_only_providers_that_accept_it():
    received = []

    def legacy(title, message):
        received.append(("legacy", title, message))

    def modern(title, message, session_id, target=None):
        received.append(("modern", title, message, session_id, target))

    def flexible(title, message, **kwargs):
        received.append(("flexible", kwargs))

    notification_providers.register_notification_provider("legacy", legacy)
    notification_providers.register_notification_provider("modern", modern)
    notification_providers.register_notification_provider("flexible", flexible)
    target = {"kind": "plugin", "plugin_id": "demo", "page_id": "main"}

    failures = asyncio.run(notification_providers.notify_user(
        "SugarAgent", "Completed", "session-1", target=target,
    ))

    assert failures == []
    assert received == [
        ("legacy", "SugarAgent", "Completed"),
        ("modern", "SugarAgent", "Completed", "session-1", target),
        ("flexible", {"target": target}),
    ]


def test_desktop_notifications_plugin_accepts_no_arg_closed_ui_notice(monkeypatch):
    import importlib.util
    from pathlib import Path
    import desktop_notify

    host_path = Path(__file__).resolve().parents[1] / "plugins" / "desktop-notifications" / "host.py"
    spec = importlib.util.spec_from_file_location("desktop_notifications_host_test", host_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    calls = []
    monkeypatch.setattr(desktop_notify, "show_desktop_notification", lambda *args, **kwargs: calls.append((args, kwargs)))
    notification_providers.register_notification_provider("desktop-notifications", module._notify, replace=True)

    failures = asyncio.run(notification_providers.notify_user())

    assert failures == []
    assert calls == [((), {})]
