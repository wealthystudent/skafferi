# SPDX-License-Identifier: Apache-2.0

"""Kassal.app official REST API enricher (GTIN-14 + EU-14 allergens + store prices)."""

import importlib.resources
import json
import re
import tomllib
import urllib.parse
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Final
from zoneinfo import ZoneInfo

from skafferi.identity.allergens import AllergenLevel, AllergenSource, Eu14Allergen
from skafferi.identity.gtin import Gtin
from skafferi.identity.money import Money
from skafferi.identity.quantity import Quantity, parse_quantity
from skafferi.identity.taxonomy import CategoryMapping, Dept, RawCategoryContext, Storage
from skafferi.providers.context import ProviderContext
from skafferi.providers.errors import ProviderAuthError, ProviderTransientError
from skafferi.providers.models import EnricherOffer, EnricherProduct, ProviderAllergenClaim
from skafferi.transport.errors import AuthFailedError, TransportHttpError, TransportNetworkError
from skafferi.transport.policy import BudgetLane, BudgetQuota, TransportPolicy

DEFAULT_KASSAL_BASE_URL: Final[str] = "https://kassal.app"

_LEVEL_SEVERITY: Final[dict[AllergenLevel, int]] = {
    AllergenLevel.FREE: 0,
    AllergenLevel.MAY_CONTAIN: 1,
    AllergenLevel.CONTAINS: 2,
}
_STORE_CODE_RE: Final = re.compile(r"[^a-z0-9_]+")


def _load_allergen_tables() -> tuple[
    dict[str, AllergenLevel],
    dict[str, Eu14Allergen],
    dict[str, Eu14Allergen],
]:
    raw_text = (
        importlib.resources.files("skafferi_kassal.data")
        .joinpath("allergens.toml")
        .read_text(encoding="utf-8")
    )
    parsed = tomllib.loads(raw_text)

    levels_raw = parsed.get("levels", {})
    levels: dict[str, AllergenLevel] = {}
    if isinstance(levels_raw, dict):
        for key, val in levels_raw.items():
            levels[str(key).strip().upper()] = AllergenLevel(str(val).strip())

    category_codes_raw = parsed.get("category_codes", {})
    category_codes: dict[str, Eu14Allergen] = {}
    if isinstance(category_codes_raw, dict):
        for key, val in category_codes_raw.items():
            category_codes[_normalize_allergen_key(str(key))] = Eu14Allergen(str(val).strip())

    constituent_codes_raw = parsed.get("constituent_codes", {})
    constituent_codes: dict[str, Eu14Allergen] = {}
    if isinstance(constituent_codes_raw, dict):
        for key, val in constituent_codes_raw.items():
            constituent_codes[_normalize_allergen_key(str(key))] = Eu14Allergen(str(val).strip())

    return levels, category_codes, constituent_codes


def _normalize_allergen_key(raw: str) -> str:
    cleaned = raw.strip().casefold().replace("-", "_").replace(" ", "_")
    return re.sub(r"_+", "_", cleaned)


_LEVEL_MAP, _CATEGORY_CODE_MAP, _CONSTITUENT_CODE_MAP = _load_allergen_tables()

KASSAL_ALLERGEN_CATEGORY_CODES: Final[Mapping[str, Eu14Allergen]] = _CATEGORY_CODE_MAP
KASSAL_ALLERGEN_CONSTITUENT_CODES: Final[Mapping[str, Eu14Allergen]] = _CONSTITUENT_CODE_MAP
KASSAL_ALLERGEN_CODE_MAP: Final[Mapping[str, Eu14Allergen]] = {
    **_CONSTITUENT_CODE_MAP,
    **_CATEGORY_CODE_MAP,
}
KASSAL_ALLERGEN_LEVEL_MAP: Final[Mapping[str, AllergenLevel]] = _LEVEL_MAP


def build_kassal_transport_policy(
    *,
    contact: str = "",
    quota: BudgetQuota | None = None,
    timeout_seconds: float = 30.0,
) -> TransportPolicy:
    """Build the hardened TransportPolicy for Kassal.app (Spec 04 §3.2)."""
    return TransportPolicy(
        budget_key="enricher:kassal",
        allowed_hosts=frozenset({"kassal.app"}),
        allowed_origins=frozenset({("https", "kassal.app", 443)}),
        allowed_mutations=(),
        forbidden_paths=(),
        quota=quota if quota is not None else BudgetQuota(per_minute=20, per_hour=120, per_day=500),
        timeout_seconds=timeout_seconds,
        honor_etag=True,
        use_cookies=False,
        contact=contact,
        allow_unauthorized_retry=False,
    )


class KassalCategoryMapper:
    """Total fallback CategoryMapper for the Kassal enricher descriptor."""

    def map_category(self, ctx: RawCategoryContext, /) -> CategoryMapping:
        del ctx
        return CategoryMapping(
            dept=Dept.OTHER,
            storage=Storage.AMBIENT,
            storage_confidence="inferred_from_dept",
            primary_leaf_key=None,
            primary_leaf_label=None,
        )


def _secret_api_key(ctx: ProviderContext) -> str | None:
    try:
        raw = ctx.secrets.get("kassal_api_key")
    except KeyError:
        return None
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned if cleaned else None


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


def _parse_observed_on(raw_ts: object, *, fallback_date: date, tz: ZoneInfo) -> date:
    if isinstance(raw_ts, str) and raw_ts.strip():
        text = raw_ts.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None or dt.utcoffset() is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(tz).date()
        except ValueError:
            pass
    return fallback_date


def _parse_product_quantity(product: Mapping[str, object], name: str) -> Quantity | None:
    weight = _to_decimal(product.get("weight"))
    unit_raw = product.get("weight_unit")
    if weight is not None and weight > 0 and isinstance(unit_raw, str) and unit_raw.strip():
        qty = parse_quantity(f"{weight} {unit_raw.strip()}")
        if qty is not None:
            return qty
    return parse_quantity(name)


def _merge_allergens(
    products: Sequence[Mapping[str, object]],
    *,
    allow_free: bool,
    top_level_allergens: Sequence[object] = (),
) -> tuple[ProviderAllergenClaim, ...]:
    """Conservatively merge Kassal EU-14 allergen declarations (CONTAINS > MAY_CONTAIN > FREE).

    Safety rules:
    * Constituent declarations (e.g. mandler=NO, hvete=NO) may elevate risk (CONTAINS/MAY_CONTAIN)
      but NEVER certify category-wide FREE for the parent EU-14 category.
    * Any unmapped allergen code whose status is not NO, or any unrecognized status level,
      forbids emitting ANY FREE claim on that product so unknown allergens never slip through.
    """
    by_code: dict[Eu14Allergen, AllergenLevel] = {}
    unsafe_to_certify_free = False

    all_lists: list[Sequence[object]] = []
    if top_level_allergens:
        all_lists.append(top_level_allergens)
    for prod in products:
        allergens_raw = prod.get("allergens")
        if isinstance(allergens_raw, list):
            all_lists.append(allergens_raw)

    for allergen_list in all_lists:
        for entry in allergen_list:
            if not isinstance(entry, Mapping):
                continue
            raw_code = entry.get("code") or entry.get("display_name")
            raw_contains = entry.get("contains")
            if not isinstance(raw_code, str) or not isinstance(raw_contains, str):
                continue
            status_upper = raw_contains.strip().upper()
            norm_key = _normalize_allergen_key(raw_code)
            code = _CATEGORY_CODE_MAP.get(norm_key)
            is_category_wide = code is not None
            if code is None:
                code = _CONSTITUENT_CODE_MAP.get(norm_key)
            if code is None:
                # Unmapped allergen code with non-NO status (e.g. queenslandnøtter=YES):
                # fail safe by refusing to certify any FREE claim for this product.
                if status_upper != "NO":
                    unsafe_to_certify_free = True
                continue
            if status_upper == "UNKNOWN":
                # Explicitly unknown -> write no claim (stays unknown -> ASK).
                continue
            level = _LEVEL_MAP.get(status_upper)
            if level is None:
                # Unrecognized non-NO/non-UNKNOWN status -> conservatively treat as MAY_CONTAIN
                # and forbid certifying FREE claims on this product.
                level = AllergenLevel.MAY_CONTAIN
                unsafe_to_certify_free = True
            if level is AllergenLevel.FREE and (not allow_free or not is_category_wide):
                continue
            prev = by_code.get(code)
            if prev is None or _LEVEL_SEVERITY[level] > _LEVEL_SEVERITY[prev]:
                by_code[code] = level

    if unsafe_to_certify_free:
        by_code = {c: lvl for c, lvl in by_code.items() if lvl is not AllergenLevel.FREE}

    return tuple(
        ProviderAllergenClaim(
            eu14_code=code,
            level=by_code[code],
            source=AllergenSource.KASSAL,
        )
        for code in sorted(by_code, key=lambda c: c.value)
    )


def _extract_offers(
    products: Sequence[Mapping[str, object]],
    *,
    currency: str,
    fallback_date: date,
    tz: ZoneInfo,
) -> tuple[EnricherOffer, ...]:
    by_loc: dict[str, EnricherOffer] = {}
    for prod in products:
        store_raw = prod.get("store")
        if not isinstance(store_raw, Mapping):
            continue
        code_raw = store_raw.get("code") or store_raw.get("name")
        if not isinstance(code_raw, str) or not code_raw.strip():
            continue
        clean_code = _STORE_CODE_RE.sub("_", code_raw.strip().casefold()).strip("_")
        if not clean_code:
            continue
        raw_cp = prod.get("current_price")
        price_date_raw: object = prod.get("updated_at")
        if isinstance(raw_cp, Mapping):
            price_dec = _to_decimal(raw_cp.get("price"))
            if raw_cp.get("date") is not None:
                price_date_raw = raw_cp.get("date")
        else:
            price_dec = _to_decimal(raw_cp)
        if price_dec is None or price_dec < 0:
            continue
        location_ref = f"kassal:{clean_code}"
        observed_on = _parse_observed_on(price_date_raw, fallback_date=fallback_date, tz=tz)
        offer = EnricherOffer(
            location_ref=location_ref,
            price=Money.from_decimal(price_dec, currency),
            is_discounted=bool(prod.get("is_discounted") or prod.get("discount")),
            observed_on=observed_on,
        )
        prev = by_loc.get(location_ref)
        if prev is None or offer.observed_on >= prev.observed_on:
            by_loc[location_ref] = offer

    return tuple(by_loc[loc] for loc in sorted(by_loc))


class KassalEnricher:
    """Official Kassal.app Enricher implementation over skafferi.transport."""

    def __init__(
        self,
        ctx: ProviderContext,
        *,
        base_url: str = DEFAULT_KASSAL_BASE_URL,
        currency: str = "NOK",
    ) -> None:
        self._ctx = ctx
        self._base_url = base_url.rstrip("/")
        self._currency = currency
        raw_lane = ctx.config.get("budget_lane", "background")
        self._lane: BudgetLane = "interactive" if raw_lane == "interactive" else "background"

    def _require_api_key(self) -> str:
        key = _secret_api_key(self._ctx)
        if key is None:
            raise ProviderAuthError("Kassal.app API key (kassal_api_key) is not configured")
        return key

    async def _get_json(
        self,
        path: str,
        *,
        allow_not_found: bool = False,
        lane: BudgetLane | None = None,
    ) -> dict[str, object] | None:
        api_key = self._require_api_key()
        url = f"{self._base_url}{path}"
        try:
            resp = await self._ctx.transport.get(
                url,
                lane=self._lane if lane is None else lane,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                },
                send_cookies=False,
            )
        except TransportNetworkError as exc:
            raise ProviderTransientError("Kassal.app network error") from exc

        if resp.status_code == 404 and allow_not_found:
            return None
        if resp.status_code >= 500:
            raise ProviderTransientError(f"Kassal.app upstream error HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise TransportHttpError(resp.status_code, "Kassal.app HTTP client error")

        if not resp.body or not resp.body.strip():
            return {}
        try:
            parsed: object = json.loads(resp.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderTransientError("Kassal.app returned malformed JSON") from exc
        if not isinstance(parsed, dict):
            raise ProviderTransientError("Kassal.app response must be a JSON object")
        return {str(k): v for k, v in parsed.items()}

    async def verify_auth(self) -> bool:
        """Non-mutating credential probe for `skafferi auth test`."""
        if _secret_api_key(self._ctx) is None:
            return False
        try:
            resp = await self._ctx.transport.get(
                f"{self._base_url}/api/v1/products?size=1",
                lane="interactive",
                headers={
                    "Authorization": f"Bearer {self._require_api_key()}",
                    "Accept": "application/json",
                },
                send_cookies=False,
            )
        except (AuthFailedError, ProviderAuthError):
            return False
        except TransportNetworkError as exc:
            raise ProviderTransientError("Kassal.app network error during auth probe") from exc
        return resp.status_code == 200

    async def lookup_by_gtin(self, gtin: Gtin, /) -> EnricherProduct | None:
        """Look up structured EU-14 allergens and store offers by valid non-restricted GTIN."""
        # Spec 04 §3.2 item 1: restricted-circulation barcodes are never eligible for lookup.
        if gtin.is_restricted_circulation:
            return None

        payload = await self._get_json(
            f"/api/v1/products/ean/{gtin.raw}",
            allow_not_found=True,
        )
        if payload is None:
            return None

        data = payload.get("data")
        if not isinstance(data, Mapping):
            return None
        raw_products = data.get("products")
        if not isinstance(raw_products, list):
            return None
        products = [p for p in raw_products if isinstance(p, Mapping)]
        if not products:
            return None

        # Verify response EAN matches requested GTIN-14 if Kassal supplied one.
        resp_ean = data.get("ean")
        if isinstance(resp_ean, str) and resp_ean.strip():
            try:
                parsed_resp_gtin = Gtin(resp_ean.strip())
            except ValueError:
                return None
            if parsed_resp_gtin.is_restricted_circulation or parsed_resp_gtin.gtin14 != gtin.gtin14:
                return None

        now = self._ctx.clock.now()
        today_local = now.astimezone(self._ctx.timezone).date()

        primary = products[0]
        name = str(primary.get("name") or gtin.raw).strip()
        brand_raw = primary.get("brand")
        brand = str(brand_raw).strip() if isinstance(brand_raw, str) and brand_raw.strip() else None

        quantity: Quantity | None = None
        for prod in products:
            pname = str(prod.get("name") or name).strip()
            quantity = _parse_product_quantity(prod, pname)
            if quantity is not None:
                break

        top_allergens_raw = data.get("allergens")
        top_allergens: Sequence[object] = (
            top_allergens_raw if isinstance(top_allergens_raw, list) else ()
        )
        allergens = _merge_allergens(products, allow_free=True, top_level_allergens=top_allergens)
        offers = _extract_offers(
            products,
            currency=self._currency,
            fallback_date=today_local,
            tz=self._ctx.timezone,
        )

        return EnricherProduct(
            gtin=gtin,
            name=name,
            brand=brand,
            quantity=quantity,
            allergens=allergens,
            offers=offers,
            observed_at=now,
        )

    async def search_by_name(self, name: str, /, *, limit: int = 5) -> tuple[EnricherProduct, ...]:
        """Candidate discovery only; NEVER emits AllergenLevel.FREE claims (Spec 04 §3.2)."""
        self._require_api_key()
        cap = max(0, limit)
        cleaned = name.strip()
        if cap == 0 or not cleaned:
            return ()

        qs = urllib.parse.urlencode({"search": cleaned, "size": cap})
        payload = await self._get_json(f"/api/v1/products?{qs}")
        if not payload:
            return ()
        raw_items = payload.get("data")
        if not isinstance(raw_items, list):
            return ()

        now = self._ctx.clock.now()
        today_local = now.astimezone(self._ctx.timezone).date()

        # Group hits by validated non-restricted GTIN-14 while preserving order.
        grouped: dict[str, tuple[Gtin, list[Mapping[str, object]]]] = {}
        for entry in raw_items:
            if not isinstance(entry, Mapping):
                continue
            ean_raw = entry.get("ean")
            if not isinstance(ean_raw, str) or not ean_raw.strip():
                continue
            try:
                parsed_gtin = Gtin(ean_raw.strip())
            except ValueError:
                continue
            if parsed_gtin.is_restricted_circulation:
                continue
            key = parsed_gtin.gtin14
            if key not in grouped:
                if len(grouped) >= cap:
                    continue
                grouped[key] = (parsed_gtin, [])
            grouped[key][1].append(entry)

        out: list[EnricherProduct] = []
        for parsed_gtin, entries in grouped.values():
            primary = entries[0]
            pname = str(primary.get("name") or parsed_gtin.raw).strip()
            brand_raw = primary.get("brand")
            brand = (
                str(brand_raw).strip() if isinstance(brand_raw, str) and brand_raw.strip() else None
            )
            qty = _parse_product_quantity(primary, pname)
            # allow_free=False enforces Spec 04 §3.2 item 5 by construction.
            allergens = _merge_allergens(entries, allow_free=False)
            offers = _extract_offers(
                entries,
                currency=self._currency,
                fallback_date=today_local,
                tz=self._ctx.timezone,
            )
            out.append(
                EnricherProduct(
                    gtin=parsed_gtin,
                    name=pname,
                    brand=brand,
                    quantity=qty,
                    allergens=allergens,
                    offers=offers,
                    observed_at=now,
                )
            )
        return tuple(out)
