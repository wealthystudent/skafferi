# SPDX-License-Identifier: Apache-2.0

"""Unified purchase kinds, status lifecycle, and net-line credit aggregation."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from enum import StrEnum

from skafferi.identity.money import Money


class PurchaseKind(StrEnum):
    MAIN_ORDER = "main_order"
    TOP_UP = "top_up"
    RECEIPT = "receipt"


class PurchaseStatus(StrEnum):
    PLACED = "placed"
    AMENDABLE = "amendable"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    SETTLED = "settled"


class RemovalOrigin(StrEnum):
    POST_CHECKOUT = "post_checkout"
    AGENT_AMENDMENT = "agent_amendment"
    STOCKOUT_CREDIT = "stockout_credit"
    LEGACY_UNKNOWN = "legacy_unknown"


@dataclass(frozen=True, slots=True)
class RawPurchaseLine:
    ref: str
    name: str
    quantity_milli: int
    gross: Money
    had_discount: bool = False
    from_recipe_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.quantity_milli) is not int:
            raise TypeError(f"quantity_milli must be int, got {type(self.quantity_milli).__name__}")


@dataclass(frozen=True, slots=True)
class NetPurchaseLine:
    ref: str
    name_at_purchase: str
    quantity_milli: int
    gross: Money
    had_discount: bool
    from_recipe_ref: str | None = None


@dataclass(frozen=True, slots=True)
class NetPurchaseRemoval:
    ref: str
    removed_quantity_milli: int
    removed_gross: Money
    origin: RemovalOrigin


def aggregate_net_lines(
    raw_lines: Sequence[RawPurchaseLine],
    *,
    currency: str,
    agent_removed_milli: Mapping[str, int] | None = None,
) -> tuple[tuple[NetPurchaseLine, ...], tuple[NetPurchaseRemoval, ...]]:
    """Aggregate raw purchase lines per SKU ref, netting negative post-checkout removals."""
    qty_by_ref: dict[str, int] = {}
    gross_by_ref: dict[str, int] = {}
    rem_qty_by_ref: dict[str, int] = {}
    rem_gross_by_ref: dict[str, int] = {}
    name_by_ref: dict[str, str] = {}
    discount_by_ref: dict[str, bool] = {}
    recipe_by_ref: dict[str, str | None] = {}

    for line in raw_lines:
        if line.gross.currency != currency:
            raise ValueError(
                f"Currency mismatch for {line.ref!r}: {line.gross.currency} != {currency}"
            )
        ref = line.ref
        qty_by_ref[ref] = qty_by_ref.get(ref, 0) + line.quantity_milli
        gross_by_ref[ref] = gross_by_ref.get(ref, 0) + line.gross.amount_minor
        if line.quantity_milli < 0:
            rem_qty_by_ref[ref] = rem_qty_by_ref.get(ref, 0) + (-line.quantity_milli)
            rem_gross_by_ref[ref] = rem_gross_by_ref.get(ref, 0) + max(0, -line.gross.amount_minor)
        else:
            discount_by_ref[ref] = discount_by_ref.get(ref, False) or line.had_discount
        name_by_ref.setdefault(ref, line.name)
        if line.from_recipe_ref is not None and ref not in recipe_by_ref:
            recipe_by_ref[ref] = line.from_recipe_ref

    net_lines: list[NetPurchaseLine] = []
    for ref in sorted(qty_by_ref):
        net_qty = qty_by_ref[ref]
        if net_qty > 0:
            net_lines.append(
                NetPurchaseLine(
                    ref=ref,
                    name_at_purchase=name_by_ref[ref],
                    quantity_milli=net_qty,
                    gross=Money(max(0, gross_by_ref[ref]), currency),
                    had_discount=discount_by_ref.get(ref, False),
                    from_recipe_ref=recipe_by_ref.get(ref),
                )
            )

    removals: list[NetPurchaseRemoval] = []
    agent_map = agent_removed_milli or {}
    for ref in sorted(rem_qty_by_ref):
        removed_qty = rem_qty_by_ref[ref]
        removed_gross_minor = rem_gross_by_ref[ref]
        agent_qty = min(removed_qty, max(0, agent_map.get(ref, 0)))
        if type(agent_map.get(ref, 0)) is not int:
            raise TypeError(f"agent_removed_milli[{ref!r}] must be int")
        if agent_qty > 0:
            with localcontext() as ctx:
                ctx.prec = max(
                    ctx.prec,
                    len(str(removed_gross_minor)) + len(str(agent_qty)) + 16,
                )
                agent_gross = int(
                    (
                        Decimal(removed_gross_minor) * Decimal(agent_qty) / Decimal(removed_qty)
                    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
            removals.append(
                NetPurchaseRemoval(
                    ref=ref,
                    removed_quantity_milli=agent_qty,
                    removed_gross=Money(agent_gross, currency),
                    origin=RemovalOrigin.AGENT_AMENDMENT,
                )
            )
            remaining_qty = removed_qty - agent_qty
            remaining_gross = max(0, removed_gross_minor - agent_gross)
        else:
            remaining_qty = removed_qty
            remaining_gross = removed_gross_minor
        if remaining_qty > 0:
            removals.append(
                NetPurchaseRemoval(
                    ref=ref,
                    removed_quantity_milli=remaining_qty,
                    removed_gross=Money(remaining_gross, currency),
                    origin=RemovalOrigin.POST_CHECKOUT,
                )
            )

    return tuple(net_lines), tuple(removals)
