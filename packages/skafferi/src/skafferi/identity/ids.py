# SPDX-License-Identifier: Apache-2.0

"""Core opaque and typed identifiers for households, stores, and SKUs."""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, NewType

SkuId = NewType("SkuId", int)
ItemId = NewType("ItemId", int)
HouseholdId = NewType("HouseholdId", str)
StoreKey = NewType("StoreKey", str)

HOUSEHOLD_ID_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
STORE_KEY_RE: Final = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
RESERVED_STORE_KEYS: Final = frozenset({"own"})


class StoreKind(StrEnum):
    CART_STORE = "cart_store"
    RECEIPT_SOURCE = "receipt_source"
    ENRICHER = "enricher"
    FIXTURE = "fixture"


def validate_household_id(raw: str) -> HouseholdId:
    if not HOUSEHOLD_ID_RE.fullmatch(raw):
        raise ValueError(f"Invalid HouseholdId: {raw!r}")
    return HouseholdId(raw)


def validate_store_key(raw: str) -> StoreKey:
    if not STORE_KEY_RE.fullmatch(raw) or raw in RESERVED_STORE_KEYS:
        raise ValueError(f"Invalid StoreKey: {raw!r}")
    return StoreKey(raw)


@dataclass(frozen=True, slots=True)
class StoreRef:
    store_key: StoreKey
    ref: str

    def __post_init__(self) -> None:
        validate_store_key(self.store_key)
        if not self.ref or len(self.ref) > 128 or self.ref != self.ref.strip():
            raise ValueError(f"Invalid opaque store ref: {self.ref!r}")
