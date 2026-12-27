# SPDX-License-Identifier: Apache-2.0

"""Contract test: 001_initial.sql matches Spec 02 §3.3 with exactly 52 STRICT tables."""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.schema_index import (  # noqa: E402
    DEFAULT_DDL,
    DEFAULT_SPEC,
    compare_schema_and_spec,
    load_ddl_schema,
)


def test_schema_index_matches_spec_with_52_strict_tables() -> None:
    ddl_path = _REPO_ROOT / DEFAULT_DDL
    spec_path = _REPO_ROOT / DEFAULT_SPEC

    errors = compare_schema_and_spec(ddl_path, spec_path)
    assert errors == [], "\n".join(errors)

    schema, non_strict = load_ddl_schema(ddl_path)
    assert non_strict == []
    assert len(schema) == 52
