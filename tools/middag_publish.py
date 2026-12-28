# SPDX-License-Identifier: Apache-2.0

"""Host-side publisher for the read-only Middag mini-app in Admin Hub.

Runs on the host next to the Skafferi container, builds the self-contained page via
`skafferi card middag-page`, hashes it with `generated_at` blanked, and publishes via
`admin-pub` only when the content changed or the last publish is older than 20 hours.
Standard library only.

    SKAFFERI_CMD      command that runs the Skafferi CLI
                      (default: "docker exec skafferi-skafferi-1 skafferi")
    ADMIN_PUB_CMD     admin-pub executable or command (default: "admin-pub")
    MIDDAG_STATE_DIR  state directory (default: ~/.local/state/skafferi-middag)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

DEFAULT_SKAFFERI_CMD = "docker exec skafferi-skafferi-1 skafferi"
DEFAULT_ADMIN_PUB_CMD = "admin-pub"
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "skafferi-middag"
DEFAULT_MAX_AGE_HOURS = 20.0
MAX_PAGE_BYTES = 500 * 1024
_STATE_FILE = "state.json"
_GENERATED_AT_RE = re.compile(r'"generated_at"\s*:\s*"[^"]*"')
_ADMIN_PUB_ARGS = [
    "miniapp",
    "put",
    "middag",
    "--name",
    "Middag",
    "--subtitle",
    "Ukas middager og oppskrifter",
    "--project",
    "skafferi",
    "--code",
    "MI",
    "--color",
    "#f59e0b",
]


class PublishError(RuntimeError):
    """Raised when building or publishing the Middag page fails."""


def blank_generated_at(page: str) -> str:
    """Return `page` with the embedded `generated_at` timestamp blanked for stable hashing."""
    return _GENERATED_AT_RE.sub('"generated_at":""', page, count=1)


def page_hash(page: str) -> str:
    """SHA-256 hex digest of `page` with `generated_at` blanked."""
    return hashlib.sha256(blank_generated_at(page).encode("utf-8")).hexdigest()


def load_state(state_dir: Path) -> dict[str, object] | None:
    path = state_dir / _STATE_FILE
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def save_state(state_dir: Path, *, digest: str, published_at: float) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / _STATE_FILE
    payload = json.dumps({"hash": digest, "published_at": published_at}, sort_keys=True) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=state_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def should_publish(
    state: dict[str, object] | None,
    current_hash: str,
    *,
    now: float,
    max_age_s: float,
    force: bool = False,
) -> tuple[bool, str]:
    """Decide whether to publish and return `(publish, reason)`."""
    if force:
        return True, "forced"
    if state is None:
        return True, "initial"
    last_hash = state.get("hash")
    last_pub = state.get("published_at")
    if last_hash != current_hash:
        return True, "changed"
    if not isinstance(last_pub, (int, float)) or isinstance(last_pub, bool):
        return True, "missing_timestamp"
    if now - float(last_pub) >= max_age_s:
        return True, "heartbeat"
    return False, "unchanged"


def build_page(*, skafferi_cmd: str, timeout: float = 60.0) -> str:
    cmd = [*shlex.split(skafferi_cmd), "card", "middag-page"]
    try:
        proc = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PublishError(f"failed to run skafferi builder: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[-400:]
        raise PublishError(f"skafferi card middag-page exited {proc.returncode}: {detail}")
    page = proc.stdout
    if not page.strip() or "middag-data" not in page:
        raise PublishError("skafferi card middag-page returned empty or invalid HTML")
    size = len(page.encode("utf-8"))
    if size > MAX_PAGE_BYTES:
        raise PublishError(f"middag page is {size} bytes, exceeding {MAX_PAGE_BYTES} byte limit")
    return page


def run_admin_pub(page: str, *, admin_pub_cmd: str, timeout: float = 60.0) -> str:
    fd, tmp_name = tempfile.mkstemp(prefix="skafferi-middag-", suffix=".html")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(page)
        cmd = [*shlex.split(admin_pub_cmd), *_ADMIN_PUB_ARGS, "--file", str(tmp_path)]
        try:
            proc = subprocess.run(  # noqa: S603
                cmd, capture_output=True, text=True, timeout=timeout, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PublishError(f"failed to run admin-pub: {exc}") from exc
        if proc.returncode != 0:
            # Never echo environment or command tokens; only a short safe tail of stderr/stdout.
            detail = (proc.stderr or proc.stdout).strip()[-300:]
            raise PublishError(f"admin-pub exited {proc.returncode}: {detail}")
        return proc.stdout.strip()
    finally:
        tmp_path.unlink(missing_ok=True)


def publish_once(
    *,
    state_dir: Path,
    max_age_s: float = DEFAULT_MAX_AGE_HOURS * 3600.0,
    force: bool = False,
    now: float | None = None,
    builder: Callable[[], str] | None = None,
    publisher: Callable[[str], str] | None = None,
) -> tuple[bool, str]:
    """Run one check-and-publish cycle. Keeps existing state untouched on any failure."""
    ts = float(now) if now is not None else time.time()  # noqa: TID251
    build_fn = builder or (
        lambda: build_page(skafferi_cmd=os.environ.get("SKAFFERI_CMD", DEFAULT_SKAFFERI_CMD))
    )
    pub_fn = publisher or (
        lambda html: run_admin_pub(
            html, admin_pub_cmd=os.environ.get("ADMIN_PUB_CMD", DEFAULT_ADMIN_PUB_CMD)
        )
    )

    page = build_fn()
    digest = page_hash(page)
    state = load_state(state_dir)
    do_pub, reason = should_publish(state, digest, now=ts, max_age_s=max_age_s, force=force)
    if not do_pub:
        return False, f"skipped ({reason})"

    out = pub_fn(page)
    save_state(state_dir, digest=digest, published_at=ts)
    size = len(page.encode("utf-8"))
    summary = f"published ({reason}, {size} bytes)"
    if out:
        summary = f"{summary}: {out}"
    return True, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="Publish even if hash is unchanged")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("MIDDAG_STATE_DIR", str(DEFAULT_STATE_DIR))),
        help="Directory for publish state",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help="Republish heartbeat interval in hours",
    )
    args = parser.parse_args(argv)
    try:
        _published, msg = publish_once(
            state_dir=args.state_dir,
            max_age_s=max(0.0, float(args.max_age_hours)) * 3600.0,
            force=bool(args.force),
        )
    except PublishError as exc:
        print(f"middag-publish error: {exc}", file=sys.stderr)
        return 1
    print(msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
