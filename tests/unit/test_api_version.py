from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from qy_rag.api.main import app

pytestmark = pytest.mark.smoke


def test_api_version_matches_project_version():
    project = tomllib.loads(
        (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8"))

    assert app.version == project["project"]["version"]
