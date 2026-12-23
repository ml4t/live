"""Exercise native CI selection against actual Git changes and event identities."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.qualification.ci_paths import native_risk


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def commit(root: Path) -> str:
    git(root, "add", "-A")
    git(
        root,
        "-c",
        "user.name=CI test",
        "-c",
        "user.email=ci@example.invalid",
        "commit",
        "-qm",
        "change",
    )
    return git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("source", "destination", "expected"),
    [
        ("docs/guide.md", "docs/new.md", False),
        ("src/ml4t/live/persistence.py", "docs/old.md", True),
        ("docs/old.md", "src/ml4t/live/engine.py", True),
        ("tests/unit/test_signal.py", "tests/unit/test_engine_transactions.py", True),
        ("src/ml4t/live/strategy.py", "src/ml4t/live/strategy_v2.py", False),
        (
            "scripts/qualification/check_documentation_links.py",
            "scripts/qualification/check_links.py",
            False,
        ),
        (".github/workflows/docs.yml", ".github/workflows/docs_v2.yml", False),
        (
            "scripts/qualification/provider_contract.py",
            "scripts/qualification/provider_metadata.py",
            True,
        ),
        ("uv.lock", "old-lock.txt", True),
    ],
)
def test_native_risk_uses_both_real_rename_paths(
    tmp_path: Path, source: str, destination: str, expected: bool
) -> None:
    git(tmp_path, "init", "-q")
    old = tmp_path / source
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("unchanged content\n", encoding="utf-8")
    base = commit(tmp_path)
    new = tmp_path / destination
    new.parent.mkdir(parents=True, exist_ok=True)
    old.rename(new)
    head = commit(tmp_path)
    assert git(tmp_path, "diff", "--name-status", "-M", base, head).startswith("R100")
    assert native_risk({"before": base, "after": head}, "push", tmp_path) is expected
    event = {"pull_request": {"base": {"sha": base}, "head": {"sha": head}}}
    assert native_risk(event, "pull_request", tmp_path) is expected


def test_missing_or_incorrect_event_revision_requires_native_tests(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    (tmp_path / "README.md").write_text("initial\n", encoding="utf-8")
    head = commit(tmp_path)
    assert native_risk({"before": "0" * 40, "after": head}, "push", tmp_path)
    assert native_risk({"before": "1" * 40, "after": head}, "push", tmp_path)
    assert native_risk({"before": head, "after": "2" * 40}, "push", tmp_path)
    assert native_risk({}, "pull_request", tmp_path)
