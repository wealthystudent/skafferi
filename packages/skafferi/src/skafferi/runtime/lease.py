# SPDX-License-Identifier: Apache-2.0

"""Exclusive serve lease over $SKAFFERI_HOME/run/serve.lock (Spec 01 §4.2, Spec 04 §6.2)."""

import fcntl
import os
from pathlib import Path
from types import TracebackType

from skafferi.config.home import Home


class ServeLeaseBusyError(RuntimeError):
    """Raised when another `skafferi serve` process already holds run/serve.lock (exit 75)."""


class ServeLease:
    """Exclusive non-blocking flock lease for `skafferi serve` and `skafferi reactivate`."""

    def __init__(self, home: Home) -> None:
        self._home = home
        self._lock_path: Path = home.run_dir / "serve.lock"
        self._fd: int | None = None

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    def acquire(self) -> None:
        self._home.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise ServeLeaseBusyError(
                f"Another skafferi serve process holds {self._lock_path}"
            ) from exc
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(fd)
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> "ServeLease":
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        del exc_type, exc_val, exc_tb
        self.release()


def is_serve_lease_held(home: Home) -> bool:
    """Return True iff another process currently holds run/serve.lock."""
    lock_path = home.run_dir / "serve.lock"
    if not lock_path.exists():
        return False
    fd = os.open(str(lock_path), os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)
