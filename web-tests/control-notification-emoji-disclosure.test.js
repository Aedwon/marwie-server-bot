import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

test('notification emoji picker hides the native disclosure marker and keeps the custom chevron', () => {
  const html = readFileSync(new URL('../docs-site/control.html', import.meta.url), 'utf8');
  const css = readFileSync(new URL('../docs-site/control.css', import.meta.url), 'utf8');
  const source = readFileSync(new URL('../docs-site/control-utilities.js', import.meta.url), 'utf8');
  assert.doesNotMatch(html, /control-emoji-picker\.css/);
  assert.match(css, /\.utility-emoji-combobox>summary\{[^}]*list-style:none/);
  assert.match(css, /\.utility-emoji-combobox>summary::-webkit-details-marker\{display:none\}/);
  assert.match(source, /class="utility-emoji-chevron"/);
});
