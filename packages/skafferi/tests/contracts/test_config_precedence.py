# SPDX-License-Identifier: Apache-2.0

"""Contract test: single-truth config precedence doc and runtime resolution (Spec 01 §3.6)."""

import os
from pathlib import Path

from skafferi.config import (
    PRECEDENCE,
    SecretStore,
    format_precedence_doc,
    init_home,
    load_config,
    resolve_home,
)
from skafferi.config.write import write_secret_file, write_starter_config


def test_load_config_docstring_generated_from_precedence() -> None:
    doc = load_config.__doc__
    assert doc is not None
    expected = format_precedence_doc()
    assert expected in doc
    assert len(PRECEDENCE) == 4
    for rule in PRECEDENCE:
        assert rule.setting_class in expected
        for source in rule.sources:
            assert source in expected


def test_home_resolution_precedence(tmp_path: Path) -> None:
    cli_dir = tmp_path / "cli-home"
    env_dir = tmp_path / "env-home"
    xdg_dir = tmp_path / "xdg-state"
    user_home = tmp_path / "user-home"

    # 1. --home wins over everything
    resolved = resolve_home(
        cli_home=cli_dir,
        env={
            "SKAFFERI_HOME": str(env_dir),
            "XDG_STATE_HOME": str(xdg_dir),
            "HOME": str(user_home),
        },
    )
    assert resolved.root == cli_dir.resolve()

    # 2. SKAFFERI_HOME wins over XDG_STATE_HOME and HOME
    resolved = resolve_home(
        env={
            "SKAFFERI_HOME": str(env_dir),
            "XDG_STATE_HOME": str(xdg_dir),
            "HOME": str(user_home),
        },
    )
    assert resolved.root == env_dir.resolve()

    # 3. XDG_STATE_HOME/skafferi wins over HOME/.local/state/skafferi
    resolved = resolve_home(
        env={
            "XDG_STATE_HOME": str(xdg_dir),
            "HOME": str(user_home),
        },
    )
    assert resolved.root == (xdg_dir / "skafferi").resolve()

    # 4. Built-in default: ~/.local/state/skafferi
    resolved = resolve_home(env={"HOME": str(user_home)})
    assert resolved.root == (user_home / ".local" / "state" / "skafferi").resolve()


def test_logging_knob_precedence(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    home.config_toml.write_text(
        'schema = 1\n[limits]\nenabled = true\n[logging]\nlevel = "warning"\nformat = "text"\n',
        encoding="utf-8",
    )
    os.chmod(home.config_toml, 0o600)

    # CLI > env > config.toml > default
    cfg, prov = load_config(
        home,
        cli_log_level="debug",
        cli_log_format="json",
        env={"SKAFFERI_LOG_LEVEL": "error", "SKAFFERI_LOG_FORMAT": "text"},
    )
    assert cfg.logging.level == "debug"
    assert cfg.logging.format == "json"
    assert prov["logging.level"] == "cli"
    assert prov["logging.format"] == "cli"

    # env > config.toml
    cfg, prov = load_config(
        home,
        env={"SKAFFERI_LOG_LEVEL": "error", "SKAFFERI_LOG_FORMAT": "json"},
    )
    assert cfg.logging.level == "error"
    assert cfg.logging.format == "json"
    assert prov["logging.level"] == "env"
    assert prov["logging.format"] == "env"

    # config.toml > default
    cfg, prov = load_config(home, env={})
    assert cfg.logging.level == "warning"
    assert cfg.logging.format == "text"
    assert prov["logging.level"] == "config.toml"
    assert prov["logging.format"] == "config.toml"

    # built-in default when omitted from config.toml
    home.config_toml.write_text("schema = 1\n[limits]\nenabled = true\n", encoding="utf-8")
    cfg, prov = load_config(home, env={})
    assert cfg.logging.level == "info"
    assert cfg.logging.format == "json"
    assert prov["logging.level"] == "default"
    assert prov["logging.format"] == "default"


def test_limits_precedence_ignores_env_and_fails_closed(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    home.config_toml.write_text("schema = 1\n", encoding="utf-8")
    os.chmod(home.config_toml, 0o600)

    # Absent [limits] fails closed even if someone passes SKAFFERI_LIMITS_* env vars.
    cfg, prov = load_config(
        home,
        env={"SKAFFERI_LIMITS_ENABLED": "true", "SKAFFERI_MAX_CART_AMOUNT": "99999.00"},
    )
    assert cfg.limits.enabled is False
    assert cfg.limits.halted_reason == "config.limits_invalid"
    assert cfg.limits.max_cart_amount is None
    assert prov["limits"] == "fail_closed_default"

    # Present [limits] in config.toml wins over fail-closed default.
    write_starter_config(home)
    cfg, prov = load_config(home, env={})
    assert cfg.limits.enabled is True
    assert cfg.limits.max_cart_amount is None
    assert prov["limits"] == "config.toml"


def test_secret_resolution_precedence(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)

    home_secret = write_secret_file(home, "ha_token", "from-home-secrets")

    cred_dir = tmp_path / "creds"
    cred_dir.mkdir(mode=0o700)
    cred_file = cred_dir / "ha_token"
    cred_file.write_text("from-credentials-dir\n", encoding="utf-8")
    os.chmod(cred_file, 0o600)

    env_file = tmp_path / "env-ha-token"
    env_file.write_text("from-env-file\n", encoding="utf-8")
    os.chmod(env_file, 0o600)

    # 1. SKAFFERI_SECRET_<NAME>_FILE highest
    store = SecretStore(
        home,
        env={
            "SKAFFERI_SECRET_HA_TOKEN_FILE": str(env_file),
            "CREDENTIALS_DIRECTORY": str(cred_dir),
        },
    )
    sec = store.get("ha_token")
    assert sec is not None
    assert sec.reveal() == "from-env-file"
    assert store.resolve_source("ha_token") == ("env_file", env_file)

    # 2. CREDENTIALS_DIRECTORY second
    store = SecretStore(home, env={"CREDENTIALS_DIRECTORY": str(cred_dir)})
    sec = store.get("ha_token")
    assert sec is not None
    assert sec.reveal() == "from-credentials-dir"
    assert store.resolve_source("ha_token") == ("credentials_directory", cred_file)

    # 3. $SKAFFERI_HOME/secrets/<name> third
    store = SecretStore(home, env={})
    sec = store.get("ha_token")
    assert sec is not None
    assert sec.reveal() == "from-home-secrets"
    assert store.resolve_source("ha_token") == ("home_secrets", home_secret)

    # 4. Absent returns None
    assert store.get("kassal_api_key") is None
