# SPDX-License-Identifier: Apache-2.0

"""English (en) edge locale pack."""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Final
from zoneinfo import ZoneInfo

from skafferi.identity.money import CURRENCY_EXPONENTS, Money
from skafferi.identity.quantity import Dimension, Measure, Quantity
from skafferi.identity.reason import Reason, ReasonParam
from skafferi.locale import LocaleCode

_MONTHS_EN: Final[tuple[str, ...]] = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

_ALLERGEN_NAMES_EN: Final[dict[str, str]] = {
    "gluten": "gluten",
    "crustaceans": "crustaceans",
    "eggs": "eggs",
    "fish": "fish",
    "peanuts": "peanuts",
    "soybeans": "soybeans",
    "milk": "milk",
    "tree_nuts": "tree nuts",
    "celery": "celery",
    "mustard": "mustard",
    "sesame": "sesame",
    "sulphites": "sulphites",
    "lupin": "lupin",
    "molluscs": "molluscs",
}

_CARD_LABELS_EN: Final[dict[str, str]] = {
    "week_title": "Week plan",
    "recipe_title": "Recipe",
    "stock_check_title": "Stock check",
    "swap_picker_title": "Choose replacement",
    "cart_summary_title": "Cart summary",
    "items_count": "{count} items",
    "item_count_one": "1 item",
    "more_items": "+{count} more",
    "have_enough": "Have enough",
    "running_low": "Running low",
    "empty": "Empty",
    "deadline_label": "Deadline",
    "budget_label": "Budget",
    "headroom_label": "Headroom",
    "total_label": "Total",
    "portions_label": "{portions} portions",
    "minutes_label": "{minutes} min",
    "thaw_heading": "Remember to thaw",
    "allergy_heading": "Allergy notice",
    "household_choice": "Your pick",
    "thaw_badge": "Thaw: {item}",
    "ingredients_heading": "Ingredients",
    "steps_heading": "Steps",
    "steps_count": "{count} steps",
    "tips_heading": "Tips",
    "changes_heading": "Changes",
    "lessons_heading": "Learned automatically",
    "replacing_label": "Replacing",
    "empty_week": "No dinners planned yet.",
    "empty_stock_check": "No items to check right now.",
    "empty_options": "No options found.",
    "empty_changes": "No cart changes.",
    "status_planned": "Planned",
    "status_ordered": "Ordered",
    "status_delivered": "Delivered",
    "status_skipped": "Skipped",
    "status_away": "Away",
    "status_missing": "Missing",
    "status_sold_out": "Sold out",
    "ing_bought": "In cart",
    "ing_at_home": "At home",
    "ing_theirs": "Household item",
    "ing_missing": "Missing",
    "last_bought_label": "Last bought",
    "expected_left_label": "Expected left",
    "notify_deadline_1h_title": "Order deadline in 1 hour",
    "notify_deadline_1h_body": "Cutoff at {time}. Check your cart before it locks.",
    "notify_fallback_title": "Fallback cart ready",
    "notify_fallback_body": "Built a staples and dinner cart ahead of the deadline.",
    "notify_unbought_title": "Not in your order",
    "notify_unbought_body": "Dinner on {days} is not covered. Add it before {time}.",
    "notify_missed_title": "Dinner without food",
    "notify_missed_body": "The delivery on {date} comes too late for dinner on {days}.",
    "notify_blocked_title": "Allergy in your order",
    "notify_blocked_body": "Your order holds {items}, against a household rule. Take it out.",
    "notify_fallback_failed_title": "Cart needs you",
    "notify_fallback_failed_body": (
        "The cart could not be made ready on its own. Check it before the deadline."
    ),
    "notify_dinner_title": "Tonight's dinner",
    "notify_thaw_title": "Remember to thaw",
    "notify_budget_title": "Budget check",
    "notify_sold_out_title": "Sold-out item",
    "notify_auth_title": "Store sign-in needed",
    "notify_inbox_error_title": "Skafferi needs attention",
    "notify_inbox_info_title": "Skafferi update",
    "notify_question_title": "Question from Skafferi",
}

_REASON_TEMPLATES_EN: Final[dict[str, str]] = {
    # identity / allergen / instance / legacy
    "allergen.blocked_contains": "Excluded: contains {allergen}",
    "allergen.blocked_may_contain": "Excluded: may contain traces of {allergen}",
    "allergen.may_contain_allowed": "Allowed: may contain traces of {allergen}",
    "allergen.novel_unknown_ask": "New item with unknown {allergen} status; confirm before buying",
    "allergen.source_conflict_ask": "Conflicting {allergen} declarations; confirm before buying",
    "allergen.may_contain_changed": (
        "Now may contain traces of {allergen}; re-confirm before buying"
    ),
    "allergen.trust_revoked": "Excluded: prior approval for {allergen} was revoked",
    "allergen.grandfathered_unknown": "Allowed via prior purchases (unknown {allergen} status)",
    "allergen.third_party_free_unconfirmed": (
        "Third-party data says {allergen}-free; check the package label and confirm"
    ),
    "allergen.human_trusted": "Allowed: manually confirmed by household",
    "allergen.hard_rule_blocked": "Excluded by hard rule: {rule}",
    "instance.decommissioned": "This installation is decommissioned ({moved_to})",
    "legacy.v1_text": "{text}",
    # presence
    "presence.away_clock_paused": "Away: consumption clock paused",
    "presence.covered_no_dinner": "Dinner covered elsewhere",
    "presence.partly_home": "Scaled for those at home ({headcount} people)",
    "presence.guest_headcount_scaled": "Scaled for guests ({headcount} people)",
    "presence.cycle_skipped": "Delivery cycle skipped",
    "presence.special_event_excluded": "Special event excluded from normal consumption",
    # consumption
    "consumption.staple_due": "Staple is projected to run low soon",
    "consumption.staple_stock_covered": "Covered by stock at home",
    "consumption.staple_cold_start_held": "Waiting for more purchases before suggesting",
    "consumption.staple_abandoned_decayed": "Not purchased recently; deprioritized",
    # inventory
    "inventory.pantry_confirmed_empty": "Confirmed empty in pantry",
    "inventory.pantry_dinner_depleted": "Used up by planned dinners",
    "inventory.pantry_covered": "Covered by pantry stock",
    "inventory.keep_on_hand_floor": "Kept at minimum stock level",
    "inventory.weekly_cap_trimmed": "Capped at weekly maximum ({cap})",
    "inventory.weekly_minimum_added": "Added to meet weekly minimum ({minimum})",
    "inventory.human_managed_skipped": "Skipped: managed manually by household",
    "inventory.dinner_allergen_blocked": "Dinner blocked by allergy or safety rule",
    "inventory.stand_in_applied": "Replaced sold-out item with {replacement}",
    "inventory.f13_residual_covered": "Covered by open pack already at home",
    # meals
    "meals.dinner_ingredient": "Ingredient for {dinner}",
    "meals.ingredient_basic_at_home": "Basic ingredient assumed at home",
    "meals.ingredient_habit_skipped": "Usually not bought for this recipe",
    "meals.fallback_selected": "Selected automatically as fallback dinner",
    "meals.freshness_moved": "Moved earlier for freshness",
    "meals.thaw_main_ingredient": "Remember to thaw {ingredient} tomorrow",
    "meals.ingredient_name_mismatch": "Check item: resolved {resolved}, not {spoken}",
    "meals.dinner_dropped_unordered": "Dinner was not ordered",
    # composer
    "composer.budget_exhausted_by_household": (
        "Your own cart items ({household_spend}) fill the budget ({target}); "
        "only locked dinner items remain"
    ),
    "composer.hard_ceiling_human_only": (
        "Your own items exceed the hard ceiling ({ceiling}); no items added"
    ),
    "composer.locked_lines_exceed_budget": (
        "Locked dinner items exceed the hard ceiling ({ceiling}); cart write held"
    ),
    "composer.unpriced_unlocked_dropped": "Dropped because price is unknown under hard ceiling",
    "composer.trimmed_for_budget": "Removed to stay within budget",
    "composer.low_price_coverage": "Low price coverage ({priced_share_pct}% of items priced)",
    "composer.line_capped": "{item}: {needed} needed, the per-line limit is {max_qty}",
    "composer.locked_line_sold_out": "Locked dinner item sold out: {item}",
    "composer.substitution_target_sold_out": "Keeping {original} because {target} is sold out",
    # cart_sync
    "cart_sync.kill_switch_active": "Automated cart writes are disabled",
    "cart_sync.auth_required": "Store sign-in needs renewal",
    "cart_sync.order_already_placed": "An order is already placed for this cycle",
    "cart_sync.ceiling_unconfigured": "Hard ceiling is not configured; write blocked",
    "cart_sync.unpriced_line_fail_closed": "Unknown item price; write blocked",
    "cart_sync.unknown_fee_fail_closed": "Unknown delivery fee; write blocked",
    "cart_sync.ceiling_exceeded": "Cart ({total}) would exceed hard ceiling ({ceiling})",
    "cart_sync.line_qty_exceeded": "Quantity exceeds per-line limit ({max_qty})",
    "cart_sync.sku_sold_out": "Item is sold out: {item}",
    "cart_sync.allergen_blocked": "Blocked by safety or allergy rule",
    "cart_sync.human_edit_preserved": "Preserved your quantity ({quantity})",
    "cart_sync.ceiling_exceeded_held": "Over the spending limit; the cart is left as it was",
    "cart_sync.mass_empty_retained": "Cart is mostly empty; pausing rebuild",
    "cart_sync.drift_detected": "Cart changed concurrently; retry on next check",
    "cart_sync.partial_write_failure": "Some changes could not be saved at the store",
    "cart_sync.budget_watch_trim": "Cart is above target ({target})",
    "cart_sync.budget_watch_add": "Budget headroom available up to {target}",
    # learning
    "learning.refusal_dampened": "Rarely kept; suggested less often",
    "learning.refusal_omitted": "Omitted after repeated removals",
    "learning.qty_capped": "Quantity adjusted to recent purchases ({cap})",
    "learning.swap_learned": "Swapped to preferred alternative {target}",
    "learning.lesson_filed": "New lesson recorded: {summary}",
    "learning.lesson_undone": "Lesson undone",
    "learning.ramp_warm": "High precision; using warm threshold",
    "learning.ramp_cold": "Using conservative cold threshold",
    # replay
    "replay.zero_leak_verified": "Zero future data used during replay",
    "replay.mode_staple_only": "Replay: staples only",
    "replay.mode_oracle_dinner": "Replay: staples with oracle dinners",
    "replay.mode_chronological_learning": "Replay: chronological learning",
}


def _format_decimal_en(value: Decimal) -> str:
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


class EnglishLocale:
    def __init__(self, *, tz: ZoneInfo | None = None) -> None:
        self._tz = tz

    @property
    def code(self) -> LocaleCode:
        return "en"

    def format_money(self, money: Money, /) -> str:
        exp = CURRENCY_EXPONENTS.get(money.currency, 2)
        sign = "-" if money.amount_minor < 0 else ""
        abs_minor = abs(money.amount_minor)
        if exp == 0:
            return f"{sign}{money.currency} {abs_minor:,}"
        divisor = 10**exp
        whole, frac = divmod(abs_minor, divisor)
        if frac == 0:
            return f"{sign}{money.currency} {whole:,}"
        return f"{sign}{money.currency} {whole:,}.{str(frac).zfill(exp)}"

    def _format_measure_milli(
        self, dimension: Dimension, milli: Decimal, *, round_non_exact: bool = False
    ) -> str:
        def _fmt(val: Decimal) -> str:
            if round_non_exact:
                val = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            return _format_decimal_en(val)

        if dimension is Dimension.MASS:
            if milli >= Decimal(1_000_000):
                return f"{_fmt(milli / Decimal(1_000_000))} kg"
            if milli >= Decimal(1_000):
                return f"{_fmt(milli / Decimal(1_000))} g"
            return f"{_fmt(milli)} mg"
        if dimension is Dimension.VOLUME:
            if milli >= Decimal(1_000_000):
                return f"{_fmt(milli / Decimal(1_000_000))} L"
            return f"{_fmt(milli / Decimal(1_000))} mL"
        return f"{_fmt(milli / Decimal(1_000))} pcs"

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
        return f"{day.day} {_MONTHS_EN[day.month]} {day.year}"

    def format_local_time(self, instant: datetime, tz: ZoneInfo, /) -> str:
        local = instant.astimezone(tz)
        return f"{local.hour:02d}:{local.minute:02d}"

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
            return "yes" if value else "no"
        if key == "allergen" and isinstance(value, str):
            return _ALLERGEN_NAMES_EN.get(value, value)
        return str(value)

    def render_reason(self, reason: Reason, /) -> str:
        template = _REASON_TEMPLATES_EN.get(reason.code)
        if template is None:
            raise KeyError(f"Missing en locale template for Reason code: {reason.code!r}")
        params = {key: self._format_param(key, value) for key, value in reason.params.items()}
        return template.format_map(params)

    def card_label(self, key: str, /, **params: object) -> str:
        if key == "items_count" and params.get("count") == 1:
            return _CARD_LABELS_EN["item_count_one"]
        template = _CARD_LABELS_EN.get(key)
        if template is None:
            raise KeyError(f"Missing en card label: {key!r}")
        return template.format_map(params)


EN_LOCALE: Final = EnglishLocale()
SUPPORTED_REASON_CODES_EN: Final[frozenset[str]] = frozenset(_REASON_TEMPLATES_EN)
