# SPDX-License-Identifier: Apache-2.0

"""Structured recipe cards: parsing, deterministic checks, and scaling with sensible rounding.

A card is stored once per recipe at its base portions. Steps refer to ingredient amounts with
`[[id]]` (the whole amount) or `[[id:30]]` (part of it, in the ingredient's unit), so scaling
keeps the steps and the ingredient list in sync.
"""

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from skafferi.identity.allergens import AllergenRuleSpec, text_hits_rule

CARD_FORMAT: Final = "card/1"
RecipeType = Literal["dinner", "baking", "breakfast", "drink", "other"]
RECIPE_TYPES: Final[tuple[RecipeType, ...]] = ("dinner", "baking", "breakfast", "drink", "other")

MAX_STEP_WORDS: Final = 50
MAX_TIP_WORDS: Final = 25
MAX_STEPS: Final = 20
MAX_INGREDIENTS: Final = 40
MAX_TITLE_CHARS: Final = 70
MAX_LEAD_CHARS: Final = 220

_REF_RE: Final = re.compile(r"\[\[([a-z0-9_]{1,24})(?::([0-9]+(?:[.,][0-9]+)?))?\]\]")
_ID_RE: Final = re.compile(r"^[a-z0-9_]{1,24}$")
_FRACTIONS: Final[tuple[tuple[float, str], ...]] = (
    (0.25, "¼"),
    (1 / 3, "⅓"),
    (0.5, "½"),
    (2 / 3, "⅔"),
    (0.75, "¾"),
)
# Units counted in whole pieces, and pieces that are never split.
_PIECE_UNITS: Final = frozenset(
    {"", "stk", "fedd", "boks", "pk", "pakke", "beger", "pose", "skive"}
)
_NEVER_SPLIT: Final = ("egg",)
_SPOON_UNITS: Final = frozenset({"ss", "ts", "krm"})
# Phrases that add nothing when repeated on every step.
_FILLER: Final = ("ved romtemperatur", "at room temperature")


@dataclass(frozen=True, slots=True)
class CardIngredient:
    id: str
    name: str
    amount: float | None = None
    unit: str = ""
    basic: bool = False
    sku_id: int | None = None
    note: str = ""


@dataclass(frozen=True, slots=True)
class CardGroup:
    name: str
    items: tuple[CardIngredient, ...]


@dataclass(frozen=True, slots=True)
class CardStep:
    text: str
    minutes: int | None = None
    tip: str | None = None


@dataclass(frozen=True, slots=True)
class RecipeCard:
    title: str
    lead: str
    minutes: int
    portions: float
    groups: tuple[CardGroup, ...]
    steps: tuple[CardStep, ...]
    serves: str = ""
    plain: bool = False

    def ingredients(self) -> tuple[CardIngredient, ...]:
        return tuple(i for g in self.groups for i in g.items)


@dataclass(frozen=True, slots=True)
class CardIssue:
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class ShownItem:
    id: str
    name: str
    amount: str
    missing: bool = False


@dataclass(frozen=True, slots=True)
class ShownCard:
    """A card scaled to the portions asked for, with every amount already formatted."""

    title: str
    lead: str
    minutes: int
    portions_label: str
    groups: tuple[tuple[str, tuple[ShownItem, ...]], ...]
    steps: tuple[CardStep, ...]
    portions: float
    factor: float = 1.0
    meta: Mapping[str, object] = field(default_factory=dict)


class CardFormatError(ValueError):
    """Raised when a card body cannot be read at all."""


def _num(raw: object) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise CardFormatError("amount must be a number")
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        try:
            val = float(raw.replace(",", "."))
        except ValueError as exc:
            raise CardFormatError(f"amount {raw!r} is not a number") from exc
    else:
        raise CardFormatError("amount must be a number")
    if not math.isfinite(val) or val <= 0:
        raise CardFormatError(f"amount {raw!r} must be above zero")
    return val


def _text(raw: object, field_name: str, *, required: bool = True) -> str:
    if raw is None and not required:
        return ""
    if not isinstance(raw, str):
        raise CardFormatError(f"{field_name} must be text")
    return " ".join(raw.split())


def parse_card(body: Mapping[str, object]) -> RecipeCard:
    """Read a stored or written card body. Raises CardFormatError on malformed structure."""
    raw_groups = body.get("groups")
    raw_steps = body.get("steps")
    if not isinstance(raw_groups, list) or not isinstance(raw_steps, list):
        raise CardFormatError("groups and steps must be lists")
    groups: list[CardGroup] = []
    for g in raw_groups:
        if not isinstance(g, Mapping) or not isinstance(g.get("items"), list):
            raise CardFormatError("each group needs items")
        items: list[CardIngredient] = []
        for it in g["items"]:
            if not isinstance(it, Mapping):
                raise CardFormatError("each ingredient must be an object")
            sku = it.get("sku_id")
            items.append(
                CardIngredient(
                    id=_text(it.get("id"), "id"),
                    name=_text(it.get("name"), "name"),
                    amount=_num(it.get("amount")),
                    unit=_text(it.get("unit"), "unit", required=False).lower(),
                    basic=bool(it.get("basic", False)),
                    sku_id=sku if isinstance(sku, int) and not isinstance(sku, bool) else None,
                    note=_text(it.get("note"), "note", required=False),
                )
            )
        groups.append(CardGroup(_text(g.get("name"), "group name", required=False), tuple(items)))
    steps: list[CardStep] = []
    for s in raw_steps:
        if not isinstance(s, Mapping):
            raise CardFormatError("each step must be an object")
        raw_min = s.get("minutes")
        minutes = int(raw_min) if isinstance(raw_min, (int, float)) and raw_min > 0 else None
        tip = _text(s.get("tip"), "tip", required=False) or None
        steps.append(CardStep(_text(s.get("text"), "step text"), minutes, tip))
    raw_minutes = body.get("minutes")
    portions = _num(body.get("portions")) or 4.0
    return RecipeCard(
        title=_text(body.get("title"), "title"),
        lead=_text(body.get("lead"), "lead", required=False),
        minutes=int(raw_minutes) if isinstance(raw_minutes, (int, float)) else 0,
        portions=portions,
        groups=tuple(groups),
        steps=tuple(steps),
        serves=_text(body.get("serves"), "serves", required=False),
        plain=bool(body.get("plain", False)),
    )


def card_to_body(card: RecipeCard) -> dict[str, object]:
    """Serialise a card to its stored JSON body."""
    return {
        "format": CARD_FORMAT,
        "title": card.title,
        "lead": card.lead,
        "minutes": card.minutes,
        "portions": card.portions,
        "serves": card.serves,
        "plain": card.plain,
        "groups": [
            {
                "name": g.name,
                "items": [
                    {
                        k: v
                        for k, v in (
                            ("id", i.id),
                            ("name", i.name),
                            ("amount", i.amount),
                            ("unit", i.unit),
                            ("basic", i.basic or None),
                            ("sku_id", i.sku_id),
                            ("note", i.note or None),
                        )
                        if v is not None
                    }
                    for i in g.items
                ],
            }
            for g in card.groups
        ],
        "steps": [
            {k: v for k, v in (("text", s.text), ("minutes", s.minutes), ("tip", s.tip)) if v}
            for s in card.steps
        ],
    }


def _words(text: str) -> int:
    return len(_REF_RE.sub("X", text).split())


def check_card(
    card: RecipeCard,
    *,
    hard_rules: Sequence[AllergenRuleSpec] = (),
    extra_text: Sequence[str] = (),
) -> list[CardIssue]:
    """Deterministic checks run before any card is saved. An empty list means it may be saved.

    Allergy checks fail closed: a hard rule that cannot be judged from text is an issue too.
    """
    issues: list[CardIssue] = []

    def bad(code: str, detail: str) -> None:
        issues.append(CardIssue(code, detail))

    if not card.title or len(card.title) > MAX_TITLE_CHARS:
        bad("title", f"title must be 1 to {MAX_TITLE_CHARS} characters")
    if len(card.lead) > MAX_LEAD_CHARS:
        bad("lead", f"lead must be at most {MAX_LEAD_CHARS} characters")
    if not 1 <= card.minutes <= 2880:
        bad("minutes", "total minutes must be between 1 and 2880")
    items = card.ingredients()
    if not 1 <= len(items) <= MAX_INGREDIENTS:
        bad("ingredients", f"need 1 to {MAX_INGREDIENTS} ingredients")
    if not 1 <= len(card.steps) <= MAX_STEPS:
        bad("steps", f"need 1 to {MAX_STEPS} steps")
    by_id: dict[str, CardIngredient] = {}
    for it in items:
        if not _ID_RE.match(it.id):
            bad("ingredient_id", f"ingredient id {it.id!r} must be a-z, 0-9 or _")
        if it.id in by_id:
            bad("ingredient_id", f"ingredient id {it.id!r} is used twice")
        by_id[it.id] = it
        if not it.name:
            bad("ingredient_name", f"ingredient {it.id!r} has no name")
    named = [g for g in card.groups if g.name]
    if named and len(named) != len(card.groups):
        bad("groups", "either every group has a name or there is one unnamed group")
    if len(card.groups) > 1 and not named:
        bad("groups", "several groups need names")

    used: dict[str, float] = {}
    whole_refs: dict[str, int] = {}
    filler_steps = 0
    for n, step in enumerate(card.steps, start=1):
        if not step.text:
            bad("step_text", f"step {n} is empty")
        if "**" in step.text or "<" in step.text or ">" in step.text:
            bad("step_text", f"step {n} must not contain markup")
        if _words(step.text) > MAX_STEP_WORDS:
            bad("step_length", f"step {n} has more than {MAX_STEP_WORDS} words")
        if step.tip is not None and _words(step.tip) > MAX_TIP_WORDS:
            bad("tip_length", f"tip on step {n} has more than {MAX_TIP_WORDS} words")
        if step.tip is not None and ("[[" in step.tip or "<" in step.tip or "**" in step.tip):
            bad("tip_text", f"tip on step {n} must be plain text")
        if any(f in step.text.lower() for f in _FILLER):
            filler_steps += 1
        if step.minutes is not None and not 1 <= step.minutes <= 600:
            bad("step_minutes", f"step {n} minutes must be 1 to 600")
        for m in _REF_RE.finditer(step.text):
            rid, part = m.group(1), m.group(2)
            ing = by_id.get(rid)
            if ing is None:
                bad("ref", f"step {n} refers to unknown ingredient {rid!r}")
                continue
            if part is None:
                whole_refs[rid] = whole_refs.get(rid, 0) + 1
                used[rid] = used.get(rid, 0.0) + (ing.amount or 0.0)
            elif ing.amount is None:
                bad("ref", f"step {n} gives a part of {rid!r}, which has no amount")
            else:
                used[rid] = used.get(rid, 0.0) + float(part.replace(",", "."))
        if "[[" in _REF_RE.sub("", step.text):
            bad("ref", f"step {n} has a malformed reference")
    if filler_steps > 1:
        bad("filler", "do not repeat 'ved romtemperatur' on several steps")
    for it in items:
        if it.id not in used and it.id not in whole_refs:
            bad("unused", f"ingredient {it.id!r} is never used in a step")
            continue
        if it.amount is not None:
            total = used.get(it.id, 0.0)
            if abs(total - it.amount) > max(0.02 * it.amount, 0.01):
                bad(
                    "amounts",
                    f"steps use {_fmt_plain(total)} {it.unit} of {it.id!r}, "
                    f"the list says {_fmt_plain(it.amount)} {it.unit}",
                )
    issues.extend(allergy_issues(card, hard_rules, extra_text=extra_text))
    return issues


_SEGMENT_RE: Final = re.compile(
    r"[,;:/()\n.!?]|\s(?:eller|og|med|or|and|with|\+|&)\s", re.IGNORECASE
)


def allergy_issues(
    card: RecipeCard,
    hard_rules: Sequence[AllergenRuleSpec],
    *,
    extra_text: Sequence[str] = (),
) -> list[CardIssue]:
    """Check every ingredient line, group, step and tip against hard rules, failing closed."""
    texts = [card.title, card.lead, card.serves, *extra_text]
    texts.extend(f"{i.name} {i.note}" for i in card.ingredients())
    texts.extend(g.name for g in card.groups if g.name)
    for s in card.steps:
        texts.append(_REF_RE.sub(" ", s.text))
        if s.tip:
            texts.append(s.tip)
    # An exemption ("melkefri") only covers its own part: "melkefri margarin eller smør" fails.
    segments = [seg for text in texts if text for seg in _SEGMENT_RE.split(text) if seg.strip()]
    issues: list[CardIssue] = []
    for rule in hard_rules:
        for text in segments:
            hit = text_hits_rule(text, rule)
            if hit is None:
                issues.append(
                    CardIssue("allergy_unknown", f"rule {rule.rule_id} cannot be checked on text")
                )
                break
            if hit:
                issues.append(CardIssue("allergy", f"{text!r} breaks rule {rule.rule_id}"))
                break
    return issues


def _fmt_plain(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(round(val))
    return f"{val:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _fraction(val: float) -> str | None:
    whole = math.floor(val + 1e-9)
    frac = val - whole
    if frac < 1e-6:
        return str(whole)
    for target, glyph in _FRACTIONS:
        if abs(frac - target) < 0.02:
            return f"{whole}{glyph}" if whole else glyph
    return None


def _round_to(val: float, step: float) -> float:
    # Half up, so 62.5 g becomes 65 g rather than banker's 60 g.
    return max(step, math.floor(val / step + 0.5 + 1e-9) * step)


def round_amount(val: float, unit: str, name: str = "") -> float:
    """Round a scaled amount the way a cook would measure it."""
    unit = unit.lower()
    if any(word in name.lower() for word in _NEVER_SPLIT) and unit in _PIECE_UNITS:
        return float(max(1, round(val)))
    if unit in _PIECE_UNITS:
        return _round_to(val, 0.5) if val < 3 else float(max(1, round(val)))
    if unit == "g":
        if val < 10:
            return float(max(1, math.floor(val + 0.5)))
        return _round_to(val, 5)
    if unit == "kg":
        return _round_to(val, 0.05)
    if unit == "ml":
        return _round_to(val, 5 if val < 100 else 10)
    if unit == "dl":
        return _round_to(val, 0.25 if val < 2 else 0.5)
    if unit == "l":
        return _round_to(val, 0.25)
    if unit in _SPOON_UNITS:
        return _round_to(val, 0.25 if val < 2 else 0.5)
    return _round_to(val, 0.5) if val < 10 else float(round(val))


def format_amount(val: float | None, unit: str) -> str:
    if val is None:
        return ""
    unit = unit.strip()
    if unit == "g" and val >= 1000:
        val, unit = val / 1000, "kg"
    if unit == "ml" and val >= 100 and abs(val / 100 - round(val / 100 * 4) / 4) < 1e-6:
        val, unit = val / 100, "dl"
    text = _fraction(val) if unit not in ("g", "ml") else None
    if text is None:
        text = _fmt_plain(val)
    if unit.lower() in ("stk", "stk.", "pcs"):
        unit = ""  # "2 sitroner" reads better than "2 stk sitron"
    return f"{text} {unit}".strip()


def _scaled(it: CardIngredient, factor: float) -> float | None:
    if it.amount is None:
        return None
    if abs(factor - 1.0) < 1e-9:
        return it.amount
    return round_amount(it.amount * factor, it.unit, it.name)


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:] if text[:2] != text[:2].upper() else text


def _upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


def portions_label(portions: float) -> str:
    shown = _fraction(portions) or _fmt_plain(portions)
    return f"{shown} porsjon" if portions == 1 else f"{shown} porsjoner"


def show_card(
    card: RecipeCard,
    portions: float | None = None,
    *,
    missing: frozenset[str] = frozenset(),
) -> ShownCard:
    """Scale a card to `portions` and format every amount, keeping step parts in sync."""
    target = portions if portions is not None and portions > 0 else card.portions
    factor = target / card.portions
    items = {i.id: i for i in card.ingredients()}
    totals = {i.id: _scaled(i, factor) for i in items.values()}

    # Parts of one ingredient are rounded, then the last part takes the remainder so the
    # amounts in the steps still add up to the list.
    parts: dict[tuple[int, int], float] = {}
    by_ing: dict[str, list[tuple[int, int, float]]] = {}
    for sn, step in enumerate(card.steps):
        for mn, m in enumerate(_REF_RE.finditer(step.text)):
            if m.group(2) is not None and m.group(1) in items:
                by_ing.setdefault(m.group(1), []).append(
                    (sn, mn, float(m.group(2).replace(",", ".")))
                )
    for rid, refs in by_ing.items():
        it = items[rid]
        total = totals[rid]
        if total is None:
            continue
        done = 0.0
        for k, (sn, mn, part) in enumerate(refs):
            if (
                k == len(refs) - 1
                and it.amount
                and abs(sum(p for *_, p in refs) - it.amount) < (0.02 * it.amount + 0.01)
            ):
                # Exactly what is left of the rounded list amount, never rounded again.
                val = round(max(total - done, 0.0), 2)
            else:
                val = (
                    part
                    if abs(factor - 1.0) < 1e-9
                    else min(round_amount(part * factor, it.unit, it.name), max(total - done, 0.0))
                )
            parts[(sn, mn)] = val
            done += val

    steps: list[CardStep] = []
    for sn, step in enumerate(card.steps):
        out: list[str] = []
        pos = 0
        for mn, m in enumerate(_REF_RE.finditer(step.text)):
            out.append(step.text[pos : m.start()])
            pos = m.end()
            ref = items.get(m.group(1))
            if ref is None:
                continue
            name = _lower_first(ref.name)
            amt = parts.get((sn, mn)) if m.group(2) is not None else totals.get(ref.id)
            # A part rounded away to nothing reads as "the rest", not "0 ss".
            out.append(name if not amt else f"**{format_amount(amt, ref.unit)}** {name}")
        out.append(step.text[pos:])
        steps.append(CardStep("".join(out), step.minutes, step.tip))

    groups = tuple(
        (
            g.name,
            tuple(
                ShownItem(
                    id=i.id,
                    name=_upper_first(f"{i.name}, {i.note}" if i.note else i.name),
                    amount=format_amount(totals[i.id], i.unit),
                    missing=i.id in missing,
                )
                for i in g.items
            ),
        )
        for g in card.groups
    )
    label = card.serves if card.serves and abs(factor - 1.0) < 1e-9 else portions_label(target)
    return ShownCard(
        title=card.title,
        lead=card.lead,
        minutes=card.minutes,
        portions_label=label,
        groups=groups,
        steps=tuple(steps),
        portions=target,
        factor=factor,
    )


def plain_card(
    *,
    title: str,
    lead: str | None,
    minutes: int | None,
    portions: float,
    ingredients: Sequence[Mapping[str, object]],
    steps: Sequence[str],
    tips: Sequence[str] = (),
) -> RecipeCard:
    """Build a card from a plain stored recipe so it shows in the same template while polishing."""
    groups: dict[str, list[CardIngredient]] = {}
    for n, raw in enumerate(ingredients):
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        amount_text = str(raw.get("display_amount") or "").strip()
        amount, unit = _split_amount(amount_text)
        sku = raw.get("sku_id")
        groups.setdefault(str(raw.get("group_label") or ""), []).append(
            CardIngredient(
                id=f"i{n}",
                name=name,
                amount=amount,
                unit=unit if amount is not None else amount_text,
                basic=bool(raw.get("is_basic", False)),
                sku_id=sku if isinstance(sku, int) and not isinstance(sku, bool) else None,
            )
        )
    # Stored tips are not tied to a step. A single tip goes on the last step; several wait for
    # the polish, which places each one on its own step.
    tip_list = [t for t in (" ".join(str(t).split()) for t in tips) if t]
    last_tip = tip_list[0] if len(tip_list) == 1 else None
    card_steps = []
    for n, s in enumerate(steps):
        tip = last_tip if n == len(steps) - 1 else None
        card_steps.append(CardStep(" ".join(str(s).split()), None, tip))
    return RecipeCard(
        title=title,
        lead=lead or "",
        minutes=minutes or 0,
        portions=portions,
        groups=tuple(CardGroup(name, tuple(items)) for name, items in groups.items()),
        steps=tuple(card_steps),
        plain=True,
    )


_AMOUNT_RE: Final = re.compile(r"^\s*([0-9]+(?:[.,][0-9]+)?|[½¼¾⅓⅔])\s*([^\s0-9].*)?$")


def _split_amount(text: str) -> tuple[float | None, str]:
    m = _AMOUNT_RE.match(text)
    if m is None:
        return None, ""
    raw = m.group(1)
    glyphs = {"½": 0.5, "¼": 0.25, "¾": 0.75, "⅓": 1 / 3, "⅔": 2 / 3}
    val = glyphs.get(raw) or float(raw.replace(",", "."))
    return (val if val > 0 else None), (m.group(2) or "").strip()
