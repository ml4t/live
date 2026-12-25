from __future__ import annotations

import email
import io
import runpy
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

from scripts.qualification import qualify_artifacts
from scripts.qualification.qualify_artifacts import (
    EXPECTED_AUTHOR,
    EXPECTED_CLASSIFIERS,
    EXPECTED_DESCRIPTION,
    EXPECTED_KEYWORDS,
    EXPECTED_MAINTAINER,
    EXPECTED_URLS,
    QualificationError,
    distribution_pair,
    load_expected_manifests,
    normalized_sdist_manifest,
    normalized_wheel_manifest,
    qualify_install_profiles,
    readme_quick_start,
    run_installed_examples,
    run_readme_quick_start,
    validate_metadata,
)
from scripts.qualification.qualify_artifacts import (
    build_distributions as build_release_distributions,
)
from scripts.qualification.scan_release_secrets import scan_payloads

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def built_distributions(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return build_release_distributions(tmp_path_factory.mktemp("distribution"), "1704067200")


def test_release_manifest_marks_typing_and_excludes_agent_files() -> None:
    wheel, sdist = load_expected_manifests()

    assert "ml4t/live/py.typed" in wheel
    assert "src/ml4t/live/py.typed" in sdist
    assert not any("AGENTS.md" in path or ".workspace" in path for path in wheel | sdist)


def test_artifact_manifest_normalization(tmp_path: Path) -> None:
    wheel_path = tmp_path / "package.whl"
    with zipfile.ZipFile(wheel_path, "w") as archive:
        archive.writestr("ml4t/live/py.typed", b"")
        archive.writestr("ml4t_live-0.1.0.dist-info/METADATA", b"metadata")

    sdist_path = tmp_path / "package.tar.gz"
    with tarfile.open(sdist_path, "w:gz") as archive:
        payload = b"source"
        member = tarfile.TarInfo("ml4t_live-0.1.0/src/ml4t/live/__init__.py")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))

    assert normalized_wheel_manifest(wheel_path) == {
        "ml4t/live/py.typed",
        "<dist-info>/METADATA",
    }
    assert normalized_sdist_manifest(sdist_path) == {"src/ml4t/live/__init__.py"}


def test_external_artifact_input_requires_one_pair(tmp_path: Path) -> None:
    wheel = tmp_path / "candidate.whl"
    sdist = tmp_path / "candidate.tar.gz"
    wheel.touch()
    sdist.touch()

    assert distribution_pair(tmp_path) == (wheel, sdist)
    (tmp_path / "unexpected.whl").touch()
    with pytest.raises(QualificationError, match="exactly one wheel"):
        distribution_pair(tmp_path)


def test_built_distributions_preserve_canonical_public_identity(
    built_distributions: tuple[Path, Path],
) -> None:
    wheel, sdist = built_distributions
    messages = (
        email.message_from_bytes(qualify_artifacts._wheel_member(wheel, ".dist-info/METADATA")),
        email.message_from_bytes(qualify_artifacts._sdist_member(sdist, "/PKG-INFO")),
    )

    for message in messages:
        urls = dict(value.split(", ", maxsplit=1) for value in message.get_all("Project-URL", []))
        assert message["Author-email"] == "Stefan Jansen <stefan@applied-ai.com>"
        assert message["Maintainer-email"] == "Stefan Jansen <pm@ml4trading.io>"
        assert urls["Homepage"] == "https://www.ml4trading.io/"
        assert urls["Documentation"] == "https://www.ml4trading.io/docs/live/"


def test_metadata_contract_accepts_declared_stable_candidate() -> None:
    with (REPOSITORY_ROOT / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    message = email.message.Message()
    message["Name"] = "ml4t-live"
    message["Version"] = qualify_artifacts.CANDIDATE_VERSION
    message["Requires-Python"] = ">=3.12,<3.15"
    message["License-Expression"] = "MIT"
    message["Summary"] = EXPECTED_DESCRIPTION
    message["Author-email"] = EXPECTED_AUTHOR
    message["Maintainer-email"] = EXPECTED_MAINTAINER
    message["Keywords"] = ",".join(sorted(EXPECTED_KEYWORDS))
    for classifier in EXPECTED_CLASSIFIERS:
        message["Classifier"] = classifier
    for label, url in EXPECTED_URLS.items():
        message["Project-URL"] = f"{label}, {url}"
    for dependency in project["dependencies"]:
        message["Requires-Dist"] = dependency

    assert validate_metadata(message, project) == qualify_artifacts.CANDIDATE_VERSION


def test_metadata_contract_rejects_noncanonical_identity() -> None:
    with (REPOSITORY_ROOT / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    message = email.message.Message()
    message["Name"] = "ml4t-live"
    message["Version"] = qualify_artifacts.CANDIDATE_VERSION
    message["Requires-Python"] = ">=3.12,<3.15"
    message["License-Expression"] = "MIT"
    message["Summary"] = "Generic live trading package"
    message["Author-email"] = EXPECTED_AUTHOR
    message["Maintainer-email"] = EXPECTED_MAINTAINER
    message["Keywords"] = ",".join(sorted(EXPECTED_KEYWORDS))
    for classifier in EXPECTED_CLASSIFIERS:
        message["Classifier"] = classifier
    for label, url in EXPECTED_URLS.items():
        message["Project-URL"] = f"{label}, {url}"
    for dependency in project["dependencies"]:
        message["Requires-Dist"] = dependency

    with pytest.raises(QualificationError, match="Summary"):
        validate_metadata(message, project)


def test_metadata_contract_rejects_development_build_of_stable_candidate() -> None:
    with (REPOSITORY_ROOT / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    message = email.message.Message()
    message["Name"] = "ml4t-live"
    message["Version"] = f"{qualify_artifacts.CANDIDATE_VERSION}.dev1"
    message["Requires-Python"] = ">=3.12,<3.15"
    message["License-Expression"] = "MIT"
    message["Summary"] = EXPECTED_DESCRIPTION
    message["Author-email"] = EXPECTED_AUTHOR
    message["Maintainer-email"] = EXPECTED_MAINTAINER
    message["Keywords"] = ",".join(sorted(EXPECTED_KEYWORDS))
    for classifier in EXPECTED_CLASSIFIERS:
        message["Classifier"] = classifier
    for label, url in EXPECTED_URLS.items():
        message["Project-URL"] = f"{label}, {url}"
    for dependency in project["dependencies"]:
        message["Requires-Dist"] = dependency

    with pytest.raises(QualificationError, match="Version"):
        validate_metadata(message, project)


def test_metadata_contract_rejects_unqualified_python_315_advertisement() -> None:
    message = email.message.Message()
    message["Name"] = "ml4t-live"
    message["Version"] = qualify_artifacts.CANDIDATE_VERSION
    message["Requires-Python"] = ">=3.12"
    message["License-Expression"] = "MIT"

    with pytest.raises(QualificationError, match="Requires-Python"):
        validate_metadata(message, {"dependencies": []})


def test_secret_scan_reports_only_redacted_location() -> None:
    payload = b"key=" + b"AKIA" + (b"A" * 16)

    result = scan_payloads((("private/location", payload),))

    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.pattern == "aws-access-key"
    assert finding.location_digest != "private/location"
    assert "AKIA" not in repr(finding)


def test_secret_scan_detects_broker_ids_authenticated_urls_and_signed_urls() -> None:
    payload = (
        b"DU7654321\n"
        b"https://person:credential@example.test/path\n"
        b"https://example.test/object?X-Amz-Signature=abcdef0123456789\n"
    )

    result = scan_payloads((("fixture", payload),))

    assert {finding.pattern for finding in result.findings} == {
        "broker-account-id",
        "signed-url-query",
        "url-basic-auth",
    }


@pytest.mark.parametrize("python_versions", [None, ("3.12", "3.14")])
def test_install_matrix_continues_after_profile_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, python_versions: tuple[str, ...] | None
) -> None:
    wheel = tmp_path / "candidate.whl"
    sdist = tmp_path / "candidate.tar.gz"
    wheel.touch()
    sdist.touch()
    calls: list[tuple[str, str]] = []

    def fake_install(artifact: Path, python: str, expected: str, root: Path) -> None:
        calls.append((artifact.suffix, python))
        if len(calls) == 1:
            raise QualificationError("seeded profile failure")

    monkeypatch.setattr(qualify_artifacts, "install_profile", fake_install)

    args = {} if python_versions is None else {"python_versions": python_versions}
    results = qualify_install_profiles((wheel, sdist), "0.1.0", tmp_path / "profiles", **args)

    expected_versions = python_versions or ("3.12", "3.13", "3.14")
    assert tuple(python for _, python in calls) == expected_versions * 2
    assert len(results) == 2 * len(expected_versions)
    assert not results[0].passed
    assert all(result.passed for result in results[1:])


def test_readme_quick_start_is_credential_free_public_api() -> None:
    source = readme_quick_start()

    compile(source, "README.md", "exec")
    assert "from ml4t.live import" in source
    assert "api_key" not in source


def test_readme_quick_start_runner_requires_documented_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = tmp_path / "python"
    python.touch()

    def fake_run(command, *, cwd, environment=None, expected_returncode=0):
        assert Path(command[-1]).read_text() == readme_quick_start()
        return type("Result", (), {"stdout": "shadow position: 10 SPY\n"})()

    monkeypatch.setattr(qualify_artifacts, "_run", fake_run)
    run_readme_quick_start(python, tmp_path)


def test_installed_example_runner_requires_each_expected_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = tmp_path / "python"
    python.touch()
    seen: list[str] = []

    def fake_run(command, *, cwd, environment=None, expected_returncode=0):
        name = Path(command[-1]).name
        seen.append(name)
        output = {
            "risk_guard_demo.py": (
                "fresh_data_order: accepted\nstale_data_block: rejected\nkill_switch_active: True\n"
            ),
            "shadow_mode_demo.py": (
                "Starting shadow mode demo\nFinished shadow mode demo. final_positions=DEMO:10\n"
            ),
            "startup_reconciliation_demo.py": (
                'Startup reconciliation report:\n{"clean": false}\n'
            ),
        }[name]
        return type("Result", (), {"stdout": output, "stderr": ""})()

    monkeypatch.setattr(qualify_artifacts, "_run", fake_run)
    run_installed_examples(python, tmp_path / "profile")

    assert seen == [
        "risk_guard_demo.py",
        "shadow_mode_demo.py",
        "startup_reconciliation_demo.py",
    ]


@pytest.mark.parametrize(
    "name",
    ("risk_guard_demo.py", "shadow_mode_demo.py", "startup_reconciliation_demo.py"),
)
def test_deterministic_demo_adapters_declare_execution_capabilities(name: str) -> None:
    namespace = runpy.run_path(str(REPOSITORY_ROOT / "examples" / name))
    broker = namespace["DemoBroker"]()

    assert broker.execution_capabilities == frozenset()
