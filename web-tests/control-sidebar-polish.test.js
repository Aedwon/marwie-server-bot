import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { identityMarkup, navigationMarkup } from '../docs-site/control-components.js';
import { createNavigationState, navigationModel } from '../docs-site/control-navigation.js';
import { destinationForPath } from '../docs-site/control-router.js';

const controlApp = readFileSync(new URL('../docs-site/control-app.js', import.meta.url), 'utf8');
const controlHtml = readFileSync(new URL('../docs-site/control.html', import.meta.url), 'utf8');
const controlCss = readFileSync(new URL('../docs-site/control.css', import.meta.url), 'utf8');

function sourceBlock(source, start, end) {
  const startIndex = source.indexOf(start);
  const endIndex = source.indexOf(end, startIndex);
  assert.ok(startIndex >= 0, `missing source block start: ${start}`);
  assert.ok(endIndex > startIndex, `missing source block end: ${end}`);
  return source.slice(startIndex, endIndex);
}

test('revealing a feature group changes only the revealed menu', () => {
  const state = createNavigationState({ currentPath: '/control/community/reputation' });
  state.revealDomain('publishing');
  assert.equal(state.current.path, '/control/community/reputation');
  assert.equal(state.expandedDomain, 'publishing');
  assert.equal(state.lastByDomain.community, '/control/community/reputation');
});

test('feature-first groups own primary navigation and Playbooks stay secondary', () => {
  const model = navigationModel(destinationForPath('/control/community/reputation'), 'engagement');
  assert.deepEqual(model.primary.map(item => item.key), ['engagement', 'publishing', 'support-safety', 'insights', 'system']);
  assert.deepEqual(model.secondary.map(item => item.path), ['/control/workflows/ticket-handling', '/control/workflows/events']);
});

test('feature-group markup has no disclosure glyph and marks the current destination independently', () => {
  const model = navigationModel(destinationForPath('/control/community/reputation'), 'publishing');
  const markup = navigationMarkup(model);
  assert.doesNotMatch(markup, /⌄/);
  assert.match(markup, /data-domain="engagement"[\s\S]*?aria-current="page"/);
  assert.match(markup, /data-domain="publishing"[\s\S]*?aria-expanded="true"/);
  assert.doesNotMatch(markup, /control-nav-marker/);
  assert.match(markup, /Playbooks/);
});

test('parent clicks reveal only and ordinary route changes do not rebuild navigation', () => {
  const renderBlock = sourceBlock(controlApp, 'function renderNavigation()', 'function resetActivityController()');
  const navigateBlock = sourceBlock(controlApp, 'function navigate(', 'function setStatus(');
  assert.match(renderBlock, /revealNavigationDomain\(button\.dataset\.domainSelect\)/);
  assert.match(controlApp, /navState\.revealDomain\(domainKey\)/);
  assert.doesNotMatch(renderBlock, /navigate\(destination\.path\)/);
  assert.doesNotMatch(navigateBlock, /renderNavigation\(\)/);
});

test('revealing a different section uses the approved reflow hooks only for section changes', () => {
  assert.match(controlApp, /function revealNavigationDomain\(/);
  assert.match(controlApp, /getBoundingClientRect\(\)/);
  assert.match(controlApp, /requestAnimationFrame\(/);
  assert.match(controlApp, /control-nav-reflow/);
  assert.match(controlApp, /control-nav-children-reveal/);
});

test('footer brand and appearance controls match the approved compact presentation', () => {
  assert.match(controlHtml, /<span>Rob-bot Control Panel<\/span>/);
  assert.match(controlHtml, /aria-label="Dark theme"/);
  assert.match(controlHtml, /aria-label="Light theme"/);
  assert.match(controlHtml, /aria-label="Follow system theme"/);
});

test('routine Control feature surfaces are flat instead of legacy elevated cards', () => {
  assert.match(controlCss, /community-summary-card[\s\S]*?background:transparent[\s\S]*?box-shadow:none[\s\S]*?border-radius:0/);
  assert.doesNotMatch(controlCss, /--control-card-shadow/);
  assert.doesNotMatch(controlCss, /Legacy Control aliases/);
});

test('signed-out Discord login is a centered branded CTA with an inline logo', () => {
  const markup = identityMarkup({ authenticated: false }, null);
  assert.match(markup, /class="control-login"/);
  assert.match(markup, /<svg[^>]*viewBox="0 0 24 24"[^>]*aria-hidden="true"/);
  assert.match(markup, /Sign in with Discord/);
  for (const rule of [/\.control-login\{[^}]*width:100%/, /\.control-login\{[^}]*justify-content:center/, /\.control-login\{[^}]*background:#5865f2/, /\.control-login\{[^}]*font-weight:600/, /\.control-login\{[^}]*border:0/]) assert.match(controlCss, rule);
});

test('navigation, theme, and action controls expose interaction and reduced-motion feedback', () => {
  assert.match(controlCss, /control-nav-marker/);
  assert.match(controlCss, /control-nav-children-reveal/);
  assert.match(controlCss, /transform:scale\(\.985\)/);
  assert.match(controlCss, /control-appearance button:hover/);
  assert.match(controlCss, /control-appearance button:active/);
  assert.match(controlCss, /focus-visible/);
  assert.match(controlCss, /prefers-reduced-motion: reduce/);
});
