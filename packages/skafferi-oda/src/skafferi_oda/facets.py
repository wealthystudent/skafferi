# SPDX-License-Identifier: Apache-2.0

"""Oda provider capability facets implementing all 7 skafferi.providers protocols."""

import asyncio
import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Final, Literal

from skafferi.identity.quantity import Dimension
from skafferi.providers.errors import (
    ProviderAuthError,
    ProviderCapabilityUnavailable,
    ProviderCartDriftError,
    ProviderTransientError,
)
from skafferi.providers.models import (
    AmendableItem,
    AmendResult,
    CapabilityProbeResult,
    CartLineTarget,
    ProviderCart,
    ProviderDinnerPage,
    ProviderProduct,
    ProviderPurchaseDetail,
    ProviderPurchaseSummary,
    ProviderRecipe,
    ProviderRecipeSummary,
    ProviderSlotPicker,
    ProviderSlotReservation,
)
from skafferi.transport.errors import (
    AuthFailedError,
    BudgetExhaustedError,
    ForbiddenHostError,
    ForbiddenPathError,
    ForbiddenRedirectError,
    TransportHttpError,
    WafChallengeError,
)
from skafferi_oda.parsing import (
    cap_dinner_description,
    normal_dinner_text,
    parse_amendable_items,
    parse_amendable_items_exact,
    parse_cart,
    parse_dinner_page,
    parse_product,
    parse_purchase_detail,
    parse_purchase_summary,
    parse_recipe_detail,
    parse_recipe_summary,
    parse_slot_picker,
)
from skafferi_oda.session import OdaSession

_CAMEL_HEADERS: Final[dict[str, str]] = {"X-Requested-Case": "camel"}
_ORDER_NUMBER_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_WORD_RE: Final = re.compile(r"[0-9A-Za-zÆØÅæøå]+")
_MAX_SUMMARY_CACHE: Final[int] = 2_000
_PROBE_TITLE: Final[str] = "o(i)da test, kan slettes"
_PROBE_LINE: Final[str] = (
    "Stek til gyllen, snu, stek ferdig. Æ ø å, «sitat» og 1,5 dl skal overleve.\n"
)
_PROBE_TEXT: Final[str] = (_PROBE_LINE * 90).rstrip()

_FATAL_TRANSPORT_ERRORS = (
    AuthFailedError,
    ProviderAuthError,
    WafChallengeError,
    BudgetExhaustedError,
    ForbiddenPathError,
    ForbiddenHostError,
    ForbiddenRedirectError,
)


def _parse_positive_int_ref(ref: str, label: str) -> int:
    cleaned = ref.strip()
    if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
        raise ValueError(f"Invalid Oda {label}: {ref!r}")
    value = int(cleaned)
    if value <= 0:
        raise ValueError(f"Oda {label} must be positive: {ref!r}")
    return value


def _validate_order_number(external_ref: str) -> str:
    cleaned = external_ref.strip()
    if _ORDER_NUMBER_RE.fullmatch(cleaned) is None:
        raise ValueError(f"Invalid Oda order number: {external_ref!r}")
    return cleaned


def _milli_to_wire_quantity(milli: int) -> int | float:
    if milli % 1000 == 0:
        return milli // 1000
    return float(Decimal(milli) / Decimal(1000))


def _build_multipart_image(
    *,
    filename: str,
    content: bytes,
    content_type: str,
) -> tuple[bytes, str]:
    """Build an RFC 2046 multipart/form-data payload using a deterministic content boundary."""
    digest = hashlib.sha256(content).hexdigest()[:24]
    boundary = f"skafferi-boundary-{digest}"
    safe_filename = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "image.jpg"
    safe_ct = content_type.split(";", 1)[0].strip() or "image/jpeg"
    parts = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{safe_filename}"\r\n'
        f"Content-Type: {safe_ct}\r\n"
        f"\r\n"
    ).encode()
    body = parts + content + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def _extension_for_content_type(content_type: str) -> str:
    mapping = {
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
    }
    return mapping.get(content_type.lower(), "jpg")


class OdaCatalog:
    """Oda Catalog facet: product lookup, dual concurrent search, and alternatives."""

    def __init__(
        self,
        session: OdaSession,
        *,
        currency: str,
        pack_units: Mapping[str, tuple[Dimension, int]],
    ) -> None:
        self._session = session
        self._currency = currency
        self._pack_units = pack_units

    async def get_product(self, ref: str, /) -> ProviderProduct | None:
        pid = _parse_positive_int_ref(ref, "product ref")
        data = await self._session.request_json(
            "GET", f"/api/v1/products/{pid}/", allow_not_found=True
        )
        if data is None:
            return None
        return parse_product(
            data,
            currency=self._currency,
            pack_units=self._pack_units,
            observed_at=self._session.ctx.clock.now(),
        )

    async def _dual_search_once(self, query: str, *, limit: int) -> list[ProviderProduct]:
        now = self._session.ctx.clock.now()
        answers = await asyncio.gather(
            self._session.request_json(
                "GET",
                "/api/v1/search/mixed/",
                params={"q": query, "type": "product", "size": limit},
            ),
            self._session.request_json(
                "GET",
                "/api/v1/search/",
                params={"q": query, "page": 1},
            ),
            return_exceptions=True,
        )
        mixed_res, legacy_res = answers

        for res in (mixed_res, legacy_res):
            if isinstance(res, _FATAL_TRANSPORT_ERRORS):
                raise res
        if isinstance(mixed_res, BaseException) and isinstance(legacy_res, BaseException):
            raise mixed_res

        raw_products: list[Mapping[str, object]] = []
        if isinstance(mixed_res, dict):
            items = mixed_res.get("items")
            if isinstance(items, list):
                raw_products.extend(
                    item["attributes"]
                    for item in items
                    if isinstance(item, Mapping)
                    and item.get("type") == "product"
                    and isinstance(item.get("attributes"), Mapping)
                )
        if isinstance(legacy_res, dict):
            products = legacy_res.get("products")
            if isinstance(products, list):
                raw_products.extend(prod for prod in products if isinstance(prod, Mapping))

        seen: set[str] = set()
        merged: list[ProviderProduct] = []
        for raw in raw_products:
            parsed = parse_product(
                raw,
                currency=self._currency,
                pack_units=self._pack_units,
                observed_at=now,
            )
            if parsed is None or parsed.ref in seen:
                continue
            seen.add(parsed.ref)
            merged.append(parsed)
        return merged

    async def search_products(
        self, query: str, /, *, limit: int = 20
    ) -> tuple[ProviderProduct, ...]:
        self._session.require_configured()
        cap = max(0, limit)
        cleaned = query.strip()
        if cap == 0 or not cleaned:
            return ()

        words = [w.casefold() for w in _WORD_RE.findall(cleaned)]

        def _matched_words(prod: ProviderProduct) -> int:
            haystack = f"{prod.name} {prod.brand or ''}".casefold()
            return sum(1 for w in words if w in haystack)

        merged = await self._dual_search_once(cleaned, limit=cap)
        has_relevant = any(_matched_words(prod) > 0 for prod in merged)
        if merged and (len(words) < 2 or has_relevant):
            return tuple(merged[:cap])

        # Spec 00 §2.3 & 04 §3.1: multi-word fallback when full query has no relevant hits.
        long_words = list(
            dict.fromkeys(sorted((w for w in words if len(w) >= 4), key=len, reverse=True))
        )
        if len(words) < 2 or not long_words:
            return tuple(merged[:cap])

        by_ref: dict[str, ProviderProduct] = {}
        order_index: dict[str, int] = {}
        for hit in merged:
            if hit.ref not in by_ref:
                order_index[hit.ref] = len(order_index)
                by_ref[hit.ref] = hit
        for word in long_words[:4]:
            hits = await self._dual_search_once(word, limit=cap)
            for hit in hits:
                if hit.ref not in by_ref:
                    order_index[hit.ref] = len(order_index)
                    by_ref[hit.ref] = hit

        if not by_ref:
            return ()

        ranked = sorted(
            by_ref.values(),
            key=lambda prod: (-_matched_words(prod), order_index[prod.ref]),
        )
        return tuple(ranked[:cap])

    async def get_alternatives(self, ref: str, /) -> tuple[ProviderProduct, ...]:
        pid = _parse_positive_int_ref(ref, "product ref")
        data = await self._session.request_json(
            "GET", f"/api/v1/products/{pid}/", allow_not_found=True
        )
        if data is None:
            return ()
        now = self._session.ctx.clock.now()
        alts_raw = data.get("alternative_products")
        if not isinstance(alts_raw, list):
            return ()
        out: list[ProviderProduct] = []
        seen: set[str] = set()
        for alt in alts_raw:
            if not isinstance(alt, Mapping):
                continue
            parsed = parse_product(
                alt,
                currency=self._currency,
                pack_units=self._pack_units,
                observed_at=now,
            )
            if parsed is None or parsed.ref == ref or parsed.ref in seen:
                continue
            seen.add(parsed.ref)
            out.append(parsed)
        return tuple(out)


class OdaHistory:
    """Oda History facet: paginated order summaries and PII-free order detail parsing."""

    def __init__(
        self,
        session: OdaSession,
        *,
        currency: str,
        pack_units: Mapping[str, tuple[Dimension, int]],
    ) -> None:
        self._session = session
        self._currency = currency
        self._pack_units = pack_units
        self._summary_cache: dict[str, dict[str, object]] = {}

    def _cache_summary(self, external_ref: str, summary: dict[str, object]) -> None:
        if (
            len(self._summary_cache) >= _MAX_SUMMARY_CACHE
            and external_ref not in self._summary_cache
        ):
            oldest = next(iter(self._summary_cache))
            del self._summary_cache[oldest]
        self._summary_cache[external_ref] = summary

    async def list_purchases(
        self, *, since: date | None = None, max_pages: int = 50
    ) -> tuple[ProviderPurchaseSummary, ...]:
        self._session.require_configured()
        if max_pages <= 0:
            return ()

        fetched_at = self._session.ctx.clock.now()
        tz = self._session.ctx.timezone
        out: list[ProviderPurchaseSummary] = []
        seen_urls: set[str] = set()
        seen_refs: set[str] = set()
        next_url: str | None = "/api/v1/orders/"

        for _ in range(max_pages):
            if not next_url or next_url in seen_urls:
                break
            seen_urls.add(next_url)
            page = await self._session.request_json("GET", next_url)
            if page is None:
                break

            page_dated: list[date] = []
            results = page.get("results")
            if isinstance(results, list):
                for raw_group in results:
                    if not isinstance(raw_group, Mapping):
                        continue
                    month_name = raw_group.get("name")
                    orders = raw_group.get("orders")
                    if not isinstance(orders, list):
                        continue
                    for raw_order in orders:
                        if not isinstance(raw_order, Mapping):
                            continue
                        enriched: dict[str, object] = {str(k): v for k, v in raw_order.items()}
                        if month_name is not None:
                            enriched["_month_group"] = month_name
                        parsed = parse_purchase_summary(
                            enriched,
                            currency=self._currency,
                            fetched_at=fetched_at,
                            tz=tz,
                        )
                        if parsed is None or parsed.external_ref in seen_refs:
                            continue
                        seen_refs.add(parsed.external_ref)
                        self._cache_summary(parsed.external_ref, enriched)
                        if parsed.occurred_on is not None:
                            page_dated.append(parsed.occurred_on)
                            if since is not None and parsed.occurred_on < since:
                                continue
                        out.append(parsed)

            if since is not None and page_dated and all(d < since for d in page_dated):
                break
            if page.get("has_more") and isinstance(page.get("get_more_url"), str):
                next_url = str(page["get_more_url"]).strip() or None
            else:
                next_url = None

        return tuple(out)

    async def get_purchase(self, external_ref: str, /) -> ProviderPurchaseDetail | None:
        number = _validate_order_number(external_ref)
        detail = await self._session.request_json(
            "GET", f"/api/v1/orders/{number}/", allow_not_found=True
        )
        if detail is None:
            return None
        return parse_purchase_detail(
            detail,
            external_ref=number,
            cached_summary=self._summary_cache.get(number),
            currency=self._currency,
            pack_units=self._pack_units,
            fetched_at=self._session.ctx.clock.now(),
            tz=self._session.ctx.timezone,
        )


def _slot_quantities_from_cart(
    cart: ProviderCart,
) -> tuple[
    dict[str, int],
    dict[tuple[str, str], int],
    dict[tuple[str, str], int],
    dict[str, Decimal],
]:
    """Compute current quantities by loose slot, (ref, recipe_ref), and (ref, list_ref)."""
    total_by_ref: dict[str, int] = {line.ref: line.quantity_milli for line in cart.lines}
    grouped_sum_by_ref: dict[str, int] = {}
    recipe_slots: dict[tuple[str, str], int] = {}
    list_slots: dict[tuple[str, str], int] = {}
    recipe_portions: dict[str, Decimal] = {}

    for group in cart.groups:
        if group.group_kind == "recipe" and group.portions is not None:
            recipe_portions[group.group_ref] = group.portions
        for line in group.lines:
            grouped_sum_by_ref[line.ref] = grouped_sum_by_ref.get(line.ref, 0) + line.quantity_milli
            if group.group_kind == "recipe":
                key = (line.ref, group.group_ref)
                recipe_slots[key] = recipe_slots.get(key, 0) + line.quantity_milli
            else:
                key = (line.ref, group.group_ref)
                list_slots[key] = list_slots.get(key, 0) + line.quantity_milli

    loose_slots: dict[str, int] = {}
    for ref, total in total_by_ref.items():
        loose = max(0, total - grouped_sum_by_ref.get(ref, 0))
        if loose > 0:
            loose_slots[ref] = loose

    return loose_slots, recipe_slots, list_slots, recipe_portions


class OdaCart:
    """Oda Cart facet: absolute-quantity translation, drift guard, reductions-first, cleanup."""

    def __init__(self, session: OdaSession, *, currency: str) -> None:
        self._session = session
        self._currency = currency
        self._bypass_probe_gate = False

    def _check_probe_gate(self, capability: str) -> None:
        if self._bypass_probe_gate:
            return
        gate = self._session.ctx.config.get("capability_probe_gate")
        if callable(gate) and not bool(gate(capability)):
            raise ProviderCapabilityUnavailable("oda", capability)

    async def read_cart(self) -> ProviderCart:
        data = await self._session.request_json(
            "GET", "/api/v1/cart/", params={"group_by": "recipes"}
        )
        return parse_cart(
            data or {},
            currency=self._currency,
            fetched_at=self._session.ctx.clock.now(),
        )

    async def set_line(
        self,
        ref: str,
        /,
        *,
        target_quantity_milli: int,
        from_recipe_ref: str | None = None,
        from_recipe_portions: Decimal | None = None,
        from_list_ref: str | None = None,
        expected_live_milli: int | None = None,
        scope: Literal["slot", "total"] = "slot",
    ) -> ProviderCart:
        target = CartLineTarget(
            ref=ref,
            target_quantity_milli=target_quantity_milli,
            from_recipe_ref=from_recipe_ref,
            from_recipe_portions=from_recipe_portions,
            from_list_ref=from_list_ref,
            expected_live_milli=expected_live_milli,
            scope=scope,
        )
        return await self.set_lines((target,))

    def _validate_targets(self, targets: Sequence[CartLineTarget]) -> None:
        seen_slots: set[tuple[str, str | None, str | None]] = set()
        total_refs: set[str] = set()
        slot_refs: set[str] = set()
        for target in targets:
            _parse_positive_int_ref(target.ref, "product ref")
            if target.from_recipe_ref is not None:
                _parse_positive_int_ref(target.from_recipe_ref, "recipe ref")
            if target.from_list_ref is not None:
                _parse_positive_int_ref(target.from_list_ref, "list ref")
            if target.scope == "total":
                if target.ref in total_refs or target.ref in slot_refs:
                    raise ValueError(f"Conflicting cart targets for product {target.ref!r}")
                total_refs.add(target.ref)
            else:
                if target.ref in total_refs:
                    raise ValueError(f"Conflicting cart targets for product {target.ref!r}")
                slot_refs.add(target.ref)
                slot_key = (target.ref, target.from_recipe_ref, target.from_list_ref)
                if slot_key in seen_slots:
                    raise ValueError(f"Duplicate cart slot target in batch: {slot_key!r}")
                seen_slots.add(slot_key)

    @staticmethod
    def _build_delta_item(
        target: CartLineTarget,
        delta_milli: int,
        *,
        fallback_portions: Decimal | None = None,
    ) -> dict[str, object]:
        item: dict[str, object] = {
            "product_id": int(target.ref.strip()),
            "quantity": _milli_to_wire_quantity(delta_milli),
        }
        if target.from_recipe_ref is not None:
            item["from_recipe_id"] = int(target.from_recipe_ref.strip())
            portions = target.from_recipe_portions or fallback_portions
            if portions is not None and portions > 0:
                item["from_recipe_portions"] = (
                    int(portions) if portions == int(portions) else float(portions)
                )
        elif target.from_list_ref is not None:
            item["from_list_id"] = int(target.from_list_ref.strip())
        return item

    @staticmethod
    def _build_total_reduction_items(
        ref: str,
        excess_milli: int,
        *,
        loose_cur: Mapping[str, int],
        recipe_cur: Mapping[tuple[str, str], int],
        list_cur: Mapping[tuple[str, str], int],
        recipe_portions: Mapping[str, Decimal],
    ) -> list[dict[str, object]]:
        """Drain an aggregate product-total excess across loose, recipe, and dinner-list slots."""
        remaining = excess_milli
        items: list[dict[str, object]] = []
        pid = int(ref.strip())

        loose_avail = loose_cur.get(ref, 0)
        if remaining > 0 and loose_avail > 0:
            take = min(remaining, loose_avail)
            items.append({"product_id": pid, "quantity": _milli_to_wire_quantity(-take)})
            remaining -= take

        if remaining > 0:
            for (r_ref, rec_id), qty in sorted(recipe_cur.items()):
                if r_ref != ref or qty <= 0 or remaining <= 0:
                    continue
                take = min(remaining, qty)
                entry: dict[str, object] = {
                    "product_id": pid,
                    "quantity": _milli_to_wire_quantity(-take),
                    "from_recipe_id": int(rec_id),
                }
                portions = recipe_portions.get(rec_id)
                if portions is not None and portions > 0:
                    entry["from_recipe_portions"] = (
                        int(portions) if portions == int(portions) else float(portions)
                    )
                items.append(entry)
                remaining -= take

        if remaining > 0:
            for (l_ref, list_id), qty in sorted(list_cur.items()):
                if l_ref != ref or qty <= 0 or remaining <= 0:
                    continue
                take = min(remaining, qty)
                items.append(
                    {
                        "product_id": pid,
                        "quantity": _milli_to_wire_quantity(-take),
                        "from_list_id": int(list_id),
                    }
                )
                remaining -= take

        return items

    @staticmethod
    def _observed_quantity(
        target: CartLineTarget,
        *,
        total_cur: Mapping[str, int],
        loose_cur: Mapping[str, int],
        recipe_cur: Mapping[tuple[str, str], int],
        list_cur: Mapping[tuple[str, str], int],
    ) -> int:
        if target.scope == "total":
            return total_cur.get(target.ref, 0)
        if target.from_recipe_ref is not None:
            return recipe_cur.get((target.ref, target.from_recipe_ref), 0)
        if target.from_list_ref is not None:
            return list_cur.get((target.ref, target.from_list_ref), 0)
        return loose_cur.get(target.ref, 0)

    async def _post_cart_items(self, items: Sequence[Mapping[str, object]]) -> None:
        if not items:
            return
        await self._session.request_json(
            "POST",
            "/api/v1/cart/items/",
            params={"group_by": "recipes"},
            json_body={"items": list(items)},
        )

    async def set_lines(self, targets: Sequence[CartLineTarget], /) -> ProviderCart:
        self._validate_targets(targets)
        if any(t.from_list_ref is not None for t in targets):
            self._check_probe_gate("dinner_cart_groups")
        live = await self.read_cart()
        if not targets:
            return live

        total_cur = {line.ref: line.quantity_milli for line in live.lines}
        loose_cur, recipe_cur, list_cur, recipe_portions = _slot_quantities_from_cart(live)

        # Enforce live drift guard BEFORE dispatching any write.
        for target in targets:
            observed = self._observed_quantity(
                target,
                total_cur=total_cur,
                loose_cur=loose_cur,
                recipe_cur=recipe_cur,
                list_cur=list_cur,
            )
            if target.expected_live_milli is not None and observed != target.expected_live_milli:
                raise ProviderCartDriftError(
                    target.ref,
                    expected_milli=target.expected_live_milli,
                    actual_milli=observed,
                    scope=target.scope,
                )

        reductions: list[dict[str, object]] = []
        reduction_targets: list[CartLineTarget] = []
        increases: list[dict[str, object]] = []

        for target in targets:
            observed = self._observed_quantity(
                target,
                total_cur=total_cur,
                loose_cur=loose_cur,
                recipe_cur=recipe_cur,
                list_cur=list_cur,
            )
            delta_milli = target.target_quantity_milli - observed
            if delta_milli == 0:
                continue
            if delta_milli < 0:
                reduction_targets.append(target)
                if target.scope == "total":
                    reductions.extend(
                        self._build_total_reduction_items(
                            target.ref,
                            -delta_milli,
                            loose_cur=loose_cur,
                            recipe_cur=recipe_cur,
                            list_cur=list_cur,
                            recipe_portions=recipe_portions,
                        )
                    )
                else:
                    fallback_p = (
                        recipe_portions.get(target.from_recipe_ref)
                        if target.from_recipe_ref is not None
                        else None
                    )
                    reductions.append(
                        self._build_delta_item(target, delta_milli, fallback_portions=fallback_p)
                    )
            else:
                fallback_p = (
                    recipe_portions.get(target.from_recipe_ref)
                    if target.from_recipe_ref is not None
                    else None
                )
                increases.append(
                    self._build_delta_item(target, delta_milli, fallback_portions=fallback_p)
                )

        if not reductions and not increases:
            return live

        current_cart = live

        # Spec 04 §3.1: execute reductions and verify targeted cleanup BEFORE sending increases.
        if reductions:
            await self._post_cart_items(reductions)
            current_cart = await self.read_cart()
            total_after = {line.ref: line.quantity_milli for line in current_cart.lines}
            loose_after, recipe_after, list_after, portions_after = _slot_quantities_from_cart(
                current_cart
            )

            cleanup_items: list[dict[str, object]] = []
            for target in reduction_targets:
                actual = self._observed_quantity(
                    target,
                    total_cur=total_after,
                    loose_cur=loose_after,
                    recipe_cur=recipe_after,
                    list_cur=list_after,
                )
                excess = actual - target.target_quantity_milli
                if excess <= 0:
                    continue
                if target.scope == "total":
                    cleanup_items.extend(
                        self._build_total_reduction_items(
                            target.ref,
                            excess,
                            loose_cur=loose_after,
                            recipe_cur=recipe_after,
                            list_cur=list_after,
                            recipe_portions=portions_after,
                        )
                    )
                elif target.from_recipe_ref is not None:
                    cleanup_items.append(
                        self._build_delta_item(
                            target,
                            -excess,
                            fallback_portions=portions_after.get(target.from_recipe_ref),
                        )
                    )
                elif target.from_list_ref is not None:
                    cleanup_items.append(self._build_delta_item(target, -excess))
                else:
                    cleanup_items.append(self._build_delta_item(target, -excess))

            if cleanup_items:
                await self._post_cart_items(cleanup_items)
                current_cart = await self.read_cart()

            # Verify reductions actually landed before sending any increases.
            if increases:
                v_total = {line.ref: line.quantity_milli for line in current_cart.lines}
                v_loose, v_recipe, v_list, _ = _slot_quantities_from_cart(current_cart)
                for target in reduction_targets:
                    actual = self._observed_quantity(
                        target,
                        total_cur=v_total,
                        loose_cur=v_loose,
                        recipe_cur=v_recipe,
                        list_cur=v_list,
                    )
                    if actual > target.target_quantity_milli:
                        raise ProviderTransientError(
                            f"Oda cart reduction for {target.ref!r} did not take effect "
                            f"(actual={actual}, target={target.target_quantity_milli}); "
                            "aborting subsequent increases"
                        )

        if increases:
            await self._post_cart_items(increases)
            # Spec 00 §2.2: always re-read grouped cart because Oda write responses ignore group_by.
            current_cart = await self.read_cart()

        return current_cart

    async def remove_recipe_group(self, recipe_ref: str, /) -> ProviderCart:
        rid = _parse_positive_int_ref(recipe_ref, "recipe ref")
        await self._post_cart_items([{"recipe_id": rid, "quantity": -1, "delete": True}])
        after = await self.read_cart()

        # Verify removal: Oda occasionally leaves grouped recipe lines behind (Spec 00 §2.2).
        remaining = [
            group
            for group in after.groups
            if group.group_kind == "recipe" and group.group_ref == str(rid)
        ]
        if not remaining:
            return after

        cleanup_items: list[dict[str, object]] = []
        for group in remaining:
            for line in group.lines:
                item: dict[str, object] = {
                    "product_id": int(line.ref),
                    "quantity": _milli_to_wire_quantity(-line.quantity_milli),
                    "from_recipe_id": rid,
                }
                if group.portions is not None and group.portions > 0:
                    item["from_recipe_portions"] = (
                        int(group.portions)
                        if group.portions == int(group.portions)
                        else float(group.portions)
                    )
                cleanup_items.append(item)

        if cleanup_items:
            await self._post_cart_items(cleanup_items)
            return await self.read_cart()
        return after


class OdaRecipes:
    """Oda Recipes facet: recipe detail (with discontinued=True on 404) and mixed search."""

    def __init__(self, session: OdaSession) -> None:
        self._session = session

    async def get_recipe(self, ref: str, /) -> ProviderRecipe | None:
        rid = _parse_positive_int_ref(ref, "recipe ref")
        data = await self._session.request_json(
            "GET", f"/api/v1/recipes/{rid}/", allow_not_found=True
        )
        if data is None:
            return ProviderRecipe(
                ref=str(rid),
                title="",
                url=None,
                provider_name=None,
                prep_minutes=None,
                default_portions=None,
                difficulty=None,
                lead=None,
                ingredients=(),
                steps=(),
                tips=(),
                image_url=None,
                discontinued=True,
            )
        return parse_recipe_detail(data, ref=str(rid), base_url=self._session.base_url)

    async def search_recipes(
        self, query: str, /, *, limit: int = 20
    ) -> tuple[ProviderRecipeSummary, ...]:
        self._session.require_configured()
        cap = max(0, limit)
        if cap == 0:
            return ()
        data = await self._session.request_json(
            "GET",
            "/api/v1/search/mixed/",
            params={"q": query.strip(), "type": "recipe", "size": cap},
        )
        if not data:
            return ()
        items = data.get("items")
        if not isinstance(items, list):
            return ()
        out: list[ProviderRecipeSummary] = []
        seen: set[str] = set()
        for raw_item in items:
            if not isinstance(raw_item, Mapping):
                continue
            parsed = parse_recipe_summary(raw_item, base_url=self._session.base_url)
            if parsed is None or parsed.ref in seen:
                continue
            seen.add(parsed.ref)
            out.append(parsed)
            if len(out) >= cap:
                break
        return tuple(out)


class OdaDinnerPages:
    """Oda Dine middager facet: camelCase product lists, image upload, and capability probes."""

    def __init__(
        self,
        session: OdaSession,
        *,
        catalog: OdaCatalog,
        cart: OdaCart,
    ) -> None:
        self._session = session
        self._catalog = catalog
        self._cart = cart
        self._in_probe = False

    def _require_probe_gate(self, capability: str) -> None:
        if self._in_probe:
            return
        gate = self._session.ctx.config.get("capability_probe_gate")
        if callable(gate) and not bool(gate(capability)):
            raise ProviderCapabilityUnavailable("oda", capability)

    async def list_pages(self) -> tuple[ProviderDinnerPage, ...]:
        self._session.require_configured()
        pages: list[ProviderDinnerPage] = []
        seen_urls: set[str] = set()
        seen_refs: set[str] = set()
        next_url: str | None = "/api/v1/product-lists/?filter=dinner_lists"

        while next_url and next_url not in seen_urls:
            seen_urls.add(next_url)
            data = await self._session.request_json("GET", next_url, extra_headers=_CAMEL_HEADERS)
            if not data:
                break
            results = data.get("results")
            if isinstance(results, list):
                for raw in results:
                    if not isinstance(raw, Mapping):
                        continue
                    parsed = parse_dinner_page(raw, base_url=self._session.base_url)
                    if parsed is None or parsed.list_ref in seen_refs:
                        continue
                    seen_refs.add(parsed.list_ref)
                    pages.append(parsed)
            raw_next = data.get("next")
            next_url = (
                str(raw_next).strip() if isinstance(raw_next, str) and raw_next.strip() else None
            )

        return tuple(pages)

    async def get_page(self, list_ref: str, /) -> ProviderDinnerPage | None:
        lid = _parse_positive_int_ref(list_ref, "dinner list ref")
        data = await self._session.request_json(
            "GET",
            f"/api/v1/product-lists/{lid}/",
            extra_headers=_CAMEL_HEADERS,
            allow_not_found=True,
        )
        if data is None:
            return None
        return parse_dinner_page(data, base_url=self._session.base_url)

    async def create_page(
        self, *, title: str, description: str, products: Mapping[str, int]
    ) -> ProviderDinnerPage:
        self._require_probe_gate("dinner_lists")
        capped_desc = cap_dinner_description(description)
        ops: list[dict[str, int]] = []
        for ref, qty in sorted(products.items()):
            pid = _parse_positive_int_ref(ref, "product ref")
            if type(qty) is not int or qty <= 0:
                raise ValueError(f"Dinner page product quantity must be positive int: {qty!r}")
            ops.append({"productId": pid, "quantity": qty})

        data = await self._session.request_json(
            "POST",
            "/api/v1/product-lists/",
            json_body={
                "title": title.strip(),
                "description": capped_desc,
                "isDinnerList": True,
                "legacyOperations": ops,
            },
            extra_headers=_CAMEL_HEADERS,
        )
        parsed = parse_dinner_page(data or {}, base_url=self._session.base_url)
        if parsed is None:
            raise ProviderTransientError("Oda create dinner list response missing list id")
        # Return parsed page preserving requested products if Oda omits items in create reply.
        if not parsed.products and products:
            return ProviderDinnerPage(
                list_ref=parsed.list_ref,
                title=parsed.title or title.strip(),
                description=parsed.description or capped_desc,
                products={str(int(k.strip())): v for k, v in sorted(products.items())},
                url=parsed.url,
            )
        return parsed

    async def update_page_text(
        self, list_ref: str, /, *, title: str, description: str
    ) -> ProviderDinnerPage:
        self._require_probe_gate("dinner_lists")
        lid = _parse_positive_int_ref(list_ref, "dinner list ref")
        capped_desc = cap_dinner_description(description)
        data = await self._session.request_json(
            "POST",
            f"/api/v1/product-lists/{lid}/",
            json_body={"title": title.strip(), "description": capped_desc},
            extra_headers=_CAMEL_HEADERS,
        )
        parsed = parse_dinner_page(data or {}, base_url=self._session.base_url)
        if parsed is not None:
            return parsed
        return ProviderDinnerPage(
            list_ref=str(lid),
            title=title.strip(),
            description=capped_desc,
            products={},
            url=f"{self._session.base_url}/no/recipes/your-dinners/{lid}/",
        )

    async def set_page_products(
        self, list_ref: str, /, *, products: Mapping[str, int]
    ) -> ProviderDinnerPage:
        self._require_probe_gate("dinner_lists")
        lid = _parse_positive_int_ref(list_ref, "dinner list ref")
        cleaned: dict[str, int] = {}
        for ref, qty in products.items():
            pid = _parse_positive_int_ref(ref, "product ref")
            if type(qty) is not int or qty < 0:
                raise ValueError(f"Dinner page product quantity must be int >= 0: {qty!r}")
            if qty > 0:
                cleaned[str(pid)] = qty

        existing = await self.get_page(str(lid))
        if existing is None:
            raise KeyError(f"Unknown Oda dinner page: {list_ref!r}")

        # Spec 00 §2.4: delete changed/removed lines before adding new quantities.
        ops: list[dict[str, object]] = []
        for ref, old_qty in sorted(existing.products.items()):
            if cleaned.get(ref) != old_qty:
                ops.append({"productId": int(ref), "quantity": old_qty, "delete": True})
        for ref, new_qty in sorted(cleaned.items()):
            if existing.products.get(ref) != new_qty:
                ops.append({"productId": int(ref), "quantity": new_qty})

        if ops:
            await self._session.request_json(
                "POST",
                f"/api/v1/product-lists/{lid}/products/",
                json_body=ops,
                extra_headers=_CAMEL_HEADERS,
            )

        refreshed = await self.get_page(str(lid))
        if refreshed is None:
            raise ProviderTransientError(f"Oda dinner page {lid} disappeared after product update")
        return refreshed

    async def upload_page_image(self, list_ref: str, /, *, source_image_url: str) -> bool:
        self._require_probe_gate("dinner_lists")
        lid = _parse_positive_int_ref(list_ref, "dinner list ref")
        fetched = await self._session.fetch_image_bytes(source_image_url)
        if fetched is None:
            return False
        raw_bytes, content_type = fetched
        ext = _extension_for_content_type(content_type)
        body, multipart_ct = _build_multipart_image(
            filename=f"middag-{lid}.{ext}",
            content=raw_bytes,
            content_type=content_type,
        )
        try:
            await self._session.request_json(
                "POST",
                f"/api/v1/product-lists/{lid}/image/",
                content=body,
                extra_headers={
                    **_CAMEL_HEADERS,
                    "Content-Type": multipart_ct,
                },
            )
        except (TransportHttpError, ProviderTransientError):
            return False
        return True

    async def delete_page(self, list_ref: str, /) -> None:
        self._require_probe_gate("dinner_lists")
        lid = _parse_positive_int_ref(list_ref, "dinner list ref")
        await self._session.request_json(
            "DELETE",
            f"/api/v1/product-lists/{lid}/",
            extra_headers=_CAMEL_HEADERS,
            allow_not_found=True,
        )

    async def _find_probe_products(self) -> list[str]:
        live_cart = await self._cart.read_cart()
        in_cart = {line.ref for line in live_cart.lines}

        candidates: list[str] = []
        raw_cfg = self._session.ctx.config.get("probe_product_refs")
        if isinstance(raw_cfg, Sequence) and not isinstance(raw_cfg, (str, bytes)):
            candidates.extend(str(item).strip() for item in raw_cfg)
        if len(candidates) < 2:
            search_hits = await self._catalog.search_products("melk", limit=10)
            candidates.extend(hit.ref for hit in search_hits)

        chosen: list[str] = []
        seen: set[str] = set()
        for ref in candidates:
            if not ref or ref in seen or ref in in_cart:
                continue
            seen.add(ref)
            prod = await self._catalog.get_product(ref)
            if prod is not None and prod.available is True:
                chosen.append(ref)
                if len(chosen) == 2:
                    break
        return chosen

    async def probe_capabilities(self) -> tuple[CapabilityProbeResult, ...]:
        """Run the non-destructive round-trip smoke test for dinner_lists & dinner_cart_groups."""
        self._session.require_configured()
        steps: list[dict[str, object]] = []
        made_refs: list[str] = []
        lists_ok = False
        cart_ok = False
        deletes_ok = True

        def _step(name: str, ok: bool, **detail: object) -> bool:
            steps.append({"step": name, "ok": ok, **detail})
            return ok

        self._in_probe = True
        self._cart._bypass_probe_gate = True
        try:
            try:
                products = await self._find_probe_products()
                if len(products) < 2:
                    _step("find_products", False, reason="fewer than 2 available non-cart products")
                else:
                    first, second = products[0], products[1]
                    with_prod = await self.create_page(
                        title=_PROBE_TITLE, description=_PROBE_TEXT, products={first: 1}
                    )
                    made_refs.append(with_prod.list_ref)
                    _step("create_with_product", True, list_ref=with_prod.list_ref)

                    text_only = await self.create_page(
                        title=f"{_PROBE_TITLE} 2", description=_PROBE_TEXT, products={}
                    )
                    made_refs.append(text_only.list_ref)
                    _step("create_text_only", True, list_ref=text_only.list_ref)

                    read = await self.get_page(with_prod.list_ref)
                    good_read = (
                        read is not None
                        and read.title == _PROBE_TITLE
                        and normal_dinner_text(read.description)
                        == cap_dinner_description(_PROBE_TEXT)
                        and dict(read.products) == {first: 1}
                    )
                    if _step("read_back", good_read):
                        listed_refs = {p.list_ref for p in await self.list_pages()}
                        if _step(
                            "listed",
                            with_prod.list_ref in listed_refs and text_only.list_ref in listed_refs,
                        ):
                            new_title = f"{_PROBE_TITLE} 3"
                            new_desc = "Oppdatert av o(i)da.\n\nAndre avsnitt."
                            await self.update_page_text(
                                with_prod.list_ref, title=new_title, description=new_desc
                            )
                            read_updated = await self.get_page(with_prod.list_ref)
                            if _step(
                                "update",
                                read_updated is not None
                                and read_updated.title == new_title
                                and normal_dinner_text(read_updated.description)
                                == normal_dinner_text(new_desc),
                            ):
                                swapped = await self.set_page_products(
                                    with_prod.list_ref, products={second: 2}
                                )
                                if _step("products", dict(swapped.products) == {second: 2}):
                                    lists_ok = True
                                    cart_ok = await self._probe_cart_group(
                                        with_prod.list_ref, second, _step
                                    )
            except _FATAL_TRANSPORT_ERRORS:
                raise
            except Exception as exc:
                _step("stopped", False, error=type(exc).__name__)
            finally:
                for list_ref in made_refs:
                    try:
                        await self.delete_page(list_ref)
                        gone = (await self.get_page(list_ref)) is None
                        _step("delete", gone, list_ref=list_ref)
                        if not gone:
                            deletes_ok = False
                    except Exception as exc:
                        deletes_ok = False
                        _step("delete", False, list_ref=list_ref, error=type(exc).__name__)
        finally:
            self._in_probe = False
            self._cart._bypass_probe_gate = False

        final_lists_ok = lists_ok and deletes_ok
        final_cart_ok = final_lists_ok and cart_ok
        checked_at = self._session.ctx.clock.now()
        return (
            CapabilityProbeResult(
                capability="dinner_lists",
                ok=final_lists_ok,
                detail={"steps": steps},
                checked_at=checked_at,
            ),
            CapabilityProbeResult(
                capability="dinner_cart_groups",
                ok=final_cart_ok,
                detail={"steps": steps},
                checked_at=checked_at,
            ),
        )

    async def _probe_cart_group(
        self,
        list_ref: str,
        product_ref: str,
        step_fn: Callable[..., bool],
    ) -> bool:
        pre_cart = await self._cart.read_cart()
        pre_qty = sum(ln.quantity_milli for ln in pre_cart.lines if ln.ref == product_ref)
        attempted_write = False
        grouped = False
        cleaned_ok = False
        try:
            # Mark attempt BEFORE dispatch so post-write read failures still trigger reconciliation.
            attempted_write = True
            cart_after = await self._cart.set_line(
                product_ref,
                target_quantity_milli=1000,
                from_list_ref=list_ref,
            )
            grouped = any(
                g.group_kind == "dinner_list"
                and g.group_ref == list_ref
                and any(ln.ref == product_ref for ln in g.lines)
                for g in cart_after.groups
            )
            step_fn("cart_group", grouped, list_ref=list_ref)
        except _FATAL_TRANSPORT_ERRORS:
            raise
        except Exception as exc:
            step_fn("cart_group", False, error=type(exc).__name__)
            grouped = False
        finally:
            if attempted_write:
                try:
                    cleaned = await self._cart.set_line(
                        product_ref,
                        target_quantity_milli=0,
                        from_list_ref=list_ref,
                    )
                    remaining = sum(
                        ln.quantity_milli for ln in cleaned.lines if ln.ref == product_ref
                    )
                    if remaining > pre_qty:
                        cleaned = await self._cart.set_line(
                            product_ref,
                            target_quantity_milli=pre_qty,
                            scope="total",
                        )
                        remaining = sum(
                            ln.quantity_milli for ln in cleaned.lines if ln.ref == product_ref
                        )
                    cleaned_ok = remaining == pre_qty
                    step_fn("cart_clean", cleaned_ok, remaining_milli=remaining)
                except Exception as exc:
                    cleaned_ok = False
                    step_fn("cart_clean", False, error=type(exc).__name__)
        return grouped and cleaned_ok


class OdaSlots:
    """Oda Slots facet: UTC slot windows, deliverable addresses, unattended switch, reservation."""

    def __init__(self, session: OdaSession, *, currency: str) -> None:
        self._session = session
        self._currency = currency

    async def list_slots(self) -> ProviderSlotPicker:
        data = await self._session.request_json("GET", "/api/v1/slot-picker/slots/")
        return parse_slot_picker(
            data or {},
            currency=self._currency,
            fetched_at=self._session.ctx.clock.now(),
        )

    async def reserve_slot(
        self, *, slot_ref: str, address_ref: str, unattended: bool
    ) -> ProviderSlotReservation:
        if not address_ref or not address_ref.strip():
            raise ValueError("address_ref is required and must never be guessed")
        slot_id = _parse_positive_int_ref(slot_ref, "slot_ref")
        address_id = _parse_positive_int_ref(address_ref, "address_ref")

        # Spec 00 §2.5 & 04 §3.1: camelCase JSON WITHOUT X-Requested-Case header.
        await self._session.request_json(
            "POST",
            "/api/v1/slot-picker/info/",
            json_body={
                "deliverySlotId": slot_id,
                "deliveryAddressId": address_id,
                "isUnattendedDelivery": bool(unattended),
                "inModal": True,
            },
        )
        return ProviderSlotReservation(
            slot_ref=str(slot_id),
            address_ref=str(address_id),
            unattended=bool(unattended),
            reserved_at=self._session.ctx.clock.now(),
        )


class OdaAmend:
    """Oda Amend facet: post-checkout item removal strictly off generic automation."""

    def __init__(self, session: OdaSession) -> None:
        self._session = session

    async def get_amendable_items(self, external_ref: str, /) -> tuple[AmendableItem, ...]:
        number = _validate_order_number(external_ref)
        data = await self._session.request_json(
            "GET", f"/api/v1/orders/{number}/items_eligible_for_removal/"
        )
        return parse_amendable_items(data or {})

    async def remove_items(
        self,
        external_ref: str,
        /,
        *,
        removals: Mapping[str, int],
        expected_quantity_ordered: Mapping[str, int] | None = None,
    ) -> AmendResult:
        number = _validate_order_number(external_ref)

        # Validate every ref and quantity upfront before any network I/O.
        validated: dict[str, int] = {}
        for ref, qty in removals.items():
            pid = _parse_positive_int_ref(ref, "product ref")
            if type(qty) is not int or qty <= 0:
                raise ValueError(f"Removal quantity for {ref!r} must be positive int, got {qty!r}")
            validated[str(pid)] = qty

        validated_expected: dict[str, int] = {}
        if expected_quantity_ordered is not None:
            for ref, exp_qty in expected_quantity_ordered.items():
                pid = _parse_positive_int_ref(ref, "product ref")
                if type(exp_qty) is not int or exp_qty <= 0:
                    raise ValueError(
                        f"Expected ordered quantity for {ref!r} must be positive int: {exp_qty!r}"
                    )
                validated_expected[str(pid)] = exp_qty

        if not validated:
            return AmendResult(external_ref=number, removed={}, manual_in_app=(), errors=())

        raw_amendable = await self._session.request_json(
            "GET", f"/api/v1/orders/{number}/items_eligible_for_removal/"
        )
        amendable_exact = {
            item.ref: (item, ordered_milli)
            for item, ordered_milli in parse_amendable_items_exact(raw_amendable or {})
        }
        api_payload: dict[str, int] = {}
        manual_in_app: list[str] = []

        for ref in sorted(validated):
            qty = validated[ref]
            req_milli = qty * 1000
            entry = amendable_exact.get(ref)
            if entry is None:
                manual_in_app.append(ref)
                continue
            info, ordered_milli = entry
            expected_qty = validated_expected.get(ref)
            if (
                not info.eligible_for_removal
                or (expected_qty is not None and ordered_milli != expected_qty * 1000)
                or req_milli > ordered_milli
                or (info.entire_quantity_removal_only and req_milli != ordered_milli)
            ):
                manual_in_app.append(ref)
            else:
                api_payload[ref] = qty

        if api_payload:
            await self._session.request_json(
                "POST",
                f"/api/v1/orders/{number}/remove-items/",
                json_body={"productIdsAndQuantities": api_payload},
                extra_headers={
                    **_CAMEL_HEADERS,
                    "Referer": f"{self._session.base_url}/no/account/orders/remove-items/{number}/",
                },
            )

        return AmendResult(
            external_ref=number,
            removed=api_payload,
            manual_in_app=tuple(sorted(manual_in_app)),
            errors=(),
        )
