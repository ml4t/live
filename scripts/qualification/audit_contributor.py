"""Compare strict OSV pip-audit reports for the complete single-version uv lock."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from scripts.qualification.audit_dependencies import canonical_name, package_index, scoped_closures


def registry_versions(lock: dict[str, Any]) -> dict[str, str]:
    # Include every platform's locked packages, even optional extra transitive dependencies.
    # Live's own editable checkout is the only non-registry record in this profile.
    versions = {}
    for name, record in package_index(lock).items():
        if name == "ml4t-live" and record["source"] == {"editable": "."}:
            continue
        if "registry" not in record["source"]:
            raise ValueError(f"Cannot audit non-registry dependency {name}")
        versions[name] = record["version"]
    return versions


def baseline_lock(revision: str) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or revision == "0" * 40:
        raise ValueError("Expected the full, nonzero event baseline commit SHA")
    content = subprocess.check_output(["git", "show", f"{revision}:uv.lock"])
    return tomllib.loads(content.decode("utf-8"))


def scan(lock: dict[str, Any], destination: Path) -> dict[str, list[dict[str, Any]]]:
    versions = registry_versions(lock)
    requirements = destination.with_suffix(".txt")
    requirements.write_text(
        "".join(f"{name}=={version}\n" for name, version in sorted(versions.items())),
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip_audit",
            "--strict",
            "--no-deps",
            "--disable-pip",
            "--vulnerability-service",
            "osv",
            "--format",
            "json",
            "--progress-spinner",
            "off",
            "--requirement",
            str(requirements),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    destination.write_text(result.stdout, encoding="utf-8")
    destination.with_suffix(".stderr.log").write_text(result.stderr, encoding="utf-8")
    if result.returncode not in (0, 1):
        raise ValueError(f"Scanner exited {result.returncode} for {destination.name}")
    report = json.loads(result.stdout)
    if not isinstance(report, dict) or report.get("fixes") != []:
        raise ValueError(f"Malformed scanner report: {destination.name}")
    observed = {}
    findings = {}
    for package in report["dependencies"]:
        name = canonical_name(package["name"])
        if name in observed or "skip_reason" in package or not isinstance(package["vulns"], list):
            raise ValueError(f"Incomplete or duplicate audit for {name}")
        observed[name] = package["version"]
        findings[name] = package["vulns"]
    if (
        not versions
        or observed != versions
        or bool(any(findings.values())) != bool(result.returncode)
    ):
        raise ValueError(f"Scanner inventory or exit status disagrees with {destination.name}")
    return findings


def check_native_coverage(report_path: Path, findings: dict[str, list[dict[str, Any]]]) -> None:
    """Do not allow an existing OSV finding to escape the shared comparison."""
    report = json.loads(report_path.read_bytes())
    for package in report["packages"]:
        if not package["advisories"]:
            continue
        identities = {
            identity
            for advisory in findings[package["name"]]
            for identity in [advisory["id"], *advisory["aliases"]]
        }
        if missing := set(package["advisories"]) - identities:
            raise ValueError(f"Incomplete OSV comparison for {package['name']}: {sorted(missing)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-sha", required=True)
    parser.add_argument("--evaluator", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        candidate_lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
        base_lock = baseline_lock(args.baseline_sha)
        candidate = args.output / "candidate.json"
        baseline = args.output / "base.json"
        candidate_findings = scan(candidate_lock, candidate)
        scan(base_lock, baseline)
        check_native_coverage(args.output / "lock-audit.json", candidate_findings)
        scopes = scoped_closures(candidate_lock)
        required_findings = {}
        # Independent strict required checks also apply to the complete cross-platform report.
        for scope in ("runtime", "build"):
            required = {
                name: candidate_findings[name] for name in scopes[scope] if candidate_findings[name]
            }
            print(f"Strict {scope}: {json.dumps(required, sort_keys=True)}", flush=True)
            required_findings[scope] = required
        decision = subprocess.run(
            [
                sys.executable,
                str(args.evaluator),
                "--scope",
                "live/contributor",
                "--candidate",
                str(candidate),
                "--baseline",
                str(baseline),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        (args.output / "decision.jsonl").write_text(decision.stdout, encoding="utf-8")
        (args.output / "decision.stderr.log").write_text(decision.stderr, encoding="utf-8")
        print(decision.stdout, end="", flush=True)
        print(decision.stderr, end="", file=sys.stderr, flush=True)
        print(f"Shared evaluator exit: {decision.returncode}", flush=True)
        summary = {
            "baseline_sha": args.baseline_sha,
            "candidate_sha": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip(),
            "advisory_service": "osv",
            "profile": "complete registry lock, all platforms",
            "required_findings": required_findings,
            "evaluator_exit": decision.returncode,
        }
        (args.output / "audit-result.json").write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        if decision.returncode not in (0, 1):
            return 2
        return int(any(required_findings.values()) or decision.returncode == 1)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Invalid contributor audit: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
