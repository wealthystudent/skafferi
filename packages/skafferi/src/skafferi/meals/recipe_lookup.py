# SPDX-License-Identifier: Apache-2.0

"""Find a recipe from loose Norwegian or English text: a day, title words, aliases, ingredients
or a category. Pure and deterministic; the caller passes today's date and the catalogue.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final, Literal

from skafferi.identity.allergens import fold_text

_WEEKDAYS: Final[dict[str, int]] = {
    "mandag": 0,
    "monday": 0,
    "tirsdag": 1,
    "tuesday": 1,
    "onsdag": 2,
    "wednesday": 2,
    "torsdag": 3,
    "thursday": 3,
    "fredag": 4,
    "friday": 4,
    "lordag": 5,
    "saturday": 5,
    "sondag": 6,
    "sunday": 6,
}
_MONTHS: Final[dict[str, int]] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "mai": 5,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "okt": 10,
    "oct": 10,
    "nov": 11,
    "des": 12,
    "dec": 12,
}
_TODAY: Final = ("i dag", "idag", "today", "tonight", "i kveld", "ikveld", "dagens", "kveldens")
_TOMORROW: Final = ("i morgen", "imorgen", "tomorrow", "morgendagens")
_YESTERDAY: Final = ("i gar", "igar", "yesterday", "gardagens")
_THIS_WEEK: Final = ("denne uka", "denne uken", "i uka", "i uke", "this week", "ukas", "uka")

_STOP: Final = frozenset(
    [
        "fa",
        "se",
        "er",
        "ha",
        "let",
        "see",
        "have",
        "get",
        "open",
        "apne",
        "a",
        "an",
        "the",
        "one",
        "this",
        "that",
        "these",
        "my",
        "our",
        "your",
        "i",
        "im",
        "i'm",
        "me",
        "we",
        "you",
        "it",
        "its",
        "is",
        "are",
        "was",
        "to",
        "of",
        "for",
        "on",
        "in",
        "at",
        "with",
        "and",
        "or",
        "recipe",
        "recipes",
        "oppskrift",
        "oppskriften",
        "oppskrifter",
        "week",
        "weeks",
        "weekly",
        "s",
        "make",
        "makes",
        "making",
        "made",
        "cook",
        "cooking",
        "cooked",
        "bake",
        "baking",
        "baked",
        "want",
        "show",
        "give",
        "find",
        "use",
        "used",
        "usual",
        "usually",
        "again",
        "some",
        "please",
        "can",
        "could",
        "would",
        "like",
        "how",
        "do",
        "does",
        "what",
        "which",
        "ones",
        "dish",
        "dinner",
        "meal",
        "tonight",
        "today",
        "tomorrow",
        "yesterday",
        "den",
        "det",
        "blir",
        "hvordan",
        "whats",
        "de",
        "en",
        "et",
        "ei",
        "jeg",
        "vi",
        "du",
        "meg",
        "oss",
        "min",
        "mitt",
        "mine",
        "var",
        "vart",
        "vare",
        "har",
        "skal",
        "vil",
        "kan",
        "lage",
        "lager",
        "laget",
        "lagde",
        "lag",
        "bake",
        "baker",
        "bakte",
        "steke",
        "steker",
        "vise",
        "vis",
        "gi",
        "finn",
        "bruk",
        "bruker",
        "brukte",
        "pleier",
        "igjen",
        "litt",
        "noen",
        "hva",
        "hvilken",
        "hvilke",
        "som",
        "med",
        "og",
        "eller",
        "til",
        "fra",
        "pa",
        "av",
        "for",
        "i",
        "denne",
        "dette",
        "disse",
        "uka",
        "uken",
        "ukas",
        "uke",
        "middag",
        "middagen",
        "middager",
        "retten",
        "rett",
        "mat",
        "kveld",
        "dag",
        "dagens",
        "morgen",
        "gar",
        "the'",
        "fra",
        "igjen",
        "vanlige",
        "vanlig",
    ]
)

# English (and a few Norwegian) words mapped to folded Norwegian stems.
_PHRASES: Final[dict[str, tuple[str, ...]]] = {
    "cinnamon roll": ("kanelbolle", "kanelsnurr"),
    "cinnamon bun": ("kanelbolle", "kanelsnurr"),
    "root vegetable": ("rotgronnsak",),
    "ground beef": ("kjottdeig",),
    "minced meat": ("kjottdeig",),
    "fish soup": ("fiskesuppe",),
    "fish cake": ("fiskekake",),
    "meat ball": ("kjottbolle", "kjottkake"),
    "american pancake": ("amerikanske pannekak", "pannekak"),
}
_WORDS: Final[dict[str, tuple[str, ...]]] = {
    "pancake": ("pannekak",),
    "pannekak": ("pancake",),
    "coffee": ("kaffe",),
    "kaffe": ("coffee",),
    "tea": ("te",),
    "bread": ("brod",),
    "bun": ("bolle",),
    "roll": ("bolle", "rull"),
    "waffle": ("vaffel", "vafl"),
    "porridge": ("grot",),
    "oatmeal": ("havregrot",),
    "cake": ("kake",),
    "cookie": ("kjeks", "cookie"),
    "soup": ("suppe",),
    "stew": ("gryte",),
    "casserole": ("gryte",),
    "salad": ("salat",),
    "noodle": ("nudl",),
    "rice": ("ris",),
    "potato": ("potet",),
    "salmon": ("laks",),
    "cod": ("torsk", "skrei"),
    "trout": ("orret",),
    "shrimp": ("reke",),
    "prawn": ("reke",),
    "chicken": ("kylling",),
    "beef": ("storfe", "biff", "okse"),
    "pork": ("svin",),
    "lamb": ("lam",),
    "meatball": ("kjottbolle", "kjottkake"),
    "sausage": ("polse",),
    "lasagna": ("lasagne",),
    "omelet": ("omelett",),
    "omelette": ("omelett",),
    "egg": ("egg",),
    "cheese": ("ost",),
    "mushroom": ("sopp",),
    "spinach": ("spinat",),
    "carrot": ("gulrot",),
    "onion": ("lok",),
    "garlic": ("hvitlok",),
    "lentil": ("linse",),
    "bean": ("bonne",),
    "chickpea": ("kikert",),
    "pie": ("pai",),
    "pizza": ("pizza",),
    "taco": ("taco",),
    "curry": ("curry",),
    "smoothie": ("smoothie",),
    "chocolate": ("sjokolade",),
    "cinnamon": ("kanel",),
    "vegetable": ("gronnsak",),
    "fish": ("fisk",),
    "meat": ("kjott",),
    "seafood": ("sjomat", "fisk"),
    "vegetarian": ("vegetar",),
    "vegan": ("vegan", "vegetar"),
    "breakfast": ("frokost",),
    "drink": ("drikke",),
}

# Categories: a key and the folded words that put a recipe in it.
CATEGORIES: Final[dict[str, tuple[str, ...]]] = {
    "fisk": (
        "fisk",
        "laks",
        "torsk",
        "skrei",
        "sei",
        "hyse",
        "orret",
        "makrell",
        "kveite",
        "sild",
        "tunfisk",
        "reke",
        "scampi",
        "krabbe",
        "blaskjell",
        "sjomat",
        "kolje",
        "pangasius",
    ),
    "kylling": ("kylling", "kalkun", "hone"),
    "kjott": (
        "kjott",
        "storfe",
        "biff",
        "okse",
        "kjottdeig",
        "svin",
        "lam",
        "bacon",
        "polse",
        "skinke",
        "entrecote",
        "indrefilet",
        "karbonade",
        "ribbe",
        "koteletter",
    ),
    "suppe": ("suppe",),
    "gryte": ("gryte", "curry", "lapskaus", "frikasse", "chili"),
    "pasta": (
        "pasta",
        "spagetti",
        "spaghetti",
        "penne",
        "tagliatelle",
        "lasagne",
        "makaroni",
        "fusilli",
        "rigatoni",
        "orzo",
    ),
    "rotgronnsak": (
        "rotgronnsak",
        "gulrot",
        "pastinakk",
        "kalrot",
        "sellerirot",
        "rodbet",
        "persillerot",
        "jordskokk",
        "sotpotet",
        "nepe",
    ),
    "vegetar": ("vegetar", "vegan", "linse", "bonne", "kikert", "tofu", "halloumi"),
    "bakst": ("kake", "bolle", "brod", "boller", "muffins", "snurr", "kanelsnurr", "rundstykke"),
}
_CATEGORY_ALIASES: Final[dict[str, str]] = {
    "fisk": "fisk",
    "fiske": "fisk",
    "fish": "fisk",
    "seafood": "fisk",
    "sjomat": "fisk",
    "kylling": "kylling",
    "chicken": "kylling",
    "kjott": "kjott",
    "meat": "kjott",
    "suppe": "suppe",
    "soup": "suppe",
    "gryte": "gryte",
    "stew": "gryte",
    "pasta": "pasta",
    "rotgronnsak": "rotgronnsak",
    "root vegetable": "rotgronnsak",
    "vegetar": "vegetar",
    "vegetarian": "vegetar",
    "vegan": "vegetar",
    "bakst": "bakst",
}
_SUFFIXES: Final = ("ene", "ane", "er", "en", "et", "ar", "s", "e", "a")


@dataclass(frozen=True, slots=True)
class LookupRecipe:
    recipe_id: str
    title: str
    recipe_type: str = "dinner"
    aliases: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    ingredients: tuple[str, ...] = ()
    times_used: int = 0
    last_used_on: date | None = None


@dataclass(frozen=True, slots=True)
class LookupResult:
    kind: Literal["day", "match", "choices", "none"]
    recipe_ids: tuple[str, ...] = ()
    plan_date: date | None = None


def _norm(text: str) -> str:
    folded = fold_text(text)
    folded = re.sub(r"[\u2019'`]s\b", "", folded)
    return " ".join(re.sub(r"[^a-z0-9.\-/ ]+", " ", folded).split())


def _stem(word: str) -> str:
    if len(word) > 5:
        for suf in _SUFFIXES:
            if word.endswith(suf) and len(word) - len(suf) >= 4:
                return word[: -len(suf)]
    return word


def _stems(text: str) -> str:
    """'pannekakene' and 'pannekaker' compare equal."""
    return " ".join(_stem(w) for w in text.split())


def _has_phrase(text: str, phrases: Sequence[str]) -> bool:
    return any(re.search(rf"(?<![a-z]){re.escape(p)}(?![a-z])", text) for p in phrases)


def parse_day(text: str, *, today: date, plan_days: Sequence[date] = ()) -> date | None:
    """Return the date a request points at, or None when it names no day."""
    q = _norm(text)
    if _has_phrase(q, _TOMORROW):
        return today + timedelta(days=1)
    if _has_phrase(q, _YESTERDAY):
        return today - timedelta(days=1)
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", q)
    if m:
        return _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\b", q)
    if m:
        year = int(m.group(3)) if m.group(3) else _near_year(today, int(m.group(2)))
        year = year + 2000 if year < 100 else year
        return _safe_date(year, int(m.group(2)), int(m.group(1)))
    for m in [
        *re.finditer(r"\b(\d{1,2})\.? ?([a-z]+)\b", q),
        *re.finditer(r"\b([a-z]+) (\d{1,2})\b", q),
    ]:
        a, b = m.group(1), m.group(2)
        day_s, word = (a, b) if a.isdigit() else (b, a)
        # "4 marinert kylling" and "dessert 2" are not dates: the whole word must be a month.
        if word in _MONTH_NAMES or (len(word) == 3 and word in _MONTHS):
            month = _MONTHS[word[:3]]
            return _safe_date(_near_year(today, month), month, int(day_s))
    for name, wd in _WEEKDAYS.items():
        if re.search(rf"\b{name}(?:ens|en|s)?\b", q):
            in_plan = sorted(d for d in plan_days if d.weekday() == wd)
            upcoming = [d for d in in_plan if d >= today]
            if upcoming:
                return upcoming[0]
            if in_plan:
                return in_plan[-1]
            return today + timedelta(days=(wd - today.weekday()) % 7)
    if _has_phrase(q, _TODAY):
        return today
    return None


def _near_year(today: date, month: int) -> int:
    if month - today.month > 6:
        return today.year - 1
    if today.month - month > 6:
        return today.year + 1
    return today.year


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _terms(q: str) -> list[tuple[str, ...]]:
    """Each content word of the query with its alternatives (stem, translations)."""
    terms: list[tuple[str, ...]] = []
    rest = q
    for phrase, alts in _PHRASES.items():
        for variant in (phrase, phrase + "s"):
            if re.search(rf"\b{re.escape(variant)}\b", rest):
                terms.append((phrase, *alts))
                rest = re.sub(rf"\b{re.escape(variant)}\b", " ", rest)
                break
    for word in rest.split():
        if word in _STOP or len(word) < 2 or any(c.isdigit() for c in word) or _is_day_word(word):
            continue
        # "fiskeretten", "kyllingretter": the dish word is the first part.
        word = re.sub(
            r"(?<=[a-z]{3})(?:retten|rettene|retter|rett|middagen|middag|oppskriften|oppskrift)$",
            "",
            word,
        )
        base = word[:-1] if word.endswith("s") and len(word) > 3 else word
        options = {word, base, _stem(word)}
        for key in (word, base, _stem(word)):
            options.update(_WORDS.get(key, ()))
        terms.append(tuple(sorted(options, key=len, reverse=True)))
    return terms


def _is_day_word(word: str) -> bool:
    if any(word.startswith(d) and len(word) - len(d) <= 3 for d in _WEEKDAYS):
        return True
    return len(word) >= 3 and word[:3] in _MONTHS and (len(word) == 3 or word in _MONTH_NAMES)


_MONTH_NAMES: Final = frozenset(
    {
        "januar",
        "january",
        "februar",
        "february",
        "mars",
        "march",
        "april",
        "juni",
        "june",
        "juli",
        "july",
        "august",
        "september",
        "oktober",
        "october",
        "november",
        "desember",
        "december",
    }
)


def _contains(text: str, alt: str) -> bool:
    if len(alt) <= 3:
        return re.search(rf"\b{re.escape(alt)}\b", text) is not None
    return alt in text


def _category_of(term: tuple[str, ...]) -> str | None:
    for alt in term:
        if alt in _CATEGORY_ALIASES:
            return _CATEGORY_ALIASES[alt]
    return None


# Words that name a recipe type rather than an ingredient: "frokost", "bakst", "drikke".
_TYPE_WORDS: Final = {
    "frokost": "breakfast",
    "breakfast": "breakfast",
    "bakst": "baking",
    "bakverk": "baking",
    "drikke": "drink",
    "drink": "drink",
    "drinks": "drink",
}


def _type_of(term: tuple[str, ...]) -> str | None:
    return next((_TYPE_WORDS[a] for a in term if a in _TYPE_WORDS), None)


def _in_category(cat: str, haystack: str) -> bool:
    return any(_contains(haystack, w) for w in CATEGORIES.get(cat, ()))


def rank_recipes(
    query: str,
    *,
    today: date,
    catalog: Sequence[LookupRecipe],
    week: Mapping[date, str],
) -> list[tuple[float, float, int, str]]:
    """Score every recipe against the content words of a query, best first."""
    q = _norm(query)
    terms = _terms(q)
    if not terms:
        return []
    week_ids = set(week.values())
    only_week = _has_phrase(q, _THIS_WEEK)
    scored: list[tuple[float, float, int, str]] = []
    for rec in catalog:
        title = _norm(rec.title)
        aliases = [_norm(a) for a in rec.aliases]
        ings = " | ".join(_norm(i) for i in rec.ingredients)
        kinds = " ".join(_norm(k) for k in rec.kinds)
        everything = f"{title} | {ings} | {kinds}"
        core = " ".join(w for w in q.split() if w not in _STOP)
        score = 0.0
        hit = 0
        core_stem = _stems(core)
        # An alias wins outright when it says the same thing or covers every word asked for:
        # "pannekakene", "the pancakes I make", "American pancakes" all name "pannekaker".
        if core and any(
            core == a
            or core.rstrip("s") == a.rstrip("s")
            or core_stem == _stems(a)
            or all(any(_contains(a, alt) for alt in term) for term in terms)
            for a in aliases
        ):
            score += 20
            hit = len(terms)
        else:
            for term in terms:
                best = 0.0
                if any(_contains(title, a) for a in term):
                    best = 6.0
                elif any(_contains(a_text, a) for a_text in aliases for a in term):
                    best = 5.0
                elif (wanted := _type_of(term)) is not None:
                    best = 4.0 if rec.recipe_type == wanted else 0.0
                else:
                    cat = _category_of(term)
                    if cat is not None and _in_category(cat, everything):
                        best = 4.0
                    elif any(_contains(ings, a) for a in term) or any(
                        _contains(kinds, a) for a in term
                    ):
                        best = 2.0
                if best:
                    hit += 1
                    score += best
        if not hit:
            continue
        coverage = hit / len(terms)
        if coverage < 0.5:
            continue
        in_week = rec.recipe_id in week_ids
        if only_week and week_ids and not in_week:
            continue
        boost = 0.0
        if in_week:
            # A dish planned this week wins a tie with an equally good match elsewhere.
            boost += 4
        if rec.last_used_on is not None and (today - rec.last_used_on).days <= 45:
            boost += 1
        boost += min(rec.times_used, 5) * 0.2
        scored.append((coverage, score + boost, -len(rec.title), rec.recipe_id))

    scored.sort(reverse=True)
    return scored


def find_recipes(
    query: str,
    *,
    today: date,
    catalog: Sequence[LookupRecipe],
    week: Mapping[date, str],
    max_choices: int = 4,
) -> LookupResult:
    """Resolve a loose request to one recipe, a short list, a planned day, or nothing."""
    q = _norm(query)
    day = parse_day(query, today=today, plan_days=tuple(week))
    terms = _terms(q)
    if day is not None and not terms:
        return LookupResult("day", plan_date=day)
    if not terms:
        return LookupResult("none")

    # A named dish wins over the day: "I'm making cinnamon rolls today" is not today's dinner.
    scored = rank_recipes(query, today=today, catalog=catalog, week=week)
    if not scored:
        return LookupResult("none")
    if day is not None and week.get(day) in {s[3] for s in scored if s[0] == scored[0][0]}:
        # "the fish on friday": the planned dish, with its planned portions.
        return LookupResult("day", plan_date=day)
    top = scored[0]
    rivals = [s for s in scored[1:] if s[0] == top[0]]
    if not rivals or top[1] - rivals[0][1] >= 4:
        return LookupResult("match", (top[3],))
    close = [top, *[s for s in rivals if top[1] - s[1] < 4]]
    return LookupResult("choices", tuple(s[3] for s in close[:max_choices]))
