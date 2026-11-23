import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import test from 'node:test';

const docsSiteUrl = new URL('../docs-site/', import.meta.url);
const stylesheets = readdirSync(docsSiteUrl).filter(name => /^control.*\.css$/.test(name)).sort();
const css = readFileSync(new URL('../docs-site/control.css', import.meta.url), 'utf8');

test('Control has exactly one canonical stylesheet', () => {
  assert.deepEqual(stylesheets, ['control.css']);
});

test('Control uses only approved Figtree weights', () => {
  const weights = [...css.matchAll(/font-weight:(\d+)/g)].map(match => Number(match[1]));
  assert.equal(weights.every(weight => [400, 500, 600].includes(weight)), true);
});

test('Control keeps 12px as the metadata floor and 13px for routine controls', () => {
  const sizes = [...css.matchAll(/font-size:(\d+)px/g)].map(match => Number(match[1]));
  assert.equal(sizes.length > 0, true);
  assert.equal(Math.min(...sizes), 12);
  assert.match(css, /control-account-copy small\{[^}]*font-size:12px/);
  assert.match(css, /control-resource-row small,[^\{]*\{[^}]*font-size:12px/);
  assert.match(css, /control-button,[^\{]*\{[^}]*font:[^;]*13px/);
  assert.match(css, /control-nav-domain>button,[^\{]*\{[^}]*font-size:13px/);
});
