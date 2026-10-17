import { identityMarkup, navigationMarkup, pageMarkup } from './control-components.js';
import { installAccountMenu } from './control-account.js';
import { registerContentPages } from './control-content.js';
import { registerAnalyticsPage } from './control-analytics.js';
import { registerCommunityPages } from './control-community.js';
import { registerMappingPages } from './control-mappings.js';
import { registerUtilitiesPages } from './control-utilities.js';
import { installThemeControls } from './control-theme.js';
import { installContextDrawerController, syncContextAvailability } from './control-layout.js';
import { createChangesTrayController } from './control-tray.js';
import { createNavigationState, installDrawerController, navigationModel } from './control-navigation.js';
import { navGroupForPath, resolveControlRoute } from './control-router.js';
import { createActivityController, installActivityPage } from './control-secondary.js';
import { registerWorkflowPages, workflowPageMarkup } from './control-workflows.js';
import {
  controlState,
  hydrateControlPages,
  installControlStateGuards,
  installRegisteredControlPage,
  renderRegisteredControlContext,
  renderRegisteredControlPage,
} from './control-page-registry.js';
import {
  enqueueControlAction,
  enqueuePageSave,
  loadActivity,
  loadGuildState,
  waitForAction,
} from './control-api.js';

const ROUTE_KEY = 'rob-control-last-route';
const DOMAIN_ROUTE_KEY = 'rob-control-last-domain-routes';
const EXPANDED_KEY = 'rob-control-expanded-domain';
const NAV_QUERY = '(max-width: 899px)';
const CONTEXT_QUERY = '(max-width: 1199px)';

const shell = {
  nav: document.querySelector('#controlNavContent'),
  drawer: document.querySelector('#controlNavDrawer'),
  menu: document.querySelector('#controlMenuButton'),
  close: document.querySelector('#controlNavClose'),
  main: document.querySelector('#controlMain'),
  identity: document.querySelector('#controlIdentity'),
  tray: document.querySelector('#controlChangesTray'),
  contextDrawer: document.querySelector('#controlContextDrawer'),
  context: document.querySelector('#controlContext'),
  contextButton: document.querySelector('#controlContextButton'),
  contextClose: document.querySelector('#controlContextClose'),
};

const navMedia = matchMedia(NAV_QUERY);
const contextMedia = matchMedia(CONTEXT_QUERY);

let session = null;
let guild = null;
let guildState = null;
let snapshot = null;
let removeAccountMenu = () => {};
let removePageInteractions = () => {};
let activityController = null;
let activityGuildId = null;

function installDomainStyles({ marker, href }) {
  if (document.querySelector(`link[${marker}]`)) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = href;
  link.setAttribute(marker, 'true');
  document.head.append(link);
}

installDomainStyles({ marker: 'data-control-community-styles', href: '/control-community.css?v=1' });
installDomainStyles({ marker: 'data-control-content-styles', href: '/control-content.css?v=2' });
installDomainStyles({ marker: 'data-control-utilities-styles', href: '/control-utilities.css?v=1' });
installDomainStyles({ marker: 'data-control-analytics-workflows-styles', href: '/control-analytics-workflows.css?v=1' });
installDomainStyles({ marker: 'data-control-mappings-styles', href: '/control-mappings.css?v=1' });
installDomainStyles({ marker: 'data-control-secondary-styles', href: '/control-secondary.css?v=1' });
registerCommunityPages();
registerContentPages();
registerUtilitiesPages();
registerAnalyticsPage();
registerWorkflowPages();
registerMappingPages();

const changesTray = createChangesTrayController({
  root: shell.tray,
  getDirtyPages: () => controlState.dirtyPages(),
});

function readJson(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key) || '') || fallback; } catch { return fallback; }
}

const rememberedRoute = localStorage.getItem(ROUTE_KEY);
const lastByDomain = readJson(DOMAIN_ROUTE_KEY, {});
const resolvedInitial = resolveControlRoute(location.pathname, rememberedRoute, lastByDomain);
const navState = createNavigationState({
  currentPath: resolvedInitial.path,
  lastByDomain,
  expandedDomain: localStorage.getItem(EXPANDED_KEY),
});

function persistNavigation() {
  localStorage.setItem(ROUTE_KEY, navState.current.path);
  localStorage.setItem(DOMAIN_ROUTE_KEY, JSON.stringify(navState.lastByDomain));
  localStorage.setItem(EXPANDED_KEY, navState.expandedDomain);
}

function navigationDomainSections() {
  return [...shell.nav.querySelectorAll('.control-nav-domain')];
}

function syncNavigationCurrentState() {
  shell.nav.querySelectorAll('[data-nav-path]').forEach(link => {
    if (link.dataset.navKey === 'resources') {
      const remembered = navState.lastByDomain.mappings || '/control/mappings/channels';
      link.href = remembered;
      link.dataset.navPath = remembered;
    }
    const matchesDomain = link.dataset.navMatchDomain && link.dataset.navMatchDomain === navState.current.domain;
    if (matchesDomain || link.dataset.navPath === navState.current.path) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });

  const currentGroup = navGroupForPath(navState.current.path)?.key || null;
  navigationDomainSections().forEach(section => {
    const current = section.dataset.domain === currentGroup;
    section.classList.toggle('control-nav-domain-current', current);
    const button = section.querySelector('[data-domain-select]');
    const existingMarker = button?.querySelector('.control-nav-marker');
    if (current && button && !existingMarker) {
      const marker = document.createElement('span');
      marker.className = 'control-nav-marker';
      marker.setAttribute('aria-hidden', 'true');
      button.prepend(marker);
    } else if (!current) {
      existingMarker?.remove();
    }
  });
}

function revealNavigationDomain(domainKey) {
  if (!domainKey || domainKey === navState.expandedDomain) return;
  const sections = navigationDomainSections();
  const before = new Map(sections.map(section => [
    section.dataset.domain,
    section.getBoundingClientRect(),
  ]));

  navState.revealDomain(domainKey);
  persistNavigation();

  sections.forEach(section => {
    const open = section.dataset.domain === navState.expandedDomain;
    section.classList.toggle('control-nav-domain-open', open);
    const button = section.querySelector('[data-domain-select]');
    const children = section.querySelector('.control-nav-children');
    button?.setAttribute('aria-expanded', String(open));
    if (!children) return;
    children.hidden = !open;
    if (open) {
      children.classList.remove('control-nav-children-reveal');
      void children.offsetWidth;
      children.classList.add('control-nav-children-reveal');
      setTimeout(() => children.classList.remove('control-nav-children-reveal'), 180);
    }
  });

  requestAnimationFrame(() => {
    sections.forEach(section => {
      const previous = before.get(section.dataset.domain);
      if (!previous) return;
      const deltaY = previous.top - section.getBoundingClientRect().top;
      if (Math.abs(deltaY) < 1) return;
      section.style.transition = 'none';
      section.style.transform = `translateY(${deltaY}px)`;
      requestAnimationFrame(() => {
        section.classList.add('control-nav-reflow');
        section.style.transition = '';
        section.style.transform = '';
        setTimeout(() => section.classList.remove('control-nav-reflow'), 240);
      });
    });
  });
}

function renderNavigation() {
  shell.nav.innerHTML = navigationMarkup(navigationModel(navState.current, navState.expandedDomain, navState.lastByDomain));
  shell.nav.querySelectorAll('a[href^="/control/"]').forEach(link => {
    link.addEventListener('click', event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      navigate(link.getAttribute('href'));
    });
  });
  shell.nav.querySelectorAll('[data-domain-select]').forEach(button => {
    button.addEventListener('click', () => {
      revealNavigationDomain(button.dataset.domainSelect);
    });
  });
}

function resetActivityController() {
  activityController = null;
  activityGuildId = null;
}

function ensureActivityController() {
  if (!session?.authenticated || !guild) return null;
  const guildId = String(guild.id);
  if (!activityController || activityGuildId !== guildId) {
    activityGuildId = guildId;
    activityController = createActivityController({
      guildId,
      actorId: session.user?.id || null,
      loadPage: (requestedGuildId, { cursor }) => loadActivity(requestedGuildId, { cursor }),
      onChange: () => {
        if (navState.current.path === '/control/activity') renderMain();
      },
    });
  }
  return activityController;
}

function renderMain() {
  removePageInteractions();
  removePageInteractions = () => {};

  const pageKey = navState.current.path;
  const activity = pageKey === '/control/activity' && session?.authenticated && guild
    ? ensureActivityController()
    : null;
  const registeredMarkup = session?.authenticated
    ? renderRegisteredControlPage(pageKey, { snapshot: guildState })
    : null;
  const workflowMarkup = session?.authenticated ? workflowPageMarkup(pageKey) : '';
  const contextMarkup = session?.authenticated
    ? renderRegisteredControlContext(pageKey, { snapshot: guildState })
    : '';

  syncContextAvailability({
    drawer: shell.contextDrawer,
    trigger: shell.contextButton,
    root: shell.context,
    markup: contextMarkup,
    mediaQuery: contextMedia,
  });

  shell.main.replaceChildren?.();
  shell.main.innerHTML = registeredMarkup ?? (workflowMarkup || pageMarkup(navState.current, {
    authenticated: Boolean(session?.authenticated),
    state: guildState,
    snapshot,
    activityState: activity?.state || null,
  }));
  shell.main.dataset.pageKey = pageKey;

  if (registeredMarkup !== null) {
    removePageInteractions = installRegisteredControlPage(pageKey, shell.main, {
      snapshot: guildState,
      contextRoot: shell.context,
      onSave: requestRegisteredPageSave,
      onApplySuggestions: requestMappingSuggestions,
      onAction: requestContentAction,
      onConfirm: message => window.confirm(message),
      rerender: renderMain,
    });
  } else if (activity) {
    removePageInteractions = installActivityPage(shell.main, activity);
  }
  shell.main.focus({ preventScroll: true });
  changesTray.render();
}

function navigate(path, { replace = false } = {}) {
  navState.select(resolveControlRoute(path, navState.current.path, navState.lastByDomain).path);
  persistNavigation();
  if (location.pathname !== navState.current.path) {
    history[replace ? 'replaceState' : 'pushState']({ control: true }, '', navState.current.path);
  }
  syncNavigationCurrentState();
  renderMain();
  if (navMedia.matches) shell.close.click();
  if (contextMedia.matches && shell.contextDrawer?.dataset.open === 'true') shell.contextClose?.click();
}

function setStatus(message, tone = '') {
  changesTray.setStatus(message, tone);
}

async function request(url, options = {}) {
  const response = await fetch(url, {
    credentials: 'same-origin',
    headers: { Accept: 'application/json', ...(options.headers || {}) },
    ...options,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status}).`);
  return data;
}

function mountIdentity(markup) {
  removeAccountMenu();
  shell.identity.innerHTML = markup;
  removeAccountMenu = installAccountMenu(shell.identity, {
    onSignOut: signOut,
  });
}

async function signOut() {
  if (!session?.authenticated || !session.csrf_token) return;
  try {
    await request('/api/logout', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Rob-CSRF': session.csrf_token,
      },
      body: '{}',
    });
  } catch (error) {
    setStatus(error.message, 'bad');
    return;
  }
  location.reload();
}

async function loadSession() {
  session = await request('/api/session');
  mountIdentity(identityMarkup(session, null));
  if (!session.authenticated) {
    guild = null;
    guildState = null;
    snapshot = null;
    resetActivityController();
    setStatus('Sign in to load server state.');
    renderMain();
    return;
  }

  // Product IA intentionally has no server selector. Control uses the first
  // installed/manageable Rob-bot guild returned by the authenticated session.
  guild = session.guilds?.[0] || null;
  mountIdentity(identityMarkup(session, guild));
  if (!guild) {
    resetActivityController();
    setStatus('No manageable Rob-bot server is available for this account.', 'bad');
    renderMain();
    return;
  }

  setStatus('Loading fresh server state…');
  try {
    const data = await loadGuildState(guild.id);
    guildState = data.state;
    snapshot = data.snapshot;
    hydrateControlPages(guildState, snapshot?.page_revisions || guildState?.meta?.page_revisions || {});
    setStatus(snapshot?.fresh ? 'Server state is current.' : 'Server state is unavailable.', snapshot?.fresh ? 'good' : 'bad');
  } catch (error) {
    guildState = null;
    snapshot = null;
    resetActivityController();
    setStatus(error?.message || 'Rob-bot could not provide fresh server state. Try again in a moment.', 'bad');
    renderMain();
    return;
  }
  renderMain();
}

function announcePageState(pageKey) {
  document.dispatchEvent(new CustomEvent('rob-control-page-state', {
    detail: { pageKey, state: controlState.get(pageKey) },
  }));
}

async function requestRegisteredPageSave(pageKey, request) {
  if (!session?.authenticated || !guild) return;
  controlState.markSaving(pageKey, request);
  announcePageState(pageKey);
  renderMain();
  try {
    const queued = await enqueuePageSave({
      guildId: guild.id,
      csrfToken: session.csrf_token,
      request,
    });
    const action = await waitForAction(queued.action.id);
    if (action.status === 'failed' || action.status === 'rejected') {
      controlState.markSaveError(pageKey, action.error || 'The page could not be saved.');
      announcePageState(pageKey);
      renderMain();
      return;
    }

    const data = await loadGuildState(guild.id);
    guildState = data.state;
    snapshot = data.snapshot;
    const revision = snapshot?.page_revisions?.[pageKey]
      || guildState?.meta?.page_revisions?.[pageKey]
      || action.result?.revision
      || action.result?.current_revision
      || null;
    controlState.reconcile(pageKey, action.result || { outcome: 'saved' }, guildState, revision);
    announcePageState(pageKey);
    renderMain();
    if (controlState.get(pageKey).status === 'saved') {
      setTimeout(() => {
        controlState.settleSaved(pageKey);
        announcePageState(pageKey);
        if (navState.current.path === pageKey) renderMain();
      }, 2500);
    }
  } catch (error) {
    controlState.markSaveError(pageKey, error.message);
    announcePageState(pageKey);
    renderMain();
  }
}

async function requestMappingSuggestions(payload) {
  if (!session?.authenticated || !guild) {
    throw new Error('Sign in and select a server before applying reviewed mappings.');
  }

  const queued = await enqueueControlAction({
    guildId: guild.id,
    csrfToken: session.csrf_token,
    actionType: 'apply_mapping_suggestions',
    payload,
  });
  const action = await waitForAction(queued.action.id);
  if (action.status === 'failed' || action.status === 'rejected') {
    throw new Error(action.error || 'The reviewed mappings could not be applied.');
  }

  const data = await loadGuildState(guild.id);
  guildState = data.state;
  snapshot = data.snapshot;
  hydrateControlPages(
    guildState,
    snapshot?.page_revisions || guildState?.meta?.page_revisions || {},
  );
  return { snapshot };
}

async function requestContentAction(action) {
  if (!session?.authenticated || !guild) {
    throw new Error('Sign in and select a server before publishing content.');
  }
  const queued = await enqueueControlAction({
    guildId: guild.id,
    csrfToken: session.csrf_token,
    actionType: action.actionType,
    payload: action.payload,
  });
  const completed = await waitForAction(queued.action.id);
  if (completed.status === 'failed' || completed.status === 'rejected') {
    throw new Error(completed.error || 'The content action could not be completed.');
  }

  const data = await loadGuildState(guild.id);
  guildState = data.state;
  snapshot = data.snapshot;
  hydrateControlPages(
    guildState,
    snapshot?.page_revisions || guildState?.meta?.page_revisions || {},
  );
  return completed.result || {};
}

window.addEventListener('popstate', () => {
  const destination = resolveControlRoute(location.pathname, navState.current.path, navState.lastByDomain);
  navState.select(destination.path);
  persistNavigation();
  syncNavigationCurrentState();
  renderMain();
});

installDrawerController({
  drawer: shell.drawer,
  trigger: shell.menu,
  closeButton: shell.close,
  mediaQuery: navMedia,
});
installContextDrawerController({
  drawer: shell.contextDrawer,
  trigger: shell.contextButton,
  closeButton: shell.contextClose,
  mediaQuery: contextMedia,
});
installThemeControls({
  root: document.documentElement,
  buttons: [...document.querySelectorAll('[data-theme-choice]')],
  media: matchMedia('(prefers-color-scheme: dark)'),
  storage: localStorage,
  themeColor: document.querySelector('meta[name="theme-color"]'),
});
installControlStateGuards({
  getCurrentPageKey: () => navState.current.path,
  onSave: requestRegisteredPageSave,
});
renderNavigation();

if (location.pathname !== resolvedInitial.path) history.replaceState({ control: true }, '', resolvedInitial.path);

loadSession().catch(error => {
  setStatus(error.message, 'bad');
  renderMain();
});
