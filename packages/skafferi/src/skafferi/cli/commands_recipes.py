# SPDX-License-Identifier: Apache-2.0

"""`skafferi recipes ...`: the background writer's side of the polish queue, imports and checks."""

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

from skafferi.cards.recipe_page import estimate_height, render_recipe_page, write_page
from skafferi.cli.runners import EXIT_OK, CliRunners, emit_output
from skafferi.config.home import Home, resolve_cards_dirs
from skafferi.services.guards import ServiceError
from skafferi.services.recipes import summary_line
from skafferi.store.recipe_cards import list_written_recipe_ids

EXIT_REJECTED = 3


def add_recipes_parser(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    p = sub.add_parser("recipes", help="Recipe cards: writer queue, import and preview")
    rs = p.add_subparsers(dest="recipes_cmd", required=True)
    p_next = rs.add_parser("next-job", help="Claim the next writing job (waits up to --wait s)")
    p_next.add_argument("--wait", type=float, default=0.0)
    p_save = rs.add_parser("save-job", help="Check and save a written card (JSON on stdin)")
    p_save.add_argument("job_id", type=int)
    p_save.add_argument("--attempt", type=int, default=None, help="Claim token from next-job")
    p_save.add_argument("--model", required=True)
    p_save.add_argument("--fallback", action="store_true")
    p_save.add_argument("--file", default="-")
    p_fail = rs.add_parser("fail-job", help="Give a job back to the queue with an error")
    p_fail.add_argument("job_id", type=int)
    p_fail.add_argument("--attempt", type=int, default=None, help="Claim token from next-job")
    p_fail.add_argument("--error", required=True)
    p_imp = rs.add_parser("import", help="Save a ready card as is (after the same checks)")
    p_imp.add_argument("file")
    p_imp.add_argument("--type", default="dinner")
    p_imp.add_argument("--alias", action="append", default=[])
    p_imp.add_argument("--recipe-id", default=None)
    p_q = rs.add_parser("polish", help="Queue polishing for recipes (planned week by default)")
    p_q.add_argument("recipe_ids", nargs="*")
    p_q.add_argument("--all-written", action="store_true", help="Every recipe with old text")
    p_type = rs.add_parser("set-type", help="Set the type and aliases of a recipe")
    p_type.add_argument("recipe_id")
    p_type.add_argument("type")
    p_type.add_argument("--alias", action="append", default=[])
    p_show = rs.add_parser("show", help="Find a recipe and write its page like show_recipe")
    p_show.add_argument("query")
    p_show.add_argument("--portions", type=float, default=None)
    p_show.add_argument("--out", default=None)
    rs.add_parser("status", help="Queue counts")


def _read_body(src: str) -> dict[str, object]:
    raw = sys.stdin.read() if src == "-" else Path(src).read_text(encoding="utf-8")
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ServiceError("recipes.invalid_card", "card must be a JSON object")
    return body


def cmd_recipes(args: argparse.Namespace, *, home: Home, runners: CliRunners) -> int:
    as_json = bool(getattr(args, "json", True))
    sub = str(args.recipes_cmd)
    if sub == "next-job":
        with runners.open_services(home, "rw") as services:
            deadline = services.clock.monotonic() + max(0.0, float(args.wait))
            while True:
                brief = services.recipes.claim()
                if brief is not None:
                    emit_output(
                        {
                            "job": {
                                "job_id": brief.job_id,
                                "attempt": brief.attempt,
                                "recipe_id": brief.recipe_id,
                                "kind": brief.kind,
                                "system": brief.system,
                                "prompt": brief.prompt,
                                "schema": brief.schema,
                            }
                        },
                        as_json=True,
                    )
                    return EXIT_OK
                if services.clock.monotonic() >= deadline:
                    emit_output({"job": None}, as_json=True)
                    return EXIT_OK
                time.sleep(1.0)
    with runners.open_services(home, "rw") as services:
        if sub == "save-job":
            res = services.recipes.save_result(
                int(args.job_id),
                _read_body(str(args.file)),
                model=str(args.model),
                fallback=bool(args.fallback),
                attempt=args.attempt,
            )
            emit_output(res, as_json=True)
            return EXIT_OK if res.get("saved") else EXIT_REJECTED
        if sub == "fail-job":
            emit_output(
                services.recipes.fail(int(args.job_id), str(args.error), attempt=args.attempt),
                as_json=True,
            )
            return EXIT_OK
        if sub == "import":
            res = services.recipes.import_card(
                _read_body(str(args.file)),
                recipe_id=args.recipe_id,
                recipe_type=str(args.type),
                aliases=list(args.alias),
            )
            emit_output(res, as_json=as_json)
            return EXIT_OK if res.get("saved") else EXIT_REJECTED
        if sub == "polish":
            ids = list(args.recipe_ids)
            if args.all_written:
                ids.extend(list_written_recipe_ids(services.db, services.guards.household_id))
            queued = (
                services.recipes.ensure_polished(ids)
                if ids
                else services.recipes.ensure_week_polished()
            )
            emit_output({"queued": queued}, as_json=as_json)
            return EXIT_OK
        if sub == "set-type":
            res = services.recipes.change_recipe(
                str(args.recipe_id), recipe_type=str(args.type), aliases=list(args.alias)
            )
            emit_output(res, as_json=as_json)
            return EXIT_OK
        if sub == "show":
            shown = services.recipes.show(query=str(args.query), portions=args.portions)
            if shown.shown is None:
                emit_output(
                    {
                        "status": shown.status,
                        "message": shown.message,
                        "choices": [c.title for c in shown.choices],
                    },
                    as_json=as_json,
                )
                return EXIT_OK
            out = Path(args.out) if args.out else resolve_cards_dirs(home)[0]
            path = write_page(
                render_recipe_page(shown.shown),
                out,
                "recipe-" + hashlib.sha256(str(shown.recipe_id).encode()).hexdigest()[:16],
                now=services.clock.now(),
            )
            emit_output(
                {
                    "path": str(path),
                    "height": estimate_height(shown.shown),
                    "summary": summary_line(shown),
                },
                as_json=as_json,
            )
            return EXIT_OK
        emit_output(services.recipes.queue_counts(), as_json=as_json)
        return EXIT_OK
