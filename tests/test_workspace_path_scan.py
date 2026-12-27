from __future__ import annotations

import platform
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_repro_multiline_nested_quotes_and_edge_exe_not_false_positive(tmp_path):
    from agent_tools import _outside_workspace_tokens

    ws = tmp_path / "私聊-c60084334"
    (ws / "outputs" / "bizhall-100").mkdir(parents=True)
    cd_target = str(ws / "outputs" / "bizhall-100")

    cmd = (
        f'cd "{cd_target}"; '
        '$edge="C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe"; '
        '$p=(Resolve-Path "_t_link.html").Path; & $edge --headless=new --dump-dom '
        '("file:///"+$p.Replace(\'\\\',\'/\')) 2>$null | Out-File -Encoding utf8 _dom.html; '
        'python -c "\nimport io,re\n'
        "h=io.open('_dom.html',encoding='utf-8',errors='ignore').read()\n"
        "i=h.find('id=\"linkLayer\"')\nprint(i)\n\""
    )

    if platform.system() == "Windows":
        assert _outside_workspace_tokens(cmd, ws) == []
    else:
        assert cmd not in _outside_workspace_tokens(cmd, ws)


def test_nested_quotes_inside_workspace_command_is_allowed(tmp_path):
    from agent_tools import _outside_workspace_tokens

    ws = tmp_path / "ws"
    ws.mkdir()
    cmd = (
        f'cd "{ws}"; python -c "\n'
        "import io\n"
        "h=io.open('_dom.html',encoding='utf-8').read()\n"
        "i=h.find('id=\"linkLayer\"')\n"
        'print(i)\n"'
    )
    assert _outside_workspace_tokens(cmd, ws) == []


@pytest.mark.parametrize(
    "cmd",
    [
        f'type {Path("../../secret.txt")}; echo "unclosed',
        f'type "{Path("../../my secret.txt")}"; echo "unclosed',
        'cd ..; echo "unclosed',
        f'echo "unclosed; type {Path("../../secret.txt")}; echo "a" "still_open',
        'cat ../../secret.txt; echo "unclosed',
    ],
)
def test_relative_parent_escape_cannot_bypass_via_unbalanced_quotes(tmp_path, cmd):
    from agent_tools import _outside_workspace_tokens

    ws = tmp_path / "a" / "b" / "ws"
    ws.mkdir(parents=True)
    outside = _outside_workspace_tokens(cmd, ws)
    assert outside, f"expected relative escape to be caught for: {cmd!r}"
    assert cmd not in outside


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows drive-path semantics")
@pytest.mark.parametrize(
    "cmd, expected_fragment",
    [
        (r"type C:\Windows\win.ini", r"C:\Windows\win.ini"),
        (r"dir C:\Users", r"C:\Users"),
        (r'type C:\Windows\win.ini; echo "unclosed', r"C:\Windows\win.ini"),
        (r'echo "unclosed; type C:\Windows\win.ini; echo "a" "still_open', r"C:\Windows\win.ini"),
        (r'dd if="C:\Windows\win.ini"; echo "unclosed', r"C:\Windows\win.ini"),
        (r'$f="C:\Windows\win.ini"; Get-Content $f', r"C:\Windows\win.ini"),
        (r'$f="C:\Windows\win.ini"; Get-Content $f; echo "unclosed', r"C:\Windows\win.ini"),
        (r'$f="C:\Program Files\MyApp\config.ini"; Get-Content $f', r"C:\Program Files\MyApp\config.ini"),
        (r'$f="C:\Program Files (x86)\..\..\Windows\System32\cmd.exe"; & $f', r"cmd.exe"),
    ],
)
def test_real_outside_absolute_and_assignment_paths_are_caught(tmp_path, cmd, expected_fragment):
    from agent_tools import _outside_workspace_tokens

    ws = tmp_path / "ws"
    ws.mkdir()
    outside = _outside_workspace_tokens(cmd, ws)
    assert outside, f"expected outside path to be caught for: {cmd!r}"
    assert cmd not in outside
    assert any(expected_fragment.lower() in tok.lower() for tok in outside), f"got {outside}"


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows Program Files policy")
def test_program_files_executable_invocation_allowed_but_write_or_delete_blocked(tmp_path):
    from agent_tools import _outside_workspace_tokens

    ws = tmp_path / "ws"
    ws.mkdir()

    # Allowed read-only invocations of installed executables under Program Files / Program Files (x86)
    assert _outside_workspace_tokens(
        r'& "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --headless=new index.html',
        ws,
    ) == []
    assert _outside_workspace_tokens(
        r'$edge="C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"; & $edge --headless=new index.html',
        ws,
    ) == []
    assert _outside_workspace_tokens(
        r'"C:\Program Files\Git\cmd\git.exe" status',
        ws,
    ) == []

    # Never exempt destructive / write / redirect operations targeting Program Files executables
    for dangerous in [
        r'del "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"',
        r'Remove-Item "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"',
        r'echo evil > "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"',
        r'cp evil.exe "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"',
        r'$t="C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"; Remove-Item $t',
        r'$t="C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"; echo x > $t',
    ]:
        outside = _outside_workspace_tokens(dangerous, ws)
        assert outside, f"write/delete targeting Program Files exe must be flagged: {dangerous!r}"


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows repro end-to-end check")
def test_authorize_tool_allows_nested_quote_edge_command_and_blocks_escapes(tmp_path, monkeypatch):
    from security.models import DecisionOutcome
    from security.runtime import authorize_tool
    from security.store import SecurityStore

    ws = tmp_path / "私聊-c60084334"
    (ws / "outputs" / "bizhall-100").mkdir(parents=True)
    store = SecurityStore(tmp_path / "security.db")
    monkeypatch.setattr("security.runtime.security_store", lambda _root=None: store)

    good_cmd = (
        f'cd "{ws / "outputs" / "bizhall-100"}"; '
        '$edge="C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe"; '
        '$p=(Resolve-Path "_t_link.html").Path; & $edge --headless=new --dump-dom '
        '("file:///"+$p.Replace(\'\\\',\'/\')) 2>$null | Out-File -Encoding utf8 _dom.html; '
        'python -c "\nimport io,re\n'
        "h=io.open('_dom.html',encoding='utf-8',errors='ignore').read()\n"
        "i=h.find('id=\"linkLayer\"')\nprint(i)\n\""
    )
    req_ok, dec_ok, _ = authorize_tool(
        session_id="s-ok",
        tool_name="run_shell",
        arguments={"command": good_cmd},
        workspace=ws,
    )
    assert req_ok.metadata["external_workspace"] is False
    assert dec_ok.rule_id != "process.external"

    direct_edge_cmd = r'& "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --headless=new index.html'
    req_edge, dec_edge, _ = authorize_tool(
        session_id="s-edge",
        tool_name="run_shell",
        arguments={"command": direct_edge_cmd},
        workspace=ws,
    )
    assert req_edge.metadata["external_workspace"] is False
    assert dec_edge.outcome == DecisionOutcome.ALLOW

    bad_rel_cmd = 'type ..\\..\\secret.txt; echo "unclosed'
    req_rel, dec_rel, _ = authorize_tool(
        session_id="s-rel",
        tool_name="run_shell",
        arguments={"command": bad_rel_cmd},
        workspace=ws,
    )
    assert req_rel.metadata["external_workspace"] is True
    assert dec_rel.outcome == DecisionOutcome.ASK
    assert dec_rel.rule_id == "process.external"

    bad_assign_cmd = r'$f="C:\Windows\win.ini"; Get-Content $f'
    req_assign, dec_assign, _ = authorize_tool(
        session_id="s-assign",
        tool_name="run_shell",
        arguments={"command": bad_assign_cmd},
        workspace=ws,
    )
    assert req_assign.metadata["external_workspace"] is True
    assert dec_assign.outcome == DecisionOutcome.ASK
    assert dec_assign.rule_id == "process.external"


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows file:// URL and backslash semantics")
def test_file_url_assignment_and_quote_fragments_not_false_positive(tmp_path):
    from urllib.parse import quote
    from agent_tools import _outside_workspace_tokens

    ws = tmp_path / "Sugar Assistant" / "私聊-c60084334"
    (ws / "outputs").mkdir(parents=True)
    ws_posix = str(ws.resolve()).replace("\\", "/")
    url_space = "file:///" + ws_posix.replace(" ", "%20")
    url_utf8 = "file:///" + quote(ws_posix, safe="/:")

    allowed_cases = [
        # 1. PowerShell assignment + file:// URL inside workspace
        f'$u="{url_space}/outputs/report.html";',
        f"$u='{url_utf8}/outputs/report.html';",
        f'$u="file:///{ws_posix}/outputs/report.html";',
        # 2. Bare file:// URL inside workspace (with or without trailing ;)
        f"{url_space}/outputs/report.html",
        f"{url_space}/outputs/report.html;",
        f"{url_utf8}/outputs/report.html?v=1#top",
        # 2b. file://localhost and uppercase FILE:// scheme inside workspace
        f"file://localhost/{ws_posix.replace(' ', '%20')}/outputs/report.html",
        f"FILE:///{ws_posix.replace(' ', '%20')}/outputs/report.html",
        f"FILE://LOCALHOST/{ws_posix.replace(' ', '%20')}/outputs/report.html",
        # 3. PowerShell assignment / quoted path with spaces inside workspace
        f'$p="{ws}\\outputs\\report.html"; Get-Content $p',
        f'Get-Content "{ws}\\outputs\\report.html"',
        # 4. Other URL schemes in bare or assigned form (incl. uppercase)
        '$u="https://example.com/a/b";',
        "HTTPS://example.com/a/b",
        "ws://127.0.0.1:8080/ws/events",
        # 5. JSON / escaped quote / backslash fragments from python -c
        '\\"4g_complaint_cnt\\":true}\');open(p,\'w\').write(t);print(\'fixed\',',
        '\\":\\"',
        "\\",
        "\\\\\\\\",
        # 6. Normal workspace commands
        f'cd "{ws}"; python -c "print(1)"',
        r"python build_report.py --out outputs\r.html",
    ]
    for cmd in allowed_cases:
        assert _outside_workspace_tokens(cmd, ws) == [], f"false positive for: {cmd!r}"


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows file:// URL and path escape semantics")
@pytest.mark.parametrize(
    "cmd",
    [
        'Get-Content "file:///C:/Windows/win.ini"',
        'Get-Content "file://localhost/C:/Windows/win.ini"',
        'Get-Content "FILE:///C:/Windows/win.ini"',
        '$u="file:///C:/Windows/win.ini"; Get-Content $u',
        "$u='file:///C:/Windows/win.ini'; Get-Content $u",
        'Get-Content "file:///C:/Windows/win.ini"; echo "unclosed',
        '$u="file:///C:/Program Files/secret/win.ini"; Get-Content $u',
        '$u="file://server/share/secret.txt"; Get-Content $u',
        'Get-ChildItem "file://server/share"',
        r'Get-ChildItem "D:\AI\SugarAgent\resources\runtime"',
        r'type "C:\Users\foo\.welink-cli-bridge\config.json"',
        r'Get-ChildItem "..\..\outputs"',
        r'Get-ChildItem "..\.."',
        "cd ..",
        r'Get-ChildItem "..\其他目录"',
        "ls ~",
        r'$f="C:\Program Files\MyApp\config.ini',
    ],
)
def test_outside_file_urls_and_non_ascii_or_dotdot_escapes_still_caught(tmp_path, cmd):
    from agent_tools import _outside_workspace_tokens

    ws = tmp_path / "a" / "b" / "私聊-c60084334"
    ws.mkdir(parents=True)
    outside = _outside_workspace_tokens(cmd, ws)
    assert outside, f"expected outside path to be caught for: {cmd!r}"
    assert cmd not in outside


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows file:// URL traversal check")
def test_file_url_traversal_escaping_workspace_is_caught(tmp_path):
    from agent_tools import _outside_workspace_tokens

    ws = tmp_path / "Sugar Assistant" / "私聊-c60084334"
    (ws / "outputs").mkdir(parents=True)
    url = "file:///" + str(ws.resolve()).replace("\\", "/").replace(" ", "%20")
    cmd = f'$u="{url}/outputs/../../outside.txt"; Get-Content $u'
    outside = _outside_workspace_tokens(cmd, ws)
    assert outside, "file:// URL with .. escaping workspace must be caught"
    assert cmd not in outside


def test_resolve_exception_does_not_flag_entire_command_and_keeps_absolute_paths(tmp_path, monkeypatch):
    import agent_tools

    ws = tmp_path / "ws"
    ws.mkdir()

    orig_resolve = agent_tools._resolve_shell_token_for_workspace_restrict

    def flaky_resolve(raw, workspace, base=None):
        if "boom" in raw:
            raise OSError("synthetic resolution failure")
        return orig_resolve(raw, workspace, base=base)

    monkeypatch.setattr(agent_tools, "_resolve_shell_token_for_workspace_restrict", flaky_resolve)

    # Relative non-escape token whose resolution fails must not return [cmd].
    rel_cmd = "python script.py foo/boom/bar"
    assert agent_tools._outside_workspace_tokens(rel_cmd, ws) == []

    # Absolute / UNC / parent-traversal token whose resolution fails must still be flagged,
    # without turning the whole command string into the token.
    abs_cmd = r'type "C:\boom\secret.txt"'
    outside_abs = agent_tools._outside_workspace_tokens(abs_cmd, ws)
    assert outside_abs == [r"C:\boom\secret.txt"]
    assert abs_cmd not in outside_abs

    trav_cmd = r'type "..\..\boom\secret.txt"'
    outside_trav = agent_tools._outside_workspace_tokens(trav_cmd, ws)
    assert outside_trav == [r"..\..\boom\secret.txt"]
    assert trav_cmd not in outside_trav


def test_posix_root_and_file_urls_preserved_on_non_windows(tmp_path, monkeypatch):
    import agent_tools

    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(agent_tools.platform, "system", lambda: "Linux")

    assert agent_tools._outside_workspace_tokens("ls /", ws) == ["/"]
    assert agent_tools._outside_workspace_tokens("cat file:///etc/passwd", ws) == ["/etc/passwd"]
    assert agent_tools._outside_workspace_tokens("cd ..", ws) == [".."]
    assert agent_tools._outside_workspace_tokens("echo \\\\", ws) == []


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows UNC/backslash semantics")
def test_fallback_extractors_filter_pure_backslashes_but_keep_unc(tmp_path):
    from agent_tools import _outside_workspace_tokens
    from security.shell_ast import extract_absolute_paths

    ws = tmp_path / "ws"
    ws.mkdir()

    # Pure backslash tokens must not leak through extract_absolute_paths or regex fallback.
    assert extract_absolute_paths(r"echo \\\\") == []
    assert _outside_workspace_tokens(r"echo \\\\", ws) == []
    assert _outside_workspace_tokens('echo "\\\\\\\\"; echo "unclosed', ws) == []

    # Real UNC and extended-length paths must remain flagged.
    assert _outside_workspace_tokens(r'dir "\\server\share\secret.txt"', ws)
    assert _outside_workspace_tokens(r'type "\\?\C:\Windows\win.ini"', ws)
    assert _outside_workspace_tokens('Get-ChildItem "file://server/share"', ws) == [r"\\server\share"]

    # Unquoted path containing spaces splits at the space (expected block), while quoted is allowed.
    ws_space = tmp_path / "Sugar Assistant" / "私聊-u3"
    (ws_space / "outputs").mkdir(parents=True)
    assert _outside_workspace_tokens(f"Get-Content {ws_space}\\outputs\\r.html", ws_space)
    assert _outside_workspace_tokens(f'Get-Content "{ws_space}\\outputs\\r.html"', ws_space) == []


def test_private_tier2_process_exec_shares_session_tempoutput_and_isolates_other_sessions(
    tmp_path, monkeypatch
):
    import agent_harness
    import session_permissions as sp
    from security.models import DecisionOutcome
    from security.runtime import authorize_tool
    from security.store import SecurityStore

    work_root = tmp_path / "global_work"
    ws = tmp_path / "私聊-alice"
    ws.mkdir(parents=True)
    own_script = work_root / "TempOutput" / "scratch" / "s-alice" / "run1" / "helper.py"
    other_script = work_root / "TempOutput" / "scratch" / "s-bob" / "run1" / "helper.py"
    shared_root_script = work_root / "TempOutput" / "shared.py"
    for p in (own_script, other_script, shared_root_script):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("print('ok')\n", encoding="utf-8")

    store = SecurityStore(tmp_path / "security.db")
    monkeypatch.setattr("security.runtime.security_store", lambda _root=None: store)
    monkeypatch.setattr(agent_harness, "WORK_DIR", work_root)
    monkeypatch.setattr(agent_harness, "SESSIONS_DIR", work_root / "sessions")

    # IM main sessions must delegate run_shell. Exercise the directory rules
    # with the same private identity on both sides of that boundary.
    sp.set_turn_actor("s-alice", level="private", subject="u-alice", channel="feishu")
    try:
        _, main_decision, _ = authorize_tool(
            session_id="s-alice",
            tool_name="run_shell",
            arguments={"command": f'python "{own_script}"'},
            workspace=ws,
        )
        assert main_decision.outcome == DecisionOutcome.DENY
        assert main_decision.rule_id == "im.main_session.delegate_to_subagent"
        sp.set_turn_actor("s-alice", level="private", subject="u-alice", channel="feishu", is_subagent=True)

        # Same-session TempOutput script is executable under private (directory axis 2).
        req_own, dec_own, _ = authorize_tool(
            session_id="s-alice",
            tool_name="run_shell",
            arguments={"command": f'python "{own_script}"'},
            workspace=ws,
        )
        assert req_own.metadata["external_workspace"] is False
        assert dec_own.outcome == DecisionOutcome.ALLOW

        # Another session's TempOutput script must be denied (cross-session isolation).
        _req_other, dec_other, _ = authorize_tool(
            session_id="s-alice",
            tool_name="run_shell",
            arguments={"command": f'python "{other_script}"'},
            workspace=ws,
        )
        assert dec_other.outcome == DecisionOutcome.DENY
        assert dec_other.rule_id == "identity.directory_denied"

        # Shared TempOutput root (outside session subdir) must also be denied.
        _req_root, dec_root, _ = authorize_tool(
            session_id="s-alice",
            tool_name="run_shell",
            arguments={"command": f'python "{shared_root_script}"'},
            workspace=ws,
        )
        assert dec_root.outcome == DecisionOutcome.DENY
        assert dec_root.rule_id == "identity.directory_denied"

        # Same rules hold even when global mode is full_access.
        store.set_session_mode("s-alice", "full_access")
        _r1, dec_fa_own, _ = authorize_tool(
            session_id="s-alice",
            tool_name="run_shell",
            arguments={"command": f'python "{own_script}"'},
            workspace=ws,
        )
        assert dec_fa_own.outcome == DecisionOutcome.ALLOW
        _r2, dec_fa_other, _ = authorize_tool(
            session_id="s-alice",
            tool_name="run_shell",
            arguments={"command": f'python "{other_script}"'},
            workspace=ws,
        )
        assert dec_fa_other.outcome == DecisionOutcome.DENY
        assert dec_fa_other.rule_id == "identity.directory_denied"
    finally:
        sp.clear_turn_actor("s-alice")


def test_private_tier2_readonly_commands_allow_readable_roots_but_block_exec_and_sessions(
    tmp_path, monkeypatch
):
    import agent_harness
    import session_permissions as sp
    from security.models import DecisionOutcome
    from security.runtime import authorize_tool
    from security.store import SecurityStore

    fake_runtime = tmp_path / "runtime"
    app_dir = fake_runtime / "app"
    plugins_dir = fake_runtime / "plugins" / "demo-plugin"
    work_root = tmp_path / "global_work"
    skills_dir = work_root / "skills" / "demo-skill"
    sessions_dir = work_root / "sessions" / "other-sess"
    own_tool_res = work_root / "TempOutput" / "tool-results" / "s-priv" / "c1" / "result.txt"
    other_tool_res = work_root / "TempOutput" / "tool-results" / "s-other" / "c1" / "result.txt"
    ws = tmp_path / "私聊-u1"

    for d in (app_dir, plugins_dir, skills_dir, sessions_dir, ws, own_tool_res.parent, other_tool_res.parent):
        d.mkdir(parents=True, exist_ok=True)
    webui_py = app_dir / "webui.py"
    webui_py.write_text("# entry\n", encoding="utf-8")
    plugin_json = plugins_dir / "plugin.json"
    plugin_json.write_text("{}\n", encoding="utf-8")
    skill_md = skills_dir / "SKILL.md"
    skill_md.write_text("# skill\n", encoding="utf-8")
    other_meta = sessions_dir / "metadata.json"
    other_meta.write_text("{}\n", encoding="utf-8")
    own_tool_res.write_text("ok\n", encoding="utf-8")
    other_tool_res.write_text("secret\n", encoding="utf-8")

    store = SecurityStore(tmp_path / "security.db")
    monkeypatch.setattr("security.runtime.security_store", lambda _root=None: store)
    monkeypatch.setattr(agent_harness, "PROJECT_ROOT", fake_runtime)
    monkeypatch.setattr(agent_harness, "WORK_DIR", work_root)
    monkeypatch.setattr(agent_harness, "SKILLS_DIR", work_root / "skills")
    monkeypatch.setattr(agent_harness, "SESSIONS_DIR", work_root / "sessions")

    sp.set_turn_actor("s-priv", level="private", subject="u1", channel="feishu", is_subagent=True)
    try:
        # Read-only inspection commands against runtime/app, plugins/*, skills/*, own tool-results -> ALLOW
        for cmd in [
            f'Get-FileHash "{webui_py}"',
            f'Get-ChildItem "{plugins_dir}" | Select-Object Name, Length',
            f'Get-Content "{skill_md}"',
            f'type "{plugin_json}"',
            f'Get-Content "{own_tool_res}"',
            f'Get-ChildItem "{app_dir}" 2>$null',
        ]:
            req, dec, _ = authorize_tool(
                session_id="s-priv",
                tool_name="run_shell",
                arguments={"command": cmd},
                workspace=ws,
            )
            assert req.metadata["external_workspace"] is False, f"unexpected external for: {cmd!r}"
            assert dec.outcome == DecisionOutcome.ALLOW, f"expected ALLOW for: {cmd!r}, got {dec}"

        # Execution / write / scriptblock / runtime root / sessions / other session tool-results -> DENY
        for cmd in [
            f'python "{webui_py}"',
            f'& "{webui_py}"',
            f'Start-Process "{webui_py}"',
            f'Get-ChildItem "{app_dir}"; python "{webui_py}"',
            f'Get-ChildItem "{app_dir}"\npython "{webui_py}"',
            f'Get-ChildItem "{app_dir}" | ForEach-Object {{ python $_.FullName }}',
            f'Get-Content "{webui_py}" > dump.txt',
            f'Get-ChildItem "{fake_runtime}"',
            f'Get-Content "{other_meta}"',
            f'Get-Content "{other_tool_res}"',
        ]:
            _req, dec, _ = authorize_tool(
                session_id="s-priv",
                tool_name="run_shell",
                arguments={"command": cmd},
                workspace=ws,
            )
            assert dec.outcome == DecisionOutcome.DENY, f"expected DENY for: {cmd!r}, got {dec}"
            assert dec.rule_id == "identity.directory_denied"
    finally:
        sp.clear_turn_actor("s-priv")


def test_leading_cd_sets_relative_path_base_and_conservatively_blocks_escapes(tmp_path, monkeypatch):
    import session_permissions as sp
    from security.models import DecisionOutcome
    from security.runtime import _effective_shell_base, authorize_tool
    from security.store import SecurityStore

    ws = tmp_path / "私聊-u2"
    sub = ws / "skills_src" / "commercial-area-network-report"
    outputs = ws / "outputs"
    sub.mkdir(parents=True)
    outputs.mkdir(parents=True)

    # Backslashes are literal filename characters on POSIX.
    rel_sub = sub.relative_to(ws)
    rel_outputs = Path("../../outputs")
    report = rel_outputs / "r.html"
    cd_and_list = f'cd {rel_sub}; Get-ChildItem "{rel_outputs}"'
    escape = f'cd {Path("../outside")}; type secret.txt'
    for command in [
        cd_and_list,
        f'Set-Location -LiteralPath "{rel_sub}"; ls {rel_outputs}',
        f'sl "{rel_sub}"; type {report}',
        f'chdir /d "{rel_sub}" && dir {rel_outputs}',
        f'echo ok; {cd_and_list}',
    ]:
        assert _effective_shell_base("", ws, command=command) == sub.resolve(), command
    # Escaping leading or mid-command cd is never adopted as base.
    assert _effective_shell_base("", ws, command=escape) is None
    assert _effective_shell_base("", ws, command=f"echo ok; {escape}") is None

    store = SecurityStore(tmp_path / "security.db")
    monkeypatch.setattr("security.runtime.security_store", lambda _root=None: store)

    sp.set_turn_actor("s-cd", level="private", subject="u2", channel="feishu", is_subagent=True)
    try:
        for ok_cmd in [
            cd_and_list,
            f'cd "{sub}"; python "{rel_outputs / "run.py"}"',
            f'Set-Location -Path "{rel_sub}"; Get-ChildItem "{rel_outputs}"',
            f'sl {rel_sub}; type "{report}"',
            f'echo ok; {cd_and_list}',
            f'cd skills_src; cd commercial-area-network-report; Get-ChildItem "{rel_outputs}"',
            f'echo ok\ncd {rel_sub}\nGet-ChildItem "{rel_outputs}"',
        ]:
            req, dec, _ = authorize_tool(
                session_id="s-cd",
                tool_name="run_shell",
                arguments={"command": ok_cmd},
                workspace=ws,
            )
            assert req.metadata["external_workspace"] is False, f"false external for: {ok_cmd!r}"
            assert dec.outcome == DecisionOutcome.ALLOW, f"expected ALLOW for: {ok_cmd!r}, got {dec}"

        for bad_cmd in [
            f'Get-ChildItem "{rel_outputs}"',
            f'cd skills_src; Get-ChildItem "{rel_outputs}"',
            # Pre-cd relative escape must still be caught even when a later cd enters a subdirectory.
            f'Get-ChildItem "{rel_outputs}"; cd {rel_sub}',
            f'echo ok; cd {rel_sub}; Get-ChildItem "{Path("../../../outside.txt")}"',
            escape,
        ]:
            _req, dec, _ = authorize_tool(
                session_id="s-cd",
                tool_name="run_shell",
                arguments={"command": bad_cmd},
                workspace=ws,
            )
            assert dec.outcome == DecisionOutcome.DENY, f"expected DENY for: {bad_cmd!r}, got {dec}"
            assert dec.rule_id == "identity.directory_denied"
    finally:
        sp.clear_turn_actor("s-cd")


def test_env_vars_interpreter_code_and_regex_tokens_in_private_shell(tmp_path, monkeypatch):
    """Regression suite for env-var bypasses, interpreter code-string bypasses, and regex false positives."""
    import session_permissions as sp
    from security.models import DecisionOutcome
    from security.runtime import authorize_tool
    from security.store import SecurityStore

    ws = tmp_path / "Sugar Assistant" / "chat_priv"
    ws.mkdir(parents=True)
    home = tmp_path / "user-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    config = Path(".welink-cli-bridge/config.json")
    cookies = Path(".sugar/huawei_cookies.json")

    store = SecurityStore(tmp_path / "security.db")
    store.set_global_permission_mode("ask_for_approval")
    monkeypatch.setattr("security.runtime.security_store", lambda _root=None: store)
    monkeypatch.setenv("SECURITY_ENABLED", "1")

    sp.set_turn_actor("s-scan", level="private", subject="u-priv", channel="sugar-assistant:feishu", is_subagent=True)
    try:
        # 1. Security: $env:/$HOME and interpreter inline code escapes MUST be denied for private
        must_deny = [
            f'Get-Content "{Path("$env:USERPROFILE") / config}"',
            f'Get-Content "{Path("${env:USERPROFILE}") / cookies}"',
            f'Get-Content "{Path("$HOME/.ssh/id_rsa")}"',
            f'$f="{Path("$env:USERPROFILE") / config}"; Get-Content $f',
            f'cd "{ws}"; python -c "import io; print(io.open(r\'{home / cookies}\').read())"',
            'python -c "from pathlib import Path; print((Path.home() / \'.sugar\' / \'huawei_cookies.json\').read_text())"',
            'python -c "import os; print(open(os.path.expanduser(\'~/.sugar/huawei_cookies.json\')).read())"',
            'python -c "open(\'../../secret.txt\').read()"',
            f'node -e "require(\'fs\').readFileSync(\'{(home / cookies).as_posix()}\')"',
            f'powershell -Command "Get-Content {Path("$env:USERPROFILE") / config}"',
        ]
        for cmd in must_deny:
            _, dec, _ = authorize_tool(
                session_id="s-scan",
                tool_name="run_shell",
                arguments={"command": cmd},
                workspace=ws,
            )
            assert dec.outcome is DecisionOutcome.DENY, f"expected DENY for: {cmd!r}, got {dec}"
            assert dec.rule_id == "identity.directory_denied"

        # 2. Usability: regex patterns, multi-value $env:PATH, and spaced quoted assignments MUST NOT be misblocked
        must_allow = [
            r'Write-Output $env:PATH',
            r'Select-String -Path a.txt -Pattern "\.nrDl|\.nrUl"',
            r'Get-ChildItem | Where-Object { $_.Name -notmatch "\.bak|\.pyc$" }',
            r'Select-String -Path a.txt -Pattern "C:\\\\|D:\\\\|/home/|TODO|FIXME|XXX"',
            r'Select-String -Path a.txt -Pattern "\.(pptx|docx)$"',
            r'Select-String -Path a.txt -Pattern "\.pdf|download"',
            r'Select-String -Path a.txt -Pattern "\s+"',
            r'Select-String -Path a.txt -Pattern "\[OK\]|\[FAIL\]|\[STUB\]"',
            f'$src="{ws / "downloads" / "a.zip"}"; Get-Item $src',
        ]
        for cmd in must_allow:
            _, dec, _ = authorize_tool(
                session_id="s-scan",
                tool_name="run_shell",
                arguments={"command": cmd},
                workspace=ws,
            )
            assert dec.outcome is DecisionOutcome.ALLOW, f"expected ALLOW for: {cmd!r}, got {dec}"
    finally:
        sp.clear_turn_actor("s-scan")
