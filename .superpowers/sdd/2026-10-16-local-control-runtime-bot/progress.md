# SDD ledger — plan: docs/superpowers/plans/2026-10-16-local-control-runtime-bot.md
Pre-flight: Task 1 produces control_worker_mode consumed by Task 2; contract matches approved spec. Task 2 produces always-on loop consumed by Task 3 verification.
Task 1: Ruling: bare pytest is unavailable on the runner; use the repository's uv + requirements-dev.txt toolchain for all Python verification — behavior is identical — cost if wrong: verification command drift only.
Task 1: complete (no commit by approved plan; tests: uv run --with-requirements requirements-dev.txt python -m pytest tests/test_control_local_worker.py -q -> 3 passed).
Task 2: complete (no commit by approved plan; focused 9 passed; full pytest 314 passed).
Task 3: pre-restart verification complete: full pytest 314 passed; Ruff check/format, mypy, compileall, git diff --check all passed.
Final self-review: no Critical or Important findings in bot diff. One background task owns polling+heartbeat; webhook rollback remains intact; background-task disable/cutover remains authoritative; unload contract is async and type-clean.
Runtime config: production.env has CONTROL_WORKER_MODE=always_on with mode 0600. Remaining gate: operator-only launchctl restart and live end-to-end verification.
Post-restart live verification: local/public web health 200; bot process running; 70-second snapshot heartbeat advanced with zero pending actions.
Authorized live durable Control refresh: queued -> completed, snapshot advanced, pending queue returned to zero.
Public OAuth initiation verified via /api/auth/start: HTTP 302 to Discord with redirect_uri https://aidevph.aedwon.site/api/auth/callback and identify guilds scope.
Remaining manual verification only: complete an actual Discord OAuth sign-in in a browser and confirm Control loads authenticated.
