# SPDX-License-Identifier: Apache-2.0

"""Contract tests verifying AST determinism/safety gate rules R1-R8."""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.check_determinism import check_source  # noqa: E402


def _rules(source: str, rel_path: str = "packages/skafferi/src/skafferi/composer/x.py") -> set[str]:
    return {f.rule for f in check_source(source, Path(rel_path))}


def test_r1_wall_clock_blocked_outside_clock_module() -> None:
    assert "R1" in _rules("from datetime import date\nx = date.today()\n")
    assert "R1" in _rules("import datetime as dt\nx = dt.datetime.now()\n")
    assert "R1" in _rules("import time\nx = time.localtime()\n")
    assert "R1" not in _rules("import time\nx = time.localtime(0)\n")
    assert "R1" not in _rules(
        "from datetime import UTC, datetime\nx = datetime.now(UTC)\n",
        "packages/skafferi/src/skafferi/clock.py",
    )


def test_r2_ambient_randomness_blocked() -> None:
    assert "R2" in _rules("import random\nx = random.choice([1, 2])\n")
    assert "R2" in _rules("import uuid\nx = uuid.uuid4()\n")
    assert "R2" in _rules("import secrets\nx = secrets.token_hex(8)\n")
    assert "R2" not in _rules(
        "import random\nrng = random.Random(20261218)\n",
        "packages/skafferi-fixture/src/skafferi_fixture/archetypes.py",
    )
    assert "R2" not in _rules(
        "import secrets\nx = secrets.token_hex(8)\n",
        "packages/skafferi/src/skafferi/cli/tokens.py",
    )


def test_r3_dynamic_import_allowed_only_in_registry() -> None:
    assert "R3" in _rules("import importlib\nimportlib.import_module('foo')\n")
    assert "R3" in _rules("from importlib.metadata import entry_points\nentry_points()\n")
    assert "R3" in _rules("x = __import__('os')\n")
    assert "R3" not in _rules(
        "from importlib.metadata import entry_points\nentry_points()\n",
        "packages/skafferi/src/skafferi/providers/registry.py",
    )


def test_r4_swallowed_sql_error_in_store() -> None:
    bad = (
        "import sqlite3\n"
        "def f(conn):\n"
        "    try:\n"
        "        conn.execute('SELECT 1')\n"
        "    except sqlite3.OperationalError:\n"
        "        return []\n"
    )
    good = (
        "import sqlite3\n"
        "def f(conn):\n"
        "    try:\n"
        "        conn.execute('SELECT 1')\n"
        "    except sqlite3.OperationalError:\n"
        "        raise\n"
    )
    assert "R4" in _rules(bad, "packages/skafferi/src/skafferi/store/repo.py")
    assert "R4" not in _rules(good, "packages/skafferi/src/skafferi/store/repo.py")


def test_r5_env_reads_allowed_only_in_config() -> None:
    assert "R5" in _rules("import os\nx = os.getenv('FOO')\n")
    assert "R5" in _rules("from os import environ\nx = environ.get('FOO')\n")
    assert "R5" not in _rules(
        "import os\nx = os.environ.get('SKAFFERI_HOME')\n",
        "packages/skafferi/src/skafferi/config/home.py",
    )


def test_r6_raw_http_and_apprise_forbidden() -> None:
    assert "R6" in _rules("import apprise\n")
    assert "R6" in _rules("import http.client\n")
    assert "R6" in _rules("from urllib.request import urlopen\n")
    assert "R6" in _rules("import requests\n")
    assert "R6" not in _rules("from urllib.parse import urlsplit\n")


def test_r7_checkout_vocabulary_forbidden_without_false_positives() -> None:
    assert "R7" in _rules("def checkout_cart(): pass\n")
    assert "R7" in _rules("def placeOrder(): pass\n")
    assert "R7" in _rules("def submit_order(): pass\n")
    assert "R7" in _rules("async def pay(): pass\n")
    assert "R7" not in _rules("def build_payload(): pass\n")
    assert "R7" not in _rules("def replay_history(): pass\n")


def test_r8_postponed_annotations_forbidden() -> None:
    assert "R8" in _rules("from __future__ import annotations\n")


def test_determinism_gate_review_regressions() -> None:
    assert "R2" in _rules("import random\nrng = random.Random()\n")
    assert "R2" in _rules("import random\nrng = random.Random(None)\n")
    assert "R1" in _rules("from datetime import datetime\nfn = datetime.now\nfn()\n")
    assert "R4" in _rules(
        "import builtins\n"
        "def f(conn):\n"
        "    try:\n"
        "        conn.execute('SELECT 1')\n"
        "    except* builtins.Exception:\n"
        "        return None\n",
        "packages/skafferi/src/skafferi/store/repo.py",
    )
    assert "R4" in _rules(
        "import sqlite3\n"
        "def f(conn, flag):\n"
        "    try:\n"
        "        conn.execute('SELECT 1')\n"
        "    except sqlite3.OperationalError:\n"
        "        if flag:\n"
        "            return None\n"
        "        raise\n",
        "packages/skafferi/src/skafferi/store/repo.py",
    )
    assert "R3" in _rules(
        "from importlib.metadata import entry_points\n"
        "eps = entry_points()\n"
        "for item in eps:\n"
        "    item.load()\n"
    )
