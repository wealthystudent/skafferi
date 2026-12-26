# SPDX-License-Identifier: Apache-2.0

"""Root pytest isolation fixture (Spec 01 §1.7, F15)."""

import os
from pathlib import Path

import pytest

_SCRUBBED_EXACT = frozenset(
    {
        "CREDENTIALS_DIRECTORY",
        "XDG_STATE_HOME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    }
)


@pytest.fixture(autouse=True)
def isolate_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Path:
    for key in list(os.environ):
        if key.startswith(("SKAFFERI_", "OIDA_")) or key in _SCRUBBED_EXACT:
            monkeypatch.delenv(key, raising=False)

    fake_home = tmp_path / "home"
    fake_home.mkdir(mode=0o700, exist_ok=True)
    skafferi_home = tmp_path / "skafferi-home"
    skafferi_home.mkdir(mode=0o700, exist_ok=True)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("SKAFFERI_HOME", str(skafferi_home))

    from skafferi.transport import client as transport_client

    if hasattr(transport_client, "_DEFAULT_WAF_STATE"):
        transport_client._DEFAULT_WAF_STATE.clear()

    if request.node.get_closest_marker("allow_system_clock") is None:
        from skafferi import clock as skafferi_clock

        if hasattr(skafferi_clock, "SystemClock"):

            def _blocked_system_clock(self: object) -> None:
                raise RuntimeError(
                    "SystemClock is disabled in tests; use FixedClock or mark allow_system_clock"
                )

            monkeypatch.setattr(skafferi_clock.SystemClock, "__init__", _blocked_system_clock)

    return skafferi_home
