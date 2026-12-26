# SPDX-License-Identifier: Apache-2.0

"""Typed Measure, Quantity, pack-size parsing, and UsageRate."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from enum import StrEnum
from typing import Final


class Dimension(StrEnum):
    MASS = "mass"
    VOLUME = "volume"
    COUNT = "count"


class DimensionMismatchError(TypeError):
    """Raised on any arithmetic or ordering between different Quantity/Measure dimensions."""


CORE_PACK_UNITS: Final[dict[str, tuple[Dimension, int]]] = {
    "mg": (Dimension.MASS, 1),
    "g": (Dimension.MASS, 1_000),
    "kg": (Dimension.MASS, 1_000_000),
    "ml": (Dimension.VOLUME, 1_000),
    "cl": (Dimension.VOLUME, 10_000),
    "dl": (Dimension.VOLUME, 100_000),
    "l": (Dimension.VOLUME, 1_000_000),
    "stk": (Dimension.COUNT, 1_000),
    "pcs": (Dimension.COUNT, 1_000),
    "pk": (Dimension.COUNT, 1_000),
    "par": (Dimension.COUNT, 2_000),
}

_MULTIPACK_RE: Final = re.compile(
    r"(?<!\d)(\d+)\s*[x\u00d7]\s*(\d+(?:[.,]\d+)?)\s*([a-zA-ZæøåÆØÅ]+)\b"
)
_ANY_MULTIPACK_SPAN_RE: Final = re.compile(
    r"\d+(?:[.,]\d+)?\s*[x\u00d7]\s*\d+(?:[.,]\d+)?\s*[a-zA-ZæøåÆØÅ]+\b"
)
_SINGLE_RE: Final = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*([a-zA-ZæøåÆØÅ]+)\b")


def _is_exact_int(value: object) -> bool:
    return type(value) is int


@dataclass(frozen=True, slots=True)
class Measure:
    dimension: Dimension
    amount_milli: int

    def __post_init__(self) -> None:
        if isinstance(self.amount_milli, bool) or not isinstance(self.amount_milli, int):
            raise TypeError("amount_milli must be int")
        if self.amount_milli < 0:
            raise ValueError(f"Measure.amount_milli must be >= 0, got {self.amount_milli}")

    def _check(self, other: "Measure") -> None:
        if self.dimension is not other.dimension:
            raise DimensionMismatchError(f"Cannot combine {self.dimension} with {other.dimension}")

    def __add__(self, other: "Measure") -> "Measure":
        self._check(other)
        return Measure(self.dimension, self.amount_milli + other.amount_milli)

    def __sub__(self, other: "Measure") -> "Measure":
        self._check(other)
        return Measure(self.dimension, max(0, self.amount_milli - other.amount_milli))

    def __lt__(self, other: "Measure") -> bool:
        self._check(other)
        return self.amount_milli < other.amount_milli

    def __le__(self, other: "Measure") -> bool:
        self._check(other)
        return self.amount_milli <= other.amount_milli

    def __gt__(self, other: "Measure") -> bool:
        self._check(other)
        return self.amount_milli > other.amount_milli

    def __ge__(self, other: "Measure") -> bool:
        self._check(other)
        return self.amount_milli >= other.amount_milli

    def ratio(self, other: "Measure") -> Decimal:
        self._check(other)
        if other.amount_milli == 0:
            raise ZeroDivisionError("Cannot divide by zero Measure")
        return Decimal(self.amount_milli) / Decimal(other.amount_milli)


@dataclass(frozen=True, slots=True)
class Quantity:
    dimension: Dimension
    amount_milli: int
    sale_unit: str
    pack_count: int = 1

    def __post_init__(self) -> None:
        if not _is_exact_int(self.amount_milli) or self.amount_milli <= 0:
            raise ValueError(
                f"Quantity.amount_milli must be positive int, got {self.amount_milli!r}"
            )
        if not self.sale_unit or len(self.sale_unit) > 32:
            raise ValueError(f"Invalid sale_unit: {self.sale_unit!r}")
        if not _is_exact_int(self.pack_count) or self.pack_count < 1:
            raise ValueError(f"pack_count must be int >= 1, got {self.pack_count!r}")

    @property
    def net_measure(self) -> Measure:
        return Measure(self.dimension, self.amount_milli)

    def for_units(self, units_milli: int) -> Measure:
        if not _is_exact_int(units_milli) or units_milli < 0:
            raise ValueError("units_milli must be int >= 0")
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(str(self.amount_milli)) + len(str(units_milli)) + 16)
            total = (Decimal(self.amount_milli) * Decimal(units_milli) / Decimal(1000)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        return Measure(self.dimension, int(total))


def parse_quantity(
    text: str,
    *,
    extra_units: Mapping[str, tuple[Dimension, int]] | None = None,
    default_sale_unit: str | None = None,
) -> Quantity | None:
    """Parse pack size strings like '4 x 150 g', '1,5 l', or '6 pk'."""
    units = CORE_PACK_UNITS if not extra_units else {**CORE_PACK_UNITS, **extra_units}
    cleaned = text.strip()
    if not cleaned:
        return None

    malformed_spans = [m.span() for m in _ANY_MULTIPACK_SPAN_RE.finditer(cleaned)]
    if malformed_spans:
        for span_match in _ANY_MULTIPACK_SPAN_RE.finditer(cleaned):
            span_text = span_match.group(0)
            mp_match = _MULTIPACK_RE.fullmatch(span_text)
            if mp_match is None:
                return None
            count = int(mp_match.group(1))
            per_raw = Decimal(mp_match.group(2).replace(",", "."))
            unit_key = mp_match.group(3).casefold()
            spec = units.get(unit_key)
            if spec is None or count < 1 or per_raw <= 0:
                return None
            dim, mult = spec
            with localcontext() as ctx:
                ctx.prec = max(ctx.prec, len(span_text) + len(str(mult)) + 16)
                total_milli = int(
                    (Decimal(count) * per_raw * Decimal(mult)).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
            if total_milli <= 0:
                return None
            sale_unit = default_sale_unit or "pk"
            return Quantity(
                dimension=dim, amount_milli=total_milli, sale_unit=sale_unit, pack_count=count
            )
        return None

    matches = list(_SINGLE_RE.finditer(cleaned))
    for match in reversed(matches):
        val = Decimal(match.group(1).replace(",", "."))
        unit_key = match.group(2).casefold()
        spec = units.get(unit_key)
        if spec is None or val <= 0:
            continue
        dim, mult = spec
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(match.group(0)) + len(str(mult)) + 16)
            total_milli = int((val * Decimal(mult)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if total_milli <= 0:
            continue
        sale_unit = default_sale_unit or (unit_key if dim is Dimension.COUNT else "stk")
        return Quantity(dimension=dim, amount_milli=total_milli, sale_unit=sale_unit, pack_count=1)
    return None


@dataclass(frozen=True, slots=True)
class UsageRate:
    dimension: Dimension | None
    milli_per_home_day: int | None
    units_per_home_day_milli: int
    observations: int
    confidence: float

    def __post_init__(self) -> None:
        if (self.dimension is None) != (self.milli_per_home_day is None):
            raise ValueError("dimension and milli_per_home_day must both be None or both set")
        if self.milli_per_home_day is not None and (
            not _is_exact_int(self.milli_per_home_day) or self.milli_per_home_day < 0
        ):
            raise ValueError("milli_per_home_day must be int >= 0")
        if not _is_exact_int(self.units_per_home_day_milli) or self.units_per_home_day_milli < 0:
            raise ValueError("units_per_home_day_milli must be int >= 0")
        if not _is_exact_int(self.observations) or self.observations < 0:
            raise ValueError("observations must be int >= 0")
        if isinstance(self.confidence, bool) or not (0.0 <= self.confidence <= 1.0):
            raise ValueError("confidence must be in [0.0, 1.0]")
