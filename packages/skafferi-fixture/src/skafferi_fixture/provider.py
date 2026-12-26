# SPDX-License-Identifier: Apache-2.0

"""Offline in-memory fixture provider implementing all skafferi store protocols."""

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal
from zoneinfo import ZoneInfo

from skafferi.clock import Clock
from skafferi.identity.ids import StoreKey, StoreKind
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseStatus
from skafferi.identity.quantity import Dimension, parse_quantity
from skafferi.identity.taxonomy import (
    DEFAULT_STORAGE_BY_DEPT,
    CategoryMapping,
    Dept,
    RawCategoryContext,
    Storage,
    StorageConfidence,
)
from skafferi.providers.context import ProviderContext, ProviderHandle
from skafferi.providers.errors import ProviderTransientError
from skafferi.providers.models import (
    AmendableItem,
    AmendResult,
    CapabilityProbeResult,
    CartLineTarget,
    ProviderCart,
    ProviderCartGroup,
    ProviderCartLine,
    ProviderDeliveryAddress,
    ProviderDinnerPage,
    ProviderProduct,
    ProviderPurchaseDetail,
    ProviderPurchaseLine,
    ProviderPurchaseRecipe,
    ProviderPurchaseRemoval,
    ProviderPurchaseSummary,
    ProviderRecipe,
    ProviderRecipeIngredient,
    ProviderRecipeSummary,
    ProviderSlot,
    ProviderSlotPicker,
    ProviderSlotReservation,
)
from skafferi.providers.protocols import ProviderCapability, StoreDescriptor
from skafferi.providers.registry import PROVIDER_API_VERSION
from skafferi.transport.errors import WafChallengeError
from skafferi_fixture.dataset import (
    FixtureDataset,
    FixtureOrder,
    FixtureProduct,
    FixtureRecipe,
    load_synthetic_40,
)
from skafferi_fixture.faults import FaultConfig

FIXTURE_PACK_UNITS: Final[Mapping[str, tuple[Dimension, int]]] = MappingProxyType(
    {
        "bunt": (Dimension.COUNT, 1_000),
        "brett": (Dimension.COUNT, 1_000),
        "rull": (Dimension.COUNT, 1_000),
        "nett": (Dimension.COUNT, 1_000),
        "pose": (Dimension.COUNT, 1_000),
        "boks": (Dimension.COUNT, 1_000),
        "glass": (Dimension.COUNT, 1_000),
        "flaske": (Dimension.COUNT, 1_000),
        "eske": (Dimension.COUNT, 1_000),
        "beger": (Dimension.COUNT, 1_000),
        "kartong": (Dimension.COUNT, 1_000),
    }
)

_ROOT_CATEGORY_TO_DEPT: Final[dict[str, Dept]] = {
    "fisk og sjømat": Dept.FISH,
    "kylling og kjøtt": Dept.MEAT,
    "plantebasert": Dept.PLANT_PROTEIN,
    "frukt og grønt": Dept.PRODUCE,
    "meieri, ost og egg": Dept.DAIRY,
    "pålegg": Dept.DAIRY,
    "bakeri og konditori": Dept.BAKERY,
    "frossent": Dept.FROZEN,
    "tørrvarer": Dept.DRY_GOODS,
    "bakevarer og matlaging": Dept.DRY_GOODS,
    "bakeingredienser": Dept.DRY_GOODS,
    "frokostblandinger og müsli": Dept.DRY_GOODS,
    "middager og tilbehør": Dept.DRY_GOODS,
    "drikke": Dept.DRINKS,
    "snacks og godteri": Dept.SNACKS,
    "sjokolade, snacks og godteri": Dept.SNACKS,
    "iskrem, dessert og kjeks": Dept.SNACKS,
    "hus og hjem": Dept.HOUSEHOLD,
    "personlig pleie": Dept.HOUSEHOLD,
    "hygiene og skjønnhet": Dept.HOUSEHOLD,
    "baby og barn": Dept.HOUSEHOLD,
    "blomster og planter": Dept.HOUSEHOLD,
    "dyr": Dept.HOUSEHOLD,
}

_MERCHANDISING_TREES: Final[frozenset[str]] = frozenset(
    {
        "økologisk hos oda",
        "faste kupp",
        "mathall",
        "trening",
        "restauranter",
        "legemidler og helsekost",
        "andre produkter",
    }
)

FIXTURE_DESCRIPTOR: Final[StoreDescriptor] = StoreDescriptor(
    store_key=StoreKey("fixture"),
    kind=StoreKind.FIXTURE,
    display_name="Fixture Store",
    currency="NOK",
    country_code="NO",
    locale="nb",
    capabilities=frozenset(
        {
            ProviderCapability.CATALOG,
            ProviderCapability.HISTORY,
            ProviderCapability.CART,
            ProviderCapability.RECIPE_CART_GROUPS,
            ProviderCapability.RECIPES,
            ProviderCapability.DINNER_PAGES,
            ProviderCapability.SLOTS,
            ProviderCapability.POST_CHECKOUT_AMEND,
        }
    ),
    image_hosts=frozenset(),
    link_hosts=frozenset(),
    cart_url=None,
    forbidden_paths=(),
    pack_units=FIXTURE_PACK_UNITS,
)


class FixtureCategoryMapper:
    """Pure deterministic Norwegian category mapper for the offline fixture store."""

    def map_category(self, ctx: RawCategoryContext, /) -> CategoryMapping:
        dept = Dept.OTHER
        non_merch: list[str] = []
        for entry in ctx.category_path:
            lowered = entry.strip().casefold()
            if lowered in _MERCHANDISING_TREES:
                continue
            non_merch.append(entry)
            if dept is Dept.OTHER and lowered in _ROOT_CATEGORY_TO_DEPT:
                dept = _ROOT_CATEGORY_TO_DEPT[lowered]

        classifiers_lower = {c.strip().casefold() for c in ctx.classifiers}
        raw_hint = ctx.raw_storage_hint.strip().casefold() if ctx.raw_storage_hint else None

        storage: Storage
        confidence: StorageConfidence
        if "frysevare" in classifiers_lower or raw_hint == "frozen":
            storage = Storage.FROZEN
            confidence = "explicit"
        elif "kjølevare" in classifiers_lower or raw_hint == "chilled":
            storage = Storage.CHILLED
            confidence = "explicit"
        else:
            storage = DEFAULT_STORAGE_BY_DEPT[dept]
            confidence = "inferred_from_dept"

        leaf_label: str | None = None
        if non_merch:
            leaf_label = non_merch[-1]
        elif ctx.category_path:
            leaf_label = ctx.category_path[-1]
        leaf_key = leaf_label.casefold().replace(" ", "_") if leaf_label is not None else None

        return CategoryMapping(
            dept=dept,
            storage=storage,
            storage_confidence=confidence,
            primary_leaf_key=leaf_key,
            primary_leaf_label=leaf_label,
        )


def _to_provider_product(
    product: FixtureProduct,
    *,
    available: bool,
    observed_at: datetime,
    alternative_refs: tuple[str, ...] = (),
) -> ProviderProduct:
    return ProviderProduct(
        ref=product.ref,
        name=product.name,
        brand=None,
        gtin=None,
        category_path=product.category_path,
        classifiers=frozenset(),
        is_organic=product.is_organic,
        quantity=parse_quantity(product.name, extra_units=FIXTURE_PACK_UNITS),
        unit_price=product.unit_price,
        is_discounted=False,
        available=available,
        generic_name=None,
        image_url=None,
        alternative_refs=alternative_refs,
        allergens=(),
        observed_at=observed_at,
    )


class FixtureCatalog:
    """In-memory Catalog implementation backed by FixtureDataset."""

    def __init__(
        self,
        products: Mapping[str, FixtureProduct],
        *,
        clock: Clock,
        faults: FaultConfig,
    ) -> None:
        self._products = dict(products)
        self._clock = clock
        self._faults = faults

    async def get_product(self, ref: str, /) -> ProviderProduct | None:
        now = self._clock.now()
        self._faults.check("get_product", now=now)
        prod = self._products.get(ref)
        if prod is None:
            return None
        return _to_provider_product(
            prod,
            available=ref not in self._faults.sold_out_refs,
            observed_at=now,
        )

    async def search_products(
        self, query: str, /, *, limit: int = 20
    ) -> tuple[ProviderProduct, ...]:
        now = self._clock.now()
        self._faults.check("search_products", now=now)
        needle = query.strip().casefold()
        cap = max(0, limit)
        if cap == 0:
            return ()
        matches: list[ProviderProduct] = []
        for ref in sorted(self._products):
            prod = self._products[ref]
            haystack = " ".join((prod.ref, prod.name, *prod.category_path)).casefold()
            if not needle or needle in haystack:
                matches.append(
                    _to_provider_product(
                        prod,
                        available=ref not in self._faults.sold_out_refs,
                        observed_at=now,
                    )
                )
                if len(matches) >= cap:
                    break
        return tuple(matches)

    async def get_alternatives(self, ref: str, /) -> tuple[ProviderProduct, ...]:
        now = self._clock.now()
        self._faults.check("get_alternatives", now=now)
        target = self._products.get(ref)
        if target is None or not target.category_path:
            return ()
        root_cat = target.category_path[0]
        alts: list[ProviderProduct] = []
        for cand_ref in sorted(self._products):
            if cand_ref == ref or cand_ref in self._faults.sold_out_refs:
                continue
            cand = self._products[cand_ref]
            if root_cat in cand.category_path:
                alts.append(
                    _to_provider_product(
                        cand,
                        available=True,
                        observed_at=now,
                    )
                )
                if len(alts) >= 5:
                    break
        return tuple(alts)


class FixtureHistory:
    """In-memory History implementation backed by FixtureDataset."""

    def __init__(
        self,
        orders: Sequence[FixtureOrder],
        *,
        currency: str,
        clock: Clock,
        faults: FaultConfig,
    ) -> None:
        self._orders: dict[str, FixtureOrder] = {o.external_ref: o for o in orders}
        self._ordered_refs: tuple[str, ...] = tuple(o.external_ref for o in orders)
        self._currency = currency
        self._clock = clock
        self._faults = faults

    async def list_purchases(
        self, *, since: date | None = None, max_pages: int = 50
    ) -> tuple[ProviderPurchaseSummary, ...]:
        now = self._clock.now()
        self._faults.check("list_purchases", now=now)
        if max_pages <= 0:
            return ()
        result: list[ProviderPurchaseSummary] = []
        # Newest-first pagination capped by max_pages (100 orders/page matches typical store APIs).
        max_items = max_pages * 100
        for ext_ref in reversed(self._ordered_refs):
            order = self._orders[ext_ref]
            if since is not None and order.occurred_on < since:
                continue
            result.append(
                ProviderPurchaseSummary(
                    external_ref=order.external_ref,
                    kind_hint=None,
                    status=PurchaseStatus.SETTLED,
                    occurred_on=order.occurred_on,
                    occurred_at=order.occurred_at,
                    total=order.total,
                    location_ref="",
                )
            )
            if len(result) >= max_items:
                break
        return tuple(result)

    async def get_purchase(self, external_ref: str, /) -> ProviderPurchaseDetail | None:
        now = self._clock.now()
        self._faults.check("get_purchase", now=now)
        order = self._orders.get(external_ref)
        if order is None:
            return None
        cutoff_at: datetime | None
        if external_ref in self._faults.unparseable_cutoff_orders:
            cutoff_at = None
        else:
            cutoff_at = order.occurred_at - timedelta(hours=12)
        lines = tuple(
            ProviderPurchaseLine(
                ref=ln.ref,
                name_at_purchase=ln.name_at_purchase,
                quantity_milli=ln.quantity_milli,
                gross=ln.gross,
                had_discount=ln.had_discount,
            )
            for ln in order.lines
        )
        removals = tuple(
            ProviderPurchaseRemoval(
                ref=rm.ref,
                removed_quantity_milli=rm.removed_quantity_milli,
                removed_gross=rm.removed_gross,
            )
            for rm in order.removals
        )
        recipes = tuple(
            ProviderPurchaseRecipe(
                recipe_ref=rc.recipe_ref,
                title_at_purchase=rc.title_at_purchase,
                provider_name=rc.provider_name,
            )
            for rc in order.recipes
        )
        return ProviderPurchaseDetail(
            external_ref=order.external_ref,
            kind_hint=None,
            status=PurchaseStatus.SETTLED,
            ordered_at=order.occurred_at - timedelta(days=1),
            occurred_on=order.occurred_on,
            occurred_at=order.occurred_at,
            cutoff_at=cutoff_at,
            total=order.total,
            delivery_fee=Money.zero(self._currency),
            lines=lines,
            removals=removals,
            recipes=recipes,
            fetched_at=now,
            location_ref="",
        )


@dataclass(slots=True)
class _MutableCartGroup:
    group_kind: Literal["recipe", "dinner_list"]
    group_ref: str
    title: str
    portions: Decimal | None = None
    lines: dict[str, int] = field(default_factory=dict)


class FixtureCart:
    """In-memory absolute-quantity Cart with recipe/dinner-list groups and fault hooks."""

    def __init__(
        self,
        products: Mapping[str, FixtureProduct],
        recipes: Mapping[str, FixtureRecipe],
        *,
        currency: str,
        clock: Clock,
        faults: FaultConfig,
        delivery_fee: Money | None = None,
        state_path: Path | None = None,
    ) -> None:
        self._products = products
        self._recipes = recipes
        self._currency = currency
        self._clock = clock
        self._faults = faults
        self._delivery_fee = delivery_fee if delivery_fee is not None else Money(4900, currency)
        self._state_path = state_path
        self._loose: dict[str, int] = {}
        self._groups: dict[tuple[Literal["recipe", "dinner_list"], str], _MutableCartGroup] = {}
        self._load_state()

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        raw_loose = raw.get("loose")
        loose: dict[str, int] = (
            {
                ref: qty
                for ref, qty in raw_loose.items()
                if isinstance(ref, str)
                and isinstance(qty, int)
                and not isinstance(qty, bool)
                and qty > 0
            }
            if isinstance(raw_loose, dict)
            else {}
        )
        groups: dict[tuple[Literal["recipe", "dinner_list"], str], _MutableCartGroup] = {}
        raw_groups = raw.get("groups")
        if isinstance(raw_groups, list):
            for item in raw_groups:
                if not isinstance(item, dict):
                    continue
                gkind = item.get("group_kind")
                gref = item.get("group_ref")
                if gkind not in ("recipe", "dinner_list") or not isinstance(gref, str):
                    continue
                kind_lit: Literal["recipe", "dinner_list"] = (
                    "recipe" if gkind == "recipe" else "dinner_list"
                )
                raw_portions = item.get("portions")
                portions = Decimal(raw_portions) if isinstance(raw_portions, str) else None
                raw_lines = item.get("lines")
                lines: dict[str, int] = (
                    {
                        ref: qty
                        for ref, qty in raw_lines.items()
                        if isinstance(ref, str)
                        and isinstance(qty, int)
                        and not isinstance(qty, bool)
                        and qty > 0
                    }
                    if isinstance(raw_lines, dict)
                    else {}
                )
                if lines:
                    groups[(kind_lit, gref)] = _MutableCartGroup(
                        group_kind=kind_lit,
                        group_ref=gref,
                        title=self._group_title(kind_lit, gref),
                        portions=portions,
                        lines=lines,
                    )
        self._loose = loose
        self._groups = groups

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "loose": dict(sorted(self._loose.items())),
            "groups": [
                {
                    "group_kind": grp.group_kind,
                    "group_ref": grp.group_ref,
                    "portions": str(grp.portions) if grp.portions is not None else None,
                    "lines": dict(sorted(grp.lines.items())),
                }
                for _key, grp in sorted(self._groups.items())
                if grp.lines
            ],
        }
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, sort_keys=True)
                fh.write("\n")
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, self._state_path)

    def _product_meta(self, ref: str) -> tuple[str, Money | None]:
        prod = self._products.get(ref)
        if prod is None:
            return f"SKU {ref}", None
        return prod.name, prod.unit_price

    def _group_title(self, group_kind: Literal["recipe", "dinner_list"], group_ref: str) -> str:
        if group_kind == "recipe":
            rec = self._recipes.get(group_ref)
            if rec is not None:
                return rec.title
        return group_ref

    def _build_cart(self, now: datetime) -> ProviderCart:
        if self._faults.anonymous_empty_cart:
            return ProviderCart(
                lines=(),
                groups=(),
                delivery_fee=None,
                currency=self._currency,
                fetched_at=now,
            )

        totals: dict[str, int] = dict(self._loose)
        groups: list[ProviderCartGroup] = []
        for key in sorted(self._groups):
            grp = self._groups[key]
            grp_lines: list[ProviderCartLine] = []
            for ref in sorted(grp.lines):
                qty = grp.lines[ref]
                if qty <= 0:
                    continue
                totals[ref] = totals.get(ref, 0) + qty
                name, unit_price = self._product_meta(ref)
                grp_lines.append(
                    ProviderCartLine(
                        ref=ref,
                        name=name,
                        quantity_milli=qty,
                        unit_price=unit_price,
                        from_recipe_ref=grp.group_ref if grp.group_kind == "recipe" else None,
                        from_list_ref=grp.group_ref if grp.group_kind == "dinner_list" else None,
                    )
                )
            if grp_lines:
                groups.append(
                    ProviderCartGroup(
                        group_kind=grp.group_kind,
                        group_ref=grp.group_ref,
                        title=grp.title,
                        portions=grp.portions,
                        lines=tuple(grp_lines),
                    )
                )

        flat_lines: list[ProviderCartLine] = []
        for ref in sorted(totals):
            qty = totals[ref]
            if qty <= 0:
                continue
            name, unit_price = self._product_meta(ref)
            flat_lines.append(
                ProviderCartLine(
                    ref=ref,
                    name=name,
                    quantity_milli=qty,
                    unit_price=unit_price,
                )
            )

        return ProviderCart(
            lines=tuple(flat_lines),
            groups=tuple(groups),
            delivery_fee=self._delivery_fee if flat_lines else None,
            currency=self._currency,
            fetched_at=now,
        )

    @staticmethod
    def _validate_target_qty(qty: int) -> None:
        if isinstance(qty, bool) or qty < 0:
            raise ValueError(f"target_quantity_milli must be int >= 0, got {qty!r}")

    def _apply_target(self, target: CartLineTarget) -> None:
        self._validate_target_qty(target.target_quantity_milli)
        ref = target.ref
        qty = target.target_quantity_milli

        if target.from_recipe_ref is not None and target.from_list_ref is not None:
            raise ValueError("Cannot specify both from_recipe_ref and from_list_ref")

        if target.from_recipe_ref is not None:
            key: tuple[Literal["recipe", "dinner_list"], str] = (
                "recipe",
                target.from_recipe_ref,
            )
            self._set_group_line(key, ref, qty, portions=target.from_recipe_portions)
            return

        if target.from_list_ref is not None:
            key = ("dinner_list", target.from_list_ref)
            self._set_group_line(key, ref, qty, portions=None)
            return

        # Slot-keyed absolute semantics: loose targets govern only the ungrouped slot.
        if qty > 0:
            self._loose[ref] = qty
        else:
            self._loose.pop(ref, None)

    def _set_group_line(
        self,
        key: tuple[Literal["recipe", "dinner_list"], str],
        ref: str,
        qty: int,
        *,
        portions: Decimal | None,
    ) -> None:
        group_kind, group_ref = key
        if qty == 0:
            if group_kind == "recipe" and group_ref in self._faults.stuck_grouped_recipe_refs:
                return
            grp = self._groups.get(key)
            if grp is not None:
                grp.lines.pop(ref, None)
                if not grp.lines:
                    del self._groups[key]
            return
        grp = self._groups.get(key)
        if grp is None:
            grp = _MutableCartGroup(
                group_kind=group_kind,
                group_ref=group_ref,
                title=self._group_title(group_kind, group_ref),
                portions=portions,
            )
            self._groups[key] = grp
        elif portions is not None:
            grp.portions = portions
        grp.lines[ref] = qty

    async def read_cart(self) -> ProviderCart:
        now = self._clock.now()
        self._faults.check("read_cart", now=now)
        self._load_state()
        return self._build_cart(now)

    async def set_line(
        self,
        ref: str,
        /,
        *,
        target_quantity_milli: int,
        from_recipe_ref: str | None = None,
        from_recipe_portions: Decimal | None = None,
        from_list_ref: str | None = None,
    ) -> ProviderCart:
        now = self._clock.now()
        self._faults.check("set_line", now=now)
        self._load_state()
        target = CartLineTarget(
            ref=ref,
            target_quantity_milli=target_quantity_milli,
            from_recipe_ref=from_recipe_ref,
            from_recipe_portions=from_recipe_portions,
            from_list_ref=from_list_ref,
        )
        self._apply_target(target)
        self._save_state()
        return self._build_cart(now)

    async def set_lines(self, targets: Sequence[CartLineTarget], /) -> ProviderCart:
        now = self._clock.now()
        self._faults.check("set_lines", now=now)
        self._load_state()
        for target in targets:
            self._validate_target_qty(target.target_quantity_milli)
            if target.from_recipe_ref is not None and target.from_list_ref is not None:
                raise ValueError("Cannot specify both from_recipe_ref and from_list_ref")
        fail_after = self._faults.partial_write_fail_after
        for idx, target in enumerate(targets):
            if fail_after is not None and idx >= fail_after:
                self._save_state()
                raise ProviderTransientError(
                    f"Injected partial write failure after {idx} cart targets"
                )
            self._apply_target(target)
        self._save_state()
        return self._build_cart(now)

    async def remove_recipe_group(self, recipe_ref: str, /) -> ProviderCart:
        now = self._clock.now()
        self._faults.check("remove_recipe_group", now=now)
        self._load_state()
        self._groups.pop(("recipe", recipe_ref), None)
        self._save_state()
        return self._build_cart(now)


class FixtureRecipes:
    """In-memory Recipes implementation backed by FixtureDataset."""

    def __init__(
        self,
        recipes: Mapping[str, FixtureRecipe],
        *,
        clock: Clock,
        faults: FaultConfig,
    ) -> None:
        self._recipes = dict(recipes)
        self._clock = clock
        self._faults = faults

    async def get_recipe(self, ref: str, /) -> ProviderRecipe | None:
        now = self._clock.now()
        self._faults.check("get_recipe", now=now)
        rec = self._recipes.get(ref)
        if rec is None:
            return None
        ingredients = tuple(
            ProviderRecipeIngredient(
                ref=ing.ref,
                name=ing.name,
                portion_quantity_milli=ing.portion_quantity_milli,
                is_basic=ing.is_basic,
                display_amount=ing.unit,
                group_label=None,
            )
            for ing in rec.ingredients
        )
        return ProviderRecipe(
            ref=rec.ref,
            title=rec.title,
            url=None,
            provider_name=rec.provider_name,
            prep_minutes=30,
            default_portions=Decimal("4"),
            difficulty="enkel",
            lead=None,
            ingredients=ingredients,
            steps=(),
            tips=(),
            image_url=None,
            discontinued=False,
        )

    async def search_recipes(
        self, query: str, /, *, limit: int = 20
    ) -> tuple[ProviderRecipeSummary, ...]:
        now = self._clock.now()
        self._faults.check("search_recipes", now=now)
        needle = query.strip().casefold()
        cap = max(0, limit)
        if cap == 0:
            return ()
        results: list[ProviderRecipeSummary] = []
        for ref in sorted(self._recipes):
            rec = self._recipes[ref]
            haystack = " ".join(
                (rec.ref, rec.title, rec.provider_name or "", *rec.kinds)
            ).casefold()
            if not needle or needle in haystack:
                results.append(
                    ProviderRecipeSummary(
                        ref=rec.ref,
                        title=rec.title,
                        url=None,
                        provider_name=rec.provider_name,
                        prep_minutes=30,
                        image_url=None,
                    )
                )
                if len(results) >= cap:
                    break
        return tuple(results)


class FixtureDinnerPages:
    """In-memory DinnerPages CRUD implementation with deterministic capability probes."""

    def __init__(self, *, clock: Clock, faults: FaultConfig) -> None:
        self._clock = clock
        self._faults = faults
        self._pages: dict[str, ProviderDinnerPage] = {}
        self._uploaded_images: dict[str, str] = {}
        self._next_id = 1

    async def list_pages(self) -> tuple[ProviderDinnerPage, ...]:
        self._faults.check("list_pages", now=self._clock.now())
        return tuple(self._pages[key] for key in sorted(self._pages))

    async def get_page(self, list_ref: str, /) -> ProviderDinnerPage | None:
        self._faults.check("get_page", now=self._clock.now())
        return self._pages.get(list_ref)

    async def create_page(
        self, *, title: str, description: str, products: Mapping[str, int]
    ) -> ProviderDinnerPage:
        self._faults.check("create_page", now=self._clock.now())
        list_ref = f"fixture_list_{self._next_id}"
        self._next_id += 1
        clean_products = {k: int(v) for k, v in sorted(products.items()) if int(v) > 0}
        page = ProviderDinnerPage(
            list_ref=list_ref,
            title=title,
            description=description,
            products=clean_products,
            url=None,
        )
        self._pages[list_ref] = page
        return page

    async def update_page_text(
        self, list_ref: str, /, *, title: str, description: str
    ) -> ProviderDinnerPage:
        self._faults.check("update_page_text", now=self._clock.now())
        existing = self._pages.get(list_ref)
        if existing is None:
            raise KeyError(f"Unknown dinner page: {list_ref!r}")
        updated = ProviderDinnerPage(
            list_ref=existing.list_ref,
            title=title,
            description=description,
            products=dict(existing.products),
            url=existing.url,
        )
        self._pages[list_ref] = updated
        return updated

    async def set_page_products(
        self, list_ref: str, /, *, products: Mapping[str, int]
    ) -> ProviderDinnerPage:
        self._faults.check("set_page_products", now=self._clock.now())
        existing = self._pages.get(list_ref)
        if existing is None:
            raise KeyError(f"Unknown dinner page: {list_ref!r}")
        clean_products = {k: int(v) for k, v in sorted(products.items()) if int(v) > 0}
        updated = ProviderDinnerPage(
            list_ref=existing.list_ref,
            title=existing.title,
            description=existing.description,
            products=clean_products,
            url=existing.url,
        )
        self._pages[list_ref] = updated
        return updated

    async def upload_page_image(self, list_ref: str, /, *, source_image_url: str) -> bool:
        self._faults.check("upload_page_image", now=self._clock.now())
        if list_ref not in self._pages or not source_image_url.strip():
            return False
        self._uploaded_images[list_ref] = source_image_url
        return True

    async def delete_page(self, list_ref: str, /) -> None:
        self._faults.check("delete_page", now=self._clock.now())
        self._pages.pop(list_ref, None)
        self._uploaded_images.pop(list_ref, None)

    async def probe_capabilities(self) -> tuple[CapabilityProbeResult, ...]:
        now = self._clock.now()
        self._faults.check("probe_capabilities", now=now)
        return (
            CapabilityProbeResult(
                capability="dinner_lists",
                ok=True,
                detail={"provider": "fixture"},
                checked_at=now,
            ),
            CapabilityProbeResult(
                capability="dinner_cart_groups",
                ok=True,
                detail={"provider": "fixture"},
                checked_at=now,
            ),
        )


class FixtureSlots:
    """In-memory Slots implementation requiring explicit address_ref."""

    PRIMARY_ADDRESS_REF: Final[str] = "fixture_addr_primary"

    def __init__(
        self,
        *,
        currency: str,
        timezone: ZoneInfo,
        clock: Clock,
        faults: FaultConfig,
    ) -> None:
        self._currency = currency
        self._timezone = timezone
        self._clock = clock
        self._faults = faults
        self._addresses: tuple[ProviderDeliveryAddress, ...] = (
            ProviderDeliveryAddress(
                address_ref=self.PRIMARY_ADDRESS_REF,
                is_primary=True,
                is_delivery_available=True,
            ),
        )
        self._reserved_slot_ref: str | None = None
        self._unattended_selected: bool | None = None

    def _build_slots(self, now: datetime) -> tuple[ProviderSlot, ...]:
        local_today = now.astimezone(self._timezone).date()
        slots: list[ProviderSlot] = []
        windows: tuple[tuple[str, int, int, int, bool], ...] = (
            ("morning", 7, 10, 4900, True),
            ("afternoon", 16, 19, 6900, False),
        )
        for day_offset in range(1, 8):
            slot_day = local_today + timedelta(days=day_offset)
            for label, start_h, end_h, price_minor, is_cheapest in windows:
                slot_ref = f"fixture_slot_{slot_day.isoformat()}_{label}"
                starts_local = datetime(
                    slot_day.year,
                    slot_day.month,
                    slot_day.day,
                    start_h,
                    0,
                    tzinfo=self._timezone,
                )
                ends_local = datetime(
                    slot_day.year,
                    slot_day.month,
                    slot_day.day,
                    end_h,
                    0,
                    tzinfo=self._timezone,
                )
                starts_utc = starts_local.astimezone(UTC)
                ends_utc = ends_local.astimezone(UTC)
                cutoff_utc = starts_utc - timedelta(hours=12)
                slots.append(
                    ProviderSlot(
                        slot_ref=slot_ref,
                        starts_at=starts_utc,
                        ends_at=ends_utc,
                        cutoff_at=cutoff_utc,
                        price=Money(price_minor, self._currency),
                        is_full=False,
                        is_unavailable=False,
                        is_cheapest=is_cheapest,
                        is_selected=(slot_ref == self._reserved_slot_ref),
                        route_group=label,
                    )
                )
        return tuple(slots)

    async def list_slots(self) -> ProviderSlotPicker:
        now = self._clock.now()
        self._faults.check("list_slots", now=now)
        return ProviderSlotPicker(
            slots=self._build_slots(now),
            addresses=self._addresses,
            unattended_available=True,
            is_unattended_selected=self._unattended_selected,
            currency=self._currency,
            fetched_at=now,
        )

    async def reserve_slot(
        self, *, slot_ref: str, address_ref: str, unattended: bool
    ) -> ProviderSlotReservation:
        now = self._clock.now()
        self._faults.check("reserve_slot", now=now)
        valid_addresses = {addr.address_ref for addr in self._addresses}
        if not address_ref or address_ref not in valid_addresses:
            raise ValueError(f"Explicit known address_ref required, got {address_ref!r}")
        slots = self._build_slots(now)
        slot_by_ref = {s.slot_ref: s for s in slots}
        chosen = slot_by_ref.get(slot_ref)
        if chosen is None or chosen.is_full or chosen.is_unavailable:
            raise ValueError(f"Slot is unavailable or unknown: {slot_ref!r}")
        self._reserved_slot_ref = slot_ref
        self._unattended_selected = unattended
        return ProviderSlotReservation(
            slot_ref=slot_ref,
            address_ref=address_ref,
            unattended=unattended,
            reserved_at=now,
        )


class FixtureAmend:
    """In-memory Amend implementation respecting eligibility and entire-quantity rules."""

    def __init__(
        self,
        orders: Sequence[FixtureOrder],
        *,
        clock: Clock,
        faults: FaultConfig,
    ) -> None:
        self._clock = clock
        self._faults = faults
        self._items: dict[str, dict[str, AmendableItem]] = {}
        for order in orders:
            per_order: dict[str, AmendableItem] = {}
            for line in order.lines:
                whole_units = line.quantity_milli // 1000
                if whole_units > 0:
                    per_order[line.ref] = AmendableItem(
                        ref=line.ref,
                        quantity_ordered=whole_units,
                        eligible_for_removal=True,
                        entire_quantity_removal_only=False,
                    )
            self._items[order.external_ref] = per_order

    def configure_order_items(self, external_ref: str, items: Sequence[AmendableItem]) -> None:
        """Replace amendable item rules for an order (test helper)."""
        self._items[external_ref] = {item.ref: item for item in items}

    async def get_amendable_items(self, external_ref: str, /) -> tuple[AmendableItem, ...]:
        self._faults.check("get_amendable_items", now=self._clock.now())
        per_order = self._items.get(external_ref)
        if per_order is None:
            return ()
        return tuple(per_order[ref] for ref in sorted(per_order))

    async def remove_items(
        self, external_ref: str, /, *, removals: Mapping[str, int]
    ) -> AmendResult:
        self._faults.check("remove_items", now=self._clock.now())
        per_order = self._items.get(external_ref)
        if per_order is None:
            return AmendResult(
                external_ref=external_ref,
                removed={},
                manual_in_app=(),
                errors=(f"Unknown order: {external_ref}",),
            )

        # Pre-validate all quantities before mutating state so invalid input stays atomic.
        for ref in sorted(removals):
            qty = removals[ref]
            if isinstance(qty, bool) or qty <= 0:
                raise ValueError(f"Removal quantity must be positive int for {ref!r}, got {qty!r}")

        removed: dict[str, int] = {}
        manual_in_app: list[str] = []
        errors: list[str] = []

        for ref in sorted(removals):
            qty = removals[ref]
            item = per_order.get(ref)
            if item is None:
                errors.append(f"Item {ref} not in order {external_ref}")
                continue
            if not item.eligible_for_removal:
                manual_in_app.append(ref)
                continue
            if item.entire_quantity_removal_only and qty != item.quantity_ordered:
                manual_in_app.append(ref)
                continue
            if qty > item.quantity_ordered:
                errors.append(
                    f"Cannot remove {qty} units of {ref}; only {item.quantity_ordered} ordered"
                )
                continue

            remaining = item.quantity_ordered - qty
            if remaining == 0:
                del per_order[ref]
            else:
                per_order[ref] = AmendableItem(
                    ref=item.ref,
                    quantity_ordered=remaining,
                    eligible_for_removal=item.eligible_for_removal,
                    entire_quantity_removal_only=item.entire_quantity_removal_only,
                )
            removed[ref] = qty

        return AmendResult(
            external_ref=external_ref,
            removed=removed,
            manual_in_app=tuple(manual_in_app),
            errors=tuple(errors),
        )


class FixtureProviderFactory:
    """Entry-point factory producing offline in-memory ProviderHandle instances."""

    api_version: int = PROVIDER_API_VERSION
    descriptor: StoreDescriptor = FIXTURE_DESCRIPTOR

    def __init__(
        self,
        *,
        dataset: FixtureDataset | None = None,
        faults: FaultConfig | None = None,
    ) -> None:
        self._dataset = dataset
        self._faults = faults

    def __call__(self, ctx: ProviderContext, /) -> ProviderHandle:
        if ctx.store_key != self.descriptor.store_key:
            raise ValueError(
                f"Expected store_key={self.descriptor.store_key!r}, got {ctx.store_key!r}"
            )
        dataset = self._dataset if self._dataset is not None else load_synthetic_40()
        faults = self._faults if self._faults is not None else FaultConfig()

        products_by_ref = {p.ref: p for p in dataset.products}
        recipes_by_ref = {r.ref: r for r in dataset.recipes}

        catalog = FixtureCatalog(products_by_ref, clock=ctx.clock, faults=faults)
        history = FixtureHistory(
            dataset.orders, currency=dataset.currency, clock=ctx.clock, faults=faults
        )
        raw_state_path = ctx.config.get("fixture_cart_state_path")
        cart_state_path = raw_state_path if isinstance(raw_state_path, Path) else None
        cart = FixtureCart(
            products_by_ref,
            recipes_by_ref,
            currency=dataset.currency,
            clock=ctx.clock,
            faults=faults,
            state_path=cart_state_path,
        )
        recipes = FixtureRecipes(recipes_by_ref, clock=ctx.clock, faults=faults)
        dinner_pages = FixtureDinnerPages(clock=ctx.clock, faults=faults)
        slots = FixtureSlots(
            currency=dataset.currency,
            timezone=ctx.timezone,
            clock=ctx.clock,
            faults=faults,
        )
        amend = FixtureAmend(dataset.orders, clock=ctx.clock, faults=faults)

        async def _verify_auth() -> bool:
            if faults.waf_challenge:
                raise WafChallengeError(
                    "provider:fixture", 403, ctx.clock.now() + timedelta(hours=6)
                )
            return not faults.auth_failure

        async def _aclose() -> None:
            return None

        return ProviderHandle(
            descriptor=self.descriptor,
            category_mapper=FixtureCategoryMapper(),
            pack_units=FIXTURE_PACK_UNITS,
            image_hosts=self.descriptor.image_hosts,
            link_hosts=self.descriptor.link_hosts,
            catalog=catalog,
            history=history,
            cart=cart,
            recipes=recipes,
            dinner_pages=dinner_pages,
            slots=slots,
            amend=amend,
            enricher=None,
            _verify_auth_fn=_verify_auth,
            _aclose_fn=_aclose,
        )


provider: Final[FixtureProviderFactory] = FixtureProviderFactory()
