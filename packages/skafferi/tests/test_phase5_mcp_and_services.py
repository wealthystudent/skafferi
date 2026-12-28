# SPDX-License-Identifier: Apache-2.0

"""Phase 5 tests: Hardened MCP server, scopes, idempotency, rate limit, HTTP guard, remote."""

from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from skafferi.app import open_services
from skafferi.clock import FixedClock
from skafferi.config.home import Home, init_home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity.allergens import Eu14Allergen
from skafferi.identity.ids import HouseholdId, StoreKey
from skafferi.identity.taxonomy import CategoryMapping, Dept, Storage
from skafferi.mcp import (
    ALL_SCOPES,
    BUILTIN_PROMPTS,
    MAX_HTTP_BODY_BYTES,
    TOOL_REGISTRY,
    McpRuntime,
    PromptStore,
    build_mcp_http_app,
    build_tombstone_app,
    forward_jsonrpc_line,
    load_remote_token_file,
    scrub_pii,
    tools_for_scope,
    validate_oauth_settings,
    validate_remote_url,
)
from skafferi.store.cart_repo import upsert_sku_record
from skafferi.store.domain_repo import (
    create_question,
    insert_learned_lesson,
    list_unshown_lessons,
    upsert_dinner_plan_row,
    upsert_household_member,
    upsert_household_rule,
    upsert_recipe,
)
from skafferi.store.ops import create_api_token, revoke_api_token
from skafferi.transport import BudgetQuota, TransportClient, TransportPolicy


def _make_home(tmp_path: Path, clock: FixedClock) -> Home:
    home = Home.from_root(tmp_path)
    init_home(home)
    write_starter_config(home, store="fixture")
    update_limits(home.config_toml, max_cart_amount="5000.00")
    with open_services(home, "rw", clock=clock):
        pass
    return home


def test_mcp_tool_scopes_are_canonical_v2_and_alphabetically_sorted() -> None:
    # Exact canonical v2 tool sets per Spec 04 §5.1-§5.2.
    read_names = [t.name for t in tools_for_scope("mcp_read")]
    assert read_names == sorted(read_names)
    assert len(read_names) == 12
    assert all(not t.mutating for t in tools_for_scope("mcp_read"))

    default_names = [t.name for t in tools_for_scope("mcp_default")]
    assert default_names == sorted(default_names)
    assert len(default_names) == 20
    assert default_names == [
        "add_missing_to_cart",
        "answer_question",
        "build_cart",
        "change_recipe",
        "edit_dinner",
        "explain_cart",
        "get_card",
        "get_cart",
        "get_dinners",
        "get_situation",
        "list_slots",
        "record_household_rule",
        "save_own_dinner",
        "search_products",
        "search_recipes",
        "set_cart_item",
        "show_recipe",
        "sync_cart",
        "update_pantry",
        "write_recipe",
    ]

    plan_names = [t.name for t in tools_for_scope("mcp_plan")]
    assert plan_names == sorted(plan_names)
    assert len(plan_names) == 19

    retro_names = [t.name for t in tools_for_scope("mcp_retro")]
    assert retro_names == sorted(retro_names)
    assert len(retro_names) == 9
    # Spec 04 §5.2: retro has ZERO cart, store, dinner, or push tools.
    for forbidden in ("get_cart", "build_cart", "sync_cart", "set_cart_item", "plan_dinners"):
        assert forbidden not in retro_names

    # Zero legacy v1 aliases or privileged CLI surfaces across ALL scopes.
    for scope in ALL_SCOPES:
        names = {t.name for t in tools_for_scope(scope)}
        for banned in (
            "tell",
            "amend_order",
            "remove_from_order",
            "set_limits",
            "kill",
            "trust_sku",
            "relax_rule",
            "create_token",
            "checkout",
        ):
            assert banned not in names
    assert "get_card" in TOOL_REGISTRY
    assert TOOL_REGISTRY["get_card"].mutating is False


@pytest.mark.asyncio
async def test_mcp_safety_boundaries_idempotency_rate_limit_and_scrubbing(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _make_home(tmp_path, clock)

    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        # Seed household member (for PII scrubbing), SKU, recipe, question, hard rule, and lesson.
        upsert_household_member(
            services.db,
            household_id=hh,
            member_id="m1",
            role="adult",
            diet=(),
            label="Kristoffer",
            birth_year=None,
            portion_factor=1.0,
            source="stated",
            now=clock.now(),
        )
        sku = upsert_sku_record(
            services.db,
            store_key=StoreKey("fixture"),
            ref="101",
            name="Tine Helmelk 1L",
            brand="Tine",
            gtin=None,
            gtin_restricted=False,
            mapping=CategoryMapping(
                dept=Dept.DAIRY,
                storage=Storage.CHILLED,
                storage_confidence="explicit",
                primary_leaf_key="dairy",
                primary_leaf_label="Meieri",
            ),
            generic_name="melk",
            is_organic=False,
            quantity=None,
            image_url=None,
            on=date(2026, 11, 16),
            now=clock.now(),
        )
        upsert_recipe(
            services.db,
            household_id=hh,
            recipe_id="own:r1",
            source="own",
            title="Laks",
            ingredients=[{"sku_id": int(sku.sku_id), "name": sku.name}],
            now=clock.now(),
        )
        upsert_dinner_plan_row(
            services.db,
            household_id=hh,
            plan_date=date(2026, 11, 16),
            cycle_anchor_on=date(2026, 11, 16),
            recipe_id="own:r1",
            status="accepted",
            portions=4.0,
            chosen_by="household",
            now=clock.now(),
        )
        upsert_household_rule(
            services.db,
            household_id=hh,
            rule_id="allergy-peanuts",
            kind="exclude",
            pattern="peanuts",
            match_on="eu14",
            eu14_code=Eu14Allergen.PEANUTS,
            severity="hard",
            allow_may_contain=False,
            source="stated",
            now=clock.now(),
        )
        insert_learned_lesson(
            services.db,
            household_id=hh,
            lesson_id="les-1",
            kind="human_managed",
            target_table="product_policy",
            target_key="kaffe",
            summary_reason_code="learning.lesson_filed",
            summary_params={},
            summary_text="Kaffe styres selv",
            evidence={},
            prior_state={},
            now=clock.now(),
        )
        q = create_question(
            services.db,
            household_id=hh,
            subject="allergen:peanuts",
            question_text="Er dette trygt for nøtteallergi?",
            currency="NOK",
            options=("ja", "nei"),
            expected_value_minor=5000,
            now=clock.now(),
        )

        runtime = McpRuntime(services)

        # 1. MCP cannot close or relax a hard allergen rule.
        res_relax = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:t1",
            token_id="t1",
            tool_name="record_household_rule",
            arguments={
                "statement_type": "rule",
                "rule_id": "allergy-peanuts",
                "pattern": "peanuts",
                "match_on": "eu14",
                "eu14_code": "peanuts",
                "severity": "hard",
                "close": True,
            },
        )
        assert res_relax.is_error is True
        assert "safety.local_cli_required" in str(res_relax.structured_content)

        # 2. answer_question over MCP never grants allergen trust; returns CLI instructions.
        res_ans = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:t1",
            token_id="t1",
            tool_name="answer_question",
            arguments={"question_id": q.question_id, "answer": "ja, helt trygt"},
        )
        assert res_ans.is_error is True
        assert "safety.local_cli_required" in str(res_ans.structured_content)

        # 3. plan_dinners over MCP forces person_chose=False and preserves household choices.
        res_plan = await runtime.dispatch_tool(
            scope="mcp_plan",
            bucket_key="tok:t2",
            token_id="t2",
            tool_name="plan_dinners",
            arguments={
                "cycle_anchor_on": "2026-11-16",
                "selections": [{"plan_date": "2026-11-16", "status": "skipped"}],
            },
        )
        assert res_plan.is_error is False
        assert res_plan.structured_content is not None
        assert "2026-11-16" in res_plan.structured_content["preserved_dates"]

        # 4. get_card is strictly read-only (leaves unshown lessons intact) & supports HTML.
        res_card = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:t1",
            token_id="t1",
            tool_name="get_card",
            arguments={"kind": "cart_summary", "include_html": True},
        )
        assert res_card.is_error is False
        assert len(res_card.content) == 1  # written as a page, so no inline HTML
        assert res_card.structured_content is not None
        assert res_card.structured_content["render"]["path"] in res_card.content[0].text
        assert len(list_unshown_lessons(services.db, hh)) == 1

        # 5. mcp_idempotency: replay returns cached result; different args raises conflict.
        idem_args = {
            "statement_type": "fact",
            "subject": "kaffe",
            "content": "Vi liker mørkbrent kaffe",
            "idempotency_key": "idem-kaffe-1",
        }
        first = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:t1",
            token_id="t1",
            tool_name="record_household_rule",
            arguments=idem_args,
        )
        second = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:t1",
            token_id="t1",
            tool_name="record_household_rule",
            arguments=idem_args,
        )
        assert first.is_error is False
        assert second.is_error is False
        assert first.structured_content == second.structured_content

        conflict = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:t1",
            token_id="t1",
            tool_name="record_household_rule",
            arguments={**idem_args, "content": "Annen tekst"},
        )
        assert conflict.is_error is True
        assert "mcp.idempotency_conflict" in str(conflict.structured_content)

        # 6. Per-token_id rate limiting isolates distinct tokens.
        update_limits(home.config_toml, max_mcp_calls_per_minute=2, max_mcp_mutations_per_minute=2)
        for _ in range(2):
            ok_call = await runtime.dispatch_tool(
                scope="mcp_read",
                bucket_key="tok:rl-a",
                token_id="rl-a",
                tool_name="get_situation",
                arguments={},
            )
            assert ok_call.is_error is False
        blocked_call = await runtime.dispatch_tool(
            scope="mcp_read",
            bucket_key="tok:rl-a",
            token_id="rl-a",
            tool_name="get_situation",
            arguments={},
        )
        assert blocked_call.is_error is True
        assert "mcp.rate_limited" in str(blocked_call.structured_content)

        other_tok_call = await runtime.dispatch_tool(
            scope="mcp_read",
            bucket_key="tok:rl-b",
            token_id="rl-b",
            tool_name="get_situation",
            arguments={},
        )
        assert other_tok_call.is_error is False

        # 7. PII scrubbing strips sensitive keys and redacts member names & emails.
        scrubbed = scrub_pii(
            {
                "delivery_address_ref": "addr-99",
                "email": "user@example.invalid",
                "note": "Kristoffer spurte om user@example.invalid",
            },
            member_labels=("Kristoffer",),
        )
        assert isinstance(scrubbed, dict)
        assert "delivery_address_ref" not in scrubbed
        assert "email" not in scrubbed
        assert "Kristoffer" not in str(scrubbed["note"])
        assert "user@example.invalid" not in str(scrubbed["note"])


@pytest.mark.asyncio
async def test_mcp_http_hardening_health_exemption_auth_and_tombstone(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _make_home(tmp_path, clock)

    with pytest.raises(ValueError, match="validate_token_resource"):
        validate_oauth_settings(
            oauth_enabled=True, resource_server_url="https://skafferi.example.invalid"
        )

    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        rec_ok, raw_ok = create_api_token(
            services.db,
            household_id=hh,
            label="default-client",
            scope="mcp_read",
            ttl_days=30,
            now=clock.now(),
        )
        rec_rev, raw_rev = create_api_token(
            services.db,
            household_id=hh,
            label="revoked-client",
            scope="mcp_read",
            ttl_days=30,
            now=clock.now(),
        )
        revoke_api_token(services.db, household_id=hh, token_id=rec_rev.token_id, now=clock.now())

        # Create a token bound to a different household to test 403 mismatch.
        other_hh = HouseholdId("other_hh")
        from skafferi.store.sql import SQL_HOUSEHOLD_UPSERT

        with services.db.transaction() as conn:
            conn.execute(
                SQL_HOUSEHOLD_UPSERT,
                (
                    str(other_hh),
                    "Other",
                    "Europe/Oslo",
                    "nb",
                    "NOK",
                    None,
                    None,
                    "2026-11-01T00:00:00Z",
                    "2026-11-01T00:00:00Z",
                ),
            )
        _rec_other, raw_other = create_api_token(
            services.db,
            household_id=other_hh,
            label="other-client",
            scope="mcp_read",
            ttl_days=30,
            now=clock.now(),
        )
        del rec_ok

        runtime = McpRuntime(services)
        app = build_mcp_http_app(
            runtime,
            allowed_hosts=("skafferi.example.invalid",),
            allowed_origins=("https://app.example.invalid",),
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8099") as c:
            # 1. /health loopback exemption succeeds even with external-only allowed_hosts.
            r_health = await c.get("/health", headers={"Host": "127.0.0.1:8099"})
            assert r_health.status_code == 200
            assert r_health.json()["status"] == "ok"

            # 2. Invalid Host on /mcp -> 421.
            r_host = await c.post(
                "/mcp",
                headers={"Host": "evil.example.invalid", "Content-Length": "2"},
                content=b"{}",
            )
            assert r_host.status_code == 421

            # 3. Disallowed Origin -> 403.
            r_origin = await c.post(
                "/mcp",
                headers={
                    "Host": "skafferi.example.invalid",
                    "Origin": "https://attacker.example.invalid",
                    "Content-Length": "2",
                },
                content=b"{}",
            )
            assert r_origin.status_code == 403

            # 4. Missing Content-Length on POST -> 400 (tested via raw ASGI call).
            # Declared > 64 KiB -> 413.
            r_big = await c.post(
                "/mcp",
                headers={
                    "Host": "skafferi.example.invalid",
                    "Authorization": f"Bearer {raw_ok}",
                    "Content-Length": str(MAX_HTTP_BODY_BYTES + 1),
                },
                content=b"x" * (MAX_HTTP_BODY_BYTES + 1),
            )
            assert r_big.status_code == 413

            # 5. Missing/revoked token -> 401; wrong household -> 403.
            r_unauth = await c.post(
                "/mcp",
                headers={"Host": "skafferi.example.invalid"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_unauth.status_code == 401

            r_revoked = await c.post(
                "/mcp",
                headers={
                    "Host": "skafferi.example.invalid",
                    "Authorization": f"Bearer {raw_rev}",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_revoked.status_code == 401

            r_mismatch = await c.post(
                "/mcp",
                headers={
                    "Host": "skafferi.example.invalid",
                    "Authorization": f"Bearer {raw_other}",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_mismatch.status_code == 403

        # Missing Content-Length raw ASGI check -> 400.
        sent_messages: list[dict[str, object]] = []

        async def _raw_receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def _raw_send(msg: dict[str, object]) -> None:
            sent_messages.append(msg)

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "headers": [(b"host", b"skafferi.example.invalid")],
            },
            _raw_receive,  # type: ignore[arg-type]
            _raw_send,  # type: ignore[arg-type]
        )
        assert sent_messages[0]["status"] == 400

    # Tombstone app
    tomb = build_tombstone_app(
        allowed_hosts=("skafferi.example.invalid",), moved_to_hint="moved-host"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tomb), base_url="http://127.0.0.1:8099"
    ) as tc:
        rh = await tc.get("/health", headers={"Host": "127.0.0.1:8099"})
        assert rh.status_code == 200
        assert rh.json()["status"] == "decommissioned"
        rm = await tc.post(
            "/mcp",
            headers={"Host": "skafferi.example.invalid", "Content-Length": "2"},
            content=b"{}",
        )
        assert rm.status_code == 503


@pytest.mark.asyncio
async def test_prompts_overrides_and_remote_bridge(tmp_path: Path) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "weekly_plan.md").write_text("# Custom Weekly Plan\n", encoding="utf-8")
    (prompts_dir / "unknown_prompt.md").write_text("ignored", encoding="utf-8")
    (prompts_dir / "weekly_retro.md").write_text("x" * 40_000, encoding="utf-8")

    store = PromptStore(prompts_dir)
    assert len(store.list_prompts()) == len(BUILTIN_PROMPTS) == 5
    _, body = store.get_prompt_text("weekly_plan")
    assert body == "# Custom Weekly Plan\n"
    _, retro_body = store.get_prompt_text("weekly_retro")
    assert retro_body == BUILTIN_PROMPTS["weekly_retro"].default_body

    # Remote URL validation & token file hardening
    assert validate_remote_url("https://skafferi.example.invalid/mcp").startswith("https://")
    assert validate_remote_url("http://127.0.0.1:8099/mcp").startswith("http://127.0.0.1")
    with pytest.raises(ValueError, match="https://"):
        validate_remote_url("http://skafferi.example.invalid/mcp")

    tok_file = tmp_path / "tok"
    tok_value = "skafferi_" + "mcp_" + "r" * 32
    tok_file.write_text(tok_value + "\n", encoding="utf-8")
    tok_file.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        load_remote_token_file(tok_file)
    tok_file.chmod(0o600)
    assert load_remote_token_file(tok_file) == tok_value

    link_path = tmp_path / "tok_link"
    link_path.symlink_to(tok_file)
    with pytest.raises(ValueError, match="symlink"):
        load_remote_token_file(link_path)

    # Remote JSON-RPC forwarding (JSON, SSE unwrap, 202 empty, bad content-type -> -32000)
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    responses = [
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}),
        httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=b'data: {"jsonrpc":"2.0","id":2,"result":{"sse":true}}\n\n',
        ),
        httpx.Response(202, content=b""),
        httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>nope</html>"),
    ]
    idx = [0]

    def _mock_remote(_req: httpx.Request) -> httpx.Response:
        r = responses[idx[0]]
        idx[0] += 1
        return r

    policy = TransportPolicy(
        budget_key="mcp_remote:127.0.0.1",
        allowed_hosts=frozenset({"127.0.0.1"}),
        allowed_origins=frozenset({("http", "127.0.0.1", 8099)}),
        allowed_mutations=(("POST", "http://127.0.0.1:8099", "^/mcp$"),),
        allow_loopback_http=True,
        allow_private_ips=True,
        quota=BudgetQuota(per_minute=60, per_hour=600, per_day=3000),
    )
    async with TransportClient(
        policy, clock, httpx_transport=httpx.MockTransport(_mock_remote)
    ) as client:
        out_json = await forward_jsonrpc_line(
            client,
            url="http://127.0.0.1:8099/mcp",
            token=tok_value,
            line='{"jsonrpc":"2.0","id":1,"method":"ping"}',
        )
        assert len(out_json) == 1
        assert '"ok":true' in out_json[0].replace(" ", "")

        out_sse = await forward_jsonrpc_line(
            client,
            url="http://127.0.0.1:8099/mcp",
            token=tok_value,
            line='{"jsonrpc":"2.0","id":2,"method":"ping"}',
        )
        assert len(out_sse) == 1
        assert '"sse":true' in out_sse[0]

        out_202 = await forward_jsonrpc_line(
            client,
            url="http://127.0.0.1:8099/mcp",
            token=tok_value,
            line='{"jsonrpc":"2.0","method":"notifications/initialized"}',
        )
        assert out_202 == []

        out_bad = await forward_jsonrpc_line(
            client,
            url="http://127.0.0.1:8099/mcp",
            token=tok_value,
            line='{"jsonrpc":"2.0","id":3,"method":"ping"}',
        )
        assert len(out_bad) == 1
        assert "-32000" in out_bad[0]


@pytest.mark.asyncio
async def test_schedule_override_slots_and_deadline_guard_deferral(tmp_path: Path) -> None:
    """Verify schedule offsets flow through MCP, slots, cart, and scheduler."""
    from dataclasses import replace

    from skafferi.identity.money import Money
    from skafferi.providers.models import (
        ProviderDeliveryAddress,
        ProviderSlot,
        ProviderSlotPicker,
        ProviderSlotReservation,
    )
    from skafferi.runtime.scheduler import _resolve_next_cutoff, run_job_once
    from skafferi.services.guards import ServiceError
    from skafferi.store.poll_state import save_poll_state
    from skafferi.transport.polling import PollingPhase, PollTaskState

    # Tuesday 2026-11-17 10:00 UTC -> household wants to order next Monday 2026-11-23 instead.
    now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
    clock = FixedClock(now)
    home = _make_home(tmp_path, clock)

    class _StubSlots:
        def __init__(self, slots: tuple[ProviderSlot, ...]) -> None:
            self.slots = slots
            self.reserved_refs: list[str] = []

        async def list_slots(self) -> ProviderSlotPicker:
            return ProviderSlotPicker(
                slots=self.slots,
                addresses=(
                    ProviderDeliveryAddress(
                        address_ref="addr-1", is_primary=True, is_delivery_available=True
                    ),
                ),
                unattended_available=True,
                is_unattended_selected=True,
                currency="NOK",
                fetched_at=now,
            )

        async def reserve_slot(
            self, *, slot_ref: str, address_ref: str, unattended: bool
        ) -> ProviderSlotReservation:
            self.reserved_refs.append(slot_ref)
            return ProviderSlotReservation(
                slot_ref=slot_ref,
                address_ref=address_ref,
                unattended=unattended,
                reserved_at=now,
            )

    thu_slot = ProviderSlot(
        slot_ref="slot-thu",
        starts_at=datetime(2026, 11, 19, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 11, 19, 19, 0, tzinfo=UTC),
        cutoff_at=datetime(2026, 11, 17, 10, 30, tzinfo=UTC),  # within 1h of `now`!
        price=Money(2900, "NOK"),
        is_full=False,
        is_unavailable=False,
        is_cheapest=True,
        is_selected=False,
    )
    mon_slot = ProviderSlot(
        slot_ref="slot-mon",
        starts_at=datetime(2026, 11, 23, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 11, 23, 19, 0, tzinfo=UTC),
        cutoff_at=datetime(2026, 11, 22, 20, 0, tzinfo=UTC),
        price=Money(3900, "NOK"),
        is_full=False,
        is_unavailable=False,
        is_cheapest=True,
        is_selected=False,
    )

    with open_services(home, "rw", clock=clock) as services:
        stub_slots = _StubSlots((thu_slot, mon_slot))
        assert services.provider is not None
        new_provider = replace(services.provider, slots=stub_slots)
        services = replace(services, provider=new_provider)
        services.cart._provider = new_provider

        runtime = McpRuntime(services)

        async def _call(tool_name: str, arguments: dict[str, object]) -> dict[str, object]:
            out = await runtime.dispatch_tool(
                scope="mcp_chat",
                bucket_key="tok:mat",
                token_id="mat",
                tool_name=tool_name,
                arguments=arguments,
            )
            assert out.is_error is False, f"{tool_name} failed: {out.structured_content}"
            assert isinstance(out.structured_content, dict)
            return out.structured_content

        # 1. Record schedule override for next Monday (2026-11-23), 9-day horizon.
        res = await _call(
            "record_household_rule",
            {
                "statement_type": "schedule",
                "target_delivery_on": "2026-11-23",
                "horizon_days": 9,
                "reason": "order next Monday instead",
            },
        )
        assert res["active"] is True
        assert res["target_delivery_on"] == "2026-11-23"
        assert res["horizon_days"] == 9
        assert res["hold_automation_until"] == "2026-11-21"
        assert res["automation_deferred"] is True

        # 2. get_situation exposes schedule_override and shifts cycle_anchor_on.
        sit = await _call("get_situation", {})
        assert sit["cycle_anchor_on"] == "2026-11-23"
        sched = sit["schedule_override"]
        assert isinstance(sched, dict)
        assert sched["target_delivery_on"] == "2026-11-23"
        assert sched["automation_deferred"] is True

        # 3. list_slots filters cleanly by on_date.
        mon_slots = await _call("list_slots", {"on_date": "2026-11-23"})
        assert mon_slots["source"] == "live"
        slots_list = mon_slots["slots"]
        assert isinstance(slots_list, list)
        assert [s["slot_ref"] for s in slots_list] == ["slot-mon"]

        # 4. build_cart without explicit anchor/horizon inherits override.
        prop = await _call("build_cart", {"dry_run": True})
        assert prop["cycle_id"] == "2026-11-23"
        assert prop["horizon_days"] == 9

        # 5. poll_tick aligns next_cutoff_at to Monday's slot (NOT Thursday's 1h cutoff),
        # and deadline_guard defers plan_owed while on < hold_automation_until.
        poll_res = await run_job_once(services, "poll_tick")
        ran_tasks = poll_res["ran"]
        assert isinstance(ran_tasks, list)
        assert "slots" in ran_tasks
        resolved_cutoff = _resolve_next_cutoff(services)
        assert resolved_cutoff == mon_slot.cutoff_at

        save_poll_state(
            services.db,
            household_id=services.guards.household_id,
            task_key="plan_owed",
            ok=False,
            now=now,
            state=PollTaskState(phase=PollingPhase.PLANNING_OPEN),
        )
        guard_res = await run_job_once(services, "deadline_guard")
        assert guard_res["acted"] is False
        assert guard_res["reason"] == "deferred_by_schedule_override"

        # 6. reserve_slot targets Monday instead of Thursday; fails closed if unavailable.
        slot_res = await services.cart.reserve_slot(authority="mcp_agent", actor="mcp")
        assert slot_res["reserved"] is True
        assert slot_res["slot_ref"] == "slot-mon"
        assert stub_slots.reserved_refs == ["slot-mon"]

        stub_slots.slots = (thu_slot,)
        with pytest.raises(ServiceError) as exc_info:
            await services.cart.reserve_slot(authority="mcp_agent", actor="mcp")
        assert exc_info.value.code == "slots.none_available_for_date"

        # 7. Closing the override restores normal cycle_anchor_on == today.
        close_res = await _call(
            "record_household_rule",
            {"statement_type": "schedule", "close": True},
        )
        assert close_res["active"] is False
        assert close_res["closed"] is True
        sit_after = await _call("get_situation", {})
        assert sit_after["schedule_override"] is None
        assert sit_after["cycle_anchor_on"] == "2026-11-17"


@pytest.mark.asyncio
async def test_schedule_override_edge_cases_and_safety(tmp_path: Path) -> None:
    """Cover stale cycle sync, explicit slot fail-closed, competing cutoffs, cache, kill switch."""
    from dataclasses import replace

    from skafferi.identity.money import Money
    from skafferi.providers.models import (
        ProviderDeliveryAddress,
        ProviderSlot,
        ProviderSlotPicker,
        ProviderSlotReservation,
    )
    from skafferi.runtime.scheduler import _resolve_next_cutoff, run_job_once
    from skafferi.services.guards import ServiceError
    from skafferi.store.poll_state import save_poll_state
    from skafferi.transport.polling import PollingPhase, PollTaskState

    now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
    clock = FixedClock(now)
    home = _make_home(tmp_path, clock)

    class _StubSlots:
        def __init__(self, slots: tuple[ProviderSlot, ...]) -> None:
            self.slots = slots

        async def list_slots(self) -> ProviderSlotPicker:
            return ProviderSlotPicker(
                slots=self.slots,
                addresses=(
                    ProviderDeliveryAddress(
                        address_ref="addr-1", is_primary=True, is_delivery_available=True
                    ),
                ),
                unattended_available=True,
                is_unattended_selected=True,
                currency="NOK",
                fetched_at=now,
            )

        async def reserve_slot(
            self, *, slot_ref: str, address_ref: str, unattended: bool
        ) -> ProviderSlotReservation:
            return ProviderSlotReservation(
                slot_ref=slot_ref,
                address_ref=address_ref,
                unattended=unattended,
                reserved_at=now,
            )

    expired_mon = ProviderSlot(
        slot_ref="slot-mon-expired",
        starts_at=datetime(2026, 11, 23, 12, 0, tzinfo=UTC),
        ends_at=datetime(2026, 11, 23, 14, 0, tzinfo=UTC),
        cutoff_at=datetime(2026, 11, 17, 9, 0, tzinfo=UTC),
        price=Money(1900, "NOK"),
        is_full=False,
        is_unavailable=False,
        is_cheapest=True,
        is_selected=False,
    )
    thu_selected = ProviderSlot(
        slot_ref="slot-thu-selected",
        starts_at=datetime(2026, 11, 19, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 11, 19, 19, 0, tzinfo=UTC),
        cutoff_at=datetime(2026, 11, 17, 10, 30, tzinfo=UTC),
        price=Money(2900, "NOK"),
        is_full=False,
        is_unavailable=False,
        is_cheapest=False,
        is_selected=True,
    )
    mon_valid = ProviderSlot(
        slot_ref="slot-mon-valid",
        starts_at=datetime(2026, 11, 23, 17, 0, tzinfo=UTC),
        ends_at=datetime(2026, 11, 23, 19, 0, tzinfo=UTC),
        cutoff_at=datetime(2026, 11, 22, 20, 0, tzinfo=UTC),
        price=Money(3900, "NOK"),
        is_full=False,
        is_unavailable=False,
        is_cheapest=False,
        is_selected=False,
    )

    with open_services(home, "rw", clock=clock) as services:
        stub_slots = _StubSlots((expired_mon, thu_selected, mon_valid))
        assert services.provider is not None
        new_provider = replace(services.provider, slots=stub_slots)
        services = replace(services, provider=new_provider)
        services.cart._provider = new_provider
        runtime = McpRuntime(services)

        # Build proposal for today's cycle BEFORE setting override.
        old_prop = await services.cart.build_proposal(dry_run=False, actor="mcp")
        old_pid = int(str(old_prop["proposal_id"]))

        # Set override to next Monday -> syncing old proposal must fail with cart.stale_proposal.
        await services.inventory.manage_schedule_override(
            target_delivery_on=date(2026, 11, 23),
            horizon_days=7,
            actor="mcp",
        )
        with pytest.raises(ServiceError) as stale_exc:
            await services.cart.sync_proposal(
                proposal_id=old_pid, authority="mcp_agent", dry_run=True
            )
        assert stale_exc.value.code == "cart.stale_proposal"

        # Poll slots -> cache fallback through mcp_read works.
        await run_job_once(services, "poll_tick")
        cached = await runtime.dispatch_tool(
            scope="mcp_read",
            bucket_key="tok:ro",
            token_id="ro",
            tool_name="list_slots",
            arguments={"on_date": "2026-11-23", "use_live": False},
        )
        assert cached.is_error is False
        assert isinstance(cached.structured_content, dict)
        assert cached.structured_content["source"] == "cache"
        cached_slots = cached.structured_content["slots"]
        assert isinstance(cached_slots, list)
        assert len(cached_slots) == 2

        # Even with a human-selected Thursday slot within 1h cutoff, deadline_guard MUST NOT
        # run plan_owed fallback on the deferred Monday cycle.
        save_poll_state(
            services.db,
            household_id=services.guards.household_id,
            task_key="plan_owed",
            ok=False,
            now=now,
            state=PollTaskState(phase=PollingPhase.PLANNING_OPEN),
        )
        guard_res = await run_job_once(services, "deadline_guard")
        assert guard_res["acted"] is False
        assert guard_res["reason"] == "deferred_by_schedule_override"

        # Explicit slot_ref checks (with no human-selected slot): unknown, expired, date mismatch.
        stub_slots.slots = (expired_mon, mon_valid)
        with pytest.raises(ServiceError) as nf_exc:
            await services.cart.reserve_slot(slot_ref="slot-missing", authority="mcp_agent")
        assert nf_exc.value.code == "slots.not_found"

        with pytest.raises(ServiceError) as exp_exc:
            await services.cart.reserve_slot(slot_ref="slot-mon-expired", authority="mcp_agent")
        assert exp_exc.value.code == "slots.unavailable_slot"

        with pytest.raises(ServiceError) as mm_exc:
            await services.cart.reserve_slot(
                slot_ref="slot-mon-valid",
                target_delivery_on=date(2026, 11, 24),
                authority="mcp_agent",
            )
        assert mm_exc.value.code == "slots.date_mismatch"

        # Cached cutoff skips expired Monday slot and picks valid Monday slot; advance clock
        # past slot polling cadence so poll_tick refreshes cached slots.
        clock.advance(4 * 3600 + 60)
        await run_job_once(services, "poll_tick")
        assert _resolve_next_cutoff(services) == mon_valid.cutoff_at

        # Kill switch blocks schedule override mutations.
        update_limits(home.config_toml, enabled=False, halted_reason="paused")
        killed_res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:mat",
            token_id="mat",
            tool_name="record_household_rule",
            arguments={"statement_type": "schedule", "target_delivery_on": "2026-11-23"},
        )
        assert killed_res.is_error is True

        # Auto-expiry past local midnight on 2026-11-24.
        clock.advance(7 * 86400)
        assert services.inventory.get_situation()["schedule_override"] is None


@pytest.mark.asyncio
async def test_schedule_override_ignores_wrong_day_selected_slot_and_settles_top_ups(
    tmp_path: Path,
) -> None:
    """Wrong-day auto-selected slots must not hijack cutoffs; aged top-ups must settle."""
    from dataclasses import replace

    from skafferi.identity.ids import StoreKey
    from skafferi.identity.money import Money
    from skafferi.providers.models import (
        ProviderDeliveryAddress,
        ProviderSlot,
        ProviderSlotPicker,
        ProviderSlotReservation,
    )
    from skafferi.runtime.scheduler import _resolve_next_cutoff, run_job_once
    from skafferi.services.stock_check import resolve_active_cycle
    from skafferi.store.sql import SQL_PURCHASE_EVENT_INSERT

    # Tuesday 2026-12-29 10:00 UTC (11:00 Oslo) — hold_automation_until reached,
    # target delivery is Thu 2026-12-31, but store auto-selected Wed 2026-12-30 (cutoff 10:30 UTC).
    now = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
    clock = FixedClock(now)
    home = _make_home(tmp_path, clock)

    wed_selected = ProviderSlot(
        slot_ref="slot-wed-auto",
        starts_at=datetime(2026, 12, 30, 6, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 30, 8, 0, tzinfo=UTC),
        cutoff_at=datetime(2026, 12, 29, 10, 30, tzinfo=UTC),  # 30m away!
        price=Money(2900, "NOK"),
        is_full=False,
        is_unavailable=False,
        is_cheapest=True,
        is_selected=True,
    )
    thu_target = ProviderSlot(
        slot_ref="slot-thu-target",
        starts_at=datetime(2026, 12, 31, 6, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 31, 8, 0, tzinfo=UTC),
        cutoff_at=datetime(2026, 12, 30, 19, 0, tzinfo=UTC),
        price=Money(2900, "NOK"),
        is_full=False,
        is_unavailable=False,
        is_cheapest=True,
        is_selected=False,
    )

    class _StubSlots:
        def __init__(self, slots: tuple[ProviderSlot, ...]) -> None:
            self.slots = slots

        async def list_slots(self) -> ProviderSlotPicker:
            return ProviderSlotPicker(
                slots=self.slots,
                addresses=(
                    ProviderDeliveryAddress(
                        address_ref="addr-1", is_primary=True, is_delivery_available=True
                    ),
                ),
                unattended_available=True,
                is_unattended_selected=True,
                currency="NOK",
                fetched_at=now,
            )

        async def reserve_slot(
            self, *, slot_ref: str, address_ref: str, unattended: bool
        ) -> ProviderSlotReservation:
            return ProviderSlotReservation(
                slot_ref=slot_ref,
                address_ref=address_ref,
                unattended=unattended,
                reserved_at=now,
            )

    with open_services(home, "rw", clock=clock) as services:
        stub_slots = _StubSlots((wed_selected,))
        assert services.provider is not None
        new_provider = replace(services.provider, slots=stub_slots)
        services = replace(services, provider=new_provider)
        services.cart._provider = new_provider

        await services.inventory.manage_schedule_override(
            target_delivery_on=date(2026, 12, 31),
            horizon_days=8,
            hold_automation_until=date(2026, 12, 29),
            reason="shopped in physical store",
            actor="mcp",
        )

        store_key = StoreKey(services.config.provider.store)

        # 1. When target date slots aren't open yet, wrong-day selected slot yields None cutoff
        #    and deadline_guard must NOT fire on Wed's 30m cutoff even though deferral ended.
        await run_job_once(services, "poll_tick")
        assert _resolve_next_cutoff(services) is None
        cycle = resolve_active_cycle(
            services.db,
            household_id=services.guards.household_id,
            store_key=store_key,
            on=date(2026, 12, 29),
            now=now,
            tz=services.timezone,
        )
        assert cycle.cutoff_at is None
        guard_res = await run_job_once(services, "deadline_guard")
        assert guard_res["acted"] is False

        # 2. Once Thu Dec 31 slots open, cutoff aligns to Thu's slot (not Wed's selected slot).
        stub_slots.slots = (wed_selected, thu_target)
        clock.advance(4 * 3600 + 60)
        await run_job_once(services, "poll_tick")
        assert _resolve_next_cutoff(services) == thu_target.cutoff_at
        cycle2 = resolve_active_cycle(
            services.db,
            household_id=services.guards.household_id,
            store_key=store_key,
            on=date(2026, 12, 29),
            now=clock.now(),
            tz=services.timezone,
        )
        assert cycle2.cutoff_at == thu_target.cutoff_at

        # 2b. Malformed wrong-day cached cutoff is safely skipped without breaking target slot.
        from skafferi.services.stock_check import pick_slot_cutoff_from_cached

        picked = pick_slot_cutoff_from_cached(
            [
                {
                    "delivery_date": "2026-12-30",
                    "is_selected": True,
                    "cutoff_at": "not-a-timestamp",
                },
                {
                    "delivery_date": "2026-12-31",
                    "is_selected": False,
                    "is_cheapest": True,
                    "cutoff_at": "2026-12-30T19:00:00Z",
                },
            ],
            now=clock.now(),
            target_delivery_on=date(2026, 12, 31),
        )
        assert picked == thu_target.cutoff_at

        # 2c. Expired cutoff on a still-open paid order does not mask Thu's override slot cutoff.
        with services.db.transaction() as conn:
            conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    str(services.guards.household_id),
                    str(store_key),
                    "expired-cut-open-order",
                    "main_order",
                    "inferred",
                    "placed",
                    "2026-12-28T10:00:00Z",
                    "2026-12-29",
                    "2026-12-29T06:00:00Z",
                    "2026-12-28T19:00:00Z",
                    350000,
                    0,
                    "NOK",
                    0,
                    None,
                    None,
                    "2026-12-28T10:00:00Z",
                    "2026-12-28T10:00:00Z",
                ),
            )
        assert _resolve_next_cutoff(services) == thu_target.cutoff_at

        # 2d. Inside Thu slot's 1h cutoff window, deadline_guard reserves Thu slot despite
        #     wrong-day auto-selected Wed slot.
        clock.advance(
            int((datetime(2026, 12, 30, 18, 30, tzinfo=UTC) - clock.now()).total_seconds())
        )
        guard_1h = await run_job_once(services, "deadline_guard")
        assert guard_1h["acted"] is True
        slot_res = guard_1h["slot"]
        assert isinstance(slot_res, dict)
        assert slot_res["reserved"] is True
        assert slot_res["slot_ref"] == "slot-thu-target"

        # 3. Aged placed top_up order settles via reconcile and disappears from show_open_order.
        with services.db.transaction() as conn:
            conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    str(services.guards.household_id),
                    str(store_key),
                    "old-top-up-1",
                    "top_up",
                    "inferred",
                    "placed",
                    "2026-12-18T10:00:00Z",
                    "2026-12-18",
                    "2026-12-18T06:00:00Z",
                    None,
                    426320,
                    0,
                    "NOK",
                    0,
                    None,
                    None,
                    "2026-12-18T10:00:00Z",
                    "2026-12-18T10:00:00Z",
                ),
            )
        assert any(o["external_ref"] == "old-top-up-1" for o in services.cart.show_open_order())
        settled = await services.retro.settle_due_deliveries()
        assert any(s.get("reason") == "top_up" and s.get("settled") is True for s in settled)
        assert not any(o["external_ref"] == "old-top-up-1" for o in services.cart.show_open_order())


def test_cart_summary_cached_fallback_and_blocker_inbox_error_code(tmp_path: Path) -> None:
    """Cart summary uses cached live cart without a proposal; inbox keeps exact blocker code."""
    import json

    from skafferi.clock import format_utc
    from skafferi.identity.cart_contract import ApplyCartResult, CartBlocker
    from skafferi.identity.reason import Reason
    from skafferi.store.domain_repo import list_open_inbox_items
    from skafferi.store.sql import SQL_POLL_STATE_UPSERT

    now = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)
    clock = FixedClock(now)
    home = _make_home(tmp_path, clock)
    with open_services(home, mode="rw", clock=clock) as services:
        store_key = str(services.cart._store_key)
        now_iso = format_utc(now)
        detail_json = json.dumps(
            {
                "lines": [
                    {
                        "sku_id": None,
                        "store_ref": "12028",
                        "name": "TINE Økologisk kefir",
                        "quantity_milli": 1000,
                        "unit_price_minor": 3190,
                        "owner": "household",
                    },
                    {
                        "sku_id": None,
                        "store_ref": "211",
                        "name": "Grandiosa pizza Original",
                        "quantity_milli": 3000,
                        "unit_price_minor": 2990,
                        "owner": "household",
                    },
                ]
            }
        )
        with services.db.transaction() as conn:
            conn.execute(
                SQL_POLL_STATE_UPSERT,
                (
                    str(services.guards.household_id),
                    f"cart:{store_key}",
                    1,
                    now_iso,
                    now_iso,
                    12,
                    None,
                    detail_json,
                ),
            )
        view = services.cart.build_cart_summary_view(cycle_id="2026-12-31")
        assert view.lines_count == 2
        assert view.total.amount_minor == 3190 + 3 * 2990
        assert len(view.changes) == 2
        assert view.changes[0].label == "TINE Økologisk kefir"

        unpriced_res = ApplyCartResult(
            status="blocked_ceiling",
            applied_deltas=(),
            projected_total=None,
            human_lines_preserved=(),
            blockers=(
                CartBlocker(
                    code="cart_sync.unpriced_line_fail_closed",
                    reason=Reason("cart_sync.unpriced_line_fail_closed"),
                ),
            ),
            baseline_updated=False,
        )
        services.cart._raise_blocker_inbox_if_needed(unpriced_res, now=now)
        pending = list_open_inbox_items(services.db, services.guards.household_id)
        blocker_items = [p for p in pending if p.item_id == "cart:blocked_ceiling"]
        assert len(blocker_items) == 1
        assert blocker_items[0].error_code == "cart_sync.unpriced_line_fail_closed"
