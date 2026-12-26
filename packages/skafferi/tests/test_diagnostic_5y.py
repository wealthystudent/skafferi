# SPDX-License-Identifier: Apache-2.0

"""Tests for tools/diagnostic_5y.py read-only safety and PII-free JSON output."""

import hashlib
import json
import sys
from pathlib import Path

from test_import_v1 import _create_synthetic_v1_db

_TOOLS_DIR = Path(__file__).resolve().parents[3] / "tools"


def test_diagnostic_5y_readonly_and_pii_free(tmp_path: Path) -> None:
    if str(_TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(_TOOLS_DIR))
    import diagnostic_5y  # type: ignore[import-not-found]

    src = tmp_path / "v1_diag.db"
    _create_synthetic_v1_db(src)
    before_sha = hashlib.sha256(src.read_bytes()).hexdigest()
    before_files = sorted(p.name for p in tmp_path.iterdir())

    payload = diagnostic_5y.run_diagnostic(src)
    serialized = json.dumps(payload, sort_keys=True)

    # Read-only guarantee: source file hash unchanged, zero sidecar WAL/SHM files left
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before_sha
    assert sorted(p.name for p in tmp_path.iterdir()) == before_files

    # Aggregate schema checks & zero PII leakage
    assert payload["schema_version"] == 1
    assert payload["history_mode"] == "legacy_reconstructed"
    assert len(payload["awaiting_5y_diagnostic_keys"]) == 11
    for forbidden in (
        "Demo Family",
        "Ola",
        "Secret Name",
        "Secret Street",
        "ORD-1",
        "SECRET_CAL_PII",
    ):
        assert forbidden not in serialized
