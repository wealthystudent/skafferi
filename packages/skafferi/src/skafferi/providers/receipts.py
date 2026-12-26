# SPDX-License-Identifier: Apache-2.0

"""Offline receipt bundle parsers (Trumf / Rema / Coop / CSV) and History adapter (Spec 04 §3.2)."""

import csv
import hashlib
import io
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Final, Literal
from zoneinfo import ZoneInfo

from skafferi.clock import Clock
from skafferi.identity.gtin import Gtin
from skafferi.identity.money import Money
from skafferi.identity.purchases import (
    PurchaseKind,
    PurchaseStatus,
    RawPurchaseLine,
    aggregate_net_lines,
)
from skafferi.identity.quantity import parse_quantity
from skafferi.providers.models import (
    ProviderProduct,
    ProviderPurchaseDetail,
    ProviderPurchaseLine,
    ProviderPurchaseRemoval,
    ProviderPurchaseSummary,
)

ReceiptFormat = Literal["auto", "json", "csv", "trumf", "rema", "coop"]

_LOCATION_CLEAN_RE: Final = re.compile(r"[^a-z0-9_:-]+")
_REF_CLEAN_RE: Final = re.compile(r"[^A-Za-z0-9_.:-]+")


def _to_decimal(raw: object) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _to_milli(raw: object, *, default_milli: int = 1_000) -> int:
    dec = _to_decimal(raw)
    if dec is None:
        return default_milli
    return int((dec * Decimal(1000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _to_money(raw: object, currency: str) -> Money:
    dec = _to_decimal(raw)
    if dec is None:
        return Money.zero(currency)
    return Money.from_decimal(dec, currency)


def _normalize_location(raw: object) -> str:
    text = str(raw or "").strip().casefold()
    cleaned = _LOCATION_CLEAN_RE.sub("_", text).strip("_")
    return cleaned if cleaned else "unknown"


def _parse_gtin_or_none(raw: object) -> Gtin | None:
    if raw is None or isinstance(raw, bool):
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    try:
        return Gtin(cleaned)
    except ValueError:
        return None


def _parse_occurred(raw: object, *, tz: ZoneInfo) -> tuple[date | None, datetime | None]:
    if raw is None:
        return None, None
    text = str(raw).strip()
    if not text:
        return None, None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text), None
        except ValueError:
            return None, None
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None, None
    if dt.tzinfo is None or dt.utcoffset() is None:
        dt = dt.replace(tzinfo=tz)
    utc_dt = dt.astimezone(UTC)
    return utc_dt.astimezone(tz).date(), utc_dt


def _first_present(mapping: Mapping[str, object], keys: Sequence[str]) -> object:
    for key in keys:
        if key in mapping and mapping[key] is not None and str(mapping[key]).strip() != "":
            return mapping[key]
    return None


def _stable_line_ref(raw_ref: object, gtin: Gtin | None, name: str) -> str:
    if raw_ref is not None and not isinstance(raw_ref, bool):
        cleaned = _REF_CLEAN_RE.sub("_", str(raw_ref).strip()).strip("_")
        if cleaned:
            return cleaned[:128]
    if gtin is not None:
        return f"gtin:{gtin.raw}"
    digest = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:16]
    return f"name:{digest}"


def _build_receipt_detail(
    *,
    external_ref: str,
    location_ref: str,
    occurred_on: date | None,
    occurred_at: datetime | None,
    currency: str,
    total_override: Money | None,
    raw_items: Sequence[tuple[str, str, int, Money, bool, Gtin | None]],
    fetched_at: datetime,
) -> ProviderPurchaseDetail:
    raw_lines: list[RawPurchaseLine] = []
    gtin_by_ref: dict[str, Gtin] = {}
    for ref, name, qty_milli, gross, had_discount, gtin in raw_items:
        raw_lines.append(
            RawPurchaseLine(
                ref=ref,
                name=name,
                quantity_milli=qty_milli,
                gross=gross,
                had_discount=had_discount,
            )
        )
        if gtin is not None and ref not in gtin_by_ref:
            gtin_by_ref[ref] = gtin

    net_lines, net_removals = aggregate_net_lines(raw_lines, currency=currency)

    lines: list[ProviderPurchaseLine] = []
    for nl in net_lines:
        gtin = gtin_by_ref.get(nl.ref)
        hint = ProviderProduct(
            ref=nl.ref,
            name=nl.name_at_purchase,
            brand=None,
            gtin=gtin,
            category_path=(),
            classifiers=frozenset(),
            is_organic="økologisk" in nl.name_at_purchase.casefold()
            or "øko" in nl.name_at_purchase.casefold(),
            quantity=parse_quantity(nl.name_at_purchase),
            unit_price=None,
            is_discounted=nl.had_discount,
            available=None,  # physical receipt never certifies online cart availability
            generic_name=None,
            image_url=None,
            observed_at=fetched_at,
        )
        lines.append(
            ProviderPurchaseLine(
                ref=nl.ref,
                name_at_purchase=nl.name_at_purchase,
                quantity_milli=nl.quantity_milli,
                gross=nl.gross,
                had_discount=nl.had_discount,
                from_recipe_ref=None,
                product_hint=hint,
            )
        )

    removals = tuple(
        ProviderPurchaseRemoval(
            ref=rm.ref,
            removed_quantity_milli=rm.removed_quantity_milli,
            removed_gross=rm.removed_gross,
        )
        for rm in net_removals
    )

    computed_total = Money(sum(ln.gross.amount_minor for ln in lines), currency)
    total = total_override if total_override is not None else computed_total

    return ProviderPurchaseDetail(
        external_ref=external_ref,
        kind_hint=PurchaseKind.RECEIPT,
        status=PurchaseStatus.SETTLED,
        ordered_at=occurred_at,
        occurred_on=occurred_on,
        occurred_at=occurred_at,
        cutoff_at=None,
        total=total,
        delivery_fee=Money.zero(currency),
        lines=tuple(lines),
        removals=removals,
        recipes=(),
        fetched_at=fetched_at,
        location_ref=location_ref,
    )


def _derive_receipt_ref(
    *,
    location_ref: str,
    occurred_on: date | None,
    occurred_at: datetime | None,
    currency: str,
    total_minor: int,
    items: Sequence[tuple[str, str, int, Money, bool, Gtin | None]],
) -> str:
    """Derive a deterministic content-based receipt ID when the export omits transaction IDs."""
    canonical_lines = sorted(
        (
            ref,
            name.casefold(),
            qty_milli,
            gross.amount_minor,
            gtin.gtin14 if gtin is not None else "",
        )
        for ref, name, qty_milli, gross, _disc, gtin in items
    )
    payload = json.dumps(
        {
            "loc": location_ref,
            "at": occurred_at.isoformat() if occurred_at is not None else "",
            "on": occurred_on.isoformat() if occurred_on is not None else "",
            "ccy": currency,
            "total": total_minor,
            "lines": canonical_lines,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
    return f"sha256:{digest}"


def _parse_json_receipts(
    raw_text: str,
    *,
    currency: str,
    tz: ZoneInfo,
    fetched_at: datetime,
) -> tuple[ProviderPurchaseDetail, ...]:
    try:
        parsed: object = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid receipt JSON: {exc}") from exc

    entries: list[Mapping[str, object]] = []
    if isinstance(parsed, list):
        entries = [e for e in parsed if isinstance(e, Mapping)]
    elif isinstance(parsed, Mapping):
        for list_key in ("receipts", "transactions", "data"):
            nested = parsed.get(list_key)
            if isinstance(nested, list):
                entries = [e for e in nested if isinstance(e, Mapping)]
                break
        if not entries:
            entries = [parsed]
    else:
        raise ValueError("Receipt JSON must be an object or array of receipts")

    out: list[ProviderPurchaseDetail] = []
    for idx, rec in enumerate(entries, start=1):
        ext_raw = _first_present(
            rec,
            (
                "external_ref",
                "receipt_id",
                "receiptId",
                "receiptNumber",
                "transaksjonsId",
                "transactionId",
                "id",
            ),
        )
        explicit_ref = str(ext_raw).strip() if ext_raw is not None else ""

        loc_raw = _first_present(
            rec,
            (
                "location_ref",
                "storeId",
                "storeNumber",
                "shopId",
                "branchCode",
                "storeName",
                "store",
            ),
        )
        location_ref = _normalize_location(loc_raw)

        occ_raw = _first_present(
            rec,
            ("occurred_at", "occurred_on", "purchaseDate", "dateTime", "timestamp", "date"),
        )
        occurred_on, occurred_at = _parse_occurred(occ_raw, tz=tz)

        rec_currency = str(_first_present(rec, ("currency",)) or currency).upper()
        total_raw = _first_present(rec, ("total", "totalAmount", "totalPrice", "gross_amount"))
        total_override = _to_money(total_raw, rec_currency) if total_raw is not None else None

        items_raw = _first_present(rec, ("lines", "items", "products", "receiptLines"))
        if not isinstance(items_raw, list):
            items_raw = []

        parsed_items: list[tuple[str, str, int, Money, bool, Gtin | None]] = []
        for raw_line in items_raw:
            if not isinstance(raw_line, Mapping):
                continue
            name_raw = _first_present(
                raw_line, ("name", "articleName", "itemName", "description", "productName")
            )
            name = str(name_raw or "").strip()
            if not name:
                continue
            gtin = _parse_gtin_or_none(_first_present(raw_line, ("gtin", "ean", "barcode")))
            ref = _stable_line_ref(
                _first_present(
                    raw_line, ("ref", "sku", "articleNumber", "productId", "product_id")
                ),
                gtin,
                name,
            )
            qty_milli = _to_milli(
                _first_present(raw_line, ("quantity_milli", "quantity", "qty", "count")),
                default_milli=1_000,
            )
            if "quantity_milli" in raw_line and raw_line["quantity_milli"] is not None:
                dec_m = _to_decimal(raw_line["quantity_milli"])
                qty_milli = int(dec_m) if dec_m is not None else qty_milli

            gross_raw = _first_present(
                raw_line,
                ("gross", "totalAmount", "totalPrice", "amount", "gross_amount", "price"),
            )
            gross = _to_money(gross_raw, rec_currency)
            discount_raw = _first_present(raw_line, ("had_discount", "discount", "isDiscounted"))
            had_discount = bool(discount_raw) and str(discount_raw).strip().casefold() not in {
                "0",
                "false",
                "no",
                "",
            }
            parsed_items.append((ref, name, qty_milli, gross, had_discount, gtin))

        if explicit_ref:
            external_ref = explicit_ref
        else:
            if occurred_on is None and occurred_at is None and not parsed_items:
                raise ValueError(
                    f"Receipt #{idx} missing transaction ID and identity fields "
                    "(date/timestamp/items)"
                )
            effective_total_minor = (
                total_override.amount_minor
                if total_override is not None
                else sum(item[3].amount_minor for item in parsed_items)
            )
            external_ref = _derive_receipt_ref(
                location_ref=location_ref,
                occurred_on=occurred_on,
                occurred_at=occurred_at,
                currency=rec_currency,
                total_minor=effective_total_minor,
                items=parsed_items,
            )

        out.append(
            _build_receipt_detail(
                external_ref=external_ref,
                location_ref=location_ref,
                occurred_on=occurred_on,
                occurred_at=occurred_at,
                currency=rec_currency,
                total_override=total_override,
                raw_items=parsed_items,
                fetched_at=fetched_at,
            )
        )

    return tuple(out)


def _parse_csv_receipts(
    raw_text: str,
    *,
    currency: str,
    tz: ZoneInfo,
    fetched_at: datetime,
) -> tuple[ProviderPurchaseDetail, ...]:
    reader = csv.DictReader(io.StringIO(raw_text))
    if not reader.fieldnames:
        raise ValueError("Receipt CSV has no header row")

    grouped: dict[
        str,
        tuple[
            str, date | None, datetime | None, list[tuple[str, str, int, Money, bool, Gtin | None]]
        ],
    ] = {}

    for row in reader:
        norm = {
            str(k).strip().casefold(): (v.strip() if isinstance(v, str) else "")
            for k, v in row.items()
            if k
        }
        ext_ref = str(
            _first_present(norm, ("external_ref", "receipt_id", "receipt_number", "transaction_id"))
            or ""
        ).strip()
        if not ext_ref:
            raise ValueError("Receipt CSV row missing external_ref / receipt_id")
        name = str(
            _first_present(norm, ("name", "item_name", "article_name", "description")) or ""
        ).strip()
        if not name:
            continue
        loc = _normalize_location(
            _first_present(norm, ("location_ref", "branch", "store_id", "store"))
        )
        occ_on, occ_at = _parse_occurred(
            _first_present(norm, ("occurred_at", "occurred_on", "date", "purchase_date")), tz=tz
        )
        gtin = _parse_gtin_or_none(_first_present(norm, ("gtin", "ean", "barcode")))
        ref = _stable_line_ref(_first_present(norm, ("ref", "sku", "article_number")), gtin, name)
        qty_milli = _to_milli(
            _first_present(norm, ("quantity", "qty", "count")), default_milli=1_000
        )
        gross = _to_money(
            _first_present(norm, ("gross", "amount", "total", "total_price", "price")), currency
        )
        disc_str = str(_first_present(norm, ("had_discount", "discount", "is_discounted")) or "")
        had_discount = disc_str.casefold() in {"1", "true", "yes", "ja"}

        if ext_ref not in grouped:
            grouped[ext_ref] = (loc, occ_on, occ_at, [])
        grouped[ext_ref][3].append((ref, name, qty_milli, gross, had_discount, gtin))

    return tuple(
        _build_receipt_detail(
            external_ref=ext_ref,
            location_ref=loc,
            occurred_on=occ_on,
            occurred_at=occ_at,
            currency=currency,
            total_override=None,
            raw_items=items,
            fetched_at=fetched_at,
        )
        for ext_ref, (loc, occ_on, occ_at, items) in grouped.items()
    )


def parse_receipt_bundle(
    raw_text: str,
    *,
    fmt: ReceiptFormat = "auto",
    currency: str = "NOK",
    tz: ZoneInfo,
    fetched_at: datetime,
) -> tuple[ProviderPurchaseDetail, ...]:
    """Parse an exported physical-store receipt bundle (Trumf/Rema/Coop JSON or CSV)."""
    stripped = raw_text.lstrip()
    if not stripped:
        raise ValueError("Receipt bundle is empty")
    if fmt == "csv" or (fmt == "auto" and not stripped.startswith(("{", "["))):
        return _parse_csv_receipts(raw_text, currency=currency, tz=tz, fetched_at=fetched_at)
    return _parse_json_receipts(raw_text, currency=currency, tz=tz, fetched_at=fetched_at)


class FileReceiptHistory:
    """In-memory History protocol adapter backed by parsed physical receipt bundles."""

    def __init__(
        self,
        receipts: Sequence[ProviderPurchaseDetail],
        *,
        clock: Clock,
    ) -> None:
        self._clock = clock
        self._receipts: dict[str, ProviderPurchaseDetail] = {r.external_ref: r for r in receipts}
        self._order: tuple[str, ...] = tuple(r.external_ref for r in receipts)

    async def list_purchases(
        self, *, since: date | None = None, max_pages: int = 50
    ) -> tuple[ProviderPurchaseSummary, ...]:
        _ = self._clock.now()
        if max_pages <= 0:
            return ()
        out: list[ProviderPurchaseSummary] = []
        for ext_ref in reversed(self._order):
            rec = self._receipts[ext_ref]
            if since is not None and rec.occurred_on is not None and rec.occurred_on < since:
                continue
            out.append(
                ProviderPurchaseSummary(
                    external_ref=rec.external_ref,
                    kind_hint=PurchaseKind.RECEIPT,
                    status=PurchaseStatus.SETTLED,
                    occurred_on=rec.occurred_on,
                    occurred_at=rec.occurred_at,
                    total=rec.total,
                    location_ref=rec.location_ref,
                )
            )
            if len(out) >= max_pages * 100:
                break
        return tuple(out)

    async def get_purchase(self, external_ref: str, /) -> ProviderPurchaseDetail | None:
        _ = self._clock.now()
        return self._receipts.get(external_ref)
