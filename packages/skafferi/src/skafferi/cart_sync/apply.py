# SPDX-License-Identifier: Apache-2.0

"""Single guarded apply_cart seam, safe take_back rollback, and amend_order planner."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal, localcontext

from skafferi.cart_sync.diff import (
    compute_own_deltas,
    detect_human_edits,
    order_deltas_reductions_first,
)
from skafferi.cart_sync.ports import (
    AmendOrderPlan,
    AmendOrderRequest,
    ApplyCartContext,
    WriteLedgerEntry,
)
from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.cart_contract import (
    AppliedCartDelta,
    ApplyCartResult,
    ApplyCartStatus,
    CartBlocker,
    CartGatewayError,
    CartWritePlan,
    DesiredCartLine,
    LiveCartState,
)
from skafferi.identity.ids import SkuId
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason

_MAX_COMPOSE_DROP_PASSES = 4


def _line_minor(unit_price_minor: int, quantity_milli: int) -> int:
    with localcontext() as ctx:
        ctx.prec = max(
            ctx.prec,
            len(str(unit_price_minor)) + len(str(quantity_milli)) + 16,
        )
        return int(
            (Decimal(unit_price_minor) * Decimal(quantity_milli) / Decimal(1000)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )


def _deterministic_write_id(
    plan: CartWritePlan,
    snapshot_sha256: str,
    now_iso: str,
) -> str:
    payload = {
        "household_id": str(plan.household_id),
        "store_key": str(plan.store_key),
        "cycle_id": plan.cycle_id,
        "source": plan.source,
        "snapshot_sha256": snapshot_sha256,
        "now": now_iso,
        "desired": [
            (int(d.sku_id), d.from_recipe_id or d.from_list_ref or "", d.quantity_milli)
            for d in plan.desired_lines
        ],
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"cw_{digest[:24]}"


def _compute_absolute_agent_lines(
    standing: Mapping[tuple[SkuId, str], int],
    verified_deltas: Sequence[AppliedCartDelta],
    post_cart: LiveCartState,
    theirs_keys: frozenset[tuple[SkuId, str]],
) -> dict[tuple[SkuId, str], int]:
    """Compute complete absolute agent-owned (sku_id, group_ref) -> quantity_milli map."""
    post_by_key: dict[tuple[SkuId, str], int] = {}
    for ln in post_cart.lines:
        key = (ln.sku_id, ln.group_ref)
        post_by_key[key] = post_by_key.get(key, 0) + ln.quantity_milli

    result: dict[tuple[SkuId, str], int] = {
        key: qty for key, qty in standing.items() if key not in theirs_keys and qty > 0
    }
    for d in verified_deltas:
        key = (d.sku_id, d.group_ref)
        actual = post_by_key.get(key, d.after_quantity_milli)
        if actual > 0:
            result[key] = actual
        else:
            result.pop(key, None)
    return result


async def apply_cart(
    ctx: ApplyCartContext,
    plan: CartWritePlan,
    *,
    ledger_match_milli: Mapping[tuple[SkuId, str], int] | None = None,
) -> ApplyCartResult:
    """Execute the single guarded cart-write seam (Spec 03 §7.2)."""
    # Step 1: Decommission and kill-switch gate
    if ctx.limits.decommissioned:
        reason = Reason("instance.decommissioned", {"moved_to": ctx.limits.halted_reason or "-"})
        return ApplyCartResult(
            status="blocked_kill_switch",
            applied_deltas=(),
            projected_total=None,
            human_lines_preserved=(),
            blockers=(CartBlocker(code=reason.code, reason=reason),),
            baseline_updated=False,
        )
    if not ctx.limits.enabled:
        reason = Reason("cart_sync.kill_switch_active")
        return ApplyCartResult(
            status="blocked_kill_switch",
            applied_deltas=(),
            projected_total=None,
            human_lines_preserved=(),
            blockers=(CartBlocker(code=reason.code, reason=reason),),
            baseline_updated=False,
        )

    # Step 2: Idempotency check
    if plan.idempotency_key is not None:
        cached = ctx.store.lookup_idempotency(
            plan.household_id, plan.idempotency_key, plan.args_sha256
        )
        if cached is not None:
            return cached

    # Step 3: Fresh live cart read & auth/order-placed guard
    try:
        live = await ctx.gateway.read_live_cart(plan.household_id, plan.store_key)
    except CartGatewayError as exc:
        if exc.code == "auth_failed":
            reason = Reason("cart_sync.auth_required")
            return ApplyCartResult(
                status="blocked_auth",
                applied_deltas=(),
                projected_total=None,
                human_lines_preserved=(),
                blockers=(CartBlocker(code=reason.code, reason=reason),),
                baseline_updated=False,
            )
        raise

    if live.placed_order_after_baseline and plan.source == "compose":
        reason = Reason("cart_sync.order_already_placed")
        return ApplyCartResult(
            status="blocked_order_placed",
            applied_deltas=(),
            projected_total=None,
            human_lines_preserved=(),
            blockers=(CartBlocker(code=reason.code, reason=reason),),
            baseline_updated=False,
        )

    # Step 4: Human-edit detection & protection
    standing = ctx.store.read_standing_baseline(plan.household_id, plan.store_key, ctx.cycle_id)
    existing_edits = ctx.store.read_human_edits(plan.household_id, plan.store_key, ctx.cycle_id)
    wanted = frozenset(
        dl.sku_id for dl in plan.desired_lines if plan.source == "compose" and dl.quantity_milli > 0
    )
    detection = detect_human_edits(standing, live, existing_edits, wanted)
    if detection.mass_empty and plan.authority in ("local_cli", "confirmed_code"):
        # The household confirmed the rebuild, so the emptied lines are no longer standing.
        live_keys = {(ln.sku_id, ln.group_ref) for ln in live.lines if ln.quantity_milli > 0}
        standing = {key: qty for key, qty in standing.items() if key in live_keys}
        in_cart = {sku_id for sku_id, _group in live_keys}
        existing_edits = {
            sku_id: edit
            for sku_id, edit in existing_edits.items()
            if edit[0] == "removed" or sku_id in in_cart
        }
        detection = detect_human_edits(standing, live, existing_edits, wanted)
    if detection.mass_empty:
        if plan.source == "compose":
            reason = Reason("cart_sync.mass_empty_retained")
            return ApplyCartResult(
                status="blocked_mass_empty",
                applied_deltas=(),
                projected_total=None,
                human_lines_preserved=(),
                blockers=(CartBlocker(code=reason.code, reason=reason),),
                baseline_updated=False,
            )
    elif detection.preserved_lines:
        ctx.store.record_human_edits(
            plan.household_id,
            plan.store_key,
            ctx.cycle_id,
            detection.preserved_lines,
            ctx.now,
        )

    # Step 5 & 6: Own-additions-only deltas + fresh complete projected validation
    live_by_key: dict[tuple[SkuId, str], int] = {}
    live_currency_by_key: dict[tuple[SkuId, str], str] = {}
    live_price_by_key: dict[tuple[SkuId, str], int | None] = {}
    for ln in live.lines:
        key = (ln.sku_id, ln.group_ref)
        live_by_key[key] = live_by_key.get(key, 0) + ln.quantity_milli
        live_currency_by_key[key] = ln.currency
        if key not in live_price_by_key:
            live_price_by_key[key] = ln.unit_price_minor
        elif ln.unit_price_minor is None or live_price_by_key[key] is None:
            # Fail closed if any fragment of this (sku_id, group_ref) lacks a live price.
            live_price_by_key[key] = None
        else:
            live_price_by_key[key] = ln.unit_price_minor

    desired_lines = list(plan.desired_lines)
    if ledger_match_milli is not None:
        desired_lines = [
            dl
            for dl in desired_lines
            if (key := (dl.sku_id, dl.from_recipe_id or dl.from_list_ref or ""))
            in ledger_match_milli
            and live_by_key.get(key, 0) == ledger_match_milli[key]
        ]
        if not desired_lines:
            return ApplyCartResult(
                status="applied",
                applied_deltas=(),
                projected_total=None,
                human_lines_preserved=detection.preserved_lines,
                blockers=(),
                baseline_updated=False,
                write_id=None,
            )

    locked_by_key: dict[tuple[SkuId, str], bool] = {
        (dl.sku_id, dl.from_recipe_id or dl.from_list_ref or ""): dl.locked for dl in desired_lines
    }
    name_by_sku: dict[SkuId, str] = {ln.sku_id: ln.store_ref for ln in live.lines}
    for dl in desired_lines:
        name_by_sku.setdefault(dl.sku_id, dl.store_ref)

    max_passes = _MAX_COMPOSE_DROP_PASSES if plan.source == "compose" else 1
    deltas: list[AppliedCartDelta] = []
    remove_recipe_refs: list[str] = []
    target_ownership: dict[tuple[SkuId, str], int] = {}
    projected_total: Money | None = None
    blockers: list[CartBlocker] = []
    block_status: ApplyCartStatus | None = None
    cached_quotes: dict[SkuId, tuple[bool | None, Money | None]] = {}

    for _attempt in range(max_passes):
        active_plan = CartWritePlan(
            household_id=plan.household_id,
            store_key=plan.store_key,
            cycle_id=plan.cycle_id,
            source=plan.source,
            authority=plan.authority,
            desired_lines=tuple(desired_lines),
            recipe_groups=plan.recipe_groups,
            idempotency_key=plan.idempotency_key,
            args_sha256=plan.args_sha256,
            dry_run=plan.dry_run,
        )
        deltas, remove_recipe_refs, target_ownership = compute_own_deltas(
            active_plan, standing, live, detection.theirs_keys
        )

        # Build projected cart
        proj_by_key = dict(live_by_key)
        for d in deltas:
            key = (d.sku_id, d.group_ref)
            if d.after_quantity_milli > 0:
                proj_by_key[key] = d.after_quantity_milli
            else:
                proj_by_key.pop(key, None)

        active_sku_ids = sorted({sku_id for (sku_id, _grp), qty in proj_by_key.items() if qty > 0})
        delta_sku_ids = sorted({d.sku_id for d in deltas})
        owned_sku_ids = sorted(
            {sku_id for (sku_id, _grp), qty in target_ownership.items() if qty > 0}
        )
        check_sku_ids = sorted(set(active_sku_ids) | set(delta_sku_ids) | set(owned_sku_ids))

        # Fetch live catalog quotes for changed SKUs, agent-owned SKUs (to refresh safety/GTIN
        # metadata before hard-rule evaluation), and any active line lacking a live cart price.
        # Unchanged, already-priced household lines reuse their live cart price from read_live_cart.
        agent_owned_skus = {
            sku_id
            for key, qty in target_ownership.items()
            if qty > 0 and key not in detection.theirs_keys
            for sku_id in (key[0],)
        }
        unpriced_active_skus = {
            sku_id
            for (sku_id, grp), qty in proj_by_key.items()
            if qty > 0
            and (
                live_price_by_key.get((sku_id, grp)) is None
                or live_currency_by_key.get((sku_id, grp), live.currency) != live.currency
            )
        }
        quote_sku_ids = sorted(
            (set(delta_sku_ids) | agent_owned_skus | unpriced_active_skus) - set(cached_quotes)
        )
        if quote_sku_ids:
            new_quotes = await ctx.gateway.check_availability_and_prices(
                plan.store_key, quote_sku_ids
            )
            cached_quotes.update(new_quotes)
        fresh_quotes = cached_quotes
        hard_evals = ctx.store.evaluate_hard_rules(plan.household_id, check_sku_ids, ctx.now)

        has_increase_or_add = any(d.delta_milli > 0 for d in deltas)
        drop_keys: set[tuple[SkuId, str]] = set()
        pass_blockers: list[CartBlocker] = []
        pass_status: ApplyCartStatus | None = None

        # Per-line qty and availability checks on changed lines
        max_line_milli = ctx.limits.max_line_quantity * 1000
        for d in deltas:
            key = (d.sku_id, d.group_ref)
            is_locked = locked_by_key.get(key, True)
            if d.after_quantity_milli > max_line_milli:
                reason = Reason(
                    "cart_sync.line_qty_exceeded",
                    {"max_qty": ctx.limits.max_line_quantity},
                )
                if plan.source == "compose" and not is_locked and _attempt < max_passes - 1:
                    drop_keys.add(key)
                    continue
                pass_blockers.append(CartBlocker(code=reason.code, reason=reason, sku_id=d.sku_id))
                pass_status = pass_status or "blocked_ceiling"
            if d.after_quantity_milli > 0:
                avail, _price = fresh_quotes.get(d.sku_id, (None, None))
                if avail is False:
                    reason = Reason(
                        "cart_sync.sku_sold_out",
                        {"item": name_by_sku.get(d.sku_id, d.store_ref)},
                    )
                    if plan.source == "compose" and not is_locked and _attempt < max_passes - 1:
                        drop_keys.add(key)
                        continue
                    pass_blockers.append(
                        CartBlocker(code=reason.code, reason=reason, sku_id=d.sku_id)
                    )
                    pass_status = pass_status or "blocked_sold_out"

        # Fail-closed hard-rule/allergen check on EVERY agent-owned projected line
        # (including unchanged agent lines, never deleting/blocking household-owned lines).
        # On take_back, only inspect lines that remain positive in delta_after_by_key.
        delta_after_by_key = {(d.sku_id, d.group_ref): d.after_quantity_milli for d in deltas}
        if plan.source == "take_back":
            agent_check_keys = sorted(
                key
                for key, qty in delta_after_by_key.items()
                if qty > 0 and key not in detection.theirs_keys
            )
        else:
            agent_check_keys = sorted(
                {
                    key
                    for key, qty in target_ownership.items()
                    if qty > 0 and key not in detection.theirs_keys
                }
                | {
                    key
                    for key, qty in delta_after_by_key.items()
                    if qty > 0 and key not in detection.theirs_keys
                }
            )
        for key in agent_check_keys:
            sku_id, _grp = key
            verdict, _h_reason = hard_evals.get(
                sku_id,
                (AllergenVerdict.ASK, Reason("cart_sync.allergen_blocked")),
            )
            if verdict is not AllergenVerdict.ALLOW:
                reason = Reason("cart_sync.allergen_blocked")
                is_locked = locked_by_key.get(key, True)
                if plan.source == "compose" and not is_locked and _attempt < max_passes - 1:
                    drop_keys.add(key)
                    continue
                pass_blockers.append(CartBlocker(code=reason.code, reason=reason, sku_id=sku_id))
                pass_status = pass_status or "blocked_allergen"

        if drop_keys and _attempt < max_passes - 1:
            desired_lines = [
                dl
                for dl in desired_lines
                if (dl.sku_id, dl.from_recipe_id or dl.from_list_ref or "") not in drop_keys
            ]
            continue

        # Complete same-currency quote BEFORE ceiling comparison for spend-increasing writes
        if has_increase_or_add:
            if ctx.limits.max_cart_amount is None:
                reason = Reason("cart_sync.ceiling_unconfigured")
                pass_blockers.append(CartBlocker(code=reason.code, reason=reason))
                pass_status = pass_status or "blocked_ceiling"
            elif live.delivery_fee_minor is None:
                reason = Reason("cart_sync.unknown_fee_fail_closed")
                pass_blockers.append(CartBlocker(code=reason.code, reason=reason))
                pass_status = pass_status or "blocked_ceiling"
            else:
                ceiling = ctx.limits.max_cart_amount
                subtotal_minor = 0
                quote_failed = False
                resolved_unit_minor: dict[tuple[SkuId, str], int] = {}
                for (sku_id, grp), qty in sorted(proj_by_key.items()):
                    if qty <= 0:
                        continue
                    _avail, fresh_price = fresh_quotes.get(sku_id, (None, None))
                    unit_price: Money | None
                    live_key_price = live_price_by_key.get((sku_id, grp))
                    if fresh_price is not None:
                        unit_price = fresh_price
                    elif live_key_price is not None:
                        unit_price = Money(
                            live_key_price,
                            live_currency_by_key.get((sku_id, grp), live.currency),
                        )
                    else:
                        unit_price = None
                    if unit_price is None or unit_price.currency != ceiling.currency:
                        reason = Reason("cart_sync.unpriced_line_fail_closed")
                        is_locked = locked_by_key.get((sku_id, grp), True)
                        if (
                            plan.source == "compose"
                            and not is_locked
                            and (sku_id, grp) in locked_by_key
                            and _attempt < max_passes - 1
                        ):
                            drop_keys.add((sku_id, grp))
                            quote_failed = True
                            continue
                        pass_blockers.append(
                            CartBlocker(code=reason.code, reason=reason, sku_id=sku_id)
                        )
                        pass_status = pass_status or "blocked_ceiling"
                        quote_failed = True
                        continue
                    resolved_unit_minor[(sku_id, grp)] = unit_price.amount_minor
                    subtotal_minor += _line_minor(unit_price.amount_minor, qty)

                if drop_keys and _attempt < max_passes - 1:
                    desired_lines = [
                        dl
                        for dl in desired_lines
                        if (dl.sku_id, dl.from_recipe_id or dl.from_list_ref or "") not in drop_keys
                    ]
                    continue

                if not quote_failed and live.currency == ceiling.currency:
                    projected_total = Money(
                        subtotal_minor + live.delivery_fee_minor, ceiling.currency
                    )
                    if projected_total > ceiling:
                        if plan.source == "compose" and _attempt < max_passes - 1:
                            # Trim lowest-priority unlocked agent lines to fit the ceiling.
                            trimmable: list[
                                tuple[float, int, int, str, tuple[SkuId, str], int]
                            ] = []
                            for dl in desired_lines:
                                dl_key = (dl.sku_id, dl.from_recipe_id or dl.from_list_ref or "")
                                if dl.locked or dl_key in detection.theirs_keys:
                                    continue
                                qty = proj_by_key.get(dl_key, 0)
                                u_minor = resolved_unit_minor.get(dl_key)
                                if qty <= 0 or u_minor is None:
                                    continue
                                line_cost = _line_minor(u_minor, qty)
                                if line_cost > 0:
                                    trimmable.append(
                                        (
                                            dl.score,
                                            -u_minor,
                                            int(dl.sku_id),
                                            dl_key[1],
                                            dl_key,
                                            line_cost,
                                        )
                                    )
                            trimmable.sort()
                            excess = projected_total.amount_minor - ceiling.amount_minor
                            ceiling_drops: set[tuple[SkuId, str]] = set()
                            for _, _, _, _, dl_key, line_cost in trimmable:
                                if excess <= 0:
                                    break
                                ceiling_drops.add(dl_key)
                                excess -= line_cost
                            if ceiling_drops and excess <= 0:
                                desired_lines = [
                                    dl
                                    for dl in desired_lines
                                    if (dl.sku_id, dl.from_recipe_id or dl.from_list_ref or "")
                                    not in ceiling_drops
                                ]
                                continue
                        reason = Reason(
                            "cart_sync.ceiling_exceeded",
                            {"total": projected_total, "ceiling": ceiling},
                        )
                        pass_blockers.append(CartBlocker(code=reason.code, reason=reason))
                        pass_status = pass_status or "blocked_ceiling"
                elif not quote_failed and live.currency != ceiling.currency:
                    reason = Reason("cart_sync.unpriced_line_fail_closed")
                    pass_blockers.append(CartBlocker(code=reason.code, reason=reason))
                    pass_status = pass_status or "blocked_ceiling"
        elif live.delivery_fee_minor is not None:
            subtotal_minor = 0
            all_priced = True
            for (sku_id, grp), qty in sorted(proj_by_key.items()):
                if qty <= 0:
                    continue
                _avail, fresh_price = fresh_quotes.get(sku_id, (None, None))
                live_key_price = live_price_by_key.get((sku_id, grp))
                if fresh_price is not None and fresh_price.currency == live.currency:
                    subtotal_minor += _line_minor(fresh_price.amount_minor, qty)
                elif live_key_price is not None:
                    subtotal_minor += _line_minor(live_key_price, qty)
                else:
                    all_priced = False
                    break
            if all_priced:
                projected_total = Money(subtotal_minor + live.delivery_fee_minor, live.currency)

        blockers = pass_blockers
        block_status = pass_status
        break

    if block_status is not None:
        return ApplyCartResult(
            status=block_status,
            applied_deltas=(),
            projected_total=projected_total,
            human_lines_preserved=detection.preserved_lines,
            blockers=tuple(blockers),
            baseline_updated=False,
        )

    ordered_deltas = order_deltas_reductions_first(deltas)

    # Step 7: Dry-run return
    if plan.dry_run:
        return ApplyCartResult(
            status="dry_run",
            applied_deltas=ordered_deltas,
            projected_total=projected_total,
            human_lines_preserved=detection.preserved_lines,
            blockers=(),
            baseline_updated=False,
        )

    # Step 8: Pre-I/O intent ledger & ordered provider execution
    write_id = _deterministic_write_id(plan, live.snapshot_sha256, ctx.now.isoformat())
    ctx.store.record_write_intent(
        write_id,
        plan,
        live.snapshot_sha256,
        standing,
        target_ownership,
        ctx.now,
    )

    try:
        verified_deltas, post_cart, complete_ok = await ctx.gateway.apply_deltas(
            plan.household_id,
            plan.store_key,
            ordered_deltas,
            remove_recipe_refs,
        )
    except CartGatewayError as exc:
        if exc.code == "drift":
            ctx.store.finalize_write_ledger(write_id, "aborted", (), ctx.now)
            reason = Reason("cart_sync.drift_detected")
            return ApplyCartResult(
                status="blocked_drift",
                applied_deltas=(),
                projected_total=projected_total,
                human_lines_preserved=detection.preserved_lines,
                blockers=(CartBlocker(code=reason.code, reason=reason),),
                baseline_updated=False,
                write_id=write_id,
            )
        if exc.code == "auth_failed":
            ctx.store.finalize_write_ledger(write_id, "aborted", (), ctx.now)
            reason = Reason("cart_sync.auth_required")
            return ApplyCartResult(
                status="blocked_auth",
                applied_deltas=(),
                projected_total=projected_total,
                human_lines_preserved=detection.preserved_lines,
                blockers=(CartBlocker(code=reason.code, reason=reason),),
                baseline_updated=False,
                write_id=write_id,
            )
        ctx.store.finalize_write_ledger(write_id, "aborted", (), ctx.now)
        raise

    absolute_agent_lines = _compute_absolute_agent_lines(
        standing, verified_deltas, post_cart, detection.theirs_keys
    )

    # Step 9: Strict post-write persistence order
    if not complete_ok:
        ctx.store.set_baseline(
            plan.household_id,
            plan.store_key,
            ctx.cycle_id,
            absolute_agent_lines,
            ctx.proposal_id,
            ctx.now,
            amend_only=True,
        )
        ctx.store.store_cart(plan.household_id, plan.store_key, post_cart, ctx.now)
        ctx.store.finalize_write_ledger(write_id, "partial_failure", verified_deltas, ctx.now)
        reason = Reason("cart_sync.partial_write_failure")
        return ApplyCartResult(
            status="partial_failure",
            applied_deltas=verified_deltas,
            projected_total=projected_total,
            human_lines_preserved=detection.preserved_lines,
            blockers=(CartBlocker(code=reason.code, reason=reason),),
            baseline_updated=True,
            write_id=write_id,
        )

    amend_only = plan.source != "compose"
    # 1. set_baseline -> 2. store_cart -> 3. acknowledge -> 4. finalize_write_ledger('applied')
    ctx.store.set_baseline(
        plan.household_id,
        plan.store_key,
        ctx.cycle_id,
        absolute_agent_lines,
        ctx.proposal_id,
        ctx.now,
        amend_only=amend_only,
    )
    ctx.store.store_cart(plan.household_id, plan.store_key, post_cart, ctx.now)
    ctx.store.acknowledge(plan.household_id, plan.store_key, ctx.cycle_id, ctx.now)
    ctx.store.finalize_write_ledger(write_id, "applied", verified_deltas, ctx.now)

    result = ApplyCartResult(
        status="applied",
        applied_deltas=verified_deltas,
        projected_total=projected_total,
        human_lines_preserved=detection.preserved_lines,
        blockers=(),
        baseline_updated=True,
        write_id=write_id,
    )
    if plan.idempotency_key is not None:
        ctx.store.record_idempotency(
            plan.household_id, plan.idempotency_key, plan.args_sha256, result
        )
    return result


async def take_back(
    ctx: ApplyCartContext,
    entry: WriteLedgerEntry,
) -> ApplyCartResult:
    """Withdraw only exact (sku_id, group_ref) lines still matching the ledger on one snapshot."""
    withdraw_lines: list[DesiredCartLine] = []
    ledger_match: dict[tuple[SkuId, str], int] = {}
    for d in entry.verified_deltas:
        if d.after_quantity_milli <= 0:
            continue
        key = (d.sku_id, d.group_ref)
        ledger_match[key] = d.after_quantity_milli
        withdraw_lines.append(
            DesiredCartLine(
                sku_id=d.sku_id,
                store_ref=d.store_ref,
                quantity_milli=d.before_quantity_milli,
                locked=False,
                reason=Reason("cart_sync.human_edit_preserved", {"quantity": 0}),
                from_recipe_id=d.group_ref or None,
            )
        )

    if not withdraw_lines:
        return ApplyCartResult(
            status="applied",
            applied_deltas=(),
            projected_total=None,
            human_lines_preserved=(),
            blockers=(),
            baseline_updated=False,
            write_id=entry.write_id,
        )

    plan = CartWritePlan(
        household_id=entry.household_id,
        store_key=entry.store_key,
        cycle_id=entry.cycle_id,
        source="take_back",
        authority="automated",
        desired_lines=tuple(withdraw_lines),
        recipe_groups=(),
        idempotency_key=None,
        args_sha256=None,
        dry_run=False,
    )
    res = await apply_cart(ctx, plan, ledger_match_milli=ledger_match)
    if res.status == "applied" and res.applied_deltas:
        ctx.store.finalize_write_ledger(entry.write_id, "rolled_back", res.applied_deltas, ctx.now)
    return res


def plan_amend_order(req: AmendOrderRequest) -> AmendOrderPlan:
    """Plan live-first then post-checkout removals with strict authority and cutoff guards."""
    if req.authority not in ("local_cli", "confirmed_code"):
        return AmendOrderPlan(
            allowed=False,
            live_cart_reductions_milli={},
            post_checkout_removals_milli={},
            blocker=Reason("cart_sync.auth_required"),
        )
    if req.cutoff_at is None or req.now >= req.cutoff_at:
        return AmendOrderPlan(
            allowed=False,
            live_cart_reductions_milli={},
            post_checkout_removals_milli={},
            blocker=Reason("cart_sync.order_already_placed"),
        )

    live_reductions: dict[SkuId, int] = {}
    post_removals: dict[SkuId, int] = {}

    for sku_id in sorted(req.baseline_milli):
        base_qty = req.baseline_milli[sku_id]
        wanted_qty = req.wanted_milli.get(sku_id, 0)
        dinner_drop = max(0, base_qty - wanted_qty)
        if dinner_drop <= 0:
            continue
        live_qty = max(0, req.live_cart_milli.get(sku_id, 0))
        from_live = min(dinner_drop, live_qty)
        if from_live > 0:
            live_reductions[sku_id] = from_live
        remaining = dinner_drop - from_live
        if remaining > 0:
            post_removals[sku_id] = remaining

    return AmendOrderPlan(
        allowed=True,
        live_cart_reductions_milli=live_reductions,
        post_checkout_removals_milli=post_removals,
    )
