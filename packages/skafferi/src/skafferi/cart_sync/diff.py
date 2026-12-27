# SPDX-License-Identifier: Apache-2.0

"""Human-edit detection, union diff over standing | live, and own-addition delta math."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from skafferi.identity.cart_contract import (
    AppliedCartDelta,
    CartWritePlan,
    LiveCartState,
    PreservedHumanLine,
)
from skafferi.identity.ids import SkuId
from skafferi.identity.reason import Reason

CYCLE_ENDED_SHARE: Final[float] = 0.90
# Taking out one or two products is an edit, not an emptied cart.
MIN_LINES_TO_EMPTY: Final[int] = 3
QUANTITY_EPSILON_MILLI: Final[int] = 10


@dataclass(frozen=True, slots=True)
class HumanEditDetection:
    """Result of comparing standing cart_baseline against live cart."""

    mass_empty: bool
    theirs_keys: frozenset[tuple[SkuId, str]]
    theirs_skus: frozenset[SkuId]
    preserved_lines: tuple[PreservedHumanLine, ...]
    retracted_skus: frozenset[SkuId]


def detect_human_edits(
    standing: Mapping[tuple[SkuId, str], int],
    live: LiveCartState,
    existing_edits: Mapping[SkuId, tuple[str, int | None, int | None]],
    wanted: frozenset[SkuId] = frozenset(),
) -> HumanEditDetection:
    """Detect human edits with mass-empty guard, retraction, and union diff (Spec 03 §7.2).

    `wanted` are the products the agent puts in on a line of its own.
    """
    live_by_key: dict[tuple[SkuId, str], int] = {}
    live_by_sku: dict[SkuId, int] = {}
    for ln in live.lines:
        key = (ln.sku_id, ln.group_ref)
        live_by_key[key] = live_by_key.get(key, 0) + ln.quantity_milli
        live_by_sku[ln.sku_id] = live_by_sku.get(ln.sku_id, 0) + ln.quantity_milli

    # Mass-empty guard (CYCLE_ENDED_SHARE = 0.90): retain baseline, record zero removals.
    if len(standing) >= MIN_LINES_TO_EMPTY:
        absent_count = sum(1 for key in standing if live_by_key.get(key, 0) == 0)
        if (absent_count / len(standing)) >= CYCLE_ENDED_SHARE:
            return HumanEditDetection(
                mass_empty=True,
                theirs_keys=frozenset(),
                theirs_skus=frozenset(),
                preserved_lines=(),
                retracted_skus=frozenset(),
            )

    # Last-word-wins retraction: stored edit survives only while live agrees with human qty.
    retracted: set[SkuId] = set()
    active_human_skus: set[SkuId] = set()
    for sku_id, (_edit_kind, _agent_q, human_q) in existing_edits.items():
        live_q = live_by_sku.get(sku_id, 0)
        expected_q = human_q if human_q is not None else 0
        if abs(live_q - expected_q) <= QUANTITY_EPSILON_MILLI:
            active_human_skus.add(sku_id)
        else:
            retracted.add(sku_id)

    # Union diff over standing_keys | live_keys (live-absent standing keys => removed).
    theirs_keys: set[tuple[SkuId, str]] = set()
    theirs_skus: set[SkuId] = set(active_human_skus)
    preserved: list[PreservedHumanLine] = []

    all_keys = sorted(set(standing) | set(live_by_key))
    for key in all_keys:
        sku_id, group_ref = key
        standing_qty = standing.get(key, 0)
        live_qty = live_by_key.get(key, 0)
        if abs(live_qty - standing_qty) > QUANTITY_EPSILON_MILLI:
            theirs_keys.add(key)
            theirs_skus.add(sku_id)
            if (
                group_ref
                and key not in standing
                and sku_id in wanted
                and sku_id not in existing_edits
            ):
                # Part of what is needed, through a list or recipe. It says nothing about the rest.
                continue
            preserved.append(
                PreservedHumanLine(
                    sku_id=sku_id,
                    reason=Reason("cart_sync.human_edit_preserved", {"quantity": live_qty // 1000}),
                    human_quantity_milli=live_qty,
                )
            )
        elif sku_id in active_human_skus:
            theirs_keys.add(key)
            preserved.append(
                PreservedHumanLine(
                    sku_id=sku_id,
                    reason=Reason("cart_sync.human_edit_preserved", {"quantity": live_qty // 1000}),
                    human_quantity_milli=live_qty,
                )
            )

    # Something the household added earlier and has now taken out again stays out.
    for sku_id in sorted(retracted):
        human_q = existing_edits[sku_id][2]
        key = (sku_id, "")
        if (human_q or 0) > 0 and live_by_sku.get(sku_id, 0) == 0 and sku_id not in theirs_skus:
            theirs_keys.add(key)
            theirs_skus.add(sku_id)
            preserved.append(
                PreservedHumanLine(
                    sku_id=sku_id,
                    reason=Reason("cart_sync.human_edit_preserved", {"quantity": 0}),
                    human_quantity_milli=0,
                )
            )

    return HumanEditDetection(
        mass_empty=False,
        theirs_keys=frozenset(theirs_keys),
        theirs_skus=frozenset(theirs_skus),
        preserved_lines=tuple(preserved),
        retracted_skus=frozenset(retracted),
    )


def compute_own_deltas(
    plan: CartWritePlan,
    standing: Mapping[tuple[SkuId, str], int],
    live: LiveCartState,
    theirs_keys: frozenset[tuple[SkuId, str]],
) -> tuple[list[AppliedCartDelta], list[str], dict[tuple[SkuId, str], int]]:
    """Compute own-additions-only deltas, stale recipe removals, and target agent ownership."""
    live_by_key: dict[tuple[SkuId, str], int] = {}
    ref_by_sku: dict[SkuId, str] = {}
    for ln in live.lines:
        key = (ln.sku_id, ln.group_ref)
        live_by_key[key] = live_by_key.get(key, 0) + ln.quantity_milli
        ref_by_sku[ln.sku_id] = ln.store_ref

    override_allowed = plan.authority in ("local_cli", "confirmed_code")

    desired_by_key: dict[tuple[SkuId, str], tuple[int, str]] = {}
    for dl in plan.desired_lines:
        group_ref = dl.from_recipe_id or dl.from_list_ref or ""
        desired_by_key[(dl.sku_id, group_ref)] = (dl.quantity_milli, dl.store_ref)
        ref_by_sku[dl.sku_id] = dl.store_ref

    deltas: list[AppliedCartDelta] = []
    target_ownership: dict[tuple[SkuId, str], int] = dict(standing)

    if plan.source == "compose":
        household_qty: dict[SkuId, int] = {}
        for (sku_id, group_ref), qty in live_by_key.items():
            if group_ref and (sku_id, group_ref) not in standing:
                household_qty[sku_id] = household_qty.get(sku_id, 0) + qty
        candidate_keys = sorted(set(standing) | set(desired_by_key))
        for key in candidate_keys:
            sku_id, group_ref = key
            if key in theirs_keys:
                # A rebuild never undoes what the household did in the store, whoever starts it.
                continue
            live_qty = live_by_key.get(key, 0)
            target_qty = desired_by_key[key][0] if key in desired_by_key else 0
            # What the household put in through a list or recipe covers the same need.
            target_qty = max(0, target_qty - household_qty.get(sku_id, 0))
            if target_qty == 0 and key not in standing:
                continue
            if target_qty > 0:
                target_ownership[key] = target_qty
            else:
                target_ownership.pop(key, None)
            if target_qty != live_qty:
                store_ref = (
                    desired_by_key[key][1]
                    if key in desired_by_key
                    else ref_by_sku.get(sku_id, str(sku_id))
                )
                deltas.append(
                    AppliedCartDelta(
                        sku_id=sku_id,
                        store_ref=store_ref,
                        group_ref=group_ref,
                        expected_live_milli=live_qty,
                        before_quantity_milli=live_qty,
                        after_quantity_milli=target_qty,
                        delta_milli=target_qty - live_qty,
                    )
                )
    else:
        for key in sorted(desired_by_key):
            sku_id, group_ref = key
            if key in theirs_keys and not override_allowed:
                continue
            target_qty, store_ref = desired_by_key[key]
            live_qty = live_by_key.get(key, 0)
            # Only withdraw own past additions when target_qty == 0 unless local override.
            if target_qty == 0 and key not in standing and not override_allowed:
                continue
            if target_qty > 0:
                target_ownership[key] = target_qty
            else:
                target_ownership.pop(key, None)
            if target_qty != live_qty:
                deltas.append(
                    AppliedCartDelta(
                        sku_id=sku_id,
                        store_ref=store_ref,
                        group_ref=group_ref,
                        expected_live_milli=live_qty,
                        before_quantity_milli=live_qty,
                        after_quantity_milli=target_qty,
                        delta_milli=target_qty - live_qty,
                    )
                )

    # Stale store recipe groups removed ONLY when complete live and standing groups match exactly.
    remove_recipe_refs: list[str] = []
    if plan.source == "compose":
        desired_groups = {group_ref for _sid, group_ref in desired_by_key if group_ref}
        standing_groups: dict[str, list[tuple[SkuId, str]]] = {}
        for key in standing:
            if key[1]:
                standing_groups.setdefault(key[1], []).append(key)
        live_groups: dict[str, set[tuple[SkuId, str]]] = {}
        for key, qty in live_by_key.items():
            if qty > 0 and key[1]:
                live_groups.setdefault(key[1], set()).add(key)
        for group_ref in sorted(standing_groups):
            if group_ref in desired_groups:
                continue
            keys = standing_groups[group_ref]
            if live_groups.get(group_ref, set()) == set(keys) and all(
                k not in theirs_keys and live_by_key.get(k, 0) == standing[k] for k in keys
            ):
                remove_recipe_refs.append(group_ref)

    return deltas, remove_recipe_refs, target_ownership


def order_deltas_reductions_first(
    deltas: Sequence[AppliedCartDelta],
) -> tuple[AppliedCartDelta, ...]:
    """Order reductions strictly before increases (deterministic tie-break)."""
    return tuple(
        sorted(
            deltas,
            key=lambda d: (0 if d.delta_milli <= 0 else 1, d.sku_id, d.group_ref),
        )
    )
