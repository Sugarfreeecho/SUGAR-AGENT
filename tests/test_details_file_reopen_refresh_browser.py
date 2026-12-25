"""Reopening an already-opened file in the details sidebar focuses and refreshes it."""
import base64
from urllib.parse import parse_qs, urlsplit

from tests.test_details_pages_browser import details_page  # noqa: F401
from tests.test_llm_stream_full_text_browser import browser_page  # noqa: F401
from tests.test_show_user_browser import presentation_page, _render  # noqa: F401

PNG_1PX = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
)


def test_reopening_text_file_dedupes_paths_and_refreshes_across_states(details_page):
    page, _calls, errors, _rows = details_page
    version = {'notes.txt': 'version-1', 'other.txt': 'other-1'}
    fetches = []

    def serve_text(route):
        rel = parse_qs(urlsplit(route.request.url).query).get('rel', [''])[0]
        name = rel.replace('\\', '/').rsplit('/', 1)[-1].lower()
        fetches.append(name)
        route.fulfill(status=200, json={'ok': True, 'text': version[name], 'truncated': False})

    page.route('**/api/workspace-file-text**', serve_text)
    try:
        # First open
        page.evaluate("MyAgentDock.openDetailsFile('notes.txt')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'version-1'")
        assert page.evaluate("Object.keys(MyAgentDock.detailsState().tabs).length") == 1

        # Reopen active tab via backslash native path -> same tab, refreshed
        version['notes.txt'] = 'version-2'
        page.evaluate(r"MyAgentDock.openPathSmart('D:\\fixture\\notes.txt')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'version-2'")
        assert page.evaluate("Object.keys(MyAgentDock.detailsState().tabs).length") == 1

        # Open a second file so notes.txt is inactive, then reopen via ./notes.txt
        page.evaluate("MyAgentDock.openDetailsFile('other.txt')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'other-1'")
        version['notes.txt'] = 'version-3'
        page.evaluate("MyAgentDock.openDetailsFile('./notes.txt')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'version-3'")
        assert page.evaluate("Object.keys(MyAgentDock.detailsState().tabs).length") == 2

        # Collapse sidebar and reopen via different Windows casing -> expands, same tab, refreshed
        page.evaluate("MyAgentDock.closeDetails()")
        assert page.evaluate("MyAgentDock.detailsState().expanded") is False
        version['notes.txt'] = 'version-4'
        page.evaluate("MyAgentDock.openDetailsFile('d:/FIXTURE/NOTES.TXT')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'version-4'")
        assert page.evaluate("MyAgentDock.detailsState().expanded") is True
        assert page.evaluate("Object.keys(MyAgentDock.detailsState().tabs).length") == 2
        assert fetches.count('notes.txt') == 4
        assert not errors, [str(e) for e in errors]
    finally:
        page.unroute('**/api/workspace-file-text**', serve_text)


def test_reopening_unmounted_tab_after_session_switch_fetches_only_once(details_page):
    page, _calls, errors, _rows = details_page
    version = {'a.txt': 'a-v1', 'b.txt': 'b-v1'}
    fetches = []

    def serve_text(route):
        rel = parse_qs(urlsplit(route.request.url).query).get('rel', [''])[0]
        name = rel.replace('\\', '/').rsplit('/', 1)[-1].lower()
        fetches.append(name)
        route.fulfill(status=200, json={'ok': True, 'text': version[name], 'truncated': False})

    page.route('**/api/workspace-file-text**', serve_text)
    try:
        page.evaluate("MyAgentDock.openDetailsFile('a.txt')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'a-v1'")
        page.evaluate("MyAgentDock.openDetailsFile('b.txt')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'b-v1'")

        # Switch away and back: s1 tabBodies are cleared and only active b.txt is rebuilt.
        page.evaluate("MyAgentDock.openSession('s2')")
        page.evaluate("MyAgentDock.openSession('s1')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'b-v1'")

        fetches.clear()
        version['a.txt'] = 'a-v2'
        page.evaluate("MyAgentDock.openDetailsFile('a.txt')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'a-v2'")
        page.wait_for_timeout(120)
        assert fetches == ['a.txt'], f'expected single fetch on uncached tab rebuild, got {fetches}'
        assert not errors, [str(e) for e in errors]
    finally:
        page.unroute('**/api/workspace-file-text**', serve_text)


def test_reopening_floating_file_tab_refreshes_live_float(details_page):
    page, _calls, errors, _rows = details_page
    state = {'text': 'float-v1'}

    def serve_text(route):
        route.fulfill(status=200, json={'ok': True, 'text': state['text'], 'truncated': False})

    page.route('**/api/workspace-file-text**', serve_text)
    try:
        page.evaluate("MyAgentDock.openDetailsFile('float.txt')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'float-v1'")
        page.evaluate("""() => {
            const layout = MyAgentDock.detailsState();
            const tab = Object.values(layout.tabs).find(t => t.kind === 'document');
            dockRightIntents().floatTab(tab.id, { x: 180, y: 100, width: 420, height: 340 });
        }""")
        page.wait_for_selector('.dock-float .dock-doc-text')
        assert page.locator('.dock-float .dock-doc-text').inner_text() == 'float-v1'

        state['text'] = 'float-v2'
        page.evaluate("MyAgentDock.openDetailsFile('float.txt')")
        page.wait_for_function("document.querySelector('.dock-float .dock-doc-text')?.textContent === 'float-v2'")
        assert page.evaluate("Object.values(MyAgentDock.detailsState().tabs).filter(t => t.kind === 'document').length") == 1
        assert not errors, [str(e) for e in errors]
    finally:
        page.unroute('**/api/workspace-file-text**', serve_text)


def test_reopening_markdown_html_image_pdf_and_office_refreshes_in_place(details_page):
    page, _calls, errors, _rows = details_page
    page.evaluate("window.renderMarkdown = text => '<p>' + String(text) + '</p>';")

    state = {
        'md': 'md-v1',
        'html': '<h1>html-v1</h1>',
        'image_ok': False,
        'docx_title': 'docx-v1',
    }
    image_urls = []
    docx_media_urls = []

    def serve_text(route):
        rel = parse_qs(urlsplit(route.request.url).query).get('rel', [''])[0]
        if rel.endswith('doc.md'):
            route.fulfill(status=200, json={'ok': True, 'text': state['md'], 'truncated': False})
        elif rel.endswith('page.html'):
            route.fulfill(status=200, json={'ok': True, 'text': state['html'], 'truncated': False})
        else:
            route.fulfill(status=404, json={'ok': False, 'error': 'not found'})

    def serve_asset(route):
        path = urlsplit(route.request.url).path
        if path.endswith('page.html'):
            route.fulfill(status=200, content_type='text/html; charset=utf-8', body=state['html'])
        elif path.endswith('report.pdf'):
            route.fulfill(status=200, content_type='application/pdf', body=b'%PDF-1.4\n%%EOF')
        else:
            route.fulfill(status=404)

    def serve_image(route):
        image_urls.append(route.request.url)
        if not state['image_ok']:
            route.fulfill(status=404, body='missing')
        else:
            route.fulfill(status=200, content_type='image/png', body=PNG_1PX)

    def serve_preview(route):
        route.fulfill(status=200, json={
            'ok': True,
            'kind': 'docx',
            'notes': [],
            'document': {
                'html': f'<h1>{state["docx_title"]}</h1><img data-doc-part="word/media/image1.png" alt="">',
                'notes': [],
            },
        })

    def serve_doc_media(route):
        docx_media_urls.append(route.request.url)
        route.fulfill(status=200, content_type='image/png', body=PNG_1PX)

    page.route('**/api/workspace-file-text**', serve_text)
    page.route('**/api/sessions/s1/workspace-assets/**', serve_asset)
    page.route('**/api/workspace-image**', serve_image)
    page.route('**/api/workspace-doc-preview**', serve_preview)
    page.route('**/api/workspace-doc-media**', serve_doc_media)
    try:
        # 1. Markdown: rendered mode and source mode both refresh in place
        page.evaluate("MyAgentDock.openDetailsFile('doc.md')")
        page.wait_for_function("document.querySelector('.dock-doc-markdown')?.textContent === 'md-v1'")
        state['md'] = 'md-v2'
        page.evaluate("MyAgentDock.openDetailsFile('doc.md')")
        page.wait_for_function("document.querySelector('.dock-doc-markdown')?.textContent === 'md-v2'")
        page.locator('[data-dock-doc-source-toggle]').click()
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'md-v2'")
        state['md'] = 'md-v3'
        page.evaluate("MyAgentDock.openDetailsFile('doc.md')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === 'md-v3'")

        # 2. HTML: preview mode reloads iframe with fresh token, source mode reloads text
        page.evaluate("MyAgentDock.openDetailsFile('page.html')")
        page.frame_locator('[data-dock-doc-frame]').locator('h1').filter(has_text='html-v1').wait_for()
        first_html_src = page.locator('[data-dock-doc-frame]').get_attribute('src')
        state['html'] = '<h1>html-v2</h1>'
        page.evaluate("MyAgentDock.openDetailsFile('page.html')")
        page.frame_locator('[data-dock-doc-frame]').locator('h1').filter(has_text='html-v2').wait_for()
        assert page.locator('[data-dock-doc-frame]').get_attribute('src') != first_html_src
        page.locator('[data-dock-doc-source-toggle]').click()
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === '<h1>html-v2</h1>'")
        state['html'] = '<h1>html-v3</h1>'
        page.evaluate("MyAgentDock.openDetailsFile('page.html')")
        page.wait_for_function("document.querySelector('.dock-doc-text')?.textContent === '<h1>html-v3</h1>'")

        # 3. Image: recovers from prior load failure and busts cache on subsequent reopen
        page.evaluate("MyAgentDock.openDetailsFile('pic.png')")
        page.wait_for_selector('.dock-doc-fallback')
        state['image_ok'] = True
        page.evaluate("MyAgentDock.openDetailsFile('pic.png')")
        page.wait_for_function("document.querySelector('.dock-doc-image')?.naturalWidth === 1")
        src_after_recover = page.locator('.dock-doc-image').get_attribute('src')
        page.evaluate("MyAgentDock.openDetailsFile('pic.png')")
        page.wait_for_function("prev => document.querySelector('.dock-doc-image')?.getAttribute('src') !== prev", arg=src_after_recover)
        assert len(image_urls) >= 3

        # 4. PDF: reloads iframe src with distinct cache-buster
        page.evaluate("MyAgentDock.openDetailsFile('report.pdf')")
        page.wait_for_selector('iframe.dock-doc-pdf')
        first_pdf_src = page.locator('iframe.dock-doc-pdf').get_attribute('src')
        page.evaluate("MyAgentDock.openDetailsFile('report.pdf')")
        page.wait_for_function("prev => document.querySelector('iframe.dock-doc-pdf')?.getAttribute('src') !== prev", arg=first_pdf_src)

        # 5. Office (docx): reloads preview payload and embedded media cache-buster
        page.evaluate("MyAgentDock.openDetailsFile('report.docx')")
        page.wait_for_function("document.querySelector('.dock-doc-richtext h1')?.textContent === 'docx-v1'")
        page.wait_for_function("() => document.querySelector('.dock-doc-richtext img')?.naturalWidth === 1")
        first_media_src = page.locator('.dock-doc-richtext img').get_attribute('src')
        state['docx_title'] = 'docx-v2'
        page.evaluate("MyAgentDock.openDetailsFile('report.docx')")
        page.wait_for_function("document.querySelector('.dock-doc-richtext h1')?.textContent === 'docx-v2'")
        page.wait_for_function("prev => document.querySelector('.dock-doc-richtext img')?.getAttribute('src') !== prev", arg=first_media_src)
        assert len(docx_media_urls) >= 2

        # 6. Binary fallback: reopening stays single tab without error and refresh remains disabled
        page.evaluate("MyAgentDock.openDetailsFile('archive.zip')")
        page.wait_for_selector('.dock-doc-fallback')
        assert page.locator('[data-dock-doc-refresh]').is_disabled()
        page.evaluate("MyAgentDock.openDetailsFile('archive.zip')")
        assert page.evaluate("Object.values(MyAgentDock.detailsState().tabs).filter(t => t.title === 'archive.zip').length") == 1
        assert not errors, [str(e) for e in errors]
    finally:
        page.unroute('**/api/workspace-file-text**', serve_text)
        page.unroute('**/api/sessions/s1/workspace-assets/**', serve_asset)
        page.unroute('**/api/workspace-image**', serve_image)
        page.unroute('**/api/workspace-doc-preview**', serve_preview)
        page.unroute('**/api/workspace-doc-media**', serve_doc_media)


def test_reopening_show_user_file_presentation_refreshes_document(presentation_page):
    page, _, errors, _ = presentation_page
    state = {'text': 'presentation-v1'}

    def serve_text(route):
        route.fulfill(status=200, json={'ok': True, 'text': state['text'], 'truncated': False})

    page.route('**/api/workspace-file-text*', serve_text)
    try:
        page.evaluate("""() => {
            presentation.presentation = {
                ...presentation.presentation,
                kind: 'file',
                path: 'E:/outside/report.txt',
            };
        }""")
        _render(page)
        page.wait_for_function("document.querySelector('.dock-doc-content pre')?.textContent === 'presentation-v1'")

        state['text'] = 'presentation-v2'
        page.locator('.show-user-open').click()
        page.wait_for_function("document.querySelector('.dock-doc-content pre')?.textContent === 'presentation-v2'")
        assert page.locator('[data-dock-file-rel]').count() == 1
        assert not errors, [str(e) for e in errors]
    finally:
        page.unroute('**/api/workspace-file-text*', serve_text)
