import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const controlCss = readFileSync(new URL('../docs-site/control.css', import.meta.url), 'utf8');
const controlHtml = readFileSync(new URL('../docs-site/control.html', import.meta.url), 'utf8');

test('Control owns an independent semantic light and dark theme without handbook CSS', () => {
  assert.doesNotMatch(controlHtml, /href=["']\/styles\.css/);
  assert.match(controlCss, /--surface-page:#f7f7f5/);
  assert.match(controlCss, /html\[data-theme="dark"\]/);
  assert.match(controlCss, /--surface-page:#0d0d0f/);
  assert.match(controlCss, /--text-primary:/);
  assert.match(controlCss, /--stroke-subtle:/);
});

test('Control shell stylesheet URL is cache-busted for the canonical single-layer contract', () => {
  assert.match(controlHtml, /href=["']\/control\.css\?v=12["']/);
  assert.doesNotMatch(controlHtml, /control-(?:community|content|utilities|analytics-workflows|mappings|secondary|emoji-picker)\.css/);
});
