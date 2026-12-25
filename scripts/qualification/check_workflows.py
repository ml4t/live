"""Validate workflow permissions, immutable actions, and promotion dependencies."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_ROOT = REPOSITORY_ROOT / ".github" / "workflows"
SUPPORTED_PYTHONS = {"3.12", "3.13", "3.14"}
MANDATORY_JOBS = {
    "source-quality",
    "deterministic",
    "dependency",
    "stress",
    "performance",
    "documentation",
}
POST_BUILD_JOBS = {"artifact-qualification", "security"}
PAPER_PROVIDER_STEPS = {
    "alpaca": ("alpaca-exercise", "alpaca-restart"),
    "ib": ("ib-exercise", "ib-restart"),
    "okx": ("okx-external",),
}
ACTION_PATTERN = re.compile(
    r"^\s*-?\s*uses:\s*([^\s#]+)(?:\s+#\s+(v[0-9][A-Za-z0-9_.-]*))?\s*$",
    re.MULTILINE,
)
IMMUTABLE_ACTION = re.compile(r"^[^/\s]+/[^/@\s]+(?:/[^@\s]+)*@[0-9a-f]{40}$")


def load_workflow(path: Path) -> dict[str, Any]:
    loaded = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    if not isinstance(loaded, dict):
        raise ValueError(f"workflow is not a mapping: {path}")
    return loaded


def _list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def _needs(job: dict[str, Any]) -> set[str]:
    return set(_list(job.get("needs")))


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps", [])
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def _run_text(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run", "")) for step in _steps(job))


def _uses(job: dict[str, Any]) -> list[str]:
    values = [str(job["uses"])] if "uses" in job else []
    values.extend(str(step["uses"]) for step in _steps(job) if "uses" in step)
    return values


def _action_steps(job: dict[str, Any], owner_and_name: str) -> list[dict[str, Any]]:
    prefix = f"{owner_and_name}@"
    return [step for step in _steps(job) if str(step.get("uses", "")).startswith(prefix)]


def _triggers(workflow: dict[str, Any]) -> set[str]:
    trigger = workflow.get("on")
    if isinstance(trigger, dict):
        return {str(key) for key in trigger}
    return set(_list(trigger))


def _matrix_pythons(job: dict[str, Any]) -> set[str]:
    strategy = job.get("strategy", {})
    matrix = strategy.get("matrix", {}) if isinstance(strategy, dict) else {}
    return set(_list(matrix.get("python-version"))) if isinstance(matrix, dict) else set()


def _permission_failures(label: str, permissions: Any, allowed_writes: set[str]) -> list[str]:
    if permissions is None:
        return [f"{label} has implicit permissions"]
    if not isinstance(permissions, dict):
        return [f"{label} permissions must be an explicit mapping"]
    failures = []
    for name, access in permissions.items():
        if access == "write" and name not in allowed_writes:
            failures.append(f"{label} grants unexpected {name}:write")
        elif access not in {"read", "write", "none"}:
            failures.append(f"{label} has invalid {name} permission {access}")
    return failures


def action_pin_failures(paths: Iterable[Path]) -> list[str]:
    failures = []
    for path in paths:
        for action, version in ACTION_PATTERN.findall(path.read_text()):
            if action.startswith("./"):
                continue
            if not IMMUTABLE_ACTION.fullmatch(action):
                failures.append(f"{path.name} action is not pinned: {action}")
            if not version:
                failures.append(f"{path.name} pinned action lacks update comment: {action}")
    return failures


def promotion_failures(qualification: dict[str, Any], release: dict[str, Any]) -> list[str]:
    failures = []
    jobs = qualification.get("jobs", {})
    if not isinstance(jobs, dict):
        return ["qualification workflow has no jobs mapping"]
    missing = MANDATORY_JOBS - jobs.keys()
    if missing:
        failures.append(f"qualification workflow lacks mandatory jobs: {sorted(missing)}")

    build = jobs.get("build", {})
    artifact = jobs.get("artifact-qualification", {})
    security = jobs.get("security", {})
    if _needs(build) != MANDATORY_JOBS:
        failures.append("build does not require every mandatory qualification job")
    if _needs(artifact) != {"build"}:
        failures.append("artifact qualification does not require the candidate build")
    if _needs(security) != {"build"}:
        failures.append("security qualification does not require the candidate build")
    for job_name in ("build", *sorted(POST_BUILD_JOBS)):
        if "if" in jobs.get(job_name, {}):
            failures.append(f"{job_name} overrides default success dependency semantics")

    release_jobs = release.get("jobs", {})
    if not isinstance(release_jobs, dict):
        return [*failures, "release workflow has no jobs mapping"]
    qualification_job = release_jobs.get("qualification", {})
    if qualification_job.get("uses") != "./.github/workflows/stable-qualification.yml":
        failures.append("release does not call the reusable stable qualification workflow")
    if _needs(qualification_job) != {"preflight"}:
        failures.append("release qualification does not require preflight")
    if qualification_job.get("with") != {
        "candidate-sha": "${{ inputs.candidate-sha }}",
        "candidate-version": "${{ inputs.version }}",
    }:
        failures.append("release qualification is not bound to the explicit candidate identity")

    expected_documentation_needs = {
        "ecosystem-qualification",
        "qualification",
        "paper-evidence",
    }
    if _needs(release_jobs.get("documentation", {})) != expected_documentation_needs:
        failures.append("documentation deployment does not require complete qualification")
    if _needs(release_jobs.get("publish", {})) != {
        *expected_documentation_needs,
        "documentation",
    }:
        failures.append(
            "publish does not require qualification, paper evidence, and deployed documentation"
        )
    if _needs(release_jobs.get("github-release", {})) != {"publish"}:
        failures.append("GitHub release does not require successful publication")
    if _needs(release_jobs.get("post-publication", {})) != {"github-release"}:
        failures.append("post-publication verification does not require the GitHub release")
    for job_name in ("documentation", "publish", "github-release", "post-publication"):
        if "if" in release_jobs.get(job_name, {}):
            failures.append(f"{job_name} overrides default success dependency semantics")

    downstream = "\n".join(
        _run_text(release_jobs.get(job_name, {}))
        for job_name in ("documentation", "publish", "github-release", "post-publication")
    )
    if "uv build" in downstream:
        failures.append("a post-qualification release job rebuilds the candidate")
    paper_evidence = release_jobs.get("paper-evidence", {})
    if "check_paper_evidence.py" not in _run_text(paper_evidence):
        failures.append("release does not verify matching provider evidence")
    if paper_evidence.get("outputs", {}).get("wheel_sha256") != (
        "${{ steps.paper.outputs.wheel_sha256 }}"
    ):
        failures.append("release does not expose the paper-qualified wheel hash")
    if paper_evidence.get("outputs", {}).get("sdist_sha256") != (
        "${{ steps.paper.outputs.sdist_sha256 }}"
    ):
        failures.append("release does not expose the paper-qualified source-distribution hash")

    publish_text = json.dumps(release_jobs.get("publish", {}), sort_keys=True)
    for required in (
        "needs.paper-evidence.outputs.wheel_sha256",
        "needs.paper-evidence.outputs.sdist_sha256",
        "verify_release_identity.py",
        "--output-manifest release-manifest.json",
        "security-evidence/sbom.cdx.json",
        "security-evidence/dependency-snapshot.json",
    ):
        if required not in publish_text:
            failures.append(f"publish identity check omits: {required}")

    documentation_text = json.dumps(release_jobs.get("documentation", {}), sort_keys=True)
    for required in (
        "docs-${{ inputs.candidate-sha }}",
        "verify_documentation_identity.py",
        "https://www.ml4trading.io/docs/live/",
        "secrets.DOCS_DEPLOY_KEY",
    ):
        if required not in documentation_text:
            failures.append(f"documentation promotion omits: {required}")

    release_text = _run_text(release_jobs.get("github-release", {}))
    for required in (
        'gh release create "v${{ inputs.version }}"',
        '--target "${{ inputs.candidate-sha }}"',
        "release-manifest.json",
        "artifact-qualification.json",
        "sbom.cdx.json",
        "dependency-snapshot.json",
    ):
        if required not in release_text:
            failures.append(f"GitHub release omits: {required}")

    post_text = json.dumps(release_jobs.get("post-publication", {}), sort_keys=True)
    for required in (
        "verify_published_release.py",
        "installed_smoke.py",
        "verify_documentation_identity.py",
        "https://pypi.org/simple",
    ):
        if required not in post_text:
            failures.append(f"post-publication verification omits: {required}")
    return failures


def release_recovery_failures(recovery: dict[str, Any]) -> list[str]:
    """Reject recovery diagnosis that is mutable or detached from retained evidence."""
    failures = []
    if _triggers(recovery) != {"workflow_dispatch"}:
        failures.append("release recovery is not manual-only")
    inputs = recovery.get("on", {}).get("workflow_dispatch", {}).get("inputs", {})
    if set(inputs) != {"candidate-sha", "qualification-run-id", "tag"} or any(
        value.get("required") != "true" for value in inputs.values()
    ):
        failures.append("release recovery does not require candidate, source run, and tag")

    jobs = recovery.get("jobs", {})
    paper = jobs.get("paper-evidence", {})
    paper_downloads = _action_steps(paper, "actions/download-artifact")
    if (
        len(paper_downloads) != 1
        or paper_downloads[0].get("with", {}).get("name") != "dist-${{ inputs.candidate-sha }}"
        or paper_downloads[0].get("with", {}).get("run-id") != "${{ inputs.qualification-run-id }}"
    ):
        failures.append("release recovery evidence does not bind the exact candidate artifact")
    verify = jobs.get("verify", {})
    if _needs(verify) != {"paper-evidence"}:
        failures.append("release recovery verification does not require provider evidence")
    downloads = _action_steps(verify, "actions/download-artifact")
    expected_downloads = {
        "dist-${{ inputs.candidate-sha }}",
        "qualification-${{ inputs.candidate-sha }}",
        "security-${{ inputs.candidate-sha }}",
    }
    if {step.get("with", {}).get("name") for step in downloads} != expected_downloads or any(
        step.get("with", {}).get("run-id") != "${{ inputs.qualification-run-id }}"
        for step in downloads
    ):
        failures.append("release recovery does not use every exact source-run artifact")
    text = json.dumps(recovery, sort_keys=True)
    for required in (
        "verify_release_identity.py",
        "check_release_recovery.py",
        "needs.paper-evidence.outputs.wheel_sha256",
        "needs.paper-evidence.outputs.sdist_sha256",
        "inputs.candidate-sha",
        "inputs.tag",
    ):
        if required not in text:
            failures.append(f"release recovery identity check omits: {required}")
    if "gh-action-pypi-publish" in text or "gh release create" in text:
        failures.append("release recovery diagnosis can mutate public release records")
    return failures


def paper_soak_failures(paper_job: dict[str, Any]) -> list[str]:
    """Reject a provider soak that can start without its selected short checks."""
    soak_steps = [step for step in _steps(paper_job) if step.get("id") == "provider-soaks"]
    if len(soak_steps) != 1:
        return ["paper qualification must define one provider-soaks step"]
    condition = str(soak_steps[0].get("if", ""))
    failures = []
    if "inputs.run-soak" not in condition:
        failures.append("paper soak lacks separate explicit duration-stage selection")
    for provider, step_ids in PAPER_PROVIDER_STEPS.items():
        if f"inputs.extended-provider == '{provider}'" not in condition:
            failures.append(f"paper soak has no {provider} selection branch")
        for step_id in step_ids:
            required = f"steps.{step_id}.outcome == 'success'"
            if required not in condition:
                failures.append(f"paper soak does not require successful {step_id}")
    if "inputs.extended-provider == 'all'" not in condition:
        failures.append("paper soak has no all-provider selection branch")
    return failures


def paper_selection_failures(paper_job: dict[str, Any]) -> list[str]:
    """Reject short checks that run for an unrelated provider selection."""
    indexed = {step.get("id"): step for step in _steps(paper_job) if step.get("id")}
    failures = []
    for provider, step_ids in PAPER_PROVIDER_STEPS.items():
        expected = {
            f"inputs.extended-provider == '{provider}'",
            "inputs.extended-provider == 'all'",
        }
        unrelated = {
            f"inputs.extended-provider == '{other}'"
            for other in PAPER_PROVIDER_STEPS
            if other != provider
        }
        for step_id in step_ids:
            condition = str(indexed.get(step_id, {}).get("if", ""))
            if any(item not in condition for item in expected):
                failures.append(f"{step_id} is not limited to {provider} or all")
            if any(item in condition for item in unrelated):
                failures.append(f"{step_id} can run for an unrelated provider")
    return failures


def paper_runtime_failures(paper_job: dict[str, Any]) -> list[str]:
    """Reject paper qualification that depends on ambient runner packages."""
    steps = _steps(paper_job)
    indexed = {step.get("id"): (index, step) for index, step in enumerate(steps) if step.get("id")}
    required = ("qualification-runtime", "candidate-binding", "candidate-install")
    if any(step_id not in indexed for step_id in required):
        return ["paper qualification does not define its clean runtime and candidate steps"]

    runtime_index, runtime = indexed["qualification-runtime"]
    binding_index, binding = indexed["candidate-binding"]
    install_index, install = indexed["candidate-install"]
    failures = []
    if not runtime_index < binding_index < install_index:
        failures.append("paper qualification does not prepare its runtime before candidate use")

    runtime_text = str(runtime.get("run", ""))
    paper_python = '"${{ runner.temp }}/paper-venv/bin/python"'
    if "uv venv --clear --python 3.12" not in runtime_text:
        failures.append("paper qualification does not create a clean Python 3.12 environment")
    if paper_python not in runtime_text or '"psutil==7.2.2"' not in runtime_text:
        failures.append("paper qualification does not install its pinned runtime dependency")
    if not str(binding.get("run", "")).startswith(
        f"{paper_python} scripts/qualification/qualify_paper.py candidate"
    ):
        failures.append("paper artifact binding does not use the clean qualification environment")
    install_text = str(install.get("run", ""))
    if paper_python not in install_text or "dist/*.whl" not in install_text:
        failures.append(
            "paper qualification does not install the candidate in its clean environment"
        )
    return failures


def release_paper_runtime_failures(paper_job: dict[str, Any]) -> list[str]:
    """Reject a release evidence gate that depends on ambient runner packages."""
    steps = _steps(paper_job)
    indexed = {step.get("id"): (index, step) for index, step in enumerate(steps) if step.get("id")}
    required = ("paper-runtime", "paper")
    if any(step_id not in indexed for step_id in required):
        return ["release paper evidence does not define its clean runtime and gate steps"]

    runtime_index, runtime = indexed["paper-runtime"]
    paper_index, paper = indexed["paper"]
    failures = []
    if runtime_index >= paper_index:
        failures.append("release paper evidence does not prepare its runtime before validation")

    runtime_text = str(runtime.get("run", ""))
    paper_python = '"${RUNNER_TEMP}/paper-evidence-venv/bin/python"'
    if "uv venv --clear --python 3.12" not in runtime_text:
        failures.append("release paper evidence does not create a clean Python 3.12 environment")
    if paper_python not in runtime_text or '"psutil==7.2.2"' not in runtime_text:
        failures.append("release paper evidence does not install its pinned runtime dependency")
    if not str(paper.get("run", "")).startswith(
        f"{paper_python} scripts/qualification/check_paper_evidence.py"
    ):
        failures.append("release paper evidence does not use the clean validation environment")
    if "--artifacts-dir dist" not in str(paper.get("run", "")):
        failures.append("release paper evidence does not bind the exact candidate artifacts")
    downloads = _action_steps(paper_job, "actions/download-artifact")
    if (
        len(downloads) != 1
        or downloads[0].get("with", {}).get("name") != "dist-${{ inputs.candidate-sha }}"
        or downloads[0].get("with", {}).get("path") != "dist/"
    ):
        failures.append("release paper evidence does not download the exact candidate artifacts")
    return failures


def provider_health_failures(health: dict[str, Any]) -> list[str]:
    """Reject a monthly health workflow that is incomplete or can publish."""
    failures = []
    if _triggers(health) != {"schedule", "workflow_dispatch"}:
        failures.append("provider health is not monthly and manually dispatchable")
    schedules = health.get("on", {}).get("schedule", [])
    if schedules != [{"cron": "0 14 15 * *"}]:
        failures.append("provider health does not have one monthly schedule")
    job = health.get("jobs", {}).get("provider-health", {})
    if job.get("environment") != "paper":
        failures.append("provider health does not use the protected paper environment")
    matrix = job.get("strategy", {}).get("matrix", {}).get("include", [])
    expected = {
        ("alpaca", "tests/integration/test_alpaca_integration.py"),
        ("ib", "tests/integration/test_ib_integration.py"),
        ("okx", "tests/integration/test_okx_integration.py"),
    }
    actual = {
        (entry.get("provider"), entry.get("test_path"))
        for entry in matrix
        if isinstance(entry, dict)
    }
    if actual != expected or job.get("strategy", {}).get("fail-fast") != "false":
        failures.append("provider health does not independently cover every stable provider")
    text = json.dumps(health, sort_keys=True)
    if "--run-external" not in text:
        failures.append("provider health does not execute external checks")
    if any(
        forbidden in text
        for forbidden in ("gh-action-pypi-publish", "gh release create", "id-token")
    ):
        failures.append("provider health can mutate a public release")
    return failures


def ordinary_ci_failures(ci: dict[str, Any]) -> list[str]:
    failures = []
    triggers = ci.get("on", {})
    if _triggers(ci) != {"push", "pull_request"} or any(
        key in options for options in triggers.values() for key in ("paths", "paths-ignore")
    ):
        failures.append("CI must run on every PR and main push")
    if (
        ci.get("env", {}).get("CANDIDATE_SHA")
        != "${{ github.event.pull_request.head.sha || github.sha }}"
    ):
        failures.append("CI does not bind the candidate commit")
    jobs = ci.get("jobs", {})
    required_jobs = {
        "classify",
        "documentation",
        "quality",
        "newest",
        "package",
        "native",
        "exception",
    }
    decision = jobs.get("decision", {})
    if (
        set(jobs) != required_jobs | {"decision"}
        or _needs(decision) != required_jobs
        or decision.get("name") != "CI decision"
        or decision.get("if") != "${{ always() }}"
    ):
        failures.append("CI decision does not unconditionally cover every job")
    if "ci_policy.py gate" not in _run_text(decision):
        failures.append("CI decision does not run the shared aggregate validator")
    classifier = jobs.get("classify", {})
    if "ci_policy.py classify" not in _run_text(classifier) or "ci_paths.py" not in _run_text(
        classifier
    ):
        failures.append("CI does not classify the actual change and native risk")
    library_checkout = _action_steps(classifier, "actions/checkout")
    if not library_checkout or library_checkout[0].get("with", {}).get("fetch-depth") != "0":
        failures.append("CI classification requires full Git history")
    docs = jobs.get("documentation", {})
    if (
        _needs(docs) != {"classify"}
        or "if" in docs
        or docs.get("uses") != "./.github/workflows/docs.yml"
    ):
        failures.append("CI must run genuine documentation checks for every classified change")
    for name in ("quality", "newest", "package", "exception", "native"):
        job = jobs.get(name, {})
        condition = "${{ needs.classify.outputs.docs_only == 'false' }}"
        if name == "native":
            condition = "${{ needs.classify.outputs.docs_only == 'false' && needs.classify.outputs.native_os == 'true' }}"
        if _needs(job) != {"classify"} or job.get("if") != condition:
            failures.append(f"CI {name} does not follow the classified change")
    if "--group deterministic" not in _run_text(jobs.get("quality", {})):
        failures.append("CI lacks the authoritative coverage and deterministic gate")
    if "qualify_security.py --artifacts-dir dist" not in _run_text(jobs.get("package", {})):
        failures.append("CI lacks the candidate dependency and security audit")
    if "validate_exception.py" not in _run_text(jobs.get("exception", {})):
        failures.append("CI lacks actual Linux exception validation")
    for name, job in jobs.items():
        failures.extend(_permission_failures(f"CI {name}", job.get("permissions"), set()))
        if "environment" in job or any("continue-on-error" in item for item in (job, *_steps(job))):
            failures.append(f"CI {name} may use credentials or conceal failures")
    return failures


def validate_workflows(root: Path = WORKFLOW_ROOT) -> list[str]:
    paths = sorted(root.glob("*.yml"))
    workflows = {path.name: load_workflow(path) for path in paths}
    required = {
        "ci.yml",
        "stable-qualification.yml",
        "release.yml",
        "release-recovery.yml",
        "paper.yml",
        "provider-health.yml",
        "docs.yml",
    }
    failures = []
    if missing := required - workflows.keys():
        failures.append(f"missing workflows: {sorted(missing)}")
        return failures
    failures.extend(action_pin_failures(paths))

    ci = workflows["ci.yml"]
    qualification = workflows["stable-qualification.yml"]
    release = workflows["release.yml"]
    recovery = workflows["release-recovery.yml"]
    paper = workflows["paper.yml"]
    health = workflows["provider-health.yml"]
    for name, workflow in workflows.items():
        failures.extend(_permission_failures(name, workflow.get("permissions"), set()))
        if "pull_request_target" in _triggers(workflow):
            failures.append(f"{name} executes pull_request_target code")

    qualification_jobs = qualification["jobs"]
    if qualification.get("env", {}).get("SETUPTOOLS_SCM_PRETEND_VERSION") != (
        "${{ inputs.candidate-version }}"
    ):
        failures.append("stable qualification does not use the explicit candidate version")
    if qualification.get("env", {}).get("CANDIDATE_SHA") != "${{ inputs.candidate-sha }}":
        failures.append("stable qualification does not use the explicit candidate commit")
    for name, job in qualification_jobs.items():
        checkouts = _action_steps(job, "actions/checkout")
        if len(checkouts) != 1 or checkouts[0].get("with", {}).get("ref") != (
            "${{ env.CANDIDATE_SHA }}"
        ):
            failures.append(f"{name} does not check out the exact candidate commit")
    for name in ("source-quality", "deterministic"):
        if _matrix_pythons(qualification_jobs.get(name, {})) != SUPPORTED_PYTHONS:
            failures.append(f"{name} does not cover the supported Python matrix")
        if "uv sync --python ${{ matrix.python-version }}" not in _run_text(
            qualification_jobs.get(name, {})
        ):
            failures.append(f"{name} does not select its matrix interpreter")
    if "--group source" not in _run_text(qualification_jobs.get("source-quality", {})):
        failures.append("source-quality does not call the authoritative source group")
    if "--group deterministic" not in _run_text(qualification_jobs.get("deterministic", {})):
        failures.append("deterministic does not call the authoritative deterministic group")
    if "--group dependency" not in _run_text(qualification_jobs.get("dependency", {})):
        failures.append("dependency does not call the authoritative dependency group")
    if "--group stress" not in _run_text(qualification_jobs.get("stress", {})):
        failures.append("stress does not call the authoritative stress group")
    if "--group performance" not in _run_text(qualification_jobs.get("performance", {})):
        failures.append("performance does not call the authoritative performance group")
    if "--group documentation" not in _run_text(qualification_jobs.get("documentation", {})):
        failures.append("documentation does not call the authoritative documentation group")
    if "--artifacts-dir dist" not in _run_text(
        qualification_jobs.get("artifact-qualification", {})
    ):
        failures.append("the uploaded artifact is not passed to artifact qualification")
    security_job = qualification_jobs.get("security", {})
    security_text = _run_text(security_job)
    if "qualify_security.py" not in security_text or "--artifacts-dir dist" not in security_text:
        failures.append("security qualification does not inspect the exact candidate artifacts")
    build_job = qualification_jobs.get("build", {})
    artifact_job = qualification_jobs.get("artifact-qualification", {})
    if "SOURCE_DATE_EPOCH" not in _run_text(build_job):
        failures.append("candidate build does not fix its reproducible timestamp")
    build_uploads = _action_steps(build_job, "actions/upload-artifact")
    artifact_downloads = _action_steps(artifact_job, "actions/download-artifact")
    expected_artifact_name = "dist-${{ env.CANDIDATE_SHA }}"
    if len(build_uploads) != 1 or build_uploads[0].get("with", {}).get("name") != (
        expected_artifact_name
    ):
        failures.append("candidate build does not upload one commit-addressed artifact")
    if len(artifact_downloads) != 1 or artifact_downloads[0].get("with", {}).get("name") != (
        expected_artifact_name
    ):
        failures.append("artifact qualification does not download the candidate artifact")
    performance_uploads = _action_steps(
        qualification_jobs.get("performance", {}), "actions/upload-artifact"
    )
    if len(performance_uploads) != 1 or performance_uploads[0].get("with", {}).get("name") != (
        "performance-${{ env.CANDIDATE_SHA }}"
    ):
        failures.append("performance evidence is not addressed by the candidate commit")
    qualification_uploads = _action_steps(artifact_job, "actions/upload-artifact")
    if (
        len(qualification_uploads) != 1
        or qualification_uploads[0].get("with", {}).get("name")
        != "qualification-${{ env.CANDIDATE_SHA }}"
    ):
        failures.append("artifact qualification evidence is not addressed by the candidate commit")
    security_uploads = _action_steps(security_job, "actions/upload-artifact")
    if len(security_uploads) != 1 or security_uploads[0].get("with", {}).get("name") != (
        "security-${{ env.CANDIDATE_SHA }}"
    ):
        failures.append("security evidence is not addressed by the candidate commit")

    reusable_text = json.dumps(qualification, sort_keys=True)
    ci_text = json.dumps(ci, sort_keys=True)
    if "secrets." in reusable_text or "secrets." in ci_text:
        failures.append("pull-request qualification references a secret")
    if any("environment" in job for job in qualification_jobs.values()):
        failures.append("pull-request qualification uses a protected credential environment")
    failures.extend(ordinary_ci_failures(ci))
    ecosystem = workflows["ecosystem.yml"]
    if (
        _triggers(ecosystem) != {"schedule", "workflow_dispatch"}
        or ecosystem["jobs"]["qualification"]["with"].get("profile") != "weekly"
    ):
        failures.append("ecosystem qualification must run the weekly/manual profile")

    if _triggers(release) != {"workflow_dispatch"}:
        failures.append("release is not explicit manual dispatch")
    release_inputs = release.get("on", {}).get("workflow_dispatch", {}).get("inputs", {})
    if set(release_inputs) != {"version", "candidate-sha"} or any(
        value.get("required") != "true" for value in release_inputs.values()
    ):
        failures.append("release does not require an explicit version and candidate commit")
    preflight_text = _run_text(release.get("jobs", {}).get("preflight", {}))
    for required in (
        "check_release_preflight.py",
        '--version "${{ inputs.version }}"',
        '--candidate-sha "${{ inputs.candidate-sha }}"',
        '--workflow-sha "${{ github.sha }}"',
    ):
        if required not in preflight_text:
            failures.append(f"release preflight omits: {required}")
    failures.extend(promotion_failures(qualification, release))
    failures.extend(
        release_paper_runtime_failures(release.get("jobs", {}).get("paper-evidence", {}))
    )
    publish_job = release.get("jobs", {}).get("publish", {})
    publish_download_names = {
        step.get("with", {}).get("name")
        for step in _action_steps(publish_job, "actions/download-artifact")
    }
    expected_publish_downloads = {
        "dist-${{ inputs.candidate-sha }}",
        "qualification-${{ inputs.candidate-sha }}",
        "security-${{ inputs.candidate-sha }}",
    }
    if publish_download_names != expected_publish_downloads:
        failures.append("publish does not download every qualified identity artifact")
    publishers = _action_steps(publish_job, "pypa/gh-action-pypi-publish")
    if len(publishers) != 1 or publishers[0].get("with", {}).get("attestations") != "true":
        failures.append("publish does not preserve trusted provenance attestations")
    failures.extend(release_recovery_failures(recovery))
    failures.extend(
        release_paper_runtime_failures(recovery.get("jobs", {}).get("paper-evidence", {}))
    )

    docs_text = json.dumps(workflows["docs.yml"], sort_keys=True)
    if "secrets." in docs_text or "push-to-another-repository" in docs_text:
        failures.append("ordinary documentation CI can deploy production documentation")

    stable_workflow_text = json.dumps(qualification, sort_keys=True).casefold()
    if "0.1.0b" in stable_workflow_text or "beta" in stable_workflow_text:
        failures.append("stable qualification contains a beta version or maturity assumption")

    if _triggers(paper) != {"workflow_dispatch"}:
        failures.append("paper qualification is not manual-only")
    paper_job = paper.get("jobs", {}).get("paper", {})
    failures.extend(paper_soak_failures(paper_job))
    failures.extend(paper_selection_failures(paper_job))
    failures.extend(paper_runtime_failures(paper_job))
    failures.extend(provider_health_failures(health))
    if paper_job.get("environment") != "paper":
        failures.append("paper qualification does not use the protected paper environment")
    if "secrets." not in json.dumps(paper_job, sort_keys=True):
        failures.append("paper qualification has no explicit protected credential inputs")
    paper_run_text = _run_text(paper_job)
    if "qualify_paper.py candidate" not in paper_run_text:
        failures.append("paper qualification does not bind the downloaded candidate artifact")
    for provider in ("alpaca", "ib"):
        for phase in ("exercise", "restart"):
            if (
                f"--provider {provider}" not in paper_run_text
                or f"--phase {phase}" not in paper_run_text
            ):
                failures.append(f"paper qualification lacks {provider} {phase} evidence")
    if "qualify_paper.py assemble" not in paper_run_text:
        failures.append("paper qualification does not require a complete redacted evidence bundle")
    if 'qualify_feeds.py" okx' not in paper_run_text:
        failures.append("paper qualification does not run external OKX feed evidence")
    if "scripts.qualification.qualify_provider_soaks" not in paper_run_text:
        failures.append("paper qualification does not run concurrent supported-provider soaks")
    for provider in ("alpaca", "ib"):
        if f"{provider}-soak.json" not in paper_run_text:
            failures.append(f"paper qualification does not retain the {provider} soak")
    if 'qualify_feeds.py" assemble' not in paper_run_text:
        failures.append("paper qualification does not require the installed feed support contract")
    if paper_job.get("timeout-minutes") != "390":
        failures.append("paper qualification timeout cannot contain the six-hour provider soak")
    if "uv sync" in paper_run_text or "uv pip install" not in paper_run_text:
        failures.append("paper qualification does not install only the candidate wheel")
    checkouts = _action_steps(paper_job, "actions/checkout")
    if len(checkouts) != 1 or checkouts[0].get("with", {}).get("ref") != (
        "${{ inputs.candidate-sha }}"
    ):
        failures.append("paper qualification is not tied to its requested candidate commit")
    paper_downloads = _action_steps(paper_job, "actions/download-artifact")
    if len(paper_downloads) != 1:
        failures.append("paper qualification does not download one candidate artifact")
    else:
        download_inputs = paper_downloads[0].get("with", {})
        if download_inputs.get("name") != "dist-${{ inputs.candidate-sha }}":
            failures.append("paper qualification downloads an artifact for a different commit")
        if download_inputs.get("run-id") != "${{ inputs.qualification-run-id }}":
            failures.append("paper qualification is not tied to a successful qualification run")
    uploads = _action_steps(paper_job, "actions/upload-artifact")
    retained_paths = (
        set(str(uploads[0].get("with", {}).get("path", "")).splitlines())
        if len(uploads) == 1
        else set()
    )
    if retained_paths != {"paper-evidence/", "feed-evidence/"}:
        failures.append("paper qualification does not retain its evidence bundle")

    archive_job = paper.get("jobs", {}).get("archive", {})
    publication_input = (
        paper.get("on", {})
        .get("workflow_dispatch", {})
        .get("inputs", {})
        .get("publish-evidence", {})
    )
    if publication_input.get("type") != "boolean" or publication_input.get("default") != "false":
        failures.append("provider evidence publication is not an explicit opt-in")
    soak_input = (
        paper.get("on", {}).get("workflow_dispatch", {}).get("inputs", {}).get("run-soak", {})
    )
    if soak_input.get("type") != "boolean" or soak_input.get("default") != "false":
        failures.append("six-hour duration qualification is not a separate explicit opt-in")
    if archive_job.get("if") != "${{ inputs.publish-evidence && inputs.run-soak }}":
        failures.append("provider evidence can publish without an explicit request")
    if _needs(archive_job) != {"paper"} or archive_job.get("runs-on") != "ubuntu-latest":
        failures.append("provider evidence is not archived by a hosted job after qualification")
    archive_text = json.dumps(archive_job, sort_keys=True)
    if "secrets." in archive_text:
        failures.append("provider evidence archival references a credential secret")
    archive_downloads = _action_steps(archive_job, "actions/download-artifact")
    if (
        len(archive_downloads) != 1
        or archive_downloads[0].get("with", {}).get("name")
        != "paper-${{ inputs.candidate-sha }}-${{ github.run_id }}"
    ):
        failures.append("provider evidence archival does not download the current run artifact")
    archive_run_text = _run_text(archive_job)
    for required in (
        'gh release create "provider-evidence-${{ github.run_id }}"',
        '--target "${{ inputs.candidate-sha }}"',
        "--prerelease",
    ):
        if required not in archive_run_text:
            failures.append(f"provider evidence archival omits: {required}")

    allowed_job_writes = {
        ("release.yml", "publish"): {"id-token"},
        ("release.yml", "github-release"): {"contents"},
        ("paper.yml", "archive"): {"contents"},
    }
    for workflow_name, workflow in workflows.items():
        for job_name, job in workflow.get("jobs", {}).items():
            failures.extend(
                _permission_failures(
                    f"{workflow_name}:{job_name}",
                    job.get("permissions"),
                    allowed_job_writes.get((workflow_name, job_name), set()),
                )
            )

    dependabot = REPOSITORY_ROOT / ".github" / "dependabot.yml"
    if 'package-ecosystem: "github-actions"' not in dependabot.read_text():
        failures.append("Dependabot does not maintain pinned GitHub Actions")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    failures = validate_workflows()
    report = {
        "schema_version": 1,
        "workflow_root": str(WORKFLOW_ROOT),
        "failures": failures,
        "passed": not failures,
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(f"workflow policy: {'PASS' if not failures else 'FAIL'} ({len(failures)} failures)")
    for failure in failures:
        print(f"- {failure}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
