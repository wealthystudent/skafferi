# SPDX-License-Identifier: Apache-2.0

"""Shared CLI runner interfaces, exit codes, and TTY confirmation helpers."""

import json
import os
import sys
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from skafferi.config.home import Home
from skafferi.services.container import ServiceContainer

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_TEMPFAIL = 75
EXIT_CONFIG = 78

YES_HELP = "Skip the typed human confirmation (for scripts; no human check is done)"


@dataclass(frozen=True, slots=True)
class CliRunners:
    """Injected composition-root callbacks decoupling skafferi.cli from mcp and runtime."""

    open_services: Callable[[Home, Literal["rw", "ro"]], AbstractContextManager[ServiceContainer]]
    run_job: Callable[[ServiceContainer, str, bool], Awaitable[dict[str, object]]]
    run_serve: Callable[[Home], Coroutine[object, object, int]]
    run_mcp_stdio: Callable[[Home, str], Coroutine[object, object, int]]
    run_mcp_remote: Callable[[str, Path], Coroutine[object, object, int]]
    is_serve_busy: Callable[[Home], bool]
    acquire_serve_lease: Callable[[Home], AbstractContextManager[None]]


class _TtyLike(Protocol):
    def write(self, text: str) -> None: ...
    def readline(self) -> str: ...
    def close(self) -> None: ...


class _DevTty:
    """Minimal line I/O on the controlling terminal, independent of redirected stdin/stdout."""

    def __init__(self) -> None:
        self._fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)

    def write(self, text: str) -> None:
        os.write(self._fd, text.encode("utf-8"))

    def readline(self) -> str:
        buf = bytearray()
        while True:
            chunk = os.read(self._fd, 1)
            if not chunk:
                break
            buf += chunk
            if chunk == b"\n":
                break
        return buf.decode("utf-8", errors="replace")

    def close(self) -> None:
        os.close(self._fd)


def _open_tty() -> _TtyLike:
    return _DevTty()


def require_tty_or_yes(*, yes: bool, action: str, target: str, summary: str) -> None:
    """Require typed human confirmation of `target` on the controlling TTY unless --yes was passed.

    A bare isatty() check is not enough: an agent driving a pseudo-terminal passes it silently.
    The operator must type the exact target (SKU, rule id, new value, ...) read from /dev/tty;
    EOF or any mismatch refuses the action.
    """
    if yes:
        return
    if not sys.stdin.isatty():
        raise PermissionError(
            f"{action} requires an interactive local TTY (or pass --yes explicitly)"
        )
    try:
        tty = _open_tty()
    except OSError as exc:
        raise PermissionError(
            f"{action} could not open /dev/tty for confirmation (or pass --yes explicitly)"
        ) from exc
    try:
        tty.write(f"{action}: {summary}\nType {target!r} to confirm: ")
        answer = tty.readline()
    finally:
        tty.close()
    if not answer:
        raise PermissionError(f"{action} aborted: no confirmation received")
    if answer.strip() != target:
        raise PermissionError(f"{action} aborted: confirmation did not match {target!r}")


def emit_output(payload: object, *, as_json: bool) -> None:
    """Write either canonical JSON or concise plain text to stdout."""
    if as_json:
        sys.stdout.write(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str) + "\n"
        )
    elif isinstance(payload, str):
        sys.stdout.write(payload.rstrip("\n") + "\n")
    else:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")
    sys.stdout.flush()
