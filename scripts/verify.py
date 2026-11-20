from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TZ_PATTERNS = (
    "tests/test_analytics*.py",
    "tests/test_control*.py",
    "tests/test_database_url.py",
    "tests/test_db_foundations.py",
    "tests/test_passive_telemetry.py",
    "tests/test_stage5_durability_migrations.py",
)


@dataclass(frozen=True, slots=True)
class GateResult:
    name: str
    passed: bool
    duration_s: float
    returncode: int


def collect_tz_targets(root: Path) -> list[str]:
    matched: set[Path] = set()
    for pattern in TZ_PATTERNS:
        matched.update(path for path in root.glob(pattern) if path.is_file())
    return sorted(path.relative_to(root).as_posix() for path in matched)


def _run_gate(
    name: str,
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
) -> GateResult:
    print(f"==> [{name}] {' '.join(cmd)}", flush=True)
    started = time.monotonic()
    completed = subprocess.run(cmd, cwd=str(ROOT), env=env, check=False)
    elapsed = time.monotonic() - started
    return GateResult(
        name=name,
        passed=completed.returncode == 0,
        duration_s=elapsed,
        returncode=completed.returncode,
    )


def _run_alembic_temp_gate() -> GateResult:
    name = "alembic upgrade head (temp DB)"
    with tempfile.TemporaryDirectory(prefix="marwie-verify-") as tmp_dir:
        db_path = Path(tmp_dir) / "verify.db"
        cmd = [sys.executable, "-m", "alembic", "upgrade", "head"]
        env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}"}
        result = _run_gate(name, cmd, env=env)
        if result.passed and not db_path.is_file():
            print(f"ERROR: expected temp database file was not created: {db_path}", file=sys.stderr)
            return GateResult(
                name=name,
                passed=False,
                duration_s=result.duration_s,
                returncode=1,
            )
        return result


def _print_summary(results: list[GateResult]) -> None:
    print("\nVerification Summary:")
    for result in results:
        status = "PASS" if result.passed else f"FAIL (exit {result.returncode})"
        print(f"  - {result.name}: {status} ({result.duration_s:.2f}s)")


def main() -> int:
    tz_targets = collect_tz_targets(ROOT)
    if not tz_targets:
        print("ERROR: no timezone-sensitive test modules matched.", file=sys.stderr)
        return 1

    gates: list[tuple[str, list[str], dict[str, str] | None]] = [
        ("pytest", [sys.executable, "-m", "pytest"], None),
        (
            "pytest (TZ=Asia/Manila)",
            [sys.executable, "-m", "pytest", *tz_targets],
            {**os.environ, "TZ": "Asia/Manila"},
        ),
        ("ruff check", [sys.executable, "-m", "ruff", "check", "."], None),
        ("ruff format --check", [sys.executable, "-m", "ruff", "format", "--check", "."], None),
        ("mypy", [sys.executable, "-m", "mypy", "src", "tests"], None),
        (
            "compileall",
            [sys.executable, "-m", "compileall", "-q", "src", "tests", "migrations", "main.py"],
            None,
        ),
    ]

    results: list[GateResult] = []
    for name, cmd, env in gates:
        result = _run_gate(name, cmd, env=env)
        results.append(result)
        if not result.passed:
            _print_summary(results)
            return result.returncode or 1

    alembic_result = _run_alembic_temp_gate()
    results.append(alembic_result)
    _print_summary(results)
    if not alembic_result.passed:
        return alembic_result.returncode or 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
