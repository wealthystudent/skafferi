# SPDX-License-Identifier: Apache-2.0

"""Contract test: zero PII, host paths, private domains, or tokens in tracked files."""

import re
import shutil
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9._/-])/home/[A-Za-z0-9._-]+")
_PRIVATE_DOMAIN_RE = re.compile(
    r"\b[A-Za-z0-9-]+\.(?:lan|local|internal|home\.arpa)\b", re.IGNORECASE
)
_REAL_TOKEN_RE = re.compile(r"\b(?:skafferi|oida)_mcp_[A-Za-z0-9_-]{20,}\b")
_RAW_ORDER_MARKER_RE = re.compile(r'"delivery_address"\s*:')

_ALLOWED_EMAIL_DOMAINS = frozenset({"example.invalid", "example.com"})
_BINARY_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".whl"})
_FORBIDDEN_DB_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"})
_EXCLUDED_PATHS = frozenset(
    {
        "packages/skafferi/tests/contracts/test_repo_hygiene.py",
    }
)


def _tracked_files() -> list[Path]:
    git = shutil.which("git")
    assert git is not None, "git executable not found"
    result = subprocess.run(  # noqa: S603
        [git, "ls-files", "-z"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [
        _REPO_ROOT / entry
        for entry in result.stdout.split("\0")
        if entry and entry not in _EXCLUDED_PATHS
    ]


def _scan_dir_files() -> list[Path]:
    """Scan both tracked files and newly created source/config/data files before commit."""
    tracked = set(_tracked_files())
    for base in ("packages", "tools", "deploy", ".github", "docs"):
        root = _REPO_ROOT / base
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(_REPO_ROOT).as_posix()
            if "__pycache__" in path.parts or rel in _EXCLUDED_PATHS:
                continue
            if path.suffix in _BINARY_SUFFIXES:
                continue
            tracked.add(path)
    return sorted(tracked)


def test_repo_contains_no_pii_host_paths_or_tokens() -> None:
    violations: list[str] = []
    for tracked_path in _tracked_files():
        if tracked_path.suffix.lower() in _FORBIDDEN_DB_SUFFIXES or tracked_path.name.endswith(
            ("-wal", "-shm")
        ):
            rel_db = tracked_path.relative_to(_REPO_ROOT).as_posix()
            violations.append(f"{rel_db}: forbidden SQLite database artifact tracked in git")
    for path in _scan_dir_files():
        if not path.exists() or path.suffix in _BINARY_SUFFIXES:
            continue
        if path.suffix.lower() in _FORBIDDEN_DB_SUFFIXES:
            rel_db = path.relative_to(_REPO_ROOT).as_posix()
            violations.append(f"{rel_db}: forbidden SQLite database file in repository tree")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = path.relative_to(_REPO_ROOT).as_posix()
        for match in _EMAIL_RE.finditer(text):
            domain = match.group(0).split("@", 1)[1].lower()
            if domain not in _ALLOWED_EMAIL_DOMAINS and not domain.endswith(".example.invalid"):
                violations.append(f"{rel}: email")
        violations.extend(f"{rel}: host path" for _match in _HOME_PATH_RE.finditer(text))
        violations.extend(f"{rel}: private domain" for _match in _PRIVATE_DOMAIN_RE.finditer(text))
        violations.extend(f"{rel}: real token shape" for _match in _REAL_TOKEN_RE.finditer(text))
        if _RAW_ORDER_MARKER_RE.search(text):
            violations.append(f"{rel}: raw order delivery_address marker")
    assert not violations, "\n".join(violations)
