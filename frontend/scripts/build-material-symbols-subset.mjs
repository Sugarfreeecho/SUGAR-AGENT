#!/usr/bin/env node
/**
 * Build a minimal offline Material Symbols Rounded WOFF2 subset for SugarAgent.
 *
 * - Source: node_modules/material-symbols/material-symbols-rounded.woff2
 * - Pins wght=300, GRAD=0, opsz=20 and preserves FILL=0..1 so icons smoothly
 *   transition from outlined (FILL 0) to filled (FILL 1) on hover/active states.
 * - Retains GSUB ligatures ONLY for the exact icons listed in ICON_NAMES so
 *   markup stays readable (<span class="ms">settings</span>) while keeping the
 *   WOFF2 bundle tiny (<35 KB).
 * - Self-verifies every single icon ligature against the generated WOFF2.
 */

import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const fontverter = require('fontverter');

const __dirname = dirname(fileURLToPath(import.meta.url));
const FRONTEND_DIR = resolve(__dirname, '..');
const SOURCE_WOFF2 = resolve(FRONTEND_DIR, 'node_modules/material-symbols/material-symbols-rounded.woff2');
const OUTPUT_WOFF2 = resolve(FRONTEND_DIR, 'public/assets/fonts/material-symbols-rounded.woff2');
const EXTENSION_WOFF2 = resolve(FRONTEND_DIR, '../browser-extension/public/assets/fonts/material-symbols-rounded.woff2');

export const ICON_NAMES = [
  // Navigation, panels & windows
  'settings', 'menu', 'close', 'add', 'remove', 'refresh', 'search', 'manage_search',
  'tune', 'more_horiz', 'more_vert',
  'arrow_back', 'arrow_forward', 'arrow_upward', 'arrow_downward',
  'chevron_left', 'chevron_right', 'keyboard_arrow_down', 'keyboard_arrow_up',
  'expand_more', 'expand_less', 'unfold_more', 'unfold_less',
  'fullscreen', 'fullscreen_exit', 'open_in_full', 'close_fullscreen',
  'right_panel_open', 'right_panel_close', 'left_panel_open', 'left_panel_close',
  'splitscreen_right', 'dock_to_right', 'dock_to_left',
  'open_in_new', 'logout', 'subdirectory_arrow_left', 'keyboard_return',

  // Chat, composer, media & actions
  'send', 'stop', 'stop_circle', 'reply', 'progress_activity',
  'attach_file', 'mic', 'mic_off', 'graphic_eq',
  'content_copy', 'ios_share', 'download', 'upload',
  'delete', 'edit', 'call_split', 'fork_right',
  'volume_up', 'volume_off', 'pause', 'play_arrow', 'play_circle', 'replay',
  'undo', 'redo', 'clear_all', 'ink_eraser', 'translate',
  'check', 'check_circle', 'cancel', 'block', 'power_settings_new',
  'keep', 'keep_off', 'star', 'notifications', 'notifications_unread',
  'add_circle', 'edit_square',

  // Files, folders, preview & code
  'folder', 'folder_open', 'create_new_folder', 'drive_folder_upload', 'folder_managed',
  'description', 'article', 'image', 'code', 'visibility', 'visibility_off',
  'zoom_in', 'zoom_out', 'view_real_size', 'fit_screen',
  'difference', 'checklist', 'history', 'terminal',

  // Security, settings, plugins & status
  'shield', 'verified_user', 'gpp_good', 'gpp_maybe',
  'warning', 'info', 'error', 'help', 'bolt',
  'drag_indicator', 'calendar_today', 'schedule', 'event_repeat',
  'bar_chart', 'target', 'grid_view', 'web_asset', 'tab', 'account_tree', 'menu_book',
  'language', 'extension', 'neurology', 'auto_awesome', 'webhook', 'dns', 'tag',
  'network_check', 'fact_check', 'restart_alt', 'archive', 'link',
];

const HB_MEMORY_MODE_WRITABLE = 2;
const HB_SUBSET_SETS_LAYOUT_FEATURE_TAG = 6;
const HB_SUBSET_FLAGS_NO_HINTING = 0x00000001;
const HB_SUBSET_FLAGS_NO_LAYOUT_CLOSURE = 0x00000200;

function HB_TAG(str) {
  return str.split('').reduce((acc, ch) => (acc << 8) + ch.charCodeAt(0), 0);
}

async function loadHarfbuzzShaper() {
  return await import('harfbuzzjs');
}

function shapeIconGids(hb, sfntBuffer, names) {
  const blob = new hb.Blob(new Uint8Array(sfntBuffer));
  const face = new hb.Face(blob, 0);
  const font = new hb.Font(face);
  const results = new Map();
  const missing = [];

  for (const name of names) {
    const buffer = new hb.Buffer();
    buffer.addText(name);
    buffer.guessSegmentProperties();
    hb.shape(font, buffer);
    const glyphs = buffer.getGlyphInfos();
    if (glyphs.length !== 1 || glyphs[0].codepoint === 0) {
      missing.push({ name, glyphs });
    } else {
      results.set(name, glyphs[0].codepoint);
    }
  }

  return { results, missing };
}

async function subsetWithHarfbuzz(sfntBuffer, asciiChars, glyphIds) {
  const wasmBytes = await readFile(require.resolve('harfbuzzjs/dist/harfbuzz-subset.wasm'));
  const { instance: { exports: hb } } = await WebAssembly.instantiate(wasmBytes);
  hb._initialize();

  const getHeapU8 = () => new Uint8Array(hb.memory.buffer);
  const input = hb.hb_subset_input_create_or_fail();
  if (!input) throw new Error('hb_subset_input_create_or_fail returned 0');

  const ptr = hb.malloc(sfntBuffer.byteLength);
  getHeapU8().set(new Uint8Array(sfntBuffer), ptr);
  const blob = hb.hb_blob_create(ptr, sfntBuffer.byteLength, HB_MEMORY_MODE_WRITABLE, 0, 0);
  const face = hb.hb_face_create(blob, 0);
  hb.hb_blob_destroy(blob);

  // Keep only ligature feature (`liga`, `rlig`, `calt` if present)
  const features = hb.hb_subset_input_set(input, HB_SUBSET_SETS_LAYOUT_FEATURE_TAG);
  hb.hb_set_clear(features);
  for (const tag of ['liga', 'rlig', 'calt']) {
    hb.hb_set_add(features, HB_TAG(tag));
  }

  // Disable GSUB closure so ASCII input characters do not pull in all ~3,900 ligatures.
  const flags = hb.hb_subset_input_get_flags(input) | HB_SUBSET_FLAGS_NO_LAYOUT_CLOSURE | HB_SUBSET_FLAGS_NO_HINTING;
  hb.hb_subset_input_set_flags(input, flags);

  // Keep ASCII characters required as ligature input tokens.
  const unicodes = hb.hb_subset_input_unicode_set(input);
  for (const ch of asciiChars) {
    hb.hb_set_add(unicodes, ch.codePointAt(0));
  }

  // Keep only the explicitly resolved icon glyph IDs.
  const glyphs = hb.hb_subset_input_glyph_set(input);
  for (const gid of glyphIds) {
    hb.hb_set_add(glyphs, gid);
  }

  // Pin wght=300, GRAD=0, opsz=20 while keeping FILL variable across 0..1.
  const pins = { wght: 300, GRAD: 0, opsz: 20 };
  for (const [axis, val] of Object.entries(pins)) {
    if (!hb.hb_subset_input_pin_axis_location(input, face, HB_TAG(axis), val)) {
      throw new Error(`Failed to pin axis ${axis}=${val}`);
    }
  }
  if (!hb.hb_subset_input_set_axis_range(input, face, HB_TAG('FILL'), 0, 1, 0)) {
    throw new Error('Failed to keep FILL axis range [0..1]');
  }

  let subset;
  try {
    subset = hb.hb_subset_or_fail(face, input);
    if (!subset) throw new Error('hb_subset_or_fail returned 0');
  } finally {
    hb.hb_subset_input_destroy(input);
  }

  const outBlob = hb.hb_face_reference_blob(subset);
  const outPtr = hb.hb_blob_get_data(outBlob, 0);
  const outLen = hb.hb_blob_get_length(outBlob);
  const outSfnt = Buffer.from(getHeapU8().subarray(outPtr, outPtr + outLen));

  hb.hb_blob_destroy(outBlob);
  hb.hb_face_destroy(subset);
  hb.hb_face_destroy(face);
  hb.free(ptr);
  return outSfnt;
}

async function main() {
  const uniqueNames = [...new Set(ICON_NAMES)].sort();
  const sourceWoff2 = await readFile(SOURCE_WOFF2);
  const sourceSfnt = await fontverter.convert(sourceWoff2, 'truetype');

  const hb = await loadHarfbuzzShaper();
  const { results, missing } = shapeIconGids(hb, sourceSfnt, uniqueNames);
  if (missing.length) {
    throw new Error(
      'Invalid/unshaped Material Symbols names:\n' +
      missing.map(m => `  - ${m.name} => ${JSON.stringify(m.glyphs)}`).join('\n')
    );
  }

  const asciiChars = new Set([' ']);
  for (const name of uniqueNames) {
    for (const ch of name) asciiChars.add(ch);
  }

  const subsetSfnt = await subsetWithHarfbuzz(sourceSfnt, asciiChars, results.values());
  const subsetWoff2 = await fontverter.convert(subsetSfnt, 'woff2', 'truetype');

  // Self-verify: re-shape every icon name against the generated subset SFNT.
  const verify = shapeIconGids(hb, subsetSfnt, uniqueNames);
  if (verify.missing.length) {
    throw new Error(
      'Subset verification failed for icons:\n' +
      verify.missing.map(m => `  - ${m.name} => ${JSON.stringify(m.glyphs)}`).join('\n')
    );
  }

  await mkdir(dirname(OUTPUT_WOFF2), { recursive: true });
  await writeFile(OUTPUT_WOFF2, subsetWoff2);
  await mkdir(dirname(EXTENSION_WOFF2), { recursive: true });
  await writeFile(EXTENSION_WOFF2, subsetWoff2);

  const kb = (subsetWoff2.byteLength / 1024).toFixed(1);
  console.log(
    `[material-symbols] Generated ${OUTPUT_WOFF2}\n` +
    `  synced: ${EXTENSION_WOFF2}\n` +
    `  icons:  ${uniqueNames.length} (100% ligature-verified)\n` +
    `  axes:   Rounded · wght=300 · GRAD=0 · opsz=20 · FILL=0..1\n` +
    `  size:   ${subsetWoff2.byteLength} bytes (${kb} KB, reduced from ${(sourceWoff2.byteLength / 1024 / 1024).toFixed(2)} MB)`
  );
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
