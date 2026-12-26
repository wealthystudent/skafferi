# SPDX-License-Identifier: Apache-2.0

"""Data-driven Oda Norwegian category-to-(Dept, Storage) mapper (Spec 04 §3.1)."""

import importlib.resources
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from skafferi.identity.taxonomy import (
    DEFAULT_STORAGE_BY_DEPT,
    CategoryMapping,
    Dept,
    RawCategoryContext,
    Storage,
    StorageConfidence,
)


@dataclass(frozen=True, slots=True)
class SelectedOdaCategory:
    """Deterministically chosen primary leaf category from Oda's multi-tree payload."""

    leaf_key: str
    leaf_label: str | None
    category_path: tuple[str, ...]


def _load_category_tables() -> tuple[frozenset[str], dict[str, Dept], frozenset[str]]:
    raw_text = (
        importlib.resources.files("skafferi_oda.data")
        .joinpath("categories.toml")
        .read_text(encoding="utf-8")
    )
    parsed = tomllib.loads(raw_text)

    merch_raw = parsed.get("merchandising_trees", {})
    merch_names = merch_raw.get("names", []) if isinstance(merch_raw, dict) else []
    merchandising = frozenset(str(name).strip().casefold() for name in merch_names if name)

    roots_raw = parsed.get("root_to_dept", {})
    root_to_dept: dict[str, Dept] = {}
    if isinstance(roots_raw, dict):
        for key, val in roots_raw.items():
            root_to_dept[str(key).strip().casefold()] = Dept(str(val).strip())

    chilled_raw = parsed.get("chilled_leaves", {})
    chilled_names = chilled_raw.get("names", []) if isinstance(chilled_raw, dict) else []
    chilled_leaves = frozenset(str(name).strip().casefold() for name in chilled_names if name)

    return merchandising, root_to_dept, chilled_leaves


_MERCHANDISING_TREES, _ROOT_TO_DEPT, _CHILLED_LEAVES = _load_category_tables()

ODA_MERCHANDISING_TREES: Final[frozenset[str]] = _MERCHANDISING_TREES


def select_primary_category(categories: Sequence[object]) -> SelectedOdaCategory:
    """Select the primary non-merchandising leaf from Oda product `categories[]`.

    Deterministic ranking: ``(is_non_merchandising, len(parents), -position)``.
    Products with zero categories receive ``leaf_key = "0"`` so backfill never
    re-queries them (Spec 00 §2.3, Spec 04 §3.1).
    """
    best_rank: tuple[int, int, int] | None = None
    best: SelectedOdaCategory | None = None

    for position, raw_cat in enumerate(categories):
        if not isinstance(raw_cat, Mapping):
            continue
        raw_id = raw_cat.get("id")
        if raw_id is None or isinstance(raw_id, bool):
            continue
        leaf_key = str(raw_id).strip()
        if not leaf_key:
            continue

        leaf_name = str(raw_cat.get("name") or "").strip()
        parents_raw = raw_cat.get("parents")
        parent_names: list[str] = []
        if isinstance(parents_raw, Sequence) and not isinstance(parents_raw, (str, bytes)):
            for parent in parents_raw:
                if isinstance(parent, Mapping):
                    pname = str(parent.get("name") or "").strip()
                    if pname:
                        parent_names.append(pname)

        path = (*parent_names, leaf_name) if leaf_name else tuple(parent_names)
        root_name = path[0].casefold() if path else ""
        is_non_merch = 0 if root_name in _MERCHANDISING_TREES else 1
        rank = (is_non_merch, len(parent_names), -position)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best = SelectedOdaCategory(
                leaf_key=leaf_key,
                leaf_label=leaf_name or None,
                category_path=path,
            )

    if best is None:
        return SelectedOdaCategory(leaf_key="0", leaf_label=None, category_path=())
    return best


class OdaCategoryMapper:
    """Pure, deterministic, total CategoryMapper for Oda Norwegian categories."""

    def map_category(self, ctx: RawCategoryContext, /) -> CategoryMapping:
        non_merch: list[str] = []
        dept = Dept.OTHER

        for segment in ctx.category_path:
            cleaned = segment.strip()
            if not cleaned:
                continue
            lowered = cleaned.casefold()
            if lowered in _MERCHANDISING_TREES:
                continue
            non_merch.append(cleaned)
            if dept is Dept.OTHER and lowered in _ROOT_TO_DEPT:
                dept = _ROOT_TO_DEPT[lowered]

        classifiers_lower = {c.strip().casefold() for c in ctx.classifiers if c.strip()}
        raw_hint = ctx.raw_storage_hint.strip().casefold() if ctx.raw_storage_hint else None

        storage: Storage
        confidence: StorageConfidence
        if "frysevare" in classifiers_lower or raw_hint == "frozen":
            storage = Storage.FROZEN
            confidence = "explicit"
        elif "kjølevare" in classifiers_lower or raw_hint == "chilled":
            storage = Storage.CHILLED
            confidence = "explicit"
        elif any(seg.casefold() in _CHILLED_LEAVES for seg in non_merch):
            storage = Storage.CHILLED
            confidence = "inferred_from_dept"
        else:
            storage = DEFAULT_STORAGE_BY_DEPT[dept]
            confidence = "inferred_from_dept"

        leaf_label: str | None
        if ctx.raw_leaf_label is not None and ctx.raw_leaf_label.strip():
            leaf_label = ctx.raw_leaf_label.strip()
        elif non_merch:
            leaf_label = non_merch[-1]
        elif ctx.category_path:
            fallback_cleaned = [s.strip() for s in ctx.category_path if s.strip()]
            leaf_label = fallback_cleaned[-1] if fallback_cleaned else None
        else:
            leaf_label = None

        leaf_key: str | None
        if ctx.raw_leaf_key is not None and ctx.raw_leaf_key.strip():
            leaf_key = ctx.raw_leaf_key.strip()
        else:
            leaf_key = leaf_label.casefold().replace(" ", "_") if leaf_label is not None else "0"

        return CategoryMapping(
            dept=dept,
            storage=storage,
            storage_confidence=confidence,
            primary_leaf_key=leaf_key,
            primary_leaf_label=leaf_label,
        )
