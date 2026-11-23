import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';

const read = path => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

const obsoleteCss = [
  'docs-site/control-community.css',
  'docs-site/control-content.css',
  'docs-site/control-utilities.css',
  'docs-site/control-analytics-workflows.css',
  'docs-site/control-mappings.css',
  'docs-site/control-secondary.css',
  'docs-site/control-emoji-picker.css',
];

test('Control loads one canonical visual layer without handbook or legacy domain CSS', () => {
  const html = read('docs-site/control.html');
  const app = read('docs-site/control-app.js');
  assert.doesNotMatch(html, /href=["']\/styles\.css/);
  assert.doesNotMatch(html, /control-emoji-picker\.css/);
  assert.doesNotMatch(app, /installDomainStyles/);
  for (const path of obsoleteCss) {
    const filename = path.split('/').at(-1);
    assert.doesNotMatch(app, new RegExp(filename.replaceAll('.', '\\.')));
    assert.equal(existsSync(new URL(`../${path}`, import.meta.url)), false, `${path} must be deleted`);
  }
});

test('canonical Control CSS owns reset, all feature families, and accessibility states', () => {
  const css = read('docs-site/control.css');
  for (const contract of [
    /\/\*\s*Control canonical reset/,
    /\/\*\s*Canonical feature primitives/,
    /\.community-page/,
    /\.content-page/,
    /\.utility-page/,
    /\.analytics-page/,
    /\.mapping-page/,
    /\.workflow-page/,
    /\.control-commands-page/,
    /\.control-activity-page/,
    /@media \(prefers-reduced-motion: reduce\)/,
    /@media \(forced-colors: active\)/,
  ]) assert.match(css, contract);
  assert.doesNotMatch(css, /Legacy Control aliases/);
  assert.doesNotMatch(css, /--control-card-shadow/);
});
