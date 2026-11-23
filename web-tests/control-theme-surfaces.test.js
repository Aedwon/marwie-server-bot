import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const controlCss = readFileSync(new URL('../docs-site/control.css', import.meta.url), 'utf8');
const controlHtml = readFileSync(new URL('../docs-site/control.html', import.meta.url), 'utf8');

test('Control owns one standalone semantic surface token set', () => {
  for (const token of [
    '--surface-page',
    '--surface-primary',
    '--surface-secondary',
    '--text-primary',
    '--text-secondary',
    '--stroke-subtle',
    '--stroke-control',
  ]) assert.match(controlCss, new RegExp(token));
  assert.doesNotMatch(controlCss, /var\(--bg|var\(--panel|var\(--line|var\(--muted|var\(--text\)/);
});

test('Control shell assets are cache-busted for the canonical presentation cutover', () => {
  assert.match(controlHtml, /href=["']\/control\.css\?v=12["']/);
  assert.match(controlHtml, /href=["']\/control-features\.css\?v=1["']/);
  assert.match(controlHtml, /src=["']\/control-app\.js\?v=8["']/);
  assert.doesNotMatch(controlHtml, /\/styles\.css|control-emoji-picker\.css/);
});
