# SPDX-License-Identifier: Apache-2.0

"""Typed TTY confirmation, allergen label notice, serve bind warning, and User-Agent."""

import io
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from starlette.types import ASGIApp

from skafferi.app import main
from skafferi.cli import EXIT_ERROR, EXIT_OK, build_parser
from skafferi.cli import runners as cli_runners
from skafferi.cli.commands_domain import ALLERGEN_LABEL_NOTICE
from skafferi.cli.runners import YES_HELP, require_tty_or_yes
from skafferi.clock import FixedClock
from skafferi.config import load_config
from skafferi.config.home import Home
from skafferi.config.model import AppConfig
from skafferi.runtime import server as runtime_server
from skafferi.runtime.server import non_loopback_bind_warning, serve_runtime
from skafferi.transport import build_user_agent


class _FakeTty:
    def __init__(self, answer: str) -> None:
        self._answer = answer
        self.written = ""
        self.closed = False

    def write(self, text: str) -> None:
        self.written += text

    def readline(self) -> str:
        return self._answer

    def close(self) -> None:
        self.closed = True


class _TtyStdin(io.StringIO):
    def isatty(self) -> bool:
        return True


def _install_tty(monkeypatch: pytest.MonkeyPatch, answer: str) -> _FakeTty:
    fake = _FakeTty(answer)
    monkeypatch.setattr("sys.stdin", _TtyStdin(""))
    monkeypatch.setattr(cli_runners, "_open_tty", lambda: fake)
    return fake


def _no_tty_allowed() -> cli_runners._TtyLike:
    raise AssertionError("/dev/tty must not be opened")


def test_require_confirmation_yes_skips_human_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr(cli_runners, "_open_tty", _no_tty_allowed)
    require_tty_or_yes(yes=True, action="skafferi amend", target="ord-1", summary="x")


def test_require_confirmation_refuses_without_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr(cli_runners, "_open_tty", _no_tty_allowed)
    with pytest.raises(PermissionError, match="interactive local TTY"):
        require_tty_or_yes(yes=False, action="skafferi amend", target="ord-1", summary="x")


def test_require_confirmation_needs_exact_typed_target(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = _install_tty(monkeypatch, "  ord-1 \n")
    require_tty_or_yes(
        yes=False, action="skafferi amend", target="ord-1", summary="remove 7x1 from ord-1"
    )
    assert "skafferi amend: remove 7x1 from ord-1" in ok.written
    assert "Type 'ord-1' to confirm" in ok.written
    assert ok.closed

    # A bare "y"/Enter is not a confirmation: an agent in a pty must type the target itself.
    for answer in ("y\n", "\n", "ord-2\n"):
        bad = _install_tty(monkeypatch, answer)
        with pytest.raises(PermissionError, match="did not match"):
            require_tty_or_yes(yes=False, action="skafferi amend", target="ord-1", summary="x")
        assert bad.closed

    eof = _install_tty(monkeypatch, "")
    with pytest.raises(PermissionError, match="no confirmation"):
        require_tty_or_yes(yes=False, action="skafferi amend", target="ord-1", summary="x")
    assert eof.closed


def test_require_confirmation_refuses_when_dev_tty_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.stdin", _TtyStdin(""))

    def _fail() -> cli_runners._TtyLike:
        raise OSError("no controlling terminal")

    monkeypatch.setattr(cli_runners, "_open_tty", _fail)
    with pytest.raises(PermissionError, match="/dev/tty"):
        require_tty_or_yes(yes=False, action="skafferi amend", target="ord-1", summary="x")


def _run_json(
    argv: list[str], *, clock: FixedClock, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, object]]:
    code = main(["--json", *argv], clock=clock)
    out = capsys.readouterr().out.strip()
    return code, (json.loads(out) if out else {})


def test_cli_limits_set_requires_typed_new_value(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home_dir = tmp_path / "home"
    code, _ = _run_json(
        ["--home", str(home_dir), "init", "--store", "fixture"], clock=clock, capsys=capsys
    )
    assert code == EXIT_OK
    argv = ["--home", str(home_dir), "limits", "set", "max_cart_amount", "2500.00"]

    wrong = _install_tty(monkeypatch, "2500\n")
    code_bad, out_bad = _run_json(argv, clock=clock, capsys=capsys)
    assert code_bad == EXIT_ERROR
    assert out_bad["error"] == "cli.permission_denied"
    assert "set limits.max_cart_amount = 2500.00" in wrong.written
    cfg, _ = load_config(Home.from_root(home_dir))
    assert cfg.limits.max_cart_amount is None or cfg.limits.max_cart_amount.amount_minor != 250000

    _install_tty(monkeypatch, "2500.00\n")
    code_ok, _ = _run_json(argv, clock=clock, capsys=capsys)
    assert code_ok == EXIT_OK
    cfg, _ = load_config(Home.from_root(home_dir))
    assert cfg.limits.max_cart_amount is not None
    assert cfg.limits.max_cart_amount.amount_minor == 250000

    kill = _install_tty(monkeypatch, "kill\n")
    code_kill, _ = _run_json(
        ["--home", str(home_dir), "kill", "--reason", "away"], clock=clock, capsys=capsys
    )
    assert code_kill == EXIT_ERROR
    assert "Type 'disable' to confirm" in kill.written


def test_cli_safety_trust_confirms_sku_and_shows_label_notice(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home_dir = tmp_path / "home"
    code, _ = _run_json(
        ["--home", str(home_dir), "init", "--store", "fixture"], clock=clock, capsys=capsys
    )
    assert code == EXIT_OK

    tty = _install_tty(monkeypatch, "4242\n")
    code_bad, out_bad = _run_json(
        ["--home", str(home_dir), "safety", "trust", "4241", "--eu14", "peanuts"],
        clock=clock,
        capsys=capsys,
    )
    assert code_bad == EXIT_ERROR
    assert out_bad["error"] == "cli.permission_denied"
    assert "trust SKU 4241 as free for peanuts" in tty.written
    assert ALLERGEN_LABEL_NOTICE in tty.written
    assert "Type '4241' to confirm" in tty.written

    assert len(ALLERGEN_LABEL_NOTICE.splitlines()) == 1
    assert "package label" in ALLERGEN_LABEL_NOTICE
    assert "third party" in ALLERGEN_LABEL_NOTICE


def test_yes_help_and_cli_description(capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()
    assert parser.description == (
        "Self-hosted grocery planner for one household, driven by an AI assistant over MCP"
    )
    assert "skip" in YES_HELP.casefold()
    assert "human" in YES_HELP.casefold()
    with pytest.raises(SystemExit):
        parser.parse_args(["amend", "--help"])
    amend_help = " ".join(capsys.readouterr().out.split())
    assert YES_HELP in amend_help


@pytest.mark.parametrize(
    ("host", "warns"),
    [
        ("127.0.0.1", False),
        ("127.0.0.53", False),
        ("::1", False),
        ("localhost", False),
        ("0.0.0.0", True),  # noqa: S104
        ("::", True),
        ("192.0.2.10", True),
        ("skafferi.example", True),
    ],
)
def test_non_loopback_bind_warning(host: str, warns: bool) -> None:
    msg = non_loopback_bind_warning(host)
    assert (msg is not None) is warns
    if msg is not None:
        assert "TLS" in msg
        assert host in msg


@pytest.mark.asyncio
@pytest.mark.parametrize(("bind", "warns"), [("0.0.0.0:8767", True), ("127.0.0.1:8767", False)])
async def test_serve_runtime_warns_on_non_loopback_bind(
    bind: str,
    warns: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _Stop(Exception):
        pass

    def _lease(_home: Home) -> object:
        raise _Stop

    monkeypatch.setattr(runtime_server, "ServeLease", _lease)
    monkeypatch.setattr(runtime_server, "configure_logging", lambda **_kw: None)
    cfg = cast(
        AppConfig,
        SimpleNamespace(
            logging=SimpleNamespace(level="INFO", format="text"),
            mcp=SimpleNamespace(bind=bind),
        ),
    )
    caplog.set_level(logging.WARNING, logger=runtime_server.__name__)
    with pytest.raises(_Stop):
        await serve_runtime(
            home=Home.from_root(tmp_path),
            config=cfg,
            asgi_app=cast(ASGIApp, None),
            services=None,
        )
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and "TLS" in r.message]
    assert bool(warned) is warns


def test_user_agent_identifies_as_bot() -> None:
    ua = build_user_agent("1.2.3")
    product = ua.split(" ", 1)[0]
    assert product == "skafferi-bot/1.2.3"
    assert "bot" in product
    assert ua.endswith("(+https://github.com/wealthystudent/skafferi)")
    assert build_user_agent("1.2.3", "ops@example.invalid").startswith(
        "skafferi-bot/1.2.3 (+https://github.com/wealthystudent/skafferi; ops@example.invalid)"
    )
