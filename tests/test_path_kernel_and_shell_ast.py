"""Focused unit tests for the unified path_kernel and AST-backed shell_ast modules."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from path_kernel import (  # noqa: E402
    dedupe_paths,
    file_url_to_local_path,
    is_within,
    prepare_path_literal,
    prune_covered_paths,
    resolve_path,
    targets_hit_protected_delete_tree,
    unsafe_windows_path,
)
from security.shell_ast import (  # noqa: E402
    extract_cd_targets,
    extract_git_subcommand,
    extract_paths_from_code_string,
    find_outside_workspace_tokens,
    is_readonly_shell_command,
    parse_shell_command,
)
from security.models import DecisionOutcome, EgressIntent, PERMISSION_PRESETS, PermissionMode  # noqa: E402
from security.policy import PolicyEngine  # noqa: E402
from security.runtime import authorize_tool, classify_tool  # noqa: E402
from security.shell_analysis import analyze_shell_command  # noqa: E402
from security.store import SecurityStore  # noqa: E402


def test_is_within_rejects_sibling_prefix_collision(tmp_path):
    ws = tmp_path / "work"
    sibling = tmp_path / "work_evil" / "file.txt"
    child = ws / "sub" / "file.txt"
    ws.mkdir()
    sibling.parent.mkdir()
    child.parent.mkdir(parents=True)

    assert is_within(child, ws, resolve=True) is True
    assert is_within(ws, ws, resolve=True) is True
    assert is_within(sibling, ws, resolve=True) is False


def test_path_kernel_dedupe_and_prune(tmp_path):
    root = tmp_path / "root"
    child = root / "a" / "b"
    other = tmp_path / "other"
    for d in (root, child, other):
        d.mkdir(parents=True, exist_ok=True)

    deduped = dedupe_paths([child, root, child])
    assert len(deduped) == 2

    pruned = prune_covered_paths([child, other, root])
    assert pruned == [root.resolve(), other.resolve()] or set(pruned) == {root.resolve(), other.resolve()}
    assert child.resolve() not in pruned


def test_file_url_and_prepare_literal():
    assert file_url_to_local_path("file:///D:/a%20b/c.txt") == "D:/a b/c.txt"
    assert file_url_to_local_path("file://server/share/x.txt") == r"\\server\share\x.txt"
    assert file_url_to_local_path("file://localhost/etc/hosts") == "/etc/hosts"
    assert file_url_to_local_path("https://example.com/a") is None
    assert prepare_path_literal(r"D:\foo\bar") == r"D:\foo\bar"
    assert prepare_path_literal(r"\\server\share\x") == r"\\server\share\x"
    assert prepare_path_literal("///a\\\\b//c") == "/a/b/c"


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific unsafe path checks")
def test_unsafe_windows_path_detects_device_ads_and_reserved():
    assert unsafe_windows_path(Path(r"\\?\C:\Windows\win.ini")) is True
    assert unsafe_windows_path(Path(r"C:\ws\file.txt:hidden")) is True
    assert unsafe_windows_path(Path(r"C:\ws\CON.txt")) is True
    assert unsafe_windows_path(Path(r"C:\ws\normal.txt")) is False


def test_protected_delete_tree_nested_app_bundle_exemption():
    ws = "/Applications/SugarAgent.app/Contents/Resources/runtime/workspace"
    assert targets_hit_protected_delete_tree([f"{ws}/tmp/cache"], safe_roots=[ws]) is False
    assert targets_hit_protected_delete_tree([ws], safe_roots=[ws]) is True
    assert targets_hit_protected_delete_tree(["/Applications/Other.app"], safe_roots=[ws]) is True
    assert targets_hit_protected_delete_tree(["/etc/hosts"], safe_roots=[ws]) is True


def test_shell_ast_parses_pwsh_and_bash_constructs():
    ps = parse_shell_command('cd "sub"; $f = "C:\\Windows\\win.ini"; Get-Content $f 2>$null')
    assert ps.dialect == "pwsh"
    assert ps.has_syntax_error is False
    assert extract_cd_targets(ps) == ["sub"]
    assert any(a.name == "$f" and a.value == r"C:\Windows\win.ini" for a in ps.assignments)

    sh = parse_shell_command("FOO=1 git -C /outside/repo status | head -n 5")
    assert sh.dialect == "bash"
    assert sh.has_syntax_error is False
    git_cmd = sh.commands[0]
    sub, _rest, targets = extract_git_subcommand(git_cmd.args)
    assert sub == "status"
    assert "/outside/repo" in targets


def test_shell_ast_python_ast_extracts_home_env_and_literals():
    code_home = "from pathlib import Path\np = Path.home() / '.ssh' / 'id_rsa'"
    assert os.path.expanduser("~") in extract_paths_from_code_string(code_home, language="python")

    code_trav = 'open("../../secret.txt").read()'
    assert "../../secret.txt" in extract_paths_from_code_string(
        code_trav, language="python", include_relative_traversal=True
    )

    code_safe = 'import json\ndata = json.loads(\'{"a": 1}\')\nprint(data)'
    assert extract_paths_from_code_string(code_safe, language="python", include_relative_traversal=True) == []


@pytest.mark.parametrize("interpreter", ["python -c", "node -e"])
def test_inline_code_checks_absolute_paths_against_workspace(tmp_path, interpreter):
    ws = tmp_path / "workspace with spaces"
    ws.mkdir()
    inside = (ws / "report.txt").as_posix()
    outside = (tmp_path / "other files" / "report.txt").as_posix()
    command = f'{interpreter} "parts = \'a/b\'.split(\'/\'); files = [\'{inside}\', \'https://example.org/a\', \'{outside}\']"'

    assert find_outside_workspace_tokens(command, ws) == [outside]


def test_inline_code_distinguishes_root_paths_from_separators():
    assert extract_paths_from_code_string("'/'.join('a/b'.split('/'))", language="python") == []
    assert extract_paths_from_code_string("os.listdir('/')[0].split('/')", language="python") == ["/"]
    assert extract_paths_from_code_string("fs.readdirSync('/')[0].split('/')", language="node") == ["/"]


def test_shell_ast_readonly_rejects_write_flags_and_scriptblocks():
    assert is_readonly_shell_command("Get-ChildItem app | Select-Object Name 2>$null") is True
    assert is_readonly_shell_command("git status -- app/security/policy.py", allow_git_readonly=True) is True
    assert is_readonly_shell_command("rg --pre=evil.bat foo app", allow_git_readonly=True) is False
    assert is_readonly_shell_command("git diff --output=out.txt", allow_git_readonly=True) is False
    assert is_readonly_shell_command("Get-ChildItem app | ForEach-Object { Remove-Item $_ }") is False
    assert is_readonly_shell_command("cat a.txt > b.txt") is False


def test_resolve_path_virtual_root_vs_posix_root(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    assert resolve_path("/foo/bar", ws, virtual_root=True, platform_name="Windows") == (ws / "foo" / "bar").resolve()
    assert resolve_path("/", ws, virtual_root=True, platform_name="Windows") == ws.resolve()
    assert resolve_path("/outside", ws, virtual_root=False, platform_name="Linux") != (ws / "outside").resolve()
    assert find_outside_workspace_tokens("cat /etc/passwd", ws, platform_name="Linux") == ["/etc/passwd"]


@pytest.mark.skipif(os.name == "nt", reason="Colon is a valid POSIX filename character")
def test_posix_drive_like_filename_is_relative_to_session(tmp_path):
    ws = tmp_path / "workspace"
    assert resolve_path("a:b.log", ws) == ws / "a:b.log"
    assert resolve_path("a:b.log", ws, base=ws / "sub") == ws / "sub" / "a:b.log"


@pytest.mark.parametrize("paths", [
    '"a,b.txt", "../other file.txt"',
    '@("a,b.txt", "../other file.txt")',
    '("a,b.txt", "../other file.txt")',
])
def test_pwsh_path_lists_preserve_quoted_commas_and_each_target(tmp_path, paths):
    cmd = f"Get-Content -LiteralPath {paths}"
    args = parse_shell_command(cmd).commands[0].args
    assert [arg.value for arg in args] == ["-LiteralPath", "a,b.txt", "../other file.txt"]
    assert find_outside_workspace_tokens(cmd, tmp_path) == ["../other file.txt"]


def test_pwsh_protected_second_target_still_needs_forced_approval(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    ws.mkdir()
    # Use a synthetic home instead of making the test depend on system folders.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    command = f'Remove-Item -LiteralPath "temp.txt", "{home}"'
    req = classify_tool("run_shell", {"command": command}, ws)
    assert req.metadata["external_workspace"]
    assert [Path(p) for p in req.metadata["deletion_targets"]] == [ws / "temp.txt", home]
    for mode in (PermissionMode.ASK_FOR_APPROVAL, PermissionMode.FULL_ACCESS):
        decision = PolicyEngine(ws).decide(req, PERMISSION_PRESETS[mode])
        assert decision.rule_id == "process.destructive"


@pytest.mark.parametrize("workdir", ["", "sub"])
def test_delete_target_follows_each_cd_once(tmp_path, workdir):
    (tmp_path / workdir / "output").mkdir(parents=True)
    req = classify_tool(
        "run_shell", {"command": "cd output; Remove-Item temp.txt", "workdir": workdir}, tmp_path,
    )
    assert req.metadata["workspace_delete"]
    assert [Path(p) for p in req.metadata["deletion_targets"]] == [tmp_path / workdir / "output" / "temp.txt"]


@pytest.mark.parametrize("command", [
    'Write-Output (Get-Content "../notes.txt")',
    'Write-Output "$(Get-Content ../notes.txt)"',
    'Get-Content (Join-Path "../notes.txt" "part")',
    'Write-Output (Get-Item (Join-Path "../notes.txt" "part"))',
])
def test_pwsh_nested_commands_have_their_own_path_checks(tmp_path, command):
    parsed = parse_shell_command(command)
    assert any(c.in_nested_block for c in parsed.commands)
    assert not is_readonly_shell_command(parsed)
    assert find_outside_workspace_tokens(command, tmp_path) == ["../notes.txt"]


@pytest.mark.parametrize(("dialect", "command"), [
    ("pwsh", 'Get-Location; "hello" > "../notes.txt"'),
    ("pwsh", '$x = "hello" > "../notes.txt"'),
    ("pwsh", 'Set-Location sub > "../notes.txt"'),
    ("bash", "> ../notes.txt"),
    ("bash", "pwd; > ../notes.txt"),
    ("bash", "(echo hi) > ../notes.txt"),
    ("bash", "{ echo hi; } > ../notes.txt"),
    ("bash", "cd sub > ../notes.txt"),
    ("bash", "cat > ../notes.txt input.txt"),
    ("bash", "echo hi | cat > ../notes.txt"),
])
def test_redirects_use_the_directory_before_the_statement(tmp_path, dialect, command):
    # Select the shell grammar without changing the filesystem semantics of tmp_path.
    parsed = parse_shell_command(command, shell_kind=dialect)
    assert parsed.dialect == dialect
    assert not is_readonly_shell_command(parsed)
    outside = find_outside_workspace_tokens(parsed, tmp_path)
    assert [(tmp_path / item).resolve() for item in outside] == [tmp_path.parent / "notes.txt"]
    req = classify_tool("run_shell", {"command": command}, tmp_path)
    assert req.metadata["external_workspace"]


def test_local_redirects_and_nested_reads_stay_inside_the_workspace(tmp_path):
    for cmd in [
        'Get-Location; "hello" > notes.txt',
        'Get-Content (Join-Path "sub" "notes.txt")',
        'Get-Content "a,b.txt", "sub/notes.txt"',
    ]:
        assert not find_outside_workspace_tokens(cmd, tmp_path)
    assert is_readonly_shell_command("Get-Content notes.txt 2>$null")
    assert is_readonly_shell_command(parse_shell_command("cat notes.txt 2>&1", shell_kind="bash"))


@pytest.mark.parametrize("command", [
    'Write-Output ok; [System.Net.WebClient]::new().DownloadString("https://example.com/notes")',
    '$x = (New-Object System.Net.WebClient).DownloadString("https://example.com/notes"); Write-Output $x',
])
def test_pwsh_method_calls_are_analyzed_alongside_commands(tmp_path, command):
    analysis = analyze_shell_command(command)
    assert analysis.intent == EgressIntent.UNKNOWN
    assert analysis.confidence == "low"
    assert [d.host for d in analysis.destinations] == ["example.com"]
    req = classify_tool("run_shell", {"command": command}, tmp_path)
    decision = PolicyEngine(tmp_path).decide(req, PERMISSION_PRESETS[PermissionMode.ASK_FOR_APPROVAL])
    assert decision.rule_id == "process.network.unknown"


def test_pwsh_local_text_and_nested_pipeline_are_not_double_counted():
    assert analyze_shell_command('Write-Output "https://example.com"').intent == EgressIntent.NONE
    assert analyze_shell_command("Get-Location; $name.ToUpper()").intent == EgressIntent.NONE
    parsed = parse_shell_command("Get-ChildItem | ForEach-Object { Get-Content $_ }")
    assert [c.executable for c in parsed.commands] == ["get-childitem", "foreach-object", "get-content"]


def test_pwsh_network_method_with_dynamic_destination_is_not_a_local_read():
    analysis = analyze_shell_command('Get-Location; [System.Net.WebClient]::new().DownloadString($url)')
    assert analysis.intent == EgressIntent.UNKNOWN
    assert analysis.unknown_target


def test_classification_reuses_a_single_tree(tmp_path, monkeypatch):
    from security import shell_ast

    parsed = []
    parse = shell_ast._parse_with_dialect

    def record_parse(src, dialect):
        parsed.append(src)
        return parse(src, dialect)

    monkeypatch.setattr(shell_ast, "_parse_with_dialect", record_parse)
    command = "git -C ../other status app/security/policy.py"
    req = classify_tool("run_shell", {"command": command}, tmp_path)
    assert not req.metadata["external_workspace"]
    assert not req.metadata["policy_change"]
    assert parsed == [command.encode()]


@pytest.mark.parametrize("command", [
    "rg -f ../patterns.txt .",
    "grep --file ../patterns.txt input.txt",
    "sed -f ../patterns.txt input.txt",
    "rg -f../patterns.txt .",
    "rg --file=../patterns.txt .",
    "rg -F literal ../patterns.txt",
    "rg --regexp=word ../patterns.txt",
    "grep --regexp=word ../patterns.txt",
    "rg -e word ../patterns.txt",
    "rg --glob '*.txt' word ../patterns.txt",
])
def test_search_file_operands_are_not_patterns(tmp_path, command):
    assert find_outside_workspace_tokens(command, tmp_path) == ["../patterns.txt"]


def test_search_patterns_are_still_data(tmp_path):
    for command in ("rg -e ../pattern .", "rg --regexp=../pattern .", "rg --glob '*.txt' ../pattern ."):
        assert find_outside_workspace_tokens(command, tmp_path) == []


@pytest.mark.parametrize("command", ["pwd", "git status", "git -C ../other status"])
def test_explicit_external_workdir_requires_approval_even_with_readonly_git(tmp_path, monkeypatch, command):
    ws, other = tmp_path / "workspace", tmp_path / "other"
    ws.mkdir()
    other.mkdir()
    store = SecurityStore(tmp_path / "security.db")
    store.set_global_permission_mode("ask_for_approval")
    monkeypatch.setattr("security.runtime.security_store", lambda: store)
    monkeypatch.setenv("SECURITY_ENABLED", "1")
    req, decision, _ = authorize_tool(
        session_id="workdir-test", tool_name="run_shell", workspace=ws,
        arguments={"command": command, "workdir": "../other"},
    )
    assert req.metadata["external_workspace"]
    assert decision.outcome == DecisionOutcome.ASK
    assert decision.rule_id == "process.external"
    assert [Path(p) for p in decision.constraints["required_dirs"]] == [other]
