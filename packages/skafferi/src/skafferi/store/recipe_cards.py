# SPDX-License-Identifier: Apache-2.0

"""Recipe type and aliases, versioned recipe cards, and the background polish queue."""

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final, Literal

from skafferi.clock import format_utc, parse_utc
from skafferi.identity.allergens import AllergenRuleSpec
from skafferi.identity.ids import HouseholdId
from skafferi.store.db import Database
from skafferi.store.sql import (
    SQL_RECIPE_CARD_INSERT,
    SQL_RECIPE_CARD_LATEST,
    SQL_RECIPE_CARD_MAX_VERSION,
    SQL_RECIPE_CARD_RETIRE,
    SQL_RECIPE_CATALOG,
    SQL_RECIPE_JOB_CLAIM,
    SQL_RECIPE_JOB_COUNT_OPEN,
    SQL_RECIPE_JOB_GET,
    SQL_RECIPE_JOB_INSERT,
    SQL_RECIPE_JOB_LATEST_FOR_RECIPE,
    SQL_RECIPE_JOB_NEXT,
    SQL_RECIPE_JOB_QUEUED_GET,
    SQL_RECIPE_JOB_REPLACE,
    SQL_RECIPE_JOB_REQUEUE_STALE,
    SQL_RECIPE_JOB_RETIRE_STALE,
    SQL_RECIPE_JOB_SET_STATUS,
    SQL_RECIPE_META_GET,
    SQL_RECIPE_META_SET,
    SQL_RECIPE_WRITTEN_IDS,
)

JobKind = Literal["polish", "new", "edit", "rewrite"]
_KIND_RANK: Final[dict[str, int]] = {"rewrite": 0, "polish": 1, "new": 2, "edit": 3}
# Longer than one worker run at its worst (three 7 minute model calls).
STALE_RUNNING: Final = timedelta(minutes=30)
MAX_ATTEMPTS: Final = 4


@dataclass(frozen=True, slots=True)
class RecipeMeta:
    recipe_type: str
    aliases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CatalogRow:
    recipe_id: str
    title: str
    recipe_type: str
    aliases: tuple[str, ...]
    kinds: tuple[str, ...]
    ingredients: tuple[str, ...]
    times_used: int
    last_used_on: date | None


@dataclass(frozen=True, slots=True)
class StoredCard:
    body: dict[str, object]
    version: int
    needs_rewrite: bool
    model: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class RecipeJob:
    job_id: int
    household_id: HouseholdId
    recipe_id: str
    kind: str
    instruction: str | None
    status: str
    attempts: int
    not_before: datetime
    last_error: str | None
    created_at: datetime
    updated_at: datetime


def get_recipe_meta(db: Database, household_id: HouseholdId, recipe_id: str) -> RecipeMeta | None:
    row = db.connection.execute(SQL_RECIPE_META_GET, (str(household_id), recipe_id)).fetchone()
    if row is None:
        return None
    aliases = json.loads(str(row[1]))
    return RecipeMeta(str(row[0]), tuple(str(a) for a in aliases))


def set_recipe_meta(
    db: Database,
    household_id: HouseholdId,
    recipe_id: str,
    *,
    recipe_type: str,
    aliases: Sequence[str],
    now: datetime,
) -> None:
    clean = sorted({" ".join(a.split()).lower() for a in aliases if a.strip()})[:20]
    with db.transaction() as conn:
        conn.execute(
            SQL_RECIPE_META_SET,
            (
                recipe_type,
                json.dumps(clean, ensure_ascii=False),
                format_utc(now),
                str(household_id),
                recipe_id,
            ),
        )


def list_recipe_catalog(
    db: Database, household_id: HouseholdId, *, limit: int = 3000
) -> tuple[CatalogRow, ...]:
    rows = db.connection.execute(SQL_RECIPE_CATALOG, (str(household_id), limit)).fetchall()
    out: list[CatalogRow] = []
    for r in rows:
        ings = json.loads(str(r[5]))
        out.append(
            CatalogRow(
                recipe_id=str(r[0]),
                title=str(r[1]),
                recipe_type=str(r[2]),
                aliases=tuple(str(a) for a in json.loads(str(r[3]))),
                kinds=tuple(str(k) for k in json.loads(str(r[4]))),
                ingredients=tuple(
                    str(i.get("name")) for i in ings if isinstance(i, dict) and i.get("name")
                ),
                times_used=int(str(r[6])),
                last_used_on=date.fromisoformat(str(r[7])) if r[7] is not None else None,
            )
        )
    return tuple(out)


def get_latest_card(db: Database, household_id: HouseholdId, recipe_id: str) -> StoredCard | None:
    row = db.connection.execute(SQL_RECIPE_CARD_LATEST, (str(household_id), recipe_id)).fetchone()
    if row is None or row[0] is None:
        return None
    body = json.loads(str(row[0]))
    if not isinstance(body, dict):
        return None
    return StoredCard(
        body=body,
        version=int(str(row[1])),
        needs_rewrite=bool(int(str(row[2]))),
        model=str(row[3]) if row[3] is not None else None,
        created_at=parse_utc(str(row[4])),
    )


def insert_card_version(
    db: Database,
    household_id: HouseholdId,
    recipe_id: str,
    *,
    body: Mapping[str, object],
    portions: float,
    model: str | None,
    needs_rewrite: bool,
    now: datetime,
) -> int:
    """Store a new card version. Older versions stay, so a change can be undone."""
    now_iso = format_utc(now)
    with db.transaction() as conn:
        top = conn.execute(SQL_RECIPE_CARD_MAX_VERSION, (str(household_id), recipe_id)).fetchone()
        version = int(str(top[0])) + 1 if top is not None else 1
        conn.execute(
            SQL_RECIPE_CARD_INSERT,
            (
                str(household_id),
                f"{recipe_id}#v{version}"[-128:],
                recipe_id,
                portions,
                json.dumps(dict(body), ensure_ascii=False, sort_keys=True),
                model,
                now_iso,
                now_iso,
                version,
                1 if needs_rewrite else 0,
            ),
        )
    return version


def retire_latest_card(
    db: Database, household_id: HouseholdId, recipe_id: str, *, now: datetime
) -> int | None:
    """Undo the newest version. Returns the retired version, or None when only one is left."""
    current = get_latest_card(db, household_id, recipe_id)
    if current is None or current.version <= 1:
        return None
    with db.transaction() as conn:
        conn.execute(
            SQL_RECIPE_CARD_RETIRE,
            (format_utc(now), str(household_id), recipe_id, current.version),
        )
    return current.version


def _row_to_job(r: tuple[object, ...]) -> RecipeJob:
    return RecipeJob(
        job_id=int(str(r[0])),
        household_id=HouseholdId(str(r[1])),
        recipe_id=str(r[2]),
        kind=str(r[3]),
        instruction=str(r[4]) if r[4] is not None else None,
        status=str(r[5]),
        attempts=int(str(r[6])),
        not_before=parse_utc(str(r[7])),
        last_error=str(r[8]) if r[8] is not None else None,
        created_at=parse_utc(str(r[9])),
        updated_at=parse_utc(str(r[10])),
    )


def enqueue_recipe_job(
    db: Database,
    household_id: HouseholdId,
    recipe_id: str,
    *,
    kind: JobKind,
    now: datetime,
    instruction: str | None = None,
    not_before: datetime | None = None,
) -> int:
    """Queue writing work for a recipe. One queued job per recipe; edits fold into it.

    New and edit jobs are urgent. Polish and rewrite never pull a waiting job forward,
    so retries and the delayed rewrite after a fallback keep their backoff.
    """
    now_iso = format_utc(now)
    due = format_utc(not_before or now)
    with db.transaction() as conn:
        row = conn.execute(SQL_RECIPE_JOB_QUEUED_GET, (str(household_id), recipe_id)).fetchone()
        if row is None:
            cur = conn.execute(
                SQL_RECIPE_JOB_INSERT,
                (str(household_id), recipe_id, kind, instruction, due, now_iso, now_iso),
            )
            return int(cur.lastrowid or 0)
        job_id = int(str(row[0]))
        _merge_into(conn, job_id, row, kind, instruction, due, now_iso)
        return job_id


def _merge_into(
    conn: sqlite3.Connection,
    job_id: int,
    row: Sequence[object],
    kind: str,
    instruction: str | None,
    due: str,
    now_iso: str,
) -> None:
    old_kind, old_instr, old_due = str(row[1]), row[2], str(row[3])
    new_kind = kind if _KIND_RANK.get(kind, 0) >= _KIND_RANK.get(old_kind, 0) else old_kind
    parts = [p for p in (old_instr, instruction) if isinstance(p, str) and p]
    merged = "; ".join(dict.fromkeys(parts))[:500] or None
    urgent = kind in ("new", "edit")
    when = min(due, old_due) if urgent else max(due, old_due)
    conn.execute(SQL_RECIPE_JOB_REPLACE, (new_kind, merged, when, now_iso, job_id))


def claim_next_job(db: Database, *, now: datetime) -> RecipeJob | None:
    """Take the next due job, giving stale running jobs back to the queue first."""
    now_iso = format_utc(now)
    with db.transaction() as conn:
        stale = format_utc(now - STALE_RUNNING)
        # A crashed run never blocks its recipe: retire it when a newer job waits, else retry.
        conn.execute(SQL_RECIPE_JOB_RETIRE_STALE, (now_iso, stale, MAX_ATTEMPTS))
        conn.execute(SQL_RECIPE_JOB_REQUEUE_STALE, (now_iso, stale))
        row = conn.execute(SQL_RECIPE_JOB_NEXT, (now_iso,)).fetchone()
        if row is None:
            return None
        job_id = int(str(row[0]))
        conn.execute(SQL_RECIPE_JOB_CLAIM, (now_iso, job_id))
        got = conn.execute(SQL_RECIPE_JOB_GET, (job_id,)).fetchone()
    return _row_to_job(tuple(got)) if got is not None else None


def get_job(db: Database, job_id: int) -> RecipeJob | None:
    row = db.connection.execute(SQL_RECIPE_JOB_GET, (job_id,)).fetchone()
    return _row_to_job(tuple(row)) if row is not None else None


def latest_job_for_recipe(
    db: Database, household_id: HouseholdId, recipe_id: str
) -> RecipeJob | None:
    row = db.connection.execute(
        SQL_RECIPE_JOB_LATEST_FOR_RECIPE, (str(household_id), recipe_id)
    ).fetchone()
    return _row_to_job(tuple(row)) if row is not None else None


def finish_job(
    db: Database,
    job_id: int,
    *,
    status: Literal["done", "queued", "failed"],
    now: datetime,
    error: str | None = None,
    retry_in: timedelta = timedelta(0),
) -> None:
    with db.transaction() as conn:
        if status == "queued":
            got = conn.execute(SQL_RECIPE_JOB_GET, (job_id,)).fetchone()
            newer = (
                conn.execute(SQL_RECIPE_JOB_QUEUED_GET, (str(got[1]), str(got[2]))).fetchone()
                if got is not None
                else None
            )
            if newer is not None and got is not None:
                # A newer queued job covers this one; fold this job's request into it.
                _merge_into(
                    conn,
                    int(str(newer[0])),
                    newer,
                    str(got[3]),
                    got[4] if isinstance(got[4], str) else None,
                    str(newer[3]),
                    format_utc(now),
                )
                status = "failed"
        conn.execute(
            SQL_RECIPE_JOB_SET_STATUS,
            (
                status,
                (error or "")[:500] or None,
                format_utc(now + retry_in),
                format_utc(now),
                job_id,
            ),
        )


def count_open_jobs(db: Database, household_id: HouseholdId) -> dict[str, int]:
    rows = db.connection.execute(SQL_RECIPE_JOB_COUNT_OPEN, (str(household_id),)).fetchall()
    return {str(r[0]): int(str(r[1])) for r in rows}


def list_written_recipe_ids(db: Database, household_id: HouseholdId) -> list[str]:
    rows = db.connection.execute(SQL_RECIPE_WRITTEN_IDS, (str(household_id),)).fetchall()
    return [str(r[0]) for r in rows]


def hard_rule_specs(db: Database, household_id: HouseholdId) -> tuple[AllergenRuleSpec, ...]:
    """Active hard exclusions the recipe text checks apply."""
    from skafferi.store.domain_repo import list_active_rules

    return tuple(
        AllergenRuleSpec(
            rule_id=r.rule_id,
            pattern=r.pattern,
            match_on=r.match_on,  # type: ignore[arg-type]
            eu14_code=r.eu14_code,
            allow_may_contain=r.allow_may_contain,
        )
        for r in list_active_rules(db, household_id)
        if r.severity == "hard"
        and r.kind == "exclude"
        and r.match_on in ("eu14", "name", "concept", "dept")
    )
