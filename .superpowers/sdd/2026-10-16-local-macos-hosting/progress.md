# SDD ledger — plan: docs/superpowers/plans/2026-10-16-local-macos-hosting.md

Pre-flight: Task 1 deployment docs feed Task 4 activation handoff; aligned with spec.
Pre-flight: Task 2 helper feeds Task 3 runtime installation and Task 4 activation; interfaces match.
Pre-flight: Task 3 generated runtime files feed Task 4 validation/activation; interfaces match.
Ruling: Task 2 names `.venv/bin/pytest` before Task 3 creates `.venv`; create the Python 3.12 venv and install dev dependencies as preflight tooling before Task 2 — no product behavior changes — cost if wrong: only local ignored tooling must be recreated.
