# Control Canonical Style Cleanup Decision

Date: 2026-10-17
Status: Approved by user instruction to fully remove the remaining old Control style

## Problem

The completed Control redesign still loads the public handbook `styles.css` and dynamically injects six older domain-specific Control stylesheets. Those stylesheets still define the previous card, shadow, mapping-summary, typography, and feature-layout language. The newer design system is therefore layered on top of legacy presentation instead of replacing it.

## Decision

Control has one canonical visual layer: `docs-site/control.css`.

- `/control` must not load the handbook `/styles.css`.
- `control-app.js` must not dynamically inject domain CSS.
- `control-community.css`, `control-content.css`, `control-utilities.css`, `control-analytics-workflows.css`, `control-mappings.css`, `control-secondary.css`, and `control-emoji-picker.css` are removed after their still-needed layout/accessibility rules are migrated into `control.css`.
- Feature JavaScript may retain domain-specific class names for behavior/readability, but their visual contract is owned centrally by `control.css`.
- The October 16 Control design system remains authoritative. No old card/shadow language is preserved merely for compatibility.
- Public handbook/docs pages continue to use `styles.css`; this decision only isolates Control from it.

## Acceptance

All 19 canonical Control routes must render from the single canonical stylesheet without legacy CSS assets, the full web suite must pass, and localhost visual review must show a coherent final design in wide, narrow, and mobile states.
