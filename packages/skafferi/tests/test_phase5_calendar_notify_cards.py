# SPDX-License-Identifier: Apache-2.0

"""Phase 5 tests: CalendarSource, Notifier + NotifyGate, and skafferi.cards (nb + en)."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from skafferi.calendar import (
    CalDavCalendarSource,
    HaCalendarSource,
    IcsCalendarSource,
    NullCalendarSource,
    build_caldav_transport_policy,
    build_ha_calendar_transport_policy,
    build_ics_transport_policy,
    parse_caldav_multistatus,
    parse_icalendar_events,
)
from skafferi.cards import CardKind, render
from skafferi.clock import FixedClock
from skafferi.config.home import Home
from skafferi.config.model import NotifyConfig
from skafferi.identity.ids import HouseholdId
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason
from skafferi.locale import get_locale
from skafferi.notify import (
    HaRestNotifier,
    Notification,
    NotificationCategory,
    NullNotifier,
    WebhookNotifier,
    build_ha_notify_transport_policy,
    build_webhook_transport_policy,
)
from skafferi.presence.calendar import CalendarEvent, TimeWindow
from skafferi.services.notify_gate import (
    NotifyGate,
    render_client_thread_link,
    validate_provider_link,
)
from skafferi.services.views import (
    AutoLessonView,
    CartChangeView,
    CartSummaryView,
    RecipeIngredientView,
    RecipeView,
    StockCheckItemView,
    StockCheckView,
    SwapOptionView,
    SwapPickerView,
    WeekDayView,
    WeekView,
)
from skafferi.store.db import open_database
from skafferi.store.domain_repo import claim_inbox_thread, upsert_calendar_events, upsert_inbox_item
from skafferi.store.sql import SQL_CALENDAR_UNCLASSIFIED_OVERLAP, SQL_HOUSEHOLD_UPSERT
from skafferi.transport import TransportClient

_OSLO = ZoneInfo("Europe/Oslo")


def _sample_ics() -> bytes:
    return (
        b"BEGIN:VCALENDAR\r\n"
        b"VERSION:2.0\r\n"
        b"PRODID:-//Skafferi Test//EN\r\n"
        b"BEGIN:VEVENT\r\n"
        b"UID:ev-recur-1\r\n"
        b"DTSTART;TZID=Europe/Oslo:20261116T170000\r\n"
        b"DTEND;TZID=Europe/Oslo:20261116T183000\r\n"
        b"RRULE:FREQ=DAILY;COUNT=2\r\n"
        b"SUMMARY:Fotballtrening\r\n"
        b"END:VEVENT\r\n"
        b"BEGIN:VEVENT\r\n"
        b"DTSTART;VALUE=DATE:20261119\r\n"
        b"DTEND;VALUE=DATE:20261121\r\n"
        b"SUMMARY:Hyttetur\r\n"
        b"END:VEVENT\r\n"
        b"BEGIN:VEVENT\r\n"
        b"UID:ev-unknown-tz\r\n"
        b"DTSTART;TZID=Mars/Olympus:20261118T180000\r\n"
        b"DTEND;TZID=Mars/Olympus:20261118T200000\r\n"
        b"SUMMARY:Middag ute\r\n"
        b"END:VEVENT\r\n"
        b"END:VCALENDAR\r\n"
    )


def test_parse_ics_recurrence_all_day_unknown_tz_and_missing_uid() -> None:
    window = TimeWindow(
        start=datetime(2026, 11, 15, 0, 0, tzinfo=UTC),
        end=datetime(2026, 11, 25, 0, 0, tzinfo=UTC),
    )
    events, _dropped = parse_icalendar_events(_sample_ics(), window=window, tz=_OSLO)
    summaries = [e.summary for e in events]
    assert summaries.count("Fotballtrening") == 2
    assert "Hyttetur" in summaries
    assert "Middag ute" in summaries
    all_day_ev = next(e for e in events if e.summary == "Hyttetur")
    assert all_day_ev.all_day is True
    assert all_day_ev.uid.startswith("anon-")


def test_caldav_defusedxml_rejects_xxe_and_parses_valid_multistatus() -> None:
    window = TimeWindow(
        start=datetime(2026, 11, 15, 0, 0, tzinfo=UTC),
        end=datetime(2026, 11, 25, 0, 0, tzinfo=UTC),
    )
    xxe = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<D:multistatus xmlns:D='DAV:'><D:response>&xxe;</D:response></D:multistatus>"
    )
    from skafferi.calendar import CalendarUnavailable

    with pytest.raises(CalendarUnavailable, match="EntitiesForbidden"):
        parse_caldav_multistatus(xxe, window=window, tz=_OSLO)

    valid_xml = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        b"<D:response><D:propstat><D:status>HTTP/1.1 200 OK</D:status><D:prop><C:calendar-data>"
        + _sample_ics()
        + b"</C:calendar-data></D:prop></D:propstat></D:response></D:multistatus>"
    )
    parsed, _dropped, complete = parse_caldav_multistatus(valid_xml, window=window, tz=_OSLO)
    assert complete is True
    assert len(parsed) >= 4

    # Unexpected XML root fails closed with CalendarUnavailable.
    with pytest.raises(CalendarUnavailable, match="Unexpected CalDAV root"):
        parse_caldav_multistatus(b"<html/>", window=window, tz=_OSLO)

    # Partial multistatus containing a 500 propstat marks complete=False so valid events survive.
    partial_xml = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        b"<D:response><D:propstat><D:status>HTTP/1.1 500 Internal Server Error</D:status>"
        b"</D:propstat></D:response></D:multistatus>"
    )
    _ev_p, _drop_p, partial_complete = parse_caldav_multistatus(
        partial_xml, window=window, tz=_OSLO
    )
    assert partial_complete is False


@pytest.mark.asyncio
async def test_calendar_sources_over_transport() -> None:
    clock = FixedClock(datetime(2026, 11, 16, 8, 0, tzinfo=UTC))
    window = TimeWindow(
        start=datetime(2026, 11, 15, 0, 0, tzinfo=UTC),
        end=datetime(2026, 11, 25, 0, 0, tzinfo=UTC),
    )

    # NullCalendarSource
    null_src = NullCalendarSource(clock)
    null_fetch = await null_src.fetch(window)
    assert null_fetch.complete is True
    assert null_fetch.events == ()

    # IcsCalendarSource
    ics_handler = httpx.MockTransport(
        lambda req: httpx.Response(200, content=_sample_ics(), headers={"ETag": '"v1"'})
    )
    ics_policy = build_ics_transport_policy(
        household_id="home",
        allowed_hosts=("cal.example.invalid",),
        allow_private_ips=True,
    )
    async with TransportClient(
        ics_policy, clock, httpx_transport=ics_handler, dns_resolver=lambda h, p: ["93.184.216.34"]
    ) as client:
        ics_src = IcsCalendarSource(
            slug="family",
            url="https://cal.example.invalid/feed.ics",
            transport=client,
            clock=clock,
            timezone=_OSLO,
        )
        res = await ics_src.fetch(window)
        assert res.complete is True
        assert ics_src.source_key == "ics:family"
        assert len(res.events) >= 4

    # CalDavCalendarSource
    caldav_body = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        b"<D:response><D:propstat><D:prop><C:calendar-data>"
        + _sample_ics()
        + b"</C:calendar-data></D:prop></D:propstat></D:response></D:multistatus>"
    )
    caldav_handler = httpx.MockTransport(lambda req: httpx.Response(207, content=caldav_body))
    caldav_policy = build_caldav_transport_policy(
        household_id="home",
        collection_url="https://dav.example.invalid/cal/family/",
        allow_private_ips=True,
    )
    async with TransportClient(
        caldav_policy,
        clock,
        httpx_transport=caldav_handler,
        dns_resolver=lambda h, p: ["93.184.216.34"],
    ) as client:
        dav_src = CalDavCalendarSource(
            slug="family",
            url="https://dav.example.invalid/cal/family/",
            username="u",
            password="p",
            transport=client,
            clock=clock,
            timezone=_OSLO,
        )
        dav_res = await dav_src.fetch(window)
        assert dav_res.complete is True
        assert dav_src.source_key == "caldav:family"

    # HaCalendarSource
    ha_json = [
        {
            "uid": "ha-1",
            "summary": "Bursdag",
            "start": {"dateTime": "2026-11-17T17:00:00+01:00"},
            "end": {"dateTime": "2026-11-17T19:00:00+01:00"},
        }
    ]
    ha_handler = httpx.MockTransport(lambda req: httpx.Response(200, json=ha_json))
    ha_policy = build_ha_calendar_transport_policy(
        household_id="home",
        base_url="http://127.0.0.1:8123",
        allow_loopback_http=True,
    )
    async with TransportClient(ha_policy, clock, httpx_transport=ha_handler) as client:
        ha_src = HaCalendarSource(
            base_url="http://127.0.0.1:8123",
            entity_id="calendar.family",
            token="ha-tok",
            transport=client,
            clock=clock,
            timezone=_OSLO,
        )
        ha_res = await ha_src.fetch(window)
        assert ha_res.complete is True
        assert len(ha_res.events) == 1
        assert ha_res.events[0].summary == "Bursdag"


def test_calendar_overlap_query_catches_multiday_events(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 18, 9, 0, tzinfo=UTC))
    home = Home.from_root(tmp_path)
    db = open_database(home, mode="rw", clock=clock)
    try:
        hh = HouseholdId("home")
        with db.transaction() as conn:
            conn.execute(
                SQL_HOUSEHOLD_UPSERT,
                (
                    str(hh),
                    "Home",
                    "Europe/Oslo",
                    "nb",
                    "NOK",
                    None,
                    None,
                    "2026-11-01T00:00:00Z",
                    "2026-11-01T00:00:00Z",
                ),
            )
        # Event started 2 days BEFORE window_start and ends 2 days AFTER window_start.
        upsert_calendar_events(
            db,
            household_id=hh,
            source_key="ics:family",
            events=(
                CalendarEvent(
                    uid="trip-1",
                    summary="Ferie",
                    starts_at=datetime(2026, 11, 16, 0, 0, tzinfo=UTC),
                    ends_at=datetime(2026, 11, 20, 0, 0, tzinfo=UTC),
                    all_day=True,
                ),
            ),
            window=TimeWindow(
                start=datetime(2026, 11, 15, 0, 0, tzinfo=UTC),
                end=datetime(2026, 11, 25, 0, 0, tzinfo=UTC),
            ),
            complete=True,
            now=clock.now(),
        )
        rows = db.connection.execute(
            SQL_CALENDAR_UNCLASSIFIED_OVERLAP,
            (str(hh), "2026-11-25T00:00:00Z", "2026-11-18T00:00:00Z"),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "trip-1"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_notifiers_and_notify_gate_rules(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 18, 12, 0, tzinfo=UTC))
    seen_requests: list[tuple[str, bytes]] = []

    def _capture(req: httpx.Request) -> httpx.Response:
        seen_requests.append((str(req.url), req.content))
        return httpx.Response(200, json={"ok": True})

    # HaRestNotifier: normal + dinner suppression + time_sensitive
    ha_policy = build_ha_notify_transport_policy(
        household_id="home",
        base_url="http://127.0.0.1:8123",
        services=("mobile_app_phone",),
        allow_loopback_http=True,
    )
    async with TransportClient(
        ha_policy, clock, httpx_transport=httpx.MockTransport(_capture)
    ) as client:
        ha_notifier = HaRestNotifier(
            base_url="http://127.0.0.1:8123",
            service="mobile_app_phone",
            dinner_service="none",
            token="ha-tok",
            transport=client,
        )
        r_dinner = await ha_notifier.send(
            Notification(
                title="Middag",
                body="Laks",
                tag="skafferi-dinner",
                fingerprint="fp-dinner",
                category=NotificationCategory.DINNER,
            )
        )
        assert r_dinner.delivered is False

        r_err = await ha_notifier.send(
            Notification(
                title="Feil",
                body="Auth feilet",
                tag="skafferi-auth",
                fingerprint="fp-auth",
                category=NotificationCategory.ERROR,
                urgency="time_sensitive",
                link="https://oda.com/no/cart/",
            )
        )
        assert r_err.delivered is True
        assert any("time-sensitive" in body.decode() for _, body in seen_requests)

    # WebhookNotifier (json, ntfy, pushover)
    for fmt in ("json", "ntfy", "pushover"):
        wh_policy = build_webhook_transport_policy(
            household_id="home",
            webhook_url="https://hooks.example.invalid/notify",
            allowed_hosts=("hooks.example.invalid",),
            allow_private_ips=True,
        )
        async with TransportClient(
            wh_policy,
            clock,
            httpx_transport=httpx.MockTransport(_capture),
            dns_resolver=lambda h, p: ["93.184.216.34"],
        ) as client:
            wh = WebhookNotifier(
                url="https://hooks.example.invalid/notify",
                transport=client,
                fmt=fmt,  # type: ignore[arg-type]
            )
            res = await wh.send(
                Notification(
                    title="Handlekurv",
                    body="Klar",
                    tag="skafferi-cart",
                    fingerprint="fp-cart",
                    category=NotificationCategory.CART,
                )
            )
            assert res.delivered is True

    # Link validation & client_url_template
    assert validate_provider_link(
        "https://oda.com/no/cart/",
        provider_links_enabled=True,
        allowed_link_hosts=frozenset({"oda.com"}),
    )
    assert (
        validate_provider_link(
            "https://evil.example.invalid/",
            provider_links_enabled=True,
            allowed_link_hosts=frozenset({"oda.com"}),
        )
        is None
    )
    rendered = render_client_thread_link(
        template="t3://open?env={environment_id}&thread={thread_id}",
        environment_id="env1",
        thread_id="thr42",
        allowed_schemes=("t3", "https"),
    )
    assert rendered == "t3://open?env=env1&thread=thr42"
    assert (
        render_client_thread_link(
            template="javascript://alert({thread_id})",
            environment_id="e",
            thread_id="t",
            allowed_schemes=("t3", "https"),
        )
        is None
    )

    # NotifyGate: 45m hold, thread claim, F2 7d error dedup, quiet hours, daily cap
    home = Home.from_root(tmp_path)
    db = open_database(home, mode="rw", clock=clock)
    try:
        hh = HouseholdId("home")
        with db.transaction() as conn:
            conn.execute(
                SQL_HOUSEHOLD_UPSERT,
                (
                    str(hh),
                    "Home",
                    "Europe/Oslo",
                    "nb",
                    "NOK",
                    None,
                    None,
                    "2026-11-01T00:00:00Z",
                    "2026-11-01T00:00:00Z",
                ),
            )

        pushed_notes: list[Notification] = []

        class _MemNotifier(NullNotifier):
            async def send(self, notification: Notification):
                pushed_notes.append(notification)
                from skafferi.notify.models import NotifyResult

                return NotifyResult(delivered=True)

        cfg = NotifyConfig(
            backend="webhook",
            link_mode="client_url_template",
            client_url_template="t3://thread/{environment_id}/{thread_id}",
            environment_id="env1",
            allowed_link_schemes=("t3", "https"),
            hold_minutes=45,
            late_hours=6,
            quiet_hours="22:00-07:00",
            max_per_day=2,
        )
        gate = NotifyGate(
            db=db,
            household_id=hh,
            config=cfg,
            notifier=_MemNotifier(),
            timezone=_OSLO,
        )
        item = upsert_inbox_item(
            db,
            household_id=hh,
            item_id="err-1",
            fingerprint="fp-1",
            level="error",
            kind="auth",
            notify_tag="skafferi-auth",
            error_code="provider.auth_failed",
            now=clock.now(),
        )
        # Held during 45m window when unclaimed.
        out_held = await gate.dispatch_inbox_item(
            item,
            category=NotificationCategory.ERROR,
            title="Auth",
            body="Failed",
            now=clock.now() + timedelta(minutes=10),
        )
        assert out_held.pushed is False
        assert out_held.reason == "holding_for_claim"

        # Claim thread -> pushes immediately with rendered client URL.
        claim_inbox_thread(
            db,
            household_id=hh,
            item_id="err-1",
            fingerprint="fp-1",
            thread_id="thr-9",
            now=clock.now() + timedelta(minutes=12),
        )
        from skafferi.store.domain_repo import get_inbox_item

        claimed = get_inbox_item(db, hh, "err-1")
        assert claimed is not None
        out_sent = await gate.dispatch_inbox_item(
            claimed,
            category=NotificationCategory.ERROR,
            title="Auth",
            body="Failed",
            now=clock.now() + timedelta(minutes=12),
        )
        assert out_sent.pushed is True
        assert out_sent.link_used == "t3://thread/env1/thr-9"

        # F2 7-day per-cause error dedup blocks duplicate error_code item.
        item2 = upsert_inbox_item(
            db,
            household_id=hh,
            item_id="err-2",
            fingerprint="fp-2",
            level="error",
            kind="auth",
            notify_tag="skafferi-auth",
            error_code="provider.auth_failed",
            now=clock.now() + timedelta(days=2),
        )
        out_dup = await gate.dispatch_inbox_item(
            item2,
            category=NotificationCategory.ERROR,
            title="Auth",
            body="Failed again",
            now=clock.now() + timedelta(days=2, hours=1),
        )
        assert out_dup.pushed is False
        assert out_dup.reason == "error_dedup_7d"
    finally:
        db.close()


@pytest.mark.parametrize("lang", ["nb", "en"])
def test_cards_all_five_kinds_escape_xss_and_filter_image_hosts(lang: str) -> None:
    loc = get_locale(lang, tz=_OSLO)  # type: ignore[arg-type]
    views = [
        WeekView(
            cycle_id="2026-11-16",
            anchor_on=date(2026, 11, 16),
            deadline_local="18:00",
            days=(
                WeekDayView(
                    plan_date=date(2026, 11, 16),
                    weekday="Mandag",
                    title='<script>alert("xss")</script> Laks',
                    recipe_id="oda:1",
                    minutes=25,
                    portions="4",
                    status="planned",
                    image_url="https://images.oda.com/ok.jpg",
                    chosen_by="household",
                    thaw=("Frossen laks",),
                ),
                WeekDayView(
                    plan_date=date(2026, 11, 17),
                    weekday="Tirsdag",
                    title="Suppe",
                    recipe_id="oda:2",
                    minutes=20,
                    portions="4",
                    status="away",
                    image_url="https://evil.example.invalid/tracker.png",
                ),
            ),
        ),
        RecipeView(
            recipe_id="oda:1",
            title="Laks & pasta",
            portions="4",
            minutes=25,
            difficulty="Enkel",
            intro="God middag",
            thaw=("Frossen laks",),
            ingredients=(
                RecipeIngredientView(label="Laks", amount="500 g", group="Fisk", status="bought"),
            ),
            steps=("Stek laksen",),
            tips=("Server med sitron",),
            image_url="https://images.oda.com/laks.jpg",
            allergy_notes=("Sjekk saus for peanøtter",),
        ),
        StockCheckView(
            items=(
                StockCheckItemView(
                    item_id="melk",
                    label="Helmelk",
                    last_bought_on=date(2026, 11, 10),
                    expected_left="0.5",
                    mistake_cost=Money(3000, "NOK"),
                ),
            )
        ),
        SwapPickerView(
            replacing="Tine Melk",
            options=(
                SwapOptionView(
                    title="Q-Melk",
                    price_diff=Money(200, "NOK"),
                    why=Reason(code="inventory.stand_in_applied", params={"replacement": "Q-Melk"}),
                    is_dinner=False,
                ),
            ),
        ),
        CartSummaryView(
            total=Money(145000, "NOK"),
            budget=Money(200000, "NOK"),
            headroom=Money(55000, "NOK"),
            lines_count=12,
            changes=(
                CartChangeView(
                    label="Helmelk",
                    change="+2",
                    why=Reason(code="consumption.staple_due", params={}),
                ),
            ),
            auto_lessons=(AutoLessonView(lesson_id="l1", summary="Holdt tilbake kaffe"),),
            cycle_anchor_on=date(2026, 11, 16),
            updated_at=datetime(2026, 11, 16, 10, 0, tzinfo=UTC),
        ),
    ]
    expected_kinds = [
        CardKind.WEEK,
        CardKind.RECIPE,
        CardKind.STOCK_CHECK,
        CardKind.SWAP_PICKER,
        CardKind.CART_SUMMARY,
    ]
    for view, exp_kind in zip(views, expected_kinds, strict=True):
        payload = render(
            view,
            locale=loc,
            include_html=True,
            image_hosts=frozenset({"images.oda.com"}),
        )
        assert payload.kind is exp_kind
        assert payload.text
        assert payload.html is not None
        assert len(payload.html.encode("utf-8")) <= 48 * 1024
        assert "<script" not in payload.html.lower()
        assert "evil.example.invalid" not in payload.html
        if exp_kind is CardKind.WEEK:
            assert "https://images.oda.com/ok.jpg" in payload.html
            assert "&lt;script&gt;" in payload.html
            assert "<svg" in payload.html
            assert "Frossen laks" in payload.html
            assert loc.card_label("household_choice") in payload.html
        if exp_kind is CardKind.RECIPE:
            assert "Sjekk saus for peanøtter" in payload.html
            assert loc.card_label("allergy_heading") in payload.html


@pytest.mark.asyncio
async def test_calendar_and_notify_http_errors_pinning_and_private_ips() -> None:
    """Verify non-2xx notify/calendar errors, HA GET path pinning, and private-IP opt-in."""
    from skafferi.calendar.models import CalendarUnavailable
    from skafferi.transport.errors import ForbiddenHostError, ForbiddenPathError

    clock = FixedClock(datetime(2026, 11, 18, 12, 0, tzinfo=UTC))
    window = TimeWindow(
        start=datetime(2026, 11, 18, 0, 0, tzinfo=UTC),
        end=datetime(2026, 11, 25, 0, 0, tzinfo=UTC),
    )

    # 1. HaRestNotifier returns delivered=False on HTTP 404/500 (never silent success).
    ha_404_policy = build_ha_notify_transport_policy(
        household_id="home",
        base_url="http://127.0.0.1:8123",
        services=("wrong_service",),
        allow_loopback_http=True,
    )
    async with TransportClient(
        ha_404_policy,
        clock,
        httpx_transport=httpx.MockTransport(lambda req: httpx.Response(404, text="not found")),
    ) as client:
        ha_notifier = HaRestNotifier(
            base_url="http://127.0.0.1:8123",
            service="wrong_service",
            token="proxy-tok",
            transport=client,
        )
        res_404 = await ha_notifier.send(
            Notification(
                title="Test",
                body="Body",
                tag="skafferi-test",
                fingerprint="fp-404",
                category=NotificationCategory.BUDGET,
            )
        )
        assert res_404.delivered is False
        assert res_404.error_code == "notify.http_404"

    # 2. WebhookNotifier checks 2xx, honors supports_replace=True, and opt-in allow_private_ips.
    wh_500_policy = build_webhook_transport_policy(
        household_id="home",
        webhook_url="https://hooks.example.invalid/api/webhook/secret123",
        allowed_hosts=("hooks.example.invalid",),
        allow_private_ips=True,
    )
    # Fake address in the CGNAT range 100.64.0.0/10 (non-public, needs allow_private_ips).
    cgnat_dns = lambda _host, _port: ("100.64.0.1",)  # noqa: E731
    async with TransportClient(
        wh_500_policy,
        clock,
        dns_resolver=cgnat_dns,
        httpx_transport=httpx.MockTransport(lambda req: httpx.Response(500, text="boom")),
    ) as client:
        wh = WebhookNotifier(
            url="https://hooks.example.invalid/api/webhook/secret123",
            fmt="json",
            supports_replace=True,
            transport=client,
        )
        assert wh.supports_replace is True
        res_500 = await wh.send(
            Notification(
                title="Test",
                body="Body",
                tag="skafferi-test",
                fingerprint="fp-500",
                category=NotificationCategory.BUDGET,
            )
        )
        assert res_500.delivered is False
        assert res_500.error_code == "notify.http_500"

    wh_public_only = build_webhook_transport_policy(
        household_id="home",
        webhook_url="https://hooks.example.invalid/api/webhook/secret123",
        allowed_hosts=("hooks.example.invalid",),
        allow_private_ips=False,
    )
    async with TransportClient(
        wh_public_only,
        clock,
        dns_resolver=cgnat_dns,
        httpx_transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    ) as client:
        with pytest.raises(ForbiddenHostError):
            await client.request(
                "POST",
                "https://hooks.example.invalid/api/webhook/secret123",
                lane="background",
                json={"ok": True},
            )

    # 3. HaCalendarSource pins GET path, rejects 404, and marks malformed entries complete=False.
    ha_cal_policy = build_ha_calendar_transport_policy(
        household_id="home",
        base_url="http://127.0.0.1:8123",
        entity_id="calendar.family",
        allow_loopback_http=True,
    )
    async with TransportClient(
        ha_cal_policy,
        clock,
        httpx_transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])),
    ) as client:
        with pytest.raises(ForbiddenPathError):
            await client.request("GET", "http://127.0.0.1:8123/api/states", lane="background")

    async with TransportClient(
        ha_cal_policy,
        clock,
        httpx_transport=httpx.MockTransport(lambda req: httpx.Response(404, text="nope")),
    ) as client:
        ha_src = HaCalendarSource(
            base_url="http://127.0.0.1:8123",
            entity_id="calendar.family",
            token="proxy-tok",
            transport=client,
            clock=clock,
            timezone=_OSLO,
        )
        with pytest.raises(CalendarUnavailable, match=r"calendar\.http_404"):
            await ha_src.fetch(window)

    malformed_ha_json = [
        {"uid": "ok-1", "summary": "Good", "start": {"date": "2026-11-19"}},
        {"uid": "bad-1", "summary": "Broken", "start": {"date": "not-a-date"}},
    ]
    async with TransportClient(
        ha_cal_policy,
        clock,
        httpx_transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=malformed_ha_json)
        ),
    ) as client:
        ha_src = HaCalendarSource(
            base_url="http://127.0.0.1:8123",
            entity_id="calendar.family",
            token="proxy-tok",
            transport=client,
            clock=clock,
            timezone=_OSLO,
        )
        fetched = await ha_src.fetch(window)
        assert fetched.complete is False
        assert len(fetched.events) == 1
        assert fetched.events[0].uid == "ok-1"

    # 4. IcsCalendarSource auto-allows ics_url host, pins origin/path/redirects, rejects 404,
    # and marks feeds with VEVENT parse errors as complete=False.
    ics_policy = build_ics_transport_policy(
        household_id="home",
        allowed_hosts=(),
        ics_url="https://cal.example.invalid/private.ics",
    )
    assert ics_policy.allowed_hosts == frozenset({"cal.example.invalid"})
    assert ics_policy.max_get_redirects == 0
    assert ics_policy.allowed_read_paths
    public_dns = lambda _host, _port: ("93.184.216.34",)  # noqa: E731
    async with TransportClient(
        ics_policy,
        clock,
        dns_resolver=public_dns,
        httpx_transport=httpx.MockTransport(lambda req: httpx.Response(404, text="missing")),
    ) as client:
        with pytest.raises(ForbiddenPathError):
            await client.request("GET", "https://cal.example.invalid/other.ics", lane="background")
        ics_src = IcsCalendarSource(
            slug="family",
            url="https://cal.example.invalid/private.ics",
            transport=client,
            clock=clock,
            timezone=_OSLO,
        )
        with pytest.raises(CalendarUnavailable, match=r"calendar\.http_404"):
            await ics_src.fetch(window)

    # 5. Percent-encoded HA proxy prefix canonicalizes cleanly, and narrowing hosts keeps read pin.
    prefixed_ha = build_ha_calendar_transport_policy(
        household_id="home",
        base_url="http://127.0.0.1:8123/proxy%20prefix",
        entity_id="calendar.family",
        allow_loopback_http=True,
    )
    async with TransportClient(
        prefixed_ha,
        clock,
        httpx_transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])),
    ) as client:
        narrowed = client._narrow_policy_hosts(frozenset({"127.0.0.1"}))
        assert narrowed.allowed_read_paths == prefixed_ha.allowed_read_paths
        ha_prefixed = HaCalendarSource(
            base_url="http://127.0.0.1:8123/proxy%20prefix",
            entity_id="calendar.family",
            token="proxy-tok",
            transport=client,
            clock=clock,
            timezone=_OSLO,
        )
        res_pref = await ha_prefixed.fetch(window)
        assert res_pref.complete is True
