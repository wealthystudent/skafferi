# SPDX-License-Identifier: Apache-2.0

"""F18 edit_dinner ingredient identity verification (Spec 03 §5.5)."""

import re
from collections.abc import Mapping

from skafferi.identity.allergens import fold_text
from skafferi.identity.ids import SkuId
from skafferi.identity.reason import Reason
from skafferi.meals.models import (
    AmbiguousIngredientError,
    EditIngredientMatch,
    MealSkuInfo,
    RecipeRecord,
)

DECISIVE_SCORE: float = 1.5
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(fold_text(text)) if len(t) >= 3}


def resolve_edit_ingredient(
    recipe: RecipeRecord,
    skus: Mapping[SkuId, MealSkuInfo],
    *,
    sku_id: SkuId | None = None,
    query_text: str | None = None,
) -> EditIngredientMatch:
    """Resolve an ingredient reference with strict sku_id precedence (F18)."""
    if sku_id is not None:
        sku = skus.get(sku_id)
        if sku is None:
            raise LookupError(f"Unknown sku_id: {sku_id}")
        warning: Reason | None = None
        if query_text is not None and query_text.strip():
            q_tokens = _tokens(query_text)
            own_brand_tokens = _tokens(sku.brand) if sku.brand else set()
            sku_tokens = _tokens(sku.name) | own_brand_tokens
            # Check conflicting brand independently even if generic words overlap.
            brand_conflict = False
            if q_tokens:
                for cand in skus.values():
                    if cand.sku_id == sku_id or not cand.brand:
                        continue
                    other_brand_tokens = _tokens(cand.brand) - own_brand_tokens
                    if q_tokens & other_brand_tokens:
                        brand_conflict = True
                        break
            if brand_conflict:
                warning = Reason(
                    "meals.ingredient_name_mismatch",
                    {"resolved": sku.name, "spoken": query_text.strip()},
                )
            elif q_tokens and not (q_tokens & sku_tokens):
                # Check if query_text unambiguously matches a *different* known SKU.
                other_hits = [
                    cand.sku_id
                    for cand in skus.values()
                    if cand.sku_id != sku_id
                    and (
                        q_tokens <= _tokens(cand.name)
                        or (cand.brand is not None and q_tokens & _tokens(cand.brand))
                    )
                ]
                if len(other_hits) == 1:
                    warning = Reason(
                        "meals.ingredient_name_mismatch",
                        {"resolved": sku.name, "spoken": query_text.strip()},
                    )
        return EditIngredientMatch(
            sku_id=sku.sku_id,
            canonical_name=sku.name,
            quantity=sku.quantity,
            warning=warning,
        )

    if query_text is None or not query_text.strip():
        raise AmbiguousIngredientError("", ())

    q_folded = fold_text(query_text).strip()
    q_tokens = _tokens(query_text)
    scored: list[tuple[float, SkuId, MealSkuInfo]] = []

    for ing in recipe.ingredients:
        sku = skus.get(ing.sku_id)
        if sku is None:
            continue
        name_folded = fold_text(sku.name)
        ing_tokens = _tokens(sku.name) | _tokens(ing.name)
        score = 0.0
        if q_folded == name_folded or q_folded == fold_text(ing.name):
            score = 3.0
        elif q_folded in name_folded or q_folded in fold_text(ing.name):
            score = 2.0
        elif q_tokens:
            overlap = len(q_tokens & ing_tokens)
            if overlap > 0:
                score = overlap + (overlap / max(1, len(q_tokens)))
        if score > 0.0:
            scored.append((score, sku.sku_id, sku))

    if not scored:
        raise AmbiguousIngredientError(query_text, ())

    scored.sort(key=lambda item: (-item[0], item[1]))
    top_score, top_id, top_sku = scored[0]
    if top_score < DECISIVE_SCORE:
        raise AmbiguousIngredientError(query_text, tuple(item[1] for item in scored))
    if len(scored) > 1:
        exact_hits = [item for item in scored if abs(item[0] - 3.0) < 1e-6]
        if len(exact_hits) != 1:
            raise AmbiguousIngredientError(query_text, tuple(item[1] for item in scored))
        top_score, top_id, top_sku = exact_hits[0]
    return EditIngredientMatch(
        sku_id=top_id,
        canonical_name=top_sku.name,
        quantity=top_sku.quantity,
        warning=None,
    )
