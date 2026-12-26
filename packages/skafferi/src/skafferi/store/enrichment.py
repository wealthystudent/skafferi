# SPDX-License-Identifier: Apache-2.0

"""Kassal.app enrichment persistence, priority queue, and trust revocation (Spec 04 §3.2)."""

import hashlib
import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final, Literal, cast

from skafferi.clock import format_utc, parse_utc
from skafferi.identity.allergens import (
    AllergenLevel,
    AllergenRuleSpec,
    AllergenSource,
    AllergenVerdict,
    ClaimStatus,
    EffectiveAllergenStatus,
    Eu14Allergen,
    HouseholdSkuAllergen,
    SkuAllergen,
    SkuSafetyProfile,
    TrustBasis,
    TrustedSkuGrant,
    TrustScope,
    evaluate_hard_rules,
    resolve_effective_allergen_status,
)
from skafferi.identity.gtin import Gtin
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.taxonomy import Dept
from skafferi.store.db import Database, DatabaseError
from skafferi.store.sql import (
    SQL_ENRICHMENT_ACTIVE_POLICY_SKUS,
    SQL_ENRICHMENT_LATEST_KASSAL_BY_SKU,
    SQL_ENRICHMENT_PROPOSED_SKUS,
    SQL_ENRICHMENT_PURCHASE_COUNTS,
    SQL_ENRICHMENT_RECENT_PURCHASE_COUNTS,
    SQL_HOUSEHOLD_RULES_LIST_ACTIVE,
    SQL_HOUSEHOLD_SKU_ALLERGEN_LIST_FOR_SKU,
    SQL_HOUSEHOLD_TRUSTED_SKU_ACTIVE_FOR_SKU_CODE,
    SQL_HOUSEHOLD_TRUSTED_SKU_LIST_ACTIVE,
    SQL_HOUSEHOLD_TRUSTED_SKU_REVOKE,
    SQL_INBOX_ITEM_UPSERT,
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_POLL_STATE_SELECT,
    SQL_POLL_STATE_UPSERT,
    SQL_SKU_ALLERGEN_LIST_FOR_SKU,
    SQL_SKU_ALLERGEN_UPSERT,
    SQL_SKU_ALLERGEN_WITHDRAW_ALL_KASSAL,
    SQL_SKU_ALLERGEN_WITHDRAW_KASSAL_CODE,
    SQL_SKU_GET_BY_ID,
    SQL_SKU_LIST_WITH_NON_RESTRICTED_GTIN,
)

ENRICHMENT_ATTEMPTS_TASK_KEY: Final[str] = "enrich:kassal:attempts"
_MAX_RECORDED_ATTEMPTS: Final[int] = 4_000


@dataclass(frozen=True, slots=True)
class KassalClaimInput:
    eu14_code: Eu14Allergen
    level: AllergenLevel


@dataclass(frozen=True, slots=True)
class KassalOfferInput:
    location_ref: str
    price: Money
    is_discounted: bool
    observed_on: date


@dataclass(frozen=True, slots=True)
class EnrichmentCandidate:
    sku_id: SkuId
    store_key: StoreKey
    ref: str
    name: str
    gtin: Gtin
    priority_tier: Literal[1, 2, 3]


@dataclass(frozen=True, slots=True)
class EnrichmentApplyResult:
    sku_id: SkuId
    gtin_raw: str
    claims_written: int
    offers_written: int
    revoked_grants: tuple[tuple[HouseholdId, Eu14Allergen], ...]
    inbox_warnings_created: int


def _load_sku_safety_profile(
    db: Database,
    *,
    household_id: HouseholdId,
    sku_id: SkuId,
    name: str,
    concept_key: str,
    dept: Dept,
    gtin_raw: str,
    active_grants_by_sku: dict[SkuId, list[TrustedSkuGrant]],
) -> SkuSafetyProfile:
    conn = db.connection
    shared_rows = conn.execute(SQL_SKU_ALLERGEN_LIST_FOR_SKU, (int(sku_id),)).fetchall()
    shared = tuple(
        SkuAllergen(
            sku_id=sku_id,
            eu14_code=Eu14Allergen(str(r[1])),
            level=AllergenLevel(str(r[2])),
            source=AllergenSource(str(r[3])),
            claim_status=ClaimStatus(str(r[4])),
            gtin_at_observation=str(r[5]) if r[5] is not None else None,
            observed_at=parse_utc(str(r[6])),
        )
        for r in shared_rows
    )

    hh_rows = conn.execute(
        SQL_HOUSEHOLD_SKU_ALLERGEN_LIST_FOR_SKU, (str(household_id), int(sku_id))
    ).fetchall()
    hh_claims = tuple(
        HouseholdSkuAllergen(
            sku_id=sku_id,
            eu14_code=Eu14Allergen(str(r[3])),
            level=AllergenLevel(str(r[4])),
            claim_status=ClaimStatus(str(r[5])),
            gtin_at_observation=str(r[6]) if r[6] is not None else None,
            evidence_revision=str(r[7]) if r[7] is not None else None,
            confirmed_via=cast(Literal["local_cli", "confirmed_code"], str(r[8])),
            observed_at=parse_utc(str(r[9])),
        )
        for r in hh_rows
    )

    return SkuSafetyProfile(
        sku_id=sku_id,
        name=name,
        concept_key=concept_key,
        dept=dept,
        gtin=gtin_raw,
        shared_claims=shared,
        household_claims=hh_claims,
        trust_grants=tuple(active_grants_by_sku.get(sku_id, ())),
    )


def load_enrichment_attempts(
    db: Database,
    household_id: HouseholdId,
) -> dict[str, datetime]:
    """Load persisted per-GTIN14 enrichment attempt timestamps from poll_state."""
    row = db.connection.execute(
        SQL_POLL_STATE_SELECT, (str(household_id), ENRICHMENT_ATTEMPTS_TASK_KEY)
    ).fetchone()
    if row is None:
        return {}
    try:
        parsed: object = json.loads(str(row[7]))
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    raw_attempts = parsed.get("attempts")
    if not isinstance(raw_attempts, dict):
        return {}
    out: dict[str, datetime] = {}
    for gtin14, raw_ts in raw_attempts.items():
        if not isinstance(gtin14, str) or not isinstance(raw_ts, str):
            continue
        try:
            out[gtin14] = parse_utc(raw_ts)
        except ValueError:
            continue
    return out


def record_enrichment_attempt(
    db: Database,
    *,
    household_id: HouseholdId,
    gtin: Gtin,
    now: datetime,
    found: bool,
) -> None:
    """Persist a per-GTIN14 enrichment lookup attempt (including misses) to prevent starvation."""
    now_iso = format_utc(now)
    attempts = load_enrichment_attempts(db, household_id)
    attempts[gtin.gtin14] = now.astimezone(UTC)
    if len(attempts) > _MAX_RECORDED_ATTEMPTS:
        keep = sorted(attempts.items(), key=lambda item: item[1], reverse=True)[
            :_MAX_RECORDED_ATTEMPTS
        ]
        attempts = dict(keep)
    payload = json.dumps(
        {
            "attempts": {k: format_utc(v) for k, v in sorted(attempts.items())},
            "last_gtin14": gtin.gtin14,
            "last_found": found,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    with db.transaction() as conn:
        conn.execute(
            SQL_POLL_STATE_UPSERT,
            (
                str(household_id),
                ENRICHMENT_ATTEMPTS_TASK_KEY,
                1,
                now_iso,
                now_iso,
                None,
                None,
                payload,
            ),
        )


def select_enrichment_candidates(
    db: Database,
    household_id: HouseholdId,
    *,
    now: datetime,
    stale_days: int = 30,
    attempt_backoff_days: int = 7,
    active_window_days: int = 180,
    candidate_sku_ids: Collection[SkuId] | None = None,
    limit: int = 50,
) -> tuple[EnrichmentCandidate, ...]:
    """Select GTIN-eligible SKUs in strict 3-tier enrichment priority order (Spec 04 §3.2).

    Tier 1: Household-relevant novel ASK-blocked SKUs (`allergen.novel_unknown_ask`)
            under active hard EU-14 rules.
    Tier 2: Grandfathered unknown SKUs (`basis='grandfathered_history'`).
    Tier 3: Top active household staples lacking recent `kassal` observations (> `stale_days`).

    Any GTIN14 already attempted within `attempt_backoff_days` (including misses or unchanged
    unknowns) is deferred so top tiers cannot starve lower tiers.
    """
    if limit <= 0:
        return ()

    conn = db.connection
    rules_rows = conn.execute(SQL_HOUSEHOLD_RULES_LIST_ACTIVE, (str(household_id),)).fetchall()
    hard_eu14_rules: list[AllergenRuleSpec] = []
    for r in rules_rows:
        kind = str(r[3])
        match_on = str(r[5])
        severity = str(r[7])
        if kind == "exclude" and severity == "hard" and match_on == "eu14" and r[6] is not None:
            hard_eu14_rules.append(
                AllergenRuleSpec(
                    rule_id=str(r[2]),
                    pattern=str(r[4]),
                    match_on="eu14",
                    eu14_code=Eu14Allergen(str(r[6])),
                    allow_may_contain=bool(int(r[8])),
                )
            )

    grants_rows = conn.execute(
        SQL_HOUSEHOLD_TRUSTED_SKU_LIST_ACTIVE, (str(household_id),)
    ).fetchall()
    grants_by_sku: dict[SkuId, list[TrustedSkuGrant]] = {}
    for g in grants_rows:
        sid = SkuId(int(g[1]))
        grants_by_sku.setdefault(sid, []).append(
            TrustedSkuGrant(
                sku_id=sid,
                eu14_code=Eu14Allergen(str(g[2])),
                basis=TrustBasis(str(g[3])),
                trust_scope=TrustScope(str(g[4])),
                gtin_at_grant=str(g[5]) if g[5] is not None else None,
                granted_at=parse_utc(str(g[6])),
                revoked_at=parse_utc(str(g[7])) if g[7] is not None else None,
            )
        )

    purchase_counts = {
        SkuId(int(r[0])): int(r[1])
        for r in conn.execute(SQL_ENRICHMENT_PURCHASE_COUNTS, (str(household_id),)).fetchall()
    }
    active_since_iso = (now.astimezone(UTC).date() - timedelta(days=active_window_days)).isoformat()
    recent_purchase_counts = {
        SkuId(int(r[0])): int(r[1])
        for r in conn.execute(
            SQL_ENRICHMENT_RECENT_PURCHASE_COUNTS, (str(household_id), active_since_iso)
        ).fetchall()
    }
    proposed_skus = {
        SkuId(int(r[0]))
        for r in conn.execute(SQL_ENRICHMENT_PROPOSED_SKUS, (str(household_id),)).fetchall()
    }
    human_managed_skus: set[SkuId] = set()
    active_policy_staples: set[SkuId] = set()
    for r in conn.execute(SQL_ENRICHMENT_ACTIVE_POLICY_SKUS, (str(household_id),)).fetchall():
        psid = SkuId(int(r[0]))
        pol = str(r[1])
        if pol == "human_managed":
            human_managed_skus.add(psid)
        else:
            active_policy_staples.add(psid)

    explicit_candidates = set(candidate_sku_ids) if candidate_sku_ids is not None else set()
    household_relevant_skus = (
        explicit_candidates
        | proposed_skus
        | set(purchase_counts)
        | active_policy_staples
        | set(grants_by_sku)
    )

    latest_kassal = {
        SkuId(int(r[0])): parse_utc(str(r[1]))
        for r in conn.execute(SQL_ENRICHMENT_LATEST_KASSAL_BY_SKU).fetchall()
        if r[1] is not None
    }
    attempts = load_enrichment_attempts(db, household_id)
    now_utc = now.astimezone(UTC)
    stale_cutoff = now_utc - timedelta(days=stale_days)
    attempt_cutoff = now_utc - timedelta(days=attempt_backoff_days)

    sku_rows = conn.execute(SQL_SKU_LIST_WITH_NON_RESTRICTED_GTIN).fetchall()

    tier1: list[tuple[int, int, EnrichmentCandidate]] = []
    tier2: list[tuple[int, int, EnrichmentCandidate]] = []
    tier3: list[tuple[int, int, EnrichmentCandidate]] = []

    for row in sku_rows:
        sid = SkuId(int(row[0]))
        store_key = StoreKey(str(row[1]))
        ref = str(row[2])
        name = str(row[3])
        concept_key = str(row[4])
        dept = Dept(str(row[5]))
        gtin_raw = str(row[6])
        try:
            gtin = Gtin(gtin_raw)
        except ValueError:
            continue
        if gtin.is_restricted_circulation:
            continue

        last_attempt = attempts.get(gtin.gtin14)
        if attempt_backoff_days > 0 and last_attempt is not None and last_attempt >= attempt_cutoff:
            continue

        count = purchase_counts.get(sid, 0)
        recent_count = recent_purchase_counts.get(sid, 0)
        profile: SkuSafetyProfile | None = None

        if hard_eu14_rules and sid in household_relevant_skus:
            profile = _load_sku_safety_profile(
                db,
                household_id=household_id,
                sku_id=sid,
                name=name,
                concept_key=concept_key,
                dept=dept,
                gtin_raw=gtin_raw,
                active_grants_by_sku=grants_by_sku,
            )
            eval_res = evaluate_hard_rules(profile, hard_eu14_rules)
            if (
                eval_res.verdict is AllergenVerdict.ASK
                and eval_res.reason is not None
                and eval_res.reason.code == "allergen.novel_unknown_ask"
            ):
                tier1.append(
                    (
                        -count,
                        int(sid),
                        EnrichmentCandidate(sid, store_key, ref, name, gtin, 1),
                    )
                )
                continue

        grandfathered = [
            g for g in grants_by_sku.get(sid, ()) if g.basis is TrustBasis.GRANDFATHERED_HISTORY
        ]
        if grandfathered:
            if profile is None:
                profile = _load_sku_safety_profile(
                    db,
                    household_id=household_id,
                    sku_id=sid,
                    name=name,
                    concept_key=concept_key,
                    dept=dept,
                    gtin_raw=gtin_raw,
                    active_grants_by_sku=grants_by_sku,
                )
            has_unknown = any(
                resolve_effective_allergen_status(profile, g.eu14_code)[0]
                is EffectiveAllergenStatus.UNKNOWN
                for g in grandfathered
            )
            if has_unknown:
                tier2.append(
                    (
                        -count,
                        int(sid),
                        EnrichmentCandidate(sid, store_key, ref, name, gtin, 2),
                    )
                )
                continue

        is_active_staple = sid not in human_managed_skus and (
            recent_count > 0 or sid in active_policy_staples
        )
        last_obs = latest_kassal.get(sid)
        if is_active_staple and (last_obs is None or last_obs < stale_cutoff):
            tier3.append(
                (
                    -recent_count,
                    int(sid),
                    EnrichmentCandidate(sid, store_key, ref, name, gtin, 3),
                )
            )

    tier1.sort(key=lambda item: (item[0], item[1]))
    tier2.sort(key=lambda item: (item[0], item[1]))
    tier3.sort(key=lambda item: (item[0], item[1]))

    combined = [c for _, _, c in (*tier1, *tier2, *tier3)]
    return tuple(combined[:limit])


def withdraw_kassal_enrichment(
    db: Database,
    *,
    sku_id: SkuId,
    now: datetime,
) -> int:
    """Withdraw all active Kassal claims for a SKU when it disappears from Kassal (404)."""
    now_iso = format_utc(now)
    with db.transaction() as conn:
        cur = conn.execute(SQL_SKU_ALLERGEN_WITHDRAW_ALL_KASSAL, (now_iso, int(sku_id)))
        return int(cur.rowcount)


def apply_kassal_enrichment(
    db: Database,
    *,
    sku_id: SkuId,
    gtin: Gtin,
    claims: Sequence[KassalClaimInput],
    offers: Sequence[KassalOfferInput],
    now: datetime,
) -> EnrichmentApplyResult:
    """Persist Kassal EU-14 allergen claims & offers and enforce automatic trust revocation.

    Enforces Spec 02 §1.8 and Spec 04 §3.2:
    * Requires a stored, non-restricted GTIN on `sku` matching `gtin.gtin14`.
    * Writes `sku_allergen(source='kassal', gtin_at_observation=gtin.raw)`.
    * Withdraws any earlier active `kassal` claim whose EU-14 code disappeared from `claims`.
    * Writes `offer_observation(source='enricher', available=NULL)` (never spoofs availability).
    * Immediately revokes active `household_trusted_sku` rows on `contains` (or `may_contain`
      against `trust_scope='unknown_only'`) with `revoke_reason='allergen_update'` and creates a
      deduplicated `inbox_items` warning.
    """
    if gtin.is_restricted_circulation:
        raise ValueError("Restricted-circulation GTIN is forbidden for Kassal enrichment")

    sku_row = db.connection.execute(SQL_SKU_GET_BY_ID, (int(sku_id),)).fetchone()
    if sku_row is None:
        raise DatabaseError(f"Cannot enrich unknown sku_id={sku_id}")

    stored_gtin_raw = str(sku_row[6]) if sku_row[6] is not None else None
    stored_restricted = int(sku_row[7])
    if stored_restricted:
        raise ValueError(f"SKU {sku_id} has gtin_restricted=1 and cannot receive Kassal enrichment")
    if stored_gtin_raw is None:
        raise ValueError(f"SKU {sku_id} has no stored GTIN and cannot receive Kassal enrichment")
    stored_gtin = Gtin(stored_gtin_raw)
    if stored_gtin.gtin14 != gtin.gtin14:
        raise ValueError(
            f"Enrichment GTIN {gtin.raw!r} does not match SKU {sku_id} GTIN {stored_gtin_raw!r}"
        )

    now_iso = format_utc(now)
    revoked: list[tuple[HouseholdId, Eu14Allergen]] = []
    warnings_created = 0
    incoming_codes = {claim.eu14_code.value for claim in claims}

    with db.transaction() as conn:
        # Withdraw stale active Kassal claims whose code is no longer declared (Opus H1).
        existing_rows = conn.execute(SQL_SKU_ALLERGEN_LIST_FOR_SKU, (int(sku_id),)).fetchall()
        stale_codes = {
            str(r[1])
            for r in existing_rows
            if str(r[3]) == AllergenSource.KASSAL.value
            and str(r[4]) == ClaimStatus.ACTIVE.value
            and str(r[1]) not in incoming_codes
        }
        for stale_code in sorted(stale_codes):
            conn.execute(
                SQL_SKU_ALLERGEN_WITHDRAW_KASSAL_CODE,
                (now_iso, int(sku_id), stale_code),
            )

        for claim in claims:
            conn.execute(
                SQL_SKU_ALLERGEN_UPSERT,
                (
                    int(sku_id),
                    claim.eu14_code.value,
                    claim.level.value,
                    AllergenSource.KASSAL.value,
                    ClaimStatus.ACTIVE.value,
                    gtin.raw,
                    now_iso,
                    now_iso,
                ),
            )

            if claim.level in (AllergenLevel.CONTAINS, AllergenLevel.MAY_CONTAIN):
                active_grants = conn.execute(
                    SQL_HOUSEHOLD_TRUSTED_SKU_ACTIVE_FOR_SKU_CODE,
                    (int(sku_id), claim.eu14_code.value),
                ).fetchall()
                for g in active_grants:
                    hh_id = HouseholdId(str(g[0]))
                    trust_scope = TrustScope(str(g[4]))
                    should_revoke = (
                        claim.level is AllergenLevel.CONTAINS
                        or trust_scope is TrustScope.UNKNOWN_ONLY
                    )
                    if not should_revoke:
                        continue
                    cur = conn.execute(
                        SQL_HOUSEHOLD_TRUSTED_SKU_REVOKE,
                        (
                            now_iso,
                            "allergen_update",
                            str(hh_id),
                            int(sku_id),
                            claim.eu14_code.value,
                        ),
                    )
                    if cur.rowcount > 0:
                        revoked.append((hh_id, claim.eu14_code))
                        item_id = f"allergen-revoked:{sku_id}:{claim.eu14_code.value}"
                        fp = hashlib.sha256(
                            f"{hh_id}:{sku_id}:{claim.eu14_code.value}:{claim.level.value}:{gtin.gtin14}".encode()
                        ).hexdigest()[:32]
                        notify_tag = f"skafferi-allergen-{sku_id}"
                        conn.execute(
                            SQL_INBOX_ITEM_UPSERT,
                            (
                                str(hh_id),
                                item_id,
                                fp,
                                "warning",
                                "allergen_trust_revoked",
                                notify_tag,
                                "allergen.trust_revoked",
                                now_iso,
                            ),
                        )
                        warnings_created += 1

        for offer in offers:
            conn.execute(
                SQL_OFFER_OBSERVATION_UPSERT,
                (
                    int(sku_id),
                    offer.location_ref,
                    offer.observed_on.isoformat(),
                    "enricher",
                    offer.price.amount_minor,
                    offer.price.currency,
                    1 if offer.is_discounted else 0,
                    None,  # strictly NULL: enrichers never certify online cart availability
                    now_iso,
                    now_iso,
                ),
            )

    return EnrichmentApplyResult(
        sku_id=sku_id,
        gtin_raw=gtin.raw,
        claims_written=len(claims),
        offers_written=len(offers),
        revoked_grants=tuple(revoked),
        inbox_warnings_created=warnings_created,
    )
