# SPDX-License-Identifier: Apache-2.0

"""Pure, deterministic Oda JSON payload parsers (products, cart, orders, recipes, slots)."""

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Final, Literal
from zoneinfo import ZoneInfo

from skafferi.identity.gtin import Gtin
from skafferi.identity.money import Money
from skafferi.identity.purchases import (
    PurchaseStatus,
    RawPurchaseLine,
    aggregate_net_lines,
)
from skafferi.identity.quantity import Dimension, Quantity, parse_quantity
from skafferi.providers.models import (
    AmendableItem,
    ProviderCart,
    ProviderCartGroup,
    ProviderCartLine,
    ProviderDeliveryAddress,
    ProviderDinnerPage,
    ProviderProduct,
    ProviderPurchaseDetail,
    ProviderPurchaseLine,
    ProviderPurchaseRecipe,
    ProviderPurchaseRemoval,
    ProviderPurchaseSummary,
    ProviderRecipe,
    ProviderRecipeIngredient,
    ProviderRecipeSummary,
    ProviderSlot,
    ProviderSlotPicker,
)
from skafferi_oda.categories import select_primary_category

FUTURE_TOLERANCE_DAYS: Final[int] = 14
SETTLED_AFTER_DAYS: Final[int] = 3
MAX_DESCRIPTION_CHARS: Final[int] = 8_000

_NO_MONTHS: Final[dict[str, int]] = {
    "januar": 1,
    "februar": 2,
    "mars": 3,
    "april": 4,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "august": 8,
    "september": 9,
    "oktober": 10,
    "november": 11,
    "desember": 12,
}

_WEEKDAYS_NB: Final[tuple[str, ...]] = (
    "mandag",
    "tirsdag",
    "onsdag",
    "torsdag",
    "fredag",
    "lørdag",
    "søndag",
)

_RE_DELIVERY_DATE: Final = re.compile(r"([a-zæøå]{3,})\s+(\d{1,2})\.\s+([a-zæøå]+)", re.IGNORECASE)
_RE_YEAR: Final = re.compile(r"\b(\d{4})\b")
_RE_CUTOFF_CLOCK: Final = re.compile(r"kl\.?\s*(\d{1,2})[:.](\d{2})", re.IGNORECASE)
_RE_PRICE_NUMBER: Final = re.compile(r"(\d+(?:[.,]\d+)?)")
_RE_ISO_DURATION: Final = re.compile(
    r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", re.IGNORECASE
)
_RE_ORGANIC_NAME: Final = re.compile(r"(?:\bøkologisk(?:e)?\b|\bøko\b|\borganic\b)", re.IGNORECASE)


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, Mapping):
        return {str(k): v for k, v in value.items()}
    return {}


def _as_list(value: object) -> list[object]:
    if isinstance(value, list):
        return value
    return []


def _to_decimal(raw: object) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().replace(",", ".")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _to_milli(raw: object) -> int:
    dec = _to_decimal(raw)
    if dec is None:
        return 0
    return int((dec * Decimal(1000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _to_money(raw: object, currency: str) -> Money | None:
    dec = _to_decimal(raw)
    if dec is None:
        return None
    return Money.from_decimal(dec, currency)


def parse_norwegian_price(raw: object, currency: str) -> Money:
    """Parse Oda Norwegian slot/fee strings ('kr 9', 'kr 49,50', 'Gratis') into exact Money."""
    if raw is None or isinstance(raw, bool):
        return Money.zero(currency)
    if isinstance(raw, (int, float, Decimal)):
        dec = _to_decimal(raw)
        return Money.from_decimal(dec, currency) if dec is not None else Money.zero(currency)
    text = str(raw).strip()
    if not text or "gratis" in text.casefold():
        return Money.zero(currency)
    match = _RE_PRICE_NUMBER.search(text.replace("\u00a0", "").replace(" ", ""))
    if match is None:
        return Money.zero(currency)
    return Money.from_str(match.group(1), currency)


def parse_iso_utc(raw: object) -> datetime | None:
    """Parse an ISO-8601 timestamp string into an aware UTC datetime."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(UTC)


def parse_valid_gtin(payload: Mapping[str, object]) -> Gtin | None:
    """Extract and GS1-validate a GTIN from an Oda product payload (None if absent/invalid)."""
    candidates: list[str] = []
    for key in ("gtin", "ean", "barcode"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    barcodes = payload.get("barcodes")
    if isinstance(barcodes, Sequence) and not isinstance(barcodes, (str, bytes)):
        for entry in barcodes:
            if isinstance(entry, str) and entry.strip():
                candidates.append(entry.strip())
            elif isinstance(entry, Mapping):
                for key in ("gtin", "ean", "code", "value"):
                    bval = entry.get(key)
                    if isinstance(bval, str) and bval.strip():
                        candidates.append(bval.strip())
    for raw in candidates:
        try:
            return Gtin(raw)
        except ValueError:
            continue
    return None


def _extract_image_url(payload: Mapping[str, object]) -> str | None:
    for key in ("feature_image_url", "image_url", "front_image_url"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    images = payload.get("images")
    if isinstance(images, Sequence) and not isinstance(images, (str, bytes)):
        for img in images:
            if not isinstance(img, Mapping):
                continue
            for size_key in ("large", "medium", "thumbnail"):
                sub = img.get(size_key)
                if isinstance(sub, Mapping):
                    url = sub.get("url")
                    if isinstance(url, str) and url.strip():
                        return url.strip()
            direct = img.get("url")
            if isinstance(direct, str) and direct.strip():
                return direct.strip()
    return None


def _extract_brand(payload: Mapping[str, object]) -> str | None:
    raw_brand = payload.get("brand")
    if isinstance(raw_brand, str) and raw_brand.strip():
        return raw_brand.strip()
    if isinstance(raw_brand, Mapping):
        name = raw_brand.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def parse_product(
    payload: Mapping[str, object],
    *,
    currency: str,
    pack_units: Mapping[str, tuple[Dimension, int]],
    observed_at: datetime,
) -> ProviderProduct | None:
    """Parse an Oda product detail or search hit into a ProviderProduct."""
    raw_id = payload.get("id")
    if raw_id is None or isinstance(raw_id, bool):
        return None
    ref = str(raw_id).strip()
    if not ref:
        return None

    name = str(payload.get("full_name") or payload.get("name") or ref).strip()
    generic_name_raw = payload.get("name")
    generic_name = str(generic_name_raw).strip() if generic_name_raw else None

    classifiers_list: list[str] = []
    for entry in _as_list(payload.get("client_classifiers")):
        ed = _as_dict(entry)
        cname = str(ed.get("name") or "").strip()
        if cname:
            classifiers_list.append(cname.casefold())
    classifiers = frozenset(classifiers_list)

    categories_raw = _as_list(payload.get("categories"))
    selected_cat = select_primary_category(categories_raw)

    is_organic = (
        any("økologisk" in c for c in classifiers)
        or _RE_ORGANIC_NAME.search(name) is not None
        or any("økologisk" in seg.casefold() for seg in selected_cat.category_path)
    )

    name_extra = str(payload.get("name_extra") or "").strip()
    qty: Quantity | None = None
    if name_extra:
        qty = parse_quantity(name_extra, extra_units=pack_units)
    if qty is None:
        qty = parse_quantity(name, extra_units=pack_units)

    unit_price = _to_money(payload.get("gross_price"), currency)
    is_discounted = bool(payload.get("discount"))

    availability_raw = payload.get("availability")
    available: bool | None
    if isinstance(availability_raw, Mapping):
        available = bool(availability_raw.get("is_available"))
    else:
        available = None

    alt_refs: list[str] = []
    for alt in _as_list(payload.get("alternative_products")):
        ad = _as_dict(alt)
        aid = ad.get("id")
        if aid is not None and not isinstance(aid, bool):
            aref = str(aid).strip()
            if aref and aref not in alt_refs:
                alt_refs.append(aref)

    return ProviderProduct(
        ref=ref,
        name=name,
        brand=_extract_brand(payload),
        gtin=parse_valid_gtin(payload),
        category_path=selected_cat.category_path,
        classifiers=classifiers,
        is_organic=is_organic,
        quantity=qty,
        unit_price=unit_price,
        is_discounted=is_discounted,
        available=available,
        generic_name=generic_name,
        image_url=_extract_image_url(payload),
        alternative_refs=tuple(alt_refs),
        allergens=(),
        observed_at=observed_at,
        primary_category_key=selected_cat.leaf_key,
        primary_category_label=selected_cat.leaf_label,
    )


def _group_recipe_ref(group: Mapping[str, object] | None) -> str | None:
    if not group:
        return None
    rid = group.get("recipe_id")
    if rid and not isinstance(rid, bool):
        return str(rid).strip()
    if (
        group.get("group_type") == "recipes"
        and group.get("id")
        and not isinstance(group.get("id"), bool)
    ):
        return str(group["id"]).strip()
    return None


def _group_list_ref(group: Mapping[str, object] | None) -> str | None:
    if not group or _group_recipe_ref(group) is not None:
        return None
    if (
        group.get("group_type") == "categories"
        and group.get("id")
        and not isinstance(group.get("id"), bool)
    ):
        return str(group["id"]).strip()
    return None


def parse_cart(
    payload: Mapping[str, object],
    *,
    currency: str,
    fetched_at: datetime,
) -> ProviderCart:
    """Parse GET /api/v1/cart/?group_by=recipes into flattened lines and genuine dinner groups."""
    totals_milli: dict[str, int] = {}
    name_by_ref: dict[str, str] = {}
    price_by_ref: dict[str, Money | None] = {}

    def _record_flat(ref: str, name: str, qty_milli: int, price: Money | None) -> None:
        if qty_milli <= 0:
            return
        totals_milli[ref] = totals_milli.get(ref, 0) + qty_milli
        name_by_ref.setdefault(ref, name)
        if ref not in price_by_ref:
            price_by_ref[ref] = price
        elif price is None or price_by_ref[ref] is None:
            # Fail closed: if any occurrence lacks a price, do not leak another line's price.
            price_by_ref[ref] = None
        else:
            price_by_ref[ref] = price

    for raw_item in _as_list(payload.get("items")):
        item = _as_dict(raw_item)
        prod = _as_dict(item.get("product"))
        raw_id = prod.get("id")
        if not raw_id or isinstance(raw_id, bool):
            continue
        ref = str(raw_id).strip()
        qty_milli = _to_milli(item.get("quantity"))
        name = str(prod.get("full_name") or prod.get("name") or ref).strip()
        price = _to_money(prod.get("gross_price"), currency)
        _record_flat(ref, name, qty_milli, price)

    groups_out: list[ProviderCartGroup] = []
    for raw_group in _as_list(payload.get("groups")):
        group = _as_dict(raw_group)
        recipe_ref = _group_recipe_ref(group)
        list_ref = _group_list_ref(group)

        grp_lines_acc: dict[str, tuple[str, int, Money | None]] = {}
        for raw_item in _as_list(group.get("items")):
            item = _as_dict(raw_item)
            prod = _as_dict(item.get("product"))
            raw_id = prod.get("id")
            if not raw_id or isinstance(raw_id, bool):
                continue
            ref = str(raw_id).strip()
            qty_milli = _to_milli(item.get("quantity"))
            if qty_milli <= 0:
                continue
            name = str(prod.get("full_name") or prod.get("name") or ref).strip()
            price = _to_money(prod.get("gross_price"), currency)
            _record_flat(ref, name, qty_milli, price)

            if recipe_ref is not None or list_ref is not None:
                prev = grp_lines_acc.get(ref)
                if prev is None:
                    grp_lines_acc[ref] = (name, qty_milli, price)
                else:
                    grp_lines_acc[ref] = (prev[0], prev[1] + qty_milli, price or prev[2])

        if (recipe_ref is not None or list_ref is not None) and grp_lines_acc:
            group_kind: Literal["recipe", "dinner_list"] = (
                "recipe" if recipe_ref is not None else "dinner_list"
            )
            group_ref = recipe_ref if recipe_ref is not None else str(list_ref)
            title = str(group.get("title") or group.get("name") or group_ref).strip()
            portions = _to_decimal(group.get("portions") or group.get("num_portions"))
            grp_lines = tuple(
                ProviderCartLine(
                    ref=ref,
                    name=grp_lines_acc[ref][0],
                    quantity_milli=grp_lines_acc[ref][1],
                    unit_price=grp_lines_acc[ref][2],
                    from_recipe_ref=recipe_ref,
                    from_list_ref=list_ref,
                )
                for ref in sorted(grp_lines_acc)
            )
            groups_out.append(
                ProviderCartGroup(
                    group_kind=group_kind,
                    group_ref=group_ref,
                    title=title,
                    portions=portions,
                    lines=grp_lines,
                )
            )

    flat_lines = tuple(
        ProviderCartLine(
            ref=ref,
            name=name_by_ref[ref],
            quantity_milli=totals_milli[ref],
            unit_price=price_by_ref.get(ref),
        )
        for ref in sorted(totals_milli)
    )

    delivery_fee: Money | None = None
    for fee_key in ("delivery_fee", "delivery_price"):
        if payload.get(fee_key) is not None:
            delivery_fee = parse_norwegian_price(payload.get(fee_key), currency)
            break
    if delivery_fee is None:
        for extra in _as_list(payload.get("extra_lines")):
            ed = _as_dict(extra)
            desc = str(ed.get("description") or "").casefold()
            if "levering" in desc or "frakt" in desc:
                delivery_fee = _to_money(ed.get("gross_amount"), currency)
                break

    cart_currency = str(payload.get("currency") or currency).upper()
    return ProviderCart(
        lines=flat_lines,
        groups=tuple(groups_out),
        delivery_fee=delivery_fee,
        currency=cart_currency,
        fetched_at=fetched_at,
    )


def parse_recipe_minutes(raw_duration: object) -> int | None:
    """Parse Oda's cooking_duration_iso8601 (e.g. 'P0DT00H25M00S') into minutes."""
    if not raw_duration:
        return None
    match = _RE_ISO_DURATION.search(str(raw_duration))
    if match is None or not any(match.groups()):
        return None
    days = int(match.group(1)) if match.group(1) else 0
    hours = int(match.group(2)) if match.group(2) else 0
    minutes = int(match.group(3)) if match.group(3) else 0
    total = days * 1440 + hours * 60 + minutes
    return total if total > 0 else None


def normalize_oda_url(raw_url: object, base_url: str) -> str | None:
    if not raw_url:
        return None
    text = str(raw_url).strip()
    if not text:
        return None
    if text.startswith(("http://", "https://")):
        return text
    if not text.startswith("/"):
        text = "/" + text
    return f"{base_url.rstrip('/')}{text}"


def parse_recipe_summary(
    item: Mapping[str, object],
    *,
    base_url: str,
) -> ProviderRecipeSummary | None:
    """Parse an Oda /search/mixed/?type=recipe hit into a ProviderRecipeSummary."""
    attrs = _as_dict(item.get("attributes")) if "attributes" in item else dict(item)
    raw_id = item.get("id") or attrs.get("id")
    if raw_id is None or isinstance(raw_id, bool):
        return None
    ref = str(raw_id).strip()
    if not ref:
        return None
    title = str(attrs.get("title") or attrs.get("name") or ref).strip()
    provider_raw = attrs.get("provider_name")
    if not provider_raw and isinstance(attrs.get("provider"), Mapping):
        provider_raw = _as_dict(attrs.get("provider")).get("name")
    return ProviderRecipeSummary(
        ref=ref,
        title=title,
        url=normalize_oda_url(attrs.get("front_url") or attrs.get("absolute_url"), base_url),
        provider_name=str(provider_raw).strip() if provider_raw else None,
        prep_minutes=parse_recipe_minutes(attrs.get("cooking_duration_iso8601")),
        image_url=_extract_image_url(attrs),
    )


def parse_recipe_detail(
    payload: Mapping[str, object],
    *,
    ref: str,
    base_url: str,
) -> ProviderRecipe:
    """Parse GET /api/v1/recipes/{ref}/ into a ProviderRecipe (Spec 00 §2.3, 04 §3.1)."""
    title = str(payload.get("title") or payload.get("name") or ref).strip()
    provider_raw = payload.get("provider_name")
    if not provider_raw and isinstance(payload.get("provider"), Mapping):
        provider_raw = _as_dict(payload.get("provider")).get("name")

    display_by_item_id: dict[str, tuple[str | None, str | None]] = {}
    for entry in _as_list(payload.get("ingredients_display_list")):
        ed = _as_dict(entry)
        item_id = ed.get("id")
        if item_id is None:
            continue
        qty_str = str(ed.get("display_quantity") or "").strip()
        unit_str = str(ed.get("display_unit") or "").strip()
        amount = " ".join(part for part in (qty_str, unit_str) if part) or None
        group_label = str(ed.get("group") or "").strip() or None
        display_by_item_id[str(item_id)] = (amount, group_label)

    ingredients: list[ProviderRecipeIngredient] = []
    for raw_ing in _as_list(payload.get("ingredients")):
        ing = _as_dict(raw_ing)
        prod = _as_dict(ing.get("product"))
        pid = prod.get("id")
        if not pid or isinstance(pid, bool):
            continue
        is_basic = bool(ing.get("is_basic"))
        portion_milli = _to_milli(ing.get("portion_quantity"))
        # Spec 00 §2.3: non-basic portion_quantity == 0 occurs when Oda cannot convert units;
        # fall back to 1000 milli-units (1.0 pack). Always preserve is_basic ingredients even at
        # portion_quantity == 0 so meal allergen safety sees every ingredient!
        if portion_milli <= 0 and not is_basic:
            portion_milli = 1_000
        item_id_raw = ing.get("id")
        disp_amount, group_label = (
            display_by_item_id.get(str(item_id_raw), (None, None))
            if item_id_raw is not None
            else (None, None)
        )
        ing_name = str(prod.get("full_name") or prod.get("name") or pid).strip()
        ingredients.append(
            ProviderRecipeIngredient(
                ref=str(pid).strip(),
                name=ing_name,
                portion_quantity_milli=portion_milli,
                is_basic=is_basic,
                display_amount=disp_amount,
                group_label=group_label,
            )
        )

    instructions = _as_dict(payload.get("instructions"))
    raw_steps = [
        _as_dict(s) for s in _as_list(instructions.get("instructions")) if isinstance(s, Mapping)
    ]
    raw_steps.sort(key=lambda s: int(_to_decimal(s.get("ordering")) or 0))
    steps = tuple(
        str(s.get("text")).strip()
        for s in raw_steps
        if s.get("text") and str(s.get("text")).strip()
    )
    tips = tuple(
        str(t).strip()
        for t in _as_list(instructions.get("tips"))
        if t is not None and str(t).strip()
    )

    default_portions = _to_decimal(payload.get("default_num_portions"))
    if default_portions is not None and default_portions <= 0:
        default_portions = None

    return ProviderRecipe(
        ref=ref,
        title=title,
        url=normalize_oda_url(payload.get("front_url") or payload.get("absolute_url"), base_url),
        provider_name=str(provider_raw).strip() if provider_raw else None,
        prep_minutes=parse_recipe_minutes(payload.get("cooking_duration_iso8601")),
        default_portions=default_portions,
        difficulty=str(payload.get("difficulty_string")).strip()
        if payload.get("difficulty_string")
        else None,
        lead=str(payload.get("lead")).strip() or None if payload.get("lead") else None,
        ingredients=tuple(ingredients),
        steps=steps,
        tips=tips,
        image_url=_extract_image_url(payload),
        discontinued=False,
    )


def parse_delivery_date(
    summary: Mapping[str, object],
    *,
    today: date,
    detail: Mapping[str, object] | None = None,
) -> date | None:
    """Parse Oda Norwegian delivery dates anchored strictly to injected `today` (Spec 00 §2.6)."""
    candidates: list[str] = []
    delivery = _as_dict(summary.get("delivery"))
    summary_dt = str(delivery.get("delivery_time") or "").strip()
    if summary_dt:
        candidates.append(summary_dt)

    if detail is not None:
        detail_summary = _as_dict(detail.get("summary"))
        detail_delivery = _as_dict(detail_summary.get("delivery"))
        detail_dt = str(detail_delivery.get("delivery_time") or "").strip()
        if detail_dt and detail_dt not in candidates:
            candidates.append(detail_dt)
        for entry in _as_list(detail.get("info")):
            ed = _as_dict(entry)
            if ed.get("key") == "delivery-time":
                for line in _as_list(ed.get("content")):
                    text = str(line).strip()
                    if text:
                        candidates.append(text)

    match: re.Match[str] | None = None
    for raw in candidates:
        found = _RE_DELIVERY_DATE.search(raw)
        if found is not None:
            match = found
            break

    if match is None:
        # Handle "i dag, ..." / "i morgen, ..." when detail info didn't provide an explicit date.
        for raw in candidates:
            low = raw.casefold()
            if "i dag" in low:
                return today
            if "i morgen" in low:
                return today + timedelta(days=1)
        return None

    day = int(match.group(2))
    month_name = match.group(3).casefold()
    month = _NO_MONTHS.get(month_name)
    if month is None:
        return None

    group_label = ""
    for key in ("_month_group", "_month"):
        val = summary.get(key)
        if val:
            group_label = str(val)
            break

    parsed_weekday: int | None = None
    raw_weekday = match.group(1)
    if raw_weekday:
        wd_folded = raw_weekday.strip().rstrip(".").casefold()
        for idx, name in enumerate(_WEEKDAYS_NB):
            if wd_folded == name or wd_folded == name[:3]:
                parsed_weekday = idx
                break

    year_match = _RE_YEAR.search(group_label)
    if year_match is not None:
        year = int(year_match.group(1))
        try:
            parsed = date(year, month, day)
        except ValueError:
            return None
        if (parsed - today).days > FUTURE_TOLERANCE_DAYS:
            try:
                parsed = date(year - 1, month, day)
            except ValueError:
                return None
        return parsed

    # No explicit year: choose from {y-1, y, y+1} within [-400, +14] days, matching parsed weekday
    # when available (handles New Year rollover in both directions).
    year_candidates: list[date] = []
    for cand_year in (today.year - 1, today.year, today.year + 1):
        try:
            cand_date = date(cand_year, month, day)
        except ValueError:
            continue
        delta_days = (cand_date - today).days
        if -400 <= delta_days <= FUTURE_TOLERANCE_DAYS:
            year_candidates.append(cand_date)
    if not year_candidates:
        return None
    if parsed_weekday is not None:
        wd_matches = [d for d in year_candidates if d.weekday() == parsed_weekday]
        if wd_matches:
            year_candidates = wd_matches
    return min(year_candidates, key=lambda d: abs((d - today).days))


def parse_order_cutoff(
    detail: Mapping[str, object],
    *,
    fetched_at: datetime,
    tz: ZoneInfo,
) -> datetime | None:
    """Parse placed-order cut-off strictly from order detail, returning aware UTC datetime.

    Fails closed (returns None) whenever `options.can_remove_from_order` is falsy or the
    cut-off text cannot be parsed (Spec 00 §2.6, Spec 04 §3.1).
    """
    options = _as_dict(detail.get("options"))
    if not options.get("can_remove_from_order"):
        return None

    summary = _as_dict(detail.get("summary"))
    status = _as_dict(summary.get("status"))
    delivery = _as_dict(summary.get("delivery"))
    cancel_alert = _as_dict(status.get("cancel_alert_record"))

    texts = (
        status.get("remove_from_order_cutoff_text"),
        delivery.get("cutoff_text"),
        cancel_alert.get("content"),
    )

    local_fetched = fetched_at.astimezone(tz)
    for raw in texts:
        if not raw:
            continue
        text = str(raw)
        clock_match = _RE_CUTOFF_CLOCK.search(text)
        if clock_match is None:
            continue
        hour = int(clock_match.group(1))
        minute = int(clock_match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            continue

        lowered = text.casefold()
        clock_pos = clock_match.start()
        day = local_fetched.date()

        # Collect date cues (i dag, i morgen, full & 3-letter weekdays) with position and pick
        # the cue closest BEFORE the clock time ("torsdag kl. 22:00 for levering mandag").
        cues: list[tuple[int, date]] = [
            (m.start(), day) for m in re.finditer(r"\bi\s+dag\b", lowered)
        ]
        cues.extend(
            (m.start(), day + timedelta(days=1)) for m in re.finditer(r"\bi\s+morgen\b", lowered)
        )
        for wd_idx, wd_name in enumerate(_WEEKDAYS_NB):
            abbr = wd_name[:3]
            pattern = rf"\b(?:{re.escape(wd_name)}|{re.escape(abbr)}\.?)\b"
            cues.extend(
                (m.start(), day + timedelta(days=(wd_idx - day.weekday()) % 7))
                for m in re.finditer(pattern, lowered)
            )

        if cues:
            preceding = [c for c in cues if c[0] <= clock_pos]
            if preceding:
                day = max(preceding, key=lambda c: c[0])[1]
            else:
                day = min(cues, key=lambda c: c[0])[1]

        local_cutoff = datetime.combine(day, time(hour, minute), tzinfo=tz)
        return local_cutoff.astimezone(UTC)

    return None


def _infer_purchase_status(
    summary: Mapping[str, object],
    *,
    occurred_on: date | None,
    cutoff_at: datetime | None,
    fetched_at: datetime,
    tz: ZoneInfo,
) -> PurchaseStatus:
    status_obj = _as_dict(summary.get("status"))
    status_title = str(status_obj.get("title") or "").casefold()
    status_code = str(status_obj.get("code") or "").casefold()
    if "kansell" in status_title or "cancel" in status_code or "avbrutt" in status_title:
        return PurchaseStatus.CANCELLED
    if cutoff_at is not None and fetched_at < cutoff_at:
        return PurchaseStatus.AMENDABLE
    today_local = fetched_at.astimezone(tz).date()
    if occurred_on is not None:
        if today_local >= occurred_on + timedelta(days=SETTLED_AFTER_DAYS):
            return PurchaseStatus.SETTLED
        if today_local >= occurred_on or "kvittering" in status_title or "levert" in status_title:
            return PurchaseStatus.DELIVERED
    return PurchaseStatus.PLACED


def parse_purchase_summary(
    summary: Mapping[str, object],
    *,
    currency: str,
    fetched_at: datetime,
    tz: ZoneInfo,
) -> ProviderPurchaseSummary | None:
    """Parse one Oda order summary from GET /api/v1/orders/."""
    raw_num = summary.get("order_number")
    if not raw_num:
        return None
    ext_ref = str(raw_num).strip()
    if not ext_ref:
        return None

    today_local = fetched_at.astimezone(tz).date()
    occurred_on = parse_delivery_date(summary, today=today_local)
    order_currency = str(summary.get("currency") or currency).upper()
    total = _to_money(summary.get("gross_amount"), order_currency) or Money.zero(order_currency)
    status = _infer_purchase_status(
        summary,
        occurred_on=occurred_on,
        cutoff_at=None,
        fetched_at=fetched_at,
        tz=tz,
    )
    return ProviderPurchaseSummary(
        external_ref=ext_ref,
        kind_hint=None,
        status=status,
        occurred_on=occurred_on,
        occurred_at=None,
        total=total,
        location_ref="",
    )


def parse_purchase_detail(
    detail: Mapping[str, object],
    *,
    external_ref: str,
    cached_summary: Mapping[str, object] | None,
    currency: str,
    pack_units: Mapping[str, tuple[Dimension, int]],
    fetched_at: datetime,
    tz: ZoneInfo,
) -> ProviderPurchaseDetail:
    """Parse GET /api/v1/orders/{number}/ with negative-line netting and zero raw PII retention."""
    merged_summary: dict[str, object] = dict(cached_summary) if cached_summary else {}
    detail_summary = _as_dict(detail.get("summary"))
    merged_summary.update({k: v for k, v in detail_summary.items() if v is not None})

    today_local = fetched_at.astimezone(tz).date()
    occurred_on = parse_delivery_date(merged_summary, today=today_local, detail=detail)
    cutoff_at = parse_order_cutoff(detail, fetched_at=fetched_at, tz=tz)
    order_currency = str(
        merged_summary.get("currency") or detail.get("currency") or currency
    ).upper()
    total = _to_money(
        merged_summary.get("gross_amount") or detail.get("gross_amount"),
        order_currency,
    ) or Money.zero(order_currency)

    delivery_fee = Money.zero(order_currency)
    for extra in _as_list(detail.get("extra_lines")):
        ed = _as_dict(extra)
        desc = str(ed.get("description") or "").casefold()
        if "levering" in desc or "frakt" in desc:
            fee_money = _to_money(ed.get("gross_amount"), order_currency)
            if fee_money is not None and fee_money.amount_minor >= 0:
                delivery_fee = fee_money
                break

    raw_lines: list[RawPurchaseLine] = []
    category_by_ref: dict[str, str] = {}
    items_wrapper = _as_dict(detail.get("items"))
    for raw_group in _as_list(items_wrapper.get("item_groups")):
        group = _as_dict(raw_group)
        group_name = str(group.get("name") or "").strip()
        for raw_item in _as_list(group.get("items")):
            item = _as_dict(raw_item)
            pid = item.get("product_id")
            if not pid or isinstance(pid, bool):
                continue
            ref = str(pid).strip()
            name = str(item.get("description") or item.get("name") or ref).strip()
            qty_milli = _to_milli(item.get("quantity"))
            gross = _to_money(item.get("gross_amount"), order_currency) or Money.zero(
                order_currency
            )
            had_discount = bool(item.get("discount"))
            if group_name and qty_milli > 0 and ref not in category_by_ref:
                category_by_ref[ref] = group_name
            raw_lines.append(
                RawPurchaseLine(
                    ref=ref,
                    name=name,
                    quantity_milli=qty_milli,
                    gross=gross,
                    had_discount=had_discount,
                )
            )

    net_lines, net_removals = aggregate_net_lines(raw_lines, currency=order_currency)

    provider_lines: list[ProviderPurchaseLine] = []
    for nl in net_lines:
        cat_name = category_by_ref.get(nl.ref)
        cat_path = (cat_name,) if cat_name else ()
        hint = ProviderProduct(
            ref=nl.ref,
            name=nl.name_at_purchase,
            brand=None,
            gtin=None,
            category_path=cat_path,
            classifiers=frozenset(),
            is_organic=_RE_ORGANIC_NAME.search(nl.name_at_purchase) is not None,
            quantity=parse_quantity(nl.name_at_purchase, extra_units=pack_units),
            unit_price=None,
            is_discounted=nl.had_discount,
            available=None,
            generic_name=None,
            image_url=None,
            observed_at=fetched_at,
        )
        provider_lines.append(
            ProviderPurchaseLine(
                ref=nl.ref,
                name_at_purchase=nl.name_at_purchase,
                quantity_milli=nl.quantity_milli,
                gross=nl.gross,
                had_discount=nl.had_discount,
                from_recipe_ref=nl.from_recipe_ref,
                product_hint=hint,
            )
        )

    provider_removals = tuple(
        ProviderPurchaseRemoval(
            ref=rm.ref,
            removed_quantity_milli=rm.removed_quantity_milli,
            removed_gross=rm.removed_gross,
        )
        for rm in net_removals
    )

    recipes: list[ProviderPurchaseRecipe] = []
    for raw_rec in _as_list(detail.get("recipes")):
        rec = _as_dict(raw_rec)
        rid = rec.get("id")
        if not rid or isinstance(rid, bool):
            continue
        recipes.append(
            ProviderPurchaseRecipe(
                recipe_ref=str(rid).strip(),
                title_at_purchase=str(rec.get("title")).strip() if rec.get("title") else None,
                provider_name=str(rec.get("provider_name")).strip()
                if rec.get("provider_name")
                else None,
            )
        )

    status = _infer_purchase_status(
        merged_summary,
        occurred_on=occurred_on,
        cutoff_at=cutoff_at,
        fetched_at=fetched_at,
        tz=tz,
    )
    ordered_at = parse_iso_utc(merged_summary.get("ordered_at") or detail.get("created_at"))
    occurred_at = parse_iso_utc(_as_dict(merged_summary.get("delivery")).get("delivered_at"))

    return ProviderPurchaseDetail(
        external_ref=external_ref,
        kind_hint=None,
        status=status,
        ordered_at=ordered_at,
        occurred_on=occurred_on,
        occurred_at=occurred_at,
        cutoff_at=cutoff_at,
        total=total,
        delivery_fee=delivery_fee,
        lines=tuple(provider_lines),
        removals=provider_removals,
        recipes=tuple(recipes),
        fetched_at=fetched_at,
        location_ref="",
    )


def parse_slot_picker(
    payload: Mapping[str, object],
    *,
    currency: str,
    fetched_at: datetime,
) -> ProviderSlotPicker:
    """Parse GET /api/v1/slot-picker/slots/ into ProviderSlotPicker (Spec 00 §1.4, §1.5, §2.5)."""
    slot_currency = str(payload.get("currency") or currency).upper()

    slots: list[ProviderSlot] = []
    for raw_slot in _as_list(payload.get("delivery_slots")):
        sd = _as_dict(raw_slot)
        sid = sd.get("id")
        starts_at = parse_iso_utc(sd.get("open_datetime"))
        ends_at = parse_iso_utc(sd.get("close_datetime"))
        cutoff_at = parse_iso_utc(sd.get("cutoff_time"))
        if (
            not sid
            or isinstance(sid, bool)
            or starts_at is None
            or ends_at is None
            or cutoff_at is None
        ):
            continue
        route_group_raw = sd.get("route_group_str") or sd.get("route_group") or sd.get("group")
        slots.append(
            ProviderSlot(
                slot_ref=str(sid).strip(),
                starts_at=starts_at,
                ends_at=ends_at,
                cutoff_at=cutoff_at,
                price=parse_norwegian_price(sd.get("price"), slot_currency),
                is_full=bool(sd.get("is_full")),
                is_unavailable=bool(sd.get("is_unavailable")),
                is_cheapest=bool(sd.get("is_cheapest")),
                is_selected=bool(sd.get("is_selected")),
                route_group=str(route_group_raw).strip() if route_group_raw else None,
            )
        )

    addresses: list[ProviderDeliveryAddress] = []
    for raw_addr in _as_list(payload.get("delivery_addresses")):
        ad = _as_dict(raw_addr)
        aid = ad.get("id")
        if not aid or isinstance(aid, bool):
            continue
        deliverable = ad.get("is_delivery_available") is not False
        if not deliverable:
            continue
        addresses.append(
            ProviderDeliveryAddress(
                address_ref=str(aid).strip(),
                is_primary=bool(ad.get("is_primary")),
                is_delivery_available=True,
            )
        )
    # Stable sort preferring primary address while preserving Oda API order for fallbacks.
    addresses.sort(key=lambda a: not a.is_primary)

    cart_info = _as_dict(payload.get("cart_info"))
    raw_unattended = cart_info.get("is_unattended_delivery")
    is_unattended_selected = raw_unattended if isinstance(raw_unattended, bool) else None

    return ProviderSlotPicker(
        slots=tuple(slots),
        addresses=tuple(addresses),
        unattended_available=bool(payload.get("unattended_available")),
        is_unattended_selected=is_unattended_selected,
        currency=slot_currency,
        fetched_at=fetched_at,
    )


def normal_dinner_text(text: str | None) -> str:
    """Normalize form line endings and trailing whitespace (Spec 00 §2.4)."""
    return (text or "").replace("\r\n", "\n").strip()


def cap_dinner_description(description: str, *, max_chars: int = MAX_DESCRIPTION_CHARS) -> str:
    """Cap Oda dinner-page description to 8000 chars, dropping TIPS section first (Spec 00 §2.4)."""
    normalized = normal_dinner_text(description)
    if len(normalized) <= max_chars:
        return normalized
    tips_marker = re.search(r"\n{1,2}TIPS\b", normalized)
    if tips_marker is not None:
        trimmed = normalized[: tips_marker.start()].rstrip()
        if len(trimmed) <= max_chars:
            return trimmed
        normalized = trimmed
    return normalized[:max_chars].rstrip()


def parse_dinner_page(
    payload: Mapping[str, object],
    *,
    base_url: str,
) -> ProviderDinnerPage | None:
    """Parse an Oda camelCase product-list payload into a ProviderDinnerPage."""
    raw_id = payload.get("id")
    if raw_id is None or isinstance(raw_id, bool):
        return None
    list_ref = str(raw_id).strip()
    if not list_ref:
        return None
    title = str(payload.get("title") or "").strip()
    description = normal_dinner_text(
        str(payload.get("description")) if payload.get("description") is not None else ""
    )
    products: dict[str, int] = {}
    for raw_item in _as_list(payload.get("items")):
        item = _as_dict(raw_item)
        prod = _as_dict(item.get("product"))
        pid = prod.get("id")
        if not pid or isinstance(pid, bool):
            continue
        qty_dec = _to_decimal(item.get("quantity"))
        if qty_dec is None or qty_dec <= 0:
            continue
        qty_int = int(qty_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if qty_int > 0:
            products[str(pid).strip()] = qty_int
    return ProviderDinnerPage(
        list_ref=list_ref,
        title=title,
        description=description,
        products=products,
        url=f"{base_url.rstrip('/')}/no/recipes/your-dinners/{list_ref}/",
    )


def parse_amendable_items_exact(
    payload: Mapping[str, object],
) -> tuple[tuple[AmendableItem, int], ...]:
    """Parse GET /api/v1/orders/{number}/items_eligible_for_removal/ preserving exact milli qty."""
    raw_items = _as_list(payload.get("items") or payload.get("results"))
    out: list[tuple[AmendableItem, int]] = []
    for entry in raw_items:
        ed = _as_dict(entry)
        prod = _as_dict(ed.get("product"))
        pid = ed.get("product_id") or prod.get("id") or ed.get("productId")
        if not pid or isinstance(pid, bool):
            continue
        qty_dec = _to_decimal(
            ed.get("quantity") or ed.get("quantity_ordered") or ed.get("quantityOrdered")
        )
        if qty_dec is None or qty_dec <= 0:
            qty_milli = 0
            qty_int = 0
            is_fractional = False
        else:
            qty_milli = int(
                (qty_dec * Decimal(1000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
            qty_int = int(qty_dec)
            is_fractional = qty_dec != qty_dec.to_integral_value()

        eligible = bool(
            ed.get("eligible_for_removal")
            if "eligible_for_removal" in ed
            else ed.get("eligibleForRemoval", False)
        )
        entire_only = bool(
            ed.get("entire_quantity_removal_only")
            if "entire_quantity_removal_only" in ed
            else ed.get("entireQuantityRemovalOnly", False)
        )
        # Non-integer entire-only lines cannot be removed via integer API payloads -> manual_in_app.
        effective_eligible = eligible and not (entire_only and is_fractional)
        out.append(
            (
                AmendableItem(
                    ref=str(pid).strip(),
                    quantity_ordered=qty_int,
                    eligible_for_removal=effective_eligible,
                    entire_quantity_removal_only=entire_only,
                ),
                qty_milli,
            )
        )
    return tuple(out)


def parse_amendable_items(payload: Mapping[str, object]) -> tuple[AmendableItem, ...]:
    """Parse GET /api/v1/orders/{number}/items_eligible_for_removal/."""
    return tuple(item for item, _milli in parse_amendable_items_exact(payload))
