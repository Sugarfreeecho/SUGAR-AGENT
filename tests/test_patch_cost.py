import pytest

import agent_tools as tools


def test_overlapping_whitespace_matches_count_and_exact_precedence():
    with pytest.raises(ValueError, match="3 whitespace-insensitive matches"):
        tools._apply_update_hunks("  x\n  x\n  x\n  x", ["@@", " x", "-x", "+y"], "p")
    assert tools._apply_update_hunks("x\nx\n  x\n  x", ["@@", " x", "-x", "+y"], "p") == "x\ny\n  x\n  x"
    with pytest.raises(ValueError, match="ambiguous"):
        tools._apply_update_hunks("aaaa", ["@@", "-aa", "+y"], "p")


def test_ordered_suffix_preserves_newline_boundaries_and_whitespace():
    body = ["@@", "-HEAD", "+long header", "@@", " a", "-b", "+B", "@@", "-tail", "+last"]
    assert tools._apply_update_hunks("HEAD\r\n\ta \r\n  b \r\ntail", body, "p") == "long header\n\ta \nB\nlast"
    # Partial-line replacements can also create or remove a line boundary.
    suffix = ["@@", "- foo ", "+bar"]
    assert tools._apply_update_hunks("HEAD  foo", ["@@", "-HEAD", "+"] + suffix, "p") == "bar"
    with pytest.raises(ValueError, match="did not match"):
        tools._apply_update_hunks("HEAD  foo", ["@@", "-HEAD", "+x"] + suffix, "p")
    assert tools._apply_update_hunks("HEAD  foo", ["@@", "-HEAD", "+x", "+"] + suffix, "p") == "x\nbar"


@pytest.mark.parametrize("second", ["update", "delete", "add"])
def test_drift_does_not_clobber_other_writer_and_restores_prior_bytes(tmp_path, monkeypatch, second):
    one = tmp_path / "one"
    two = tmp_path / "two"
    one.write_bytes(b"first\r\n")
    if second != "add":
        two.write_bytes(b"other\n")
    sections = {"update": f"*** Update File: {two}\n@@\n-other\n+next",
                "delete": f"*** Delete File: {two}", "add": f"*** Add File: {two}\n+next"}
    original = tools._atomic_write_text

    def competing(path, text, **kwargs):
        original(path, text, **kwargs)
        if path == one and text.startswith("updated"):
            two.write_bytes(b"raced\n")

    monkeypatch.setattr(tools, "_atomic_write_text", competing)
    patch = f"*** Begin Patch\n*** Update File: {one}\n@@\n-first\n+updated\n{sections[second]}\n*** End Patch"
    assert "changed since patch planning" in tools.apply_patch(patch)
    assert one.read_bytes() == b"first\r\n"
    assert two.read_bytes() == b"raced\n"


def test_failure_after_delete_restores_original_bytes(tmp_path, monkeypatch):
    one, two = tmp_path / "one", tmp_path / "two"
    one.write_bytes(b"text\r\n")
    two.write_bytes(b"old\n")
    original = tools._atomic_write_text

    def fail(path, text, **kwargs):
        if path == two:
            raise OSError("blocked")
        original(path, text, **kwargs)

    monkeypatch.setattr(tools, "_atomic_write_text", fail)
    patch = f"*** Begin Patch\n*** Delete File: {one}\n*** Update File: {two}\n@@\n-old\n+new\n*** End Patch"
    assert "blocked" in tools.apply_patch(patch)
    assert one.read_bytes() == b"text\r\n" and two.read_bytes() == b"old\n"


def test_rollback_leaves_a_newer_revision_alone(tmp_path, monkeypatch):
    files = [tmp_path / name for name in ("a", "b", "c")]
    for path in files:
        path.write_bytes(b"old\n")
    original = tools._atomic_write_text

    def fail(path, text, **kwargs):
        if path == files[-1]:
            files[1].write_bytes(b"independent edit")
            raise OSError("blocked")
        original(path, text, **kwargs)

    monkeypatch.setattr(tools, "_atomic_write_text", fail)
    sections = "".join(f"*** Update File: {path}\n@@\n-old\n+new\n" for path in files)
    assert "rollback incomplete" in tools.apply_patch("*** Begin Patch\n" + sections + "*** End Patch")
    assert [path.read_bytes() for path in files] == [b"old\n", b"independent edit", b"old\n"]
