"""Run the complete credential-free stable qualification gate."""

from __future__ import annotations

import argparse
import glob
import os
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SOURCE_SCOPES = ("src", "tests", "examples", "scripts")
COVERAGE_MINIMUM = "85"
CANDIDATE_ENVIRONMENT = {
    "SETUPTOOLS_SCM_PRETEND_VERSION": os.environ.get("SETUPTOOLS_SCM_PRETEND_VERSION", "0.2.0")
}
STAGE_GROUPS = {
    "source": frozenset(
        {"ruff-format", "ruff", "types", "pre-commit", "workflow-policy", "release-recovery"}
    ),
    "dependency": frozenset({"dependency-audit", "dependency-compatibility", "dependency-upgrade"}),
    "artifact": frozenset({"build", "distribution-metadata", "artifact-qualification"}),
    "security": frozenset({"build", "distribution-metadata", "security-qualification"}),
    "deterministic": frozenset(
        {"deterministic-tests-and-branch-coverage", "stable-coverage-policy"}
    ),
    "stress": frozenset({"stress"}),
    "performance": frozenset({"performance"}),
    "documentation": frozenset(
        {"public-claims", "documentation-links", "documentation", "documentation-identity"}
    ),
    "distribution": frozenset({"build", "distribution-metadata"}),
}

CRITICAL_FAULT_TESTS = (
    "tests/contracts/test_causal_strategy_parity.py::"
    "test_contract_comparator_detects_runtime_branch_fault",
    "tests/unit/test_broker_contract.py::"
    "test_seeded_real_adapter_pending_order_is_a_blocking_mismatch",
    "tests/unit/test_order_contract.py::"
    "test_invalid_request_is_atomic_before_adapter_or_persistence",
    "tests/unit/test_secure_persistence.py::test_state_integrity_tamper_fails_closed",
    "tests/unit/test_crypto_feed.py::"
    "test_final_revision_is_not_suppressed_by_timestamp_deduplication",
    "tests/unit/test_engine.py::test_queue_overflow_halts_before_pending_callback_and_records_gap",
    "tests/unit/test_strategy_runtime.py::"
    "test_recovery_preserves_target_pending_and_rule_state_without_duplicate_intent",
    "tests/unit/test_engine_transactions.py::"
    "test_shutdown_signal_uses_transactional_stop_without_task_leaks",
)


@dataclass(frozen=True)
class Stage:
    name: str
    command: tuple[str, ...]
    environment: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class StageResult:
    name: str
    returncode: int


def qualification_stages(
    temporary_directory: Path, repetitions: int = 5, *, contributor_audit: bool = False
) -> list[Stage]:
    coverage_file = temporary_directory / "coverage"
    coverage_json = temporary_directory / "coverage.json"
    distribution_directory = temporary_directory / "dist"
    site_directory = temporary_directory / "site"
    stages = [
        Stage("ruff-format", ("uv", "run", "ruff", "format", "--check", *SOURCE_SCOPES)),
        Stage("ruff", ("uv", "run", "ruff", "check", *SOURCE_SCOPES)),
        Stage("types", ("uv", "run", "ty", "check")),
        Stage("pre-commit", ("uv", "run", "pre-commit", "run", "--all-files")),
        Stage(
            "workflow-policy",
            ("uv", "run", "python", "scripts/qualification/check_workflows.py"),
        ),
        Stage(
            "release-recovery",
            ("uv", "run", "python", "scripts/qualification/check_release_recovery.py"),
        ),
        Stage(
            "dependency-audit",
            (
                "uv",
                "run",
                "python",
                "scripts/qualification/audit_dependencies.py",
                *(
                    (
                        "--contributor-audit",
                        "--output",
                        str(temporary_directory / "lock-audit.json"),
                    )
                    if contributor_audit
                    else ()
                ),
            ),
        ),
        Stage(
            "dependency-compatibility",
            ("uv", "run", "python", "scripts/qualification/check_dependency_matrix.py"),
            CANDIDATE_ENVIRONMENT,
        ),
        Stage(
            "dependency-upgrade",
            ("uv", "run", "python", "-m", "scripts.qualification.check_dependency_upgrade"),
        ),
        Stage(
            "deterministic-tests-and-branch-coverage",
            (
                "uv",
                "run",
                "pytest",
                "-q",
                "--strict-markers",
                "--timeout=60",
                "--cov=ml4t.live",
                "--cov-branch",
                "--cov-report=term-missing",
                f"--cov-report=json:{coverage_json}",
                f"--cov-fail-under={COVERAGE_MINIMUM}",
            ),
            {"COVERAGE_FILE": str(coverage_file)},
        ),
        Stage(
            "stable-coverage-policy",
            (
                "uv",
                "run",
                "python",
                "scripts/qualification/check_coverage.py",
                str(coverage_json),
            ),
        ),
        Stage(
            "stress",
            (
                "uv",
                "run",
                "pytest",
                "-q",
                "--strict-markers",
                "--timeout=120",
                "--run-stress",
                "-m",
                "stress",
                "tests/stress",
            ),
        ),
        Stage(
            "performance",
            (
                "uv",
                "run",
                "python",
                "scripts/qualification/qualify_performance.py",
                "--output",
                str(temporary_directory / "performance-qualification.json"),
            ),
        ),
    ]
    for repetition in range(repetitions):
        offset = repetition % len(CRITICAL_FAULT_TESTS)
        ordered_tests = CRITICAL_FAULT_TESTS[offset:] + CRITICAL_FAULT_TESTS[:offset]
        stages.append(
            Stage(
                f"critical-faults-{repetition + 1}",
                (
                    "uv",
                    "run",
                    "pytest",
                    "-q",
                    "--strict-markers",
                    "--timeout=60",
                    *ordered_tests,
                ),
                {"PYTHONHASHSEED": str(1009 + repetition)},
            )
        )
    stages.extend(
        (
            Stage(
                "public-claims",
                ("uv", "run", "python", "scripts/qualification/check_public_claims.py"),
            ),
            Stage(
                "documentation-links",
                (
                    "uv",
                    "run",
                    "python",
                    "scripts/qualification/check_documentation_links.py",
                ),
            ),
            Stage(
                "documentation",
                (
                    "uv",
                    "run",
                    "mkdocs",
                    "build",
                    "--strict",
                    "--site-dir",
                    str(site_directory),
                ),
                {
                    "ML4T_DOCS_VERSION": CANDIDATE_ENVIRONMENT["SETUPTOOLS_SCM_PRETEND_VERSION"],
                    "ML4T_DOCS_COMMIT": source_commit(),
                },
            ),
            Stage(
                "documentation-identity",
                (
                    "uv",
                    "run",
                    "python",
                    "scripts/qualification/verify_documentation_identity.py",
                    "--site-dir",
                    str(site_directory),
                    "--version",
                    CANDIDATE_ENVIRONMENT["SETUPTOOLS_SCM_PRETEND_VERSION"],
                    "--commit",
                    source_commit(),
                ),
            ),
            Stage(
                "build",
                (
                    "uv",
                    "build",
                    "--out-dir",
                    str(distribution_directory),
                    "--build-constraints",
                    "build-constraints.txt",
                ),
                {
                    **CANDIDATE_ENVIRONMENT,
                    "SOURCE_DATE_EPOCH": source_date_epoch(),
                },
            ),
            Stage(
                "distribution-metadata",
                (
                    "uv",
                    "run",
                    "twine",
                    "check",
                    "--strict",
                    str(distribution_directory / "*"),
                ),
            ),
            Stage(
                "artifact-qualification",
                (
                    "uv",
                    "run",
                    "python",
                    "scripts/qualification/qualify_artifacts.py",
                    "--artifacts-dir",
                    str(distribution_directory),
                ),
                CANDIDATE_ENVIRONMENT,
            ),
            Stage(
                "security-qualification",
                (
                    "uv",
                    "run",
                    "python",
                    "scripts/qualification/qualify_security.py",
                    "--artifacts-dir",
                    str(distribution_directory),
                    "--output-directory",
                    str(temporary_directory / "security"),
                ),
                CANDIDATE_ENVIRONMENT,
            ),
        )
    )
    return stages


def select_stage_groups(stages: Sequence[Stage], groups: Sequence[str]) -> list[Stage]:
    selected = set().union(*(STAGE_GROUPS[group] for group in groups))
    include_faults = "stress" in groups
    return [
        stage
        for stage in stages
        if stage.name in selected or (include_faults and stage.name.startswith("critical-faults-"))
    ]


def repository_status() -> str:
    result = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=REPOSITORY_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def source_commit() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPOSITORY_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def source_date_epoch() -> str:
    result = subprocess.run(
        ["git", "show", "-s", "--format=%ct", "HEAD"],
        cwd=REPOSITORY_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def resolve_command(command: Sequence[str]) -> list[str]:
    resolved = []
    for argument in command:
        matches = sorted(glob.glob(argument)) if glob.has_magic(argument) else []
        resolved.extend(matches or [argument])
    return resolved


def run_stage(stage: Stage) -> int:
    environment = os.environ.copy()
    environment.update(stage.environment)
    command = resolve_command(stage.command)
    print(f"\n[{stage.name}] {' '.join(command)}", flush=True)
    result = subprocess.run(command, cwd=REPOSITORY_ROOT, env=environment, check=False)
    return result.returncode


def execute_stages(
    stages: Sequence[Stage],
    *,
    runner: Callable[[Stage], int] = run_stage,
    status: Callable[[], str] = repository_status,
) -> int:
    before = status()
    results = []
    for stage in stages:
        try:
            returncode = runner(stage)
        except Exception as error:
            print(f"[{stage.name}] ERROR: {error}", flush=True)
            returncode = 1
        results.append(StageResult(stage.name, returncode))

    after = status()
    mutated = before != after
    print("\nStable qualification summary")
    for result in results:
        outcome = "PASS" if result.returncode == 0 else f"FAIL ({result.returncode})"
        print(f"{result.name}: {outcome}")
    print(f"candidate-worktree-unchanged: {'PASS' if not mutated else 'FAIL'}")
    return int(mutated or any(result.returncode for result in results))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", action="append", choices=sorted(STAGE_GROUPS))
    parser.add_argument("--evidence-directory", type=Path)
    parser.add_argument("--contributor-audit", action="store_true")
    args = parser.parse_args()
    if args.evidence_directory is not None:
        args.evidence_directory.mkdir(parents=True, exist_ok=True)
        stages = qualification_stages(
            args.evidence_directory, contributor_audit=args.contributor_audit
        )
        if args.group:
            stages = select_stage_groups(stages, args.group)
        return execute_stages(stages)
    with tempfile.TemporaryDirectory(prefix="ml4t-live-stable-gate-") as temporary:
        stages = qualification_stages(Path(temporary), contributor_audit=args.contributor_audit)
        if args.group:
            stages = select_stage_groups(stages, args.group)
        return execute_stages(stages)


if __name__ == "__main__":
    raise SystemExit(main())
