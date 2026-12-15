"""Run all tests and require the approved regression cases by pytest node ID."""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "checks" / "required-tests.txt"
MINIMUM = 1379


class ReleaseChecks:
    def __init__(self, required: set[str]) -> None:
        self.required = required
        self.collected: set[str] = set()
        self.passed: set[str] = set()
        self.incomplete: set[str] = set()

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.collected = {item.nodeid for item in session.items}
        missing = self.required - self.collected
        if missing:
            raise pytest.UsageError(
                f"Release blocked. Missing {len(missing)} required tests, including {min(missing)}"
            )

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.incomplete.update(item.nodeid for item in items)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if not report.passed or hasattr(report, "wasxfail"):
            self.incomplete.add(report.nodeid)
        elif report.when == "call":
            self.passed.add(report.nodeid)


def main() -> int:
    os.chdir(ROOT)
    required = set(BASELINE.read_text(encoding="utf-8").splitlines())
    if len(required) < MINIMUM:
        sys.exit(f"Release blocked. At least {MINIMUM} distinct required tests must be listed.")
    checks = ReleaseChecks(required)
    code = pytest.main(
        ["-q", "--tb=short", "-p", "no:cacheprovider", "tests"],
        plugins=[checks],
    )
    if code:
        return int(code)
    missing = (required | checks.collected) - checks.passed
    if checks.incomplete or missing:
        print(
            "Release blocked. Incomplete test:", min(checks.incomplete | missing), file=sys.stderr
        )
        return 1
    print(
        f"Release checks passed. All {len(checks.passed)} tests passed, including {len(required)} required."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
