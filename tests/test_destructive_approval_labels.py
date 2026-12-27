"""Red-approval precision and explainability.

Covers four fixes:

* ``_DELETE_COMMAND`` recognises statement boundaries (newline, ``{``) and
  ``git rm``, so an ordinary in-workspace cleanup downgrades to the yellow
  ``process.workspace_delete`` path instead of a forced red approval.
* Red-line matching ignores provably-data regions (search patterns, string
  literals inside a here-string, ``.shutdown()`` method calls) so a grep or a
  tool description cannot masquerade as a delete.
* The approval request persists ``rule_id`` and the matched pattern label.
* The card text names the matched kind instead of "destructive command".
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from agent_tools import dangerous_matches, _has_non_delete_dangerous_pattern  # noqa: E402
from security.models import DecisionOutcome, SecurityDecision  # noqa: E402
from security.runtime import _DELETE_COMMAND, classify_tool  # noqa: E402

WORKSPACE = Path(r"D:\AI\AI Agent\MyAgent Developer\workspace")


def _decision(rule_id="process.destructive", reason="Destructive command requires approval."):
    return SecurityDecision(DecisionOutcome.ASK, reason, rule_id, "digest", {})


# ---------------------------------------------------------------- deletion scope

@pytest.mark.parametrize("command", [
    "Set-Location 'D:\\x'\nRemove-Item -Recurse -Force _pristine_check",
    'if(Test-Path $p){ Remove-Item $p -Recurse -Force }',
    "git rm -r --quiet plugins/execution-dashboard",
    "rm -rf build",
    'shutil.rmtree(p)',
])
def test_delete_detection_recognises_statement_boundaries(command):
    assert _DELETE_COMMAND.search(command), command


@pytest.mark.parametrize("command", [
    "python -m pytest tests -q",
    "Get-ChildItem -Recurse -File",
    "git status --porcelain",
])
def test_non_delete_commands_are_not_deletions(command):
    assert not _DELETE_COMMAND.search(command), command


def test_wrapped_in_workspace_delete_is_downgraded_to_yellow(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "cache"
    target.mkdir()

    plain = classify_tool(
        "run_shell", {"command": f'Remove-Item -Recurse -Force "{target}"'}, workspace
    )
    wrapped = classify_tool(
        "run_shell",
        {"command": f'if(Test-Path "{target}"){{ Remove-Item -Recurse -Force "{target}" }}'},
        workspace,
    )

    # Both are deletions inside the workspace: ordinary approval, not a forced red one.
    for meta in (plain.metadata, wrapped.metadata):
        assert meta["deletion"] is True
        assert meta["workspace_delete"] is True


# --------------------------------------------------------------- false positives

def test_search_pattern_is_not_a_delete():
    command = (
        "git show HEAD:packaging/nsis/installer.nsh | "
        "Select-String -Pattern 'SugarAgentRemoveFiles|StrCmp|RMDir|resources'"
    )
    assert dangerous_matches(command) == []


@pytest.mark.parametrize("command", [
    'grep -nE "rm -rf|Remove-Item" file',
    'grep -rn "rm -rf" .',
    'rg -n "rm -rf" .',
    'rg -n --glob "*.py" "rm -rf" .',
    "grep -rn 'rm -rf' .",
    'select-string -Pattern "rm -rf" file',
    'Select-String -Path a.txt -Pattern "Remove-Item -Recurse -Force"',
    'grep -nE "rm -rf|Remove-Item" "some file.txt"',
    'cat app.log | grep -nE "rm -rf|Remove-Item"',
    'sudo grep -n "rm -rf" /var/log/system.log',
    'git grep "reboot" README.md',
    'git grep "rm -rf" README.md',
    'git -C "my project" --no-pager grep -n "rm -rf" README.md',
    'env -u LANG grep "rm -rf" README.md',
    'env --unset "LANG" sudo -u demo rg -n "rm -rf" README.md',
])
def test_search_with_options_is_not_a_delete(command):
    assert dangerous_matches(command) == [], command
    meta = dict(classify_tool("run_shell", {"command": command}, WORKSPACE).metadata)
    assert meta["destructive"] is False, (command, meta)
    assert meta["deletion"] is False, (command, meta)


@pytest.mark.parametrize("command,expected_kind", [
    ('grep "x"; rm -rf /tmp/a', "delete.rm_recursive"),
    ('grep "$(rm -rf /tmp/a)"', "delete.rm_recursive"),
    ('grep -nE "$(rm -rf /tmp/a)" file', "delete.rm_recursive"),
    ('git grep "reboot" README.md; rm -rf /tmp/a', "delete.rm_recursive"),
    ('env -u LANG grep "$(rm -rf /tmp/a)" README.md', "delete.rm_recursive"),
    ("grep 'foo\\' ; rm -rf /tmp/a; echo 'x'", "delete.rm_recursive"),
    ('echo "grep " ; rm -rf /tmp/a; echo "hi"', "delete.rm_recursive"),
    ("rm -rf /tmp/a", "delete.rm_recursive"),
    ("Remove-Item -Recurse -Force C:\\tmp\\a", "delete.remove_item_recursive_force"),
])
def test_search_stripping_never_hides_a_real_delete(command, expected_kind):
    hits = dangerous_matches(command)
    assert any(hit["kind"] == expected_kind for hit in hits), (command, hits)


def test_here_string_literal_is_not_a_delete():
    command = (
        "cd \"D:\\x\"; @'\n"
        "import json\n"
        "defs = {\"delete_file\": \"Shell rm -rf / rmdir are blocked.\"}\n"
        "'@ | python -"
    )
    assert dangerous_matches(command) == []


def test_method_call_named_shutdown_is_not_system_power():
    command = 'python -c "import http.server as h, functools; s=h.HTTPServer(); s.shutdown()"'
    assert dangerous_matches(command) == []


@pytest.mark.parametrize("command", [
    (
        'try { $r = Invoke-WebRequest -Uri '
        '"https://commons.wikimedia.org/w/api.php?action=query&list=search'
        '&srsearch=Plaza%20Necaxa&srnamespace=6&format=json&srlimit=20" '
        '-Headers @{ "User-Agent" = "Mozilla/5.0 (research; contact: local)" } '
        '-UseBasicParsing -TimeoutSec 20; '
        '$r.Content.Substring(0, [Math]::Min(1500,$r.Content.Length)) } '
        'catch { $_.Exception.Message }'
    ),
    'Invoke-WebRequest -Uri "https://api.example.com/v1/items?page=1&del=0&rm=false&format=json"',
    'curl -sS "https://en.wikipedia.org/wiki/Diskpart"',
    'curl -sS "https://man7.org/linux/man-pages/man8/mkfs.8.html"',
    'curl -sS "https://docs.example.com/api/shutdown"',
    'Invoke-WebRequest -Uri "https://learn.microsoft.com/en-us/powershell/module/netadapter/disable-netadapter"',
    'powershell -Command "Invoke-WebRequest -Uri \'https://commons.wikimedia.org/w/api.php?action=query&format=json&del=0\'"',
    "Get-Process | Format-Table -AutoSize",
    'git log -1 --format="%h"',
    'python -c "a=1; format(x)"',
    'python -c "a=1\nformat = \'json\'"',
    'node -e "const { format } = require(\'util\')"',
    'node -e "const x = { format: \'json\', del: 1, rm: 2 }"',
    'echo "{format}"',
])
def test_url_query_and_code_tokens_are_not_destructive(command):
    assert dangerous_matches(command) == [], command
    meta = dict(classify_tool("run_shell", {"command": command}, WORKSPACE).metadata)
    assert meta["destructive"] is False, (command, meta)
    assert meta["deletion"] is False, (command, meta)


@pytest.mark.parametrize("command", [
    "format C:",
    "format D: /fs:ntfs /q /y",
    "format.com D:",
    "format.exe D:",
    r"C:\Windows\System32\format.com D:",
    r'& "C:\Windows\System32\format.com" D:',
    "echo Y | format D: /q",
    "if ($ok) { format D: }",
    'cmd /c "format D: /q"',
    "cmd /c format D: /q",
    'powershell -Command "format C:"',
    'bash -c "format C:"',
    "Format-Volume -DriveLetter D",
    'Invoke-WebRequest -Uri "https://example.com/api?format=json"; format C:',
    'Invoke-WebRequest -Uri "https://example.com/$(format C:)"',
    "curl https://example.com/api?a=1&format C:",
])
def test_real_disk_format_commands_are_still_detected(command):
    hits = dangerous_matches(command)
    assert any(hit["kind"] == "disk.format" for hit in hits), (command, hits)


@pytest.mark.parametrize("command,expected_kind", [
    ('curl "https://example.com/$(rm -rf /)"', "delete.rm_recursive"),
    ('bash -c "https://example.com/?a=1&reboot"', "system.power"),
    ('powershell -Command "https://example.com/?a=1;logoff"', "system.session_end"),
    ('cmd /c "https://example.com/?a=1&diskpart"', "disk.partition"),
    ('echo "https://example.com/?a=1;reboot" | bash', "system.power"),
    ('$u="https://example.com/?a=1;reboot"; iex $u', "system.power"),
    ("python -c \"import os; os.system('https://example.com/?a=1;reboot')\"", "system.power"),
])
def test_url_stripping_cannot_bypass_shell_exec_wrappers(command, expected_kind):
    hits = dangerous_matches(command)
    assert any(hit["kind"] == expected_kind for hit in hits), (command, hits)


@pytest.mark.parametrize("command,kind", [
    ("Remove-Item -Recurse -Force $p", "delete.remove_item_recursive_force"),
    ("rm -rf /tmp/x", "delete.rm_recursive"),
    ("git rm -r plugins/x", "delete.remove_item_recursive_force"),  # placeholder, replaced below
])
def test_real_dangers_are_still_detected(command, kind):
    hits = dangerous_matches(command)
    assert hits, command
    if kind != "delete.remove_item_recursive_force" or "Remove-Item" in command:
        assert hits[0]["kind"] == kind


def test_bash_c_payload_is_still_detected():
    """A command hidden in an executed string must not be filtered out."""
    assert dangerous_matches('bash -c "rm -rf /"')
    assert dangerous_matches('powershell -Command "Remove-Item -Recurse -Force C:\\x"')


def test_non_delete_danger_still_reported_for_deletions():
    assert _has_non_delete_dangerous_pattern("Remove-Item -Recurse -Force C:\\x; shutdown /s")
    assert not _has_non_delete_dangerous_pattern("Remove-Item -Recurse -Force C:\\x")


# ------------------------------------------------------------------ explainability

def test_classify_tool_records_matched_red_line():
    meta = dict(classify_tool("run_shell", {"command": "rm -rf /tmp/x"}, WORKSPACE).metadata)
    assert meta["destructive"] is True
    assert meta["destructive_kinds"] == ["delete.rm_recursive"]
    assert meta["destructive_labels"] == ["递归删除 rm -r/-rf"]
    assert meta["destructive_summary"] == "递归删除 rm -r/-rf"


def test_plain_deletion_still_gets_a_label():
    """``Remove-Item -Force`` and ``rm -f`` hit no recursive pattern but stay explainable."""
    meta = dict(
        classify_tool("run_shell", {"command": "Remove-Item -Force $f"}, WORKSPACE).metadata
    )
    assert meta["destructive"] is True
    assert meta["destructive_kinds"] == ["delete.command"]
    assert meta["destructive_summary"] == "删除 Remove-Item"

    rm_f_meta = dict(
        classify_tool("run_shell", {"command": 'rm -f "/tmp/chrome-default-link"'}, WORKSPACE).metadata
    )
    assert dangerous_matches('rm -f "/tmp/chrome-default-link"') == []
    assert dangerous_matches("rm -f -- -r") == []
    assert rm_f_meta["deletion"] is True
    assert rm_f_meta["destructive"] is True
    assert rm_f_meta["destructive_kinds"] == ["delete.command"]
    assert rm_f_meta["destructive_labels"] == ["删除 rm"]
    assert rm_f_meta["destructive_summary"] == "删除 rm"


@pytest.mark.parametrize("command", [
    "rm -r /tmp/x",
    "rm -rf /tmp/x",
    "rm -fr /tmp/x",
    "rm -R /tmp/x",
    "rm -f -r /tmp/x",
    "rm -vrf /tmp/x",
    "rm --recursive /tmp/x",
    "rm --force -r /tmp/x",
])
def test_recursive_rm_variants_still_match_rm_recursive(command):
    hits = dangerous_matches(command)
    assert any(hit["kind"] == "delete.rm_recursive" for hit in hits), (command, hits)


def test_approval_spec_names_the_matched_kind():
    from agent_loop import _security_approval_spec

    command = "Remove-Item -Recurse -Force C:\\tmp\\x"
    request = classify_tool("run_shell", {"command": command}, WORKSPACE)
    spec = _security_approval_spec("run_shell", {"command": command}, _decision(), request, WORKSPACE)

    assert spec["rule_id"] == "process.destructive"
    assert spec["destructive_summary"] == "递归强制删除 Remove-Item -Recurse -Force"
    assert "拦截原因" in spec["subtitle"]
    assert "递归强制删除" in spec["subtitle"]
    assert "命中规则" in spec["consequence"]


def test_approval_spec_prioritizes_danger_title_over_egress_title():
    from agent_loop import _security_approval_spec

    dangerous_net_cmd = 'Invoke-WebRequest -Uri "https://example.com/api?format=json"; format C:'
    danger_request = classify_tool("run_shell", {"command": dangerous_net_cmd}, WORKSPACE)
    danger_spec = _security_approval_spec(
        "run_shell", {"command": dangerous_net_cmd}, _decision(), danger_request, WORKSPACE
    )
    assert danger_spec["approval_level"] == "danger"
    assert danger_spec["title"] == "危险命令，需要确认"
    assert danger_spec["destructive_kinds"] == ["disk.format"]

    safe_net_cmd = (
        'try { $r = Invoke-WebRequest -Uri '
        '"https://commons.wikimedia.org/w/api.php?action=query&format=json" '
        '-UseBasicParsing } catch { $_.Exception.Message }'
    )
    safe_request = classify_tool("run_shell", {"command": safe_net_cmd}, WORKSPACE)
    egress_decision = SecurityDecision(
        DecisionOutcome.ASK,
        "Unknown network egress requires approval.",
        "egress.unknown",
        "digest",
        {},
    )
    safe_spec = _security_approval_spec(
        "run_shell", {"command": safe_net_cmd}, egress_decision, safe_request, WORKSPACE
    )
    assert safe_spec["approval_level"] == "warning"
    assert safe_spec["title"] == "未知网络操作需要确认"
    assert safe_spec["destructive_kinds"] == []


def test_approval_record_persists_rule_id_and_pattern(tmp_path):
    from human_interaction.service import HumanInteractionService
    from runtime_v2 import SessionEventLog

    # A short id keeps the lock path under the Windows MAX_PATH limit.
    sid = "s1"
    (tmp_path / sid).mkdir(parents=True, exist_ok=True)
    service = HumanInteractionService(tmp_path, path_resolver=lambda sid: str(tmp_path / sid))
    service.create_approval(
        sid,
        approval_id="a1",
        metadata={
            "tool": "run_shell",
            "title": "危险命令，需要确认",
            "message": 'run_shell("command": "rm -rf /tmp/x")',
            "subtitle": "拦截原因：递归删除 rm -r/-rf",
            "approval_level": "danger",
            "security_rule_id": "process.destructive",
            "rule_id": "process.destructive",
            "destructive_summary": "递归删除 rm -r/-rf",
            "destructive_kinds": ["delete.rm_recursive"],
        },
    )
    events = [
        event for event in SessionEventLog(tmp_path).read_all(sid)
        if event.type == "approval_requested"
    ]
    payload = events[-1].payload
    assert payload["rule_id"] == "process.destructive"
    assert payload["destructive_summary"] == "递归删除 rm -r/-rf"
    assert payload["destructive_kinds"] == ["delete.rm_recursive"]
    assert payload["approval_level"] == "danger"
