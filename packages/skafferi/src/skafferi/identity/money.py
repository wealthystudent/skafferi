# SPDX-License-Identifier: Apache-2.0

"""Exact integer minor-unit Money value type."""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Final

CURRENCY_RE: Final = re.compile(r"^[A-Z]{3}$")
CURRENCY_EXPONENTS: Final[dict[str, int]] = {
    "NOK": 2,
    "SEK": 2,
    "DKK": 2,
    "EUR": 2,
    "USD": 2,
    "GBP": 2,
    "CHF": 2,
    "ISK": 0,
    "JPY": 0,
}


class CurrencyMismatchError(TypeError):
    """Raised when combining or comparing Money values with different ISO-4217 codes."""


@dataclass(frozen=True, slots=True)
class Money:
    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        if isinstance(self.amount_minor, bool) or not isinstance(self.amount_minor, int):
            raise TypeError(f"amount_minor must be int, got {type(self.amount_minor).__name__}")
        if not CURRENCY_RE.fullmatch(self.currency):
            raise ValueError(f"Invalid ISO-4217 currency: {self.currency!r}")

    def _check(self, other: "Money") -> None:
        if self.currency != other.currency:
            raise CurrencyMismatchError(f"Cannot combine {self.currency} with {other.currency}")

    @classmethod
    def zero(cls, currency: str) -> "Money":
        return cls(0, currency)

    @classmethod
    def from_decimal(cls, value: Decimal, currency: str) -> "Money":
        if not CURRENCY_RE.fullmatch(currency):
            raise ValueError(f"Invalid ISO-4217 currency: {currency!r}")
        if not value.is_finite():
            raise ValueError(f"Non-finite money value: {value!r}")
        exp = CURRENCY_EXPONENTS.get(currency, 2)
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(str(value).replace("-", "").replace(".", "")) + exp + 16)
            scale = Decimal(10) ** exp
            minor = int((value * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return cls(minor, currency)

    @classmethod
    def from_str(cls, raw: str, currency: str) -> "Money":
        try:
            dec = Decimal(raw.strip().replace(",", "."))
        except InvalidOperation as exc:
            raise ValueError(f"Invalid money string: {raw!r}") from exc
        return cls.from_decimal(dec, currency)

    def to_decimal(self) -> Decimal:
        exp = CURRENCY_EXPONENTS.get(self.currency, 2)
        return Decimal(self.amount_minor) / (Decimal(10) ** exp)

    def scale(self, factor: Decimal) -> "Money":
        if not factor.is_finite():
            raise ValueError(f"Non-finite scale factor: {factor!r}")
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(str(abs(self.amount_minor))) + len(str(factor)) + 16)
            minor = int(
                (Decimal(self.amount_minor) * factor).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
        return Money(minor, self.currency)

    def for_milli_units(self, quantity_milli: int) -> "Money":
        if type(quantity_milli) is not int:
            raise TypeError("quantity_milli must be int")
        with localcontext() as ctx:
            ctx.prec = max(
                ctx.prec, len(str(abs(self.amount_minor))) + len(str(abs(quantity_milli))) + 16
            )
            minor = int(
                (Decimal(self.amount_minor) * Decimal(quantity_milli) / Decimal(1000)).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            )
        return Money(minor, self.currency)

    def __add__(self, other: "Money") -> "Money":
        self._check(other)
        return Money(self.amount_minor + other.amount_minor, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._check(other)
        return Money(self.amount_minor - other.amount_minor, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.amount_minor, self.currency)

    def __lt__(self, other: "Money") -> bool:
        self._check(other)
        return self.amount_minor < other.amount_minor

    def __le__(self, other: "Money") -> bool:
        self._check(other)
        return self.amount_minor <= other.amount_minor

    def __gt__(self, other: "Money") -> bool:
        self._check(other)
        return self.amount_minor > other.amount_minor

    def __ge__(self, other: "Money") -> bool:
        self._check(other)
        return self.amount_minor >= other.amount_minor
