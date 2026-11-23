import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import test from 'node:test';

const site = path => new URL(`../docs-site/${path}`, import.meta.url);
const read = path => readFileSync(site(path), 'utf8');

const LEGACY_DOMAIN_STYLES = [
  'control-community.css',
  'control-content.css',
  'control-utilities.css',
  'control-analytics-workflows.css',
  'control-mappings.css',
  'control-secondary.css',
];

test('Control loads one canonical feature stylesheet instead of six historical domain layers', () => {
  const html = read('control.html');
  const app = read('control-app.js');
  assert.equal(html.includes('/control-features.css?v='), true);
  assert.equal(html.includes('/styles.css'), false, 'Control should not inherit the public-site stylesheet');
  assert.equal(html.includes('/control-emoji-picker.css'), false, 'emoji picker rule belongs in the canonical feature stylesheet');
  for (const file of LEGACY_DOMAIN_STYLES) {
    assert.equal(existsSync(site(file)), false, `${file} should be deleted`);
    assert.equal(app.includes(file), false, `${file} should not be dynamically injected`);
  }
});

test('core Control CSS no longer contains the pre-redesign shell or transitional override stack', () => {
  const css = read('control.css');
  for (const marker of [
    'Foundation R2 transitional shell repairs',
    'Sidebar polish R1',
    'Control UI/UX refinements R2 shared language',
    '--control-rail-width',
    '--control-page-max',
    '.control-page-section',
    '.control-read-summary',
    '.control-state-chip',
  ]) assert.equal(css.includes(marker), false, marker);
});

test('Control presentation uses only approved routine Figtree weights', () => {
  const css = `${read('control.css')}
${read('control-features.css')}`;
  assert.equal(/font-weight:\s*(?:650|680|700|720|750|800|900)/.test(css), false);
  assert.equal(/font:\s*(?:650|680|700|720|750|800|900)/.test(css), false);
});

test('canonical feature stylesheet rejects legacy visual aliases and card chrome', () => {
  const css = read('control-features.css');
  for (const token of ['var(--panel', 'var(--line', 'var(--muted', 'var(--text)', 'var(--control-card-shadow)']) {
    assert.equal(css.includes(token), false, token);
  }
  assert.equal(/\.(?:community|content|utility)-[^,{]*(?:summary-card|field-card|question-card|admin-surface)[^{]*\{[^}]*box-shadow/s.test(css), false);
});

