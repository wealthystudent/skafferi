# SPDX-License-Identifier: Apache-2.0

"""The recipe page: one fixed template owned by Skafferi, filled with card data on every read.

This is the one deliberate exception to zero-JS cards: the page has its own inline script for
ticking steps and cooking mode. Data only enters through an escaped JSON block, and the page
makes no remote requests (its CSP forbids them).
"""

import contextlib
import html
import json
import math
import os
import tempfile
from datetime import datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Final

from skafferi.meals.recipe_card import ShownCard

_TEMPLATE_NAME: Final = "recipe_template.html"
_KEEP_FOR: Final = timedelta(days=3)
MIN_HEIGHT: Final = 80
MAX_HEIGHT: Final = 2000


def _template() -> str:
    return resources.files("skafferi.cards").joinpath(_TEMPLATE_NAME).read_text(encoding="utf-8")


def script_safe_json(data: object) -> str:
    """JSON that can sit inside <script> without ending it or opening markup."""
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def page_data(shown: ShownCard) -> dict[str, object]:
    return {
        "title": shown.title,
        "lead": shown.lead,
        "minutes": shown.minutes,
        "portions": shown.portions_label,
        "groups": [
            {
                "name": name,
                "items": [
                    {"name": i.name, "amount": i.amount, **({"missing": True} if i.missing else {})}
                    for i in items
                ],
            }
            for name, items in shown.groups
        ],
        "steps": [
            {
                "text": s.text,
                **({"minutes": s.minutes} if s.minutes else {}),
                **({"tip": s.tip} if s.tip else {}),
            }
            for s in shown.steps
        ],
    }


def render_recipe_page(shown: ShownCard) -> str:
    """Fill the template. The model never writes or copies this HTML."""
    return (
        _template()
        .replace("{{TITLE}}", html.escape(shown.title, quote=True))
        .replace("{{RECIPE_JSON}}", script_safe_json(page_data(shown)))
    )


def _lines(text: str, chars_per_line: float) -> int:
    return max(1, math.ceil(len(text) / chars_per_line))


def estimate_height(shown: ShownCard) -> int:
    """Frame height at the 728 px reply width (two columns). Phones scroll past it."""
    header = 40 + 26 * _lines(shown.title, 58) + 8 + 24 * _lines(shown.lead, 70) + 12 + 44
    left = 30.0
    for name, items in shown.groups:
        left += (20 if name else 0) + 16
        left += sum(37 * _lines(f"{i.name} {i.amount}", 26) for i in items)
    if any(i.missing for _, items in shown.groups for i in items):
        left += 70
    right = 44.0
    for s in shown.steps:
        visible = s.text.replace("**", "")
        right += 24 * _lines(visible, 48) + 12
        if s.tip:
            right += 3 + 20.3 * _lines(s.tip, 50)
    total = header + 22 + max(left, right) + 24
    return int(min(MAX_HEIGHT, max(MIN_HEIGHT, round(total))))


def write_page(page: str, out_dir: Path, name: str, *, now: datetime) -> Path:
    """Write the page atomically as a world-readable file and prune old ones."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(PermissionError):
        out_dir.chmod(0o755)
    target = out_dir / f"{name}.html"
    fd, tmp = tempfile.mkstemp(prefix=".recipe-", suffix=".html", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(page)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    cutoff = now.timestamp() - _KEEP_FOR.total_seconds()
    for old in [*out_dir.glob("recipe-*.html"), *out_dir.glob("card-*.html")]:
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            continue
    return target
