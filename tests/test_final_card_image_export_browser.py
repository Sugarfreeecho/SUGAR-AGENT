"""Browser regression tests for Final-card PNG export (saveMessageAsImage helpers).

Covers:
- Dark theme text legibility and opaque canvas backdrop even when clone stylesheets are stripped.
- Oversized markdown images frozen to their on-screen card width rather than natural pixels.
- Sibling nodes following html2canvas-ignored elements (<button>, <script>, [data-html2canvas-ignore])
  stay aligned during bakeImageExportSubtree (no shifted styles or missed media freezing).
- CSS Color 4 space/slash syntax normalization (rgb(r g b / a), color-mix) and canvas reuse.
- SVG child style baking (fill/stroke instead of HTML box-model properties) and fallback height shrink.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[1]
H2C_BUNDLE = ROOT / "frontend/node_modules/html2canvas/dist/html2canvas.min.js"


def _extract_export_helpers() -> str:
    src = (ROOT / "frontend/src/app/modules/message-rendering.js").read_text(encoding="utf-8")
    start = src.index("/* Final 卡片导出：")
    end = src.index("async function saveMessageAsImage")
    return src[start:end].rstrip()


@pytest.fixture(scope="module")
def export_browser_page():
    if not H2C_BUNDLE.is_file():
        pytest.skip(f"html2canvas bundle missing: {H2C_BUNDLE}")
    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(
                headless=True, **({"channel": "msedge"} if os.name == "nt" else {})
            )
        except playwright.Error as error:
            pytest.skip(f"Local Chromium browser unavailable: {error}")
        page = browser.new_page(viewport={"width": 1100, "height": 900})
        yield page
        browser.close()


def _mount_export_harness(page, theme: str, card_inner_html: str) -> None:
    app_css = (ROOT / "frontend/src/styles/app.css").read_text(encoding="utf-8")
    h2c_js = H2C_BUNDLE.read_text(encoding="utf-8")
    helpers_js = _extract_export_helpers()
    html_class = "theme-dark" if theme == "dark" else "theme-light"
    page.set_content(
        f'<!doctype html><html class="{html_class}" data-theme="{theme}" data-font-size="16">'
        f"<head><meta charset='utf-8'><style>{app_css}</style>"
        "<style>"
        "body { margin: 0; padding: 12px; overflow: visible !important; height: auto !important; }"
        ".stage { width: 760px; }"
        ".message.assistant img { max-width: 100%; height: auto; display: block; }"
        "</style></head>"
        f"<body><div class='stage'><div class='msg-wrap msg-wrap--assistant'>"
        f"<div class='message assistant' id='card'>{card_inner_html}</div>"
        "</div></div></body></html>"
    )
    page.add_script_tag(content=h2c_js)
    page.add_script_tag(content=helpers_js)


def _wide_png_data_url(width: int = 1600, height: int = 400) -> str:
    # Minimal valid SVG data URI with explicit intrinsic dimensions 1600x400.
    return (
        f"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
        f"width='{width}' height='{height}' viewBox='0 0 {width} {height}'%3E"
        f"%3Crect width='100%25' height='100%25' fill='%233366cc'/%3E%3C/svg%3E"
    )


def test_dark_theme_export_keeps_light_text_opaque_bg_and_freezes_wide_image(export_browser_page):
    page = export_browser_page
    img_src = _wide_png_data_url(1600, 400)
    _mount_export_harness(
        page,
        "dark",
        "<p id='lead'>深色主题导出文字必须清晰可读</p>"
        f"<p><img id='wide' src=\"{img_src}\" alt='wide'></p>",
    )
    result = page.evaluate(
        """async () => {
          const card = document.getElementById('card');
          const img = document.getElementById('wide');
          if (!img.complete) await new Promise(r => { img.onload = r; img.onerror = r; });
          const rect = card.getBoundingClientRect();
          const width = Math.max(1, Math.ceil(Math.max(rect.width, card.clientWidth || 0)));
          const height = Math.max(1, Math.ceil(Math.max(rect.height, card.scrollHeight || 0)));
          const bg = getComputedStyle(document.documentElement).getPropertyValue('--export-bg').trim() || '#151517';
          const exportId = 'test-dark-1';
          card.setAttribute('data-image-export-id', exportId);
          const canvas = await html2canvas(card, {
            backgroundColor: bg,
            scale: 1,
            width,
            height,
            logging: false,
            removeContainer: true,
            ignoreElements: isImageExportIgnoredElement,
            onclone(clonedDoc) {
              // Simulate a clone that lost every stylesheet to verify baked styles stand alone.
              bakeImageExportDocument(clonedDoc, exportId, card, isImageExportIgnoredElement);
              clonedDoc.querySelectorAll('style, link[rel=stylesheet]').forEach(el => el.remove());
            }
          });
          card.removeAttribute('data-image-export-id');
          const ctx = canvas.getContext('2d');
          const topData = ctx.getImageData(0, 0, canvas.width, Math.min(50, canvas.height)).data;
          let maxLuma = 0;
          let minAlpha = 255;
          for (let i = 0; i < topData.length; i += 4) {
            const luma = topData[i] + topData[i + 1] + topData[i + 2];
            if (luma > maxLuma) maxLuma = luma;
            if (topData[i + 3] < minAlpha) minAlpha = topData[i + 3];
          }
          return {
            cardW: Math.ceil(rect.width),
            canvasW: canvas.width,
            canvasH: canvas.height,
            imgRectW: Math.round(img.getBoundingClientRect().width),
            maxLuma,
            minAlpha,
          };
        }"""
    )
    assert result["canvasW"] == result["cardW"]
    assert result["canvasW"] < 900, "wide 1600px image must not inflate canvas beyond card width"
    assert result["imgRectW"] <= result["cardW"]
    assert result["maxLuma"] > 500, f"dark theme text fell back to dark pixels: {result}"
    assert result["minAlpha"] == 255, "exported PNG must be fully opaque"


def test_ignored_leading_elements_do_not_misalign_sibling_baking(export_browser_page):
    """Regression for the P1 child-index shift bug when <button>/<script>/ignore precedes siblings."""
    page = export_browser_page
    img_src = _wide_png_data_url(1600, 400)
    _mount_export_harness(
        page,
        "dark",
        "<div id='box'>"
        "<button type='button' id='ignored-btn' style='color: rgb(255, 0, 0); background: rgb(255, 0, 0);'>Copy</button>"
        "<span data-html2canvas-ignore='true' style='color: rgb(255, 255, 0);'>skip</span>"
        "<script>window.__noop = 1;</script>"
        "<p id='after-btn' style='color: rgb(10, 220, 120);'>Sibling paragraph</p>"
        f"<img id='after-img' src=\"{img_src}\" alt='after'>"
        "</div>",
    )
    probe = page.evaluate(
        """async () => {
          const card = document.getElementById('card');
          const img = document.getElementById('after-img');
          if (!img.complete) await new Promise(r => { img.onload = r; img.onerror = r; });
          const exportId = 'test-align-1';
          card.setAttribute('data-image-export-id', exportId);
          let snapshot = null;
          await html2canvas(card, {
            backgroundColor: '#151517',
            scale: 1,
            logging: false,
            removeContainer: true,
            ignoreElements: isImageExportIgnoredElement,
            onclone(clonedDoc) {
              bakeImageExportDocument(clonedDoc, exportId, card, isImageExportIgnoredElement);
              const p = clonedDoc.getElementById('after-btn');
              const clonedImg = clonedDoc.getElementById('after-img');
              snapshot = {
                btnPresent: !!clonedDoc.getElementById('ignored-btn'),
                pColor: p ? p.style.color : null,
                pBg: p ? p.style.backgroundColor : null,
                imgStyleW: clonedImg ? clonedImg.style.width : null,
                liveImgW: Math.round(img.getBoundingClientRect().width),
              };
            }
          });
          card.removeAttribute('data-image-export-id');
          return snapshot;
        }"""
    )
    assert probe["btnPresent"] is False
    assert probe["pColor"] == "rgb(10, 220, 120)", f"sibling paragraph got wrong color: {probe}"
    assert probe["pBg"] == "", f"transparent sibling inherited ignored button red background: {probe}"
    assert probe["imgStyleW"] == f'{probe["liveImgW"]}px', f"sibling image width not frozen: {probe}"


def test_color_normalization_svg_baking_and_fallback_height(export_browser_page):
    page = export_browser_page
    img_src = _wide_png_data_url(1200, 600)
    _mount_export_harness(
        page,
        "dark",
        "<p>Header text</p>"
        "<svg id='chart' viewBox='0 0 200 100' style='width:200px;height:100px;'>"
        "<rect id='bar' x='0' y='0' width='100' height='50' style='fill: rgb(50, 150, 250); stroke: rgb(255, 255, 255);'/>"
        "</svg>"
        f"<p><img id='tall' src=\"{img_src}\" style='width:400px;height:300px;'></p>",
    )
    probe = page.evaluate(
        """async () => {
          // 1. Color normalization checks (CSS Color 4 space/slash, transparent skip, canvas reuse)
          const cSpace = resolveImageExportColor('rgb(255 255 255 / 0.5)');
          const cTransparent = resolveImageExportColor('rgba(0, 0, 0, 0)');
          const canvasRef1 = EXPORT_COLOR_CANVAS;
          const cMix = resolveImageExportColor('color-mix(in srgb, rgb(200, 100, 50) 100%, transparent)');
          const canvasRef2 = EXPORT_COLOR_CANVAS;

          // 2. SVG child baking preserves fill/stroke without injecting HTML box-model padding
          const card = document.getElementById('card');
          const img = document.getElementById('tall');
          if (!img.complete) await new Promise(r => { img.onload = r; img.onerror = r; });
          const rect = card.getBoundingClientRect();
          const fullHeight = Math.ceil(Math.max(rect.height, card.scrollHeight || 0));
          const exportId = 'test-svg-fallback';
          card.setAttribute('data-image-export-id', exportId);
          let svgInfo = null;
          await html2canvas(card, {
            backgroundColor: '#151517',
            scale: 1,
            logging: false,
            removeContainer: true,
            ignoreElements: isImageExportIgnoredElement,
            onclone(clonedDoc) {
              bakeImageExportDocument(clonedDoc, exportId, card, isImageExportIgnoredElement);
              const bar = clonedDoc.getElementById('bar');
              const chart = clonedDoc.getElementById('chart');
              svgInfo = {
                fill: bar ? bar.style.fill : null,
                fillPriority: bar ? bar.style.getPropertyPriority('fill') : null,
                stroke: bar ? bar.style.stroke : null,
                strokePriority: bar ? bar.style.getPropertyPriority('stroke') : null,
                paddingPriority: bar ? bar.style.getPropertyPriority('padding') : null,
                svgAttrW: chart ? chart.getAttribute('width') : null,
              };
            }
          });

          // 3. Fallback path omits pre-sanitize height so removed media does not leave blank tail.
          const fallbackCanvas = await html2canvas(card, {
            backgroundColor: '#151517',
            scale: 1,
            width: Math.ceil(rect.width),
            useCORS: false,
            imageTimeout: 0,
            logging: false,
            removeContainer: true,
            ignoreElements: isImageExportFallbackIgnoredElement,
            onclone(clonedDoc) {
              bakeImageExportDocument(clonedDoc, exportId, card, isImageExportFallbackIgnoredElement);
              sanitizeImageExportDocument(clonedDoc, exportId);
            }
          });
          card.removeAttribute('data-image-export-id');
          return {
            cSpace,
            cTransparent,
            cMix,
            reusedCanvas: canvasRef1 === canvasRef2 && !!canvasRef1,
            svgInfo,
            fullHeight,
            fallbackHeight: fallbackCanvas.height,
          };
        }"""
    )
    assert probe["cSpace"].startswith("rgba(255, 255, 255, 0.5")
    assert probe["cTransparent"] == ""
    assert probe["cMix"] == "rgb(200, 100, 50)"
    assert probe["reusedCanvas"] is True
    assert probe["svgInfo"]["fill"] == "rgb(50, 150, 250)"
    assert probe["svgInfo"]["fillPriority"] == "important"
    assert probe["svgInfo"]["stroke"] == "rgb(255, 255, 255)"
    assert probe["svgInfo"]["strokePriority"] == "important"
    assert probe["svgInfo"]["paddingPriority"] == ""
    assert probe["svgInfo"]["svgAttrW"] == "200"
    assert probe["fallbackHeight"] < probe["fullHeight"] - 250, (
        f"fallback export kept stale pre-sanitize height: {probe}"
    )
