# SPDX-License-Identifier: Apache-2.0

"""Single-truth configuration and secret precedence rules (Spec 01 §3.6)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final


class ConfigError(ValueError):
    """Raised on invalid or unsafe configuration (startup exit code 78 / EX_CONFIG)."""

    exit_code: int = 78


@dataclass(frozen=True, slots=True)
class PrecedenceRule:
    setting_class: str
    sources: tuple[str, ...]


PRECEDENCE: Final[tuple[PrecedenceRule, ...]] = (
    PrecedenceRule(
        setting_class="Deployment knobs: home, log level, log format",
        sources=(
            "CLI flag (--home, --log-level, --log-format)",
            "SKAFFERI_HOME, SKAFFERI_LOG_LEVEL, SKAFFERI_LOG_FORMAT",
            "config.toml",
            "built-in default",
        ),
    ),
    PrecedenceRule(
        setting_class="All other settings",
        sources=(
            "CLI flag where a command defines one",
            "config.toml",
            "built-in default",
        ),
    ),
    PrecedenceRule(
        setting_class="[limits]",
        sources=(
            "config.toml",
            "fail-closed default",
        ),
    ),
    PrecedenceRule(
        setting_class="Secrets",
        sources=(
            "SKAFFERI_SECRET_<NAME>_FILE (path to a 0600 file)",
            "$CREDENTIALS_DIRECTORY/<name> (systemd LoadCredential)",
            "$SKAFFERI_HOME/secrets/<name>",
            "absent: feature disabled",
        ),
    ),
)

DEPLOYMENT_ENV_VARS: Final[frozenset[str]] = frozenset(
    {
        "SKAFFERI_HOME",
        "SKAFFERI_LOG_LEVEL",
        "SKAFFERI_LOG_FORMAT",
    }
)

KNOWN_SECRET_NAMES: Final[frozenset[str]] = frozenset(
    {
        "oda_email",
        "oda_password",
        "kassal_api_key",
        "ha_token",
        "caldav_password",
        "calendar_ics_url",
        "notify_webhook_url",
        "mcp_remote_token",
        "card_link_key",
    }
)

DISALLOWED_SECRET_ENV_VARS: Final[dict[str, str]] = {
    f"SKAFFERI_{name.upper()}": f"SKAFFERI_SECRET_{name.upper()}_FILE"
    for name in sorted(KNOWN_SECRET_NAMES)
}

_PLAIN_SECRET_MARKERS: Final[tuple[str, ...]] = (
    "_PASSWORD",
    "_TOKEN",
    "_API_KEY",
    "_SECRET",
    "_WEBHOOK_URL",
    "_ICS_URL",
    "_LINK_KEY",
)


def format_precedence_doc() -> str:
    """Render human-readable precedence documentation directly from PRECEDENCE."""
    lines: list[str] = ["Precedence (highest to lowest):"]
    for rule in PRECEDENCE:
        ordered = " > ".join(f"{idx}. {src}" for idx, src in enumerate(rule.sources, start=1))
        lines.append(f"- {rule.setting_class}: {ordered}")
    return "\n".join(lines)


def reject_disallowed_env_vars(env: Mapping[str, str]) -> None:
    """Reject plain-value secret environment variables and direct operators to *_FILE."""
    violations: list[str] = []
    for key in sorted(env):
        if key in DISALLOWED_SECRET_ENV_VARS:
            expected = DISALLOWED_SECRET_ENV_VARS[key]
            violations.append(
                f"{key} is disallowed (plain secret env var); "
                f"use {expected} pointing to a 0600 file"
            )
            continue
        if key.startswith("SKAFFERI_SECRET_") and not key.endswith("_FILE"):
            violations.append(
                f"{key} is disallowed (plain secret env var); "
                f"use {key}_FILE pointing to a 0600 file"
            )
            continue
        if (
            key.startswith("SKAFFERI_")
            and not key.endswith("_FILE")
            and key not in DEPLOYMENT_ENV_VARS
            and any(marker in key for marker in _PLAIN_SECRET_MARKERS)
        ):
            name_part = key.removeprefix("SKAFFERI_")
            violations.append(
                f"{key} is disallowed (plain secret env var); "
                f"use SKAFFERI_SECRET_{name_part}_FILE pointing to a 0600 file"
            )
    if violations:
        raise ConfigError("; ".join(violations))
