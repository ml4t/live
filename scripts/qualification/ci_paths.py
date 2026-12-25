"""Select native OS checks for changes to platform-sensitive Live contracts."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

NATIVE_FILES = {
    ".github/workflows/ci.yml",
    ".github/workflows/ecosystem.yml",
    ".github/workflows/stable-qualification.yml",
    ".github/workflows/release.yml",
    "pyproject.toml",
    "uv.lock",
    "build-constraints.txt",
    "dependency-policy.toml",
    "artifact-manifest.toml",
    "src/ml4t/live/engine.py",
    "src/ml4t/live/persistence.py",
    "src/ml4t/live/safety.py",
    "scripts/qualification/provider_contract.py",
    "scripts/qualification/provider_stage_evidence.py",
    "scripts/qualification/qualify_artifacts.py",
    "tests/unit/test_engine_transactions.py",
    "tests/unit/test_secure_persistence.py",
    "tests/unit/test_provider_transport_compatibility.py",
    "tests/unit/test_provider_stage_evidence.py",
    "tests/unit/test_safe_broker.py",
    "tests/unit/test_safety_config.py",
    "tests/unit/test_broker_contract.py",
    "tests/unit/test_feed_qualification.py",
    "tests/unit/test_provider_contract.py",
    "tests/contracts/test_causal_strategy_parity.py",
}
NATIVE_DIRECTORIES = (
    "src/ml4t/live/brokers/",
    "src/ml4t/live/feeds/",
)


def native_risk(event: dict[str, Any], event_name: str, root: Path) -> bool:
    """Use the event's exact revisions; uncertain changes require native tests."""
    try:
        if event_name == "pull_request":
            base = event["pull_request"]["base"]["sha"]
            head = event["pull_request"]["head"]["sha"]
            separator = "..."
        elif event_name == "push":
            base, head = event["before"], event["after"]
            separator = ".."
        else:
            return True
        if any(not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40 for sha in (base, head)):
            return True
        checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True)
        if checkout.strip() != head:
            return True
        # Treat renames as deletion plus addition so either path can trigger native checks.
        changed = subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}{separator}{head}", "--"],
            cwd=root,
        )
    except (KeyError, TypeError, OSError, subprocess.SubprocessError):
        return True
    paths = (os.fsdecode(name) for name in changed.split(b"\0") if name)
    return any(path in NATIVE_FILES or path.startswith(NATIVE_DIRECTORIES) for path in paths)


def main() -> int:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        risk = native_risk(event, os.environ["GITHUB_EVENT_NAME"], Path.cwd())
    except (KeyError, OSError, ValueError):
        risk = True
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"native_os={str(risk).lower()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
