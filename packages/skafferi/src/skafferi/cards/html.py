# SPDX-License-Identifier: Apache-2.0

"""Compact zero-JS HTML card renderer staying strictly <= 400 LOC and <= 48 KiB (Spec 01 §5.4)."""

import html
import urllib.parse
from collections.abc import Sequence
from typing import Final

from skafferi.locale import Locale
from skafferi.services.views import (
    CardView,
    CartSummaryView,
    RecipeView,
    StockCheckView,
    SwapPickerView,
    WeekView,
)

MAX_HTML_BYTES: Final[int] = 48 * 1024
_SVG_PH: Final = (
    '<div class="ph" aria-hidden="true">'
    '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" '
    'stroke-width="1.6"><rect x="3" y="4" width="18" height="16" rx="2.5"/>'
    '<circle cx="9" cy="10" r="1.8"/><path d="M21 16l-5-5-6 6"/></svg></div>'
)
_CSS: Final = (
    ":root{color-scheme:light dark;--sk-fg:#18181b;--sk-mu:#71717a;--sk-bd:rgba(24,24,27,.11);"
    "--sk-cd:#ffffff;--sk-sb:#f4f4f5;--sk-ac:#2563eb;--sk-ab:rgba(37,99,235,.10);"
    "--sk-ok:#15803d;--sk-ob:rgba(22,163,74,.12);--sk-wn:#b45309;--sk-wb:rgba(217,119,6,.13);"
    "--sk-er:#b91c1c;--sk-eb:rgba(220,38,38,.12);--sk-sh:0 1px 2px rgba(0,0,0,.04)}"
    "@media (prefers-color-scheme:dark){:root{--sk-fg:#f4f4f5;--sk-mu:#a1a1aa;"
    "--sk-bd:rgba(255,255,255,.10);--sk-cd:#18181c;--sk-sb:#222228;--sk-ac:#60a5fa;"
    "--sk-ab:rgba(96,165,250,.15);--sk-ok:#4ade80;--sk-ob:rgba(74,222,128,.14);"
    "--sk-wn:#fbbf24;--sk-wb:rgba(251,191,36,.14);--sk-er:#f87171;--sk-eb:rgba(248,113,113,.15);"
    "--sk-sh:0 1px 2px rgba(0,0,0,.25)}}"
    "*{box-sizing:border-box}"
    "html,body{margin:0;padding:0;background:transparent;color:var(--foreground,var(--sk-fg));"
    "font:14px/1.5 var(--font-sans,ui-sans-serif,system-ui,-apple-system,sans-serif);"
    "-webkit-font-smoothing:antialiased}"
    ".c{width:100%;display:flex;flex-direction:column;gap:10px}"
    ".hd{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}"
    "h1{font-size:17px;font-weight:650;letter-spacing:-.02em;margin:0;line-height:1.25}"
    "h2{font-size:11px;font-weight:650;letter-spacing:.05em;text-transform:uppercase;"
    "margin:0;color:var(--muted-foreground,var(--sk-mu))}"
    ".m{font-size:12px;color:var(--muted-foreground,var(--sk-mu))}"
    ".tb{font-variant-numeric:tabular-nums}"
    ".num{font-family:var(--font-mono,ui-monospace,SFMono-Regular,monospace);"
    "font-variant-numeric:tabular-nums;font-size:12.5px}"
    ".pn{background:var(--card,var(--sk-cd));border:1px solid var(--border,var(--sk-bd));"
    "border-radius:var(--radius,10px);box-shadow:var(--sk-sh);overflow:hidden}"
    ".phdr{display:flex;justify-content:space-between;align-items:center;gap:8px;"
    "padding:9px 14px;border-bottom:1px solid var(--border,var(--sk-bd));"
    "background:var(--secondary,var(--sk-sb))}"
    ".pad{padding:12px 14px}"
    ".bd{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:99px;"
    "font-size:11px;font-weight:600;line-height:1.35;white-space:nowrap;"
    "background:color-mix(in srgb,var(--accent,var(--sk-ac)) 14%,transparent);"
    "color:color-mix(in srgb,var(--accent,var(--sk-ac)) 78%,var(--foreground,var(--sk-fg)))}"
    ".bd.ok{background:color-mix(in srgb,var(--success,var(--sk-ok)) 14%,transparent);"
    "color:var(--success,var(--sk-ok))}"
    ".bd.wn{background:var(--warning-surface,var(--sk-wb));color:var(--warning,var(--sk-wn))}"
    ".bd.er{background:var(--destructive-surface,var(--sk-eb));color:var(--destructive,var(--sk-er))}"
    ".bd.mu{background:var(--secondary,var(--sk-sb));color:var(--muted-foreground,var(--sk-mu));"
    "border:1px solid var(--border,var(--sk-bd))}"
    ".day{display:grid;grid-template-columns:68px 1fr auto;align-items:center;gap:10px;"
    "padding:9px 14px;border-bottom:1px solid var(--border,var(--sk-bd));"
    "box-shadow:inset 3px 0 0 var(--accent,var(--sk-ac))}"
    ".day:last-child{border-bottom:0}"
    ".day.ok{box-shadow:inset 3px 0 0 var(--success,var(--sk-ok))}"
    ".day.mu{box-shadow:inset 3px 0 0 var(--muted-foreground,var(--sk-mu));opacity:.76}"
    ".day.er{box-shadow:inset 3px 0 0 var(--destructive,var(--sk-er))}"
    ".dw{display:flex;flex-direction:column;gap:1px}.dw strong{font-size:12.5px;font-weight:650}"
    ".dw span{font-size:11px;color:var(--muted-foreground,var(--sk-mu))}"
    ".dm{display:flex;align-items:center;gap:10px;min-width:0}"
    ".dt{min-width:0;display:flex;flex-direction:column;gap:3px}"
    ".dt strong{font-size:13.5px;font-weight:600;line-height:1.3;overflow-wrap:anywhere}"
    ".tags{display:flex;flex-wrap:wrap;gap:6px;align-items:center}"
    ".th{width:42px;height:42px;border-radius:7px;object-fit:cover;flex:none;display:block}"
    ".ph{width:42px;height:42px;border-radius:7px;flex:none;display:flex;align-items:center;"
    "justify-content:center;background:var(--secondary,var(--sk-sb));"
    "color:var(--muted-foreground,var(--sk-mu));border:1px solid var(--border,var(--sk-bd))}"
    ".hero{display:flex;gap:14px;align-items:flex-start;padding:14px}"
    ".hero .th,.hero .ph{width:68px;height:68px;border-radius:9px}"
    ".hbody{flex:1;min-width:0;display:flex;flex-direction:column;gap:6px}"
    ".al{padding:9px 12px 9px 14px;border-radius:8px;font-size:12.5px;line-height:1.45;"
    "border:1px solid var(--border,var(--sk-bd))}"
    ".al.wn{background:var(--warning-surface,var(--sk-wb));color:var(--warning,var(--sk-wn));"
    "box-shadow:inset 3px 0 0 var(--warning,var(--sk-wn))}"
    ".al.er{background:var(--destructive-surface,var(--sk-eb));color:var(--destructive,var(--sk-er));"
    "box-shadow:inset 3px 0 0 var(--destructive,var(--sk-er))}"
    ".cook{display:grid;grid-template-columns:minmax(225px,39%) 1fr;gap:10px;align-items:start}"
    ".irw{display:flex;align-items:baseline;justify-content:space-between;gap:8px;"
    "padding:7.5px 14px;border-bottom:1px solid var(--border,var(--sk-bd));font-size:13px}"
    ".irw:last-child{border-bottom:0}.il{display:flex;align-items:baseline;gap:8px;min-width:0}"
    ".chk{width:13px;height:13px;border-radius:3.5px;flex:none;transform:translateY(1.5px);"
    "border:1.5px solid color-mix(in srgb,var(--muted-foreground,var(--sk-mu)) 58%,transparent)}"
    ".ir{display:flex;align-items:center;gap:6px;flex:none}"
    ".dot{width:7px;height:7px;border-radius:99px;background:var(--accent,var(--sk-ac));flex:none}"
    ".dot.ok{background:var(--success,var(--sk-ok))}.dot.er{background:var(--destructive,var(--sk-er))}"
    ".dot.at{background:transparent;border:1.5px solid var(--muted-foreground,var(--sk-mu))}"
    ".steps{list-style:none;margin:0;padding:12px 14px;display:flex;flex-direction:column;gap:12px}"
    ".st{display:grid;grid-template-columns:24px 1fr;gap:10px;align-items:start;"
    "font-size:13.5px;line-height:1.62}"
    ".sn{width:24px;height:24px;border-radius:7px;display:flex;align-items:center;"
    "justify-content:center;font-size:11.5px;font-weight:700;font-variant-numeric:tabular-nums;"
    "background:color-mix(in srgb,var(--accent,var(--sk-ac)) 15%,transparent);"
    "color:color-mix(in srgb,var(--accent,var(--sk-ac)) 78%,var(--foreground,var(--sk-fg)))}"
    ".tips{background:var(--secondary,var(--sk-sb));border:1px solid var(--border,var(--sk-bd));"
    "border-radius:var(--radius,10px);padding:11px 14px}"
    ".tips ul{margin:6px 0 0;padding-left:18px;font-size:13px;line-height:1.5}"
    ".tips li{margin:3px 0}.rw{display:flex;justify-content:space-between;align-items:center;"
    "gap:10px;padding:9px 14px;border-bottom:1px solid var(--border,var(--sk-bd))}"
    ".rw:last-child{border-bottom:0}"
    ".kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));"
    "border-bottom:1px solid var(--border,var(--sk-bd))}"
    ".kp{padding:11px 14px;border-right:1px solid var(--border,var(--sk-bd))}"
    ".kp:last-child{border-right:0}"
    ".kp .v{font-size:18px;font-weight:700;letter-spacing:-.02em;margin-top:2px}"
    ".ch{display:flex;gap:5px;flex-wrap:wrap;margin-top:6px}"
    ".ch span{border:1px solid var(--border,var(--sk-bd));background:var(--secondary,var(--sk-sb));"
    "border-radius:99px;padding:2px 9px;font-size:11px;color:var(--foreground,var(--sk-fg))}"
    ".pos{color:var(--success,var(--sk-ok))}.neg{color:var(--warning,var(--sk-wn))}"
    "@media (max-width:560px){.cook{grid-template-columns:1fr}"
    ".day{grid-template-columns:1fr auto;gap:5px 8px;padding:9px 12px}"
    ".dw{grid-column:1;grid-row:1;flex-direction:row;align-items:baseline;gap:6px}"
    ".day>.bd{grid-column:2;grid-row:1;justify-self:end}"
    ".dm{grid-column:1 / -1;grid-row:2}"
    ".hero{padding:12px}.kpi{grid-template-columns:1fr}.kp{border-right:0;"
    "border-bottom:1px solid var(--border,var(--sk-bd))}.kp:last-child{border-bottom:0}}"
)


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _safe_img(url: str | None, image_hosts: frozenset[str], alt: str) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() == "https"
        and parsed.username is None
        and parsed.password is None
        and host in image_hosts
    ):
        return f'<img class="th" src="{_esc(url)}" alt="{_esc(alt)}" loading="lazy">'
    return _SVG_PH


def _tone(status: str) -> str:
    if status in ("ordered", "delivered", "bought"):
        return "ok"
    if status in ("sold_out", "missing"):
        return "er"
    if status == "at_home":
        return "at"
    return "mu" if status in ("skipped", "away") else ""


def _pill(text: str, cls: str = "bd mu") -> str:
    return f'<span class="{cls}">{_esc(text)}</span>'


def _doc(locale: Locale, title: str, body: str) -> str:
    return (
        f'<!doctype html><html lang="{_esc(locale.code)}"><head><meta charset="utf-8">'
        f"<title>{_esc(title)}</title><style>{_CSS}</style></head>"
        f'<body><div class="c">{body}</div></body></html>'
    )


def _clip(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 1].rstrip() + "…"


def _truncate_list(items: Sequence[str], max_items: int, locale: Locale) -> list[str]:
    shown = list(items[:max_items])
    extra = len(items) - len(shown)
    if extra > 0:
        shown.append(
            f'<div class="pad m">{_esc(locale.card_label("more_items", count=extra))}</div>'
        )
    return shown


def _render_week(view: WeekView, locale: Locale, image_hosts: frozenset[str], limit: int) -> str:
    title = locale.card_label("week_title")
    meta = (
        f"{locale.card_label('deadline_label')}: {view.deadline_local}"
        if view.deadline_local
        else locale.format_date(view.anchor_on)
    )
    hdr = f'<div class="hd"><h1>{_esc(title)}</h1>{_pill(meta, "bd mu tb")}</div>'
    if not view.days:
        empty = _esc(locale.card_label("empty_week"))
        return _doc(locale, title, f'{hdr}<div class="pn pad m">{empty}</div>')
    rows: list[str] = []
    for day in view.days:
        tone = _tone(day.status)
        meta_txt: list[str] = []
        if day.minutes is not None:
            meta_txt.append(locale.card_label("minutes_label", minutes=day.minutes))
        if day.portions:
            meta_txt.append(locale.card_label("portions_label", portions=day.portions))
        pills: list[str] = []
        if meta_txt:
            pills.append(f'<span class="m tb">{_esc(" · ".join(meta_txt))}</span>')
        if day.chosen_by == "household":
            pills.append(_pill(locale.card_label("household_choice")))
        if day.thaw:
            pills.append(_pill(locale.card_label("thaw_badge", item=day.thaw[0]), "bd wn"))
        img = _safe_img(day.image_url, image_hosts, day.title) if day.recipe_id else ""
        short_date = f"{day.plan_date.day:02d}.{day.plan_date.month:02d}"
        cls = f"day {tone}" if tone else "day"
        tags = f'<div class="tags">{"".join(pills)}</div>' if pills else ""
        st_cls = f"bd {tone}" if tone else "bd"
        rows.append(
            f'<div class="{cls}"><div class="dw"><strong>{_esc(day.weekday[:3])}</strong>'
            f'<span class="tb">{_esc(short_date)}</span></div><div class="dm">{img}'
            f'<div class="dt"><strong>{_esc(day.title)}</strong>{tags}</div></div>'
            f'<span class="{st_cls}">{_esc(locale.card_label(f"status_{day.status}"))}</span></div>'
        )
    grid = "".join(_truncate_list(rows, limit, locale))
    return _doc(locale, title, f'{hdr}<div class="pn">{grid}</div>')


def _render_recipe(
    view: RecipeView, locale: Locale, image_hosts: frozenset[str], limit: int
) -> str:
    pills: list[str] = []
    if view.minutes is not None:
        pills.append(_pill(locale.card_label("minutes_label", minutes=view.minutes), "bd mu tb"))
    if view.portions:
        pills.append(_pill(locale.card_label("portions_label", portions=view.portions)))
    if view.difficulty:
        pills.append(_pill(view.difficulty, "bd"))
    img = _safe_img(view.image_url, image_hosts, view.title)
    intro_cap = 1200 if limit >= 10 else (300 if limit > 0 else 0)
    intro = (
        f'<div class="m">{_esc(_clip(view.intro, intro_cap))}</div>'
        if view.intro and intro_cap
        else ""
    )
    out = [
        f'<div class="pn"><div class="hero">{img}<div class="hbody">'
        f'<h1>{_esc(_clip(view.title, 200))}</h1><div class="tags">{"".join(pills)}</div>'
        f"{intro}</div></div></div>"
    ]
    if view.allergy_notes:
        out.append(
            f'<div class="al er"><strong>{_esc(locale.card_label("allergy_heading"))}:</strong> '
            f"{_esc(_clip('; '.join(view.allergy_notes), 4000))}</div>"
        )
    if view.thaw and limit > 0:
        out.append(
            f'<div class="al wn"><strong>{_esc(locale.card_label("thaw_heading"))}:</strong> '
            f"{_esc(_clip(', '.join(view.thaw), 600))}</div>"
        )
    ing_rows = []
    for ing in view.ingredients:
        t = _tone(ing.status)
        amt = f'<span class="num m">{_esc(ing.amount)}</span>' if ing.amount else ""
        st_lbl = locale.card_label(f"ing_{ing.status}")
        indicator = (
            _pill(st_lbl, "bd er")
            if ing.status == "missing"
            else f'<span class="dot {t}" title="{_esc(st_lbl)}"></span>'
        )
        ing_rows.append(
            f'<div class="irw"><span class="il"><span class="chk" aria-hidden="true"></span>'
            f"<span>{_esc(ing.label)}</span></span>"
            f'<span class="ir">{amt}{indicator}</span></div>'
        )
    ing_panel = (
        f'<div class="pn"><div class="phdr">'
        f"<h2>{_esc(locale.card_label('ingredients_heading'))}</h2>"
        f'<span class="m tb">{len(view.ingredients)}</span></div>'
        f"{''.join(_truncate_list(ing_rows, limit, locale))}</div>"
    )
    if view.steps:
        steps = [
            f'<li class="st"><span class="sn">{i}</span><span>{_esc(s)}</span></li>'
            for i, s in enumerate(view.steps[:limit], start=1)
        ]
        steps_cnt = locale.card_label("steps_count", count=len(view.steps))
        steps_panel = (
            f'<div class="pn"><div class="phdr">'
            f"<h2>{_esc(locale.card_label('steps_heading'))}</h2>"
            f'<span class="m tb">{_esc(steps_cnt)}</span></div>'
            f'<ol class="steps">{"".join(steps)}</ol></div>'
        )
        out.append(f'<div class="cook">{ing_panel}{steps_panel}</div>')
    else:
        out.append(ing_panel)
    if view.tips:
        tips = [f"<li>{_esc(tip)}</li>" for tip in view.tips[:limit]]
        out.append(
            f'<div class="tips"><h2>{_esc(locale.card_label("tips_heading"))}</h2>'
            f"<ul>{''.join(tips)}</ul></div>"
        )
    return _doc(locale, view.title, "".join(out))


def _render_stock_check(view: StockCheckView, locale: Locale, limit: int) -> str:
    title = locale.card_label("stock_check_title")
    hdr = f'<div class="hd"><h1>{_esc(title)}</h1></div>'
    if not view.items:
        empty = _esc(locale.card_label("empty_stock_check"))
        return _doc(locale, title, f'{hdr}<div class="pn pad m">{empty}</div>')
    chips = (
        f'<div class="ch"><span>{_esc(locale.card_label("have_enough"))}</span>'
        f"<span>{_esc(locale.card_label('running_low'))}</span>"
        f"<span>{_esc(locale.card_label('empty'))}</span></div>"
    )
    rows = [
        f'<div class="rw"><div><strong>{_esc(it.label)}</strong>'
        f'<div class="m tb">{_esc(locale.card_label("last_bought_label"))}: '
        f"{_esc(locale.format_date(it.last_bought_on) if it.last_bought_on else '-')} · "
        f"{_esc(locale.card_label('expected_left_label'))}: {_esc(it.expected_left)}</div>"
        f"{chips}</div>{_pill(locale.format_money(it.mistake_cost), 'bd mu num')}</div>"
        for it in view.items
    ]
    body = "".join(_truncate_list(rows, min(limit, 10), locale))
    return _doc(locale, title, f'{hdr}<div class="pn">{body}</div>')


def _render_swap_picker(view: SwapPickerView, locale: Locale, limit: int) -> str:
    title = locale.card_label("swap_picker_title")
    rep = f"{locale.card_label('replacing_label')}: {view.replacing}"
    hdr = f'<div class="hd"><h1>{_esc(title)}</h1>{_pill(rep)}</div>'
    if not view.options:
        empty = _esc(locale.card_label("empty_options"))
        return _doc(locale, title, f'{hdr}<div class="pn pad m">{empty}</div>')
    rows: list[str] = []
    for opt in view.options:
        diff_html = ""
        if opt.price_diff is not None:
            sign = "+" if opt.price_diff.amount_minor > 0 else ""
            d_cls = "pos" if opt.price_diff.amount_minor <= 0 else "neg"
            txt = sign + locale.format_money(opt.price_diff)
            diff_html = f'<span class="num {d_cls}">{_esc(txt)}</span>'
        rows.append(
            f'<div class="rw"><div><strong>{_esc(opt.title)}</strong>'
            f'<div class="m">{_esc(locale.render_reason(opt.why))}</div></div>{diff_html}</div>'
        )
    body = "".join(_truncate_list(rows, min(limit, 5), locale))
    return _doc(locale, title, f'{hdr}<div class="pn">{body}</div>')


def _render_cart_summary(view: CartSummaryView, locale: Locale, limit: int) -> str:
    title = locale.card_label("cart_summary_title")
    cnt = locale.card_label("items_count", count=view.lines_count)
    hdr = f'<div class="hd"><h1>{_esc(title)}</h1>{_pill(cnt, "bd mu tb")}</div>'
    kpis = [
        f'<div class="kp"><div class="m">{_esc(locale.card_label("total_label"))}</div>'
        f'<div class="v tb">{_esc(locale.format_money(view.total))}</div></div>'
    ]
    if view.budget is not None:
        kpis.append(
            f'<div class="kp"><div class="m">{_esc(locale.card_label("budget_label"))}</div>'
            f'<div class="v tb">{_esc(locale.format_money(view.budget))}</div></div>'
        )
    if view.headroom is not None:
        h_cls = "pos" if view.headroom.amount_minor >= 0 else "neg"
        kpis.append(
            f'<div class="kp"><div class="m">{_esc(locale.card_label("headroom_label"))}</div>'
            f'<div class="v tb {h_cls}">{_esc(locale.format_money(view.headroom))}</div></div>'
        )
    if not view.changes:
        changes_body = f'<div class="pad m">{_esc(locale.card_label("empty_changes"))}</div>'
    else:
        rows = [
            f'<div class="rw"><div><strong>{_esc(ch.label)}</strong>'
            f'<div class="m">{_esc(locale.render_reason(ch.why))}</div></div>'
            f"{_pill(ch.change, 'bd num')}</div>"
            for ch in view.changes
        ]
        changes_body = "".join(_truncate_list(rows, min(limit, 12), locale))
    out = [
        hdr,
        f'<div class="pn"><div class="kpi">{"".join(kpis)}</div>'
        f'<div class="phdr"><h2>{_esc(locale.card_label("changes_heading"))}</h2></div>'
        f"{changes_body}</div>",
    ]
    if view.auto_lessons:
        les_items = [f"<li>{_esc(les.summary)}</li>" for les in view.auto_lessons[:limit]]
        out.append(
            f'<div class="tips"><h2>{_esc(locale.card_label("lessons_heading"))}</h2>'
            f"<ul>{''.join(les_items)}</ul></div>"
        )
    return _doc(locale, title, "".join(out))


def render_html(
    view: CardView,
    *,
    locale: Locale,
    image_hosts: frozenset[str] = frozenset(),
) -> str:
    """Render an allowlisted CardView to <= 48 KiB self-contained zero-JS HTML."""
    for limit in (40, 20, 10, 5, 2, 0):
        if isinstance(view, WeekView):
            rendered = _render_week(view, locale, image_hosts, limit)
        elif isinstance(view, RecipeView):
            rendered = _render_recipe(view, locale, image_hosts, limit)
        elif isinstance(view, StockCheckView):
            rendered = _render_stock_check(view, locale, limit)
        elif isinstance(view, SwapPickerView):
            rendered = _render_swap_picker(view, locale, limit)
        else:
            rendered = _render_cart_summary(view, locale, limit)
        if len(rendered.encode("utf-8")) <= MAX_HTML_BYTES:
            return rendered
    if isinstance(view, RecipeView):
        al = (
            f'<div class="al er"><strong>{_esc(locale.card_label("allergy_heading"))}:</strong> '
            f"{_esc(_clip('; '.join(view.allergy_notes), 2000))}</div>"
            if view.allergy_notes
            else ""
        )
        return _doc(
            locale,
            _clip(view.title, 200),
            f'<div class="pn pad"><h1>{_esc(_clip(view.title, 200))}</h1></div>{al}',
        )
    return _doc(locale, locale.card_label("cart_summary_title"), "")
