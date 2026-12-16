"""PageUp in the composer must not scroll the app shell sideways.

The collapsed details column parks its 460px surface just past the viewport
edge.  While the shell only clipped overflow (`overflow: hidden`) it stayed a
scroll container, so a PageUp with focus in the composer (a textarea with no
scroll range of its own) was taken by the shell and dragged the whole layout
left -- the session list ended up outside the operable area.  The shell must
clip without offering a scroll range.
"""
from pathlib import Path
import os

import pytest

playwright = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def composer_browser_page():
    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(
                headless=True, **({"channel": "msedge"} if os.name == "nt" else {})
            )
        except playwright.Error as error:
            pytest.skip(f"Local Chromium browser unavailable: {error}")
        page = browser.new_page(viewport={"width": 1100, "height": 800})
        yield page
        browser.close()


@pytest.fixture
def shell_page(composer_browser_page):
    page = composer_browser_page
    styles = (ROOT / "frontend/src/styles/app.css").read_text(encoding="utf-8")
    dock_styles = (ROOT / "frontend/src/styles/dock.css").read_text(encoding="utf-8")
    collapse_styles = (ROOT / "frontend/src/styles/collapse-transitions.css").read_text(encoding="utf-8")
    page.set_content(
        f"<!doctype html><style>{styles}</style><style>{dock_styles}</style><style>{collapse_styles}</style>"
        '<div class="app">'
        '<aside class="sidebar" id="sidebar"></aside>'
        '<section class="main"><div class="main-center"><div class="workbench">'
        '<div class="chat-stage"><div id="chat-container" class="chat-container"></div></div>'
        "</div>"
        '<div class="panel"><div class="panel-inner"><div class="composer-row">'
        '<div class="input-wrapper"><textarea id="message-input" rows="1"></textarea></div>'
        "</div></div></div>"
        "</div></section>"
        '<div class="dock-rightbar is-collapsed"><div class="dock-surface"></div></div>'
        "</div>"
    )
    return page


def shell_geometry(page):
    return page.evaluate("""() => {
      const app = document.querySelector('.app');
      const sidebar = document.getElementById('sidebar').getBoundingClientRect();
      const input = document.getElementById('message-input').getBoundingClientRect();
      return {
        scrollLeft: app.scrollLeft,
        scrollWidth: app.scrollWidth,
        clientWidth: app.clientWidth,
        bodyScrollLeft: document.body.scrollLeft,
        docScrollLeft: document.documentElement.scrollLeft,
        sidebarX: sidebar.x,
        inputX: input.x,
      };
    }""")


def test_pageup_and_pagedown_in_composer_keep_the_shell_in_place(shell_page):
    page = shell_page
    page.locator("#message-input").fill("hello")
    before = shell_geometry(page)
    assert before["scrollWidth"] > before["clientWidth"], "collapsed dock should overhang the shell"

    for key in ("PageUp", "PageDown", "PageUp"):
        page.keyboard.press(key)
        page.wait_for_timeout(80)
        after = shell_geometry(page)
        assert after["scrollLeft"] == 0
        assert after["bodyScrollLeft"] == 0
        assert after["docScrollLeft"] == 0
        assert after["sidebarX"] == before["sidebarX"] == 0
        assert after["inputX"] == pytest.approx(before["inputX"])


def test_pageup_still_scrolls_multiline_composer_without_moving_shell(shell_page):
    page = shell_page
    ta = page.locator("#message-input")
    ta.fill("\n".join(f"line {i}" for i in range(60)))
    page.evaluate("""() => {
      const el = document.getElementById('message-input');
      el.style.maxHeight = '120px';
      el.style.height = '120px';
      el.style.overflowY = 'auto';
      el.scrollTop = el.scrollHeight;
      el.focus();
      el.setSelectionRange(el.value.length, el.value.length);
    }""")
    before = page.evaluate("""() => {
      const el = document.getElementById('message-input');
      return {scrollTop: el.scrollTop, sel: el.selectionStart};
    }""")
    assert before["scrollTop"] > 50

    # First PageUp moves caret to the top of the visible viewport; second scrolls scrollTop up.
    page.keyboard.press("PageUp")
    page.keyboard.press("PageUp")
    page.wait_for_timeout(120)
    after = page.evaluate("""() => {
      const el = document.getElementById('message-input');
      return {scrollTop: el.scrollTop, sel: el.selectionStart};
    }""")
    geom = shell_geometry(page)
    assert after["sel"] < before["sel"], "PageUp must move caret inside multiline composer"
    assert after["scrollTop"] < before["scrollTop"], "PageUp must still scroll a scrollable composer textarea"
    assert geom["scrollLeft"] == 0
    assert geom["sidebarX"] == 0
