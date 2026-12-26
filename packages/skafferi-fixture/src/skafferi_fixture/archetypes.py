# SPDX-License-Identifier: Apache-2.0

"""Deterministic synthetic irregular-cadence household archetypes (A1-A5)."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from random import Random
from typing import Final, Literal

from skafferi.clock import format_utc
from skafferi.identity.gtin import Gtin, gs1_check_digit
from skafferi.identity.ids import StoreKey
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind

DEFAULT_SEED: Final[int] = 20261218
_CURRENCY: Final[str] = "NOK"
_START_DATE: Final[date] = date(2024, 1, 5)
_CART_STORE_KEY: Final[StoreKey] = StoreKey("fixture")
_RECEIPT_STORE_KEY: Final[StoreKey] = StoreKey("fixture_receipt")

PresenceOccasion = Literal["away", "guests", "covered", "event", "normal"]


@dataclass(frozen=True, slots=True)
class SyntheticProduct:
    ref: str
    name: str
    unit_price: Money
    category_path: tuple[str, ...] = ()
    gtin: Gtin | None = None


@dataclass(frozen=True, slots=True)
class SyntheticOrderLine:
    ref: str
    name: str
    quantity_milli: int
    gross: Money
    gtin: Gtin | None = None
    from_recipe_ref: str | None = None
    is_human_impulse: bool = False


@dataclass(frozen=True, slots=True)
class SyntheticOrder:
    external_ref: str
    store_key: StoreKey
    kind: PurchaseKind
    occurred_on: date
    occurred_at: datetime
    total: Money
    lines: tuple[SyntheticOrderLine, ...]
    location_ref: str = ""
    human_spend_minor: int = 0
    is_infeasible_over_ceiling: bool = False
    dropped_for_budget_count: int = 0


@dataclass(frozen=True, slots=True)
class SyntheticPresenceSlot:
    slot_date: date
    occasion: PresenceOccasion
    home_factor: float
    dinner_needed: bool


@dataclass(frozen=True, slots=True)
class SyntheticDinner:
    order_ref: str
    plan_date: date
    recipe_ref: str
    title: str
    locked: bool
    ingredient_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SyntheticScenario:
    archetype_id: str
    alias: str
    description: str
    seed: int
    currency: str
    products: tuple[SyntheticProduct, ...]
    orders: tuple[SyntheticOrder, ...]
    presence_slots: tuple[SyntheticPresenceSlot, ...]
    dinners: tuple[SyntheticDinner, ...]
    budget_cap_minor: int | None = None

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "archetype_id": self.archetype_id,
            "alias": self.alias,
            "description": self.description,
            "seed": self.seed,
            "currency": self.currency,
            "budget_cap_minor": self.budget_cap_minor,
            "products": [
                {
                    "ref": p.ref,
                    "name": p.name,
                    "unit_price_minor": p.unit_price.amount_minor,
                    "category_path": list(p.category_path),
                    "gtin": p.gtin.raw if p.gtin is not None else None,
                }
                for p in self.products
            ],
            "orders": [
                {
                    "external_ref": o.external_ref,
                    "store_key": str(o.store_key),
                    "kind": o.kind.value,
                    "occurred_on": o.occurred_on.isoformat(),
                    "occurred_at": format_utc(o.occurred_at),
                    "total_minor": o.total.amount_minor,
                    "location_ref": o.location_ref,
                    "human_spend_minor": o.human_spend_minor,
                    "is_infeasible_over_ceiling": o.is_infeasible_over_ceiling,
                    "dropped_for_budget_count": o.dropped_for_budget_count,
                    "lines": [
                        {
                            "ref": ln.ref,
                            "name": ln.name,
                            "quantity_milli": ln.quantity_milli,
                            "gross_minor": ln.gross.amount_minor,
                            "gtin": ln.gtin.raw if ln.gtin is not None else None,
                            "from_recipe_ref": ln.from_recipe_ref,
                            "is_human_impulse": ln.is_human_impulse,
                        }
                        for ln in o.lines
                    ],
                }
                for o in self.orders
            ],
            "presence_slots": [
                {
                    "slot_date": s.slot_date.isoformat(),
                    "occasion": s.occasion,
                    "home_factor": round(s.home_factor, 4),
                    "dinner_needed": s.dinner_needed,
                }
                for s in self.presence_slots
            ],
            "dinners": [
                {
                    "order_ref": d.order_ref,
                    "plan_date": d.plan_date.isoformat(),
                    "recipe_ref": d.recipe_ref,
                    "title": d.title,
                    "locked": d.locked,
                    "ingredient_refs": list(d.ingredient_refs),
                }
                for d in self.dinners
            ],
        }

    def digest(self) -> str:
        """Return deterministic SHA-256 hex digest of canonical scenario JSON."""
        canonical = json.dumps(
            self.to_canonical_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _make_ean13(prefix6: str, serial: int) -> Gtin:
    """Build a valid non-restricted GS1 EAN-13 barcode."""
    payload = f"{prefix6}{serial:06d}"
    check = gs1_check_digit(payload)
    gtin = Gtin(f"{payload}{check}")
    if gtin.is_restricted_circulation:
        raise ValueError(f"Generated restricted GTIN unexpectedly: {gtin.raw}")
    return gtin


def _utc_at(day: date, hour: int = 8, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


def _line_for(
    product: SyntheticProduct,
    units: int,
    *,
    from_recipe_ref: str | None = None,
    is_human_impulse: bool = False,
) -> SyntheticOrderLine:
    qty_milli = units * 1000
    gross = Money(product.unit_price.amount_minor * units, product.unit_price.currency)
    return SyntheticOrderLine(
        ref=product.ref,
        name=product.name,
        quantity_milli=qty_milli,
        gross=gross,
        gtin=product.gtin,
        from_recipe_ref=from_recipe_ref,
        is_human_impulse=is_human_impulse,
    )


def _base_staples(prefix: str, *, with_gtin: bool = False) -> tuple[SyntheticProduct, ...]:
    specs: tuple[tuple[str, int, str], ...] = (
        ("Helmelk 1 l", 2490, "Meieri, ost og egg"),
        ("Grovbrød 750 g", 4290, "Bakeri og konditori"),
        ("Egg 12 pk", 5490, "Meieri, ost og egg"),
        ("Gulost 500 g", 7990, "Meieri, ost og egg"),
        ("Epler 1 kg", 3990, "Frukt og grønt"),
        ("Bananer 1 kg", 2990, "Frukt og grønt"),
        ("Gulrøtter 750 g", 2490, "Frukt og grønt"),
        ("Agurk 1 stk", 2290, "Frukt og grønt"),
        ("Tomater 500 g", 3490, "Frukt og grønt"),
        ("Smør 500 g", 5890, "Meieri, ost og egg"),
        ("Yoghurt 4 x 150 g", 4490, "Meieri, ost og egg"),
        ("Havregryn 1 kg", 2690, "Tørrvarer"),
        ("Kaffe 250 g", 6490, "Drikke"),
        ("Appelsinjuice 1 l", 3690, "Drikke"),
        ("Kjøttdeig 400 g", 7490, "Kylling og kjøtt"),
        ("Laksefilet 400 g", 9990, "Fisk og sjømat"),
        ("Pasta 500 g", 2490, "Tørrvarer"),
        ("Hakkede tomater 400 g", 1890, "Tørrvarer"),
        ("Kyllingfilet 600 g", 10990, "Kylling og kjøtt"),
        ("Toalettpapir 6 rull", 6990, "Hus og hjem"),
    )
    return tuple(
        SyntheticProduct(
            ref=f"{prefix}_sku_{idx:02d}",
            name=name,
            unit_price=Money(price, _CURRENCY),
            category_path=(cat,),
            gtin=_make_ean13("703801", idx) if with_gtin else None,
        )
        for idx, (name, price, cat) in enumerate(specs, start=1)
    )


def _seeded_rng(seed: int) -> Random:
    return Random(seed)  # noqa: S311


def generate_a1(*, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """A1: Biweekly bulk (52 main orders, 12-16d) + 18 mid-week top-ups (3-5d)."""
    rng = _seeded_rng(seed)
    products = _base_staples("a1")
    orders: list[SyntheticOrder] = []

    current = _START_DATE
    main_dates: list[date] = []
    for idx in range(1, 53):
        if idx > 1:
            current = current + timedelta(days=rng.randint(12, 16))
        main_dates.append(current)
        lines: list[SyntheticOrderLine] = []
        # Core biweekly staples + rotated mid-frequency items for realistic bulk spend
        for p_idx, prod in enumerate(products):
            if p_idx < 14:
                units = 2 + (1 if p_idx < 6 and rng.random() < 0.7 else 0)
                lines.append(_line_for(prod, units))
            elif rng.random() < 0.65:
                units = 1 + (1 if rng.random() < 0.35 else 0)
                lines.append(_line_for(prod, units))
        total_minor = sum(ln.gross.amount_minor for ln in lines)
        orders.append(
            SyntheticOrder(
                external_ref=f"A1-MAIN-{idx:03d}",
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.MAIN_ORDER,
                occurred_on=current,
                occurred_at=_utc_at(current, 7, 15),
                total=Money(total_minor, _CURRENCY),
                lines=tuple(lines),
            )
        )

    # 18 deterministic mid-week top-ups spaced across the 52 main cycles (3-5d after main)
    topup_indices = sorted(rng.sample(range(len(main_dates) - 1), 18))
    topup_pool = products[:6]  # fresh milk, bread, eggs, fruit
    for t_idx, main_idx in enumerate(topup_indices, start=1):
        offset = rng.randint(3, 5)
        t_day = main_dates[main_idx] + timedelta(days=offset)
        chosen = rng.sample(topup_pool, rng.randint(2, 4))
        t_lines = tuple(
            _line_for(prod, 1 + (1 if rng.random() < 0.25 else 0))
            for prod in sorted(chosen, key=lambda p: p.ref)
        )
        total_minor = sum(ln.gross.amount_minor for ln in t_lines)
        orders.append(
            SyntheticOrder(
                external_ref=f"A1-TOPUP-{t_idx:03d}",
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.TOP_UP,
                occurred_on=t_day,
                occurred_at=_utc_at(t_day, 15, 30),
                total=Money(total_minor, _CURRENCY),
                lines=t_lines,
            )
        )

    orders.sort(key=lambda o: (o.occurred_on, o.occurred_at, o.external_ref))
    return SyntheticScenario(
        archetype_id="a1",
        alias="biweekly_bulk_topups",
        description="Biweekly bulk (52 main, 12-16d gaps) + 18 mid-week top-ups (3-5d)",
        seed=seed,
        currency=_CURRENCY,
        products=products,
        orders=tuple(orders),
        presence_slots=(),
        dinners=(),
    )


def generate_a2(*, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """A2: Drifting schedule (65 main, 4-14d) + 14d away vacation + 7d 1.6x guest surge."""
    rng = _seeded_rng(seed)
    products = _base_staples("a2")
    orders: list[SyntheticOrder] = []
    presence: list[SyntheticPresenceSlot] = []

    current = _START_DATE
    vacation_start: date | None = None
    guest_start: date | None = None

    for idx in range(1, 66):
        if idx > 1:
            gap = rng.randint(4, 14)
            if idx == 26:
                vacation_start = current + timedelta(days=1)
                presence.extend(
                    SyntheticPresenceSlot(
                        slot_date=vacation_start + timedelta(days=offset),
                        occasion="away",
                        home_factor=0.0,
                        dinner_needed=False,
                    )
                    for offset in range(14)
                )
                # Next order happens after returning from the 14-day vacation
                current = vacation_start + timedelta(days=14 + rng.randint(1, 3))
            else:
                current = current + timedelta(days=gap)
        if idx == 45:
            guest_start = current
            presence.extend(
                SyntheticPresenceSlot(
                    slot_date=guest_start + timedelta(days=offset),
                    occasion="guests",
                    home_factor=1.6,
                    dinner_needed=True,
                )
                for offset in range(7)
            )

        in_guests = guest_start is not None and guest_start <= current < guest_start + timedelta(
            days=7
        )
        post_vacation = vacation_start is not None and idx in (26, 27)
        lines: list[SyntheticOrderLine] = []
        for p_idx, prod in enumerate(products):
            if p_idx < 10:
                if idx == 26 and p_idx >= 5:
                    # Semi-durable staples did not deplete while away on the 14d vacation.
                    continue
                base_units = 1 if post_vacation and p_idx >= 5 else (2 if p_idx < 4 else 1)
                if in_guests:
                    base_units = max(2, round(base_units * 1.6))
                lines.append(_line_for(prod, base_units))
            elif rng.random() < (0.75 if in_guests else 0.40):
                units = 2 if in_guests else 1
                lines.append(_line_for(prod, units))

        total_minor = sum(ln.gross.amount_minor for ln in lines)
        orders.append(
            SyntheticOrder(
                external_ref=f"A2-MAIN-{idx:03d}",
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.MAIN_ORDER,
                occurred_on=current,
                occurred_at=_utc_at(current, 7, 30),
                total=Money(total_minor, _CURRENCY),
                lines=tuple(lines),
            )
        )

    orders.sort(key=lambda o: (o.occurred_on, o.occurred_at, o.external_ref))
    presence.sort(key=lambda s: s.slot_date)
    return SyntheticScenario(
        archetype_id="a2",
        alias="vacation_gaps",
        description="Drifting schedule (65 main, 4-14d) + 14d away vacation + 7d 1.6x guests",
        seed=seed,
        currency=_CURRENCY,
        products=products,
        orders=tuple(orders),
        presence_slots=tuple(presence),
        dinners=(),
    )


def generate_a3(*, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """A3: Multi-channel (70 main, 9-11d) + 126 physical receipts (3-5d) sharing valid GTINs."""
    rng = _seeded_rng(seed)
    online_products = _base_staples("a3", with_gtin=True)
    receipt_products = tuple(
        SyntheticProduct(
            ref=f"a3_rcpt_{idx:02d}",
            name=prod.name,
            unit_price=prod.unit_price,
            category_path=prod.category_path,
            gtin=prod.gtin,
        )
        for idx, prod in enumerate(online_products[:12], start=1)
    )
    all_products = online_products + receipt_products
    branches: Final[tuple[str, ...]] = ("no-0301-042", "no-0301-019", "no-0301-108")
    orders: list[SyntheticOrder] = []

    # Generate 126 physical receipts first (3-5d gaps) so recent in-store buys
    # suppress main-order duplicates.
    receipt_orders: list[SyntheticOrder] = []
    receipt_days_by_gtin: dict[str, list[date]] = {}
    receipt_day = _START_DATE + timedelta(days=2)
    for r_idx in range(1, 127):
        if r_idx > 1:
            receipt_day = receipt_day + timedelta(days=rng.choice((3, 4, 5, 5, 5)))
        picked = rng.sample(receipt_products, rng.randint(2, 5))
        r_lines = tuple(
            _line_for(prod, 1) for prod in sorted(picked, key=lambda product: product.ref)
        )
        for prod in picked:
            if prod.gtin is not None:
                receipt_days_by_gtin.setdefault(prod.gtin.gtin14, []).append(receipt_day)
        total_minor = sum(ln.gross.amount_minor for ln in r_lines)
        branch = branches[rng.randrange(len(branches))]
        receipt_orders.append(
            SyntheticOrder(
                external_ref=f"A3-RCPT-{r_idx:03d}",
                store_key=_RECEIPT_STORE_KEY,
                kind=PurchaseKind.RECEIPT,
                occurred_on=receipt_day,
                occurred_at=_utc_at(receipt_day, 16, 20),
                total=Money(total_minor, _CURRENCY),
                lines=r_lines,
                location_ref=branch,
            )
        )

    current = _START_DATE
    for idx in range(1, 71):
        if idx > 1:
            current = current + timedelta(days=rng.randint(9, 11))
        lines: list[SyntheticOrderLine] = []
        for p_idx, prod in enumerate(online_products):
            if p_idx < 12:
                # Skip online reorder if the same GTIN was physically bought in the prior 1-4 days.
                if prod.gtin is not None and any(
                    0 < (current - r_day).days <= 4
                    for r_day in receipt_days_by_gtin.get(prod.gtin.gtin14, ())
                ):
                    continue
                units = 1 + (1 if p_idx < 4 and rng.random() < 0.6 else 0)
                lines.append(_line_for(prod, units))
            elif rng.random() < 0.45:
                lines.append(_line_for(prod, 1))
        if not lines:
            lines.append(_line_for(online_products[0], 1))
        total_minor = sum(ln.gross.amount_minor for ln in lines)
        orders.append(
            SyntheticOrder(
                external_ref=f"A3-MAIN-{idx:03d}",
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.MAIN_ORDER,
                occurred_on=current,
                occurred_at=_utc_at(current, 7, 45),
                total=Money(total_minor, _CURRENCY),
                lines=tuple(lines),
                location_ref="",
            )
        )

    orders.extend(receipt_orders)
    orders.sort(key=lambda o: (o.occurred_on, o.occurred_at, o.external_ref))
    return SyntheticScenario(
        archetype_id="a3",
        alias="receipt_heavy_hybrid",
        description=(
            "Multi-channel (70 main, 9-11d) + 126 physical receipts (3-5d) with shared GTINs"
        ),
        seed=seed,
        currency=_CURRENCY,
        products=all_products,
        orders=tuple(orders),
        presence_slots=(),
        dinners=(),
    )


def generate_a4(*, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """A4: Cold-start (60 main) + 3-staple brand switch @15 + abandoned @20 + 3x bulk @28 & @48."""
    rng = _seeded_rng(seed)
    core_products = _base_staples("a4")[:10]
    old_brands = (
        SyntheticProduct(
            "a4_old_brand_1", "Merke A Melk 1 l", Money(2390, _CURRENCY), ("Meieri, ost og egg",)
        ),
        SyntheticProduct(
            "a4_old_brand_2", "Merke A Brød 750 g", Money(3990, _CURRENCY), ("Bakeri og konditori",)
        ),
        SyntheticProduct(
            "a4_old_brand_3", "Merke A Kaffe 250 g", Money(6290, _CURRENCY), ("Drikke",)
        ),
    )
    new_brands = (
        SyntheticProduct(
            "a4_new_brand_1", "Merke B Melk 1 l", Money(2590, _CURRENCY), ("Meieri, ost og egg",)
        ),
        SyntheticProduct(
            "a4_new_brand_2", "Merke B Brød 750 g", Money(4190, _CURRENCY), ("Bakeri og konditori",)
        ),
        SyntheticProduct(
            "a4_new_brand_3", "Merke B Kaffe 250 g", Money(6490, _CURRENCY), ("Drikke",)
        ),
    )
    abandoned = (
        SyntheticProduct(
            "a4_abandoned_1",
            "Gammel Yoghurt 500 g",
            Money(3490, _CURRENCY),
            ("Meieri, ost og egg",),
        ),
        SyntheticProduct("a4_abandoned_2", "Gammel Juice 1 l", Money(3290, _CURRENCY), ("Drikke",)),
        SyntheticProduct(
            "a4_abandoned_3", "Gammel Frokostblanding 500 g", Money(4590, _CURRENCY), ("Tørrvarer",)
        ),
    )
    bulk_skus = (
        SyntheticProduct("a4_bulk_1", "Egg 12 pk", Money(5490, _CURRENCY), ("Meieri, ost og egg",)),
        SyntheticProduct("a4_bulk_2", "Pasta 500 g", Money(2490, _CURRENCY), ("Tørrvarer",)),
    )
    all_products = core_products + old_brands + new_brands + abandoned + bulk_skus

    orders: list[SyntheticOrder] = []
    current = _START_DATE
    for idx in range(1, 61):
        if idx > 1:
            current = current + timedelta(days=rng.randint(5, 10))
        lines: list[SyntheticOrderLine] = []

        # Core ongoing staples
        for p_idx, prod in enumerate(core_products):
            if p_idx < 6 or rng.random() < 0.55:
                lines.append(_line_for(prod, 1))

        # Brand switch at order 15
        active_brands = old_brands if idx < 15 else new_brands
        lines.extend(_line_for(prod, 1) for prod in active_brands)

        # Abandoned staples stop after order 20
        if idx <= 20:
            lines.extend(_line_for(prod, 1) for prod in abandoned)

        # 3x bulk spikes at orders 28 and 48, followed by 2 skip cycles while consuming bulk stock
        if idx in (28, 48):
            lines.extend(_line_for(prod, 6) for prod in bulk_skus)  # 3x normal 2-unit buy
        elif idx not in (29, 30, 49, 50):
            lines.extend(_line_for(prod, 2) for prod in bulk_skus)

        total_minor = sum(ln.gross.amount_minor for ln in lines)
        orders.append(
            SyntheticOrder(
                external_ref=f"A4-MAIN-{idx:03d}",
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.MAIN_ORDER,
                occurred_on=current,
                occurred_at=_utc_at(current, 7, 20),
                total=Money(total_minor, _CURRENCY),
                lines=tuple(lines),
            )
        )

    return SyntheticScenario(
        archetype_id="a4",
        alias="cold_start_switch_bulk",
        description="Cold-start (60 main) + brand switch @15 + abandoned @20 + 3x bulk @28 & @48",
        seed=seed,
        currency=_CURRENCY,
        products=all_products,
        orders=tuple(orders),
        presence_slots=(),
        dinners=(),
    )


def generate_a5(*, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """A5: Tight budget (2,200 kr), 60 main, 4 locked dinners, impulse surge + 1 infeasible."""
    rng = _seeded_rng(seed)
    budget_cap_minor = 220_000
    staples = _base_staples("a5")
    dinner_catalog: tuple[tuple[str, str, tuple[SyntheticProduct, ...]], ...] = (
        (
            "fixture_din_1",
            "Bakt laks med poteter",
            (
                SyntheticProduct(
                    "a5_din_1_a", "Laksefilet 400 g", Money(8900, _CURRENCY), ("Fisk og sjømat",)
                ),
                SyntheticProduct(
                    "a5_din_1_b",
                    "Amandinepoteter 1 kg",
                    Money(3200, _CURRENCY),
                    ("Frukt og grønt",),
                ),
            ),
        ),
        (
            "fixture_din_2",
            "Kyllinggryte med ris",
            (
                SyntheticProduct(
                    "a5_din_2_a",
                    "Kyllingfilet 500 g",
                    Money(8400, _CURRENCY),
                    ("Kylling og kjøtt",),
                ),
                SyntheticProduct(
                    "a5_din_2_b", "Jasminris 1 kg", Money(2900, _CURRENCY), ("Tørrvarer",)
                ),
            ),
        ),
        (
            "fixture_din_3",
            "Pasta bolognese",
            (
                SyntheticProduct(
                    "a5_din_3_a", "Kjøttdeig 400 g", Money(6900, _CURRENCY), ("Kylling og kjøtt",)
                ),
                SyntheticProduct(
                    "a5_din_3_b", "Spaghetti 500 g", Money(2200, _CURRENCY), ("Tørrvarer",)
                ),
            ),
        ),
        (
            "fixture_din_4",
            "Tomatsuppe med egg og brød",
            (
                SyntheticProduct(
                    "a5_din_4_a", "Hakkede tomater 2 pk", Money(3400, _CURRENCY), ("Tørrvarer",)
                ),
                SyntheticProduct(
                    "a5_din_4_b", "Focaccia 400 g", Money(3600, _CURRENCY), ("Bakeri og konditori",)
                ),
            ),
        ),
    )
    impulse_product = SyntheticProduct(
        "a5_impulse_1",
        "Helgegodt & snacks",
        Money(28_000, _CURRENCY),
        ("Sjokolade, snacks og godteri",),
    )
    luxury_impulse = SyntheticProduct(
        "a5_impulse_over_cap", "Festpakke stor", Money(235_000, _CURRENCY), ("Kylling og kjøtt",)
    )

    dinner_products = tuple(prod for _, _, prods in dinner_catalog for prod in prods)
    all_products = staples + dinner_products + (impulse_product, luxury_impulse)

    infeasible_order_index = 40
    orders: list[SyntheticOrder] = []
    dinners: list[SyntheticDinner] = []
    current = _START_DATE

    for idx in range(1, 61):
        if idx > 1:
            current = current + timedelta(days=rng.randint(6, 8))
        order_ref = f"A5-MAIN-{idx:03d}"
        lines: list[SyntheticOrderLine] = []

        # 4 locked dinners every cycle
        for d_offset, (rec_ref, title, ing_prods) in enumerate(dinner_catalog):
            dinners.append(
                SyntheticDinner(
                    order_ref=order_ref,
                    plan_date=current + timedelta(days=d_offset),
                    recipe_ref=rec_ref,
                    title=title,
                    locked=True,
                    ingredient_refs=tuple(p.ref for p in ing_prods),
                )
            )
            lines.extend(_line_for(prod, 1, from_recipe_ref=rec_ref) for prod in ing_prods)

        running_minor = sum(ln.gross.amount_minor for ln in lines)
        human_spend_minor = 0
        dropped_for_budget = 0
        is_infeasible = idx == infeasible_order_index

        if is_infeasible:
            # Deliberately infeasible human-over-ceiling order: human spend alone > 220_000
            impulse_line = _line_for(luxury_impulse, 1, is_human_impulse=True)
            lines.append(impulse_line)
            human_spend_minor = impulse_line.gross.amount_minor
            running_minor += human_spend_minor
        else:
            # Periodic human impulse surge on ~1/3 of orders
            if idx % 3 == 0:
                surge_units = 1 + (1 if rng.random() < 0.35 else 0)
                impulse_line = _line_for(impulse_product, surge_units, is_human_impulse=True)
                if running_minor + impulse_line.gross.amount_minor <= budget_cap_minor:
                    lines.append(impulse_line)
                    human_spend_minor = impulse_line.gross.amount_minor
                    running_minor += human_spend_minor

            # Add family-sized staples; cap forces trimming on >= 30% of feasible orders.
            for p_idx, prod in enumerate(staples):
                units = 2 if p_idx < 14 else 1
                if idx % 2 == 0 and p_idx < 8:
                    units += 1
                line = _line_for(prod, units)
                if running_minor + line.gross.amount_minor <= budget_cap_minor:
                    lines.append(line)
                    running_minor += line.gross.amount_minor
                else:
                    dropped_for_budget += 1

        orders.append(
            SyntheticOrder(
                external_ref=order_ref,
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.MAIN_ORDER,
                occurred_on=current,
                occurred_at=_utc_at(current, 7, 10),
                total=Money(running_minor, _CURRENCY),
                lines=tuple(lines),
                human_spend_minor=human_spend_minor,
                is_infeasible_over_ceiling=is_infeasible,
                dropped_for_budget_count=dropped_for_budget,
            )
        )

    return SyntheticScenario(
        archetype_id="a5",
        alias="tight_budget_dinners",
        description="Tight budget (2,200 kr) + 4 locked dinners + human surge + 1 infeasible order",
        seed=seed,
        currency=_CURRENCY,
        products=all_products,
        orders=tuple(orders),
        presence_slots=(),
        dinners=tuple(dinners),
        budget_cap_minor=budget_cap_minor,
    )


def generate_regular_weekly(*, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """Regular 7-day weekly household with consistent core staples."""
    rng = _seeded_rng(seed)
    products = _base_staples("rw")
    orders: list[SyntheticOrder] = []
    current = _START_DATE
    for idx in range(1, 53):
        if idx > 1:
            current = current + timedelta(days=7)
        lines: list[SyntheticOrderLine] = []
        for p_idx, prod in enumerate(products):
            if p_idx < 10:
                lines.append(_line_for(prod, 1 + (1 if p_idx < 3 and rng.random() < 0.4 else 0)))
            elif rng.random() < 0.35:
                lines.append(_line_for(prod, 1))
        total_minor = sum(ln.gross.amount_minor for ln in lines)
        orders.append(
            SyntheticOrder(
                external_ref=f"RW-MAIN-{idx:03d}",
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.MAIN_ORDER,
                occurred_on=current,
                occurred_at=_utc_at(current, 7, 0),
                total=Money(total_minor, _CURRENCY),
                lines=tuple(lines),
            )
        )
    return SyntheticScenario(
        archetype_id="regular_weekly",
        alias="regular_weekly",
        description="Regular 7-day weekly household (52 main orders)",
        seed=seed,
        currency=_CURRENCY,
        products=products,
        orders=tuple(orders),
        presence_slots=(),
        dinners=(),
    )


def generate_irregular_4_to_12d(*, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """Irregular household with gaps strictly in 4-12 days."""
    rng = _seeded_rng(seed)
    products = _base_staples("irr")
    orders: list[SyntheticOrder] = []
    current = _START_DATE
    for idx in range(1, 53):
        if idx > 1:
            current = current + timedelta(days=rng.randint(4, 12))
        lines: list[SyntheticOrderLine] = []
        for p_idx, prod in enumerate(products):
            if p_idx < 10 or rng.random() < 0.45:
                lines.append(_line_for(prod, 1))
        total_minor = sum(ln.gross.amount_minor for ln in lines)
        orders.append(
            SyntheticOrder(
                external_ref=f"IRR-MAIN-{idx:03d}",
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.MAIN_ORDER,
                occurred_on=current,
                occurred_at=_utc_at(current, 7, 10),
                total=Money(total_minor, _CURRENCY),
                lines=tuple(lines),
            )
        )
    return SyntheticScenario(
        archetype_id="irregular_4_to_12d",
        alias="irregular_4_to_12d",
        description="Irregular delivery cadence with 4-12 day gaps (52 main orders)",
        seed=seed,
        currency=_CURRENCY,
        products=products,
        orders=tuple(orders),
        presence_slots=(),
        dinners=(),
    )


def generate_hard_allergen_novelty(*, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """Household introducing novel allergen-sensitive SKUs over steady weekly orders."""
    rng = _seeded_rng(seed)
    safe_staples = _base_staples("han", with_gtin=True)[:8]
    novel_skus = (
        SyntheticProduct(
            "han_novel_peanut",
            "Peanøttsmør 350 g",
            Money(4490, _CURRENCY),
            ("Pålegg",),
            gtin=_make_ean13("703802", 1),
        ),
        SyntheticProduct(
            "han_novel_hazelnut",
            "Hasselnøttpålegg 400 g",
            Money(5290, _CURRENCY),
            ("Pålegg",),
            gtin=_make_ean13("703802", 2),
        ),
        SyntheticProduct(
            "han_novel_unknown",
            "Ny granola 450 g",
            Money(4990, _CURRENCY),
            ("Frokostblandinger og müsli",),
            gtin=None,
        ),
    )
    all_products = safe_staples + novel_skus
    orders: list[SyntheticOrder] = []
    current = _START_DATE
    for idx in range(1, 25):
        if idx > 1:
            current = current + timedelta(days=7)
        lines = [_line_for(prod, 1) for prod in safe_staples]
        if idx >= 18:
            lines.append(_line_for(novel_skus[idx % len(novel_skus)], 1))
        elif rng.random() < 0.2:
            lines.append(_line_for(novel_skus[2], 1))
        total_minor = sum(ln.gross.amount_minor for ln in lines)
        orders.append(
            SyntheticOrder(
                external_ref=f"HAN-MAIN-{idx:03d}",
                store_key=_CART_STORE_KEY,
                kind=PurchaseKind.MAIN_ORDER,
                occurred_on=current,
                occurred_at=_utc_at(current, 7, 25),
                total=Money(total_minor, _CURRENCY),
                lines=tuple(lines),
            )
        )
    return SyntheticScenario(
        archetype_id="hard_allergen_novelty",
        alias="hard_allergen_novelty",
        description=(
            "Novel allergen-bearing and unknown-GTIN SKU introductions over 24 weekly orders"
        ),
        seed=seed,
        currency=_CURRENCY,
        products=all_products,
        orders=tuple(orders),
        presence_slots=(),
        dinners=(),
    )


_GENERATORS: Final[dict[str, Callable[..., SyntheticScenario]]] = {
    "a1": generate_a1,
    "a2": generate_a2,
    "a3": generate_a3,
    "a4": generate_a4,
    "a5": generate_a5,
    "regular_weekly": generate_regular_weekly,
    "irregular_4_to_12d": generate_irregular_4_to_12d,
    "hard_allergen_novelty": generate_hard_allergen_novelty,
}

ARCHETYPE_ALIASES: Final[dict[str, str]] = {
    "a1": "a1",
    "a2": "a2",
    "a3": "a3",
    "a4": "a4",
    "a5": "a5",
    "regular_weekly": "regular_weekly",
    "vacation_gaps": "a2",
    "receipt_heavy_hybrid": "a3",
    "irregular_4_to_12d": "irregular_4_to_12d",
    "hard_allergen_novelty": "hard_allergen_novelty",
}


def generate_archetype(name: str, *, seed: int = DEFAULT_SEED) -> SyntheticScenario:
    """Generate a synthetic scenario by canonical ID (a1..a5) or Spec 04 §3.3 alias."""
    key = name.strip().casefold()
    canonical = ARCHETYPE_ALIASES.get(key)
    if canonical is None:
        supported = ", ".join(sorted(ARCHETYPE_ALIASES))
        raise ValueError(f"Unknown archetype {name!r}; supported names: {supported}")
    return _GENERATORS[canonical](seed=seed)
