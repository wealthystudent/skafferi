# SPDX-License-Identifier: Apache-2.0

"""Domain CLI commands: household, receipt, import-v1, replay, run, status, card, safety, amend."""

import argparse
import hashlib
import tomllib
from datetime import date
from pathlib import Path
from typing import Literal, cast

from skafferi.cards import CardKind
from skafferi.cards import render as render_card
from skafferi.cards.middag_page import MiddagPageTooLargeError, build_middag_page
from skafferi.cli.runners import (
    EXIT_CONFIG,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TEMPFAIL,
    CliRunners,
    emit_output,
    require_tty_or_yes,
)
from skafferi.clock import Clock
from skafferi.config import load_config, load_household_toml
from skafferi.config.home import Home
from skafferi.identity.allergens import AllergenLevel, Eu14Allergen
from skafferi.identity.household import Provenance
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.providers.receipts import ReceiptFormat, parse_receipt_bundle
from skafferi.replay import ReplayConfig, ReplayMode, run_replay
from skafferi.services.guards import ServiceError
from skafferi.services.views import CardView
from skafferi.store.domain_repo import (
    close_household_member,
    close_household_rule,
    close_recurring_meal,
    list_active_members,
    list_active_recurring_meals,
    list_active_rules,
    upsert_household_member,
    upsert_household_rule,
    upsert_household_setting,
    upsert_recurring_meal,
)
from skafferi.store.import_v1 import ImportOptions, import_v1_database
from skafferi.store.ops import list_recent_actions
from skafferi.store.replay_view import ReplayHistoryView


async def cmd_household_apply(
    args: argparse.Namespace,
    *,
    home: Home,
    runners: CliRunners,
) -> int:
    path = Path(str(args.file)) if getattr(args, "file", None) else home.household_toml
    if not path.exists():
        emit_output({"error": f"household.toml not found at {path}"}, as_json=bool(args.json))
        return EXIT_CONFIG
    raw_bytes = path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    hh_toml = load_household_toml(path)
    dry_run = bool(getattr(args, "dry_run", False))

    with runners.open_services(home, "ro" if dry_run else "rw") as services:
        hh_id = services.guards.household_id
        now = services.clock.now()
        existing_members = list_active_members(services.db, hh_id)
        existing_rules = list_active_rules(services.db, hh_id)
        existing_rec = list_active_recurring_meals(services.db, hh_id)

        wanted_member_ids = {m.member_id for m in hh_toml.members}
        wanted_rule_ids = {r.id for r in hh_toml.allergies}
        wanted_rec_ids = {rm.id for rm in hh_toml.recurring_meals}

        members_to_close = [
            str(m["member_id"])
            for m in existing_members
            if str(m["source"]) == "household_toml" and str(m["member_id"]) not in wanted_member_ids
        ]
        rules_to_close = [
            r.rule_id
            for r in existing_rules
            if r.source == "household_toml" and r.rule_id not in wanted_rule_ids
        ]
        rec_to_close = [
            str(r["meal_id"])
            for r in existing_rec
            if str(r["source"]) == "household_toml" and str(r["meal_id"]) not in wanted_rec_ids
        ]

        wanted_rules = {r.id: r for r in hh_toml.allergies}
        fields = ("kind", "pattern", "match_on", "severity", "member_id", "allow_may_contain")
        loosened = sorted(
            r.rule_id
            for r in existing_rules
            if r.severity == "hard"
            and (
                r.rule_id in rules_to_close
                or (
                    (new := wanted_rules.get(r.rule_id)) is not None
                    and any(getattr(r, f) != getattr(new, f) for f in fields)
                )
            )
        )
        if loosened and not dry_run:
            require_tty_or_yes(
                yes=bool(args.yes),
                action="skafferi household apply",
                target=",".join(loosened),
                summary=f"change or close hard rule(s): {', '.join(loosened)}",
            )

        if not dry_run:
            if hh_toml.settings.dinners_per_week is not None:
                upsert_household_setting(
                    services.db,
                    household_id=hh_id,
                    key="dinners_per_week",
                    value=hh_toml.settings.dinners_per_week,
                    provenance=Provenance.STATED,
                    source="household_toml",
                    now=now,
                )
            if hh_toml.settings.budget_target is not None:
                upsert_household_setting(
                    services.db,
                    household_id=hh_id,
                    key="budget_target_minor",
                    value=int(hh_toml.settings.budget_target * 100),
                    provenance=Provenance.STATED,
                    source="household_toml",
                    now=now,
                )
            for mid in members_to_close:
                close_household_member(services.db, household_id=hh_id, member_id=mid, now=now)
            for m in hh_toml.members:
                upsert_household_member(
                    services.db,
                    household_id=hh_id,
                    member_id=m.member_id,
                    role=m.role,
                    diet=m.diet,
                    label=m.label or m.member_id,
                    birth_year=m.birth_year,
                    portion_factor=m.portion_factor,
                    source="household_toml",
                    now=now,
                )
            for rid in rules_to_close:
                close_household_rule(
                    services.db,
                    household_id=hh_id,
                    rule_id=rid,
                    now=now,
                    allow_hard_mutation=True,
                )
            for rule in hh_toml.allergies:
                eu14_code = Eu14Allergen(rule.pattern) if rule.match_on == "eu14" else None
                upsert_household_rule(
                    services.db,
                    household_id=hh_id,
                    rule_id=rule.id,
                    kind=rule.kind,
                    pattern=rule.pattern,
                    match_on=rule.match_on,
                    eu14_code=eu14_code,
                    severity=rule.severity,
                    allow_may_contain=rule.allow_may_contain,
                    max_per_week=rule.max_per_week,
                    member_id=rule.member_id,
                    reason=rule.reason,
                    source="household_toml",
                    now=now,
                    allow_hard_mutation=True,
                )
            for meal_id in rec_to_close:
                close_recurring_meal(services.db, household_id=hh_id, meal_id=meal_id, now=now)
            for rm in hh_toml.recurring_meals:
                upsert_recurring_meal(
                    services.db,
                    household_id=hh_id,
                    meal_id=rm.id,
                    name=rm.title,
                    per_weekday={str(rm.weekday): rm.title},
                    source="household_toml",
                    now=now,
                )
            upsert_household_setting(
                services.db,
                household_id=hh_id,
                key="household_toml_sha256",
                value=sha,
                provenance=Provenance.STATED,
                source="household_toml",
                now=now,
            )

        emit_output(
            {
                "dry_run": dry_run,
                "file": str(path),
                "sha256": sha,
                "members_applied": len(hh_toml.members),
                "members_closed": len(members_to_close),
                "rules_applied": len(hh_toml.allergies),
                "rules_closed": len(rules_to_close),
                "recurring_meals_applied": len(hh_toml.recurring_meals),
                "recurring_meals_closed": len(rec_to_close),
            },
            as_json=bool(args.json),
        )
    return EXIT_OK


async def cmd_receipt_import(
    args: argparse.Namespace,
    *,
    home: Home,
    runners: CliRunners,
) -> int:
    path = Path(str(args.path))
    if not path.exists():
        emit_output({"error": f"Receipt file not found: {path}"}, as_json=bool(args.json))
        return EXIT_ERROR
    store_key = StoreKey(str(args.store))
    fmt = cast(ReceiptFormat, str(args.format or "auto"))
    dry_run = bool(getattr(args, "dry_run", False))

    with runners.open_services(home, "ro" if dry_run else "rw") as services:
        raw_text = path.read_text(encoding="utf-8")
        details = parse_receipt_bundle(
            raw_text,
            fmt=fmt,
            currency=services.config.household.currency,
            tz=services.timezone,
            fetched_at=services.clock.now(),
        )
        if dry_run:
            emit_output(
                {
                    "dry_run": True,
                    "store": str(store_key),
                    "receipts_parsed": len(details),
                    "total_lines": sum(len(d.lines) for d in details),
                },
                as_json=bool(args.json),
            )
            return EXIT_OK

        ingested = 0
        lines_linked = 0
        for detail in details:
            res = await services.inventory.ingest_receipt(
                store_key=store_key,
                detail=detail,
                actor="cli",
            )
            ingested += 1
            lines_linked += res.gtin_links_created
        emit_output(
            {
                "dry_run": False,
                "store": str(store_key),
                "receipts_ingested": ingested,
                "gtin_links_created": lines_linked,
            },
            as_json=bool(args.json),
        )
    return EXIT_OK


def cmd_import_v1(
    args: argparse.Namespace,
    *,
    home: Home,
    clock: Clock,
    runners: CliRunners,
) -> int:
    if runners.is_serve_busy(home):
        emit_output(
            {"error": "Refusing import-v1 while skafferi serve holds run/serve.lock"},
            as_json=bool(args.json),
        )
        return EXIT_TEMPFAIL
    source_db = Path(str(args.source_db))
    hh_override = (
        HouseholdId(str(args.household_id)) if getattr(args, "household_id", None) else None
    )
    opts = ImportOptions(
        household_id=hh_override,
        dry_run=bool(args.dry_run),
        replace=bool(args.replace),
        migrate_tokens=bool(args.migrate_tokens),
        skip_corrupt_null_pks=bool(args.skip_corrupt_null_pks),
    )
    try:
        result = import_v1_database(source_db, home, clock=clock, options=opts)
    except FileExistsError as exc:
        emit_output({"error": str(exc)}, as_json=bool(args.json))
        return EXIT_CONFIG
    except Exception as exc:
        emit_output({"error": str(exc)}, as_json=bool(args.json))
        return EXIT_ERROR

    emit_output(
        {
            "dry_run": opts.dry_run,
            "household_id": str(result.household_id),
            "counts": dict(result.counts),
            "warnings": list(result.warnings),
            "artifact_dir": str(result.artifact_dir),
            "limits_snippet": str(result.limits_snippet_path),
            "trusted_candidates": str(result.trusted_candidates_path),
        },
        as_json=bool(args.json),
    )
    return EXIT_OK


def cmd_replay(args: argparse.Namespace, *, home: Home, runners: CliRunners) -> int:
    raw_mode = str(getattr(args, "mode", "staples") or "staples")
    mode: ReplayMode = "oracle_dinner" if raw_mode == "oracle" else "staple_only"
    with runners.open_services(home, "ro") as services:
        view = ReplayHistoryView(services.db)
        cfg = ReplayConfig(
            mode=mode,
            store_key=services.config.provider.store,
            currency=services.config.household.currency,
        )
        report = run_replay(view, services.guards.household_id, config=cfg)
        emit_output(
            {
                "mode": report.mode,
                "history_mode": view.history_mode(services.guards.household_id),
                "evaluated_orders": report.evaluated_orders,
                "precision_lines": report.precision_lines,
                "exact_sku_recall": report.exact_sku_recall,
                "total_fp": report.total_fp,
                "unwanted_spend_minor": report.unwanted_spend_minor,
            },
            as_json=bool(args.json),
        )
    return EXIT_OK


async def cmd_run_job(args: argparse.Namespace, *, home: Home, runners: CliRunners) -> int:
    job_name = str(args.job_name)
    dry_run = bool(getattr(args, "dry_run", False))
    with runners.open_services(home, "ro" if dry_run else "rw") as services:
        res = await runners.run_job(services, job_name, dry_run)
        emit_output(res, as_json=bool(args.json))
    return EXIT_OK


def cmd_status(args: argparse.Namespace, *, home: Home, runners: CliRunners) -> int:
    cfg, _ = load_config(home)
    with runners.open_services(home, "ro") as services:
        sit = services.inventory.get_situation()
        sit["limits_enabled"] = cfg.limits.enabled
        sit["halted_reason"] = cfg.limits.halted_reason
        sit["store"] = str(cfg.provider.store)
        sit["kassal_enabled"] = cfg.enrichers.kassal.enabled
        sit["serve_running"] = runners.is_serve_busy(home)
        emit_output(sit, as_json=bool(args.json))
    return EXIT_OK


def cmd_card(args: argparse.Namespace, *, home: Home, runners: CliRunners) -> int:
    raw_kind = str(args.kind)
    if raw_kind == "middag-page":
        with runners.open_services(home, "ro") as services:
            try:
                page = build_middag_page(services)
            except MiddagPageTooLargeError as exc:
                emit_output({"error": str(exc)}, as_json=bool(args.json))
                return EXIT_ERROR
            emit_output(page, as_json=False)
        return EXIT_OK
    try:
        kind = CardKind(raw_kind)
    except ValueError:
        emit_output({"error": f"Unknown card kind: {raw_kind}"}, as_json=bool(args.json))
        return EXIT_ERROR
    as_html = bool(getattr(args, "html", False))
    with runners.open_services(home, "ro") as services:
        on = services.clock.now().astimezone(services.timezone).date()
        anchor = date.fromisoformat(str(args.date)) if getattr(args, "date", None) else on
        view: CardView
        if kind is CardKind.WEEK:
            view = services.cart.build_week_view(cycle_anchor_on=anchor)
        elif kind is CardKind.RECIPE:
            view = services.cart.build_recipe_view(
                recipe_id=getattr(args, "recipe_id", None),
                plan_date=anchor if getattr(args, "date", None) else None,
            )
        elif kind is CardKind.STOCK_CHECK:
            view = services.cart.build_stock_check_view()
        elif kind is CardKind.SWAP_PICKER:
            raw_sid = getattr(args, "sku_id", None)
            view = services.cart.build_swap_picker_view(
                replacing=str(getattr(args, "replacing", "") or ""),
                sku_id=SkuId(int(raw_sid)) if raw_sid is not None else None,
            )
        else:
            view = services.cart.build_cart_summary_view(cycle_id=anchor.isoformat())

        image_hosts = (
            services.provider.descriptor.image_hosts
            if services.provider is not None
            else frozenset()
        )
        payload = render_card(
            view,
            locale=services.locale,
            include_html=as_html,
            image_hosts=image_hosts,
        )
        if as_html and payload.html is not None and not args.json:
            emit_output(payload.html, as_json=False)
        elif args.json:
            emit_output(
                {
                    "kind": payload.kind.value,
                    "schema_version": payload.schema_version,
                    "text": payload.text,
                    "data": payload.data,
                    "html": payload.html,
                },
                as_json=True,
            )
        else:
            emit_output(payload.text, as_json=False)
    return EXIT_OK


def cmd_log(args: argparse.Namespace, *, home: Home, runners: CliRunners) -> int:
    limit = max(1, min(int(getattr(args, "limit", 30) or 30), 200))
    with runners.open_services(home, "ro") as services:
        rows = list_recent_actions(services.db, services.guards.household_id, limit=limit)
        emit_output(
            {
                "entries": [
                    {
                        "action_id": r.action_id,
                        "actor": r.actor,
                        "scope": r.scope,
                        "tool_or_job": r.tool_or_job,
                        "mutating": r.mutating,
                        "ok": r.ok,
                        "error_code": r.error_code,
                        "duration_ms": r.duration_ms,
                        "created_at": r.created_at.isoformat(),
                    }
                    for r in rows
                ]
            },
            as_json=bool(args.json),
        )
    return EXIT_OK


ALLERGEN_LABEL_NOTICE = (
    "Allergen safety: check the physical package label; third party data may be wrong."
)


async def cmd_safety_trust(args: argparse.Namespace, *, home: Home, runners: CliRunners) -> int:
    from_import = getattr(args, "from_import", None)
    level = AllergenLevel(str(getattr(args, "level", "free") or "free"))
    includes_mc = bool(getattr(args, "includes_may_contain", False))
    note = getattr(args, "note", None)

    grants: list[tuple[SkuId, Eu14Allergen, AllergenLevel, bool, str | None]] = []
    if from_import:
        import_path = Path(str(from_import))
        if not import_path.exists():
            emit_output({"error": f"Import file not found: {import_path}"}, as_json=bool(args.json))
            return EXIT_ERROR
        raw_text = import_path.read_text(encoding="utf-8")
        suffix = import_path.suffix.casefold()
        is_json = suffix == ".json"
        if suffix not in (".json", ".toml"):
            stripped = raw_text.lstrip()
            is_json = stripped.startswith("{") or (
                stripped.startswith("[") and not stripped.startswith("[[")
            )
        if is_json:
            require_tty_or_yes(
                yes=bool(args.yes),
                action="skafferi safety trust",
                target=import_path.name,
                summary=(
                    f"bulk trust allergen grants from {import_path}:\n{raw_text}\n"
                    f"{ALLERGEN_LABEL_NOTICE}"
                ),
            )
            with runners.open_services(home, "rw") as services:
                bulk_res = await services.inventory.confirm_trusted_from_import(
                    authority="local_cli",
                    candidates_path=import_path,
                    candidates_text=raw_text,
                    note=str(note) if note else "Confirmed via skafferi safety trust --from-import",
                )
            emit_output({**bulk_res, "notice": ALLERGEN_LABEL_NOTICE}, as_json=bool(args.json))
            return EXIT_OK

        raw_doc = tomllib.loads(raw_text)
        entries = raw_doc.get("trust", raw_doc.get("items", []))
        if not isinstance(entries, list):
            emit_output(
                {"error": "Import file must contain a [[trust]] or [[items]] array"},
                as_json=bool(args.json),
            )
            return EXIT_ERROR
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                emit_output(
                    {"error": f"TOML trust entry #{idx} must be a table"}, as_json=bool(args.json)
                )
                return EXIT_ERROR
            raw_sid = entry.get("sku_id")
            if isinstance(raw_sid, bool) or not isinstance(raw_sid, int):
                emit_output(
                    {"error": f"TOML trust entry #{idx} has invalid sku_id"},
                    as_json=bool(args.json),
                )
                return EXIT_ERROR
            sid = SkuId(raw_sid)
            raw_codes_obj = entry.get("eu14_codes")
            raw_single = entry.get("eu14_code", entry.get("eu14"))
            codes_list: list[str] = (
                [str(c) for c in raw_codes_obj]
                if isinstance(raw_codes_obj, list)
                else ([str(raw_single)] if raw_single is not None else [])
            )
            if not codes_list:
                emit_output(
                    {"error": f"TOML trust entry #{idx} must specify eu14 or eu14_codes"},
                    as_json=bool(args.json),
                )
                return EXIT_ERROR
            lvl = AllergenLevel(str(entry.get("level", "free")))
            if lvl is AllergenLevel.CONTAINS:
                emit_output(
                    {"error": f"TOML trust entry #{idx} declares level='contains'"},
                    as_json=bool(args.json),
                )
                return EXIT_ERROR
            raw_inc = entry.get("includes_may_contain", False)
            if not isinstance(raw_inc, bool):
                emit_output(
                    {"error": f"TOML trust entry #{idx} includes_may_contain must be a boolean"},
                    as_json=bool(args.json),
                )
                return EXIT_ERROR
            entry_note = str(entry["note"]) if entry.get("note") else note
            grants.extend(
                (sid, Eu14Allergen(code_s), lvl, raw_inc, entry_note) for code_s in codes_list
            )
        require_tty_or_yes(
            yes=bool(args.yes),
            action="skafferi safety trust",
            target=import_path.name,
            summary=(
                f"trust {len(grants)} allergen grant(s) from {import_path}. {ALLERGEN_LABEL_NOTICE}"
            ),
        )
    else:
        if args.sku_id is None or not args.eu14:
            emit_output(
                {"error": "Specify <sku_id> --eu14 CODE or --from-import PATH"},
                as_json=bool(args.json),
            )
            return EXIT_ERROR
        sku_id = SkuId(int(args.sku_id))
        eu14 = Eu14Allergen(str(args.eu14))
        scope = " incl. may_contain" if includes_mc else ""
        require_tty_or_yes(
            yes=bool(args.yes),
            action="skafferi safety trust",
            target=str(int(sku_id)),
            summary=f"trust SKU {sku_id} as {level.value} for {eu14.value}{scope}. "
            f"{ALLERGEN_LABEL_NOTICE}",
        )
        grants.append((sku_id, eu14, level, includes_mc, note))

    results: list[dict[str, object]] = []
    with runners.open_services(home, "rw") as services:
        for sid, eu14, lvl, inc, g_note in grants:
            res = await services.inventory.confirm_trusted_sku(
                authority="local_cli",
                sku_id=sid,
                eu14_code=eu14,
                level=lvl,
                includes_may_contain=inc,
                note=g_note,
            )
            results.append(res)
    emit_output(
        {"trusted": results, "count": len(results), "notice": ALLERGEN_LABEL_NOTICE},
        as_json=bool(args.json),
    )
    return EXIT_OK


async def cmd_safety_rule_relax(
    args: argparse.Namespace,
    *,
    home: Home,
    runners: CliRunners,
) -> int:
    rule_id = str(args.rule_id)
    close_rule = bool(getattr(args, "close", False))
    allow_mc = bool(getattr(args, "allow_may_contain", False))
    if not close_rule and not allow_mc:
        emit_output(
            {"error": "Specify --close or --allow-may-contain to relax a hard rule"},
            as_json=bool(args.json),
        )
        return EXIT_ERROR
    change = "close it" if close_rule else "allow may_contain"
    if close_rule and allow_mc:
        change = "allow may_contain and close it"
    require_tty_or_yes(
        yes=bool(args.yes),
        action="skafferi safety rule-relax",
        target=rule_id,
        summary=f"relax hard rule {rule_id}: {change}",
    )

    with runners.open_services(home, "rw") as services:
        active = list_active_rules(services.db, services.guards.household_id)
        target = next((r for r in active if r.rule_id == rule_id), None)
        if target is None:
            emit_output({"error": f"Active rule not found: {rule_id}"}, as_json=bool(args.json))
            return EXIT_ERROR
        res = await services.inventory.manage_rule(
            authority="local_cli",
            rule_id=target.rule_id,
            kind=cast(Literal["exclude", "prefer", "require", "limit"], target.kind),
            pattern=target.pattern,
            match_on=cast(
                Literal["eu14", "name", "concept", "dept", "dinner_kind", "recipe"],
                target.match_on,
            ),
            severity=target.severity,
            eu14_code=Eu14Allergen(target.eu14_code) if target.eu14_code else None,
            allow_may_contain=True if allow_mc else target.allow_may_contain,
            max_per_week=target.max_per_week,
            weekday=target.weekday,
            member_id=target.member_id,
            reason=str(args.reason or target.reason or "relaxed via local CLI"),
            close=close_rule,
            actor="cli",
            scope="local_cli",
        )
        emit_output(res, as_json=bool(args.json))
    return EXIT_OK


async def cmd_amend(args: argparse.Namespace, *, home: Home, runners: CliRunners) -> int:
    removals: dict[SkuId, int] = {}
    for spec in args.remove or ():
        if ":" in str(spec):
            sid_s, qty_s = str(spec).split(":", 1)
            removals[SkuId(int(sid_s))] = int(qty_s)
        else:
            removals[SkuId(int(spec))] = 1
    if not removals:
        emit_output(
            {"error": "Specify at least one --remove SKU_ID[:QTY]"}, as_json=bool(args.json)
        )
        return EXIT_ERROR
    order_ref = str(args.order_ref)
    items = ", ".join(f"{int(sid)}x{qty}" for sid, qty in removals.items())
    require_tty_or_yes(
        yes=bool(args.yes),
        action="skafferi amend",
        target=order_ref,
        summary=f"remove {items} (sku x qty) from order {order_ref}",
    )
    try:
        with runners.open_services(home, "rw") as services:
            res = await services.cart.amend_order(
                external_ref=str(args.order_ref),
                removals_by_sku=removals,
                authority="local_cli",
            )
            emit_output(res, as_json=bool(args.json))
            return EXIT_OK
    except ServiceError as exc:
        emit_output({"error": exc.code, "message": str(exc)}, as_json=bool(args.json))
        return EXIT_ERROR
