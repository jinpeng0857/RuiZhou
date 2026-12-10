"""Legacy PyMuPDF imports must not emit a deprecation warning."""
from pathlib import Path
import subprocess
import sys

import pytest

pytestmark = pytest.mark.smoke


ROOT = Path(__file__).resolve().parents[1]


def test_pdf_modules_import_without_legacy_fitz_warning():
    script = "import qy_rag.ingestion.assets"
    result = subprocess.run(
        [sys.executable, "-W", "error::FutureWarning", "-c", script],
        cwd=ROOT, capture_output=True,
    )

    error_text = result.stderr.decode("utf-8", errors="replace")
    assert result.returncode == 0, error_text
