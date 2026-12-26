# SPDX-License-Identifier: Apache-2.0

"""Loader and frozen dataclasses for packaged synthetic fixture datasets."""

import importlib.resources
import json
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from typing import Final

from skafferi.clock import parse_utc
from skafferi.identity.money import Money
from skafferi.identity.purchases import RemovalOrigin

SYNTHETIC_40_RESOURCE: Final[str] = "synthetic_40.json"


@dataclass(frozen=True, slots=True)
class FixtureOrderLine:
    ref: str
    name_at_purchase: str
    quantity_milli: int
    gross: Money
    had_discount: bool
    category_path: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FixtureOrderRemoval:
    ref: str
    removed_quantity_milli: int
    removed_gross: Money
    origin: RemovalOrigin


@dataclass(frozen=True, slots=True)
class FixtureOrderRecipe:
    recipe_ref: str
    title_at_purchase: str | None
    provider_name: str | None


@dataclass(frozen=True, slots=True)
class FixtureOrder:
    external_ref: str
    occurred_on: date
    occurred_at: datetime
    total: Money
    lines: tuple[FixtureOrderLine, ...]
    removals: tuple[FixtureOrderRemoval, ...]
    recipes: tuple[FixtureOrderRecipe, ...]


@dataclass(frozen=True, slots=True)
class FixtureProduct:
    ref: str
    name: str
    category_path: tuple[str, ...]
    unit_price: Money
    is_organic: bool


@dataclass(frozen=True, slots=True)
class FixtureRecipeIngredient:
    ref: str
    name: str
    portion_quantity_milli: int
    unit: str
    is_basic: bool


@dataclass(frozen=True, slots=True)
class FixtureRecipe:
    ref: str
    title: str
    provider_name: str | None
    kinds: tuple[str, ...]
    ingredients: tuple[FixtureRecipeIngredient, ...]


@dataclass(frozen=True, slots=True)
class FixtureDataset:
    schema_version: int
    currency: str
    orders: tuple[FixtureOrder, ...]
    products: tuple[FixtureProduct, ...]
    recipes: tuple[FixtureRecipe, ...]


def _expect_dict(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"Expected object for {context}")
    return value


def _expect_list(value: object, context: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Expected list for {context}")
    return value


def _expect_str(value: object, context: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Expected string for {context}")
    return value


def _expect_opt_str(value: object, context: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Expected string or null for {context}")
    return value


def _expect_int(value: object, context: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected int for {context}")
    return value


def _expect_bool(value: object, context: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Expected bool for {context}")
    return value


def _expect_str_tuple(value: object, context: str) -> tuple[str, ...]:
    items = _expect_list(value, context)
    return tuple(_expect_str(item, f"{context}[{idx}]") for idx, item in enumerate(items))


def _parse_dataset(raw: object) -> FixtureDataset:
    root = _expect_dict(raw, "root")
    schema_version = _expect_int(root.get("schema_version"), "schema_version")
    if schema_version != 1:
        raise ValueError(f"Unsupported fixture schema_version: {schema_version}")
    currency = _expect_str(root.get("currency"), "currency")

    orders: list[FixtureOrder] = []
    for idx, raw_order in enumerate(_expect_list(root.get("orders"), "orders")):
        o = _expect_dict(raw_order, f"orders[{idx}]")
        lines = tuple(
            FixtureOrderLine(
                ref=_expect_str(ln_d.get("ref"), f"orders[{idx}].lines[{l_i}].ref"),
                name_at_purchase=_expect_str(
                    ln_d.get("name_at_purchase"), f"orders[{idx}].lines[{l_i}].name_at_purchase"
                ),
                quantity_milli=_expect_int(
                    ln_d.get("quantity_milli"), f"orders[{idx}].lines[{l_i}].quantity_milli"
                ),
                gross=Money(
                    _expect_int(ln_d.get("gross_minor"), f"orders[{idx}].lines[{l_i}].gross_minor"),
                    currency,
                ),
                had_discount=_expect_bool(
                    ln_d.get("had_discount"), f"orders[{idx}].lines[{l_i}].had_discount"
                ),
                category_path=_expect_str_tuple(
                    ln_d.get("category_path"), f"orders[{idx}].lines[{l_i}].category_path"
                ),
            )
            for l_i, raw_ln in enumerate(_expect_list(o.get("lines"), f"orders[{idx}].lines"))
            for ln_d in (_expect_dict(raw_ln, f"orders[{idx}].lines[{l_i}]"),)
        )
        removals = tuple(
            FixtureOrderRemoval(
                ref=_expect_str(rm_d.get("ref"), f"orders[{idx}].removals[{r_i}].ref"),
                removed_quantity_milli=_expect_int(
                    rm_d.get("removed_quantity_milli"),
                    f"orders[{idx}].removals[{r_i}].removed_quantity_milli",
                ),
                removed_gross=Money(
                    _expect_int(
                        rm_d.get("removed_gross_minor"),
                        f"orders[{idx}].removals[{r_i}].removed_gross_minor",
                    ),
                    currency,
                ),
                origin=RemovalOrigin(
                    _expect_str(rm_d.get("origin"), f"orders[{idx}].removals[{r_i}].origin")
                ),
            )
            for r_i, raw_rm in enumerate(_expect_list(o.get("removals"), f"orders[{idx}].removals"))
            for rm_d in (_expect_dict(raw_rm, f"orders[{idx}].removals[{r_i}]"),)
        )
        order_recipes = tuple(
            FixtureOrderRecipe(
                recipe_ref=_expect_str(
                    rc_d.get("recipe_ref"), f"orders[{idx}].recipes[{c_i}].recipe_ref"
                ),
                title_at_purchase=_expect_opt_str(
                    rc_d.get("title_at_purchase"),
                    f"orders[{idx}].recipes[{c_i}].title_at_purchase",
                ),
                provider_name=_expect_opt_str(
                    rc_d.get("provider_name"), f"orders[{idx}].recipes[{c_i}].provider_name"
                ),
            )
            for c_i, raw_rc in enumerate(_expect_list(o.get("recipes"), f"orders[{idx}].recipes"))
            for rc_d in (_expect_dict(raw_rc, f"orders[{idx}].recipes[{c_i}]"),)
        )
        orders.append(
            FixtureOrder(
                external_ref=_expect_str(o.get("external_ref"), f"orders[{idx}].external_ref"),
                occurred_on=date.fromisoformat(
                    _expect_str(o.get("occurred_on"), f"orders[{idx}].occurred_on")
                ),
                occurred_at=parse_utc(
                    _expect_str(o.get("occurred_at"), f"orders[{idx}].occurred_at")
                ),
                total=Money(
                    _expect_int(o.get("total_minor"), f"orders[{idx}].total_minor"),
                    currency,
                ),
                lines=lines,
                removals=removals,
                recipes=order_recipes,
            )
        )

    products: list[FixtureProduct] = []
    for idx, raw_prod in enumerate(_expect_list(root.get("products"), "products")):
        p = _expect_dict(raw_prod, f"products[{idx}]")
        products.append(
            FixtureProduct(
                ref=_expect_str(p.get("ref"), f"products[{idx}].ref"),
                name=_expect_str(p.get("name"), f"products[{idx}].name"),
                category_path=_expect_str_tuple(
                    p.get("category_path"), f"products[{idx}].category_path"
                ),
                unit_price=Money(
                    _expect_int(p.get("unit_price_minor"), f"products[{idx}].unit_price_minor"),
                    currency,
                ),
                is_organic=_expect_bool(p.get("is_organic"), f"products[{idx}].is_organic"),
            )
        )

    recipes: list[FixtureRecipe] = []
    for idx, raw_rec in enumerate(_expect_list(root.get("recipes"), "recipes")):
        r = _expect_dict(raw_rec, f"recipes[{idx}]")
        ingredients = tuple(
            FixtureRecipeIngredient(
                ref=_expect_str(ing_d.get("ref"), f"recipes[{idx}].ingredients[{i_i}].ref"),
                name=_expect_str(ing_d.get("name"), f"recipes[{idx}].ingredients[{i_i}].name"),
                portion_quantity_milli=_expect_int(
                    ing_d.get("portion_quantity_milli"),
                    f"recipes[{idx}].ingredients[{i_i}].portion_quantity_milli",
                ),
                unit=_expect_str(ing_d.get("unit"), f"recipes[{idx}].ingredients[{i_i}].unit"),
                is_basic=_expect_bool(
                    ing_d.get("is_basic"), f"recipes[{idx}].ingredients[{i_i}].is_basic"
                ),
            )
            for i_i, raw_ing in enumerate(
                _expect_list(r.get("ingredients"), f"recipes[{idx}].ingredients")
            )
            for ing_d in (_expect_dict(raw_ing, f"recipes[{idx}].ingredients[{i_i}]"),)
        )
        recipes.append(
            FixtureRecipe(
                ref=_expect_str(r.get("ref"), f"recipes[{idx}].ref"),
                title=_expect_str(r.get("title"), f"recipes[{idx}].title"),
                provider_name=_expect_opt_str(
                    r.get("provider_name"), f"recipes[{idx}].provider_name"
                ),
                kinds=_expect_str_tuple(r.get("kinds"), f"recipes[{idx}].kinds"),
                ingredients=ingredients,
            )
        )

    return FixtureDataset(
        schema_version=schema_version,
        currency=currency,
        orders=tuple(orders),
        products=tuple(products),
        recipes=tuple(recipes),
    )


@lru_cache(maxsize=1)
def load_synthetic_40() -> FixtureDataset:
    """Load the packaged 40-order synthetic fixture dataset (see data/PROVENANCE.md)."""
    resource = importlib.resources.files("skafferi_fixture.data").joinpath(SYNTHETIC_40_RESOURCE)
    raw = json.loads(resource.read_text(encoding="utf-8"))
    return _parse_dataset(raw)
