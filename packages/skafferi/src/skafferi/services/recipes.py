# SPDX-License-Identifier: Apache-2.0

"""RecipeService: find a recipe, scale its card, mark missing items, and run the polish queue.

Cards are written in the background by a strong model (see tools/recipe_writer.py) from a
small brief built here. Nothing here creates a question, inbox item or pending state.
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Final, Literal

from skafferi.identity.allergens import AllergenRuleSpec, AllergenVerdict, fold_text
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.meals.recipe_card import (
    CARD_FORMAT,
    MAX_STEP_WORDS,
    MAX_TIP_WORDS,
    RECIPE_TYPES,
    CardFormatError,
    CardIssue,
    RecipeCard,
    ShownCard,
    allergy_issues,
    card_to_body,
    check_card,
    parse_card,
    plain_card,
    show_card,
)
from skafferi.meals.recipe_lookup import LookupRecipe, find_recipes, parse_day, rank_recipes
from skafferi.services.cycles import load_presence_calendar, planned_portions, usual_portions
from skafferi.services.guards import ServiceError, ServiceGuards
from skafferi.store.cart_repo import evaluate_skus_hard_rules, get_skus_by_ids
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    StoredDinnerPlanRow,
    StoredRecipe,
    get_dinner_plan_with_recipe,
    get_latest_written_recipe,
    get_recipe,
    list_active_rules,
    list_dinner_plan_range,
    list_pantry_rows,
    upsert_recipe,
)
from skafferi.store.recipe_cards import (
    MAX_ATTEMPTS,
    RecipeJob,
    claim_next_job,
    count_open_jobs,
    enqueue_recipe_job,
    finish_job,
    get_job,
    get_latest_card,
    get_recipe_meta,
    hard_rule_specs,
    insert_card_version,
    latest_job_for_recipe,
    list_recipe_catalog,
    retire_latest_card,
    set_recipe_meta,
)
from skafferi.store.sql import SQL_SKU_CONCEPT_PREFIX_BY_STORE

CardState = Literal["polished", "plain", "rewrite"]
_COOKING: Final = ("proposed", "accepted", "cooked")
_MAX_ATTEMPTS: Final = MAX_ATTEMPTS
# Generic cupboard basics are never flagged as missing.
_BASICS: Final = frozenset(
    {
        "salt",
        "pepper",
        "vann",
        "olje",
        "noytral olje",
        "olivenolje",
        "rapsolje",
        "sukker",
        "hvetemel",
        "isbiter",
    }
)
_MIN_PANTRY_CONFIDENCE: Final = 0.7

WRITER_RULES: Final = f"""\
You write one recipe card in Norwegian bokmål for a home cook. Aim for the best possible taste
with correct, safe food handling.
- Exact amounts, heat level, times and what to look or listen for. Give the core temperature
  when it matters (meat, fish, bread, bakes).
- Include the small steps that change the result: drying, resting, salt timing, pasta water,
  acid at the end, preheating.
- One action per step, at most about 45 words (hard limit {MAX_STEP_WORDS}). No filler and do
  not repeat phrases such as "ved romtemperatur" on several steps.
- A tip belongs to the step it helps, at most {MAX_TIP_WORDS} words, only when it adds
  something.
- Order steps as a real timeline: preparation before heat, sauce or sides started so nothing
  waits or overcooks (pasta never waits for the sauce).
- Watch conversions (12 g dry yeast equals 50 g fresh yeast; 1 dl is 100 ml).
- Ingredients: split into named groups only when natural (sauce, dough, filling), otherwise one
  group with an empty name. Each ingredient has a short lowercase id (a-z, 0-9, _), a name,
  a numeric amount and a unit (g, kg, ml, dl, l, ss, ts, krm, stk, fedd, boks, or "" for plain
  counts like eggs). Leave amount out only for "to taste" items. Put preparation such as
  "finhakket" or "smeltet" in note, not in name. Mark cupboard basics (salt, pepper, oil,
  water) with basic=true.
- In step text write [[id]] where the whole amount is used, or [[id:30]] for a part (in the
  ingredient's unit). The token becomes "amount name", so do not repeat the name next to it.
  Every ingredient must appear in a step, and the parts must add up to the listed amount.
- Plain text only: no markdown, no HTML.
- Never use an ingredient that breaks the allergy rules, not even as garnish or optional.
- Before you answer, check your own card once: step order, temperatures and times, unit
  conversions and that amounts add up. Write that check in one or two sentences in
  "self_check" and fix anything it finds before answering.
"""

CARD_SCHEMA: Final[dict[str, object]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "lead", "minutes", "portions", "groups", "steps", "self_check"],
    "properties": {
        "title": {"type": "string"},
        "lead": {"type": "string"},
        "minutes": {"type": "integer"},
        "portions": {"type": "number"},
        "serves": {"type": "string"},
        "aliases": {"type": "array", "items": {"type": "string"}},
        "groups": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "items"],
                "properties": {
                    "name": {"type": "string"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["id", "name"],
                            "properties": {
                                "id": {"type": "string"},
                                "name": {"type": "string"},
                                "amount": {"type": "number"},
                                "unit": {"type": "string"},
                                "basic": {"type": "boolean"},
                                "note": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text"],
                "properties": {
                    "text": {"type": "string"},
                    "minutes": {"type": "integer"},
                    "tip": {"type": "string"},
                },
            },
        },
        "self_check": {"type": "string"},
    },
}


@dataclass(frozen=True, slots=True)
class FoundRecipe:
    recipe: StoredRecipe
    plan_row: StoredDinnerPlanRow | None = None


@dataclass(frozen=True, slots=True)
class RecipeChoice:
    recipe_id: str
    title: str
    plan_date: date | None = None


@dataclass(frozen=True, slots=True)
class RecipeShow:
    """Everything needed to render one card, or why there is none."""

    status: Literal["shown", "choices", "not_found", "blocked"]
    recipe_id: str | None = None
    shown: ShownCard | None = None
    state: CardState | None = None
    missing: tuple[str, ...] = ()
    choices: tuple[RecipeChoice, ...] = ()
    message: str = ""
    plan_date: date | None = None
    meta: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WriterBrief:
    job_id: int
    attempt: int
    recipe_id: str
    kind: str
    system: str
    prompt: str
    schema: Mapping[str, object]


def _slug(text: str) -> str:
    return hashlib.sha256(fold_text(" ".join(text.split())).encode()).hexdigest()[:12]


class RecipeService:
    def __init__(self, *, db: Database, guards: ServiceGuards, store_key: StoreKey) -> None:
        self._db = db
        self._guards = guards
        self._store_key = store_key

    @property
    def household_id(self) -> HouseholdId:
        return self._guards.household_id

    def _today(self, now: datetime) -> date:
        return now.astimezone(self._guards.timezone).date()

    # ------------------------------------------------------------------ rules

    def hard_rule_specs(self) -> tuple[AllergenRuleSpec, ...]:
        return hard_rule_specs(self._db, self.household_id)

    def _rule_lines(self) -> tuple[list[str], list[str]]:
        hard: list[str] = []
        soft: list[str] = []
        for r in list_active_rules(self._db, self.household_id):
            what = r.eu14_code.value if r.eu14_code is not None else r.pattern
            if r.severity == "hard" and r.kind == "exclude":
                hard.append(f"never {what} ({r.match_on})")
            elif r.kind in ("exclude", "prefer") and r.match_on in ("name", "concept", "eu14"):
                soft.append(f"{'avoid' if r.kind == 'exclude' else 'prefer'} {what}")
        return hard, soft[:12]

    # ----------------------------------------------------------------- lookup

    def _week(self, today: date) -> dict[date, str]:
        rows = list_dinner_plan_range(
            self._db, self.household_id, today - timedelta(days=6), today + timedelta(days=8)
        )
        return {r.plan_date: r.recipe_id for r in rows if r.recipe_id and r.status in _COOKING}

    def _plan_row(self, day: date) -> FoundRecipe | None:
        joined = get_dinner_plan_with_recipe(self._db, self.household_id, day)
        if joined is None or joined[1] is None or joined[0].status not in _COOKING:
            return None
        return FoundRecipe(joined[1], joined[0])

    def find(
        self,
        *,
        query: str | None = None,
        plan_date: date | None = None,
        recipe_id: str | None = None,
    ) -> FoundRecipe | RecipeShow:
        """Resolve a request to one recipe, or a RecipeShow with choices or not_found."""
        now = self._guards.clock.now()
        today = self._today(now)
        if recipe_id:
            rec = get_recipe(self._db, self.household_id, recipe_id)
            if rec is None:
                return RecipeShow("not_found", message=f"no recipe {recipe_id!r}")
            return FoundRecipe(rec)
        week = self._week(today)
        if plan_date is not None:
            found = self._plan_row(plan_date)
            if found is None:
                return RecipeShow(
                    "not_found",
                    plan_date=plan_date,
                    message=f"no dinner planned on {plan_date.isoformat()}",
                )
            return found
        text = (query or "").strip()
        if not text:
            text = "i dag"
        catalog = self._catalog()
        res = find_recipes(text, today=today, catalog=catalog, week=week)
        if res.kind == "day" and res.plan_date is not None:
            found = self._plan_row(res.plan_date)
            if found is not None:
                return found
            return RecipeShow(
                "not_found",
                plan_date=res.plan_date,
                message=f"no dinner planned on {res.plan_date.isoformat()}",
            )
        if res.kind == "match":
            rec = get_recipe(self._db, self.household_id, res.recipe_ids[0])
            if rec is not None:
                # Only an upcoming, not yet cooked plan row lends its portions and shopping.
                day = next(
                    (d for d, rid in sorted(week.items()) if rid == rec.recipe_id and d >= today),
                    None,
                )
                row = self._plan_row(day) if day is not None else None
                if row is not None and row.plan_row is not None and row.plan_row.status == "cooked":
                    row = None
                return FoundRecipe(rec, row.plan_row if row is not None else None)
        if res.kind == "choices":
            titles = {c.recipe_id: c.title for c in catalog}
            by_rid = {rid: d for d, rid in sorted(week.items(), reverse=True)}
            return RecipeShow(
                "choices",
                choices=tuple(
                    RecipeChoice(rid, titles.get(rid, rid), by_rid.get(rid))
                    for rid in res.recipe_ids
                ),
                message="several recipes match",
            )
        return RecipeShow("not_found", message="no saved recipe matches; write a new one")

    def _catalog(self) -> tuple[LookupRecipe, ...]:
        return tuple(
            LookupRecipe(
                recipe_id=c.recipe_id,
                title=c.title,
                recipe_type=c.recipe_type,
                aliases=c.aliases,
                kinds=c.kinds,
                ingredients=c.ingredients,
                times_used=c.times_used,
                last_used_on=c.last_used_on,
            )
            for c in list_recipe_catalog(self._db, self.household_id)
        )

    def search(self, query: str, *, limit: int = 20) -> tuple[list[str], dict[str, str]]:
        """Stored recipes matching title words, aliases, ingredients or a category.

        Returns the ids best first, and the type of every stored recipe (one query each).
        """
        today = self._today(self._guards.clock.now())
        catalog = self._catalog()
        types = {c.recipe_id: c.recipe_type for c in catalog}
        ranked = rank_recipes(query, today=today, catalog=catalog, week=self._week(today))
        return [r[3] for r in ranked[:limit]], types

    def parse_day(self, text: str) -> date | None:
        today = self._today(self._guards.clock.now())
        return parse_day(text, today=today, plan_days=tuple(self._week(today)))

    # ------------------------------------------------------------------ cards

    def recipe_type(self, recipe_id: str) -> str:
        meta = get_recipe_meta(self._db, self.household_id, recipe_id)
        return meta.recipe_type if meta is not None else "dinner"

    def card_for(self, rec: StoredRecipe) -> tuple[RecipeCard, CardState]:
        """The newest polished card, or the plain recipe in the same shape while it is polished."""
        stored = get_latest_card(self._db, self.household_id, rec.recipe_id)
        if stored is not None:
            try:
                card = parse_card(stored.body)
            except CardFormatError:
                card = None
            if card is not None:
                if card.plain:
                    return card, "plain"
                return card, "rewrite" if stored.needs_rewrite else "polished"
        legacy = get_latest_written_recipe(self._db, self.household_id, rec.recipe_id)
        steps = list(rec.steps)
        lead = rec.lead
        tips = list(rec.tips)
        if legacy is not None and legacy.get("format") != CARD_FORMAT:
            raw_steps = legacy.get("steps")
            if isinstance(raw_steps, list) and raw_steps:
                steps = [str(s) for s in raw_steps if str(s).strip()]
            raw_lead = legacy.get("intro") or legacy.get("lead")
            if isinstance(raw_lead, str) and raw_lead.strip():
                lead = raw_lead.strip()
            raw_tips = legacy.get("tips")
            if isinstance(raw_tips, list):
                tips = [str(t) for t in raw_tips if str(t).strip()]
        card = plain_card(
            title=rec.title,
            lead=lead,
            minutes=rec.prep_minutes,
            portions=rec.base_portions or rec.default_portions or 4.0,
            ingredients=rec.ingredients,
            steps=steps,
            tips=tips,
        )
        return card, "plain"

    def _portions(self, found: FoundRecipe, card: RecipeCard, asked: float | None) -> float:
        if asked is not None and 0 < asked <= 100:
            return asked
        if self.recipe_type(found.recipe.recipe_id) != "dinner":
            return card.portions
        if found.plan_row is not None:
            evening = load_presence_calendar(
                self._db,
                household_id=self.household_id,
                start_on=found.plan_row.plan_date,
                end_on=found.plan_row.plan_date,
                now=self._guards.clock.now(),
            )
            planned = planned_portions(
                found.plan_row,
                found.recipe,
                evening,
                usual=usual_portions(self._db, self.household_id),
            )
            if planned is not None:
                return planned
        usual = usual_portions(self._db, self.household_id)
        return usual or found.recipe.default_portions or card.portions

    def _sku_allergy_block(self, card: RecipeCard, rec: StoredRecipe | None) -> list[str]:
        sku_ids = {SkuId(i.sku_id) for i in card.ingredients() if i.sku_id is not None} | {
            SkuId(s)
            for item in (rec.ingredients if rec is not None else ())
            if isinstance(s := item.get("sku_id"), int) and not isinstance(s, bool)
        }
        if not sku_ids or not self.hard_rule_specs():
            return []
        verdicts = evaluate_skus_hard_rules(
            self._db,
            self.household_id,
            sorted(sku_ids),
            self._guards.clock.now(),
            persist_revocations=False,
        )
        # Fail closed: unknown allergen info (ASK) blocks as well as a known allergen.
        return [
            f"sku {int(sid)}"
            for sid, (verdict, _reason) in sorted(verdicts.items())
            if verdict is not AllergenVerdict.ALLOW
        ]

    def allergy_gate(self, card: RecipeCard, rec: StoredRecipe | None) -> list[CardIssue]:
        """The one allergy check for saving, importing and every render. Fails closed.

        Pass `rec` only while the card is built from the stored recipe itself; a written
        card lists its own ingredients, so an old blocked product cannot loop rewrites.
        """
        issues = allergy_issues(card, self.hard_rule_specs())
        issues.extend(
            CardIssue("allergy", f"{what} is not cleared for the household's allergies")
            for what in self._sku_allergy_block(card, rec)
        )
        return issues

    def missing_items(self, card: RecipeCard, *, planned: bool) -> dict[str, SkuId | None]:
        """Ingredients Skafferi is confident are not at home: id -> SKU to buy (if known).

        Basics, unsure items and anything bought for a planned dinner are left out.
        """
        if planned:
            # Bought with the order for this dinner; the pantry may not show it yet.
            return {}
        pantry = {
            fold_text(str(r["concept_key"])): r
            for r in list_pantry_rows(self._db, self.household_id)
        }
        if not pantry:
            return {}
        linked = [SkuId(i.sku_id) for i in card.ingredients() if i.sku_id is not None]
        skus = get_skus_by_ids(self._db, linked) if linked else {}
        out: dict[str, SkuId | None] = {}
        for it in card.ingredients():
            name = fold_text(it.name)
            if it.basic or name in _BASICS or any(b == name.split(" ")[-1] for b in _BASICS):
                continue
            concept: str | None = None
            if it.sku_id is not None:
                sku = skus.get(SkuId(it.sku_id))
                concept = fold_text(sku.concept_key) if sku is not None else None
            elif name in pantry:
                concept = name
            if concept is None or concept not in pantry:
                continue
            row = pantry[concept]
            confidence = float(str(row["confidence"]))
            units = int(str(row["estimated_units_milli"]))
            if confidence < _MIN_PANTRY_CONFIDENCE or units > 0:
                continue
            out[it.id] = (
                SkuId(it.sku_id)
                if it.sku_id is not None
                else self._sku_for(str(row["concept_key"]))
            )
        return out

    def _sku_for(self, concept: str) -> SkuId | None:
        row = self._db.connection.execute(
            SQL_SKU_CONCEPT_PREFIX_BY_STORE,
            (str(self._store_key), concept, concept + "\x00", 1),
        ).fetchone()
        return SkuId(int(row[0])) if row is not None else None

    def show(
        self,
        *,
        query: str | None = None,
        plan_date: date | None = None,
        recipe_id: str | None = None,
        portions: float | None = None,
        queue_polish: bool = True,
    ) -> RecipeShow:
        found = self.find(query=query, plan_date=plan_date, recipe_id=recipe_id)
        if isinstance(found, RecipeShow):
            return found
        rec = found.recipe
        card, state = self.card_for(rec)
        if not card.steps and not card.groups:
            if queue_polish:
                self.enqueue(rec.recipe_id, "polish")
            return RecipeShow(
                "not_found",
                recipe_id=rec.recipe_id,
                message="the recipe is being written; try again in a minute",
            )
        # Allergy gate on every render: rules may have changed since the card was written.
        if self.allergy_gate(card, rec if state == "plain" else None):
            if queue_polish:
                self.enqueue(rec.recipe_id, "rewrite", "breaks an allergy rule; replace it")
            return RecipeShow(
                "blocked",
                recipe_id=rec.recipe_id,
                message="this recipe breaks an allergy rule and is being rewritten",
            )
        if state != "polished" and queue_polish:
            self.enqueue(rec.recipe_id, "rewrite" if state == "rewrite" else "polish")
        target = self._portions(found, card, portions)
        missing = self.missing_items(card, planned=found.plan_row is not None)
        shown = show_card(card, target, missing=frozenset(missing))
        names = [i.name for _, items in shown.groups for i in items if i.missing]
        return RecipeShow(
            "shown",
            recipe_id=rec.recipe_id,
            shown=shown,
            state=state,
            missing=tuple(names),
            plan_date=found.plan_row.plan_date if found.plan_row is not None else None,
        )

    # ------------------------------------------------------------- polishing

    def enqueue(self, recipe_id: str, kind: str, instruction: str | None = None) -> int:
        if kind not in ("polish", "new", "edit", "rewrite"):
            raise ServiceError("recipes.invalid_job", f"Unknown job kind {kind!r}")
        return enqueue_recipe_job(
            self._db,
            self.household_id,
            recipe_id,
            kind=kind,  # type: ignore[arg-type]
            now=self._guards.clock.now(),
            instruction=instruction,
        )

    def ensure_polished(self, recipe_ids: Sequence[str]) -> list[str]:
        """Queue polishing for every recipe without a polished card. Returns the queued ids."""
        queued: list[str] = []
        for rid in dict.fromkeys(recipe_ids):
            rec = get_recipe(self._db, self.household_id, rid)
            if rec is None:
                continue
            _card, state = self.card_for(rec)
            if state == "polished":
                continue
            last = latest_job_for_recipe(self._db, self.household_id, rid)
            if last is not None and last.status in ("queued", "running"):
                continue
            self.enqueue(rid, "rewrite" if state == "rewrite" else "polish")
            queued.append(rid)
        return queued

    def ensure_week_polished(self) -> list[str]:
        """Repair pass for the dinner push: every planned dinner this week gets polished."""
        today = self._today(self._guards.clock.now())
        return self.ensure_polished(list(self._week(today).values()))

    def create_recipe(
        self,
        *,
        title: str,
        recipe_type: str,
        portions: float | None = None,
        aliases: Sequence[str] = (),
        notes: str | None = None,
    ) -> str:
        """Create a new own recipe and queue it for writing. Returns the recipe id."""
        clean = " ".join(title.split())
        if not clean or len(clean) > 80:
            raise ServiceError("recipes.invalid_title", "title must be 1 to 80 characters")
        if recipe_type not in RECIPE_TYPES:
            raise ServiceError("recipes.invalid_type", f"type must be one of {RECIPE_TYPES}")
        rid = f"own:{_slug(clean)}"
        now = self._guards.clock.now()
        if get_recipe(self._db, self.household_id, rid) is None:
            upsert_recipe(
                self._db,
                household_id=self.household_id,
                recipe_id=rid,
                source="own",
                title=clean[:1].upper() + clean[1:],
                ingredients=(),
                now=now,
                base_portions=portions or 4.0,
                default_portions=portions or 4.0,
            )
        set_recipe_meta(
            self._db,
            self.household_id,
            rid,
            recipe_type=recipe_type,
            aliases=[clean, *aliases],
            now=now,
        )
        instruction = f"portions {portions:g}" if portions else None
        if notes:
            instruction = "; ".join(p for p in (instruction, notes.strip()[:300]) if p)
        self.enqueue(rid, "new", instruction)
        return rid

    def change_recipe(
        self,
        recipe_id: str,
        *,
        instruction: str | None = None,
        undo: bool = False,
        recipe_type: str | None = None,
        aliases: Sequence[str] | None = None,
    ) -> dict[str, object]:
        rec = get_recipe(self._db, self.household_id, recipe_id)
        if rec is None:
            raise ServiceError("meals.recipe_not_found", f"Recipe {recipe_id!r} not found")
        now = self._guards.clock.now()
        out: dict[str, object] = {"recipe_id": recipe_id}
        if recipe_type is not None or aliases is not None:
            meta = get_recipe_meta(self._db, self.household_id, recipe_id)
            new_type = recipe_type or (meta.recipe_type if meta else "dinner")
            if new_type not in RECIPE_TYPES:
                raise ServiceError("recipes.invalid_type", f"type must be one of {RECIPE_TYPES}")
            merged = [*(meta.aliases if meta else ()), *(aliases or ())]
            set_recipe_meta(
                self._db,
                self.household_id,
                recipe_id,
                recipe_type=new_type,
                aliases=merged,
                now=now,
            )
            out["type"] = new_type
        if undo:
            retired = retire_latest_card(self._db, self.household_id, recipe_id, now=now)
            out["undone_version"] = retired
        if instruction:
            out["job_id"] = self.enqueue(recipe_id, "edit", instruction.strip()[:400])
        return out

    def job_state(self, recipe_id: str) -> str | None:
        job = latest_job_for_recipe(self._db, self.household_id, recipe_id)
        return job.status if job is not None else None

    def queue_counts(self) -> dict[str, int]:
        return count_open_jobs(self._db, self.household_id)

    # ---------------------------------------------------------- writer side

    def _at_hand(self) -> list[str]:
        rows = list_pantry_rows(self._db, self.household_id)
        have = [
            str(r["concept_key"])
            for r in rows
            if int(str(r["estimated_units_milli"])) > 0
            and float(str(r["confidence"])) >= _MIN_PANTRY_CONFIDENCE
        ]
        return have[:40]

    def brief_for(self, job: RecipeJob) -> WriterBrief:
        """A small, self-contained brief: dish, type, portions, what is at hand, rules."""
        rec = get_recipe(self._db, self.household_id, job.recipe_id)
        if rec is None:
            raise ServiceError("meals.recipe_not_found", f"Recipe {job.recipe_id!r} not found")
        card, state = self.card_for(rec)
        rtype = self.recipe_type(rec.recipe_id)
        hard, soft = self._rule_lines()
        portions = card.portions if card.portions else (rec.base_portions or 4.0)
        lines = [
            f"Dish: {rec.title}",
            f"Type: {rtype}",
            f"Portions: {portions:g}",
        ]
        if rec.ingredients:
            listed = ", ".join(
                f"{i.get('name')} {i.get('display_amount') or ''}".strip()
                for i in rec.ingredients
                if i.get("name")
            )
            lines.append(f"Ingredients bought for it (use these): {listed}")
        at_hand = self._at_hand()
        if at_hand:
            lines.append(f"Also at home: {', '.join(at_hand)}")
        lines.append("Allergy rules (hard, never break): " + ("; ".join(hard) or "none"))
        if soft:
            lines.append("Preferences: " + "; ".join(soft))
        has_text = bool(card.steps)
        if job.kind == "edit" and state != "plain":
            lines.append("Current card (change only what the request asks):")
            lines.append(json.dumps(card_to_body(card), ensure_ascii=False))
        elif job.kind == "rewrite" and state != "plain":
            lines.append("Current card (fix it, keep what is good):")
            lines.append(json.dumps(card_to_body(card), ensure_ascii=False))
        elif has_text:
            lines.append("Source recipe (keep the dish, improve the writing):")
            lines.extend(f"- {s.text}" for s in card.steps)
        if job.instruction:
            lines.append(f"Request: {job.instruction}")
        if job.last_error:
            lines.append(f"The last attempt failed these checks, fix them: {job.last_error}")
        lines.append("Answer with the card as JSON only.")
        return WriterBrief(
            job_id=job.job_id,
            attempt=job.attempts,
            recipe_id=job.recipe_id,
            kind=job.kind,
            system=WRITER_RULES,
            prompt="\n".join(lines),
            schema=CARD_SCHEMA,
        )

    def claim(self) -> WriterBrief | None:
        job = claim_next_job(self._db, now=self._guards.clock.now())
        if job is None:
            return None
        try:
            return self.brief_for(job)
        except ServiceError as exc:
            finish_job(
                self._db, job.job_id, status="failed", now=self._guards.clock.now(), error=str(exc)
            )
            return None

    def save_result(
        self,
        job_id: int,
        body: Mapping[str, object],
        *,
        model: str,
        fallback: bool = False,
        attempt: int | None = None,
    ) -> dict[str, object]:
        """Check a written card and store it as a new version. Returns issues when it fails."""
        job = self._running_job(job_id, attempt)
        now = self._guards.clock.now()
        rec = get_recipe(self._db, job.household_id, job.recipe_id)
        if rec is None:
            finish_job(self._db, job_id, status="failed", now=now, error="recipe gone")
            raise ServiceError("meals.recipe_not_found", f"Recipe {job.recipe_id!r} not found")
        try:
            card = parse_card(body)
        except CardFormatError as exc:
            return self._reject(job, [CardIssue("format", str(exc))])
        issues = [*check_card(card), *self.allergy_gate(card, None)]
        if issues:
            return self._reject(job, issues)
        insert_card_version(
            self._db,
            job.household_id,
            job.recipe_id,
            body=card_to_body(card),
            portions=card.portions,
            model=model,
            needs_rewrite=fallback,
            now=now,
        )
        raw_aliases = body.get("aliases")
        if isinstance(raw_aliases, list):
            meta = get_recipe_meta(self._db, job.household_id, job.recipe_id)
            set_recipe_meta(
                self._db,
                job.household_id,
                job.recipe_id,
                recipe_type=meta.recipe_type if meta else "dinner",
                aliases=[*(meta.aliases if meta else ()), *(str(a) for a in raw_aliases)][:20],
                now=now,
            )
        # A recipe started from a title (even if an edit was folded into its first job).
        if rec.source == "own" and not rec.ingredients:
            upsert_recipe(
                self._db,
                household_id=job.household_id,
                recipe_id=rec.recipe_id,
                source="own",
                title=card.title,
                ingredients=[{"name": i.name} for i in card.ingredients()],
                now=now,
                prep_minutes=card.minutes,
                base_portions=card.portions,
                default_portions=card.portions,
                kinds=rec.kinds,
            )
        finish_job(self._db, job_id, status="done", now=now)
        if fallback:
            # Keep the fallback card, and ask the strong writer again later.
            enqueue_recipe_job(
                self._db,
                job.household_id,
                job.recipe_id,
                kind="rewrite",
                now=now,
                not_before=now + timedelta(hours=2),
                instruction="written by the fallback model; rewrite to full quality",
            )
        return {"saved": True, "recipe_id": job.recipe_id, "issues": []}

    def _reject(self, job: RecipeJob, issues: Sequence[CardIssue]) -> dict[str, object]:
        text = "; ".join(f"{i.code}: {i.detail}" for i in issues)[:500]
        return {
            "saved": False,
            "recipe_id": job.recipe_id,
            "issues": [{"code": i.code, "detail": i.detail} for i in issues],
            "error": text,
        }

    def _running_job(self, job_id: int, attempt: int | None) -> RecipeJob:
        """The job, if this worker still holds it. A stale worker's late answer is refused."""
        job = get_job(self._db, job_id)
        if job is None or job.status != "running":
            raise ServiceError("recipes.job_not_running", f"Job {job_id} is not running")
        if attempt is not None and attempt != job.attempts:
            raise ServiceError(
                "recipes.job_reclaimed", f"Job {job_id} was taken over by another run"
            )
        return job

    def fail(self, job_id: int, error: str, *, attempt: int | None = None) -> dict[str, object]:
        job = self._running_job(job_id, attempt)
        now = self._guards.clock.now()
        if job.attempts >= _MAX_ATTEMPTS:
            finish_job(self._db, job_id, status="failed", now=now, error=error)
            return {"job_id": job_id, "status": "failed"}
        backoff = timedelta(minutes=2 * 3 ** (job.attempts - 1))
        finish_job(self._db, job_id, status="queued", now=now, error=error, retry_in=backoff)
        return {"job_id": job_id, "status": "queued", "retry_in_s": int(backoff.total_seconds())}

    # ------------------------------------------------------------- import

    def import_card(
        self,
        body: Mapping[str, object],
        *,
        recipe_id: str | None = None,
        recipe_type: str = "dinner",
        aliases: Sequence[str] = (),
        model: str = "import",
    ) -> dict[str, object]:
        """Save a ready card as is (after the same checks), creating the recipe when needed."""
        try:
            card = parse_card(body)
        except CardFormatError as exc:
            raise ServiceError("recipes.invalid_card", str(exc)) from exc
        issues = [*check_card(card), *self.allergy_gate(card, None)]
        if issues:
            return {
                "saved": False,
                "issues": [{"code": i.code, "detail": i.detail} for i in issues],
            }
        if recipe_type not in RECIPE_TYPES:
            raise ServiceError("recipes.invalid_type", f"type must be one of {RECIPE_TYPES}")
        now = self._guards.clock.now()
        rid = recipe_id or f"own:{_slug(card.title)}"
        if get_recipe(self._db, self.household_id, rid) is None:
            upsert_recipe(
                self._db,
                household_id=self.household_id,
                recipe_id=rid,
                source="own",
                title=card.title,
                ingredients=[{"name": i.name} for i in card.ingredients()],
                now=now,
                prep_minutes=card.minutes,
                base_portions=card.portions,
                default_portions=card.portions,
            )
        set_recipe_meta(
            self._db,
            self.household_id,
            rid,
            recipe_type=recipe_type,
            aliases=[card.title, *aliases],
            now=now,
        )
        version = insert_card_version(
            self._db,
            self.household_id,
            rid,
            body=card_to_body(card),
            portions=card.portions,
            model=model,
            needs_rewrite=False,
            now=now,
        )
        return {"saved": True, "recipe_id": rid, "version": version}

    def is_dinner(self, recipe_id: str) -> bool:
        return self.recipe_type(recipe_id) == "dinner"


def summary_line(show: RecipeShow) -> str:
    """One line for the assistant: never the card itself."""
    if show.shown is None:
        return show.message
    s = show.shown
    parts = [s.title, s.portions_label]
    if s.minutes:
        parts.append(f"{s.minutes} min")
    if show.missing:
        parts.append("mangler trolig: " + ", ".join(m.lower() for m in show.missing))
    if show.state != "polished":
        parts.append("pusses opp i bakgrunnen")
    return " · ".join(parts)
