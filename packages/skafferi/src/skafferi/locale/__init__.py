# SPDX-License-Identifier: Apache-2.0

"""Locale edge packs rendering typed Reason, Money, Quantity, Measure, and dates."""

from datetime import date, datetime
from typing import Literal, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from skafferi.identity.money import Money
from skafferi.identity.quantity import Measure, Quantity
from skafferi.identity.reason import Reason

LocaleCode = Literal["nb", "en"]


@runtime_checkable
class Locale(Protocol):
    @property
    def code(self) -> LocaleCode: ...
    def render_reason(self, reason: Reason, /) -> str: ...
    def format_money(self, money: Money, /) -> str: ...
    def format_quantity(self, qty: Quantity, /) -> str: ...
    def format_measure(self, measure: Measure, /) -> str: ...
    def format_date(self, day: date, /) -> str: ...
    def format_local_time(self, instant: datetime, tz: ZoneInfo, /) -> str: ...
    def card_label(self, key: str, /, **params: object) -> str: ...


def get_locale(code: LocaleCode = "nb", *, tz: ZoneInfo | None = None) -> Locale:
    if code == "nb":
        from skafferi.locale.nb import NB_LOCALE, NorwegianLocale

        return NB_LOCALE if tz is None else NorwegianLocale(tz=tz)
    if code == "en":
        from skafferi.locale.en import EN_LOCALE, EnglishLocale

        return EN_LOCALE if tz is None else EnglishLocale(tz=tz)
    raise ValueError(f"Unsupported locale: {code!r}")


__all__ = ["Locale", "LocaleCode", "get_locale"]
