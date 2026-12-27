# SPDX-License-Identifier: Apache-2.0

"""Contract test: every domain REASON_CODES entry renders in both nb and en locales."""

from datetime import UTC, date, datetime

import pytest

from skafferi import (
    cart_sync,
    composer,
    consumption,
    identity,
    inventory,
    learning,
    meals,
    presence,
    replay,
)
from skafferi.identity.money import Money
from skafferi.identity.quantity import Dimension, Measure, Quantity
from skafferi.identity.reason import Reason
from skafferi.locale import get_locale
from skafferi.locale.en import SUPPORTED_REASON_CODES_EN
from skafferi.locale.nb import SUPPORTED_REASON_CODES_NB

_DOMAIN_MODULES = (
    identity,
    presence,
    consumption,
    inventory,
    meals,
    composer,
    cart_sync,
    learning,
    replay,
)


def _all_reason_codes() -> set[str]:
    codes: set[str] = set()
    for mod in _DOMAIN_MODULES:
        codes.update(mod.REASON_CODES)
    return codes


def test_all_domain_reason_codes_registered_in_both_locales() -> None:
    all_codes = _all_reason_codes()
    assert len(all_codes) >= 75
    missing_nb = sorted(all_codes - SUPPORTED_REASON_CODES_NB)
    missing_en = sorted(all_codes - SUPPORTED_REASON_CODES_EN)
    assert not missing_nb, f"Missing nb templates: {missing_nb}"
    assert not missing_en, f"Missing en templates: {missing_en}"


_SAMPLE_PARAMS = {
    "allergen": "peanuts",
    "rule": "uten peanøtter",
    "moved_to": "ny-installasjon",
    "text": "historisk tekst",
    "headcount": 4,
    "cap": 2,
    "needed": 30,
    "minimum": 1,
    "replacement": "Alternativ melk",
    "dinner": "Fiskesuppe",
    "ingredient": "torsk",
    "resolved": "Gulost",
    "spoken": "Norvegia",
    "household_spend": Money(120000, "NOK"),
    "target": Money(200000, "NOK"),
    "ceiling": Money(250000, "NOK"),
    "priced_share_pct": 85,
    "item": "Helmelk",
    "original": "Lettmelk",
    "total": Money(260000, "NOK"),
    "max_qty": 12,
    "quantity": 2,
    "summary": "Unngå sterk chili",
}


@pytest.mark.parametrize("code", sorted(_all_reason_codes()))
def test_every_reason_code_renders_cleanly(code: str) -> None:
    nb = get_locale("nb")
    en = get_locale("en")
    reason = Reason(code=code, params=_SAMPLE_PARAMS)
    out_nb = nb.render_reason(reason)
    out_en = en.render_reason(reason)
    assert out_nb.strip()
    assert out_en.strip()
    assert "{" not in out_nb
    assert "{" not in out_en


def test_render_reason_rejects_missing_params_and_unconfigured_datetime() -> None:
    nb = get_locale("nb")
    en = get_locale("en")
    with pytest.raises(KeyError, match="total"):
        nb.render_reason(Reason(code="cart_sync.ceiling_exceeded", params={}))
    with pytest.raises(KeyError, match="ceiling"):
        en.render_reason(
            Reason(code="cart_sync.ceiling_exceeded", params={"total": Money(100, "NOK")})
        )
    with pytest.raises(ValueError, match="timezone"):
        nb.render_reason(
            Reason(
                code="legacy.v1_text",
                params={"text": datetime(2026, 12, 18, 19, 0, tzinfo=UTC)},
            )
        )
    from zoneinfo import ZoneInfo

    nb_oslo = get_locale("nb", tz=ZoneInfo("Europe/Oslo"))
    en_oslo = get_locale("en", tz=ZoneInfo("Europe/Oslo"))
    rendered_nb = nb_oslo.render_reason(
        Reason(
            code="legacy.v1_text",
            params={"text": datetime(2026, 12, 18, 19, 0, tzinfo=UTC)},
        )
    )
    rendered_en = en_oslo.render_reason(
        Reason(
            code="legacy.v1_text",
            params={"text": datetime(2026, 12, 18, 19, 0, tzinfo=UTC)},
        )
    )
    assert rendered_nb == "kl. 20:00"
    assert rendered_en == "20:00"


def test_locale_formatting_conventions() -> None:
    nb = get_locale("nb")
    en = get_locale("en")
    assert nb.format_money(Money(231000, "NOK")) == "2\u00a0310 kr"
    assert nb.format_money(Money(231050, "NOK")) == "2\u00a0310,50 kr"
    assert en.format_money(Money(231000, "NOK")) == "NOK 2,310"
    assert en.format_money(Money(231050, "NOK")) == "NOK 2,310.50"

    assert nb.format_measure(Measure(Dimension.VOLUME, 1_500_000)) == "1,5 l"
    assert en.format_measure(Measure(Dimension.VOLUME, 1_500_000)) == "1.5 L"
    assert nb.format_measure(Measure(Dimension.VOLUME, 330_000)) == "330 ml"
    assert en.format_measure(Measure(Dimension.VOLUME, 330_000)) == "330 mL"
    assert nb.format_measure(Measure(Dimension.MASS, 400_000)) == "400 g"
    assert en.format_measure(Measure(Dimension.MASS, 400_000)) == "400 g"
    assert nb.format_quantity(Quantity(Dimension.MASS, 600_000, "pk", pack_count=4)) == "4 x 150 g"
    assert (
        nb.format_quantity(Quantity(Dimension.COUNT, 1_000, "pk", pack_count=3)) == "3 x 0,33 stk"
    )
    assert (
        en.format_quantity(Quantity(Dimension.COUNT, 1_000, "pk", pack_count=3)) == "3 x 0.33 pcs"
    )

    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Oslo")
    instant = datetime(2026, 12, 18, 19, 0, tzinfo=UTC)
    assert nb.format_local_time(instant, tz) == "kl. 20:00"
    assert en.format_local_time(instant, tz) == "20:00"
    assert nb.format_date(date(2026, 12, 18)) == "18. desember 2026"
    assert en.format_date(date(2026, 12, 18)) == "18 December 2026"
    assert nb.card_label("items_count", count=1) == "1 vare"
    assert nb.card_label("items_count", count=2) == "2 varer"
    assert en.card_label("items_count", count=1) == "1 item"
    assert en.card_label("items_count", count=2) == "2 items"
