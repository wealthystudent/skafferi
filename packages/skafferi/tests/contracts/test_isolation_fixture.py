# SPDX-License-Identifier: Apache-2.0

"""Contract tests for root F15 test isolation fixture."""

import os
import socket
from pathlib import Path

import pytest

from skafferi.clock import SystemClock


def test_env_scrubbed_and_paths_isolated(isolate_environment: Path) -> None:
    assert os.environ["SKAFFERI_HOME"] == str(isolate_environment)
    assert isolate_environment.exists()
    assert (isolate_environment.stat().st_mode & 0o077) == 0
    home = Path(os.environ["HOME"])
    assert home.exists()
    assert home != isolate_environment
    assert not any(k.startswith("SKAFFERI_") and k != "SKAFFERI_HOME" for k in os.environ)
    for key in (
        "CREDENTIALS_DIRECTORY",
        "XDG_STATE_HOME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        assert key not in os.environ


def test_system_clock_blocked_by_default() -> None:
    with pytest.raises(RuntimeError, match="SystemClock is disabled"):
        SystemClock()


@pytest.mark.allow_system_clock
def test_system_clock_opt_in_marker() -> None:
    clk = SystemClock()
    now = clk.now()
    assert now.tzinfo is not None
    assert clk.monotonic() >= 0.0


def test_network_sockets_disabled() -> None:
    with pytest.raises(Exception, match=r"(?i)network|socket"):
        socket.create_connection(("127.0.0.1", 80), timeout=0.1)
