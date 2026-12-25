"""Qualify clean-environment and explicitly cleaned in-place upgrades."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from scripts.qualification.audit_dependencies import osv_advisories

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def run(command: list[str], environment: dict[str, str] | None = None) -> None:
    print(f"$ {' '.join(command)}", flush=True)
    subprocess.run(command, cwd=REPOSITORY_ROOT, env=environment, check=True)


def create_environment(path: Path) -> Path:
    run(["uv", "venv", "--python", "3.12", str(path)])
    return path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def audit_installation(
    python: Path, environment: dict[str, str], label: str
) -> tuple[dict[str, str], dict[str, list[str]]]:
    versions: dict[str, str] = json.loads(
        subprocess.check_output(
            [
                str(python),
                "-I",
                "-c",
                "import json,importlib.metadata as m; "
                "print(json.dumps({d.metadata['Name']:d.version for d in m.distributions()}))",
            ],
            cwd=python.parent,
            env=environment,
            text=True,
        )
    )
    advisories = osv_advisories(
        [(name, version) for name, version in versions.items() if name != "ml4t-live"]
    )
    print(
        json.dumps(
            {"environment": label, "versions": versions, "advisories": advisories},
            indent=2,
            sort_keys=True,
        ),
        flush=True,
    )
    return versions, advisories


def qualify_installation(python: Path, environment: dict[str, str], label: str) -> bool:
    run(["uv", "pip", "check", "--python", str(python)], environment)
    versions, advisories = audit_installation(python, environment, label)
    failed = any(advisories.values()) or "orjson" in versions
    if not failed:
        run(
            [str(python), "-I", str(REPOSITORY_ROOT / "scripts/qualification/installed_smoke.py")],
            {**environment, "ML4T_EXPECTED_VERSION": versions["ml4t-live"]},
        )
    print(f"{label}: {'FAIL' if failed else 'PASS'}", flush=True)
    return not failed


def check_upgrade(wheel: Path | None = None) -> bool:
    with tempfile.TemporaryDirectory(prefix="ml4t-live-upgrade-") as directory:
        root = Path(directory)
        python = create_environment(root / "existing")
        run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(python),
                "ml4t-live==0.1.2",
                "ccxt==4.5.74",
                "aiohttp==3.14.3",
            ]
        )
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        environment.pop("SETUPTOOLS_SCM_PRETEND_VERSION", None)
        if wheel is None:
            run(
                [
                    "uv",
                    "build",
                    "--wheel",
                    "--out-dir",
                    str(root / "dist"),
                    "--build-constraints",
                    "build-constraints.txt",
                ],
                environment,
            )
            wheel = next((root / "dist").glob("*.whl"))
        clean_python = create_environment(root / "clean")
        run(["uv", "pip", "install", "--python", str(clean_python), str(wheel)], environment)
        clean_passed = qualify_installation(clean_python, environment, "clean-environment upgrade")

        run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(python),
                "--upgrade-package",
                "ml4t-live",
                str(wheel),
            ],
            environment,
        )
        versions, _ = audit_installation(python, environment, "in-place before cleanup")
        # An ordinary installer retains orphan dependencies. Follow the documented cleanup in this
        # dedicated environment, then check consistency and audit the entire installed environment.
        if "orjson" in versions:
            run(["uv", "pip", "uninstall", "--python", str(python), "orjson"], environment)
        existing_passed = qualify_installation(python, environment, "existing-environment upgrade")
        return clean_passed and existing_passed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel", type=Path)
    args = parser.parse_args()
    return int(not check_upgrade(args.wheel))


if __name__ == "__main__":
    raise SystemExit(main())
