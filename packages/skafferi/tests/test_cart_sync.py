# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.cart_sync (Spec 03 §7)."""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta

from skafferi.cart_sync import (
    AmendOrderRequest,
    ApplyCartContext,
    WriteLedgerEntry,
    apply_cart,
    compute_own_deltas,
    detect_human_edits,
    evaluate_budget_watch,
    order_deltas_reductions_first,
    plan_amend_order,
    take_back,
)
from skafferi.composer import ProposalLine
from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.cart_contract import (
    AppliedCartDelta,
    ApplyCartResult,
    CartGatewayError,
    CartWritePlan,
    DesiredCartLine,
    LimitsSnapshot,
    LiveCartLine,
    LiveCartState,
    PreservedHumanLine,
)
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason

_HH = HouseholdId("hh_cs")
_ODA = StoreKey("oda")
_T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
_D0 = date(2026, 3, 2)


class _FakeGateway:
    def __init__(
        self,
        live: LiveCartState,
        quotes: dict[SkuId, tuple[bool | None, Money | None]] | None = None,
        *,
        partial_fail: bool = False,
        drift_live: LiveCartState | None = None,
        drift_error: bool = False,
        auth_error: bool = False,
    ) -> None:
        self.live = live
        self.quotes = quotes or {}
        self.partial_fail = partial_fail
        self.drift_live = drift_live
        self.drift_error = drift_error
        self.auth_error = auth_error
        self.calls: list[str] = []

    async def read_live_cart(self, household_id: HouseholdId, store_key: StoreKey) -> LiveCartState:
        _ = (household_id, store_key)
        self.calls.append("read_live_cart")
        if self.auth_error:
            raise CartGatewayError("auth_failed", "login required")
        if self.drift_live is not None and self.calls.count("read_live_cart") > 1:
            return self.drift_live
        return self.live

    async def check_availability_and_prices(
        self, store_key: StoreKey, sku_ids: Sequence[SkuId]
    ) -> Mapping[SkuId, tuple[bool | None, Money | None]]:
        _ = store_key
        self.calls.append("check_quotes")
        return {sid: self.quotes.get(sid, (True, Money(5000, "NOK"))) for sid in sku_ids}

    async def apply_deltas(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        deltas: Sequence[AppliedCartDelta],
        remove_recipe_refs: Sequence[str],
    ) -> tuple[tuple[AppliedCartDelta, ...], LiveCartState, bool]:
        _ = (household_id, store_key, remove_recipe_refs)
        self.calls.append("apply_deltas")
        if self.drift_error:
            raise CartGatewayError("drift", "cart drifted")
        if self.partial_fail:
            return tuple(deltas[:1]), self.live, False
        return tuple(deltas), self.live, True


class _FakeStore:
    def __init__(
        self,
        *,
        standing: dict[tuple[SkuId, str], int] | None = None,
        edits: dict[SkuId, tuple[str, int | None, int | None]] | None = None,
        verdicts: dict[SkuId, tuple[AllergenVerdict, Reason | None]] | None = None,
    ) -> None:
        self.standing = dict(standing or {})
        self.edits = dict(edits or {})
        self.verdicts = dict(verdicts or {})
        self.idem: dict[str, ApplyCartResult] = {}
        self.order: list[str] = []
        self.amend_only_flags: list[bool] = []

    def lookup_idempotency(
        self, household_id: HouseholdId, key: str, args_sha256: str | None
    ) -> ApplyCartResult | None:
        _ = (household_id, args_sha256)
        return self.idem.get(key)

    def record_idempotency(
        self,
        household_id: HouseholdId,
        key: str,
        args_sha256: str | None,
        result: ApplyCartResult,
    ) -> None:
        _ = (household_id, args_sha256)
        self.idem[key] = result

    def read_standing_baseline(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> Mapping[tuple[SkuId, str], int]:
        _ = (household_id, store_key, cycle_id)
        return dict(self.standing)

    def read_human_edits(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> Mapping[SkuId, tuple[str, int | None, int | None]]:
        _ = (household_id, store_key, cycle_id)
        return dict(self.edits)

    def record_human_edits(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        edits: Sequence[PreservedHumanLine],
        at: datetime,
    ) -> None:
        _ = (household_id, store_key, cycle_id, edits, at)
        self.order.append("record_human_edits")

    def evaluate_hard_rules(
        self, household_id: HouseholdId, sku_ids: Sequence[SkuId], at: datetime
    ) -> Mapping[SkuId, tuple[AllergenVerdict, Reason | None]]:
        _ = (household_id, at)
        return {sid: self.verdicts.get(sid, (AllergenVerdict.ALLOW, None)) for sid in sku_ids}

    def record_write_intent(
        self,
        write_id: str,
        plan: CartWritePlan,
        snapshot_sha256: str,
        before_ownership: Mapping[tuple[SkuId, str], int],
        target_ownership: Mapping[tuple[SkuId, str], int],
        at: datetime,
    ) -> None:
        _ = (write_id, plan, snapshot_sha256, before_ownership, target_ownership, at)
        self.order.append("record_write_intent")

    def finalize_write_ledger(
        self,
        write_id: str,
        status: str,
        verified_deltas: Sequence[AppliedCartDelta],
        at: datetime,
    ) -> None:
        _ = (write_id, status, verified_deltas, at)
        self.order.append("finalize_write_ledger")

    def set_baseline(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        absolute_agent_lines: Mapping[tuple[SkuId, str], int],
        proposal_id: int | None,
        written_at: datetime,
        *,
        amend_only: bool,
    ) -> None:
        _ = (household_id, store_key, cycle_id, proposal_id, written_at)
        self.order.append("set_baseline")
        self.amend_only_flags.append(amend_only)
        self.standing = dict(absolute_agent_lines)

    def store_cart(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cart: LiveCartState,
        at: datetime,
    ) -> None:
        _ = (household_id, store_key, cart, at)
        self.order.append("store_cart")

    def acknowledge(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str, at: datetime
    ) -> None:
        _ = (household_id, store_key, cycle_id, at)
        self.order.append("acknowledge")


def _limits(
    *,
    enabled: bool = True,
    max_amount: int | None = 500_000,
    max_line_qty: int = 20_000,
    decomm: bool = False,
) -> LimitsSnapshot:
    return LimitsSnapshot(
        enabled=enabled,
        halted_reason="" if enabled else "stopped",
        max_cart_amount=None if max_amount is None else Money(max_amount, "NOK"),
        max_line_quantity=max_line_qty,
        decommissioned=decomm,
    )


def _live(
    lines: tuple[LiveCartLine, ...] = (),
    *,
    fee: int | None = 0,
    placed: bool = False,
    sha: str = "snap1",
) -> LiveCartState:
    return LiveCartState(
        snapshot_sha256=sha,
        lines=lines,
        delivery_fee_minor=fee,
        currency="NOK",
        placed_order_after_baseline=placed,
    )


def _plan(
    desired: tuple[DesiredCartLine, ...],
    *,
    dry_run: bool = False,
    idem: str | None = None,
) -> CartWritePlan:
    return CartWritePlan(
        household_id=_HH,
        store_key=_ODA,
        cycle_id="c1",
        source="compose",
        authority="automated",
        desired_lines=desired,
        recipe_groups=(),
        idempotency_key=idem,
        args_sha256=None,
        dry_run=dry_run,
    )


def _line(sid: int, qty: int = 1000, price: int = 5000) -> DesiredCartLine:
    return DesiredCartLine(
        SkuId(sid), str(sid), qty, False, Reason("consumption.staple_due"), unit_price_minor=price
    )


def test_apply_cart_kill_switch_auth_order_placed_ceiling_and_idempotency() -> None:
    live_ok = _live()
    gw = _FakeGateway(live_ok)
    st = _FakeStore()

    # Kill switch
    res_ks = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(enabled=False), gw, st), _plan((_line(1),))
        )
    )
    assert res_ks.status == "blocked_kill_switch"

    # Auth required
    res_auth = asyncio.run(
        apply_cart(
            ApplyCartContext(
                _T0, _D0, "c1", 1, _limits(), _FakeGateway(live_ok, auth_error=True), st
            ),
            _plan((_line(1),)),
        )
    )
    assert res_auth.status == "blocked_auth"

    # Order already placed
    res_op = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(), _FakeGateway(_live(placed=True)), st),
            _plan((_line(1),)),
        )
    )
    assert res_op.status == "blocked_order_placed"

    # Missing delivery fee fails closed
    res_nf = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(), _FakeGateway(_live(fee=None)), st),
            _plan((_line(1),)),
        )
    )
    assert res_nf.status == "blocked_ceiling"

    # Missing max_cart_amount fails closed
    res_nc = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(max_amount=None), gw, st),
            _plan((_line(1),)),
        )
    )
    assert res_nc.status == "blocked_ceiling"

    # Dry run never calls apply_deltas
    gw_dry = _FakeGateway(live_ok)
    res_dry = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw_dry, _FakeStore()),
            _plan((_line(1),), dry_run=True),
        )
    )
    assert res_dry.status == "dry_run"
    assert "apply_deltas" not in gw_dry.calls

    # Full write strict post-write ordering + idempotency replay
    gw_w = _FakeGateway(live_ok)
    st_w = _FakeStore()
    ctx_w = ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw_w, st_w)
    res_ok = asyncio.run(apply_cart(ctx_w, _plan((_line(1),), idem="k1")))
    assert res_ok.status == "applied"
    assert st_w.order == [
        "record_write_intent",
        "set_baseline",
        "store_cart",
        "acknowledge",
        "finalize_write_ledger",
    ]
    res_rep = asyncio.run(apply_cart(ctx_w, _plan((_line(1),), idem="k1")))
    assert res_rep == res_ok
    assert gw_w.calls.count("apply_deltas") == 1


def test_apply_cart_drift_partial_write_mass_empty_and_union_diff() -> None:
    # Mass-empty retains baseline
    standing = {(SkuId(i), ""): 1000 for i in range(1, 11)}
    det = detect_human_edits(standing, _live(), {})
    assert det.mass_empty is True

    # Union diff preserves live-absent removal and retracts reverted edit
    st_small = {(SkuId(1), ""): 1000, (SkuId(2), ""): 1000}
    live_rem = _live(lines=(LiveCartLine(SkuId(2), "2", "", 1000, 5000, "NOK"),))
    det2 = detect_human_edits(
        st_small,
        live_rem,
        existing_edits={SkuId(2): ("more", 1000, 2000)},
    )
    assert SkuId(1) in det2.theirs_skus
    assert SkuId(2) in det2.retracted_skus

    # Drift detection blocks write
    live1 = _live(lines=(LiveCartLine(SkuId(1), "1", "", 1000, 5000, "NOK"),), sha="s1")
    live2 = _live(lines=(LiveCartLine(SkuId(1), "1", "", 2000, 5000, "NOK"),), sha="s2")
    gw_drift = _FakeGateway(live1, drift_live=live2, drift_error=True)
    res_dr = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw_drift, _FakeStore()),
            _plan((_line(2),)),
        )
    )
    assert res_dr.status == "blocked_drift"

    # Partial write sets amend_only=True
    gw_pf = _FakeGateway(_live(), partial_fail=True)
    st_pf = _FakeStore()
    res_pf = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw_pf, st_pf),
            _plan((_line(1), _line(2))),
        )
    )
    assert res_pf.status == "partial_failure"
    assert st_pf.amend_only_flags == [True]


def test_reductions_first_take_back_amend_order_and_budget_watch() -> None:
    d_inc = AppliedCartDelta(SkuId(1), "1", "", 0, 0, 1000, 1000)
    d_dec = AppliedCartDelta(SkuId(2), "2", "", 2000, 2000, 1000, -1000)
    ordered = order_deltas_reductions_first((d_inc, d_dec))
    assert ordered[0].delta_milli < 0
    assert ordered[1].delta_milli > 0

    entry = WriteLedgerEntry("w1", _HH, _ODA, "c1", "applied", (d_inc,))
    gw = _FakeGateway(_live(lines=(LiveCartLine(SkuId(1), "1", "", 1000, 5000, "NOK"),)))
    st = _FakeStore(standing={(SkuId(1), ""): 1000})
    tb = asyncio.run(take_back(ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw, st), entry))
    assert tb.status == "applied"

    # amend_order blocks automated authority and unparseable cutoff
    blocked_auto = plan_amend_order(
        AmendOrderRequest("automated", _T0, _T0 + timedelta(hours=2), {}, {}, {})
    )
    assert blocked_auto.allowed is False
    blocked_cut = plan_amend_order(AmendOrderRequest("local_cli", _T0, None, {}, {}, {}))
    assert blocked_cut.allowed is False
    ok_amend = plan_amend_order(
        AmendOrderRequest(
            "local_cli",
            _T0,
            _T0 + timedelta(hours=2),
            baseline_milli={SkuId(1): 3000},
            wanted_milli={SkuId(1): 1000},
            live_cart_milli={SkuId(1): 1000},
        )
    )
    assert ok_amend.allowed is True
    assert ok_amend.live_cart_reductions_milli == {SkuId(1): 1000}
    assert ok_amend.post_checkout_removals_milli == {SkuId(1): 1000}

    # Budget watch debouncing
    pl = ProposalLine(
        SkuId(1),
        "1",
        "Vare",
        1000,
        "staple",
        "staple",
        Reason("consumption.staple_due"),
        20_000,
        "NOK",
        False,
        0.8,
        0.7,
    )
    w1 = evaluate_budget_watch(
        live_total_minor=120_000,
        target_minor=100_000,
        plan_ceiling_minor=90_000,
        currency="NOK",
        proposal_lines=(pl,),
        previous_state="ok",
    )
    assert w1.state == "trim"
    assert w1.should_notify is True
    w2 = evaluate_budget_watch(
        live_total_minor=120_000,
        target_minor=100_000,
        plan_ceiling_minor=90_000,
        currency="NOK",
        proposal_lines=(pl,),
        previous_state="trim",
    )
    assert w2.state == "trim"
    assert w2.should_notify is False


def test_missing_allergen_verdict_and_unchanged_agent_line_fail_closed() -> None:
    class _EmptyVerdictStore(_FakeStore):
        def evaluate_hard_rules(
            self, household_id: HouseholdId, sku_ids: Sequence[SkuId], at: datetime
        ) -> Mapping[SkuId, tuple[AllergenVerdict, Reason | None]]:
            _ = (household_id, sku_ids, at)
            return {}

    # Missing verdict for a locked priced addition MUST fail closed before calling apply_deltas.
    gw_missing = _FakeGateway(_live())
    st_missing = _EmptyVerdictStore()
    locked_add = DesiredCartLine(
        SkuId(1), "1", 1000, True, Reason("meals.dinner_ingredient"), unit_price_minor=5000
    )
    res_missing = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw_missing, st_missing),
            _plan((locked_add,)),
        )
    )
    assert res_missing.status == "blocked_allergen"
    assert "apply_deltas" not in gw_missing.calls

    # Missing verdict for an unlocked compose addition drops it instead of writing it.
    gw_drop = _FakeGateway(_live())
    res_drop = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw_drop, st_missing),
            _plan((_line(1),)),
        )
    )
    assert res_drop.applied_deltas == ()

    # Unchanged locked agent-owned line already in live cart MUST fail closed on non-ALLOW verdict.
    gw_unchanged = _FakeGateway(_live(lines=(LiveCartLine(SkuId(1), "1", "", 1000, 5000, "NOK"),)))
    st_unchanged = _FakeStore(
        standing={(SkuId(1), ""): 1000},
        verdicts={SkuId(1): (AllergenVerdict.BLOCK, Reason("cart_sync.allergen_blocked"))},
    )
    locked_line = DesiredCartLine(
        SkuId(1), "1", 1000, True, Reason("meals.dinner_ingredient"), unit_price_minor=5000
    )
    res_unchanged = asyncio.run(
        apply_cart(
            ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw_unchanged, st_unchanged),
            _plan((locked_line,)),
        )
    )
    assert res_unchanged.status == "blocked_allergen"
    assert "apply_deltas" not in gw_unchanged.calls


def test_take_back_preserves_concurrent_human_edit_and_group_extra_line() -> None:
    d_inc = AppliedCartDelta(SkuId(1), "1", "", 0, 0, 1000, 1000)
    entry = WriteLedgerEntry("w1", _HH, _ODA, "c1", "applied", (d_inc,))
    # Human changed quantity from 1 -> 2 before rollback executes; MUST NOT delete their line.
    gw = _FakeGateway(_live(lines=(LiveCartLine(SkuId(1), "1", "", 2000, 5000, "NOK"),)))
    st = _FakeStore(standing={(SkuId(1), ""): 1000})
    tb = asyncio.run(take_back(ApplyCartContext(_T0, _D0, "c1", 1, _limits(), gw, st), entry))
    assert tb.status == "applied"
    assert tb.applied_deltas == ()
    assert "apply_deltas" not in gw.calls

    # Stale recipe group with an extra household line MUST NOT be removed.
    standing_grp = {(SkuId(1), "rg1"): 1000}
    live_grp = _live(
        lines=(
            LiveCartLine(SkuId(1), "1", "rg1", 1000, 5000, "NOK"),
            LiveCartLine(SkuId(2), "2", "rg1", 1000, 4000, "NOK"),
        )
    )
    _deltas, remove_refs, _ownership = compute_own_deltas(
        _plan(()), standing_grp, live_grp, frozenset()
    )
    assert remove_refs == []
