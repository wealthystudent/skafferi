# SPDX-License-Identifier: Apache-2.0

"""RetroService: F20 deterministic settlement, scorecards, guarded lessons, and undo."""

import json
import secrets
import statistics
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, cast

from skafferi.clock import format_utc, order_time, parse_utc
from skafferi.composer.models import ProposalLine
from skafferi.consumption.classification import compute_otsu_threshold
from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.household import Provenance
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.purchases import RemovalOrigin
from skafferi.identity.reason import Reason
from skafferi.learning.lessons import validate_and_draft_lesson
from skafferi.learning.models import (
    EvidenceFeedback,
    EvidenceSignal,
    LessonKind,
    PosteriorState,
    SwapLookupSku,
)
from skafferi.learning.posteriors import update_posteriors
from skafferi.learning.reconcile import build_scorecard, extract_body_signals, reconcile_delivery
from skafferi.learning.reestimate import compute_reestimations
from skafferi.services.cycles import drop_top_ups, list_main_orders
from skafferi.services.guards import ServiceError, ServiceGuards
from skafferi.store.cart_repo import (
    bind_write_ledger_purchase,
    evaluate_skus_hard_rules,
    find_matching_applied_write_ledger,
    get_cart_proposal,
    get_latest_cart_proposal,
    get_latest_offers_for_skus,
    get_sku_by_id,
)
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    close_household_rule,
    close_product_policy,
    close_substitution,
    create_question,
    get_active_rule,
    get_feedback_row,
    get_learned_lesson,
    get_reconciliation_for_cycle,
    insert_implicit_signal,
    insert_learned_lesson,
    insert_message,
    list_active_substitutions,
    list_learning_posteriors,
    list_open_questions,
    list_recent_implicit_signals,
    list_recent_scorecards,
    list_unshown_lessons,
    mark_lesson_undone,
    mark_lessons_shown,
    save_reconciliation_and_scorecard,
    upsert_household_rule,
    upsert_household_setting,
    upsert_learning_posterior,
    upsert_product_policy,
    upsert_substitution,
)
from skafferi.store.sql import (
    SQL_PURCHASE_EVENT_GET_BY_ID,
    SQL_PURCHASE_EVENT_LIST_OPEN,
    SQL_PURCHASE_EVENT_UPDATE_STATUS,
    SQL_PURCHASE_LINE_LIST_FOR_PURCHASE,
    SQL_PURCHASE_LINE_REMOVAL_LIST_FOR_PURCHASE,
    SQL_RECONCILIATIONS_GET_BY_PURCHASE,
    SQL_SKU_COUNT_FOR_STORE,
    SQL_SKU_LIST_FOR_STORE,
)

_PROVENANCE_BY_NAME: dict[str, Provenance] = {
    "default": Provenance.DEFAULT,
    "inferred": Provenance.INFERRED,
    "observed": Provenance.OBSERVED,
    "stated": Provenance.STATED,
}


def _list_top_up_ids(db: Database, *, household_id: HouseholdId, store_key: StoreKey) -> set[int]:
    """Orders far smaller than the usual shop: they say nothing about its rhythm."""
    orders = list_main_orders(db, household_id=household_id, store_key=store_key, since=date.min)
    kept = {o.purchase_id for o in drop_top_ups(orders)}
    return {o.purchase_id for o in orders} - kept


class RetroService:
    """Deterministic post-delivery settlement, retro evidence, and guarded self-learning."""

    def __init__(
        self,
        *,
        db: Database,
        guards: ServiceGuards,
        store_key: StoreKey,
        currency: str,
    ) -> None:
        self._db = db
        self._guards = guards
        self._store_key = store_key
        self._currency = currency

    @property
    def household_id(self) -> HouseholdId:
        return self._guards.household_id

    async def settle_delivery(
        self,
        *,
        purchase_id: int,
        cycle_id: str,
        cycle_anchor_on: date,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
    ) -> dict[str, object]:
        """F20 deterministic settlement into reconciliations, scorecards, signals, posteriors."""

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            # Purchase-level idempotency check prevents double reconciliation across cycles.
            existing_by_purchase = self._db.connection.execute(
                SQL_RECONCILIATIONS_GET_BY_PURCHASE, (str(self.household_id), purchase_id)
            ).fetchone()
            if existing_by_purchase is not None:
                with self._db.transaction() as conn:
                    now_iso = format_utc(now)
                    conn.execute(
                        SQL_PURCHASE_EVENT_UPDATE_STATUS,
                        ("settled", None, now_iso, now_iso, purchase_id),
                    )
                return {
                    "already_settled": True,
                    "cycle_id": str(existing_by_purchase[1]),
                    "purchase_id": purchase_id,
                }

            existing = get_reconciliation_for_cycle(self._db, self.household_id, cycle_id)
            if existing is not None:
                return {"already_settled": True, "cycle_id": cycle_id}

            purchase_row = self._db.connection.execute(
                SQL_PURCHASE_EVENT_GET_BY_ID, (str(self.household_id), purchase_id)
            ).fetchone()
            purchase_status = str(purchase_row[6]) if purchase_row is not None else "delivered"
            ordered_at_dt: datetime | None = None
            if purchase_row is not None and purchase_row[7] is not None:
                try:
                    ordered_at_dt = order_time(str(purchase_row[7]))
                except ValueError:
                    ordered_at_dt = None

            window_start = datetime.combine(
                cycle_anchor_on - timedelta(days=10), time(0, 0), tzinfo=UTC
            )
            default_end = datetime.combine(
                cycle_anchor_on + timedelta(days=1), time(23, 59, 59), tzinfo=UTC
            )
            window_end = (
                ordered_at_dt
                if ordered_at_dt is not None and window_start <= ordered_at_dt <= default_end
                else default_end
            )

            matched = find_matching_applied_write_ledger(
                self._db,
                self.household_id,
                self._store_key,
                cycle_id=cycle_id,
                window_start=window_start,
                window_end=window_end,
            )
            if matched is None:
                # Spec 03 §8.1: unwritten proposals are never reconciled.
                with self._db.transaction() as conn:
                    now_iso = format_utc(now)
                    conn.execute(
                        SQL_PURCHASE_EVENT_UPDATE_STATUS,
                        ("settled", None, now_iso, now_iso, purchase_id),
                    )
                return {"settled": True, "reconciled": False, "reason": "no_verified_write"}

            ledger, ledger_proposal_id, verified_agent_milli = matched
            matched_cycle_id = ledger.cycle_id
            if matched_cycle_id != cycle_id:
                existing_matched = get_reconciliation_for_cycle(
                    self._db, self.household_id, matched_cycle_id
                )
                if existing_matched is not None:
                    with self._db.transaction() as conn:
                        now_iso = format_utc(now)
                        conn.execute(
                            SQL_PURCHASE_EVENT_UPDATE_STATUS,
                            ("settled", None, now_iso, now_iso, purchase_id),
                        )
                    return {
                        "settled": True,
                        "reconciled": False,
                        "reason": "cycle_already_reconciled",
                        "cycle_id": matched_cycle_id,
                    }

            ordered_rows = self._db.connection.execute(
                SQL_PURCHASE_LINE_LIST_FOR_PURCHASE, (purchase_id,)
            ).fetchall()
            if not ordered_rows:
                if purchase_status == "cancelled":
                    with self._db.transaction() as conn:
                        now_iso = format_utc(now)
                        conn.execute(
                            SQL_PURCHASE_EVENT_UPDATE_STATUS,
                            ("settled", None, now_iso, now_iso, purchase_id),
                        )
                    return {"settled": True, "reconciled": False, "reason": "cancelled"}
                # Never reconcile a header-only order with zero lines; wait for line sync.
                return {
                    "settled": False,
                    "reconciled": False,
                    "reason": "missing_purchase_lines",
                    "purchase_id": purchase_id,
                }

            proposal = (
                get_cart_proposal(self._db, self.household_id, ledger_proposal_id)
                if ledger_proposal_id is not None
                else None
            )
            if proposal is None:
                proposal = get_latest_cart_proposal(
                    self._db, self.household_id, self._store_key, matched_cycle_id
                )
            if proposal is None:
                return {"settled": False, "reconciled": False, "reason": "no_proposal"}

            # Reconcile only verified written cart quantities so skipped sold-out items or
            # partial-write failures are never misattributed as household rejections.
            prop_by_sku = {ln.sku_id: ln for ln in proposal.lines}
            effective_proposed: list[ProposalLine] = []
            for sid, written_milli in sorted(
                verified_agent_milli.items(), key=lambda kv: int(kv[0])
            ):
                if written_milli <= 0:
                    continue
                orig_ln = prop_by_sku.get(sid)
                if orig_ln is not None:
                    effective_proposed.append(
                        ProposalLine(
                            sku_id=orig_ln.sku_id,
                            store_ref=orig_ln.store_ref,
                            name_snapshot=orig_ln.name_snapshot,
                            quantity_milli=written_milli,
                            layer=orig_ln.layer,
                            source=orig_ln.source,
                            reason=orig_ln.reason,
                            unit_price_minor=orig_ln.unit_price_minor,
                            currency=orig_ln.currency,
                            locked=orig_ln.locked,
                            confidence=orig_ln.confidence,
                            score=orig_ln.score,
                            from_recipe_id=orig_ln.from_recipe_id,
                        )
                    )
                else:
                    # Stand-in SKU added during sync that was not in the original proposal.
                    sku = get_sku_by_id(self._db, sid)
                    offers = get_latest_offers_for_skus(
                        self._db, (sid,), as_of_iso=format_utc(now + timedelta(seconds=1))
                    )
                    offer = offers.get(sid)
                    effective_proposed.append(
                        ProposalLine(
                            sku_id=sid,
                            store_ref=sku.ref if sku is not None else "",
                            name_snapshot=sku.name if sku is not None else f"sku:{int(sid)}",
                            quantity_milli=written_milli,
                            layer="dinner",
                            source="stand_in",
                            reason=Reason(
                                "inventory.stand_in_applied",
                                {"replacement": sku.name if sku is not None else str(int(sid))},
                            ),
                            unit_price_minor=offer[1] if offer is not None else None,
                            currency=offer[2] if offer is not None else self._currency,
                            locked=True,
                            confidence=1.0,
                            score=1.0,
                        )
                    )

            ordered_milli = {SkuId(int(r[1])): int(r[3]) for r in ordered_rows}
            ordered_gross = {SkuId(int(r[1])): int(r[4]) for r in ordered_rows}

            removal_rows = self._db.connection.execute(
                SQL_PURCHASE_LINE_REMOVAL_LIST_FOR_PURCHASE, (purchase_id,)
            ).fetchall()
            removals_by_origin: dict[tuple[SkuId, RemovalOrigin], int] = {}
            for rr in removal_rows:
                key = (SkuId(int(rr[1])), RemovalOrigin(str(rr[4])))
                removals_by_origin[key] = removals_by_origin.get(key, 0) + int(rr[3])

            all_sids = sorted({ln.sku_id for ln in effective_proposed} | set(ordered_milli))
            lookup: dict[SkuId, SwapLookupSku] = {}
            for sid in all_sids:
                sku = get_sku_by_id(self._db, sid)
                if sku is not None:
                    lookup[sid] = SwapLookupSku(sku_id=sid)

            rec_result = reconcile_delivery(
                cycle_id=matched_cycle_id,
                cycle_anchor_on=cycle_anchor_on,
                proposal_id=proposal.proposal_id,
                write_id=ledger.write_id,
                purchase_id=purchase_id,
                currency=self._currency,
                proposed_lines=tuple(effective_proposed),
                ordered_qty_milli=ordered_milli,
                ordered_gross_minor=ordered_gross,
                removals_by_origin=removals_by_origin,
                sku_meta=lookup,
                write_verified=True,
                created_at=now,
            )
            if rec_result is None:
                with self._db.transaction() as conn:
                    bind_write_ledger_purchase(self._db, ledger.write_id, purchase_id)
                    now_iso = format_utc(now)
                    conn.execute(
                        SQL_PURCHASE_EVENT_UPDATE_STATUS,
                        ("settled", None, now_iso, now_iso, purchase_id),
                    )
                return {"settled": True, "reconciled": False, "reason": "reconcile_skipped"}
            scorecard = build_scorecard(rec_result, computed_at=now)
            signals = extract_body_signals(rec_result, ordered_sku_ids=frozenset(ordered_milli))

            # Update posteriors once per cycle (F19 anti-double-counting).
            prior_rows = list_learning_posteriors(self._db, self.household_id)
            prior_map = {
                SkuId(int(str(r["sku_id"]))): PosteriorState(
                    sku_id=SkuId(int(str(r["sku_id"]))),
                    alpha=float(str(r["alpha"])),
                    beta=float(str(r["beta"])),
                    refusal_count=int(str(r["refusal_count"])),
                    qty_cap_milli=(
                        int(str(r["qty_cap_milli"])) if r["qty_cap_milli"] is not None else None
                    ),
                    swap_target_sku_id=(
                        SkuId(int(str(r["swap_target_sku_id"])))
                        if r["swap_target_sku_id"] is not None
                        else None
                    ),
                    swap_count=int(str(r["swap_count"])),
                    last_event_on=(
                        date.fromisoformat(str(r["last_event_on"]))
                        if r["last_event_on"] is not None
                        else None
                    ),
                )
                for r in prior_rows
            }
            updated_posteriors = update_posteriors(prior_map, rec_result)

            # Commit reconciliation, signals, posteriors, ledger binding, and status atomically.
            with self._db.transaction() as conn:
                save_reconciliation_and_scorecard(
                    self._db,
                    household_id=self.household_id,
                    cycle_id=matched_cycle_id,
                    cycle_anchor_on=cycle_anchor_on,
                    proposal_id=proposal.proposal_id,
                    write_id=ledger.write_id,
                    purchase_id=purchase_id,
                    exact_sku_recall=rec_result.exact_sku_recall,
                    equivalent_fulfillment=rec_result.equivalent_fulfillment,
                    precision_lines=rec_result.precision_lines,
                    precision_spend=scorecard.precision_spend if scorecard is not None else None,
                    fp_lines=rec_result.fp_lines,
                    unwanted_spend_minor=rec_result.unwanted_spend_minor,
                    household_added_minor=rec_result.household_added_minor,
                    unresolved_ingredients=rec_result.unresolved_ingredients,
                    currency=self._currency,
                    diff={
                        "lines": [
                            {
                                "sku_id": int(ln.sku_id),
                                "cause": ln.cause,
                                "proposed_milli": ln.proposed_milli,
                                "ordered_milli": ln.ordered_milli,
                            }
                            for ln in rec_result.lines
                        ]
                    },
                    now=now,
                )
                for sig in signals:
                    insert_implicit_signal(
                        self._db,
                        household_id=self.household_id,
                        kind=sig.kind,
                        source="body",
                        anchor_kind="sku",
                        anchor_id=str(int(sig.sku_id)) if sig.sku_id is not None else None,
                        sku_id=sig.sku_id,
                        recipe_id=None,
                        cycle_anchor_on=cycle_anchor_on,
                        detail={"cycle_id": matched_cycle_id},
                        now=now,
                    )
                for sid, st in updated_posteriors.items():
                    upsert_learning_posterior(
                        self._db,
                        household_id=self.household_id,
                        sku_id=sid,
                        cycle_id=matched_cycle_id,
                        alpha=st.alpha,
                        beta=st.beta,
                        refusal_count=st.refusal_count,
                        qty_cap_milli=st.qty_cap_milli,
                        swap_target_sku_id=st.swap_target_sku_id,
                        swap_count=st.swap_count,
                        last_event_on=st.last_event_on,
                        as_of_utc=now,
                        now=now,
                    )
                bind_write_ledger_purchase(self._db, ledger.write_id, purchase_id)
                now_iso = format_utc(now)
                conn.execute(
                    SQL_PURCHASE_EVENT_UPDATE_STATUS,
                    ("settled", None, now_iso, now_iso, purchase_id),
                )
            return {
                "settled": True,
                "reconciled": True,
                "cycle_id": matched_cycle_id,
                "precision_lines": rec_result.precision_lines,
                "exact_sku_recall": rec_result.exact_sku_recall,
                "signals_emitted": len(signals),
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=None,
            tool_or_job="reconcile",
            handler=_run,
            allow_when_kill_switched=True,
        )

    def get_retro_evidence(self, *, limit: int = 50) -> dict[str, object]:
        return {
            "scorecards": list(list_recent_scorecards(self._db, self.household_id, limit=12)),
            "signals": list(list_recent_implicit_signals(self._db, self.household_id, limit=limit)),
            "unshown_lessons": list(list_unshown_lessons(self._db, self.household_id)),
            "posteriors": list(list_learning_posteriors(self._db, self.household_id)),
        }

    def get_scorecard_history(self, *, limit: int = 12) -> list[dict[str, object]]:
        return list(list_recent_scorecards(self._db, self.household_id, limit=limit))

    async def file_learned_lesson(
        self,
        *,
        kind: LessonKind,
        target_key: str,
        summary_text: str,
        sku_id: SkuId | None = None,
        to_sku_id: SkuId | None = None,
        pattern: str | None = None,
        feedback_id: int | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """File a guarded learned_lesson enforcing all Spec 03 §8.4 / 00 §1.10 gates."""

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            raw_signals = list_recent_implicit_signals(self._db, self.household_id, limit=200)
            ev_signals = tuple(
                EvidenceSignal(
                    signal_id=int(str(s["signal_id"])),
                    kind=str(s["kind"]),
                    source=cast(Literal["body", "mcp"], str(s["source"])),
                    cycle_anchor_on=(
                        date.fromisoformat(str(s["cycle_anchor_on"]))
                        if s["cycle_anchor_on"] is not None
                        else None
                    ),
                    sku_id=SkuId(int(str(s["sku_id"]))) if s["sku_id"] is not None else None,
                )
                for s in raw_signals
                if sku_id is None or s["sku_id"] == int(sku_id)
            )

            ev_feedback: EvidenceFeedback | None = None
            if feedback_id is not None:
                fb = get_feedback_row(self._db, self.household_id, feedback_id)
                if fb is not None:
                    ev_feedback = EvidenceFeedback(
                        feedback_id=int(str(fb["feedback_id"])),
                        channel=str(fb["channel"]),
                        anchor_kind=str(fb["anchor_kind"]),
                        anchor_sku_id=(
                            SkuId(int(str(fb["anchor_sku_id"])))
                            if fb["anchor_sku_id"] is not None
                            else None
                        ),
                    )

            total_row = self._db.connection.execute(
                SQL_SKU_COUNT_FOR_STORE, (str(self._store_key),)
            ).fetchone()
            total_skus = int(total_row[0]) if total_row is not None else 0
            matched_skus = 0
            if kind == "soft_exclude" and pattern and total_skus > 0:
                rows = self._db.connection.execute(
                    SQL_SKU_LIST_FOR_STORE, (str(self._store_key),)
                ).fetchall()
                needle = pattern.strip().casefold()
                matched_skus = sum(1 for r in rows if needle in str(r[2]).casefold())

            sub_verdict = AllergenVerdict.ALLOW
            has_user_sub = False
            if kind == "substitution" and sku_id is not None and to_sku_id is not None:
                verdicts = evaluate_skus_hard_rules(self._db, self.household_id, (to_sku_id,), now)
                sub_verdict = verdicts.get(to_sku_id, (AllergenVerdict.ASK, None))[0]
                active_subs = list_active_substitutions(self._db, self.household_id)
                has_user_sub = any(
                    s["from_sku_id"] == int(sku_id) and s["reason"] == "user" for s in active_subs
                )

            try:
                draft = validate_and_draft_lesson(
                    kind=kind,
                    target_sku_id=sku_id,
                    target_pattern=pattern or (None if sku_id is not None else target_key),
                    to_sku_id=to_sku_id,
                    summary_text=summary_text,
                    signals=ev_signals,
                    feedback=ev_feedback,
                    has_user_substitution=has_user_sub,
                    target_allergen_verdict=sub_verdict,
                    soft_exclude_match_count=matched_skus,
                    catalogue_size=total_skus,
                )
            except ValueError as exc:
                raise ServiceError("retro.lesson_rejected", str(exc)) from exc

            lesson_id = f"les_{secrets.token_hex(6)}"
            prior_state: dict[str, object] = {"existed": False}
            if kind in ("human_managed", "weekly_cap", "slow_staple"):
                policy_id = f"learned:{kind}:{target_key[:32]}"
                upsert_product_policy(
                    self._db,
                    household_id=self.household_id,
                    policy_id=policy_id,
                    policy=kind,
                    sku_id=sku_id,
                    concept_pattern=None if sku_id is not None else target_key,
                    max_units_per_week_milli=1000 if kind == "weekly_cap" else None,
                    weeks_per_unit=6.0 if kind == "slow_staple" else None,
                    reason=summary_text,
                    source="learned",
                    now=now,
                )
                prior_state["policy_id"] = policy_id
            elif kind == "substitution" and sku_id is not None and to_sku_id is not None:
                upsert_substitution(
                    self._db,
                    household_id=self.household_id,
                    from_sku_id=sku_id,
                    to_sku_id=to_sku_id,
                    reason="learned",
                    confidence=0.7,
                    source="learned",
                    now=now,
                )
                prior_state["from_sku_id"] = int(sku_id)
            elif kind == "soft_exclude":
                rule_id = f"learned:soft_exclude:{target_key[:32]}"
                existing_rule = get_active_rule(self._db, self.household_id, rule_id)
                if existing_rule is not None and existing_rule.severity == "hard":
                    raise ServiceError(
                        "safety.local_cli_required",
                        f"Cannot overwrite active hard rule {rule_id!r} via learned lesson",
                    )
                upsert_household_rule(
                    self._db,
                    household_id=self.household_id,
                    rule_id=rule_id,
                    kind="exclude",
                    pattern=pattern or target_key,
                    match_on="name",
                    eu14_code=None,
                    severity="soft",
                    reason=summary_text,
                    source="learned",
                    now=now,
                    allow_hard_mutation=False,
                )
                prior_state["rule_id"] = rule_id

            insert_learned_lesson(
                self._db,
                household_id=self.household_id,
                lesson_id=lesson_id,
                kind=kind,
                target_table=draft.target_table,
                target_key=target_key,
                summary_reason_code="learning.lesson_filed",
                summary_params={"summary": summary_text},
                summary_text=summary_text,
                evidence=draft.evidence,
                prior_state=prior_state,
                now=now,
            )
            return {"lesson_id": lesson_id, "kind": kind, "filed": True}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="file_learned_lesson",
            handler=_run,
            args_for_hash={"kind": kind, "target_key": target_key, "summary_text": summary_text},
            idempotency_key=idempotency_key,
        )

    async def undo_learned_lesson(
        self,
        *,
        lesson_id: str,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            lesson = get_learned_lesson(self._db, self.household_id, lesson_id)
            if lesson is None:
                raise ServiceError("retro.lesson_not_found", f"Lesson {lesson_id!r} not found")
            if lesson["undone_at"] is not None:
                return {"lesson_id": lesson_id, "undone": False, "already_undone": True}

            prior = lesson["prior_state"]
            if isinstance(prior, dict):
                if isinstance(prior.get("policy_id"), str):
                    close_product_policy(
                        self._db,
                        household_id=self.household_id,
                        policy_id=prior["policy_id"],
                        now=now,
                    )
                if isinstance(prior.get("rule_id"), str):
                    target_rule = get_active_rule(self._db, self.household_id, prior["rule_id"])
                    if target_rule is not None:
                        if target_rule.severity == "hard":
                            raise ServiceError(
                                "safety.local_cli_required",
                                "Cannot close a hard rule via undo_learned_lesson",
                            )
                        if target_rule.source == "learned":
                            close_household_rule(
                                self._db,
                                household_id=self.household_id,
                                rule_id=prior["rule_id"],
                                now=now,
                                allow_hard_mutation=False,
                            )
                if isinstance(prior.get("from_sku_id"), int):
                    close_substitution(
                        self._db,
                        household_id=self.household_id,
                        from_sku_id=SkuId(prior["from_sku_id"]),
                        now=now,
                    )
            undone = mark_lesson_undone(
                self._db, household_id=self.household_id, lesson_id=lesson_id, now=now
            )
            return {"lesson_id": lesson_id, "undone": undone}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="undo_learned_lesson",
            handler=_run,
            args_for_hash={"lesson_id": lesson_id},
            idempotency_key=idempotency_key,
        )

    async def propose_retro_question(
        self,
        *,
        question_text: str,
        subject: str | None = None,
        expected_value_minor: int = 2500,
        options: Sequence[str] = (),
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            q = create_question(
                self._db,
                household_id=self.household_id,
                subject=subject,
                question_text=question_text.strip(),
                currency=self._currency,
                options=options,
                expected_value_minor=max(0, expected_value_minor),
                now=now,
            )
            return {"question_id": q.question_id, "expected_value_minor": q.expected_value_minor}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="propose_retro_question",
            handler=_run,
            args_for_hash={"question_text": question_text, "subject": subject},
            idempotency_key=idempotency_key,
        )

    async def record_turn(
        self,
        *,
        role: Literal["user", "agent"],
        content: str,
        channel: Literal["mcp", "cli", "notification", "t3", "assist", "ui"] = "mcp",
        author: str | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            mid = insert_message(
                self._db,
                household_id=self.household_id,
                role=role,
                content=content.strip(),
                channel=channel,
                author=author,
                now=now,
            )
            return {"message_id": mid, "recorded": True}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="record_turn",
            handler=_run,
            args_for_hash={"role": role, "content": content[:64]},
            idempotency_key=idempotency_key,
            allow_when_kill_switched=True,
        )

    async def mark_lessons_shown(
        self,
        *,
        lesson_ids: Sequence[str],
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            count = mark_lessons_shown(
                self._db, household_id=self.household_id, lesson_ids=lesson_ids, now=now
            )
            return {"marked_shown": count}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="mark_lessons_shown",
            handler=_run,
            args_for_hash={"lesson_ids": list(lesson_ids)},
            idempotency_key=idempotency_key,
            allow_when_kill_switched=True,
        )

    async def _settle_top_up(
        self,
        *,
        purchase_id: int,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
    ) -> dict[str, object]:
        """Mark an aged top-up order settled without proposal reconciliation."""

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            now_iso = now.isoformat().replace("+00:00", "Z")
            with self._db.transaction() as conn:
                conn.execute(
                    SQL_PURCHASE_EVENT_UPDATE_STATUS,
                    ("settled", None, now_iso, now_iso, purchase_id),
                )
            return {
                "settled": True,
                "reconciled": False,
                "reason": "top_up",
                "purchase_id": purchase_id,
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=None,
            tool_or_job="reconcile",
            handler=_run,
            allow_when_kill_switched=True,
        )

    async def settle_due_deliveries(self) -> list[dict[str, object]]:
        """Settle any delivered/placed orders that crossed occurred_on + 3 days."""
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        rows = self._db.connection.execute(
            SQL_PURCHASE_EVENT_LIST_OPEN, (str(self.household_id), str(self._store_key))
        ).fetchall()
        results: list[dict[str, object]] = []
        for r in rows:
            kind = str(r[2])
            if kind not in ("main_order", "top_up") or r[5] is None:
                continue
            occurred_on = date.fromisoformat(str(r[5]))
            if on < occurred_on + date.resolution * 3:
                continue
            purchase_id = int(r[0])
            if kind == "main_order":
                out = await self.settle_delivery(
                    purchase_id=purchase_id,
                    cycle_id=occurred_on.isoformat(),
                    cycle_anchor_on=occurred_on,
                    actor="scheduler",
                )
            else:
                out = await self._settle_top_up(
                    purchase_id=purchase_id,
                    actor="scheduler",
                )
            results.append(out)
        return results

    async def run_daily_reestimation(self) -> dict[str, object]:
        """F21 daily provenance-monotonic re-estimation and missed-delivery detection."""

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            # Load active settings + provenance so STATED settings are never overwritten.
            setting_rows = self._db.connection.execute(
                "SELECT key, value_json, provenance "
                "FROM household_setting "
                "WHERE household_id = ? AND effective_until IS NULL",
                (str(self.household_id),),
            ).fetchall()
            active_values: dict[str, object] = {}
            existing_prov: dict[str, Provenance] = {}
            for key_raw, val_raw, prov_raw in setting_rows:
                k = str(key_raw)
                try:
                    active_values[k] = json.loads(str(val_raw))
                except ValueError:
                    active_values[k] = val_raw
                existing_prov[k] = _PROVENANCE_BY_NAME.get(
                    str(prov_raw).casefold(), Provenance.DEFAULT
                )

            # Load settled/delivered store orders for threshold, cadence, hours, spend, organic.
            order_rows = self._db.connection.execute(
                "SELECT purchase_id, kind, occurred_on, occurred_at, total_minor, is_special_event "
                "FROM purchase_event "
                "WHERE household_id = ? AND store_key = ? "
                "  AND kind IN ('main_order', 'top_up') "
                "  AND status IN ('delivered', 'settled') "
                "ORDER BY occurred_on ASC, purchase_id ASC",
                (str(self.household_id), str(self._store_key)),
            ).fetchall()

            all_totals = [int(r[4]) for r in order_rows if int(r[4]) > 0 and not bool(int(r[5]))]
            otsu = compute_otsu_threshold(all_totals) if len(all_totals) >= 6 else None

            top_ups = _list_top_up_ids(
                self._db, household_id=self.household_id, store_key=self._store_key
            )
            main_dates: list[date] = []
            delivery_hours: list[int] = []
            main_totals: list[int] = []
            for r in order_rows:
                if bool(int(r[5])) or int(r[0]) in top_ups:
                    continue
                if str(r[1]) == "main_order":
                    if r[2] is not None:
                        main_dates.append(date.fromisoformat(str(r[2])))
                    if int(r[4]) > 0:
                        main_totals.append(int(r[4]))
                if r[3] is not None:
                    try:
                        dt = parse_utc(str(r[3])).astimezone(self._guards.timezone)
                        delivery_hours.append(dt.hour)
                    except ValueError:
                        pass

            unique_main_dates = sorted(set(main_dates))
            gaps = [
                float((unique_main_dates[i] - unique_main_dates[i - 1]).days)
                for i in range(1, len(unique_main_dates))
                if (unique_main_dates[i] - unique_main_dates[i - 1]).days > 0
            ]
            recent_median_spend: int | None = (
                round(float(statistics.median(main_totals[-8:]))) if len(main_totals) >= 4 else None
            )

            # Organic share over last 90 days of purchase lines.
            org_row = self._db.connection.execute(
                "SELECT COUNT(*), SUM(CASE WHEN s.is_organic = 1 THEN 1 ELSE 0 END) "
                "FROM purchase_line pl "
                "JOIN purchase_event pe ON pe.purchase_id = pl.purchase_id "
                "JOIN sku s ON s.sku_id = pl.sku_id "
                "WHERE pe.household_id = ? AND pe.store_key = ? "
                "  AND pe.status IN ('delivered', 'settled') "
                "  AND pe.occurred_on >= ?",
                (
                    str(self.household_id),
                    str(self._store_key),
                    (on - timedelta(days=90)).isoformat(),
                ),
            ).fetchone()
            organic_share: float | None = None
            if org_row is not None and int(org_row[0]) >= 10:
                organic_share = float(int(org_row[1] or 0)) / float(int(org_row[0]))

            # Recent household_added_minor from reconciliations.
            rec_rows = self._db.connection.execute(
                "SELECT household_added_minor FROM reconciliations "
                "WHERE household_id = ? "
                "ORDER BY cycle_anchor_on DESC, reconciliation_id DESC LIMIT 4",
                (str(self.household_id),),
            ).fetchall()
            recent_added = [int(r[0]) for r in reversed(rec_rows)]

            raw_target = active_values.get("budget_target_minor")
            budget_target_minor = (
                int(raw_target)
                if isinstance(raw_target, (int, float)) and int(raw_target) > 0
                else None
            )

            proposals = compute_reestimations(
                otsu_threshold_minor=otsu,
                main_order_gaps_days=gaps,
                delivery_hours=delivery_hours,
                recent_household_added_minor=recent_added,
                budget_target_minor=budget_target_minor,
                organic_share=organic_share,
                recent_median_spend_minor=recent_median_spend,
                existing_provenance=existing_prov,
            )

            applied_keys: list[str] = []
            drift_alerts: list[str] = []
            open_questions = list_open_questions(self._db, self.household_id)
            open_subjects = {q.subject for q in open_questions if q.subject}

            for prop in proposals:
                if prop.apply_allowed and active_values.get(prop.key) != prop.proposed_value:
                    upsert_household_setting(
                        self._db,
                        household_id=self.household_id,
                        key=prop.key,
                        value=prop.proposed_value,
                        provenance=prop.provenance,
                        source="bootstrap",
                        now=now,
                    )
                    applied_keys.append(prop.key)
                elif prop.drift_alert:
                    drift_alerts.append(prop.key)
                    subj = f"budget_drift:{on.strftime('%Y-%W')}"
                    if subj not in open_subjects and isinstance(prop.proposed_value, int):
                        target_major = (budget_target_minor or 0) / 100
                        recent_major = prop.proposed_value / 100
                        create_question(
                            self._db,
                            household_id=self.household_id,
                            subject=subj,
                            question_text=(
                                f"Recent main orders average {recent_major:.0f} {self._currency}, "
                                f"vs budget target {target_major:.0f} {self._currency}. "
                                "Update the weekly budget target?"
                            ),
                            currency=self._currency,
                            options=("Keep current target", "Update to recent average"),
                            expected_value_minor=abs(
                                prop.proposed_value - (budget_target_minor or 0)
                            ),
                            now=now,
                        )
                        open_subjects.add(subj)

            # Missed-order check: applied cart write whose cycle passed >2 days ago with no order.
            missed_questions: list[str] = []
            cutoff_created = (now - timedelta(days=2)).isoformat().replace("+00:00", "Z")
            oldest_created = (now - timedelta(days=14)).isoformat().replace("+00:00", "Z")
            unbound_writes = self._db.connection.execute(
                "SELECT DISTINCT cycle_id, MAX(created_at) AS written_at "
                "FROM cart_write_ledger "
                "WHERE household_id = ? AND store_key = ? "
                "  AND status IN ('applied', 'partial_failure') "
                "  AND bound_purchase_id IS NULL "
                "  AND created_at <= ? AND created_at >= ? "
                "  AND cycle_id NOT IN ("
                "SELECT cycle_id FROM reconciliations WHERE household_id = ?) "
                "GROUP BY cycle_id",
                (
                    str(self.household_id),
                    str(self._store_key),
                    cutoff_created,
                    oldest_created,
                    str(self.household_id),
                ),
            ).fetchall()
            for cid_raw, written_at_raw in unbound_writes:
                cid = str(cid_raw)
                subj = f"missed_order:{cid}"
                if subj in open_subjects:
                    continue
                try:
                    anchor_day = date.fromisoformat(cid)
                except ValueError:
                    continue
                if on < anchor_day + timedelta(days=2):
                    continue
                # Check if any non-cancelled order occurred around this cycle.
                order_near = self._db.connection.execute(
                    "SELECT COUNT(*) FROM purchase_event "
                    "WHERE household_id = ? AND store_key = ? AND status <> 'cancelled' "
                    "  AND (occurred_on BETWEEN ? AND ? OR ordered_at >= ?)",
                    (
                        str(self.household_id),
                        str(self._store_key),
                        (anchor_day - timedelta(days=1)).isoformat(),
                        (anchor_day + timedelta(days=6)).isoformat(),
                        str(written_at_raw),
                    ),
                ).fetchone()
                if order_near is not None and int(order_near[0]) > 0:
                    continue
                create_question(
                    self._db,
                    household_id=self.household_id,
                    subject=subj,
                    question_text=(
                        f"A cart was prepared for {cid}, but no store order was recorded. "
                        "Did you skip this delivery or shop elsewhere?"
                    ),
                    currency=self._currency,
                    options=("Skipped delivery", "Shopped in physical store", "Ordered later"),
                    expected_value_minor=3000,
                    now=now,
                )
                open_subjects.add(subj)
                missed_questions.append(cid)

            return {
                "applied_settings": applied_keys,
                "drift_alerts": drift_alerts,
                "missed_order_questions": missed_questions,
            }

        return await self._guards.run_mutating(
            actor="scheduler",
            scope=None,
            tool_or_job="daily_reestimate",
            handler=_run,
            allow_when_kill_switched=True,
        )
