# SPDX-License-Identifier: Apache-2.0

"""Norwegian Bokmal (nb) edge locale pack."""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Final
from zoneinfo import ZoneInfo

from skafferi.identity.money import CURRENCY_EXPONENTS, Money
from skafferi.identity.quantity import Dimension, Measure, Quantity
from skafferi.identity.reason import Reason, ReasonParam
from skafferi.locale import LocaleCode

_MONTHS_NB: Final[tuple[str, ...]] = (
    "",
    "januar",
    "februar",
    "mars",
    "april",
    "mai",
    "juni",
    "juli",
    "august",
    "september",
    "oktober",
    "november",
    "desember",
)

_ALLERGEN_NAMES_NB: Final[dict[str, str]] = {
    "gluten": "gluten",
    "crustaceans": "skalldyr",
    "eggs": "egg",
    "fish": "fisk",
    "peanuts": "peanøtter",
    "soybeans": "soya",
    "milk": "melk",
    "tree_nuts": "trenøtter",
    "celery": "selleri",
    "mustard": "sennep",
    "sesame": "sesam",
    "sulphites": "sulfitter",
    "lupin": "lupin",
    "molluscs": "bløtdyr",
}

_CARD_LABELS_NB: Final[dict[str, str]] = {
    "week_title": "Ukesmeny",
    "recipe_title": "Oppskrift",
    "stock_check_title": "Lagersjekk",
    "swap_picker_title": "Velg erstatning",
    "cart_summary_title": "Handlekurv",
    "items_count": "{count} varer",
    "item_count_one": "1 vare",
    "more_items": "+{count} flere",
    "have_enough": "Har nok",
    "running_low": "Lite igjen",
    "empty": "Tomt",
    "deadline_label": "Frist",
    "budget_label": "Budsjett",
    "headroom_label": "Rom igjen",
    "total_label": "Totalt",
    "portions_label": "{portions} porsjoner",
    "minutes_label": "{minutes} min",
    "thaw_heading": "Husk å tine",
    "allergy_heading": "Allergivarsel",
    "household_choice": "Ditt valg",
    "thaw_badge": "Tin: {item}",
    "ingredients_heading": "Ingredienser",
    "steps_heading": "Fremgangsmåte",
    "steps_count": "{count} steg",
    "tips_heading": "Tips",
    "changes_heading": "Endringer",
    "lessons_heading": "Lært automatisk",
    "replacing_label": "Erstatter",
    "empty_week": "Ingen middager planlagt ennå.",
    "empty_stock_check": "Ingen varer å sjekke nå.",
    "empty_options": "Ingen alternativer funnet.",
    "empty_changes": "Ingen endringer i handlekurven.",
    "status_planned": "Planlagt",
    "status_ordered": "Bestilt",
    "status_delivered": "Levert",
    "status_skipped": "Hoppet over",
    "status_away": "Borte",
    "status_missing": "Mangler",
    "status_sold_out": "Utsolgt",
    "ing_bought": "I kurven",
    "ing_at_home": "Hjemme",
    "ing_theirs": "Egen vare",
    "ing_missing": "Mangler",
    "last_bought_label": "Sist kjøpt",
    "expected_left_label": "Anslått igjen",
    "notify_deadline_1h_title": "Bestillingsfrist om 1 time",
    "notify_deadline_1h_body": "Frist {time}. Sjekk handlekurven før bestillingen låses.",
    "notify_fallback_title": "Reservekurv klar",
    "notify_fallback_body": "Satte sammen en reservekurv med basisvarer og middager før fristen.",
    "notify_unbought_title": "Mangler i bestillingen",
    "notify_unbought_body": "Middagen {days} er ikke dekket. Legg den til før {time}.",
    "notify_missed_title": "Middag uten mat",
    "notify_missed_body": "Leveringen {date} kommer for sent til middagen {days}.",
    "notify_blocked_title": "Allergi i bestillingen",
    "notify_blocked_body": "Bestillingen har {items}, som bryter en av reglene deres. Ta det ut.",
    "notify_fallback_failed_title": "Handlekurven trenger deg",
    "notify_fallback_failed_body": (
        "Handlekurven ble ikke klar av seg selv. Sjekk den før fristen."
    ),
    "notify_dinner_title": "Kveldens middag",
    "notify_thaw_title": "Husk å tine",
    "notify_budget_title": "Budsjettvarsel",
    "notify_sold_out_title": "Utsolgt vare",
    "notify_auth_title": "Innlogging må fornyes",
    "notify_inbox_error_title": "Skafferi trenger oppmerksomhet",
    "notify_inbox_info_title": "Oppdatering fra Skafferi",
    "notify_question_title": "Spørsmål fra Skafferi",
}

_REASON_TEMPLATES_NB: Final[dict[str, str]] = {
    # identity / allergen / instance / legacy
    "allergen.blocked_contains": "Utelatt: inneholder {allergen}",
    "allergen.blocked_may_contain": "Utelatt: kan inneholde spor av {allergen}",
    "allergen.may_contain_allowed": "Tillatt: kan inneholde spor av {allergen}",
    "allergen.novel_unknown_ask": "Ny vare med ukjent innhold av {allergen}; bekreft før kjøp",
    "allergen.source_conflict_ask": "Motstridende opplysninger om {allergen}; bekreft før kjøp",
    "allergen.may_contain_changed": "Kan nå inneholde spor av {allergen}; bekreft på nytt",
    "allergen.trust_revoked": "Utelatt: tidligere godkjenning for {allergen} er trukket tilbake",
    "allergen.grandfathered_unknown": "Tillatt via tidligere kjøp (ukjent {allergen}-status)",
    "allergen.third_party_free_unconfirmed": (
        "Tredjepartsdata sier fri for {allergen}; sjekk emballasjen og bekreft"
    ),
    "allergen.human_trusted": "Tillatt: manuelt bekreftet av husstanden",
    "allergen.hard_rule_blocked": "Utelatt etter fast regel: {rule}",
    "instance.decommissioned": "Denne installasjonen er avviklet ({moved_to})",
    "legacy.v1_text": "{text}",
    # presence
    "presence.away_clock_paused": "Bortreist: forbruksklokken er satt på pause",
    "presence.covered_no_dinner": "Middag dekket på annen måte",
    "presence.partly_home": "Skalert for dem som er hjemme ({headcount} personer)",
    "presence.guest_headcount_scaled": "Skalert for gjester ({headcount} personer)",
    "presence.cycle_skipped": "Leveringsperioden hoppes over",
    "presence.special_event_excluded": "Engangshendelse er utelatt fra vanlig forbruk",
    # consumption
    "consumption.staple_due": "Basisvare ser ut til å være tom snart",
    "consumption.staple_stock_covered": "Tilstrekkelig på lager hjemme",
    "consumption.staple_cold_start_held": "Venter på flere kjøp før forslag",
    "consumption.staple_abandoned_decayed": "Ikke kjøpt på lenge; nedprioritert",
    # inventory
    "inventory.pantry_confirmed_empty": "Bekreftet tomt i skapet",
    "inventory.pantry_dinner_depleted": "Brukes opp av planlagte middager",
    "inventory.pantry_covered": "Dekket av beholdningen hjemme",
    "inventory.keep_on_hand_floor": "Holdes på minstelager hjemme",
    "inventory.weekly_cap_trimmed": "Begrenset til ukentlig maksimum ({cap})",
    "inventory.weekly_minimum_added": "Lagt til for ukentlig minimum ({minimum})",
    "inventory.human_managed_skipped": "Hoppet over: kjøpes manuelt av husstanden",
    "inventory.dinner_allergen_blocked": "Middag sperret av allergi- eller sikkerhetsregel",
    "inventory.stand_in_applied": "Erstattet utsolgt vare med {replacement}",
    "inventory.f13_residual_covered": "Dekket av åpen pakke i skap eller kjøleskap",
    # meals
    "meals.dinner_ingredient": "Ingrediens til {dinner}",
    "meals.ingredient_basic_at_home": "Basisvare antatt å være hjemme",
    "meals.ingredient_habit_skipped": "Vanligvis ikke kjøpt til denne retten",
    "meals.fallback_selected": "Valgt automatisk som reservemiddag",
    "meals.freshness_moved": "Flyttet frem for best holdbarhet",
    "meals.thaw_main_ingredient": "Husk å tine {ingredient} i morgen",
    "meals.ingredient_name_mismatch": "Sjekk varen: fant {resolved}, ikke {spoken}",
    "meals.dinner_dropped_unordered": "Middagen ble ikke bestilt",
    # composer
    "composer.budget_exhausted_by_household": (
        "Egne varer ({household_spend}) fyller budsjettet ({target}); "
        "kun låste middagsvarer foreslås"
    ),
    "composer.hard_ceiling_human_only": (
        "Egne varer overstiger maksgrense ({ceiling}); ingen varer legges til"
    ),
    "composer.locked_lines_exceed_budget": (
        "Låste middagsvarer overstiger maksgrense ({ceiling}); forslaget holdes tilbake"
    ),
    "composer.unpriced_unlocked_dropped": "Utelatt fordi prisen er ukjent under maksgrense",
    "composer.trimmed_for_budget": "Fjernet for å holde seg under budsjettet",
    "composer.low_price_coverage": "Lav prisdekning ({priced_share_pct} % av varene har pris)",
    "composer.line_capped": "{item}: trenger {needed}, grensen per vare er {max_qty}",
    "composer.locked_line_sold_out": "Låst middagsvare er utsolgt: {item}",
    "composer.substitution_target_sold_out": "Beholder {original} fordi {target} er utsolgt",
    # cart_sync
    "cart_sync.kill_switch_active": "Automatisk endring er slått av",
    "cart_sync.auth_required": "Innlogging hos butikken må fornyes",
    "cart_sync.order_already_placed": "Bestilling er allerede lagt inn for denne perioden",
    "cart_sync.ceiling_unconfigured": "Maksgrense er ikke satt; skriving er blokkert",
    "cart_sync.unpriced_line_fail_closed": "Ukjent varepris; skriving er blokkert",
    "cart_sync.unknown_fee_fail_closed": "Ukjent leveringsgebyr; skriving er blokkert",
    "cart_sync.ceiling_exceeded": "Handlekurven ({total}) ville oversteget maksgrense ({ceiling})",
    "cart_sync.line_qty_exceeded": "Antall overstiger maks per vare ({max_qty})",
    "cart_sync.sku_sold_out": "Varen er utsolgt: {item}",
    "cart_sync.allergen_blocked": "Sperret av sikkerhets- eller allergiregel",
    "cart_sync.human_edit_preserved": "Beholdt ditt valg ({quantity})",
    "cart_sync.ceiling_exceeded_held": "Over beløpsgrensen; kurven står som den var",
    "cart_sync.mass_empty_retained": "Kurven er nesten tom; venter før den bygges opp igjen",
    "cart_sync.drift_detected": "Handlekurven ble endret underveis; prøver på nytt ved neste sjekk",
    "cart_sync.partial_write_failure": "Noen endringer kunne ikke lagres hos butikken",
    "cart_sync.budget_watch_trim": "Handlekurven ligger over målet ({target})",
    "cart_sync.budget_watch_add": "Det er rom i budsjettet opp til {target}",
    # learning
    "learning.refusal_dampened": "Sjelden ønsket; foreslås sjeldnere",
    "learning.refusal_omitted": "Utelatt etter gjentatte fjerninger",
    "learning.qty_capped": "Mengde justert etter tidligere kjøp ({cap})",
    "learning.swap_learned": "Byttet til foretrukket alternativ {target}",
    "learning.lesson_filed": "Ny læring registrert: {summary}",
    "learning.lesson_undone": "Læring angret",
    "learning.ramp_warm": "Høy treffsikkerhet; bruker varm terskel",
    "learning.ramp_cold": "Bruker forsiktig kald terskel",
    # replay
    "replay.zero_leak_verified": "Ingen fremtidige data brukt i gjennomspillingen",
    "replay.mode_staple_only": "Gjennomspilling: kun basisvarer",
    "replay.mode_oracle_dinner": "Gjennomspilling: basisvarer med fasitmiddager",
    "replay.mode_chronological_learning": "Gjennomspilling: kronologisk læring",
}


def _group_thousands_nb(digits: str) -> str:
    parts: list[str] = []
    while len(digits) > 3:
        parts.append(digits[-3:])
        digits = digits[:-3]
    parts.append(digits)
    return "\u00a0".join(reversed(parts))


def _format_decimal_nb(value: Decimal) -> str:
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",")


class NorwegianLocale:
    def __init__(self, *, tz: ZoneInfo | None = None) -> None:
        self._tz = tz

    @property
    def code(self) -> LocaleCode:
        return "nb"

    def format_money(self, money: Money, /) -> str:
        exp = CURRENCY_EXPONENTS.get(money.currency, 2)
        sign = "-" if money.amount_minor < 0 else ""
        abs_minor = abs(money.amount_minor)
        if exp == 0:
            whole_str = _group_thousands_nb(str(abs_minor))
            suffix = "kr" if money.currency == "NOK" else money.currency
            return f"{sign}{whole_str} {suffix}"
        divisor = 10**exp
        whole, frac = divmod(abs_minor, divisor)
        whole_str = _group_thousands_nb(str(whole))
        suffix = "kr" if money.currency == "NOK" else money.currency
        if frac == 0:
            return f"{sign}{whole_str} {suffix}"
        frac_str = str(frac).zfill(exp)
        return f"{sign}{whole_str},{frac_str} {suffix}"

    def _format_measure_milli(
        self, dimension: Dimension, milli: Decimal, *, round_non_exact: bool = False
    ) -> str:
        def _fmt(val: Decimal) -> str:
            if round_non_exact:
                val = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            return _format_decimal_nb(val)

        if dimension is Dimension.MASS:
            if milli >= Decimal(1_000_000):
                return f"{_fmt(milli / Decimal(1_000_000))} kg"
            if milli >= Decimal(1_000):
                return f"{_fmt(milli / Decimal(1_000))} g"
            return f"{_fmt(milli)} mg"
        if dimension is Dimension.VOLUME:
            if milli >= Decimal(1_000_000):
                return f"{_fmt(milli / Decimal(1_000_000))} l"
            return f"{_fmt(milli / Decimal(1_000))} ml"
        return f"{_fmt(milli / Decimal(1_000))} stk"

    def format_measure(self, measure: Measure, /) -> str:
        return self._format_measure_milli(measure.dimension, Decimal(measure.amount_milli))

    def format_quantity(self, qty: Quantity, /) -> str:
        if qty.pack_count > 1:
            per_pack = Decimal(qty.amount_milli) / Decimal(qty.pack_count)
            non_exact = qty.amount_milli % qty.pack_count != 0
            formatted = self._format_measure_milli(
                qty.dimension, per_pack, round_non_exact=non_exact
            )
            return f"{qty.pack_count} x {formatted}"
        return self.format_measure(qty.net_measure)

    def format_date(self, day: date, /) -> str:
        return f"{day.day}. {_MONTHS_NB[day.month]} {day.year}"

    def format_local_time(self, instant: datetime, tz: ZoneInfo, /) -> str:
        local = instant.astimezone(tz)
        return f"kl. {local.hour:02d}:{local.minute:02d}"

    def _format_param(self, key: str, value: ReasonParam) -> str:
        if isinstance(value, Money):
            return self.format_money(value)
        if isinstance(value, Quantity):
            return self.format_quantity(value)
        if isinstance(value, Measure):
            return self.format_measure(value)
        if isinstance(value, datetime):
            if self._tz is None:
                raise ValueError(
                    f"Cannot format datetime parameter {key!r} without a configured timezone"
                )
            return self.format_local_time(value, self._tz)
        if isinstance(value, date):
            return self.format_date(value)
        if isinstance(value, bool):
            return "ja" if value else "nei"
        if key == "allergen" and isinstance(value, str):
            return _ALLERGEN_NAMES_NB.get(value, value)
        return str(value)

    def render_reason(self, reason: Reason, /) -> str:
        template = _REASON_TEMPLATES_NB.get(reason.code)
        if template is None:
            raise KeyError(f"Missing nb locale template for Reason code: {reason.code!r}")
        params = {key: self._format_param(key, value) for key, value in reason.params.items()}
        return template.format_map(params)

    def card_label(self, key: str, /, **params: object) -> str:
        if key == "items_count" and params.get("count") == 1:
            return _CARD_LABELS_NB["item_count_one"]
        template = _CARD_LABELS_NB.get(key)
        if template is None:
            raise KeyError(f"Missing nb card label: {key!r}")
        return template.format_map(params)


NB_LOCALE: Final = NorwegianLocale()
SUPPORTED_REASON_CODES_NB: Final[frozenset[str]] = frozenset(_REASON_TEMPLATES_NB)
