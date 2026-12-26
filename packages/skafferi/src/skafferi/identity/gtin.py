# SPDX-License-Identifier: Apache-2.0

"""GS1 GTIN check-digit validation and restricted-circulation detection."""

from dataclasses import dataclass
from typing import Final

VALID_GTIN_LENGTHS: Final = frozenset({8, 12, 13, 14})


def gs1_check_digit(payload_digits: str) -> int:
    """GS1 Mod-10 check digit over payload digits (excluding the trailing check digit)."""
    if not payload_digits or not payload_digits.isascii() or not payload_digits.isdigit():
        raise ValueError(f"Invalid GTIN payload digits: {payload_digits!r}")
    total = 0
    for idx, ch in enumerate(reversed(payload_digits)):
        weight = 3 if idx % 2 == 0 else 1
        total += (ord(ch) - 48) * weight
    return (10 - (total % 10)) % 10


def is_restricted_circulation_gtin(digits: str) -> bool:
    """Reject variable-weight / in-store barcodes across EAN-8, UPC-A, EAN-13, and GTIN-14."""
    padded = digits.zfill(14)
    # Indicator 9 denotes variable-measure logistic unit.
    if padded[0] == "9":
        return True
    # Zero-padded EAN-8 restricted prefixes (0 or 2 at digit[6]).
    if padded.startswith("000000") and padded[6] in ("0", "2"):
        return True
    # Zero-padded UPC-A restricted prefix (2 at digit[2]).
    if padded.startswith("00") and padded[2] == "2":
        return True
    # EAN-13 restricted prefixes (02, 04, 20..29) at padded[1:3].
    prefix2 = padded[1:3]
    return prefix2 in ("02", "04") or "20" <= prefix2 <= "29"


@dataclass(frozen=True, slots=True)
class Gtin:
    raw: str

    def __post_init__(self) -> None:
        if (
            len(self.raw) not in VALID_GTIN_LENGTHS
            or not self.raw.isascii()
            or not self.raw.isdigit()
        ):
            raise ValueError(f"Invalid GTIN length or characters: {self.raw!r}")
        expected = gs1_check_digit(self.raw[:-1])
        if int(self.raw[-1]) != expected:
            raise ValueError(f"Invalid GS1 check digit for {self.raw!r}: expected {expected}")

    @property
    def gtin14(self) -> str:
        """Zero-padded 14-digit comparison key (never replaces stored raw)."""
        return self.raw.zfill(14)

    @property
    def is_restricted_circulation(self) -> bool:
        return is_restricted_circulation_gtin(self.raw)


def parse_gtin(raw: str | None) -> Gtin | None:
    """Parse a raw GTIN string, returning None if absent or invalid."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return Gtin(cleaned)
    except ValueError:
        return None
