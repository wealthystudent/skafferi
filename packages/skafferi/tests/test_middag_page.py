# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the read-only Middag page builder and CLI command.

All data is synthetic.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from skafferi.app import main as run_cli
from skafferi.app import open_services
from skafferi.cards.middag_page import (
    MiddagPageTooLargeError,
    build_middag_data,
    build_middag_page,
    content_hash,
    render_middag_page,
)
from skafferi.cli import EXIT_OK
from skafferi.clock import FixedClock
from skafferi.config.home import Home, init_home
from skafferi.config.write import write_starter_config
from skafferi.identity.ids import HouseholdId
from skafferi.identity.taxonomy import CategoryMapping, Dept, Storage
from skafferi.store.cart_repo import upsert_sku_record
from skafferi.store.domain_repo import (
    list_active_members,
    upsert_dinner_plan_row,
    upsert_household_member,
    upsert_recipe,
)
from skafferi.store.recipe_cards import insert_card_version

# Monday 2026-12-28 08:00 Oslo (+01:00) -> 07:00 UTC. ISO week 53.
_NOW = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)
_TODAY = date(2026, 12, 28)


def _sample_card(title: str = "Rekepasta", *, plain: bool = False) -> dict[str, object]:
    body: dict[str, object] = {
        "title": title,
        "lead": "Rask hverdagspasta med reker & sitron.",
        "minutes": 25,
        "portions": 4,
        "groups": [
            {
                "name": "Pasta",
                "items": [
                    {"id": "reker", "name": "reker", "amount": 400, "unit": "g"},
                    {"id": "pasta", "name": "spaghetti", "amount": 350, "unit": "g"},
                ],
            }
        ],
        "steps": [
            {"text": "Kok [[pasta]] al dente.", "minutes": 9},
            {"text": "Stek [[reker]] raskt og vend sammen.", "tip": "Ikke overstek."},
        ],
    }
    if plain:
        body["plain"] = True
    return body


def _make_home(tmp_path: Path) -> Home:
    home = Home.from_root(tmp_path / "skafferi-home")
    init_home(home)
    write_starter_config(home)
    return home


def _extract_data_json(page: str) -> tuple[str, dict[str, object]]:
    m = re.search(
        r'<script type="application/json" id="middag-data">(.*?)</script>',
        page,
        re.DOTALL,
    )
    assert m is not None, "middag-data script block missing"
    raw = m.group(1)
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return raw, parsed


def test_middag_page_escaping_and_script_safety() -> None:
    payload: dict[str, object] = {
        "generated_at": "2026-12-28T08:00:00+01:00",
        "week_label": "Uke 53",
        "days": [
            {
                "date": "2026-12-28",
                "title": "Fisk & <script>alert(1)</script>",
                "minutes": 20,
                "note": "tin: reker & blåskjell",
                "card": "own:fisk@3",
            }
        ],
        "cards": {
            "own:fisk@3": (
                "<!doctype html><html><head></head><body>"
                "<script>var x = 1 < 2 && 3 > 1;</script></body></html>"
            )
        },
    }

    page = render_middag_page(payload, today=_TODAY)
    raw_json, parsed = _extract_data_json(page)

    assert "</script>" not in raw_json
    assert "<" not in raw_json
    assert ">" not in raw_json
    assert "&" not in raw_json
    assert "\\u003c/script\\u003e" in raw_json
    assert "\\u0026" in raw_json
    assert parsed["days"][0]["title"] == "Fisk & <script>alert(1)</script>"  # type: ignore[index]


def test_middag_page_size_limit_drops_oldest_past_cards_first() -> None:
    big_card = "<!doctype html><html><body>" + ("x" * 12_000) + "</body></html>"
    payload: dict[str, object] = {
        "generated_at": "2026-12-28T08:00:00+01:00",
        "week_label": "Uke 53",
        "days": [
            {"date": "2026-12-25", "title": "Gammel 1", "card": "old1"},
            {"date": "2026-12-26", "title": "Gammel 2", "card": "old2"},
            {"date": "2026-12-28", "title": "I dag", "card": "today"},
            {"date": "2026-12-29", "title": "I morgen", "card": "tomorrow"},
        ],
        "cards": {
            "old1": big_card,
            "old2": big_card,
            "today": big_card,
            "tomorrow": big_card,
        },
    }

    full_size = len(render_middag_page(payload, today=_TODAY).encode("utf-8"))
    # Tight limit that forces dropping old1 (and maybe old2), but fits today + tomorrow.
    limit = full_size - 10_000
    pruned = render_middag_page(payload, today=_TODAY, max_bytes=limit)
    assert len(pruned.encode("utf-8")) <= limit

    _, parsed = _extract_data_json(pruned)
    days_by_date = {d["date"]: d for d in parsed["days"]}  # type: ignore[attr-defined]
    cards = parsed["cards"]
    assert isinstance(cards, dict)

    assert "card" not in days_by_date["2026-12-25"]
    assert "old1" not in cards
    assert days_by_date["2026-12-28"]["card"] == "today"
    assert days_by_date["2026-12-29"]["card"] == "tomorrow"
    assert "today" in cards
    assert "tomorrow" in cards

    # Even dropping all past-day cards cannot fit under a tiny limit -> raises.
    with pytest.raises(MiddagPageTooLargeError):
        render_middag_page(payload, today=_TODAY, max_bytes=15_000)


def test_middag_page_stable_hash_ignores_generated_at() -> None:
    base: dict[str, object] = {
        "generated_at": "2026-12-28T08:00:00+01:00",
        "week_label": "Uke 53",
        "days": [{"date": "2026-12-28", "title": "Suppe", "minutes": 30}],
        "cards": {},
    }
    later = {**base, "generated_at": "2026-12-28T19:45:12+01:00"}
    changed = {
        **base,
        "days": [{"date": "2026-12-28", "title": "Linsesuppe", "minutes": 30}],
    }

    p1 = render_middag_page(base, today=_TODAY)
    p2 = render_middag_page(later, today=_TODAY)
    p3 = render_middag_page(changed, today=_TODAY)

    assert content_hash(p1) == content_hash(p2)
    assert content_hash(p1) != content_hash(p3)


def test_middag_page_builder_readonly_cards_notes_and_privacy(tmp_path: Path) -> None:
    home = _make_home(tmp_path)
    clock = FixedClock(_NOW)

    with open_services(home, mode="rw", clock=clock) as s:
        hh: HouseholdId = s.guards.household_id
        # Insert realistic household member names that MUST NEVER appear in the output.
        upsert_household_member(
            s.db,
            household_id=hh,
            member_id="mem_ola",
            label="Ola Nordmann",
            role="adult",
            diet=(),
            birth_year=None,
            portion_factor=1.0,
            source="stated",
            now=_NOW,
        )
        upsert_household_member(
            s.db,
            household_id=hh,
            member_id="mem_kari",
            label="Kari Eksempel",
            role="adult",
            diet=(),
            birth_year=None,
            portion_factor=1.0,
            source="stated",
            now=_NOW,
        )

        # Frozen SKU for thaw reminder on today's dinner.
        frozen_sku = upsert_sku_record(
            s.db,
            store_key=s.cart._store_key,
            ref="9001",
            name="Rå reker, uten skall",
            brand=None,
            gtin=None,
            gtin_restricted=False,
            mapping=CategoryMapping(Dept.FISH, Storage.FROZEN, "explicit", "fish", "Fish"),
            generic_name="reker",
            is_organic=False,
            quantity=None,
            image_url=None,
            on=_TODAY,
            now=_NOW,
        )

        # Recipes:
        # - own:reker -> polished card
        # - own:suppe -> no card written at all
        # - own:plain -> only a plain card (must be omitted!)
        # - own:gammel -> older than 6 days (must be excluded from window!)
        upsert_recipe(
            s.db,
            household_id=hh,
            recipe_id="own:reker",
            source="own",
            title="Rekepasta",
            ingredients=[{"name": "Reker", "sku_id": int(frozen_sku.sku_id)}],
            prep_minutes=20,
            now=_NOW,
        )
        insert_card_version(
            s.db,
            hh,
            "own:reker",
            body=_sample_card("Rekepasta"),
            portions=4.0,
            model="claude-opus-5-5",
            needs_rewrite=False,
            now=_NOW,
        )

        upsert_recipe(
            s.db,
            household_id=hh,
            recipe_id="own:suppe",
            source="own",
            title="Tomatsuppe",
            ingredients=[],
            prep_minutes=30,
            now=_NOW,
        )

        upsert_recipe(
            s.db,
            household_id=hh,
            recipe_id="own:plain",
            source="own",
            title="Plain rett",
            ingredients=[],
            prep_minutes=15,
            now=_NOW,
        )
        insert_card_version(
            s.db,
            hh,
            "own:plain",
            body=_sample_card("Plain rett", plain=True),
            portions=4.0,
            model=None,
            needs_rewrite=True,
            now=_NOW,
        )

        upsert_recipe(
            s.db,
            household_id=hh,
            recipe_id="own:gammel",
            source="own",
            title="Altfor gammel middag",
            ingredients=[],
            prep_minutes=20,
            now=_NOW,
        )

        # Plan rows:
        # -7 days (outside 6-day past window)
        upsert_dinner_plan_row(
            s.db,
            household_id=hh,
            plan_date=_TODAY - timedelta(days=7),
            cycle_anchor_on=_TODAY - timedelta(days=7),
            recipe_id="own:gammel",
            status="cooked",
            portions=None,
            chosen_by=None,
            now=_NOW,
        )
        # today (polished card + frozen SKU thaw)
        upsert_dinner_plan_row(
            s.db,
            household_id=hh,
            plan_date=_TODAY,
            cycle_anchor_on=_TODAY,
            recipe_id="own:reker",
            status="accepted",
            portions=3.0,
            chosen_by="household",
            now=_NOW,
        )
        # +1 day (no written card + leftover note)
        upsert_dinner_plan_row(
            s.db,
            household_id=hh,
            plan_date=_TODAY + timedelta(days=1),
            cycle_anchor_on=_TODAY,
            recipe_id="own:suppe",
            status="accepted",
            portions=None,
            chosen_by=None,
            rationale={"leftover": True},
            now=_NOW,
        )
        # +2 days (only plain card -> must omit card)
        upsert_dinner_plan_row(
            s.db,
            household_id=hh,
            plan_date=_TODAY + timedelta(days=2),
            cycle_anchor_on=_TODAY,
            recipe_id="own:plain",
            status="accepted",
            portions=None,
            chosen_by=None,
            now=_NOW,
        )
        # +3 days (skipped evening)
        upsert_dinner_plan_row(
            s.db,
            household_id=hh,
            plan_date=_TODAY + timedelta(days=3),
            cycle_anchor_on=_TODAY,
            recipe_id=None,
            status="skipped",
            portions=None,
            chosen_by=None,
            now=_NOW,
        )

    # Now open strictly read-only and build the page!
    with open_services(home, mode="ro", clock=clock) as s_ro:
        data = build_middag_data(s_ro)
        page = build_middag_page(s_ro)
        queue_counts = s_ro.recipes.queue_counts()
        members = list_active_members(s_ro.db, s_ro.guards.household_id)

    # Never enqueues any polish job.
    assert queue_counts == {}

    assert data["week_label"] == "Uke 53"
    assert str(data["generated_at"]).endswith("+01:00")

    _, parsed = _extract_data_json(page)
    days_by_date = {d["date"]: d for d in parsed["days"]}  # type: ignore[attr-defined]
    cards = parsed["cards"]
    assert isinstance(cards, dict)

    # Past > 6 days excluded.
    assert (_TODAY - timedelta(days=7)).isoformat() not in days_by_date

    # Today has polished card, card minutes (25), and thaw note.
    today_row = days_by_date[_TODAY.isoformat()]
    assert today_row["title"] == "Rekepasta"
    assert today_row["minutes"] == 25
    assert today_row["note"] == "tin: Rå reker"
    assert today_row["card"] == "own:reker@3"
    assert "own:reker@3" in cards
    assert "300 g" in cards["own:reker@3"]

    # Tomorrow has no written card -> card omitted, leftover note present.
    t1 = days_by_date[(_TODAY + timedelta(days=1)).isoformat()]
    assert "card" not in t1
    assert t1["note"] == "rester"

    # Plain card -> omitted.
    t2 = days_by_date[(_TODAY + timedelta(days=2)).isoformat()]
    assert "card" not in t2

    # Skipped evening -> "Ingen middag" + "hoppet over".
    t3 = days_by_date[(_TODAY + timedelta(days=3)).isoformat()]
    assert t3["title"] == "Ingen middag"
    assert t3["note"] == "hoppet over"
    assert "card" not in t3

    # Privacy check: no household member name or ID from DB may appear in the page.
    lower_page = page.lower()
    assert len(members) >= 2
    for m in members:
        label = str(m.get("label") or "").strip()
        member_id = str(m.get("member_id") or "").strip()
        if label:
            assert label.lower() not in lower_page
            for part in label.split():
                if len(part) >= 3:
                    assert part.lower() not in lower_page
        if member_id:
            assert member_id.lower() not in lower_page


def test_cli_card_middag_page(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = _make_home(tmp_path)
    with open_services(home, mode="rw", clock=FixedClock(_NOW)):
        pass
    rc = run_cli(["--home", str(home.root), "card", "middag-page"], clock=FixedClock(_NOW))
    assert rc == EXIT_OK
    out = capsys.readouterr().out
    assert "<!doctype html>" in out
    assert 'id="middag-data"' in out
    _, parsed = _extract_data_json(out)
    assert "generated_at" in parsed
    assert "week_label" in parsed
    assert isinstance(parsed["days"], list)
    assert isinstance(parsed["cards"], dict)
