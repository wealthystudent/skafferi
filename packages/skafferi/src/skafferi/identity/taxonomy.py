# SPDX-License-Identifier: Apache-2.0

"""Canonical Dept and Storage enums and provider CategoryMapper protocol."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal, Protocol, runtime_checkable


class Dept(StrEnum):
    FISH = "fish"
    MEAT = "meat"
    PLANT_PROTEIN = "plant_protein"
    PRODUCE = "produce"
    DAIRY = "dairy"
    BAKERY = "bakery"
    FROZEN = "frozen"
    DRY_GOODS = "dry_goods"
    DRINKS = "drinks"
    SNACKS = "snacks"
    HOUSEHOLD = "household"
    OTHER = "other"


class Storage(StrEnum):
    AMBIENT = "ambient"
    CHILLED = "chilled"
    FROZEN = "frozen"


StorageConfidence = Literal["explicit", "inferred_from_dept"]

DEFAULT_STORAGE_BY_DEPT: Final[dict[Dept, Storage]] = {
    Dept.FISH: Storage.CHILLED,
    Dept.MEAT: Storage.CHILLED,
    Dept.PLANT_PROTEIN: Storage.CHILLED,
    Dept.PRODUCE: Storage.CHILLED,
    Dept.DAIRY: Storage.CHILLED,
    Dept.BAKERY: Storage.AMBIENT,
    Dept.FROZEN: Storage.FROZEN,
    Dept.DRY_GOODS: Storage.AMBIENT,
    Dept.DRINKS: Storage.AMBIENT,
    Dept.SNACKS: Storage.AMBIENT,
    Dept.HOUSEHOLD: Storage.AMBIENT,
    Dept.OTHER: Storage.AMBIENT,
}


@dataclass(frozen=True, slots=True)
class RawCategoryContext:
    store_key: str
    category_path: tuple[str, ...]
    classifiers: frozenset[str]
    name: str
    raw_storage_hint: str | None = None
    raw_leaf_key: str | None = None
    raw_leaf_label: str | None = None


@dataclass(frozen=True, slots=True)
class CategoryMapping:
    dept: Dept
    storage: Storage
    storage_confidence: StorageConfidence
    primary_leaf_key: str | None
    primary_leaf_label: str | None


@runtime_checkable
class CategoryMapper(Protocol):
    def map_category(self, ctx: RawCategoryContext, /) -> CategoryMapping: ...
