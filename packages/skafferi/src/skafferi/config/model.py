# SPDX-License-Identifier: Apache-2.0

"""Typed configuration models for config.toml and household.toml (Spec 01 §3.2-§3.4)."""

import os
import re
import threading
import tomllib
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from skafferi.config.home import Home
from skafferi.config.precedence import (
    ConfigError,
    format_precedence_doc,
    reject_disallowed_env_vars,
)
from skafferi.config.secrets import validate_secret_name
from skafferi.identity.allergens import Eu14Allergen
from skafferi.identity.ids import HouseholdId, StoreKey, validate_household_id, validate_store_key
from skafferi.identity.money import CURRENCY_RE, Money

_DECIMAL_STR_RE: Final = re.compile(r"^\d+(?:\.\d{1,4})?$")
_HHMM_RANGE_RE: Final = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d$")
_SLUG_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_LOGICAL_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HA_SERVICE_RE: Final = re.compile(r"^[a-z0-9_]+$")
_HA_CALENDAR_ENTITY_RE: Final = re.compile(r"^calendar\.[a-z0-9_]+$")
_TEMPLATE_SCHEME_RE: Final = re.compile(r"^([a-z][a-z0-9+.-]*)://", re.IGNORECASE)

_TOP_LEVEL_CONFIG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "household",
        "limits",
        "provider",
        "enrichers",
        "transport",
        "polling",
        "calendar",
        "notify",
        "mcp",
        "logging",
        "consumption",
    }
)
_LIMITS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "enabled",
        "halted_reason",
        "max_cart_amount",
        "max_line_quantity",
        "max_mcp_calls_per_minute",
        "max_mcp_mutations_per_minute",
    }
)
_HOUSEHOLD_TOML_TOP_KEYS: Final[frozenset[str]] = frozenset(
    {"schema", "settings", "members", "allergies", "recurring_meals"}
)

_DEFAULT_HOUSEHOLD_ID: Final[HouseholdId] = HouseholdId("home")
_DEFAULT_STORE_KEY: Final[StoreKey] = StoreKey("oda")
_DEFAULT_ODA_EMAIL_KEY: Final = "oda_email"
_DEFAULT_ODA_PW_KEY: Final = "oda_password"
_DEFAULT_KASSAL_KEY: Final = "kassal_api_key"
_DEFAULT_CALDAV_PW_KEY: Final = "caldav_password"
_DEFAULT_CALENDAR_ICS_KEY: Final = "calendar_ics_url"
_DEFAULT_HA_KEY: Final = "ha_token"
_DEFAULT_WEBHOOK_KEY: Final = "notify_webhook_url"

LogLevel = Literal["debug", "info", "warning", "error"]
LogFormat = Literal["json", "text"]
LocaleChoice = Literal["nb", "en"]
CalendarSourceKind = Literal["ics", "caldav", "ha", "none"]
NotifyBackendKind = Literal["ha", "webhook", "none"]
NotifyLinkMode = Literal["informational", "client_url_template"]
WebhookFormat = Literal["json", "ntfy", "pushover"]
McpProfile = Literal["read", "default", "plan", "retro", "chat", "full"]
ConsumptionModel = Literal["m0", "m3_cal"]
MemberRole = Literal["adult", "child", "guest"]
AllergyKind = Literal["exclude", "limit"]
AllergySeverity = Literal["hard", "soft"]
AllergyMatchOn = Literal["eu14", "name", "dept", "recipe"]

_LOG_LEVELS: Final[frozenset[str]] = frozenset({"debug", "info", "warning", "error"})
_LOG_FORMATS: Final[frozenset[str]] = frozenset({"json", "text"})
_LOCALES: Final[frozenset[str]] = frozenset({"nb", "en"})
_CALENDAR_SOURCES: Final[frozenset[str]] = frozenset({"ics", "caldav", "ha", "none"})
_NOTIFY_BACKENDS: Final[frozenset[str]] = frozenset({"ha", "webhook", "none"})
_NOTIFY_LINK_MODES: Final[frozenset[str]] = frozenset({"informational", "client_url_template"})
_WEBHOOK_FORMATS: Final[frozenset[str]] = frozenset({"json", "ntfy", "pushover"})
_MCP_PROFILES: Final[frozenset[str]] = frozenset(
    {"read", "default", "plan", "retro", "chat", "full"}
)
_CONSUMPTION_MODELS: Final[frozenset[str]] = frozenset({"m0", "m3_cal"})
_MEMBER_ROLES: Final[frozenset[str]] = frozenset({"adult", "child", "guest"})
_ALLERGY_KINDS: Final[frozenset[str]] = frozenset({"exclude", "limit"})
_ALLERGY_SEVERITIES: Final[frozenset[str]] = frozenset({"hard", "soft"})
_ALLERGY_MATCH_ONS: Final[frozenset[str]] = frozenset({"eu14", "name", "dept", "recipe"})
_EU14_VALUES: Final[frozenset[str]] = frozenset(e.value for e in Eu14Allergen)


def _reject_unknown_keys(
    table: Mapping[str, object],
    allowed: frozenset[str],
    *,
    section: str,
) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"Unknown key(s) in {section}: {', '.join(unknown)}")


def _expect_table(value: object, *, section: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{section} must be a TOML table, got {type(value).__name__}")
    return cast(Mapping[str, object], value)


def _expect_str(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{field_name} must be a string, got {type(value).__name__}")
    return value


def _validate_http_url(
    raw: str,
    *,
    field_name: str,
    allow_query: bool = False,
) -> str:
    """Validate an http(s) URL at config-load time (no userinfo, valid port, no fragment)."""
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"Invalid {field_name}: malformed URL") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise ConfigError(f"Invalid {field_name}: scheme must be 'https' or 'http'")
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(f"Invalid {field_name}: port out of range")
    if not parsed.hostname:
        raise ConfigError(f"Invalid {field_name}: missing hostname")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(f"Invalid {field_name}: URL must not contain userinfo")
    if parsed.fragment:
        raise ConfigError(f"Invalid {field_name}: URL must not contain a fragment")
    if not allow_query and parsed.query:
        raise ConfigError(f"Invalid {field_name}: base URL must not contain a query string")
    return raw


def _expect_bool(value: object, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{field_name} must be a boolean, got {type(value).__name__}")
    return value


def _expect_int(
    value: object,
    *,
    field_name: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{field_name} must be an integer, got {type(value).__name__}")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{field_name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{field_name} must be <= {maximum}, got {value}")
    return value


def _expect_str_list(value: object, *, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{field_name} must be a list of strings, got {type(value).__name__}")
    items: list[str] = []
    for idx, entry in enumerate(value):
        if not isinstance(entry, str):
            raise ConfigError(f"{field_name}[{idx}] must be a string, got {type(entry).__name__}")
        items.append(entry)
    return tuple(items)


def _expect_secret_ref(value: object, *, field_name: str) -> str:
    text = _expect_str(value, field_name=field_name)
    try:
        return validate_secret_name(text)
    except ValueError as exc:
        raise ConfigError(f"Invalid secret reference in {field_name}: {exc}") from exc


def parse_money_decimal_str(value: object, *, field_name: str) -> Decimal:
    """Parse a non-negative money amount strictly from a decimal string (rejects floats/ints)."""
    if not isinstance(value, str):
        raise ConfigError(
            f"{field_name} must be a decimal string (TOML floats/numbers are forbidden), "
            f"got {type(value).__name__}"
        )
    text = value.strip()
    if not _DECIMAL_STR_RE.fullmatch(text):
        raise ConfigError(f"{field_name} must be a non-negative decimal string, got {value!r}")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ConfigError(f"{field_name} is not a valid decimal string: {value!r}") from exc
    if not dec.is_finite() or dec < 0:
        raise ConfigError(f"{field_name} must be finite and >= 0, got {value!r}")
    return dec


@dataclass(frozen=True, slots=True)
class HouseholdConfig:
    id: HouseholdId = _DEFAULT_HOUSEHOLD_ID
    timezone: str = "Europe/Oslo"
    locale: LocaleChoice = "nb"
    currency: str = "NOK"


@dataclass(frozen=True, slots=True)
class LimitsConfig:
    enabled: bool = True
    halted_reason: str = ""
    max_cart_amount: Money | None = None
    max_line_quantity: int = 24
    max_mcp_calls_per_minute: int = 60
    max_mcp_mutations_per_minute: int = 20

    @classmethod
    def fail_closed(cls, reason: str = "config.limits_invalid") -> "LimitsConfig":
        return cls(
            enabled=False,
            halted_reason=reason,
            max_cart_amount=None,
            max_line_quantity=24,
            max_mcp_calls_per_minute=60,
            max_mcp_mutations_per_minute=20,
        )


@dataclass(frozen=True, slots=True)
class OdaProviderConfig:
    email_secret: str = _DEFAULT_ODA_EMAIL_KEY
    password_secret: str = _DEFAULT_ODA_PW_KEY


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    store: StoreKey = _DEFAULT_STORE_KEY
    oda: OdaProviderConfig = field(default_factory=OdaProviderConfig)


@dataclass(frozen=True, slots=True)
class KassalEnricherConfig:
    enabled: bool = False
    api_key_secret: str = _DEFAULT_KASSAL_KEY


@dataclass(frozen=True, slots=True)
class EnrichersConfig:
    kassal: KassalEnricherConfig = field(default_factory=KassalEnricherConfig)


@dataclass(frozen=True, slots=True)
class BudgetLimitConfig:
    per_minute: int
    per_hour: int
    per_day: int


@dataclass(frozen=True, slots=True)
class TransportConfig:
    contact: str = ""
    budgets: Mapping[str, BudgetLimitConfig] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PollingConfig:
    active_hours: str = "07:00-22:00"
    cart_minutes: int = 10
    orders_minutes: int = 60
    catalogue_hours: int = 12
    calendar_minutes: int = 60


@dataclass(frozen=True, slots=True)
class CalendarIcsConfig:
    url_secret: str = _DEFAULT_CALENDAR_ICS_KEY
    allowed_hosts: tuple[str, ...] = ()
    allow_private_ips: bool = False


@dataclass(frozen=True, slots=True)
class CalendarCalDavConfig:
    url: str = ""
    username: str = ""
    password_secret: str = _DEFAULT_CALDAV_PW_KEY


@dataclass(frozen=True, slots=True)
class CalendarHaConfig:
    base_url: str = ""
    entity_id: str = ""
    token_secret: str = _DEFAULT_HA_KEY


@dataclass(frozen=True, slots=True)
class CalendarConfig:
    source: CalendarSourceKind = "none"
    slug: str = "default"
    window_days: int = 14
    ics: CalendarIcsConfig | None = None
    caldav: CalendarCalDavConfig | None = None
    ha: CalendarHaConfig | None = None


@dataclass(frozen=True, slots=True)
class NotifyHaConfig:
    base_url: str = ""
    service: str = ""
    dinner_service: str = ""
    token_secret: str = _DEFAULT_HA_KEY


@dataclass(frozen=True, slots=True)
class NotifyWebhookConfig:
    url_secret: str = _DEFAULT_WEBHOOK_KEY
    allowed_hosts: tuple[str, ...] = ()
    format: WebhookFormat = "json"
    allow_private_ips: bool = False
    supports_replace: bool | None = None


@dataclass(frozen=True, slots=True)
class NotifyConfig:
    backend: NotifyBackendKind = "none"
    link_mode: NotifyLinkMode = "informational"
    card_links: bool = False
    provider_links: bool = True
    client_url_template: str = ""
    environment_id: str = "local"
    allowed_link_schemes: tuple[str, ...] = ("https", "t3-thread")
    hold_minutes: int = 45
    late_hours: int = 12
    quiet_hours: str = "22:00-07:00"
    max_per_day: int = 6
    ha: NotifyHaConfig | None = None
    webhook: NotifyWebhookConfig | None = None


@dataclass(frozen=True, slots=True)
class McpConfig:
    bind: str = "127.0.0.1:8767"
    allowed_hosts: tuple[str, ...] = ("127.0.0.1:8767", "localhost:8767")
    allowed_origins: tuple[str, ...] = ()
    profile: McpProfile = "default"
    token_ttl_days: int = 90


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    level: LogLevel = "info"
    format: LogFormat = "json"


@dataclass(frozen=True, slots=True)
class ConsumptionConfig:
    model: ConsumptionModel = "m0"


@dataclass(frozen=True, slots=True)
class AppConfig:
    schema: int
    home: Home
    household: HouseholdConfig
    limits: LimitsConfig
    provider: ProviderConfig
    enrichers: EnrichersConfig
    transport: TransportConfig
    polling: PollingConfig
    calendar: CalendarConfig
    notify: NotifyConfig
    mcp: McpConfig
    logging: LoggingConfig
    consumption: ConsumptionConfig = field(default_factory=ConsumptionConfig)


def _parse_household(raw: object) -> HouseholdConfig:
    if raw is None:
        return HouseholdConfig()
    tbl = _expect_table(raw, section="[household]")
    _reject_unknown_keys(
        tbl, frozenset({"id", "timezone", "locale", "currency"}), section="[household]"
    )

    raw_id = _expect_str(tbl.get("id", "home"), field_name="household.id")
    try:
        household_id = validate_household_id(raw_id)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    tz_name = _expect_str(tbl.get("timezone", "Europe/Oslo"), field_name="household.timezone")
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Invalid household.timezone: {tz_name!r}") from exc

    locale_raw = _expect_str(tbl.get("locale", "nb"), field_name="household.locale")
    if locale_raw not in _LOCALES:
        raise ConfigError(f"Invalid household.locale: {locale_raw!r} (expected 'nb' or 'en')")

    currency = _expect_str(tbl.get("currency", "NOK"), field_name="household.currency")
    if not CURRENCY_RE.fullmatch(currency):
        raise ConfigError(f"Invalid ISO-4217 household.currency: {currency!r}")

    return HouseholdConfig(
        id=household_id,
        timezone=tz_name,
        locale=cast(LocaleChoice, locale_raw),
        currency=currency,
    )


def parse_limits_table(raw: object, *, currency: str) -> LimitsConfig:
    """Parse a [limits] table strictly, rejecting unknown keys and non-string money."""
    tbl = _expect_table(raw, section="[limits]")
    _reject_unknown_keys(tbl, _LIMITS_KEYS, section="[limits]")

    enabled = _expect_bool(tbl.get("enabled", True), field_name="limits.enabled")
    halted_reason = _expect_str(tbl.get("halted_reason", ""), field_name="limits.halted_reason")

    max_cart: Money | None = None
    if "max_cart_amount" in tbl:
        dec = parse_money_decimal_str(tbl["max_cart_amount"], field_name="limits.max_cart_amount")
        max_cart = Money.from_decimal(dec, currency)

    max_line_quantity = _expect_int(
        tbl.get("max_line_quantity", 24),
        field_name="limits.max_line_quantity",
        minimum=1,
    )
    max_mcp_calls = _expect_int(
        tbl.get("max_mcp_calls_per_minute", 60),
        field_name="limits.max_mcp_calls_per_minute",
        minimum=1,
    )
    max_mcp_mutations = _expect_int(
        tbl.get("max_mcp_mutations_per_minute", 20),
        field_name="limits.max_mcp_mutations_per_minute",
        minimum=1,
    )
    return LimitsConfig(
        enabled=enabled,
        halted_reason=halted_reason,
        max_cart_amount=max_cart,
        max_line_quantity=max_line_quantity,
        max_mcp_calls_per_minute=max_mcp_calls,
        max_mcp_mutations_per_minute=max_mcp_mutations,
    )


def _parse_provider(raw: object) -> ProviderConfig:
    if raw is None:
        return ProviderConfig()
    tbl = _expect_table(raw, section="[provider]")
    _reject_unknown_keys(tbl, frozenset({"store", "oda"}), section="[provider]")

    store_raw = _expect_str(tbl.get("store", "oda"), field_name="provider.store")
    try:
        store_key = validate_store_key(store_raw)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    oda_cfg = OdaProviderConfig()
    if "oda" in tbl:
        oda_tbl = _expect_table(tbl["oda"], section="[provider.oda]")
        _reject_unknown_keys(
            oda_tbl,
            frozenset({"email_secret", "password_secret"}),
            section="[provider.oda]",
        )
        oda_cfg = OdaProviderConfig(
            email_secret=_expect_secret_ref(
                oda_tbl.get("email_secret", _DEFAULT_ODA_EMAIL_KEY),
                field_name="provider.oda.email_secret",
            ),
            password_secret=_expect_secret_ref(
                oda_tbl.get("password_secret", _DEFAULT_ODA_PW_KEY),
                field_name="provider.oda.password_secret",
            ),
        )
    return ProviderConfig(store=store_key, oda=oda_cfg)


def _parse_enrichers(raw: object) -> EnrichersConfig:
    if raw is None:
        return EnrichersConfig()
    tbl = _expect_table(raw, section="[enrichers]")
    _reject_unknown_keys(tbl, frozenset({"kassal"}), section="[enrichers]")

    kassal_cfg = KassalEnricherConfig()
    if "kassal" in tbl:
        k_tbl = _expect_table(tbl["kassal"], section="[enrichers.kassal]")
        _reject_unknown_keys(
            k_tbl,
            frozenset({"enabled", "api_key_secret"}),
            section="[enrichers.kassal]",
        )
        kassal_cfg = KassalEnricherConfig(
            enabled=_expect_bool(
                k_tbl.get("enabled", False),
                field_name="enrichers.kassal.enabled",
            ),
            api_key_secret=_expect_secret_ref(
                k_tbl.get("api_key_secret", _DEFAULT_KASSAL_KEY),
                field_name="enrichers.kassal.api_key_secret",
            ),
        )
    return EnrichersConfig(kassal=kassal_cfg)


def _parse_transport(raw: object) -> TransportConfig:
    if raw is None:
        return TransportConfig()
    tbl = _expect_table(raw, section="[transport]")
    _reject_unknown_keys(tbl, frozenset({"contact", "budgets"}), section="[transport]")

    contact = _expect_str(tbl.get("contact", ""), field_name="transport.contact")
    budgets: dict[str, BudgetLimitConfig] = {}
    if "budgets" in tbl:
        budgets_tbl = _expect_table(tbl["budgets"], section="[transport.budgets]")
        for budget_key, entry in budgets_tbl.items():
            if not budget_key.strip():
                raise ConfigError("transport.budgets key must be non-empty")
            b_tbl = _expect_table(entry, section=f"[transport.budgets.{budget_key!r}]")
            _reject_unknown_keys(
                b_tbl,
                frozenset({"per_minute", "per_hour", "per_day"}),
                section=f"[transport.budgets.{budget_key!r}]",
            )
            if not {"per_minute", "per_hour", "per_day"}.issubset(b_tbl):
                raise ConfigError(
                    f"[transport.budgets.{budget_key!r}] must specify per_minute, per_hour, per_day"
                )
            budgets[budget_key] = BudgetLimitConfig(
                per_minute=_expect_int(
                    b_tbl["per_minute"],
                    field_name=f"transport.budgets.{budget_key}.per_minute",
                    minimum=1,
                ),
                per_hour=_expect_int(
                    b_tbl["per_hour"],
                    field_name=f"transport.budgets.{budget_key}.per_hour",
                    minimum=1,
                ),
                per_day=_expect_int(
                    b_tbl["per_day"],
                    field_name=f"transport.budgets.{budget_key}.per_day",
                    minimum=1,
                ),
            )
    return TransportConfig(contact=contact, budgets=budgets)


def _parse_polling(raw: object) -> PollingConfig:
    if raw is None:
        return PollingConfig()
    tbl = _expect_table(raw, section="[polling]")
    _reject_unknown_keys(
        tbl,
        frozenset(
            {
                "active_hours",
                "cart_minutes",
                "orders_minutes",
                "catalogue_hours",
                "calendar_minutes",
            }
        ),
        section="[polling]",
    )
    active_hours = _expect_str(
        tbl.get("active_hours", "07:00-22:00"), field_name="polling.active_hours"
    )
    if not _HHMM_RANGE_RE.fullmatch(active_hours):
        raise ConfigError(f"Invalid polling.active_hours: {active_hours!r} (expected HH:MM-HH:MM)")
    return PollingConfig(
        active_hours=active_hours,
        cart_minutes=_expect_int(
            tbl.get("cart_minutes", 10), field_name="polling.cart_minutes", minimum=1
        ),
        orders_minutes=_expect_int(
            tbl.get("orders_minutes", 60), field_name="polling.orders_minutes", minimum=1
        ),
        catalogue_hours=_expect_int(
            tbl.get("catalogue_hours", 12), field_name="polling.catalogue_hours", minimum=1
        ),
        calendar_minutes=_expect_int(
            tbl.get("calendar_minutes", 60), field_name="polling.calendar_minutes", minimum=1
        ),
    )


def _parse_calendar(raw: object) -> CalendarConfig:
    if raw is None:
        return CalendarConfig()
    tbl = _expect_table(raw, section="[calendar]")
    _reject_unknown_keys(
        tbl,
        frozenset({"source", "slug", "window_days", "ics", "caldav", "ha"}),
        section="[calendar]",
    )
    source_raw = _expect_str(tbl.get("source", "none"), field_name="calendar.source")
    if source_raw not in _CALENDAR_SOURCES:
        raise ConfigError(f"Invalid calendar.source: {source_raw!r}")

    slug = _expect_str(tbl.get("slug", "default"), field_name="calendar.slug")
    if not _SLUG_RE.fullmatch(slug):
        raise ConfigError(f"Invalid calendar.slug: {slug!r}")

    window_days = _expect_int(
        tbl.get("window_days", 14),
        field_name="calendar.window_days",
        minimum=1,
        maximum=62,
    )

    ics_cfg: CalendarIcsConfig | None = None
    if "ics" in tbl:
        ics_tbl = _expect_table(tbl["ics"], section="[calendar.ics]")
        _reject_unknown_keys(
            ics_tbl,
            frozenset({"url_secret", "allowed_hosts", "allow_private_ips"}),
            section="[calendar.ics]",
        )
        ics_cfg = CalendarIcsConfig(
            url_secret=_expect_secret_ref(
                ics_tbl.get("url_secret", _DEFAULT_CALENDAR_ICS_KEY),
                field_name="calendar.ics.url_secret",
            ),
            allowed_hosts=_expect_str_list(
                ics_tbl.get("allowed_hosts", []),
                field_name="calendar.ics.allowed_hosts",
            ),
            allow_private_ips=_expect_bool(
                ics_tbl.get("allow_private_ips", False),
                field_name="calendar.ics.allow_private_ips",
            ),
        )

    caldav_cfg: CalendarCalDavConfig | None = None
    if "caldav" in tbl:
        cd_tbl = _expect_table(tbl["caldav"], section="[calendar.caldav]")
        _reject_unknown_keys(
            cd_tbl,
            frozenset({"url", "username", "password_secret"}),
            section="[calendar.caldav]",
        )
        cd_url = _expect_str(cd_tbl.get("url", ""), field_name="calendar.caldav.url")
        if cd_url:
            _validate_http_url(cd_url, field_name="calendar.caldav.url", allow_query=True)
        caldav_cfg = CalendarCalDavConfig(
            url=cd_url,
            username=_expect_str(cd_tbl.get("username", ""), field_name="calendar.caldav.username"),
            password_secret=_expect_secret_ref(
                cd_tbl.get("password_secret", _DEFAULT_CALDAV_PW_KEY),
                field_name="calendar.caldav.password_secret",
            ),
        )

    ha_cfg: CalendarHaConfig | None = None
    if "ha" in tbl:
        ha_tbl = _expect_table(tbl["ha"], section="[calendar.ha]")
        _reject_unknown_keys(
            ha_tbl,
            frozenset({"base_url", "entity_id", "token_secret"}),
            section="[calendar.ha]",
        )
        ha_base = _expect_str(ha_tbl.get("base_url", ""), field_name="calendar.ha.base_url")
        if ha_base:
            _validate_http_url(ha_base, field_name="calendar.ha.base_url", allow_query=False)
        ha_entity = _expect_str(ha_tbl.get("entity_id", ""), field_name="calendar.ha.entity_id")
        if ha_entity and not _HA_CALENDAR_ENTITY_RE.fullmatch(ha_entity):
            raise ConfigError(
                f"Invalid calendar.ha.entity_id: {ha_entity!r} (expected 'calendar.<slug>')"
            )
        ha_cfg = CalendarHaConfig(
            base_url=ha_base,
            entity_id=ha_entity,
            token_secret=_expect_secret_ref(
                ha_tbl.get("token_secret", _DEFAULT_HA_KEY),
                field_name="calendar.ha.token_secret",
            ),
        )

    if source_raw == "ics" and ics_cfg is None:
        raise ConfigError("calendar.source = 'ics' requires [calendar.ics] section")
    if source_raw == "caldav" and (caldav_cfg is None or not caldav_cfg.url):
        raise ConfigError("calendar.source = 'caldav' requires [calendar.caldav] with url")
    if source_raw == "ha" and (ha_cfg is None or not ha_cfg.base_url or not ha_cfg.entity_id):
        raise ConfigError(
            "calendar.source = 'ha' requires [calendar.ha] with base_url and entity_id"
        )

    return CalendarConfig(
        source=cast(CalendarSourceKind, source_raw),
        slug=slug,
        window_days=window_days,
        ics=ics_cfg,
        caldav=caldav_cfg,
        ha=ha_cfg,
    )


def _parse_notify(raw: object) -> NotifyConfig:
    if raw is None:
        return NotifyConfig()
    tbl = _expect_table(raw, section="[notify]")
    _reject_unknown_keys(
        tbl,
        frozenset(
            {
                "backend",
                "link_mode",
                "card_links",
                "provider_links",
                "client_url_template",
                "environment_id",
                "allowed_link_schemes",
                "hold_minutes",
                "late_hours",
                "quiet_hours",
                "max_per_day",
                "ha",
                "webhook",
            }
        ),
        section="[notify]",
    )

    backend_raw = _expect_str(tbl.get("backend", "none"), field_name="notify.backend")
    if backend_raw not in _NOTIFY_BACKENDS:
        raise ConfigError(f"Invalid notify.backend: {backend_raw!r}")

    link_mode_raw = _expect_str(
        tbl.get("link_mode", "informational"), field_name="notify.link_mode"
    )
    if link_mode_raw not in _NOTIFY_LINK_MODES:
        raise ConfigError(f"Invalid notify.link_mode: {link_mode_raw!r}")

    card_links = _expect_bool(tbl.get("card_links", False), field_name="notify.card_links")
    if card_links:
        raise ConfigError("notify.card_links must stay false in v2.0 (deferred to v2.1+)")

    provider_links = _expect_bool(
        tbl.get("provider_links", True), field_name="notify.provider_links"
    )
    client_url_template = _expect_str(
        tbl.get("client_url_template", ""),
        field_name="notify.client_url_template",
    )
    environment_id = _expect_str(
        tbl.get("environment_id", "local"), field_name="notify.environment_id"
    )
    allowed_link_schemes = _expect_str_list(
        tbl.get("allowed_link_schemes", ["https", "t3-thread"]),
        field_name="notify.allowed_link_schemes",
    )
    hold_minutes = _expect_int(
        tbl.get("hold_minutes", 45), field_name="notify.hold_minutes", minimum=0
    )
    late_hours = _expect_int(tbl.get("late_hours", 12), field_name="notify.late_hours", minimum=0)
    quiet_hours = _expect_str(
        tbl.get("quiet_hours", "22:00-07:00"), field_name="notify.quiet_hours"
    )
    if quiet_hours and not _HHMM_RANGE_RE.fullmatch(quiet_hours):
        raise ConfigError(
            f"Invalid notify.quiet_hours: {quiet_hours!r} (expected HH:MM-HH:MM or '')"
        )
    max_per_day = _expect_int(tbl.get("max_per_day", 6), field_name="notify.max_per_day", minimum=0)

    if client_url_template:
        if "{thread_id}" not in client_url_template:
            raise ConfigError("notify.client_url_template must include '{thread_id}' placeholder")
        scheme_match = _TEMPLATE_SCHEME_RE.match(client_url_template)
        allowed_schemes_lower = {s.lower() for s in allowed_link_schemes}
        if scheme_match is None or scheme_match.group(1).lower() not in allowed_schemes_lower:
            raise ConfigError(
                "notify.client_url_template scheme must be in notify.allowed_link_schemes"
            )

    ha_cfg: NotifyHaConfig | None = None
    if "ha" in tbl:
        ha_tbl = _expect_table(tbl["ha"], section="[notify.ha]")
        _reject_unknown_keys(
            ha_tbl,
            frozenset({"base_url", "service", "dinner_service", "token_secret"}),
            section="[notify.ha]",
        )
        ha_base = _expect_str(ha_tbl.get("base_url", ""), field_name="notify.ha.base_url")
        if ha_base:
            _validate_http_url(ha_base, field_name="notify.ha.base_url", allow_query=False)
        service = _expect_str(ha_tbl.get("service", ""), field_name="notify.ha.service")
        if service and not _HA_SERVICE_RE.fullmatch(service):
            raise ConfigError(f"Invalid notify.ha.service: {service!r}")
        dinner_service = _expect_str(
            ha_tbl.get("dinner_service", ""),
            field_name="notify.ha.dinner_service",
        )
        if dinner_service and not _HA_SERVICE_RE.fullmatch(dinner_service):
            raise ConfigError(f"Invalid notify.ha.dinner_service: {dinner_service!r}")
        ha_cfg = NotifyHaConfig(
            base_url=ha_base,
            service=service,
            dinner_service=dinner_service,
            token_secret=_expect_secret_ref(
                ha_tbl.get("token_secret", _DEFAULT_HA_KEY),
                field_name="notify.ha.token_secret",
            ),
        )

    webhook_cfg: NotifyWebhookConfig | None = None
    if "webhook" in tbl:
        wh_tbl = _expect_table(tbl["webhook"], section="[notify.webhook]")
        _reject_unknown_keys(
            wh_tbl,
            frozenset(
                {"url_secret", "allowed_hosts", "format", "allow_private_ips", "supports_replace"}
            ),
            section="[notify.webhook]",
        )
        fmt_raw = _expect_str(wh_tbl.get("format", "json"), field_name="notify.webhook.format")
        if fmt_raw not in _WEBHOOK_FORMATS:
            raise ConfigError(f"Invalid notify.webhook.format: {fmt_raw!r}")
        supports_replace_val: bool | None = None
        if "supports_replace" in wh_tbl:
            supports_replace_val = _expect_bool(
                wh_tbl["supports_replace"],
                field_name="notify.webhook.supports_replace",
            )
        webhook_cfg = NotifyWebhookConfig(
            url_secret=_expect_secret_ref(
                wh_tbl.get("url_secret", _DEFAULT_WEBHOOK_KEY),
                field_name="notify.webhook.url_secret",
            ),
            allowed_hosts=_expect_str_list(
                wh_tbl.get("allowed_hosts", []),
                field_name="notify.webhook.allowed_hosts",
            ),
            format=cast(WebhookFormat, fmt_raw),
            allow_private_ips=_expect_bool(
                wh_tbl.get("allow_private_ips", False),
                field_name="notify.webhook.allow_private_ips",
            ),
            supports_replace=supports_replace_val,
        )

    if backend_raw == "ha" and (ha_cfg is None or not ha_cfg.base_url or not ha_cfg.service):
        raise ConfigError("notify.backend = 'ha' requires [notify.ha] with base_url and service")
    if backend_raw == "webhook" and webhook_cfg is None:
        raise ConfigError("notify.backend = 'webhook' requires [notify.webhook] section")

    return NotifyConfig(
        backend=cast(NotifyBackendKind, backend_raw),
        link_mode=cast(NotifyLinkMode, link_mode_raw),
        card_links=card_links,
        provider_links=provider_links,
        client_url_template=client_url_template,
        environment_id=environment_id,
        allowed_link_schemes=allowed_link_schemes,
        hold_minutes=hold_minutes,
        late_hours=late_hours,
        quiet_hours=quiet_hours,
        max_per_day=max_per_day,
        ha=ha_cfg,
        webhook=webhook_cfg,
    )


def _parse_mcp(raw: object) -> McpConfig:
    if raw is None:
        return McpConfig()
    tbl = _expect_table(raw, section="[mcp]")
    _reject_unknown_keys(
        tbl,
        frozenset({"bind", "allowed_hosts", "allowed_origins", "profile", "token_ttl_days"}),
        section="[mcp]",
    )
    profile_raw = _expect_str(tbl.get("profile", "default"), field_name="mcp.profile")
    if profile_raw not in _MCP_PROFILES:
        raise ConfigError(f"Invalid mcp.profile: {profile_raw!r}")
    return McpConfig(
        bind=_expect_str(tbl.get("bind", "127.0.0.1:8767"), field_name="mcp.bind"),
        allowed_hosts=_expect_str_list(
            tbl.get("allowed_hosts", ["127.0.0.1:8767", "localhost:8767"]),
            field_name="mcp.allowed_hosts",
        ),
        allowed_origins=_expect_str_list(
            tbl.get("allowed_origins", []),
            field_name="mcp.allowed_origins",
        ),
        profile=cast(McpProfile, profile_raw),
        token_ttl_days=_expect_int(
            tbl.get("token_ttl_days", 90),
            field_name="mcp.token_ttl_days",
            minimum=1,
        ),
    )


def _parse_consumption(raw: object) -> ConsumptionConfig:
    if raw is None:
        return ConsumptionConfig()
    tbl = _expect_table(raw, section="[consumption]")
    _reject_unknown_keys(tbl, frozenset({"model"}), section="[consumption]")
    model_raw = _expect_str(tbl.get("model", "m0"), field_name="consumption.model")
    if model_raw not in _CONSUMPTION_MODELS:
        raise ConfigError(f"Invalid consumption.model: {model_raw!r}")
    return ConsumptionConfig(model=cast(ConsumptionModel, model_raw))


def _resolve_logging(
    raw: object,
    *,
    cli_log_level: str | None,
    cli_log_format: str | None,
    env: Mapping[str, str],
) -> tuple[LoggingConfig, str, str]:
    file_level: str | None = None
    file_format: str | None = None
    if raw is not None:
        tbl = _expect_table(raw, section="[logging]")
        _reject_unknown_keys(tbl, frozenset({"level", "format"}), section="[logging]")
        if "level" in tbl:
            file_level = _expect_str(tbl["level"], field_name="logging.level")
        if "format" in tbl:
            file_format = _expect_str(tbl["format"], field_name="logging.format")

    env_level = env.get("SKAFFERI_LOG_LEVEL", "").strip()
    if cli_log_level is not None:
        level_val = cli_log_level
        level_src = "cli"
    elif env_level:
        level_val = env_level
        level_src = "env"
    elif file_level is not None:
        level_val = file_level
        level_src = "config.toml"
    else:
        level_val = "info"
        level_src = "default"

    if level_val not in _LOG_LEVELS:
        raise ConfigError(f"Invalid logging.level: {level_val!r}")

    env_format = env.get("SKAFFERI_LOG_FORMAT", "").strip()
    if cli_log_format is not None:
        fmt_val = cli_log_format
        fmt_src = "cli"
    elif env_format:
        fmt_val = env_format
        fmt_src = "env"
    elif file_format is not None:
        fmt_val = file_format
        fmt_src = "config.toml"
    else:
        fmt_val = "json"
        fmt_src = "default"

    if fmt_val not in _LOG_FORMATS:
        raise ConfigError(f"Invalid logging.format: {fmt_val!r}")

    return (
        LoggingConfig(
            level=cast(LogLevel, level_val),
            format=cast(LogFormat, fmt_val),
        ),
        level_src,
        fmt_src,
    )


class LiveLimitsReader:
    """Thread-safe stat-cached reader for [limits] in config.toml that always fails closed."""

    def __init__(self, config_path: Path) -> None:
        self._config_path = config_path
        self._lock = threading.Lock()
        self._state: tuple[tuple[int, int, int, int, int], LimitsConfig] | None = None
        self._read_count: int = 0

    @property
    def read_count(self) -> int:
        """Number of disk parses performed (useful for verifying stat-cache hits)."""
        with self._lock:
            return self._read_count

    def read(self) -> LimitsConfig:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with self._lock:
            try:
                fd = os.open(self._config_path, flags)
            except OSError:
                self._state = None
                return LimitsConfig.fail_closed("config.limits_invalid")

            try:
                st = os.fstat(fd)
                key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                state = self._state
                if state is not None and state[0] == key:
                    return state[1]

                self._read_count += 1
                with os.fdopen(fd, "r", encoding="utf-8") as handle:
                    fd = -1
                    raw_text = handle.read()
                raw = tomllib.loads(raw_text)
                if "limits" not in raw:
                    result = LimitsConfig.fail_closed("config.limits_invalid")
                else:
                    household = _parse_household(raw.get("household"))
                    result = parse_limits_table(raw["limits"], currency=household.currency)
            except (
                OSError,
                UnicodeDecodeError,
                tomllib.TOMLDecodeError,
                ConfigError,
                InvalidOperation,
                ValueError,
                TypeError,
            ):
                result = LimitsConfig.fail_closed("config.limits_invalid")
                self._state = None
                return result
            finally:
                if fd >= 0:
                    os.close(fd)

            self._state = (key, result)
            return result


def load_config(
    home: Home,
    *,
    cli_home: Path | None = None,
    cli_log_level: str | None = None,
    cli_log_format: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[AppConfig, dict[str, str]]:
    environ = os.environ if env is None else env
    reject_disallowed_env_vars(environ)

    if cli_home is not None:
        effective_home = Home.from_root(cli_home)
        home_src = "cli"
    else:
        effective_home = home
        home_src = "env" if environ.get("SKAFFERI_HOME", "").strip() else "default"

    config_path = effective_home.config_toml
    if not config_path.exists():
        raise ConfigError(f"Missing configuration file {config_path}; run `skafferi init`")

    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse {config_path}: {exc}") from exc

    _reject_unknown_keys(raw, _TOP_LEVEL_CONFIG_KEYS, section="config.toml")

    schema_val = _expect_int(raw.get("schema", 1), field_name="schema")
    if schema_val != 1:
        raise ConfigError(f"Unsupported config.toml schema version: {schema_val} (expected 1)")

    household = _parse_household(raw.get("household"))

    if "limits" in raw:
        limits = parse_limits_table(raw["limits"], currency=household.currency)
        limits_src = "config.toml"
    else:
        limits = LimitsConfig.fail_closed("config.limits_invalid")
        limits_src = "fail_closed_default"

    provider = _parse_provider(raw.get("provider"))
    enrichers = _parse_enrichers(raw.get("enrichers"))
    transport = _parse_transport(raw.get("transport"))
    polling = _parse_polling(raw.get("polling"))
    calendar = _parse_calendar(raw.get("calendar"))
    notify = _parse_notify(raw.get("notify"))
    mcp = _parse_mcp(raw.get("mcp"))
    consumption = _parse_consumption(raw.get("consumption"))
    logging_cfg, level_src, format_src = _resolve_logging(
        raw.get("logging"),
        cli_log_level=cli_log_level,
        cli_log_format=cli_log_format,
        env=environ,
    )

    provenance: dict[str, str] = {
        "home": home_src,
        "limits": limits_src,
        "logging.level": level_src,
        "logging.format": format_src,
        "household": "config.toml" if "household" in raw else "default",
        "provider": "config.toml" if "provider" in raw else "default",
        "enrichers": "config.toml" if "enrichers" in raw else "default",
        "transport": "config.toml" if "transport" in raw else "default",
        "polling": "config.toml" if "polling" in raw else "default",
        "calendar": "config.toml" if "calendar" in raw else "default",
        "notify": "config.toml" if "notify" in raw else "default",
        "mcp": "config.toml" if "mcp" in raw else "default",
        "consumption": "config.toml" if "consumption" in raw else "default",
    }

    cfg = AppConfig(
        schema=schema_val,
        home=effective_home,
        household=household,
        limits=limits,
        provider=provider,
        enrichers=enrichers,
        transport=transport,
        polling=polling,
        calendar=calendar,
        notify=notify,
        mcp=mcp,
        logging=logging_cfg,
        consumption=consumption,
    )
    return cfg, provenance


load_config.__doc__ = (
    "Load and validate $SKAFFERI_HOME/config.toml along with resolved provenance.\n\n"
    f"{format_precedence_doc()}"
)


# ---------------------------------------------------------------------------
# household.toml (Spec 01 §3.4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HouseholdSettingsToml:
    dinners_per_week: int | None = None
    budget_target: Decimal | None = None


@dataclass(frozen=True, slots=True)
class HouseholdMemberToml:
    member_id: str
    role: MemberRole = "adult"
    diet: tuple[str, ...] = ()
    label: str | None = None
    birth_year: int | None = None
    portion_factor: float = 1.0


@dataclass(frozen=True, slots=True)
class HouseholdAllergyToml:
    id: str
    kind: AllergyKind
    severity: AllergySeverity
    match_on: AllergyMatchOn
    pattern: str
    member_id: str | None = None
    allow_may_contain: bool = False
    max_per_week: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class RecurringMealToml:
    id: str
    weekday: int
    title: str


@dataclass(frozen=True, slots=True)
class HouseholdToml:
    schema: int
    settings: HouseholdSettingsToml = field(default_factory=HouseholdSettingsToml)
    members: tuple[HouseholdMemberToml, ...] = ()
    allergies: tuple[HouseholdAllergyToml, ...] = ()
    recurring_meals: tuple[RecurringMealToml, ...] = ()


def _parse_household_settings(raw: object) -> HouseholdSettingsToml:
    if raw is None:
        return HouseholdSettingsToml()
    tbl = _expect_table(raw, section="[settings]")
    _reject_unknown_keys(
        tbl,
        frozenset({"dinners_per_week", "budget_target"}),
        section="[settings]",
    )
    dinners_per_week: int | None = None
    if "dinners_per_week" in tbl:
        dinners_per_week = _expect_int(
            tbl["dinners_per_week"],
            field_name="settings.dinners_per_week",
            minimum=0,
            maximum=7,
        )
    budget_target: Decimal | None = None
    if "budget_target" in tbl:
        budget_target = parse_money_decimal_str(
            tbl["budget_target"],
            field_name="settings.budget_target",
        )
    return HouseholdSettingsToml(
        dinners_per_week=dinners_per_week,
        budget_target=budget_target,
    )


def _parse_household_members(raw: object) -> tuple[HouseholdMemberToml, ...]:
    if raw is None:
        return ()
    tbl = _expect_table(raw, section="[members]")
    members: list[HouseholdMemberToml] = []
    for member_id in sorted(tbl):
        if not _LOGICAL_ID_RE.fullmatch(member_id):
            raise ConfigError(f"Invalid member id in [members.{member_id}]: {member_id!r}")
        m_tbl = _expect_table(tbl[member_id], section=f"[members.{member_id}]")
        _reject_unknown_keys(
            m_tbl,
            frozenset({"role", "diet", "label", "birth_year", "portion_factor"}),
            section=f"[members.{member_id}]",
        )
        role_raw = _expect_str(m_tbl.get("role", "adult"), field_name=f"members.{member_id}.role")
        if role_raw not in _MEMBER_ROLES:
            raise ConfigError(f"Invalid role in [members.{member_id}]: {role_raw!r}")
        diet = _expect_str_list(m_tbl.get("diet", []), field_name=f"members.{member_id}.diet")
        label: str | None = None
        if "label" in m_tbl:
            label = _expect_str(m_tbl["label"], field_name=f"members.{member_id}.label")
        birth_year: int | None = None
        if "birth_year" in m_tbl:
            birth_year = _expect_int(
                m_tbl["birth_year"],
                field_name=f"members.{member_id}.birth_year",
                minimum=1900,
                maximum=2200,
            )
        pf_raw = m_tbl.get("portion_factor", 1.0)
        if isinstance(pf_raw, bool) or not isinstance(pf_raw, (int, float)):
            raise ConfigError(
                f"members.{member_id}.portion_factor must be a number, got {type(pf_raw).__name__}"
            )
        portion_factor = float(pf_raw)
        if portion_factor <= 0.0:
            raise ConfigError(f"members.{member_id}.portion_factor must be > 0")
        members.append(
            HouseholdMemberToml(
                member_id=member_id,
                role=cast(MemberRole, role_raw),
                diet=diet,
                label=label,
                birth_year=birth_year,
                portion_factor=portion_factor,
            )
        )
    return tuple(members)


def _parse_household_allergies(raw: object) -> tuple[HouseholdAllergyToml, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"[[allergies]] must be a list of tables, got {type(raw).__name__}")
    seen_ids: set[str] = set()
    allergies: list[HouseholdAllergyToml] = []
    allowed = frozenset(
        {
            "id",
            "member_id",
            "kind",
            "severity",
            "match_on",
            "pattern",
            "allow_may_contain",
            "max_per_week",
            "reason",
        }
    )
    for idx, entry in enumerate(raw):
        sec = f"allergies[{idx}]"
        a_tbl = _expect_table(entry, section=sec)
        _reject_unknown_keys(a_tbl, allowed, section=sec)
        for req in ("id", "kind", "severity", "match_on", "pattern"):
            if req not in a_tbl:
                raise ConfigError(f"Missing required key {req!r} in {sec}")

        rule_id = _expect_str(a_tbl["id"], field_name=f"{sec}.id")
        if not _LOGICAL_ID_RE.fullmatch(rule_id):
            raise ConfigError(f"Invalid {sec}.id: {rule_id!r}")
        if rule_id in seen_ids:
            raise ConfigError(f"Duplicate allergy id in household.toml: {rule_id!r}")
        seen_ids.add(rule_id)

        kind_raw = _expect_str(a_tbl["kind"], field_name=f"{sec}.kind")
        if kind_raw not in _ALLERGY_KINDS:
            raise ConfigError(f"Invalid {sec}.kind: {kind_raw!r}")

        sev_raw = _expect_str(a_tbl["severity"], field_name=f"{sec}.severity")
        if sev_raw not in _ALLERGY_SEVERITIES:
            raise ConfigError(f"Invalid {sec}.severity: {sev_raw!r}")

        match_raw = _expect_str(a_tbl["match_on"], field_name=f"{sec}.match_on")
        if match_raw not in _ALLERGY_MATCH_ONS:
            raise ConfigError(f"Invalid {sec}.match_on: {match_raw!r}")

        pattern = _expect_str(a_tbl["pattern"], field_name=f"{sec}.pattern").strip()
        if not pattern:
            raise ConfigError(f"{sec}.pattern must be non-empty")
        if match_raw == "eu14" and pattern not in _EU14_VALUES:
            raise ConfigError(f"Invalid EU-14 code in {sec}.pattern: {pattern!r}")

        member_id: str | None = None
        if "member_id" in a_tbl:
            member_id = _expect_str(a_tbl["member_id"], field_name=f"{sec}.member_id")
            if not _LOGICAL_ID_RE.fullmatch(member_id):
                raise ConfigError(f"Invalid {sec}.member_id: {member_id!r}")

        allow_may_contain = _expect_bool(
            a_tbl.get("allow_may_contain", False),
            field_name=f"{sec}.allow_may_contain",
        )
        max_per_week: int | None = None
        if "max_per_week" in a_tbl:
            max_per_week = _expect_int(
                a_tbl["max_per_week"],
                field_name=f"{sec}.max_per_week",
                minimum=0,
            )
        reason: str | None = None
        if "reason" in a_tbl:
            reason = _expect_str(a_tbl["reason"], field_name=f"{sec}.reason")

        allergies.append(
            HouseholdAllergyToml(
                id=rule_id,
                kind=cast(AllergyKind, kind_raw),
                severity=cast(AllergySeverity, sev_raw),
                match_on=cast(AllergyMatchOn, match_raw),
                pattern=pattern,
                member_id=member_id,
                allow_may_contain=allow_may_contain,
                max_per_week=max_per_week,
                reason=reason,
            )
        )
    return tuple(allergies)


def _parse_recurring_meals(raw: object) -> tuple[RecurringMealToml, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"[[recurring_meals]] must be a list of tables, got {type(raw).__name__}")
    seen_ids: set[str] = set()
    meals: list[RecurringMealToml] = []
    allowed = frozenset({"id", "weekday", "title"})
    for idx, entry in enumerate(raw):
        sec = f"recurring_meals[{idx}]"
        m_tbl = _expect_table(entry, section=sec)
        _reject_unknown_keys(m_tbl, allowed, section=sec)
        for req in ("id", "weekday", "title"):
            if req not in m_tbl:
                raise ConfigError(f"Missing required key {req!r} in {sec}")

        meal_id = _expect_str(m_tbl["id"], field_name=f"{sec}.id")
        if not _LOGICAL_ID_RE.fullmatch(meal_id):
            raise ConfigError(f"Invalid {sec}.id: {meal_id!r}")
        if meal_id in seen_ids:
            raise ConfigError(f"Duplicate recurring_meals id in household.toml: {meal_id!r}")
        seen_ids.add(meal_id)

        weekday = _expect_int(m_tbl["weekday"], field_name=f"{sec}.weekday", minimum=0, maximum=6)
        title = _expect_str(m_tbl["title"], field_name=f"{sec}.title").strip()
        if not title:
            raise ConfigError(f"{sec}.title must be non-empty")

        meals.append(RecurringMealToml(id=meal_id, weekday=weekday, title=title))
    return tuple(meals)


def load_household_toml(path: Path) -> HouseholdToml:
    """Parse and strictly validate household.toml (Spec 01 §3.4)."""
    if not path.exists():
        raise ConfigError(f"Missing household.toml at {path}")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse {path}: {exc}") from exc

    _reject_unknown_keys(raw, _HOUSEHOLD_TOML_TOP_KEYS, section="household.toml")
    if "schema" not in raw:
        raise ConfigError("household.toml must specify schema = 1")
    schema_val = _expect_int(raw["schema"], field_name="household.toml schema")
    if schema_val != 1:
        raise ConfigError(f"Unsupported household.toml schema version: {schema_val} (expected 1)")

    return HouseholdToml(
        schema=schema_val,
        settings=_parse_household_settings(raw.get("settings")),
        members=_parse_household_members(raw.get("members")),
        allergies=_parse_household_allergies(raw.get("allergies")),
        recurring_meals=_parse_recurring_meals(raw.get("recurring_meals")),
    )
