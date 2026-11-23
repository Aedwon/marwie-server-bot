# Control Canonical Style Cleanup Plan

**Goal:** Remove the remaining legacy Control CSS architecture so the approved design system is the only visual source of truth on every Control route.

**Spec:** `docs/superpowers/specs/2026-10-16-control-design-system.md`

**Decision:** `docs/superpowers/decisions/2026-10-17-control-canonical-style-cleanup.md`

## Task 1 - Lock the regression in RED tests
- Add `web-tests/control-style-isolation.test.js`.
- Assert `control.html` does not load `/styles.css`.
- Assert `control-app.js` has no dynamic domain-style injection and no references to the legacy domain CSS files.
- Assert obsolete domain CSS files are absent.
- Assert `control.css` owns the global reset, canonical shell, feature primitives, responsive states, reduced motion, and forced-colors behavior.
- Run the focused test and confirm RED for the existing layered architecture.

## Task 2 - Remove legacy style loading
- Remove `/styles.css` and `control-emoji-picker.css` from `control.html`.
- Remove `installDomainStyles` and all six domain stylesheet injections from `control-app.js`.
- Add the missing reset/font/link/form defaults directly to `control.css`.

## Task 3 - Rebuild feature presentation in the canonical layer
- Replace legacy card/shadow presentation with flat sections, rows, tables, fields, lists, and contextual surfaces defined by the design system.
- Cover Community, Content, Utilities, Analytics/Workflows, Resources, Commands, Activity, and shared components in `control.css`.
- Preserve state semantics, form behavior, responsive drawers, async indicators, and accessibility.
- Remove obsolete legacy aliases where no longer needed.

## Task 4 - Delete obsolete Control CSS assets
- Delete `control-community.css`, `control-content.css`, `control-utilities.css`, `control-analytics-workflows.css`, `control-mappings.css`, `control-secondary.css`, and `control-emoji-picker.css`.
- Verify no repository references remain.

## Task 5 - Automated verification
- `npm run check:web`
- `npm run test:web` with zero failures
- `git diff --check`
- Verify every canonical Control route remains registered.

## Task 6 - Real localhost visual verification
- Serve the cleanup worktree on an isolated localhost port.
- Capture all 19 canonical routes with the real app modules/harness at wide desktop.
- Capture representative light, dark, 1050px, 390px, reduced-motion, and forced-colors states.
- Review actual screenshots for legacy cards/shadows, inconsistent type, clipping, or old mapping layouts. Fix findings before promotion.

## Task 7 - Promote to current local hosting
- Integrate only the verified cleanup commits into `ops/local-web-hosting-r1`, preserving its uncommitted SQLite/runtime work.
- Run the full web suite again in the live worktree.
- Restart only `com.aedwon.marwie-server-web`.
- Verify `http://127.0.0.1:8787/control` and `/healthz`.
- Do not restart the Discord bot or Cloudflare tunnel.
