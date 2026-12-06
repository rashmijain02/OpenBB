"""Test the extension map."""

import json
import os
from pathlib import Path

import pytest

# Quarantined (#1522) where poetry-core is absent: the portfolio venv does not
# install it, and these checks parse Poetry constraints with it.
pytest.importorskip(
    "poetry.core", reason="Quarantined (#1522): needs poetry-core installed"
)

# pylint: disable=wrong-import-position
from poetry.core.constraints.version import (  # noqa: E402
    Version,
    VersionConstraint,
    parse_constraint,
)
from poetry.core.pyproject.toml import PyProjectTOML  # noqa: E402


def create_ext_map(extensions: dict) -> dict[str, Version]:
    """Create the extension map from extension."""
    ext_map = {}
    for _, v in extensions.items():
        for value in v:
            name, version = value.split("@")
            ext_map[name] = Version.parse(version)
    return ext_map


def load_req_ext(file: Path) -> dict[str, VersionConstraint]:
    """Load the required extensions from pyproject.toml."""
    pyproject = PyProjectTOML(file)
    deps = pyproject.data["tool"]["poetry"]["dependencies"]
    req_ext = {}
    for k, v in deps.items():
        if k.startswith("openbb-") and k not in ("openbb-core"):
            name = k[7:].replace("-", "_")
            if isinstance(v, str):
                req_ext[name] = parse_constraint(v)
            elif isinstance(v, dict) and not v.get("optional", False):
                req_ext[name] = parse_constraint(v["version"])
    return req_ext


def _strict_extension_map_enabled() -> bool:
    """Return whether generated package artifacts must fail the test."""
    explicit = os.environ.get("OPENBB_STRICT_EXTENSION_MAP") == "1"
    continuous_integration = os.environ.get("CI", "").lower() == "true"
    return explicit or continuous_integration


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({}, False),
        ({"OPENBB_STRICT_EXTENSION_MAP": "1"}, True),
        ({"CI": "true"}, True),
        ({"CI": "TRUE"}, True),
    ],
)
def test_strict_extension_map_enabled(monkeypatch, environment, expected):
    """Recognize explicit strict mode and the standard CI environment."""
    monkeypatch.delenv("OPENBB_STRICT_EXTENSION_MAP", raising=False)
    monkeypatch.delenv("CI", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    assert _strict_extension_map_enabled() is expected


@pytest.mark.order(1)
def test_extension_map():
    """Ensure package folder exists, __init__.py is present, no static assets, and reference.json core version matches."""
    this_dir = Path(__file__).parent
    package_dir = Path(this_dir, "..", "core", "openbb", "package").resolve()
    assert (
        package_dir.exists() and package_dir.is_dir()
    ), f"Package directory '{package_dir}' does not exist."
    init_file = package_dir / "__init__.py"
    assert (
        init_file.exists() and init_file.is_file()
    ), f"'__init__.py' not found in package directory '{package_dir}'."
    contents = [
        p.name
        for p in package_dir.iterdir()
        if p.name not in ("__init__.py", "__pycache__")
    ]

    # Check reference.json core version matches pyproject.toml openbb-core version
    ref_path = Path(this_dir, "..", "core", "openbb", "assets", "reference.json")
    with open(ref_path, encoding="utf-8") as f:
        reference = json.load(f)
    core_version = reference.get("info", {}).get("core")

    pyproject_path = Path(this_dir, "..", "pyproject.toml")
    pyproject = PyProjectTOML(pyproject_path)
    openbb_core_version = pyproject.data["tool"]["poetry"]["dependencies"][
        "openbb-core"
    ]
    if isinstance(openbb_core_version, dict):
        openbb_core_version = openbb_core_version["version"]
    assert core_version == openbb_core_version.lstrip("^"), (
        f"reference.json core version '{core_version}'"
        f" does not match pyproject.toml openbb-core version '{openbb_core_version}'"
    )

    # Generated files are expected in local editable environments, but
    # GitHub Actions and explicit strict-mode runs must fail on them.
    if contents and not _strict_extension_map_enabled():
        pytest.skip(
            "Package directory contains generated files (expected after "
            "openbb.build() or editable install). This test enforces "
            "'no generated files committed to the repo' in CI or when "
            "OPENBB_STRICT_EXTENSION_MAP=1. "
            f"Files present: {contents}"
        )

    assert not contents, (
        "Generated package files are forbidden in CI and strict mode."
        + " Remove them from the repository before committing."
        f" Unexpected files or folders found in package directory: {contents}"
    )
