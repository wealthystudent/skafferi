# SPDX-License-Identifier: Apache-2.0

"""Structured EU-14 allergen model, lexicon scanner, and Novelty x Unknown = Ask matrix."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal

from skafferi.identity.ids import SkuId
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Dept


class Eu14Allergen(StrEnum):
    GLUTEN = "gluten"
    CRUSTACEANS = "crustaceans"
    EGGS = "eggs"
    FISH = "fish"
    PEANUTS = "peanuts"
    SOYBEANS = "soybeans"
    MILK = "milk"
    TREE_NUTS = "tree_nuts"
    CELERY = "celery"
    MUSTARD = "mustard"
    SESAME = "sesame"
    SULPHITES = "sulphites"
    LUPIN = "lupin"
    MOLLUSCS = "molluscs"


class AllergenLevel(StrEnum):
    CONTAINS = "contains"
    MAY_CONTAIN = "may_contain"
    FREE = "free"


class AllergenSource(StrEnum):
    PROVIDER = "provider"
    KASSAL = "kassal"
    LEXICON = "lexicon"
    HUMAN = "human"


class ClaimStatus(StrEnum):
    ACTIVE = "active"
    WITHDRAWN = "withdrawn"


class EffectiveAllergenStatus(StrEnum):
    CONTAINS = "contains"
    MAY_CONTAIN = "may_contain"
    FREE = "free"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"


class AllergenVerdict(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    BLOCK = "block"


class TrustBasis(StrEnum):
    HUMAN_CONFIRMED = "human_confirmed"
    GRANDFATHERED_HISTORY = "grandfathered_history"


class TrustScope(StrEnum):
    UNKNOWN_ONLY = "unknown_only"
    INCLUDES_MAY_CONTAIN = "includes_may_contain"


RevokeReason = Literal["gtin_changed", "allergen_update", "claim_withdrawn"]

_VERDICT_RANK: Final[dict[AllergenVerdict, int]] = {
    AllergenVerdict.ALLOW: 0,
    AllergenVerdict.ASK: 1,
    AllergenVerdict.BLOCK: 2,
}

_FOLD_MAP: Final = str.maketrans(
    {
        "ø": "o",
        "ö": "o",
        "å": "a",
        "é": "e",
        "è": "e",
        "ê": "e",
        "ë": "e",
        "á": "a",
        "à": "a",
        "â": "a",
        "ó": "o",
        "ò": "o",
        "ô": "o",
        "ü": "u",
        "ï": "i",
        "î": "i",
        "ç": "c",
        "ñ": "n",
    }
)


def fold_text(text: str) -> str:
    """Fold Norwegian and Latin diacritics to plain ASCII lowercase."""
    return text.casefold().replace("æ", "ae").replace("ä", "ae").translate(_FOLD_MAP)


@dataclass(frozen=True, slots=True)
class SkuAllergen:
    sku_id: SkuId
    eu14_code: Eu14Allergen
    level: AllergenLevel
    source: AllergenSource
    observed_at: datetime
    gtin_at_observation: str | None = None
    claim_status: ClaimStatus = ClaimStatus.ACTIVE

    def __post_init__(self) -> None:
        if self.source is AllergenSource.LEXICON and self.level is AllergenLevel.FREE:
            raise ValueError("Invariant violation: lexicon source MUST NEVER certify level='free'")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class HouseholdSkuAllergen:
    sku_id: SkuId
    eu14_code: Eu14Allergen
    level: AllergenLevel
    observed_at: datetime
    gtin_at_observation: str | None = None
    claim_status: ClaimStatus = ClaimStatus.ACTIVE
    evidence_revision: str | None = None
    confirmed_via: Literal["local_cli", "confirmed_code"] = "local_cli"

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class TrustedSkuGrant:
    sku_id: SkuId
    eu14_code: Eu14Allergen
    basis: TrustBasis
    trust_scope: TrustScope
    gtin_at_grant: str | None
    granted_at: datetime
    revoked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class TrustRevocation:
    sku_id: SkuId
    eu14_code: Eu14Allergen
    reason: RevokeReason


@dataclass(frozen=True, slots=True)
class SkuSafetyProfile:
    sku_id: SkuId
    name: str
    concept_key: str
    dept: Dept
    gtin: str | None = None
    shared_claims: tuple[SkuAllergen, ...] = ()
    household_claims: tuple[HouseholdSkuAllergen, ...] = ()
    trust_grants: tuple[TrustedSkuGrant, ...] = ()
    similarity_warnings: frozenset[Eu14Allergen] = frozenset()


@dataclass(frozen=True, slots=True)
class AllergenRuleSpec:
    """Minimal rule projection evaluated by evaluate_hard_rules (avoids circular imports)."""

    rule_id: str
    pattern: str
    match_on: Literal["eu14", "name", "concept", "dept"]
    eu14_code: Eu14Allergen | None = None
    allow_may_contain: bool = False


@dataclass(frozen=True, slots=True)
class HardRuleEvaluation:
    verdict: AllergenVerdict
    reason: Reason | None = None
    revocations: tuple[TrustRevocation, ...] = ()
    ask_codes: tuple[Eu14Allergen, ...] = ()


@dataclass(frozen=True, slots=True)
class _LexiconGroup:
    code: Eu14Allergen | None
    key: str
    aliases: frozenset[str]
    substrings: tuple[str, ...] = ()
    patterns: tuple[re.Pattern[str], ...] = ()
    exemptions: tuple[re.Pattern[str], ...] = ()
    ignore_substrings: tuple[str, ...] = ()
    _exempt_re: re.Pattern[str] | None = field(init=False, repr=False, compare=False)
    _match_re: re.Pattern[str] | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        exempt_re = (
            re.compile("|".join(f"(?:{p.pattern})" for p in self.exemptions))
            if self.exemptions
            else None
        )
        parts = [
            *(re.escape(s) for s in self.substrings),
            *(f"(?:{p.pattern})" for p in self.patterns),
        ]
        match_re = re.compile("|".join(parts)) if parts else None
        object.__setattr__(self, "_exempt_re", exempt_re)
        object.__setattr__(self, "_match_re", match_re)

    def matches(self, folded: str) -> bool:
        if self._exempt_re is not None and self._exempt_re.search(folded) is not None:
            return False
        text = folded
        for ignored in self.ignore_substrings:
            if ignored in text:
                text = text.replace(ignored, " ")
        return self._match_re is not None and self._match_re.search(text) is not None


_EU14_LEXICON: Final[tuple[_LexiconGroup, ...]] = (
    _LexiconGroup(
        code=Eu14Allergen.TREE_NUTS,
        key="tree_nuts",
        aliases=frozenset(
            {"treenott", "treenotter", "trenott", "trenotter", "tree nut", "tree nuts"}
        ),
        substrings=(
            "hasselnott",
            "hazelnut",
            "valnott",
            "walnut",
            "cashew",
            "mandel",
            "mandler",
            "almond",
            "pistasj",
            "pistachio",
            "pekan",
            "pecan",
            "macadamia",
            "paranott",
            "brazil nut",
            "pinjekjern",
            "pine nut",
            "pesto",
            "marsipan",
            "marzipan",
            "nougat",
            "pralin",
            "gianduja",
        ),
        patterns=(re.compile(r"\bnotter?\b"),),
        exemptions=(
            re.compile(r"\bnottefri(?:e|tt)?\b"),
            re.compile(r"\buten notter?\b"),
            re.compile(r"\bnut[\s-]*free\b"),
        ),
        ignore_substrings=("muskatnott", "kokosnott", "peanott", "jordnott"),
    ),
    _LexiconGroup(
        code=Eu14Allergen.PEANUTS,
        key="peanuts",
        aliases=frozenset(
            {
                "peanott",
                "peanotter",
                "peanottallergi",
                "jordnott",
                "jordnotter",
                "peanut",
                "peanuts",
            }
        ),
        substrings=("peanott", "jordnott", "peanut", "satay"),
        exemptions=(
            re.compile(r"\bpeanottfri(?:e|tt)?\b"),
            re.compile(r"\buten peanotter?\b"),
            re.compile(r"\bpeanut[\s-]*free\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.MILK,
        key="milk",
        aliases=frozenset(
            {"melk", "mjolk", "melkeallergi", "melkeprotein", "kumelk", "meieri", "dairy", "milk"}
        ),
        substrings=(
            "melk",
            "mjolk",
            "milk",
            "dairy",
            "butter",
            "cheese",
            "flote",
            "romme",
            "yoghurt",
            "yogurt",
            "cheddar",
            "parmesan",
            "mozzarella",
            "camembert",
            "ricotta",
            "mascarpone",
            "brunost",
            "gulost",
            "hvitost",
            "kremost",
            "smoreost",
            "geitost",
            "blamuggost",
            "graddost",
            "halloumi",
            "gruyere",
            "pecorino",
            "gorgonzola",
            "burrata",
            "kvarg",
            "kesam",
            "skyr",
            "kefir",
            "creme fraiche",
            "myse",
            "whey",
            "kasein",
            "casein",
            "laktose",
            "lactose",
            "bechamel",
            "tzatziki",
            "iskrem",
            "floteis",
            "softis",
            "milkshake",
            "cottage cheese",
            "paneer",
            "ghee",
            "piskekrem",
            "sour cream",
            "heavy cream",
            "whipping cream",
        ),
        patterns=(
            re.compile(
                r"(?<!peanott)(?<!mandel)(?<!cashew)(?<!kakao)(?<!nott)(?<!sesam)(?<!shea)(?<!eple)smor"
            ),
            re.compile(r"\bost(?:en|er|ene)?\b"),
            re.compile(
                r"\b(?:feta|brie|ostekake|ostesaus|ostepop|ostegrill|ostebolle|krembolle)\b"
            ),
        ),
        exemptions=(
            re.compile(r"\bmelkefri(?:e|tt)?\b"),
            re.compile(r"\bmelkeprotein\s*fri(?:e|tt)?\b"),
            re.compile(r"\buten melk\b"),
            re.compile(r"\bdairy[\s-]*free\b"),
        ),
        ignore_substrings=(
            "havremelk",
            "soyamelk",
            "mandelmelk",
            "kokosmelk",
            "rismelk",
            "ertemelk",
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.EGGS,
        key="eggs",
        aliases=frozenset({"egg", "eggeallergi", "eggs"}),
        substrings=(
            "eggeplomme",
            "eggehvite",
            "eggenudler",
            "eggpasta",
            "majones",
            "aioli",
            "remulade",
            "bearnaise",
            "hollandaise",
            "marengs",
            "omelett",
            "eggerore",
        ),
        patterns=(re.compile(r"\b(?:egg(?:et|ene)?|frokostegg|vaktelegg)\b"),),
        exemptions=(
            re.compile(r"\begg(?:e)?fri(?:e|tt)?\b"),
            re.compile(r"\buten egg\b"),
            re.compile(r"\begg[\s-]*free\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.GLUTEN,
        key="gluten",
        aliases=frozenset(
            {"gluten", "coliaki", "glutenallergi", "glutenintoleranse", "hvete", "hveteallergi"}
        ),
        substrings=(
            "gluten",
            "hvete",
            "spelt",
            "durum",
            "semule",
            "couscous",
            "bulgur",
            "spaghetti",
            "spagetti",
            "makaroni",
            "lasagne",
            "nudler",
            "rundstykke",
            "baguette",
            "ciabatta",
            "focaccia",
            "knekkebrod",
            "polarbrod",
            "tortilla",
            "pita",
            "kavring",
            "griljermel",
            "brodrasp",
            "panering",
            "hvetemel",
            "rugmel",
            "byggmel",
            "sammalt",
            "bakemel",
            "soyasaus",
        ),
        patterns=(
            re.compile(
                r"\b(?:brod(?:et|ene)?|rug|bygg|pasta|pizza|kjeks|bolle|boller|"
                r"kake|vaffel|vafler|pannekake|lefse|lompe|naan|ol)\b"
            ),
        ),
        exemptions=(
            re.compile(r"\bglutenfri(?:e|tt)?\b"),
            re.compile(r"\bhvetefri(?:e|tt)?\b"),
            re.compile(r"\buten gluten\b"),
            re.compile(r"\buten hvete\b"),
            re.compile(r"\bgluten[\s-]*free\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.CRUSTACEANS,
        key="crustaceans",
        aliases=frozenset({"krepsdyr", "skalldyr", "crustaceans", "shrimp"}),
        substrings=(
            "krepsdyr",
            "crustacean",
            "shrimp",
            "prawn",
            "crab",
            "lobster",
            "scampi",
            "krabbe",
            "hummer",
            "kreps",
            "krill",
        ),
        patterns=(re.compile(r"\breke(?:r|ne|salat|ost|chips)?\b"),),
        exemptions=(
            re.compile(r"\bskalldyrfri(?:e|tt)?\b"),
            re.compile(r"\buten skalldyr\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.MOLLUSCS,
        key="molluscs",
        aliases=frozenset({"blotdyr", "molluscs", "skjell"}),
        substrings=(
            "blaskjell",
            "osters",
            "kamskjell",
            "blekksprut",
            "calamari",
            "mussel",
            "squid",
        ),
        exemptions=(re.compile(r"\buten skjell\b"),),
    ),
    _LexiconGroup(
        code=Eu14Allergen.FISH,
        key="fish",
        aliases=frozenset({"fisk", "fiskeallergi", "fish"}),
        substrings=(
            "fisk",
            "fish",
            "salmon",
            "trout",
            "cod",
            "tuna",
            "orret",
            "torsk",
            "makrell",
            "ansjos",
            "sardin",
            "kveite",
            "flyndre",
            "rodspette",
            "steinbit",
            "breiflabb",
            "skrei",
            "kaviar",
            "surimi",
            "lobnobs",
            "worcestershire",
        ),
        patterns=(
            re.compile(
                r"\b(?:laks(?:efilet|en|e)?|sei(?:filet|biff|kake)?|hyse|kolje|"
                r"sild(?:efilet|en)?|rogn)\b"
            ),
        ),
        exemptions=(
            re.compile(r"\bfisk(?:e)?fri(?:e|tt)?\b"),
            re.compile(r"\buten fisk\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.SOYBEANS,
        key="soybeans",
        aliases=frozenset({"soya", "soyaallergi", "soy", "soybeans"}),
        substrings=(
            "soya",
            "soy",
            "tofu",
            "edamame",
            "tempeh",
            "miso",
            "tamari",
            "teriyaki",
            "hoisin",
        ),
        exemptions=(
            re.compile(r"\bsoyafri(?:e|tt)?\b"),
            re.compile(r"\buten soya\b"),
            re.compile(r"\bsoy[\s-]*free\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.SESAME,
        key="sesame",
        aliases=frozenset({"sesam", "sesamfro", "sesamallergi", "sesame"}),
        substrings=("sesam", "sesame", "tahini", "hummus"),
        exemptions=(
            re.compile(r"\bsesamfri(?:e|tt)?\b"),
            re.compile(r"\buten sesam\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.CELERY,
        key="celery",
        aliases=frozenset({"selleri", "selleriallergi", "celery"}),
        substrings=("selleri", "celery"),
        exemptions=(
            re.compile(r"\bsellerifri(?:e|tt)?\b"),
            re.compile(r"\buten selleri\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.MUSTARD,
        key="mustard",
        aliases=frozenset({"sennep", "sennepsallergi", "mustard"}),
        substrings=("sennep", "mustard", "dijon"),
        exemptions=(
            re.compile(r"\bsennepsfri(?:e|tt)?\b"),
            re.compile(r"\buten sennep\b"),
        ),
    ),
    _LexiconGroup(
        code=Eu14Allergen.SULPHITES,
        key="sulphites",
        aliases=frozenset({"sulfitt", "sulfitter", "sulphites", "sulfites"}),
        substrings=("sulfitt", "sulphite", "sulfite"),
        exemptions=(re.compile(r"\bsulfittfri(?:e|tt)?\b"), re.compile(r"\buten sulfitt\b")),
    ),
    _LexiconGroup(
        code=Eu14Allergen.LUPIN,
        key="lupin",
        aliases=frozenset({"lupin", "lupiner"}),
        substrings=("lupin",),
        exemptions=(re.compile(r"\blupinfri(?:e|tt)?\b"), re.compile(r"\buten lupin\b")),
    ),
)

_LACTOSE_LEXICON: Final = _LexiconGroup(
    code=None,
    key="laktose",
    aliases=frozenset({"laktose", "laktoseintoleranse", "lactose"}),
    substrings=(
        "melk",
        "mjolk",
        "milk",
        "flote",
        "romme",
        "yoghurt",
        "yogurt",
        "brunost",
        "kremost",
        "smoreost",
        "ricotta",
        "mascarpone",
        "kvarg",
        "kesam",
        "skyr",
        "kefir",
        "creme fraiche",
        "myse",
        "whey",
        "laktose",
        "lactose",
        "bechamel",
        "tzatziki",
        "iskrem",
        "floteis",
        "softis",
        "milkshake",
        "cottage cheese",
        "piskekrem",
        "sour cream",
        "heavy cream",
        "whipping cream",
    ),
    exemptions=(
        re.compile(r"\blaktosefri(?:e|tt)?\b"),
        re.compile(r"\blaktoseredusert\b"),
        re.compile(r"\blactose[\s-]*free\b"),
        re.compile(r"\bmelkefri(?:e|tt)?\b"),
        re.compile(r"\buten laktose\b"),
    ),
    ignore_substrings=(
        "havremelk",
        "soyamelk",
        "mandelmelk",
        "kokosmelk",
        "rismelk",
        "ertemelk",
    ),
)

_NON_EU14_LEXICONS: Final[dict[str, _LexiconGroup]] = dict.fromkeys(
    _LACTOSE_LEXICON.aliases, _LACTOSE_LEXICON
)


def scan_lexicon_allergens(
    sku_id: SkuId,
    product_name: str,
    observed_at: datetime,
    *,
    codes: frozenset[Eu14Allergen] | None = None,
) -> tuple[SkuAllergen, ...]:
    """Deterministically detect EU-14 allergen hints in a product name.

    Never emits AllergenLevel.FREE. When `codes` is supplied, only those EU-14 groups are scanned.
    """
    if codes is not None and not codes:
        return ()
    folded = fold_text(product_name)
    return tuple(
        SkuAllergen(
            sku_id=sku_id,
            eu14_code=group.code,
            level=AllergenLevel.CONTAINS,
            source=AllergenSource.LEXICON,
            observed_at=observed_at,
        )
        for group in _EU14_LEXICON
        if group.code is not None
        and (codes is None or group.code in codes)
        and group.matches(folded)
    )


def text_hits_rule(text: str, rule: AllergenRuleSpec) -> bool | None:
    """Whether free text (an ingredient line) hits a hard rule; None when text cannot tell.

    Department rules cannot be judged from free text, so callers must fail closed on None.
    """
    folded = fold_text(text)
    if rule.match_on == "eu14":
        if rule.eu14_code is None:
            return None
        return any(g.code is rule.eu14_code and g.matches(folded) for g in _EU14_LEXICON)
    if rule.match_on == "dept":
        return None
    pattern = fold_text(rule.pattern).strip()
    if not pattern:
        return False
    lex = _NON_EU14_LEXICONS.get(pattern)
    if lex is not None:
        return lex.matches(folded)
    if len(pattern) <= 4:
        return re.search(rf"\b{re.escape(pattern)}\b", folded) is not None
    return pattern in folded


def _gtin_matches_for_claim(
    level: AllergenLevel,
    claim_gtin: str | None,
    sku_gtin: str | None,
) -> bool:
    if level is AllergenLevel.FREE:
        if claim_gtin is None:
            return False
        return sku_gtin is None or claim_gtin == sku_gtin
    if level is AllergenLevel.MAY_CONTAIN and sku_gtin is not None and claim_gtin != sku_gtin:
        return claim_gtin is None
    return True


_LEVEL_RANK: Final[dict[AllergenLevel, int]] = {
    AllergenLevel.FREE: 0,
    AllergenLevel.MAY_CONTAIN: 1,
    AllergenLevel.CONTAINS: 2,
}


def _validate_profile_sku_ids(sku: SkuSafetyProfile) -> None:
    for claim in sku.shared_claims:
        if claim.sku_id != sku.sku_id:
            raise ValueError(
                f"shared_claims row sku_id={claim.sku_id} "
                f"does not match profile sku_id={sku.sku_id}"
            )
    for hclaim in sku.household_claims:
        if hclaim.sku_id != sku.sku_id:
            raise ValueError(
                f"household_claims row sku_id={hclaim.sku_id} "
                f"does not match profile sku_id={sku.sku_id}"
            )
    for grant in sku.trust_grants:
        if grant.sku_id != sku.sku_id:
            raise ValueError(
                f"trust_grants row sku_id={grant.sku_id} does not match profile sku_id={sku.sku_id}"
            )


def _claim_sort_key(
    observed_at: datetime,
    claim_status: ClaimStatus,
    level: AllergenLevel,
) -> tuple[datetime, int, int]:
    status_rank = 1 if claim_status is ClaimStatus.WITHDRAWN else 0
    return (observed_at, status_rank, _LEVEL_RANK[level])


def _latest_claims_by_source(
    sku: SkuSafetyProfile,
    code: Eu14Allergen,
) -> tuple[
    list[tuple[AllergenSource, AllergenLevel, datetime, str | None]],
    list[SkuAllergen],
    bool,
    bool,
]:
    """Resolve latest revision per source first, then evaluate withdrawal/GTIN validity."""
    _validate_profile_sku_ids(sku)
    latest_raw: dict[
        AllergenSource,
        tuple[AllergenLevel, ClaimStatus, datetime, str | None],
    ] = {}
    lexicon_claims: list[SkuAllergen] = []

    for claim in sku.shared_claims:
        if claim.eu14_code is not code:
            continue
        if claim.source is AllergenSource.LEXICON:
            if claim.claim_status is ClaimStatus.ACTIVE:
                lexicon_claims.append(claim)
            continue
        prev = latest_raw.get(claim.source)
        if prev is None or _claim_sort_key(
            claim.observed_at, claim.claim_status, claim.level
        ) >= _claim_sort_key(prev[2], prev[1], prev[0]):
            latest_raw[claim.source] = (
                claim.level,
                claim.claim_status,
                claim.observed_at,
                claim.gtin_at_observation,
            )

    for hclaim in sku.household_claims:
        if hclaim.eu14_code is not code:
            continue
        prev = latest_raw.get(AllergenSource.HUMAN)
        if prev is None or _claim_sort_key(
            hclaim.observed_at, hclaim.claim_status, hclaim.level
        ) >= _claim_sort_key(prev[2], prev[1], prev[0]):
            latest_raw[AllergenSource.HUMAN] = (
                hclaim.level,
                hclaim.claim_status,
                hclaim.observed_at,
                hclaim.gtin_at_observation,
            )

    withdrawn_or_mismatch = False
    unusable_kassal_free = False
    structured: list[tuple[AllergenSource, AllergenLevel, datetime, str | None]] = []
    for src, (lvl, status, obs, gtin) in latest_raw.items():
        if status is ClaimStatus.WITHDRAWN:
            withdrawn_or_mismatch = True
            continue
        if not _gtin_matches_for_claim(lvl, gtin, sku.gtin):
            if sku.gtin is not None and gtin is not None and gtin != sku.gtin:
                withdrawn_or_mismatch = True
            if src is AllergenSource.KASSAL and lvl is AllergenLevel.FREE:
                unusable_kassal_free = True
            continue
        structured.append((src, lvl, obs, gtin))

    return structured, lexicon_claims, withdrawn_or_mismatch, unusable_kassal_free


def resolve_effective_allergen_status(
    sku: SkuSafetyProfile,
    code: Eu14Allergen,
) -> tuple[EffectiveAllergenStatus, bool]:
    """Resolve effective allergen status and whether latest claim was withdrawn/GTIN-mismatched."""
    status, withdrawn_seen, _ = _resolve_status(sku, code)
    return status, withdrawn_seen


def _resolve_status(
    sku: SkuSafetyProfile,
    code: Eu14Allergen,
) -> tuple[EffectiveAllergenStatus, bool, bool]:
    """Return (status, withdrawn_seen, unconfirmed_third_party_free).

    The third flag is True when the status is UNKNOWN only because the sole FREE claim came
    from a third-party enricher (Kassal). Kassal's terms forbid relying on its allergen data
    for allergy decisions, so such a claim never certifies FREE on its own.
    """
    structured, lexicon_claims, withdrawn_seen, unusable_kassal_free = _latest_claims_by_source(
        sku, code
    )
    levels = {lvl for _, lvl, _, _ in structured}
    lex_contains = any(c.level is AllergenLevel.CONTAINS for c in lexicon_claims)
    lex_may = any(c.level is AllergenLevel.MAY_CONTAIN for c in lexicon_claims)

    # 1. Any active structured row reporting CONTAINS always wins (reformulation signal).
    if AllergenLevel.CONTAINS in levels:
        return EffectiveAllergenStatus.CONTAINS, withdrawn_seen, False

    # Check if a strictly newer human FREE check supersedes older provider/kassal MAY_CONTAIN
    # for the exact same non-null GTIN.
    human_entry = next(
        ((lvl, obs, gtin) for src, lvl, obs, gtin in structured if src is AllergenSource.HUMAN),
        None,
    )
    ext_entries = [
        (src, lvl, obs, gtin)
        for src, lvl, obs, gtin in structured
        if src is not AllergenSource.HUMAN
    ]
    newer_human_free = False
    if human_entry is not None and human_entry[0] is AllergenLevel.FREE:
        _, h_obs, h_gtin = human_entry
        if h_gtin is not None and (sku.gtin is None or h_gtin == sku.gtin):
            newer_human_free = all(
                h_obs > obs and ext_gtin is not None and ext_gtin == h_gtin
                for _, _, obs, ext_gtin in ext_entries
            )

    # 2. Conflicts fail safe to CONFLICT (ASK).
    if lex_contains and AllergenLevel.FREE in levels:
        return EffectiveAllergenStatus.CONFLICT, withdrawn_seen, False
    if (
        AllergenLevel.MAY_CONTAIN in levels
        and AllergenLevel.FREE in levels
        and not newer_human_free
    ):
        return EffectiveAllergenStatus.CONFLICT, withdrawn_seen, False
    if withdrawn_seen and not structured and not lex_contains:
        return EffectiveAllergenStatus.CONFLICT, True, False

    # 3. Active structured MAY_CONTAIN (unless superseded by strictly newer human FREE).
    if AllergenLevel.MAY_CONTAIN in levels:
        if newer_human_free:
            return EffectiveAllergenStatus.FREE, withdrawn_seen, False
        return EffectiveAllergenStatus.MAY_CONTAIN, withdrawn_seen, False

    # 4. Lexicon CONTAINS.
    if lex_contains:
        return EffectiveAllergenStatus.CONTAINS, withdrawn_seen, False

    # 5. Active structured FREE from a first-party source (provider or household human).
    #    A FREE claim sourced only from Kassal stays UNKNOWN until a human confirms it.
    free_sources = {src for src, lvl, _, _ in structured if lvl is AllergenLevel.FREE}
    if free_sources - {AllergenSource.KASSAL}:
        return EffectiveAllergenStatus.FREE, withdrawn_seen, False

    # 6. Lexicon MAY_CONTAIN.
    if lex_may:
        return EffectiveAllergenStatus.MAY_CONTAIN, withdrawn_seen, False

    return (
        EffectiveAllergenStatus.UNKNOWN,
        withdrawn_seen,
        bool(free_sources) or unusable_kassal_free,
    )


def _active_grant(
    sku: SkuSafetyProfile,
    code: Eu14Allergen,
) -> tuple[TrustedSkuGrant | None, TrustRevocation | None]:
    active = [g for g in sku.trust_grants if g.eu14_code is code and g.revoked_at is None]
    if not active:
        return None, None
    grant = max(active, key=lambda g: g.granted_at)
    if grant.gtin_at_grant != sku.gtin:
        return None, TrustRevocation(sku.sku_id, code, "gtin_changed")
    return grant, None


def _matches_non_eu14_rule(rule: AllergenRuleSpec, sku: SkuSafetyProfile) -> bool:
    folded_pattern = fold_text(rule.pattern).strip()
    if not folded_pattern:
        return False
    if rule.match_on == "dept":
        return sku.dept.value == folded_pattern
    if rule.match_on == "concept":
        return folded_pattern in fold_text(sku.concept_key)
    # match_on == "name"
    folded_name = fold_text(sku.name)
    lex = _NON_EU14_LEXICONS.get(folded_pattern)
    if lex is not None:
        return lex.matches(folded_name)
    if len(folded_pattern) <= 4:
        return re.search(rf"\b{re.escape(folded_pattern)}\b", folded_name) is not None
    return folded_pattern in folded_name


def _pick_more_severe(
    current: tuple[AllergenVerdict, Reason | None],
    candidate: tuple[AllergenVerdict, Reason | None],
) -> tuple[AllergenVerdict, Reason | None]:
    if _VERDICT_RANK[candidate[0]] > _VERDICT_RANK[current[0]]:
        return candidate
    return current


def evaluate_hard_rules(
    sku: SkuSafetyProfile,
    rules: Sequence[AllergenRuleSpec],
) -> HardRuleEvaluation:
    """Evaluate all active hard exclude rules against a SKU using Spec 02 §1.8."""
    _validate_profile_sku_ids(sku)
    best: tuple[AllergenVerdict, Reason | None] = (AllergenVerdict.ALLOW, None)
    revocations: list[TrustRevocation] = []
    ask_codes: list[Eu14Allergen] = []

    for rule in rules:
        if rule.match_on == "eu14":
            if rule.eu14_code is None:
                raise ValueError(f"EU-14 rule {rule.rule_id!r} missing eu14_code")
            code = rule.eu14_code
            status, withdrawn_seen, third_party_free = _resolve_status(sku, code)
            grant, gtin_revocation = _active_grant(sku, code)
            if gtin_revocation is not None:
                revocations.append(gtin_revocation)
            if withdrawn_seen and grant is not None:
                revocations.append(TrustRevocation(sku.sku_id, code, "claim_withdrawn"))
                grant = None

            # Weak similarity may only tighten risk (UNKNOWN -> ASK), never clear allergens.
            if status is EffectiveAllergenStatus.UNKNOWN and code in sku.similarity_warnings:
                status = EffectiveAllergenStatus.CONFLICT

            if status is EffectiveAllergenStatus.CONTAINS:
                if grant is not None:
                    revocations.append(TrustRevocation(sku.sku_id, code, "allergen_update"))
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.BLOCK,
                            Reason("allergen.trust_revoked", {"allergen": code.value}),
                        ),
                    )
                else:
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.BLOCK,
                            Reason("allergen.blocked_contains", {"allergen": code.value}),
                        ),
                    )
            elif status is EffectiveAllergenStatus.MAY_CONTAIN:
                # Revoke any UNKNOWN_ONLY grant regardless of rule.allow_may_contain.
                if grant is not None and grant.trust_scope is TrustScope.UNKNOWN_ONLY:
                    revocations.append(TrustRevocation(sku.sku_id, code, "allergen_update"))
                if rule.allow_may_contain:
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.ALLOW,
                            Reason("allergen.may_contain_allowed", {"allergen": code.value}),
                        ),
                    )
                elif grant is None:
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.BLOCK,
                            Reason("allergen.blocked_may_contain", {"allergen": code.value}),
                        ),
                    )
                elif grant.basis is TrustBasis.GRANDFATHERED_HISTORY:
                    ask_codes.append(code)
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.ASK,
                            Reason("allergen.may_contain_changed", {"allergen": code.value}),
                        ),
                    )
                elif grant.trust_scope is TrustScope.INCLUDES_MAY_CONTAIN:
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.ALLOW,
                            Reason("allergen.human_trusted", {"allergen": code.value}),
                        ),
                    )
                else:
                    ask_codes.append(code)
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.ASK,
                            Reason("allergen.may_contain_changed", {"allergen": code.value}),
                        ),
                    )
            elif status is EffectiveAllergenStatus.FREE:
                continue
            elif status is EffectiveAllergenStatus.UNKNOWN:
                if third_party_free and (
                    grant is None or grant.basis is TrustBasis.GRANDFATHERED_HISTORY
                ):
                    # Third-party FREE needs a human check of the package label; neither the
                    # claim itself nor grandfathered purchase history may turn it into ALLOW.
                    ask_codes.append(code)
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.ASK,
                            Reason(
                                "allergen.third_party_free_unconfirmed", {"allergen": code.value}
                            ),
                        ),
                    )
                elif grant is None:
                    ask_codes.append(code)
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.ASK,
                            Reason("allergen.novel_unknown_ask", {"allergen": code.value}),
                        ),
                    )
                elif grant.basis is TrustBasis.GRANDFATHERED_HISTORY:
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.ALLOW,
                            Reason("allergen.grandfathered_unknown", {"allergen": code.value}),
                        ),
                    )
                else:
                    best = _pick_more_severe(
                        best,
                        (
                            AllergenVerdict.ALLOW,
                            Reason("allergen.human_trusted", {"allergen": code.value}),
                        ),
                    )
            else:
                # CONFLICT
                if grant is not None and grant.basis is TrustBasis.GRANDFATHERED_HISTORY:
                    revocations.append(TrustRevocation(sku.sku_id, code, "claim_withdrawn"))
                ask_codes.append(code)
                best = _pick_more_severe(
                    best,
                    (
                        AllergenVerdict.ASK,
                        Reason("allergen.source_conflict_ask", {"allergen": code.value}),
                    ),
                )
        elif _matches_non_eu14_rule(rule, sku):
            best = _pick_more_severe(
                best,
                (
                    AllergenVerdict.BLOCK,
                    Reason("allergen.hard_rule_blocked", {"rule": rule.pattern}),
                ),
            )

    return HardRuleEvaluation(
        verdict=best[0],
        reason=best[1],
        revocations=tuple(dict.fromkeys(revocations)),
        ask_codes=tuple(dict.fromkeys(ask_codes)),
    )
