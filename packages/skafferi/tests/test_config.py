# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.config (precedence, home, model, secrets, household.toml, write)."""

import os
import stat
import sys
from decimal import Decimal
from pathlib import Path

import pytest

import skafferi.config as config_pkg
from skafferi.config import (
    ConfigError,
    DecommissionMarker,
    LimitsConfig,
    LiveLimitsReader,
    Secret,
    SecretError,
    SecretStore,
    check_home_permissions,
    init_home,
    is_file_decommissioned,
    load_config,
    load_household_toml,
    read_decommission_file,
    reject_disallowed_env_vars,
    resolve_home,
)
from skafferi.config.write import (
    ConfigReadOnlyError,
    apply_suggested_limits,
    clear_decommission_file,
    update_limits,
    write_decommission_file,
    write_secret_file,
    write_starter_config,
)
from skafferi.identity.money import Money


def test_config_init_does_not_expose_write_or_tomlkit() -> None:
    assert not hasattr(config_pkg, "write_starter_config")
    assert not hasattr(config_pkg, "update_limits")
    assert "skafferi.config.write" in sys.modules  # imported directly by this test module
    assert "write" not in config_pkg.__all__


def test_full_config_toml_parses_all_sections(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    home.config_toml.write_text(
        """\
schema = 1

[household]
id = "family_1"
timezone = "Europe/Oslo"
locale = "en"
currency = "NOK"

[limits]
enabled = true
halted_reason = ""
max_cart_amount = "2500.50"
max_line_quantity = 12
max_mcp_calls_per_minute = 40
max_mcp_mutations_per_minute = 10

[provider]
store = "oda"

[provider.oda]
email_secret = "oda_email"
password_secret = "oda_password"

[enrichers.kassal]
enabled = true
api_key_secret = "kassal_api_key"

[transport]
contact = "ops@example.invalid"

[transport.budgets."provider:oda"]
per_minute = 30
per_hour = 300
per_day = 1500

[polling]
active_hours = "07:00-22:00"
cart_minutes = 15
orders_minutes = 90
catalogue_hours = 24
calendar_minutes = 30

[calendar]
source = "ics"
slug = "family"
window_days = 21

[calendar.ics]
url_secret = "calendar_ics_url"
allowed_hosts = ["calendar.example.invalid"]

[calendar.caldav]
url = "https://dav.example.invalid/cal/"
username = "skafferi"
password_secret = "caldav_password"

[calendar.ha]
base_url = "https://ha.example.invalid"
entity_id = "calendar.family"
token_secret = "ha_token"

[notify]
backend = "webhook"
link_mode = "client_url_template"
card_links = false
provider_links = true
client_url_template = "t3-thread://v2/{environment_id}/{thread_id}"
environment_id = "env1"
allowed_link_schemes = ["https", "t3-thread"]
hold_minutes = 30
late_hours = 6
quiet_hours = "23:00-06:30"
max_per_day = 4

[notify.ha]
base_url = "https://ha.example.invalid"
service = "mobile_app_phone"
dinner_service = "mobile_app_tablet"
token_secret = "ha_token"

[notify.webhook]
url_secret = "notify_webhook_url"
allowed_hosts = ["hooks.example.invalid"]
format = "ntfy"

[mcp]
bind = "127.0.0.1:8767"
allowed_hosts = ["127.0.0.1:8767"]
allowed_origins = ["https://app.example.invalid"]
profile = "chat"
token_ttl_days = 30

[logging]
level = "debug"
format = "text"

[consumption]
model = "m3_cal"
""",
        encoding="utf-8",
    )
    os.chmod(home.config_toml, 0o600)

    cfg, prov = load_config(home, env={})
    assert cfg.household.id == "family_1"
    assert cfg.household.locale == "en"
    assert cfg.limits.max_cart_amount == Money(250050, "NOK")
    assert cfg.limits.max_line_quantity == 12
    assert cfg.provider.store == "oda"
    assert cfg.enrichers.kassal.enabled is True
    assert cfg.transport.budgets["provider:oda"].per_day == 1500
    assert cfg.polling.cart_minutes == 15
    assert cfg.calendar.source == "ics"
    assert cfg.calendar.ics is not None
    assert cfg.calendar.ics.allowed_hosts == ("calendar.example.invalid",)
    assert cfg.calendar.caldav is not None
    assert cfg.calendar.ha is not None
    assert cfg.notify.backend == "webhook"
    assert cfg.notify.webhook is not None
    assert cfg.notify.webhook.format == "ntfy"
    assert cfg.notify.ha is not None
    assert cfg.mcp.profile == "chat"
    assert cfg.logging.level == "debug"
    assert cfg.consumption.model == "m3_cal"
    assert prov["consumption"] == "config.toml"


@pytest.mark.parametrize(
    "toml_body",
    [
        "schema = 1\nunknown_top = 1\n[limits]\nenabled = true\n",
        'schema = 1\n[household]\nid = "home"\nextra_key = true\n',
        "schema = 1\n[limits]\nenabled = true\nbogus = 1\n",
        "schema = 1\n[limits]\nenabled = true\nmax_cart_amount = 2500.0\n",
        "schema = 1\n[limits]\nenabled = true\nmax_cart_amount = 2500\n",
        "schema = 1\n[limits]\nenabled = true\nmax_cart_amount = true\n",
        'schema = 1\n[limits]\nenabled = true\nmax_cart_amount = "-10.00"\n',
        "schema = 1\n[notify]\ncard_links = true\n",
        "schema = 2\n[limits]\nenabled = true\n",
    ],
)
def test_config_rejects_unknown_keys_floats_and_invalid_values(
    tmp_path: Path,
    toml_body: str,
) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    home.config_toml.write_text(toml_body, encoding="utf-8")
    os.chmod(home.config_toml, 0o600)

    with pytest.raises(ConfigError) as exc_info:
        load_config(home, env={})
    assert exc_info.value.exit_code == 78


def test_missing_config_raises_exit_78(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    with pytest.raises(ConfigError) as exc_info:
        load_config(home, env={})
    assert exc_info.value.exit_code == 78


@pytest.mark.parametrize(
    ("env_var", "expected_hint"),
    [
        ("SKAFFERI_ODA_PASSWORD", "SKAFFERI_SECRET_ODA_PASSWORD_FILE"),
        ("SKAFFERI_ODA_EMAIL", "SKAFFERI_SECRET_ODA_EMAIL_FILE"),
        ("SKAFFERI_KASSAL_API_KEY", "SKAFFERI_SECRET_KASSAL_API_KEY_FILE"),
        ("SKAFFERI_HA_TOKEN", "SKAFFERI_SECRET_HA_TOKEN_FILE"),
        ("SKAFFERI_CALDAV_PASSWORD", "SKAFFERI_SECRET_CALDAV_PASSWORD_FILE"),
        ("SKAFFERI_CALENDAR_ICS_URL", "SKAFFERI_SECRET_CALENDAR_ICS_URL_FILE"),
        ("SKAFFERI_NOTIFY_WEBHOOK_URL", "SKAFFERI_SECRET_NOTIFY_WEBHOOK_URL_FILE"),
        ("SKAFFERI_MCP_REMOTE_TOKEN", "SKAFFERI_SECRET_MCP_REMOTE_TOKEN_FILE"),
        ("SKAFFERI_CARD_LINK_KEY", "SKAFFERI_SECRET_CARD_LINK_KEY_FILE"),
        ("SKAFFERI_SECRET_ODA_PASSWORD", "SKAFFERI_SECRET_ODA_PASSWORD_FILE"),
    ],
)
def test_reject_disallowed_plain_secret_env_vars(env_var: str, expected_hint: str) -> None:
    with pytest.raises(ConfigError) as exc_info:
        reject_disallowed_env_vars({env_var: "plaintext"})
    assert expected_hint in str(exc_info.value)
    assert exc_info.value.exit_code == 78


def test_live_limits_reader_caches_and_fails_closed(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    write_starter_config(home)

    reader = LiveLimitsReader(home.config_toml)
    first = reader.read()
    assert first.enabled is True
    assert first.max_cart_amount is None
    assert reader.read_count == 1

    # Unchanged stat -> cache hit
    second = reader.read()
    assert second == first
    assert reader.read_count == 1

    # Atomic update changes inode -> re-read immediately
    update_limits(home.config_toml, max_cart_amount="1800.00")
    third = reader.read()
    assert third.enabled is True
    assert third.max_cart_amount == Money(180000, "NOK")
    assert reader.read_count == 2

    # Mid-run TOML syntax error -> fails closed
    home.config_toml.write_text("[limits\nbroken = =", encoding="utf-8")
    broken = reader.read()
    assert broken == LimitsConfig.fail_closed("config.limits_invalid")
    assert broken.enabled is False
    assert broken.max_cart_amount is None

    # Mid-run float max_cart_amount -> fails closed
    home.config_toml.write_text(
        "[limits]\nenabled = true\nmax_cart_amount = 1500.0\n", encoding="utf-8"
    )
    bad_money = reader.read()
    assert bad_money.enabled is False

    # Missing file -> fails closed
    home.config_toml.unlink()
    missing = reader.read()
    assert missing.enabled is False


def test_secret_masking_validation_and_scoped_accessor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sec = Secret("super-sensitive-value")
    assert repr(sec) == "Secret('***')"
    assert str(sec) == "Secret('***')"
    assert sec.reveal() == "super-sensitive-value"
    assert sec == Secret("super-sensitive-value")
    assert sec != Secret("other")

    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    write_secret_file(home, "oda_password", "my-secret\r\n")
    write_secret_file(home, "ha_token", "ha-tok")

    store = SecretStore(home, env={})
    loaded = store.get("oda_password")
    assert loaded is not None
    assert loaded.reveal() == "my-secret"

    # Invalid name rejected
    with pytest.raises(SecretError):
        store.get("UPPER_CASE")

    # Symlink rejected
    real_target = tmp_path / "real-secret"
    real_target.write_text("nope", encoding="utf-8")
    os.chmod(real_target, 0o600)
    link_path = home.secrets_dir / "kassal_api_key"
    link_path.symlink_to(real_target)
    with pytest.raises(SecretError, match="symlink"):
        store.get("kassal_api_key")
    link_path.unlink()

    # Overly permissive mode rejected
    bad_mode = home.secrets_dir / "caldav_password"
    bad_mode.write_text("loose", encoding="utf-8")
    os.chmod(bad_mode, 0o644)
    with pytest.raises(SecretError, match="chmod 0600"):
        store.get("caldav_password")
    bad_mode.unlink()

    # Wrong owner rejected
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 12345)
    with pytest.raises(SecretError, match="owned by uid"):
        store.get("oda_password")
    monkeypatch.undo()

    # ScopedSecretAccessor enforces allowlist
    scoped = store.scoped({"oda_password", "kassal_api_key"})
    assert scoped.get("oda_password") == "my-secret"
    assert scoped.get("kassal_api_key") is None
    with pytest.raises(KeyError):
        scoped.get("ha_token")


def test_home_permissions_check(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    write_starter_config(home)
    write_secret_file(home, "oda_email", "user@example.invalid")
    assert check_home_permissions(home) == []

    # 0640 is allowed for config.toml
    os.chmod(home.config_toml, 0o640)
    assert check_home_permissions(home) == []

    # 0644 on config.toml is flagged with chmod instruction
    os.chmod(home.config_toml, 0o644)
    violations = check_home_permissions(home)
    assert len(violations) == 1
    assert str(home.config_toml) in violations[0]
    assert "chmod" in violations[0]
    os.chmod(home.config_toml, 0o600)

    # Loose permissions on secrets/ and a secret file are flagged
    os.chmod(home.secrets_dir, 0o740)
    os.chmod(home.secrets_dir / "oda_email", 0o640)
    violations = check_home_permissions(home)
    assert len(violations) == 2
    assert all("chmod" in v for v in violations)


def test_write_limits_preserves_comments_and_detects_readonly(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    write_starter_config(home)
    original = home.config_toml.read_text(encoding="utf-8")
    assert "# max_cart_amount" in original

    # Add custom comment and update limits -> comment survives
    home.config_toml.write_text("# operator note\n" + original, encoding="utf-8")
    os.chmod(home.config_toml, 0o600)

    update_limits(
        home.config_toml, enabled=False, halted_reason="vacation", max_cart_amount="2100.00"
    )
    after = home.config_toml.read_text(encoding="utf-8")
    assert "# operator note" in after
    assert "# max_cart_amount" in after
    cfg, _ = load_config(home, env={})
    assert cfg.limits.enabled is False
    assert cfg.limits.halted_reason == "vacation"
    assert cfg.limits.max_cart_amount == Money(210000, "NOK")

    # Apply suggested limits without max_cart_amount clears ceiling (fail-closed)
    suggested = tmp_path / "limits.suggested.toml"
    suggested.write_text(
        '[limits]\nenabled = true\nhalted_reason = ""\n',
        encoding="utf-8",
    )
    apply_suggested_limits(home.config_toml, suggested)
    cfg, _ = load_config(home, env={})
    assert cfg.limits.enabled is True
    assert cfg.limits.max_cart_amount is None

    # Read-only config.toml raises ConfigReadOnlyError
    os.chmod(home.config_toml, 0o400)
    with pytest.raises(ConfigReadOnlyError):
        update_limits(home.config_toml, enabled=False)
    os.chmod(home.config_toml, 0o600)

    # Read-only parent directory also raises ConfigReadOnlyError
    os.chmod(home.root, 0o500)
    try:
        with pytest.raises(ConfigReadOnlyError):
            update_limits(home.config_toml, enabled=False)
    finally:
        os.chmod(home.root, 0o700)


def test_decommission_file_roundtrip(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    assert not is_file_decommissioned(home)
    assert read_decommission_file(home) is None

    marker = DecommissionMarker(
        decommissioned_at="2026-12-18T20:00:00Z",
        instance_id="0123456789abcdef0123456789abcdef",
        moved_to_hint="new-host",
    )
    path = write_decommission_file(home, marker)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert is_file_decommissioned(home)
    assert read_decommission_file(home) == marker

    clear_decommission_file(home)
    assert not is_file_decommissioned(home)
    assert read_decommission_file(home) is None


def test_household_toml_parsing_and_validation(tmp_path: Path) -> None:
    path = tmp_path / "household.toml"
    path.write_text(
        """\
schema = 1

[settings]
dinners_per_week = 5
budget_target = "2200.00"

[members.adult_1]
role = "adult"
diet = ["omnivore"]

[[allergies]]
id = "shellfish_adult_1"
member_id = "adult_1"
kind = "exclude"
severity = "hard"
match_on = "eu14"
pattern = "crustaceans"

[[recurring_meals]]
id = "friday_tacos"
weekday = 4
title = "Tacos"
""",
        encoding="utf-8",
    )
    parsed = load_household_toml(path)
    assert parsed.schema == 1
    assert parsed.settings.dinners_per_week == 5
    assert parsed.settings.budget_target == Decimal("2200.00")
    assert len(parsed.members) == 1
    assert parsed.members[0].member_id == "adult_1"
    assert len(parsed.allergies) == 1
    assert parsed.allergies[0].pattern == "crustaceans"
    assert len(parsed.recurring_meals) == 1
    assert parsed.recurring_meals[0].weekday == 4

    # Float budget_target rejected
    path.write_text("schema = 1\n[settings]\nbudget_target = 2200.0\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="decimal string"):
        load_household_toml(path)

    # Unknown key rejected
    path.write_text("schema = 1\n[settings]\nunknown_setting = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Unknown key"):
        load_household_toml(path)

    # Invalid EU-14 allergen code rejected
    path.write_text(
        'schema = 1\n[[allergies]]\nid = "a1"\nkind = "exclude"\nseverity = "hard"\n'
        'match_on = "eu14"\npattern = "not_an_eu14"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="EU-14"):
        load_household_toml(path)


def test_config_review_regressions(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    write_starter_config(home)

    # Non-decimal string overflowing Decimal fails closed in LiveLimitsReader.
    reader = LiveLimitsReader(home.config_toml)
    home.config_toml.write_text(
        '[limits]\nenabled = true\nmax_cart_amount = "not-a-number"\n',
        encoding="utf-8",
    )
    res = reader.read()
    assert res.enabled is False
    assert res.max_cart_amount is None

    # Invalid UTF-8 fails closed in LiveLimitsReader.
    home.config_toml.write_bytes(b"\xff\xfe[limits]")
    res_utf8 = reader.read()
    assert res_utf8.enabled is False

    # FIFO secret file is rejected without blocking via O_NONBLOCK.
    fifo_path = home.secrets_dir / "fifo_secret"
    os.mkfifo(fifo_path, 0o600)
    store = SecretStore(home, env={})
    with pytest.raises(SecretError, match="regular file"):
        store.get("fifo_secret")


def test_systemd_root_owned_credential_stat_validation(tmp_path: Path) -> None:
    """CREDENTIALS_DIRECTORY allows root-owned 0400/0440 files while rejecting world/group-write."""
    import stat as stat_mod
    from types import SimpleNamespace
    from typing import cast

    from skafferi.config.secrets import _validate_stat

    fake_path = tmp_path / "oda_password"
    root_0440 = cast(
        os.stat_result,
        SimpleNamespace(st_mode=stat_mod.S_IFREG | 0o440, st_uid=0),
    )
    # Allowed only when allow_root_readonly=True (systemd LoadCredential).
    _validate_stat(root_0440, path=fake_path, name="oda_password", allow_root_readonly=True)
    if os.geteuid() != 0:
        with pytest.raises(SecretError, match="owned by uid 0"):
            _validate_stat(
                root_0440,
                path=fake_path,
                name="oda_password",
                allow_root_readonly=False,
            )

    root_world_read = cast(
        os.stat_result,
        SimpleNamespace(st_mode=stat_mod.S_IFREG | 0o444, st_uid=0),
    )
    if os.geteuid() != 0:
        with pytest.raises(SecretError, match="unsafe mode"):
            _validate_stat(
                root_world_read,
                path=fake_path,
                name="oda_password",
                allow_root_readonly=True,
            )


def test_calendar_and_notify_config_validation_and_config_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """load_config and config check reject malformed HA/webhook/ICS config and hint mobile_app."""
    import json
    from datetime import UTC, datetime

    from skafferi.app import main
    from skafferi.cli.runners import EXIT_CONFIG, EXIT_OK
    from skafferi.clock import FixedClock
    from skafferi.config.write import write_secret_file

    clock = FixedClock(datetime(2026, 12, 21, 12, 0, tzinfo=UTC))

    home = resolve_home(cli_home=tmp_path / "val_home")
    init_home(home)

    # Malformed HA base_url fails at load_config time.
    home.config_toml.write_text(
        '[provider]\nstore = "fixture"\n'
        '[calendar]\nsource = "ha"\n'
        '[calendar.ha]\nbase_url = "not a url"\nentity_id = "calendar.familie"\n',
        encoding="utf-8",
    )
    os.chmod(home.config_toml, 0o600)
    with pytest.raises(ConfigError, match=r"calendar\.ha\.base_url"):
        load_config(home)

    # Invalid calendar.ha.entity_id fails at load_config time.
    home.config_toml.write_text(
        '[provider]\nstore = "fixture"\n'
        '[calendar]\nsource = "ha"\n'
        '[calendar.ha]\nbase_url = "https://ha-proxy.example.invalid"\nentity_id = "familie"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=r"calendar\.ha\.entity_id"):
        load_config(home)

    # Valid HA config without ha_token fails config check; with secret & bare device name warns.
    home.config_toml.write_text(
        '[provider]\nstore = "fixture"\n'
        '[calendar]\nsource = "ha"\n'
        '[calendar.ha]\nbase_url = "https://ha-proxy.example.invalid"\n'
        'entity_id = "calendar.familie"\ntoken_secret = "ha_token"\n'
        '[notify]\nbackend = "ha"\n'
        '[notify.ha]\nbase_url = "https://ha-proxy.example.invalid:8123"\n'
        'service = "my_iphone"\ntoken_secret = "ha_token"\n',
        encoding="utf-8",
    )
    rc_missing = main(["--home", str(home.root), "--json", "config", "check"], clock=clock)
    out_missing = json.loads(capsys.readouterr().out)
    assert rc_missing == EXIT_CONFIG
    assert "missing_secret: ha_token" in out_missing["issues"]

    write_secret_file(home, "ha_token", "proxy-scoped-secret")
    rc_ok = main(["--home", str(home.root), "--json", "config", "check"], clock=clock)
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == EXIT_OK
    assert any("mobile_app_" in w for w in out_ok["warnings"])
    assert any("8123" in w for w in out_ok["warnings"])

    # Webhook allow_private_ips and supports_replace parse cleanly and validate secret URL.
    home.config_toml.write_text(
        '[provider]\nstore = "fixture"\n'
        '[notify]\nbackend = "webhook"\n'
        '[notify.webhook]\nurl_secret = "notify_webhook_url"\n'
        'allowed_hosts = ["ha.example.invalid"]\nformat = "json"\n'
        "allow_private_ips = true\nsupports_replace = true\n",
        encoding="utf-8",
    )
    write_secret_file(home, "notify_webhook_url", "https://ha.example.invalid/api/webhook/xyz")
    cfg_wh, _ = load_config(home)
    assert cfg_wh.notify.webhook is not None
    assert cfg_wh.notify.webhook.allow_private_ips is True
    assert cfg_wh.notify.webhook.supports_replace is True
    rc_wh = main(["--home", str(home.root), "--json", "config", "check"], clock=clock)
    assert rc_wh == EXIT_OK
    capsys.readouterr()

    # Insecure non-loopback http webhook URL fails config check without leaking the secret URL.
    write_secret_file(home, "notify_webhook_url", "http://ha.example.invalid/api/webhook/topsecret")
    rc_bad_wh = main(["--home", str(home.root), "--json", "config", "check"], clock=clock)
    raw_out = capsys.readouterr().out
    assert rc_bad_wh == EXIT_CONFIG
    assert "topsecret" not in raw_out
    assert "insecure_secret_url" in raw_out

    # Malformed bracketed secret URL fails cleanly without leaking bracket contents.
    write_secret_file(home, "notify_webhook_url", "https://[leak-secret-token]/hook")
    rc_br = main(["--home", str(home.root), "--json", "config", "check"], clock=clock)
    raw_br = capsys.readouterr().out
    assert rc_br == EXIT_CONFIG
    assert "leak-secret-token" not in raw_br
    assert "invalid_secret_url" in raw_br

    # Loopback HTTP and private IP literal without allow_private_ips fail config check.
    write_secret_file(home, "notify_webhook_url", "http://127.0.0.1:8123/api/webhook/x")
    rc_loop = main(["--home", str(home.root), "--json", "config", "check"], clock=clock)
    assert rc_loop == EXIT_CONFIG
    capsys.readouterr()

    home.config_toml.write_text(
        '[provider]\nstore = "fixture"\n'
        '[notify]\nbackend = "webhook"\n'
        '[notify.webhook]\nurl_secret = "notify_webhook_url"\n'
        'format = "ntfy"\nallow_private_ips = false\nsupports_replace = false\n',
        encoding="utf-8",
    )
    cfg_ntfy, _ = load_config(home)
    assert cfg_ntfy.notify.webhook is not None
    assert cfg_ntfy.notify.webhook.supports_replace is False
    # Fake address in the CGNAT range 100.64.0.0/10: non-public, so config check must refuse it.
    write_secret_file(home, "notify_webhook_url", "https://100.64.0.1/topic")
    rc_priv = main(["--home", str(home.root), "--json", "config", "check"], clock=clock)
    raw_priv = capsys.readouterr().out
    assert rc_priv == EXIT_CONFIG
    assert "private_ip_disallowed" in raw_priv
