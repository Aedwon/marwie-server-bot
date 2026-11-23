import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { identityMarkup, navigationMarkup } from '../docs-site/control-components.js';
import { createNavigationState, navigationModel } from '../docs-site/control-navigation.js';
import { destinationForPath } from '../docs-site/control-router.js';

const controlApp = readFileSync(new URL('../docs-site/control-app.js', import.meta.url), 'utf8');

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
  const model = navigationModel(
    destinationForPath('/control/community/reputation'),
    'engagement',
  );

  assert.deepEqual(
    model.primary.map(item => item.key),
    ['engagement', 'publishing', 'support-safety', 'insights', 'system'],
  );
  assert.deepEqual(
    model.secondary.map(item => item.path),
    ['/control/workflows/ticket-handling', '/control/workflows/events'],
  );
});

test('feature-group markup has no disclosure glyph and marks the current destination independently', () => {
  const model = navigationModel(
    destinationForPath('/control/community/reputation'),
    'publishing',
  );
  const markup = navigationMarkup(model);

  assert.doesNotMatch(markup, /⌄/);
  assert.match(markup, /data-domain="engagement"[\s\S]*?aria-current="page"/);
  assert.match(markup, /data-domain="publishing"[\s\S]*?aria-expanded="true"/);
  assert.doesNotMatch(markup, /control-nav-marker/);
  assert.match(markup, /Playbooks/);
});

test('parent clicks reveal only and ordinary route changes do not rebuild navigation', () => {
  const renderBlock = sourceBlock(
    controlApp,
    'function renderNavigation()',
    'function resetActivityController()',
  );
  const navigateBlock = sourceBlock(
    controlApp,
    'function navigate(',
    'function setStatus(',
  );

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


const controlHtml = readFileSync(new URL('../docs-site/control.html', import.meta.url), 'utf8');
const controlCss = readFileSync(new URL('../docs-site/control.css', import.meta.url), 'utf8');
const controlFeaturesCss = readFileSync(new URL('../docs-site/control-features.css', import.meta.url), 'utf8');

function cssRule(source, selector) {
  const selectorIndex = source.indexOf(`${selector} {`);
  assert.ok(selectorIndex >= 0, `missing CSS selector: ${selector}`);
  const open = source.indexOf('{', selectorIndex);
  const close = source.indexOf('}', open);
  assert.ok(open > selectorIndex && close > open, `malformed CSS selector: ${selector}`);
  return source.slice(open + 1, close);
}

test('footer brand and appearance controls match the approved compact presentation', () => {
  assert.match(controlHtml, /<span>Rob-bot Control Panel<\/span>/);
  assert.doesNotMatch(controlHtml, /<span>Rob-bot<small>Control<\/small><\/span>/);

  const start = controlHtml.indexOf('class="control-appearance"');
  const end = controlHtml.indexOf('</div>', start);
  const appearance = controlHtml.slice(start, end);
  assert.doesNotMatch(appearance, />Dark<|>Light<|>System</);
  assert.match(appearance, /aria-label="Dark theme"/);
  assert.match(appearance, /aria-label="Light theme"/);
  assert.match(appearance, /aria-label="Follow system theme"/);
  assert.match(appearance, /<svg[\s\S]*?<\/svg>/);
});

test('canonical route bodies are flat instead of legacy elevated cards', () => {
  for (const selector of ['.community-field-card', '.community-question-card', '.content-admin-surface', '.utility-editor-row', '.analytics-settings', '.mapping-editor-row']) {
    assert.equal(controlFeaturesCss.includes(selector), true, `missing ${selector}`);
  }
  for (const marker of ['--control-card-shadow', 'var(--panel', 'var(--line', 'var(--muted']) assert.equal(controlFeaturesCss.includes(marker), false, marker);
  assert.match(controlFeaturesCss, /\.community-field-card \{[^}]*background:\s*transparent/s);
  assert.match(controlFeaturesCss, /\.community-question-card \{[^}]*background:\s*transparent/s);
  assert.match(controlFeaturesCss, /\.content-admin-surface,[^}]*background:\s*transparent/s);
  assert.match(controlFeaturesCss, /\.utility-editor-row,[^}]*background:\s*transparent/s);
  assert.match(controlFeaturesCss, /\.analytics-settings \{[^}]*background:\s*transparent/s);
  assert.match(controlFeaturesCss, /\.mapping-editor-row \{[^}]*background:\s*transparent/s);
});

test('signed-out Discord login is a centered branded CTA with an inline logo', () => {
  const markup = identityMarkup({ authenticated: false }, null);
  assert.match(markup, /class="control-login"/);
  assert.match(markup, /<svg[^>]*viewBox="0 0 24 24"[^>]*aria-hidden="true"/);
  assert.match(markup, /Sign in with Discord/);

  const loginRule = cssRule(controlCss, '.control-identity > .control-login');
  assert.match(loginRule, /width:\s*100%/);
  assert.match(loginRule, /justify-content:\s*center/);
  assert.match(loginRule, /background:\s*#5865f2/i);
  assert.match(loginRule, /font-weight:\s*600/);
  assert.match(loginRule, /border:\s*0/);

  const iconRule = cssRule(controlCss, '.control-login svg');
  assert.match(iconRule, /fill:\s*currentColor/);
});

test('navigation, theme, and action controls expose hover pressed focus and reduced-motion feedback', () => {
  assert.match(controlCss, /control-nav-reflow[\s\S]*?190ms[\s\S]*?var\(--ease-standard\)/);
  assert.match(controlCss, /control-nav-children-reveal[\s\S]*?120ms/);
  assert.match(controlCss, /control-nav-domain[^}]*button:active|control-nav-domain[^}]*button:not\(\[disabled\]\):active/);
  assert.match(controlCss, /transform:\s*scale\(\.985\)/);
  assert.match(controlCss, /control-appearance button:hover/);
  assert.match(controlCss, /control-appearance button:active/);
  assert.match(controlCss, /control-appearance button[\s\S]*?42px/);
  assert.match(controlCss, /focus-visible/);
  assert.match(controlCss, /prefers-reduced-motion:\s*reduce/);
});
