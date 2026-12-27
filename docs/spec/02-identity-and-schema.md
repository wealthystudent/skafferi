# skafferi v2 Spec 02: Identity, Domain Types, Schema & v1 Importer

Implementation-ready specification of `skafferi.identity`, the unified purchase model, the atomic squashed v2 SQLite DDL (`001_initial.sql`), the canonical table and column index for Specs 03 and 04, and the one-way v1-to-v2 `skafferi.db` importer.

Companion spec: `01-architecture-and-workspace.md` owns workspace layout, `import-linter` contracts, `$SKAFFERI_HOME`, `config.toml`, secrets, runtime, `skafferi.cards`, `CalendarSource`, and `Notifier`. Every module name, enum value, table name, column name, and sentinel rule referenced in Spec 01 is defined authoritatively here. Citations to v1 are relative to the v1 repository root (`v1:src/...`, `v1:docs/...`). Spec 00 invariants are cited as `00 §n.n`; Spec 01 sections are cited as `01 §n.n`.

---

## 0. Scope & Conventions

* **Normative words:** **MUST**, **MUST NOT**, **SHOULD** are normative.
* **Domain purity (`01 §2.3`):** `skafferi.identity` is the lowest domain layer. It imports only the Python standard library (`dataclasses`, `datetime`, `decimal`, `enum`, `re`, `typing`, `collections.abc`) and never reads clocks, environment variables, files, or SQLite.
* **Time representation (`01 §0.3`):** All SQLite timestamps (`*_at`) are UTC ISO-8601 strings ending in `Z` (`YYYY-MM-DDTHH:MM:SSZ`). All local calendar days (`*_on`, `plan_date`, `slot_date`, `cycle_anchor_on`) are ISO dates (`YYYY-MM-DD`) interpreted in the household's IANA timezone.
* **Exact arithmetic:** All monetary values are integer minor units (`*_minor INTEGER`) paired with ISO-4217 currency. All physical quantities and line counts are exact integers in thousandths of base units (`*_milli INTEGER`). Python `float` is never used for money, pack quantities, or line totals.

---

## 1. Identity Domain Types (`skafferi.identity`)

### 1.1 Core Identifiers, `Store`, and `Sku`

```python
# packages/skafferi/src/skafferi/identity/ids.py
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, NewType

SkuId = NewType("SkuId", int)          # positive surrogate PK; never exposed as a store API ID
ItemId = NewType("ItemId", int)        # positive surrogate PK; conservative rebuy-equivalent product
HouseholdId = NewType("HouseholdId", str)
StoreKey = NewType("StoreKey", str)

HOUSEHOLD_ID_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
STORE_KEY_RE: Final = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
RESERVED_STORE_KEYS: Final = frozenset({"own"})


class StoreKind(StrEnum):              # == skafferi.providers.registry.ProviderKind (01 §1.5)
    CART_STORE = "cart_store"
    RECEIPT_SOURCE = "receipt_source"
    ENRICHER = "enricher"
    FIXTURE = "fixture"


def validate_household_id(raw: str) -> HouseholdId:
    if not HOUSEHOLD_ID_RE.fullmatch(raw):
        raise ValueError(f"Invalid HouseholdId: {raw!r}")
    return HouseholdId(raw)


def validate_store_key(raw: str) -> StoreKey:
    if not STORE_KEY_RE.fullmatch(raw) or raw in RESERVED_STORE_KEYS:
        raise ValueError(f"Invalid StoreKey: {raw!r}")
    return StoreKey(raw)


@dataclass(frozen=True, slots=True)
class StoreRef:
    store_key: StoreKey
    ref: str                           # opaque non-empty provider SKU identifier, 1..128 chars

    def __post_init__(self) -> None:
        validate_store_key(self.store_key)
        if not self.ref or len(self.ref) > 128 or self.ref != self.ref.strip():
            raise ValueError(f"Invalid opaque store ref: {self.ref!r}")
```

Invariants:

1. **Internal vs external IDs:** Core engines key products strictly by `SkuId` (internal `INTEGER` surrogate) or `ItemId`. Provider identifiers live exclusively in `sku(store_key, ref)` with `UNIQUE (store_key, ref)` and `ref TEXT NOT NULL`. Core code MUST NOT parse `ref` as an integer. An Oda product ID `12345` is stored as `store_key = 'oda'`, `ref = '12345'`; a receipt-only or future-store SKU with an alphanumeric code is stored identically.
2. **Household isolation:** `HouseholdId` matches `^[a-z0-9][a-z0-9_-]{0,31}$` (`01 §3.2`). Every household-scoped table carries `household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE`.
3. **Store registration:** Every `store_key` referenced in `sku`, `purchase_event`, `cart_proposals`, `cart_baseline`, `human_cart_edits`, `order_amendments`, and `dinner_pages` MUST exist in `store(store_key)` with `kind IN ('cart_store', 'receipt_source', 'enricher', 'fixture')`. `'own'` is reserved for household-authored recipes (`recipes.source = 'own'`) and MUST NOT be registered as a `store_key` (`01 §1.5`).

---

### 1.2 GTIN Validation (`Gtin`)

GTINs are stored separately from `(store_key, ref)` as `gtin TEXT` (nullable) to preserve leading zeros (such as `0012345678905` or `07038010000123`) and to support SKUs without barcodes (loose produce, store-bakery items).

```python
# packages/skafferi/src/skafferi/identity/gtin.py
from dataclasses import dataclass
from typing import Final

VALID_GTIN_LENGTHS: Final = frozenset({8, 12, 13, 14})


def gs1_check_digit(payload_digits: str) -> int:
    """GS1 Mod-10 check digit over payload digits (excluding the trailing check digit)."""
    total = 0
    for idx, ch in enumerate(reversed(payload_digits)):
        weight = 3 if idx % 2 == 0 else 1
        total += (ord(ch) - 48) * weight
    return (10 - (total % 10)) % 10


def is_restricted_circulation_gtin(digits: str) -> bool:
    """Reject variable-weight / in-store barcodes across EAN-8, UPC-A, EAN-13, and GTIN-14."""
    if len(digits) == 8:
        # EAN-8 restricted circulation prefixes: 0 or 2
        return digits[0] in ("0", "2")
    if len(digits) == 12:
        # UPC-A restricted circulation prefix: 2 (zero-padded to GTIN-14 this sits at gtin14[2])
        return digits[0] == "2"
    if len(digits) == 13:
        # EAN-13 restricted circulation: 02, 04, and 20..29
        return digits[:2] in ("02", "04") or "20" <= digits[:2] <= "29"
    # GTIN-14: indicator digit 9 denotes variable-measure logistic unit; check inner EAN-13 prefix too
    if digits[0] == "9":
        return True
    prefix2 = digits[1:3]
    return prefix2 in ("02", "04") or "20" <= prefix2 <= "29"


@dataclass(frozen=True, slots=True)
class Gtin:
    raw: str                           # exact GS1-8, GS1-12, GS1-13, or GS1-14 string with leading zeros

    def __post_init__(self) -> None:
        if len(self.raw) not in VALID_GTIN_LENGTHS or not self.raw.isascii() or not self.raw.isdigit():
            raise ValueError(f"Invalid GTIN length or characters: {self.raw!r}")
        expected = gs1_check_digit(self.raw[:-1])
        if int(self.raw[-1]) != expected:
            raise ValueError(f"Invalid GS1 check digit for {self.raw!r}: expected {expected}")

    @property
    def gtin14(self) -> str:
        """Zero-padded 14-digit comparison key (never replaces stored `raw`)."""
        return self.raw.zfill(14)

    @property
    def is_restricted_circulation(self) -> bool:
        return is_restricted_circulation_gtin(self.raw)
```

Rules:

1. **Accepted formats:** GS1-8 (EAN-8), GS1-12 (UPC-A), GS1-13 (EAN-13), and GS1-14 (ITF-14) only. Any other length, non-ASCII digit, or invalid Mod-10 check digit is rejected at ingest (logged as a validation drop, never persisted as a bogus GTIN).
2. **Leading-zero preservation:** `sku.gtin` stores `Gtin.raw` verbatim as `TEXT`. Integer casts are forbidden.
3. **Restricted circulation (`sku.gtin_restricted`):** Variable-measure or retailer-internal barcodes (EAN-8 starting `0`/`2`, UPC-A starting `2`, EAN-13 `02`/`04`/`20`–`29`, and GTIN-14 indicator `9`) MAY be stored on `sku` with `gtin_restricted = 1`, but MUST NEVER be used for cross-store `item_sku` linking or cross-store allergen transfer.
4. **Canonical comparison:** Two non-restricted GTINs denote the same trade item iff `a.gtin14 == b.gtin14`.

---

### 1.3 Monetary Values (`Money`) & `offer_observation`

```python
# packages/skafferi/src/skafferi/identity/money.py
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Final

CURRENCY_RE: Final = re.compile(r"^[A-Z]{3}$")
CURRENCY_EXPONENTS: Final[dict[str, int]] = {
    "NOK": 2, "SEK": 2, "DKK": 2, "EUR": 2, "USD": 2, "GBP": 2, "CHF": 2,
    "ISK": 0, "JPY": 0,
}


class CurrencyMismatchError(TypeError):
    """Raised when combining or comparing Money values with different ISO-4217 codes."""


@dataclass(frozen=True, slots=True)
class Money:
    amount_minor: int                  # exact integer minor units (e.g. øre, cents); negative allowed for deltas
    currency: str                      # uppercase ISO-4217 code

    def __post_init__(self) -> None:
        if isinstance(self.amount_minor, bool) or not isinstance(self.amount_minor, int):
            raise TypeError(f"amount_minor must be int, got {type(self.amount_minor).__name__}")
        if not CURRENCY_RE.fullmatch(self.currency):
            raise ValueError(f"Invalid ISO-4217 currency: {self.currency!r}")

    @classmethod
    def zero(cls, currency: str) -> "Money":
        return cls(0, currency)

    @classmethod
    def from_decimal(cls, value: Decimal, currency: str) -> "Money":
        if not value.is_finite():
            raise ValueError(f"Non-finite money value: {value!r}")
        exp = CURRENCY_EXPONENTS.get(currency, 2)
        scale = Decimal(10) ** exp
        minor = int((value * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return cls(minor, currency)

    @classmethod
    def from_str(cls, raw: str, currency: str) -> "Money":
        return cls.from_decimal(Decimal(raw.strip().replace(",", ".")), currency)

    def to_decimal(self) -> Decimal:
        exp = CURRENCY_EXPONENTS.get(self.currency, 2)
        return Decimal(self.amount_minor) / (Decimal(10) ** exp)
```

Rules for `Money`:

1. **No floats:** `Money` has no float constructor. Arithmetic (`+`, `-`, unary `-`, `<`, `<=`, `>`, `>=`) raises `CurrencyMismatchError` on mismatched currencies. Scaling by a rational factor (`scale(factor: Decimal)`) rounds explicitly with `ROUND_HALF_UP`.
2. **Household currency lock:** `household.currency` matches `[household] currency` in `config.toml` (`01 §3.2`). Changing a household's currency after `purchase_event` rows exist is refused.

Rules for `offer_observation`:

1. **Natural key:** `(sku_id, location_ref TEXT NOT NULL DEFAULT '', observed_on TEXT NOT NULL, source TEXT NOT NULL)`.
   * `location_ref` is `''` (empty string, never `NULL`) for national online stores such as Oda, and a store/branch/zone code (for example `"no-0301-042"`) for physical stores or regional pricing. Using `TEXT NOT NULL DEFAULT ''` avoids SQLite's `NULL != NULL` uniqueness trap.
   * `source IN ('order', 'receipt', 'catalogue', 'enricher')`.
2. **Fields:** `amount_minor INTEGER NOT NULL CHECK (amount_minor >= 0)`, `currency TEXT NOT NULL`, `is_discounted INTEGER NOT NULL DEFAULT 0`, `available INTEGER CHECK (available IS NULL OR available IN (0, 1))` (`NULL` when a receipt or enricher observes price without certifying online cart availability), `observed_at TEXT NOT NULL`.
3. **Same-day deterministic tie-break (`00 §2.7`):** When resolving a SKU's latest price as of date `on` (with strict temporal filter `observed_on <= on` for zero-leak replay), rank by `(observed_on DESC, source_rank ASC, observed_at DESC)` where `source_rank` is `order = 1`, `receipt = 2`, `catalogue = 3`, `enricher = 4`. Actual paid receipt/order prices always win ties on the same day.
4. **Availability resolution:** Resolves strictly over rows where `available IS NOT NULL AND observed_on <= on`, picking the latest `(observed_on DESC, observed_at DESC)`. Transient provider lookup errors never write an `available = 0` row (`00 §2.7`).

---

### 1.4 Conservative Item Equivalence (`item`, `item_sku`) & Isolated Weak Similarity (`sku_similarity_prior`)

`skafferi` separates **rebuy-equivalent product identity** (`item` + `item_sku`) from **weak textual or shelf similarity** (`sku_similarity_prior`). Conflating the two caused false auto-swaps, allergen leaks, and precision-metric inflation in v1 (`F8`, `00 §3.3`).

```python
# packages/skafferi/src/skafferi/identity/equivalence.py
from enum import StrEnum


class EquivalenceEvidence(StrEnum):
    GTIN = "gtin"                      # exact non-restricted GTIN-14 match + compatible Quantity dimension
    LINEAGE = "lineage"                # verified provider relisting/replacement lineage
    HUMAN = "human"                    # explicit household confirmation or stated substitution


class SimilarityMethod(StrEnum):
    CONCEPT = "concept"                # normalised brand+organic-preserving concept_key match
    KIND_TOKENS = "kind_tokens"        # same store leaf category + stemmed generic word overlap (v1 kinds.same)
    PROVIDER_ALT = "provider_alt"      # provider alternative_products[] suggestion
    NAME_OVERLAP = "name_overlap"      # token overlap across stores without GTIN
```

Hard invariants:

1. **Strong evidence only in `item_sku`:** A row in `item_sku(item_id, sku_id, evidence, confidence, verified_by, created_at)` MUST have `evidence IN ('gtin', 'lineage', 'human')`. Textual similarity MUST NEVER insert or merge rows in `item_sku`.
2. **1:N ownership:** `sku_id` is `UNIQUE` in `item_sku`; every SKU maps to at most one `item_id`. Two SKUs linked by `gtin` MUST both have non-restricted valid GTINs with equal `gtin14` and, when both have parsed `Quantity` dimensions, identical `qty_dimension` (catching recycled barcodes across incompatible unit types).
3. **Organic and brand preservation (`00 §3.3`):** `sku.concept_key` strips pack sizes, multipacks, count ranges, seasonal origin countries, and punctuation while **preserving brand and organic markers**. Organic and conventional SKUs never merge into the same `concept_key` or `item_id` unless explicitly linked by a human.
4. **Strict isolation of `sku_similarity_prior`:** Rows in `sku_similarity_prior(sku_a_id, sku_b_id, method, score, computed_at)` (`CHECK (sku_a_id < sku_b_id)`) MAY be consumed **only** for two purposes:
   * **Tightening allergen safety:** propagating a `contains` or `may_contain` warning (or escalating an `unknown` SKU to `ASK`) conservatively when a closely related SKU carries an allergen.
   * **Cold-start priors and human-facing options:** initializing a cold-start burn-rate prior when a SKU has fewer than 2 observations, or proposing candidate alternatives inside `swap_picker` for explicit human selection.
5. **Forbidden uses of `sku_similarity_prior`:** Weak similarity MUST NEVER:
   * Certify a SKU as allergen-`free` or clear any allergen block or `ASK` gate,
   * Authorize automatic cart substitution or automatic purchasing without strong evidence or human confirmation,
   * Merge SKUs into one `item_id` or alter `exact_sku_recall` in `learning`/`replay` (`F8` frozen yardstick).

---

### 1.5 Household Profile, Effective-Dated Settings & Rules

```python
# packages/skafferi/src/skafferi/identity/household.py
from enum import IntEnum, StrEnum


class Provenance(IntEnum):             # strict monotonicity: stated never overwritten by bootstrap (F21)
    DEFAULT = 0
    INFERRED = 1
    OBSERVED = 2
    STATED = 3


class RuleKind(StrEnum):
    EXCLUDE = "exclude"
    PREFER = "prefer"
    REQUIRE = "require"
    LIMIT = "limit"


class RuleMatchOn(StrEnum):
    EU14 = "eu14"                      # structured EU-14 allergen code (requires eu14_code NOT NULL)
    NAME = "name"                      # diacritic-folded product name substring / word boundary
    CONCEPT = "concept"                # sku.concept_key match
    DEPT = "dept"                      # canonical Dept enum value
    DINNER_KIND = "dinner_kind"        # dinner category (e.g. fish, vegetarian) for limit rules
    RECIPE = "recipe"                  # dish title ("never that dinner again")


class RuleSeverity(StrEnum):
    HARD = "hard"
    SOFT = "soft"
```

Effective-dating contract (closes v1 replay leakage `00 §5` item 7 and enables `household.toml` diffing `01 §3.4`):

1. **Temporal validity:** `household_setting`, `household_member`, `household_rules`, `recurring_meals`, `product_policy`, `substitutions`, and `presence_slots` all carry `effective_from TEXT NOT NULL` and `effective_until TEXT` (`NULL` = currently active).
2. **Point-in-time query predicate:** A row is active at UTC instant `at` iff `effective_from <= at AND (effective_until IS NULL OR effective_until > at)`.
3. **Update semantics:** Changing a setting, policy, rule, or substitution never mutates historical rows in place. It closes the active row (`SET effective_until = now`) and inserts a new row (`effective_from = now, effective_until = NULL`) inside one transaction.
4. **Provenance monotonicity (`F21`):** Automated re-bootstrapping (`source = 'bootstrap'`) may update a `household_setting` key ONLY when the incoming `Provenance` rank is `>=` the active row's `Provenance` rank. A `stated` setting (`household_toml`, `mcp`, `cli`, or explicit `provider` UI switch like `unattended_delivery`, `00 §1.4`) is never overwritten by `observed`, `inferred`, or `default`.
5. **Known `household_setting` keys:** `budget_target_minor`, `budget_headroom_minor`, `main_shop_threshold_minor`, `dinners_per_week`, `recipe_portions`, `order_cadence_days`, `order_weekday`, `deadline_weekday`, `deadline_time`, `slot_deadline_time`, `preferred_delivery_hour`, `dinner_time`, `organic_policy`, `organic_share`, `unattended_delivery`, `household_toml_sha256` (`01 §3.4`), `v1_import_digest` (§4.5).

---

### 1.6 Typed `Quantity`, `Measure`, `pack_units` & `UsageRate`

v1 mapped both grams and millilitres into one untyped float (`_TO_GRAMS` in `v1:src/oida/engines/concepts.py:69`), allowing invalid mass/volume arithmetic (`00 §5` item 5). v2 makes cross-dimension mixing a `TypeError` by construction.

```python
# packages/skafferi/src/skafferi/identity/quantity.py
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from enum import StrEnum
from typing import Final


class Dimension(StrEnum):
    MASS = "mass"                      # amount_milli in milligrams (1 g = 1_000, 1 kg = 1_000_000)
    VOLUME = "volume"                  # amount_milli in microlitres (1 ml = 1_000, 1 dl = 100_000, 1 l = 1_000_000)
    COUNT = "count"                    # amount_milli in milli-units (1 stk = 1_000, 6 pk = 6_000)


class DimensionMismatchError(TypeError):
    """Raised on any arithmetic or ordering between different Quantity/Measure dimensions."""


# Default SI + common grocery unit multipliers -> (Dimension, amount_milli per 1 unit).
# Providers expose store-locale extensions on ProviderHandle.pack_units (01 §1.5).
CORE_PACK_UNITS: Final[dict[str, tuple[Dimension, int]]] = {
    "mg": (Dimension.MASS, 1),
    "g": (Dimension.MASS, 1_000),
    "kg": (Dimension.MASS, 1_000_000),
    "ml": (Dimension.VOLUME, 1_000),
    "cl": (Dimension.VOLUME, 10_000),
    "dl": (Dimension.VOLUME, 100_000),
    "l": (Dimension.VOLUME, 1_000_000),
    "stk": (Dimension.COUNT, 1_000),
    "pcs": (Dimension.COUNT, 1_000),
    "pk": (Dimension.COUNT, 1_000),
    "par": (Dimension.COUNT, 2_000),
}


@dataclass(frozen=True, slots=True)
class Measure:
    """Pure physical amount without packaging (used for recipes, pantry residuals, cross-pack maths)."""
    dimension: Dimension
    amount_milli: int                  # >= 0

    def __post_init__(self) -> None:
        if isinstance(self.amount_milli, bool) or not isinstance(self.amount_milli, int):
            raise TypeError("amount_milli must be int")
        if self.amount_milli < 0:
            raise ValueError(f"Measure.amount_milli must be >= 0, got {self.amount_milli}")

    def _check(self, other: "Measure") -> None:
        if self.dimension is not other.dimension:
            raise DimensionMismatchError(f"Cannot combine {self.dimension} with {other.dimension}")

    def __add__(self, other: "Measure") -> "Measure":
        self._check(other)
        return Measure(self.dimension, self.amount_milli + other.amount_milli)

    def __sub__(self, other: "Measure") -> "Measure":
        self._check(other)
        return Measure(self.dimension, max(0, self.amount_milli - other.amount_milli))

    def ratio(self, other: "Measure") -> Decimal:
        self._check(other)
        if other.amount_milli == 0:
            raise ZeroDivisionError("Cannot divide by zero Measure")
        return Decimal(self.amount_milli) / Decimal(other.amount_milli)


@dataclass(frozen=True, slots=True)
class Quantity:
    """Packaged SKU sale-unit specification."""
    dimension: Dimension
    amount_milli: int                  # > 0; total net measure per ONE sale unit (includes pack_count)
    sale_unit: str                     # store sale-unit label, e.g. "stk", "pk", "kg", "flaske", "pose"
    pack_count: int = 1                # >= 1; number of inner units inside one sale unit (e.g. 4 in "4 x 150 g")

    def __post_init__(self) -> None:
        if isinstance(self.amount_milli, bool) or not isinstance(self.amount_milli, int) or self.amount_milli <= 0:
            raise ValueError(f"Quantity.amount_milli must be positive int, got {self.amount_milli!r}")
        if not self.sale_unit or len(self.sale_unit) > 32:
            raise ValueError(f"Invalid sale_unit: {self.sale_unit!r}")
        if isinstance(self.pack_count, bool) or not isinstance(self.pack_count, int) or self.pack_count < 1:
            raise ValueError(f"pack_count must be int >= 1, got {self.pack_count!r}")

    @property
    def net_measure(self) -> Measure:
        return Measure(self.dimension, self.amount_milli)

    def for_units(self, units_milli: int) -> Measure:
        """Total Measure for `units_milli / 1000` sale units."""
        if units_milli < 0:
            raise ValueError("units_milli must be >= 0")
        total = (Decimal(self.amount_milli) * Decimal(units_milli) / Decimal(1000)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
        return Measure(self.dimension, int(total))


@dataclass(frozen=True, slots=True)
class UsageRate:
    """Typed consumption rate exchanged from `consumption` to `inventory` via `composer` (01 §2.1)."""
    dimension: Dimension | None        # None when SKU pack size is unknown (unit-only rate)
    milli_per_home_day: int | None     # >= 0 physical amount_milli per home-day (None iff dimension is None)
    units_per_home_day_milli: int      # >= 0 sale-units * 1000 per home-day
    observations: int                  # >= 0
    confidence: float                  # [0.0, 1.0]
```

Rules:

1. **Multipack parsing:** A product named `"4 x 150 g"` parses to `Quantity(dimension=Dimension.MASS, amount_milli=600_000, sale_unit="pk", pack_count=4)`. `amount_milli` is always the total net measure of one purchased sale unit.
2. **No silent conversion:** `Measure` and `Quantity` never assume density `1 g == 1 ml`. Cross-pack stock coverage (`inventory`) and dinner-staple deduction (`composer`) compare `Measure` values only when both sides share the same `Dimension`, falling back to whole sale units when dimensions differ or pack size is `None`.
3. **Provider unit extension (`01 §1.5`):** `ProviderHandle.pack_units: Mapping[str, tuple[Dimension, int]]` supplies locale-specific or store-specific unit synonyms (such as `"bunt"`, `"brett"`, `"rull"`, `"nett"`) merged atop `CORE_PACK_UNITS` without placing store strings inside `skafferi.identity`.

---

### 1.7 Canonical `Dept` (12 Values) & `Storage` (3 Values) Enums + `CategoryMapper` Contract

v1 hardcoded Norwegian Oda department names across `dinners.py`, `freshness.py`, `sold_out.py`, and `stocktake.py` (`00 §5` item 11). v2 replaces every store department string in core engines with two orthogonal enums.

```python
# packages/skafferi/src/skafferi/identity/taxonomy.py
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable


class Dept(StrEnum):                   # EXACTLY 12 canonical values
    FISH = "fish"
    MEAT = "meat"
    PLANT_PROTEIN = "plant_protein"
    PRODUCE = "produce"
    DAIRY = "dairy"
    BAKERY = "bakery"
    FROZEN = "frozen"
    DRY_GOODS = "dry_goods"
    DRINKS = "drinks"
    SNACKS = "snacks"
    HOUSEHOLD = "household"
    OTHER = "other"


class Storage(StrEnum):                # EXACTLY 3 canonical values
    AMBIENT = "ambient"
    CHILLED = "chilled"
    FROZEN = "frozen"


StorageConfidence = Literal["explicit", "inferred_from_dept"]


@dataclass(frozen=True, slots=True)
class RawCategoryContext:
    store_key: str
    category_path: tuple[str, ...]     # store-native hierarchy, root to leaf
    classifiers: frozenset[str]        # store flags/tags, e.g. {"frysevare"}
    name: str                          # product display name
    raw_storage_hint: str | None = None


@dataclass(frozen=True, slots=True)
class CategoryMapping:
    dept: Dept
    storage: Storage
    storage_confidence: StorageConfidence
    primary_leaf_key: str | None       # opaque store leaf category ID (replaces v1 need_id)
    primary_leaf_label: str | None     # human label of leaf category (replaces v1 need)


@runtime_checkable
class CategoryMapper(Protocol):        # implemented in data by each provider (01 §1.5, §2.1)
    def map_category(self, ctx: RawCategoryContext, /) -> CategoryMapping: ...
```

Orthogonality and `CategoryMapper` contract rules:

1. **`Dept` vs `Storage` orthogonality:** `Dept` encodes culinary/merchandising role; `Storage` encodes temperature/shelf-life regime. A frozen salmon fillet has `dept = Dept.FISH` and `storage = Storage.FROZEN` so that dinner limits count it as fish, freshness scheduling imposes no fresh-fish spoilage deadline, and thaw reminders still fire (`00 §3.5`). A hard cheese has `dept = Dept.DAIRY` and `storage = Storage.CHILLED`, enabling F13 semi-durable residual tracking in Spec 03.
2. **Use of `Dept.FROZEN`:** Assigned only to generic frozen aisles (ice cream, frozen pizza, frozen berries/vegetables) where no protein department applies. Downstream logic MUST check `sku.storage == Storage.FROZEN` (never `sku.dept == Dept.FROZEN`) to determine whether an item is frozen.
3. **Total and deterministic mapping:** `CategoryMapper.map_category()` MUST be pure, deterministic, and total (never raising on unknown categories). Unrecognised inputs fall back to `Dept.OTHER`, `Storage.AMBIENT`, `storage_confidence = "inferred_from_dept"`.
4. **Explicit storage beats department inference:** Any provider frozen/chilled classifier (for example Oda's `client_classifiers` entry matching `"frysevare"`, `00 §2.3`) MUST set `storage = Storage.FROZEN` (or `CHILLED`) with `storage_confidence = "explicit"` regardless of `dept`.
5. **Multi-tree disambiguation stays in the provider:** Filtering merchandising trees (such as Oda's *Økologisk hos Oda*, *Mathall*, or *Trening*, `00 §2.3`) happens solely inside the provider's `CategoryMapper`. Default storage inferred from `Dept` when no explicit classifier is present:
   * `CHILLED`: `FISH`, `MEAT`, `PLANT_PROTEIN`, `PRODUCE`, `DAIRY`
   * `FROZEN`: `FROZEN`
   * `AMBIENT`: `BAKERY`, `DRY_GOODS`, `DRINKS`, `SNACKS`, `HOUSEHOLD`, `OTHER`
6. **Illustrative provider mapping (owned by `packages/skafferi-oda`, Spec 04):** Oda's root departments map in data inside `skafferi_oda` (for example `"Fisk og sjømat" -> FISH`, `"Kylling og kjøtt" -> MEAT`, `"Plantebasert" -> PLANT_PROTEIN`, `"Frukt og grønt" -> PRODUCE`, `"Meieri, ost og egg" -> DAIRY`, `"Bakeri og konditori" -> BAKERY`, `"Frossent" -> FROZEN`, `"Tørrvarer" / "Bakevarer og matlaging" -> DRY_GOODS`, `"Drikke" -> DRINKS`, `"Snacks og godteri" -> SNACKS`, `"Hus og hjem" / "Personlig pleie" -> HOUSEHOLD`, everything else `-> OTHER`). No store category string ever appears in `packages/skafferi`.

---

### 1.8 Structured EU-14 Allergens (`sku_allergen`, `household_trusted_sku`) & Safety Matrix

Allergen safety combines structured EU Regulation (EU) No 1169/2011 Annex II declarations (`provider`, `kassal`, `human`), conservative name-lexicon detection (`lexicon`), and per-household trust/grandfathering (`household_trusted_sku`).

```python
# packages/skafferi/src/skafferi/identity/allergens.py
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final


class Eu14Allergen(StrEnum):           # canonical 14 EU Annex II codes
    GLUTEN = "gluten"                  # cereals containing gluten
    CRUSTACEANS = "crustaceans"
    EGGS = "eggs"
    FISH = "fish"
    PEANUTS = "peanuts"
    SOYBEANS = "soybeans"
    MILK = "milk"
    TREE_NUTS = "tree_nuts"
    CELERY = "celery"
    MUSTARD = "mustard"
    SESAME = "sesame"
    SULPHITES = "sulphites"
    LUPIN = "lupin"
    MOLLUSCS = "molluscs"


class AllergenLevel(StrEnum):
    CONTAINS = "contains"
    MAY_CONTAIN = "may_contain"
    FREE = "free"


class AllergenSource(StrEnum):
    PROVIDER = "provider"              # structured allergen field from store catalogue
    KASSAL = "kassal"                  # structured EU-14 declaration from skafferi-kassal (GTIN-matched)
    LEXICON = "lexicon"                # deterministic name/derivative regex matcher (e.g. v1 ALLERGEN_GROUPS)
    HUMAN = "human"                    # physical-label inspection recorded by household/operator


class AllergenVerdict(StrEnum):
    ALLOW = "allow"
    ASK = "ask"                        # exclude from cart/proposal and raise open question / inbox item
    BLOCK = "block"                    # hard exclude; overrides locked=True (00 §1.8)


class TrustBasis(StrEnum):
    HUMAN_CONFIRMED = "human_confirmed"
    GRANDFATHERED_HISTORY = "grandfathered_history"


class TrustScope(StrEnum):
    UNKNOWN_ONLY = "unknown_only"
    INCLUDES_MAY_CONTAIN = "includes_may_contain"


@dataclass(frozen=True, slots=True)
class SkuAllergen:
    sku_id: int
    eu14_code: Eu14Allergen
    level: AllergenLevel
    source: AllergenSource
    observed_at: datetime
    gtin_at_observation: str | None = None

    def __post_init__(self) -> None:
        if self.source is AllergenSource.LEXICON and self.level is AllergenLevel.FREE:
            raise ValueError("Invariant violation: lexicon source MUST NEVER certify level='free'")
```

#### Hard Allergen Invariants

1. **Lexicon-never-certifies-free invariant:** Enforced in both `SkuAllergen.__post_init__` and SQLite `CHECK (NOT (source = 'lexicon' AND level = 'free'))`. Absence of a lexicon token match means `unknown`, never `free`, because hidden allergens (soy lecithin, milk powder, sesame, trace nuts) do not appear in product titles.
2. **Weak similarity never clears allergens:** `sku_similarity_prior` may only elevate risk (tightening `unknown` to `may_contain` or `contains` warning). It MUST NEVER produce `level = 'free'` or grant trust.
3. **Non-EU-14 intolerances and diets:** Lactose-only intolerance (`laktose`) does NOT map to `Eu14Allergen.MILK` because aged hard cheeses and butter are naturally lactose-free (`v1:src/oida/household/rules.py:194`); it remains a `match_on = 'name'`/`'concept'` hard rule using the derivative/exemption lexicon. Religious or lifestyle bans (alcohol, pork) likewise use `match_on IN ('name', 'concept', 'dept')`.
4. **Effective allergen status resolution for `(household_id, sku_id, eu14_code)`:** Given shared `sku_allergen` rows (`source IN ('provider', 'kassal', 'lexicon')`) plus per-household `household_sku_allergen` rows (`source = 'human'`, isolated per household so one family's label check NEVER leaks to another):
   * **Revision & withdrawal filter:** A structured `free` or `may_contain` claim is valid ONLY when `claim_status = 'active'` AND (`gtin_at_observation IS NULL` is disallowed for `free`; require `gtin_at_observation = sku.gtin` when `sku.gtin IS NOT NULL`). A withdrawn claim (`claim_status = 'withdrawn'`), a GTIN mismatch, or a stale declaration whose product revision changed resolves to `unknown` (`ASK`).
   * Let active structured rows be `provider`, `kassal`, and this household's `household_sku_allergen` rows matching the current `sku.gtin`.
   * If any active structured row has `level = 'contains'` -> effective status is **`contains`** (even if a human row is older; a newer `provider`/`kassal` `contains` signals reformulation).
   * Else if sources conflict (e.g., `lexicon = contains` vs structured `free` without an explicit `-fri` / `uten X` exemption from `v1:src/oida/household/rules.py`, OR one structured source says `may_contain` while another says `free`) -> effective status is **`conflict`** (`ASK`). Purchase history or grandfathering MUST NEVER clear a conflict.
   * Else if any active structured row has `level = 'may_contain'` -> effective status is **`may_contain`** (unless a strictly newer `household_sku_allergen` check after the latest `provider`/`kassal` observation explicitly says `free` for the same `gtin_at_observation`).
   * Else if a `lexicon` row has `level = 'contains'` -> effective status is **`contains`**.
   * Else if any active structured row (`provider` or this household's `human` row matching current `sku.gtin`) has `level = 'free'` -> effective status is **`free`**, except that `free` from `kassal` alone does not count.
   * Else if a `lexicon` row has `level = 'may_contain'` -> effective status is **`may_contain`**.
   * Else -> effective status is **`unknown`**. When the only `free` claim is from `kassal` (its terms forbid relying on it for allergy decisions), the verdict is `ASK` (`allergen.third_party_free_unconfirmed`) until a human confirms, and grandfathered history does not clear it.
5. **Trust grants, grandfathering, and invalidation (`household_trusted_sku`):**
   * **No model self-attestation (CRITICAL):** Granting `household_trusted_sku(basis='human_confirmed')`, recording `household_sku_allergen`, or weakening/closing a `hard` rule requires an independently authenticated household action (`local_cli` via `skafferi safety trust` / `skafferi safety rule-relax`, or an out-of-band confirmation code). Ordinary MCP bearer scopes MUST NOT attest on the household's behalf; MCP may only relay `ASK` questions or *tighten* safety rules.
   * **Cold-import & receipt restriction:** Receipts (`kind = 'receipt'`) and GTIN matches from other stores MUST NOT grant exact-SKU allergen trust. Member-scoped hard rules and pre-rule imported purchase history MUST NOT auto-grandfather; `skafferi import-v1` emits a reviewable candidate list in `report.md` for explicit CLI confirmation (`skafferi safety trust --from-import`).
   * **Post-cutover grandfathering (household-wide rules only, optional):** Only when enabled in config, a household-wide rule may grant `basis = 'grandfathered_history'`, `trust_scope = 'unknown_only'` for an exact `sku_id` after `>= 2` settled online cart-store purchases strictly AFTER `rule.effective_from`, zero allergy feedback, and a completed `lexicon` scan showing neither `contains` nor `may_contain`.
   * **Automatic revocation:** Whenever `sku.gtin` changes compared to `household_trusted_sku.gtin_at_grant`, OR a source withdraws/invalidates its claim, OR `provider`/`kassal` records `contains` (or `may_contain` when `trust_scope = 'unknown_only'`), the active `household_trusted_sku` row MUST be revoked (`revoked_at = now`, `revoke_reason = 'gtin_changed' | 'allergen_update' | 'claim_withdrawn'`) before evaluation.

#### Exact Novelty × Unknown = Ask Decision Matrix

Evaluated for every active `household_rules` row with `kind = 'exclude'`, `severity = 'hard'`, `match_on = 'eu14'`, and `eu14_code = C`. Across multiple hard allergen rules (and non-EU-14 `name`/`concept`/`dept` hard rules), the most severe verdict wins (`BLOCK > ASK > ALLOW`).

| Effective Allergen Status for `(sku_id, C)` | Novel SKU (no active `household_trusted_sku` for `C`) | Grandfathered (`basis = 'grandfathered_history'`) | Human-Confirmed (`basis = 'human_confirmed'`) |
|---|---|---|---|
| **`contains`** | **BLOCK** (`allergen.blocked_contains`) | **BLOCK** (revoke grandfathering; emit alert `allergen.trust_revoked`) | **BLOCK** (`contains` cannot be waived by trust; revoke if newer declaration; household must edit rule via CLI) |
| **`may_contain`** (`allow_may_contain = 0`, default) | **BLOCK** (`allergen.blocked_may_contain`) | **ASK** (revoke grandfathering; queue confirmation question `allergen.may_contain_changed`) | **ALLOW** iff `trust_scope = 'includes_may_contain'`; else **ASK** |
| **`may_contain`** (`allow_may_contain = 1`) | **ALLOW** (`allergen.may_contain_allowed`) | **ALLOW** | **ALLOW** |
| **`free`** (active matching-GTIN structured `provider`/`human` only; `kassal` alone is `unknown` and always `ASK` without human confirmation) | **ALLOW** | **ALLOW** | **ALLOW** |
| **`unknown`** (no valid structured certification; no lexicon hit) | **ASK** (**Novelty × Unknown = Ask**: omit from cart/proposal, queue `question` + `inbox_item` `allergen.novel_unknown_ask`) | **ALLOW** (grandfathered post-rule online history; enqueue background `kassal` lookup; note `allergen.grandfathered_unknown`) | **ALLOW** (`allergen.human_trusted`) |
| **`conflict`** (source conflict or withdrawn/stale claim) | **ASK** (fail safe; queue `question` `allergen.source_conflict_ask`) | **ASK** (revoke/suspend grandfathering; purchase history NEVER clears a conflict) | **ASK** (re-confirm against current evidence revision via CLI) |

Consequence for `composer`, `meals`, and `cart_sync` (Spec 03):

* Both `BLOCK` and `ASK` exclude the SKU from cart proposals and auto-substitutions, overriding `locked = True` (`00 §1.8`).
* A `BLOCK` or `ASK` on **any** dinner ingredient (including `is_basic` and `at_home` pantry ingredients!) blocks that dinner in the fallback planner and flags active dinners for replacement; an `ASK` opens a high-priority `question` (and `inbox_items` entry) pointing to local CLI confirmation (`skafferi safety trust`).
* Human lines already placed in the live cart by the household are never silently deleted (`00 §1.2`), but a `BLOCK` on a human-added line emits a high-priority `warning` inbox alert.

---

### 1.9 Typed `Reason(code, params)` & Edge Locale Packs (`skafferi.locale`)

Core domain modules emit structured `Reason` values and contain zero Norwegian or English household prose (`01 §0.3`, `01 §1.7`).

```python
# packages/skafferi/src/skafferi/identity/reason.py
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Final

from skafferi.identity.money import Money
from skafferi.identity.quantity import Measure, Quantity

REASON_CODE_RE: Final = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")

type ReasonParam = str | int | bool | date | datetime | Money | Quantity | Measure


@dataclass(frozen=True, slots=True)
class Reason:
    code: str                          # "<module>.<event>", e.g. "composer.budget_exhausted_by_household"
    params: Mapping[str, ReasonParam] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not REASON_CODE_RE.fullmatch(self.code):
            raise ValueError(f"Invalid Reason code: {self.code!r}")
```

Locale edge contract (`packages/skafferi/src/skafferi/locale/`):

```python
# packages/skafferi/src/skafferi/locale/__init__.py
from datetime import date, datetime
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from skafferi.identity.money import Money
from skafferi.identity.quantity import Measure, Quantity
from skafferi.identity.reason import Reason

LocaleCode = Literal["nb", "en"]


class Locale(Protocol):
    @property
    def code(self) -> LocaleCode: ...
    def render_reason(self, reason: Reason, /) -> str: ...
    def format_money(self, money: Money, /) -> str: ...
    def format_quantity(self, qty: Quantity, /) -> str: ...
    def format_measure(self, measure: Measure, /) -> str: ...
    def format_date(self, day: date, /) -> str: ...
    def format_local_time(self, instant: datetime, tz: ZoneInfo, /) -> str: ...
    def card_label(self, key: str, /, **params: object) -> str: ...
```

Coverage and formatting rules:

1. **Exhaustive registry (`01 §1.7`):** Every domain module exports `REASON_CODES: Final[frozenset[str]]`. `test_locale_coverage.py` asserts that every code in every module's `REASON_CODES` has a renderer in both `skafferi.locale.nb` and `skafferi.locale.en` and formats without missing keys or raw Python reprs.
2. **Formatting conventions:**
   * `skafferi.locale.nb` (default): narrow/non-breaking space thousands separator, comma decimal, `"2 310 kr"` (or `"2 310,50 kr"` when minor units non-zero), `"kl. 20:00"`, `"1,5 l"`, `"400 g"`, Norwegian plural inflection (`1 vare` / `2 varer`).
   * `skafferi.locale.en`: comma thousands separator, dot decimal, `"NOK 2,310"` (or `"NOK 2,310.50"`), `"20:00"`, `"1.5 L"`, `"400 g"`, English plural inflection (`1 item` / `2 items`).
3. **Representative core `Reason` codes:**

| Code | Params | `skafferi.locale.nb` | `skafferi.locale.en` |
|---|---|---|---|
| `allergen.blocked_contains` | `allergen` | `Utelatt: inneholder {allergen}` | `Excluded: contains {allergen}` |
| `allergen.novel_unknown_ask` | `allergen` | `Ny vare med ukjent innhold av {allergen}; bekreft før kjøp` | `New item with unknown {allergen} status; confirm before buying` |
| `composer.budget_exhausted_by_household` | `household_spend`, `target` | `Egne varer ({household_spend}) fyller budsjettet ({target}); kun låste middagsvarer foreslås` | `Your own cart items ({household_spend}) fill the budget ({target}); only locked dinner items remain` |
| `composer.substitution_target_sold_out` | `original`, `target` | `Beholder {original} fordi {target} er utsolgt` | `Keeping {original} because {target} is sold out` |
| `cart_sync.human_edit_preserved` | `quantity` | `Beholdt ditt valg ({quantity})` | `Preserved your quantity ({quantity})` |
| `instance.decommissioned` | `moved_to` | `Denne installasjonen er avviklet ({moved_to})` | `This installation is decommissioned ({moved_to})` |
| `legacy.v1_text` | `text` | `{text}` | `{text}` |

(`legacy.v1_text` exists strictly to render migrated v1 proposal/lesson text without losing historical explanations; new v2 code MUST NOT emit `legacy.v1_text`.)

---

## 2. Unified Purchase Model

All historical and in-flight shopping observations converge into one store-agnostic model: `purchase_event`, `purchase_line`, `purchase_line_removal`, and `purchase_recipe`.

### 2.1 Purchase Kinds & Status Lifecycle

```python
# packages/skafferi/src/skafferi/identity/purchases.py
from enum import StrEnum


class PurchaseKind(StrEnum):
    MAIN_ORDER = "main_order"          # primary grocery delivery (feeds cadence, budget, reconcile, consumption)
    TOP_UP = "top_up"                  # secondary small online order (feeds consumption & pantry only)
    RECEIPT = "receipt"                # physical-store receipt (Trumf/Rema/Coop; feeds consumption & pantry only)


class PurchaseStatus(StrEnum):
    PLACED = "placed"
    AMENDABLE = "amendable"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    SETTLED = "settled"                # immutable post-cutoff; eligible for reconciliation and learning
```

Rules:

1. **Uniqueness:** `purchase_event` is uniquely keyed by `(household_id, store_key, external_ref)` with surrogate `purchase_id INTEGER PRIMARY KEY AUTOINCREMENT`.
2. **Single pantry absorption (`00 §2.6`):** `pantry_absorbed_at` records the UTC timestamp when `inventory` absorbed the purchase. In-flight orders may be re-fetched repeatedly until `settled_at` is set (`SETTLED_AFTER_DAYS = 3` after `occurred_on`), and re-fetching MUST NOT re-absorb lines when `pantry_absorbed_at IS NOT NULL`.
3. **Order cut-off ownership (`00 §2.6`):** `cutoff_at` is parsed strictly from the order's own detail payload (never inferred from the slot picker). Unparseable cut-offs store `NULL` and fail closed on `amend_order`.
4. **No raw PII blobs:** `orders.raw` from v1 is NOT persisted in v2. All structured facts previously re-parsed from `orders.raw` (negative removal lines, order-level cut-off, ordered recipes) are extracted at harvest time into `purchase_line_removal`, `purchase_event.cutoff_at`, and `purchase_recipe`, and the raw payload is discarded in memory.

### 2.2 Net-Line Aggregation & Post-Checkout Negative Removals

Store APIs such as Oda represent post-checkout removals by appending a second line with negative `quantity` and negative `gross_amount` (labelled *Fjernet*, `00 §2.6`). Provider harvesters and the v1 importer MUST apply the following deterministic aggregation before persisting a `purchase_event`:

1. Group raw lines by `sku_id` across all store item groups:
   * Accumulate `net_qty_milli = sum(raw_qty_milli)` and `net_gross_minor = sum(raw_gross_minor)` using exact `Decimal` conversion (`ROUND_HALF_UP`).
   * Accumulate `removed_qty_milli = sum(-raw_qty_milli for line if raw_qty_milli < 0)` and `removed_gross_minor = sum(-raw_gross_minor for line if raw_qty_milli < 0)`.
   * OR-combine `had_discount` across positive lines.
2. Persist `purchase_line` ONLY for SKUs with `net_qty_milli > 0` (enforced by `CHECK (quantity_milli > 0)`), clamping `gross_minor = max(0, net_gross_minor)`. A fully removed line (`net_qty_milli <= 0`) MUST NOT exist in `purchase_line`, so `consumption` and `inventory` never count unbought items.
3. Whenever `removed_qty_milli > 0`, split against any `order_amendments.agent_removed_json` entry for `(household_id, store_key, external_ref, sku_id)`:
   * Up to `agent_removed_milli` is written to `purchase_line_removal(..., origin = 'agent_amendment')`.
   * Any remainder `removed_qty_milli - agent_removed_milli > 0` is written to `purchase_line_removal(..., origin = 'post_checkout')` for reconciliation (`taken_off_order`) and learning.
4. For `cancelled` purchases (`status = 'cancelled'`), `purchase_line` is ignored by all downstream consumption, pantry, and cadence queries.

### 2.3 Strict Receipt & Top-Up Isolation from Main-Order Cadence

Physical-store receipts (`kind = 'receipt'`) and small online top-ups (`kind = 'top_up'`) carry real consumption evidence (buying milk at a corner shop means the household needs less milk in the next delivery) but MUST NEVER distort main-order cadence, delivery-window estimation, or budget headroom (`00 §3.5`).

| Downstream consumer | `main_order` (`is_special_event = 0`) | `main_order` (`is_special_event = 1`) | `top_up` | `receipt` (`store.kind = 'receipt_source'`) |
|---|---|---|---|---|
| `consumption` per-SKU / per-item hazard & quantity rates | **Included** | Excluded (party/event spike) | **Included** | **Included** |
| `inventory` pantry absorption & F13 residual carryover | **Included** | **Included** | **Included** | **Included** |
| `offer_observation` price history (`source = 'order' \| 'receipt'`) | **Included** (`order`) | **Included** (`order`) | **Included** (`order`) | **Included** (`receipt`, with physical `location_ref`) |
| `household_trusted_sku` grandfathering | **Included** (exact `sku_id`, post-rule, household-wide only) | **Excluded** (event spike) | **Excluded** | **Excluded** (receipt GTINs never grant trust) |
| Main-order cadence & inter-delivery interval model | **Included** | **Excluded** | **Excluded** | **Excluded** |
| `main_shop_threshold` Otsu clustering | **Included** | **Excluded** | **Included** (forms lower cluster on cart store) | **Excluded** |
| Budget target & headroom (`egne_kr`) measurement | **Included** | **Excluded** | **Excluded** | **Excluded** |
| Delivery slot / weekday / hour preference | **Included** | **Excluded** | **Excluded** | **Excluded** |
| Post-order menu settlement (`meals` / `reconciliations`) | **Included** | **Included** | **Excluded** | **Excluded** |

Hard database invariant: Every purchase from a store with `store.kind = 'receipt_source'` MUST be written with `kind = 'receipt'` and `kind_source = 'source_default'`. Automated re-bootstrapping (`F21`) MUST NOT reclassify any row with `kind = 'receipt'` into `'main_order'` or `'top_up'`.

---

## 3. Atomic Squashed v2 SQLite Schema (`001_initial.sql`)

### 3.1 SQLite Connection Pragmas, `STRICT` Policy & Structural Invariants

`skafferi.store.open_database()` (`01 §3.8`) enforces the following on every connection:

1. **Minimum SQLite version:** `3.38.0` (required for `STRICT` tables, `RETURNING`, and partial unique indexes).
2. **Database identity:** `PRAGMA application_id = 1397440818` (`0x534B4132`, ASCII `'SKA2'`). Opening a non-empty file with a different `application_id` (such as a v1 `oida.db`, whose `application_id` is `0`) fails fast and directs the operator to `skafferi import-v1`.
3. **Per-connection pragmas:** `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 5000`, `PRAGMA synchronous = NORMAL`; database file mode is `PRAGMA journal_mode = WAL`.
4. **Every table is `STRICT`:** SQLite enforces declared column storage classes (`INTEGER`, `TEXT`, `REAL`) at write time and rejects non-numeric text in integer columns. Combined with canonical `TEXT` `recipe_id` columns everywhere (including `purchase_recipe`), this eliminates v1's `order_recipes.recipe_id` `INTEGER` vs `TEXT` mismatch.
5. **Zero nullable `TEXT` primary keys:** Every `TEXT` primary key column (single or composite) explicitly declares `NOT NULL`, fixing all 21 nullable PKs from v1.
6. **Household scoping everywhere:** Of the 51 tables in `001_initial.sql`, 38 household-scoped tables carry `household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE` directly (with `household_id` inside their primary key or leading unique index), and 3 child line tables (`purchase_line`, `purchase_line_removal`, `proposal_lines`) inherit household isolation through `ON DELETE CASCADE` foreign keys to their household-scoped parents (`purchase_event`, `cart_proposals`), for 41 household-scoped tables in total. The remaining 10 tables are strictly instance metadata (`schema_migrations`, `instance_state`, `transport_budgets`: 3) or shared store/product catalogue metadata (`store`, `sku`, `offer_observation`, `item`, `item_sku`, `sku_similarity_prior`, `sku_allergen`: 7). Human allergen claims live in household-scoped `household_sku_allergen`, never in shared `sku_allergen`.
7. **Zero redundant indexes:** No explicit `CREATE INDEX` duplicates a `PRIMARY KEY` or `UNIQUE` autoindex (fixing v1's duplicate `idx_api_tokens_hash`).

### 3.2 Complete Runnable `001_initial.sql` DDL

File path in workspace: `packages/skafferi/src/skafferi/store/migrations/001_initial.sql`.

```sql
-- skafferi v2 atomic initial schema (SQLite >= 3.38, STRICT, WAL, foreign_keys=ON)
-- PRAGMA journal_mode = WAL and PRAGMA foreign_keys = ON are enforced by open_database().
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA application_id = 1397440818; -- 0x534B4132 ('SKA2')
PRAGMA user_version = 1;

BEGIN IMMEDIATE;

-- ============================================================================
-- Infrastructure & Instance Lifecycle (3 tables)
-- ============================================================================

CREATE TABLE schema_migrations (
    version    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    checksum   TEXT NOT NULL,
    applied_at TEXT NOT NULL
) STRICT;

CREATE TABLE instance_state (
    id                INTEGER PRIMARY KEY CHECK (id = 1),
    instance_id       TEXT NOT NULL CHECK (length(instance_id) BETWEEN 8 AND 64),
    state             TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'decommissioned')),
    decommissioned_at TEXT,
    moved_to_hint     TEXT,
    updated_at        TEXT NOT NULL,
    CHECK ((state = 'decommissioned') = (decommissioned_at IS NOT NULL))
) STRICT;

CREATE TABLE transport_budgets (
    budget_key    TEXT NOT NULL PRIMARY KEY,
    minute_window TEXT NOT NULL,
    minute_count  INTEGER NOT NULL DEFAULT 0 CHECK (minute_count >= 0),
    hour_window   TEXT NOT NULL,
    hour_count    INTEGER NOT NULL DEFAULT 0 CHECK (hour_count >= 0),
    day_window    TEXT NOT NULL,
    day_count     INTEGER NOT NULL DEFAULT 0 CHECK (day_count >= 0),
    updated_at    TEXT NOT NULL
) STRICT;

-- ============================================================================
-- Module 1: identity (Shared Store & SKU Catalogue, 7 tables)
-- ============================================================================

CREATE TABLE store (
    store_key    TEXT NOT NULL PRIMARY KEY
                 CHECK (
                     length(store_key) BETWEEN 2 AND 32
                     AND substr(store_key, 1, 1) GLOB '[a-z]'
                     AND store_key NOT GLOB '*[^a-z0-9_]*'
                     AND store_key <> 'own'
                 ),
    kind         TEXT NOT NULL CHECK (kind IN ('cart_store', 'receipt_source', 'enricher', 'fixture')),
    display_name TEXT NOT NULL,
    currency     TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    created_at   TEXT NOT NULL
) STRICT;

CREATE TABLE sku (
    sku_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    store_key             TEXT NOT NULL REFERENCES store(store_key),
    ref                   TEXT NOT NULL CHECK (length(ref) BETWEEN 1 AND 128),
    name                  TEXT NOT NULL,
    concept_key           TEXT NOT NULL,
    brand                 TEXT,
    gtin                  TEXT CHECK (
                              gtin IS NULL
                              OR (length(gtin) IN (8, 12, 13, 14) AND gtin NOT GLOB '*[^0-9]*')
                          ),
    gtin_restricted       INTEGER NOT NULL DEFAULT 0 CHECK (gtin_restricted IN (0, 1)),
    dept                  TEXT NOT NULL CHECK (dept IN (
                              'fish', 'meat', 'plant_protein', 'produce', 'dairy', 'bakery',
                              'frozen', 'dry_goods', 'drinks', 'snacks', 'household', 'other'
                          )),
    storage               TEXT NOT NULL CHECK (storage IN ('ambient', 'chilled', 'frozen')),
    storage_confidence    TEXT NOT NULL DEFAULT 'inferred_from_dept'
                          CHECK (storage_confidence IN ('explicit', 'inferred_from_dept')),
    store_category_key    TEXT,
    store_category_label  TEXT,
    generic_name          TEXT,
    is_organic            INTEGER NOT NULL DEFAULT 0 CHECK (is_organic IN (0, 1)),
    qty_dimension         TEXT CHECK (qty_dimension IS NULL OR qty_dimension IN ('mass', 'volume', 'count')),
    qty_amount_milli      INTEGER CHECK (qty_amount_milli IS NULL OR qty_amount_milli > 0),
    qty_sale_unit         TEXT CHECK (qty_sale_unit IS NULL OR length(qty_sale_unit) BETWEEN 1 AND 32),
    qty_pack_count        INTEGER NOT NULL DEFAULT 1 CHECK (qty_pack_count >= 1),
    image_url             TEXT,
    first_seen_on         TEXT,
    last_seen_on          TEXT,
    last_checked_at       TEXT,
    last_unavailable_at   TEXT,
    sold_out_announced_at TEXT,
    CHECK ((qty_dimension IS NULL) = (qty_amount_milli IS NULL)),
    CHECK (NOT (gtin IS NULL AND gtin_restricted = 1)),
    UNIQUE (store_key, ref)
) STRICT;

CREATE INDEX ix_sku_concept ON sku (concept_key);
CREATE INDEX ix_sku_gtin ON sku (gtin) WHERE gtin IS NOT NULL;
CREATE INDEX ix_sku_store_category ON sku (store_key, store_category_key) WHERE store_category_key IS NOT NULL;
CREATE INDEX ix_sku_dept_storage ON sku (dept, storage);

CREATE TABLE offer_observation (
    sku_id        INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    location_ref  TEXT NOT NULL DEFAULT '',
    observed_on   TEXT NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('order', 'receipt', 'catalogue', 'enricher', 'other')),
    amount_minor  INTEGER CHECK (amount_minor IS NULL OR amount_minor >= 0),
    currency      TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    is_discounted INTEGER NOT NULL DEFAULT 0 CHECK (is_discounted IN (0, 1)),
    available     INTEGER CHECK (available IS NULL OR available IN (0, 1)),
    observed_at   TEXT NOT NULL,
    known_at      TEXT NOT NULL,
    CHECK (amount_minor IS NOT NULL OR available IS NOT NULL),
    PRIMARY KEY (sku_id, location_ref, observed_on, source)
) STRICT;

CREATE INDEX ix_offer_observation_sku_date ON offer_observation (sku_id, observed_on DESC, observed_at DESC);
CREATE INDEX ix_offer_observation_known ON offer_observation (sku_id, known_at DESC);

CREATE TABLE item (
    item_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name TEXT NOT NULL,
    dept           TEXT NOT NULL CHECK (dept IN (
                       'fish', 'meat', 'plant_protein', 'produce', 'dairy', 'bakery',
                       'frozen', 'dry_goods', 'drinks', 'snacks', 'household', 'other'
                   )),
    storage        TEXT NOT NULL CHECK (storage IN ('ambient', 'chilled', 'frozen')),
    created_at     TEXT NOT NULL
) STRICT;

CREATE TABLE item_sku (
    item_id     INTEGER NOT NULL REFERENCES item(item_id) ON DELETE CASCADE,
    sku_id      INTEGER NOT NULL UNIQUE REFERENCES sku(sku_id) ON DELETE CASCADE,
    evidence    TEXT NOT NULL CHECK (evidence IN ('gtin', 'lineage', 'human')),
    confidence  REAL NOT NULL DEFAULT 1.0 CHECK (confidence > 0.0 AND confidence <= 1.0),
    verified_by TEXT,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (item_id, sku_id)
) STRICT;

CREATE TABLE sku_similarity_prior (
    sku_a_id    INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    sku_b_id    INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    method      TEXT NOT NULL CHECK (method IN ('concept', 'kind_tokens', 'provider_alt', 'name_overlap')),
    score       REAL NOT NULL CHECK (score >= 0.0 AND score <= 1.0),
    computed_at TEXT NOT NULL,
    CHECK (sku_a_id < sku_b_id),
    PRIMARY KEY (sku_a_id, sku_b_id, method)
) STRICT;

CREATE INDEX ix_sku_similarity_b ON sku_similarity_prior (sku_b_id, method);

CREATE TABLE sku_allergen (
    sku_id              INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    eu14_code           TEXT NOT NULL CHECK (eu14_code IN (
                            'gluten', 'crustaceans', 'eggs', 'fish', 'peanuts', 'soybeans', 'milk',
                            'tree_nuts', 'celery', 'mustard', 'sesame', 'sulphites', 'lupin', 'molluscs'
                        )),
    level               TEXT NOT NULL CHECK (level IN ('contains', 'may_contain', 'free')),
    source              TEXT NOT NULL CHECK (source IN ('provider', 'kassal', 'lexicon')),
    claim_status        TEXT NOT NULL DEFAULT 'active' CHECK (claim_status IN ('active', 'withdrawn')),
    gtin_at_observation TEXT,
    observed_at         TEXT NOT NULL,
    known_at            TEXT NOT NULL,
    CHECK (NOT (source = 'lexicon' AND level = 'free')),
    PRIMARY KEY (sku_id, eu14_code, source, observed_at)
) STRICT;

CREATE INDEX ix_sku_allergen_code ON sku_allergen (eu14_code, level, claim_status);
CREATE INDEX ix_sku_allergen_known ON sku_allergen (sku_id, eu14_code, known_at DESC);

-- ============================================================================
-- Module 1: identity (Household Profile, Rules, Allergen Attestations, Trust & Context, 7 tables)
-- ============================================================================

CREATE TABLE household (
    household_id         TEXT NOT NULL PRIMARY KEY
                         CHECK (
                             length(household_id) BETWEEN 1 AND 32
                             AND substr(household_id, 1, 1) GLOB '[a-z0-9]'
                             AND household_id NOT GLOB '*[^a-z0-9_-]*'
                         ),
    display_name         TEXT,
    timezone             TEXT NOT NULL DEFAULT 'Europe/Oslo',
    locale               TEXT NOT NULL DEFAULT 'nb' CHECK (locale IN ('nb', 'en')),
    currency             TEXT NOT NULL DEFAULT 'NOK' CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    delivery_address_ref TEXT,
    bootstrapped_at      TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
) STRICT;

CREATE TABLE household_setting (
    setting_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    key             TEXT NOT NULL CHECK (length(key) BETWEEN 1 AND 64),
    value_json      TEXT NOT NULL,
    provenance      TEXT NOT NULL CHECK (provenance IN ('default', 'inferred', 'observed', 'stated')),
    source          TEXT NOT NULL DEFAULT 'bootstrap'
                    CHECK (source IN ('bootstrap', 'mcp', 'cli', 'household_toml', 'provider', 'v1_import')),
    effective_from  TEXT NOT NULL,
    effective_until TEXT,
    created_at      TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX ux_household_setting_active
    ON household_setting (household_id, key) WHERE effective_until IS NULL;
CREATE INDEX ix_household_setting_temporal
    ON household_setting (household_id, key, effective_from, effective_until);

CREATE TABLE household_member (
    version_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id        TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    member_id           TEXT NOT NULL CHECK (length(member_id) BETWEEN 1 AND 64),
    label               TEXT NOT NULL,
    role                TEXT NOT NULL DEFAULT 'adult' CHECK (role IN ('adult', 'child', 'guest')),
    birth_year          INTEGER CHECK (birth_year IS NULL OR (birth_year BETWEEN 1900 AND 2200)),
    portion_factor      REAL NOT NULL DEFAULT 1.0 CHECK (portion_factor > 0.0),
    external_entity_ref TEXT,
    diet_json           TEXT NOT NULL DEFAULT '[]',
    source              TEXT NOT NULL DEFAULT 'stated'
                        CHECK (source IN ('stated', 'household_toml', 'v1_import')),
    effective_from      TEXT NOT NULL,
    effective_until     TEXT,
    created_at          TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX ux_household_member_active
    ON household_member (household_id, member_id) WHERE effective_until IS NULL;
CREATE INDEX ix_household_member_temporal
    ON household_member (household_id, member_id, effective_from, effective_until);

CREATE TABLE household_rules (
    version_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id      TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    rule_id           TEXT NOT NULL CHECK (length(rule_id) BETWEEN 1 AND 64),
    kind              TEXT NOT NULL CHECK (kind IN ('exclude', 'prefer', 'require', 'limit')),
    pattern           TEXT NOT NULL,
    match_on          TEXT NOT NULL DEFAULT 'name'
                      CHECK (match_on IN ('eu14', 'name', 'concept', 'dept', 'dinner_kind', 'recipe')),
    eu14_code         TEXT CHECK (eu14_code IS NULL OR eu14_code IN (
                          'gluten', 'crustaceans', 'eggs', 'fish', 'peanuts', 'soybeans', 'milk',
                          'tree_nuts', 'celery', 'mustard', 'sesame', 'sulphites', 'lupin', 'molluscs'
                      )),
    severity          TEXT NOT NULL DEFAULT 'soft' CHECK (severity IN ('hard', 'soft')),
    allow_may_contain INTEGER NOT NULL DEFAULT 0 CHECK (allow_may_contain IN (0, 1)),
    max_per_week      INTEGER CHECK (max_per_week IS NULL OR max_per_week >= 0),
    weekday           INTEGER CHECK (weekday IS NULL OR (weekday BETWEEN 0 AND 6)),
    member_id         TEXT,   -- RESTRICT enforced by skafferi.store: members with active rules cannot retire without resolving rules
    reason            TEXT,
    source            TEXT NOT NULL DEFAULT 'stated'
                      CHECK (source IN ('stated', 'learned', 'household_toml', 'v1_import')),
    effective_from    TEXT NOT NULL,
    effective_until   TEXT,
    created_at        TEXT NOT NULL,
    CHECK ((match_on = 'eu14') = (eu14_code IS NOT NULL))
) STRICT;

CREATE UNIQUE INDEX ux_household_rules_active
    ON household_rules (household_id, rule_id) WHERE effective_until IS NULL;
CREATE INDEX ix_household_rules_temporal
    ON household_rules (household_id, rule_id, effective_from, effective_until);
CREATE INDEX ix_household_rules_active
    ON household_rules (household_id, severity, kind) WHERE effective_until IS NULL;

-- Per-household human label checks (never shared across households in sku_allergen)
CREATE TABLE household_sku_allergen (
    attestation_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id        TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    sku_id              INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    eu14_code           TEXT NOT NULL CHECK (eu14_code IN (
                            'gluten', 'crustaceans', 'eggs', 'fish', 'peanuts', 'soybeans', 'milk',
                            'tree_nuts', 'celery', 'mustard', 'sesame', 'sulphites', 'lupin', 'molluscs'
                        )),
    level               TEXT NOT NULL CHECK (level IN ('contains', 'may_contain', 'free')),
    claim_status        TEXT NOT NULL DEFAULT 'active' CHECK (claim_status IN ('active', 'withdrawn')),
    gtin_at_observation TEXT,
    evidence_revision   TEXT,
    confirmed_via       TEXT NOT NULL CHECK (confirmed_via IN ('local_cli', 'confirmed_code')),
    observed_at         TEXT NOT NULL,
    known_at            TEXT NOT NULL
) STRICT;

CREATE INDEX ix_household_sku_allergen_lookup
    ON household_sku_allergen (household_id, sku_id, eu14_code, known_at DESC);

CREATE TABLE household_trusted_sku (
    household_id  TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    sku_id        INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    eu14_code     TEXT NOT NULL CHECK (eu14_code IN (
                      'gluten', 'crustaceans', 'eggs', 'fish', 'peanuts', 'soybeans', 'milk',
                      'tree_nuts', 'celery', 'mustard', 'sesame', 'sulphites', 'lupin', 'molluscs'
                  )),
    basis         TEXT NOT NULL CHECK (basis IN ('human_confirmed', 'grandfathered_history')),
    trust_scope   TEXT NOT NULL DEFAULT 'unknown_only'
                  CHECK (trust_scope IN ('unknown_only', 'includes_may_contain')),
    gtin_at_grant TEXT,
    granted_at    TEXT NOT NULL,
    revoked_at    TEXT,
    revoke_reason TEXT,
    note          TEXT,
    PRIMARY KEY (household_id, sku_id, eu14_code, granted_at)
) STRICT;

CREATE UNIQUE INDEX ux_household_trusted_sku_active
    ON household_trusted_sku (household_id, sku_id, eu14_code) WHERE revoked_at IS NULL;

CREATE TABLE facts (
    fact_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id  TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    subject       TEXT NOT NULL,
    predicate     TEXT NOT NULL,
    value         TEXT NOT NULL,
    confidence    REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    source        TEXT NOT NULL CHECK (source IN ('observed', 'asked', 'inferred', 'stated')),
    evidence_json TEXT,
    learned_at    TEXT NOT NULL,
    superseded_by INTEGER REFERENCES facts(fact_id),
    active        INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
) STRICT;

CREATE INDEX ix_facts_lookup ON facts (household_id, subject, predicate, active);

-- ============================================================================
-- Infrastructure (household-scoped): Poll State, Tokens, Audit, Idempotency (4 tables)
-- ============================================================================

CREATE TABLE poll_state (
    household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    task_key     TEXT NOT NULL CHECK (length(task_key) BETWEEN 1 AND 64),
    ok           INTEGER NOT NULL DEFAULT 1 CHECK (ok IN (0, 1)),
    last_run_at  TEXT NOT NULL,
    last_ok_at   TEXT,
    duration_ms  INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
    error_code   TEXT,
    detail_json  TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (household_id, task_key)
) STRICT;

CREATE TABLE api_tokens (
    token_id     TEXT NOT NULL PRIMARY KEY CHECK (length(token_id) BETWEEN 1 AND 64),
    household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    label        TEXT NOT NULL,
    scope        TEXT NOT NULL CHECK (scope IN ('mcp_read', 'mcp_default', 'mcp_full', 'mcp_chat', 'mcp_plan', 'mcp_retro')),
    token_hash   TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    revoked_at   TEXT,
    last_used_at TEXT
) STRICT;

CREATE INDEX ix_api_tokens_household ON api_tokens (household_id, revoked_at);

CREATE TABLE action_log (
    action_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id        TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    actor               TEXT NOT NULL CHECK (actor IN ('mcp', 'scheduler', 'cli', 'system')),
    scope               TEXT,
    tool_or_job         TEXT NOT NULL,
    mutating            INTEGER NOT NULL DEFAULT 0 CHECK (mutating IN (0, 1)),
    ok                  INTEGER NOT NULL DEFAULT 1 CHECK (ok IN (0, 1)),
    error_code          TEXT,
    idempotency_key     TEXT,
    args_sha256         TEXT,
    result_summary_json TEXT,
    duration_ms         INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
    created_at          TEXT NOT NULL
) STRICT;

CREATE INDEX ix_action_log_recent ON action_log (household_id, created_at DESC);
CREATE INDEX ix_action_log_mutating ON action_log (household_id, mutating, created_at DESC);

CREATE TABLE mcp_idempotency (
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    scope           TEXT NOT NULL,
    tool            TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    args_sha256     TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (household_id, scope, tool, idempotency_key)
) STRICT;

CREATE INDEX ix_mcp_idempotency_created ON mcp_idempotency (created_at);

-- ============================================================================
-- Module 5: meals (Recipes, Dinner Plan, Dinner Pages, Recurring Meals, 5 tables)
-- (Declared before purchase_recipe so composite FKs resolve cleanly)
-- ============================================================================

CREATE TABLE recipes (
    household_id           TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    recipe_id              TEXT NOT NULL CHECK (length(recipe_id) BETWEEN 1 AND 128),
    source                 TEXT NOT NULL,
    store_ref              TEXT,
    title                  TEXT NOT NULL,
    url                    TEXT,
    provider_name          TEXT,
    prep_minutes           INTEGER CHECK (prep_minutes IS NULL OR prep_minutes >= 0),
    ingredients_json       TEXT NOT NULL DEFAULT '[]',
    kinds_json             TEXT NOT NULL DEFAULT '[]',
    base_portions          REAL CHECK (base_portions IS NULL OR base_portions > 0.0),
    default_portions       REAL CHECK (default_portions IS NULL OR default_portions > 0.0),
    store_list_ref         TEXT,
    lead                   TEXT,
    steps_json             TEXT,
    tips_json              TEXT,
    amounts_json           TEXT,
    difficulty             TEXT,
    image_url              TEXT,
    household_version_json TEXT,
    times_used             INTEGER NOT NULL DEFAULT 0 CHECK (times_used >= 0),
    last_used_on           TEXT,
    liked                  INTEGER CHECK (liked IS NULL OR liked IN (-1, 0, 1)),
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    PRIMARY KEY (household_id, recipe_id)
) STRICT;

CREATE INDEX ix_recipes_source ON recipes (household_id, source);

CREATE TABLE dinner_plan (
    household_id     TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    plan_date        TEXT NOT NULL,
    cycle_anchor_on  TEXT NOT NULL,
    recipe_id        TEXT,
    status           TEXT NOT NULL CHECK (status IN ('proposed', 'accepted', 'skipped', 'dropped', 'cooked')),
    rationale_json   TEXT,
    portions         REAL CHECK (portions IS NULL OR portions > 0.0),
    adjustments_json TEXT,
    chosen_by        TEXT CHECK (chosen_by IS NULL OR chosen_by IN ('household', 'planner', 'fallback')),
    rating           TEXT CHECK (rating IS NULL OR rating IN ('again', 'fine', 'never')),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (household_id, plan_date),
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE INDEX ix_dinner_plan_cycle ON dinner_plan (household_id, cycle_anchor_on);

CREATE TABLE dinner_pages (
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    plan_date       TEXT NOT NULL,
    recipe_id       TEXT NOT NULL,
    store_key       TEXT NOT NULL REFERENCES store(store_key),
    cycle_anchor_on TEXT NOT NULL,
    list_ref        TEXT,
    title           TEXT,
    description     TEXT,
    products_json   TEXT,
    state           TEXT NOT NULL DEFAULT 'ours' CHECK (state IN ('ours', 'theirs', 'gone')),
    image_done      INTEGER NOT NULL DEFAULT 0 CHECK (image_done IN (0, 1)),
    checked_at      TEXT,
    written_at      TEXT,
    PRIMARY KEY (household_id, plan_date, recipe_id),
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE INDEX ix_dinner_pages_cycle ON dinner_pages (household_id, cycle_anchor_on);

CREATE TABLE recurring_meals (
    version_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id     TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    meal_id          TEXT NOT NULL CHECK (length(meal_id) BETWEEN 1 AND 64),
    name             TEXT NOT NULL,
    per_weekday_json TEXT NOT NULL,
    member_ids_json  TEXT,
    source           TEXT NOT NULL DEFAULT 'stated'
                     CHECK (source IN ('stated', 'household_toml', 'v1_import')),
    effective_from   TEXT NOT NULL,
    effective_until  TEXT,
    updated_at       TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX ux_recurring_meals_active
    ON recurring_meals (household_id, meal_id) WHERE effective_until IS NULL;
CREATE INDEX ix_recurring_meals_temporal
    ON recurring_meals (household_id, meal_id, effective_from, effective_until);

CREATE TABLE written_recipes (
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    fingerprint     TEXT NOT NULL CHECK (length(fingerprint) BETWEEN 1 AND 128),
    recipe_id       TEXT NOT NULL,
    portions        REAL CHECK (portions IS NULL OR portions > 0.0),
    body_json       TEXT,
    model           TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (household_id, fingerprint),
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE INDEX ix_written_recipes_recipe ON written_recipes (household_id, recipe_id);

-- ============================================================================
-- Unified Purchases (identity / consumption input, 4 tables)
-- ============================================================================

CREATE TABLE purchase_event (
    purchase_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id       TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key          TEXT NOT NULL REFERENCES store(store_key),
    external_ref       TEXT NOT NULL CHECK (length(external_ref) BETWEEN 1 AND 128),
    kind               TEXT NOT NULL CHECK (kind IN ('main_order', 'top_up', 'receipt')),
    kind_source        TEXT NOT NULL DEFAULT 'inferred'
                       CHECK (kind_source IN ('inferred', 'stated', 'source_default')),
    status             TEXT NOT NULL CHECK (status IN ('placed', 'amendable', 'delivered', 'cancelled', 'settled')),
    ordered_at         TEXT,
    occurred_on        TEXT,
    occurred_at        TEXT,
    cutoff_at          TEXT,
    total_minor        INTEGER NOT NULL DEFAULT 0,
    delivery_fee_minor INTEGER NOT NULL DEFAULT 0 CHECK (delivery_fee_minor >= 0),
    currency           TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    is_special_event   INTEGER NOT NULL DEFAULT 0 CHECK (is_special_event IN (0, 1)),
    pantry_absorbed_at TEXT,
    settled_at         TEXT,
    fetched_at         TEXT NOT NULL,
    known_at           TEXT NOT NULL,
    UNIQUE (household_id, store_key, external_ref)
) STRICT;

CREATE INDEX ix_purchase_event_occurred
    ON purchase_event (household_id, kind, occurred_on);
CREATE INDEX ix_purchase_event_known
    ON purchase_event (household_id, kind, known_at);
CREATE INDEX ix_purchase_event_store_occurred
    ON purchase_event (household_id, store_key, occurred_on);

CREATE TABLE purchase_line (
    purchase_id      INTEGER NOT NULL REFERENCES purchase_event(purchase_id) ON DELETE CASCADE,
    sku_id           INTEGER NOT NULL REFERENCES sku(sku_id),
    name_at_purchase TEXT NOT NULL,
    quantity_milli   INTEGER NOT NULL CHECK (quantity_milli > 0),
    gross_minor      INTEGER NOT NULL CHECK (gross_minor >= 0),
    currency         TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    had_discount     INTEGER NOT NULL DEFAULT 0 CHECK (had_discount IN (0, 1)),
    from_recipe_id   TEXT,
    PRIMARY KEY (purchase_id, sku_id)
) STRICT;

CREATE INDEX ix_purchase_line_sku ON purchase_line (sku_id, purchase_id);

CREATE TABLE purchase_line_removal (
    purchase_id            INTEGER NOT NULL REFERENCES purchase_event(purchase_id) ON DELETE CASCADE,
    sku_id                 INTEGER NOT NULL REFERENCES sku(sku_id),
    removed_quantity_milli INTEGER NOT NULL CHECK (removed_quantity_milli > 0),
    removed_gross_minor    INTEGER NOT NULL DEFAULT 0 CHECK (removed_gross_minor >= 0),
    origin                 TEXT NOT NULL DEFAULT 'post_checkout'
                           CHECK (origin IN ('post_checkout', 'agent_amendment', 'stockout_credit', 'legacy_unknown')),
    PRIMARY KEY (purchase_id, sku_id, origin)
) STRICT;

CREATE TABLE purchase_recipe (
    purchase_id       INTEGER NOT NULL REFERENCES purchase_event(purchase_id) ON DELETE CASCADE,
    household_id      TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    recipe_id         TEXT NOT NULL,
    title_at_purchase TEXT,
    provider_name     TEXT,
    PRIMARY KEY (purchase_id, recipe_id),
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE INDEX ix_purchase_recipe_household ON purchase_recipe (household_id, recipe_id);

-- ============================================================================
-- Module 2: presence (Calendar Events & Effective-Dated Presence Slots, 2 tables)
-- ============================================================================

CREATE TABLE calendar_events (
    household_id     TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    source_key       TEXT NOT NULL CHECK (length(source_key) BETWEEN 1 AND 128),
    uid              TEXT NOT NULL CHECK (length(uid) BETWEEN 1 AND 512),
    summary          TEXT NOT NULL,
    summary_sha256   TEXT NOT NULL,
    starts_at        TEXT NOT NULL,
    ends_at          TEXT NOT NULL,
    all_day          INTEGER NOT NULL DEFAULT 0 CHECK (all_day IN (0, 1)),
    classification   TEXT CHECK (classification IS NULL OR classification IN (
                         'normal', 'eating_out', 'guests', 'time_squeezed', 'away', 'covered', 'event'
                     )),
    classified_by    TEXT CHECK (classified_by IS NULL OR classified_by IN ('model', 'human', 'rule')),
    classified_at    TEXT,
    affects_dinner   INTEGER NOT NULL DEFAULT 0 CHECK (affects_dinner IN (0, 1)),
    guests_adults    INTEGER NOT NULL DEFAULT 0 CHECK (guests_adults >= 0),
    guests_children  INTEGER NOT NULL DEFAULT 0 CHECK (guests_children >= 0),
    confidence       REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    attribution_json TEXT,
    last_seen_at     TEXT NOT NULL,
    tombstoned_at    TEXT,
    CHECK ((classification IS NULL) = (classified_by IS NULL)),
    PRIMARY KEY (household_id, source_key, uid)
) STRICT;

-- Serves the exact query in Spec 01 §6.5
CREATE INDEX ix_calendar_events_unclassified
    ON calendar_events (household_id, starts_at, uid)
    WHERE classification IS NULL AND tombstoned_at IS NULL;

CREATE INDEX ix_calendar_events_window
    ON calendar_events (household_id, starts_at, ends_at)
    WHERE tombstoned_at IS NULL;

CREATE TABLE presence_slots (
    slot_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id     TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    slot_date        TEXT NOT NULL,
    dinner_needed    INTEGER NOT NULL DEFAULT 1 CHECK (dinner_needed IN (0, 1)),
    adults_home      INTEGER NOT NULL DEFAULT 2 CHECK (adults_home >= 0),
    kids_home        INTEGER NOT NULL DEFAULT 0 CHECK (kids_home >= 0),
    max_prep_minutes INTEGER CHECK (max_prep_minutes IS NULL OR max_prep_minutes >= 0),
    occasion         TEXT NOT NULL DEFAULT 'normal' CHECK (occasion IN (
                         'normal', 'eating_out', 'guests', 'time_squeezed', 'away', 'covered', 'event'
                     )),
    confidence       REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    evidence_json    TEXT NOT NULL DEFAULT '[]',
    source           TEXT NOT NULL DEFAULT 'calendar' CHECK (source IN ('calendar', 'stated')),
    effective_from   TEXT NOT NULL,
    effective_until  TEXT,
    computed_at      TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX ux_presence_slots_active
    ON presence_slots (household_id, slot_date, source) WHERE effective_until IS NULL;
CREATE INDEX ix_presence_slots_temporal
    ON presence_slots (household_id, slot_date, effective_from, effective_until);

-- ============================================================================
-- Module 4: inventory (Policies, Substitutions, Pantry & Usage, 4 tables)
-- ============================================================================

CREATE TABLE product_policy (
    version_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id             TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    policy_id                TEXT NOT NULL CHECK (length(policy_id) BETWEEN 1 AND 64),
    policy                   TEXT NOT NULL CHECK (policy IN (
                                 'human_managed', 'slow_staple', 'weekly_cap', 'keep_on_hand'
                             )),
    sku_id                   INTEGER REFERENCES sku(sku_id),
    concept_pattern          TEXT,
    group_key                TEXT,
    prefer_sku_id            INTEGER REFERENCES sku(sku_id),
    bulk_threshold_milli     INTEGER CHECK (bulk_threshold_milli IS NULL OR bulk_threshold_milli > 0),
    weeks_per_unit           REAL CHECK (weeks_per_unit IS NULL OR weeks_per_unit > 0.0),
    max_units_per_week_milli INTEGER CHECK (max_units_per_week_milli IS NULL OR max_units_per_week_milli >= 0),
    min_units_per_week_milli INTEGER CHECK (min_units_per_week_milli IS NULL OR min_units_per_week_milli >= 0),
    member_min_units_milli   INTEGER CHECK (member_min_units_milli IS NULL OR member_min_units_milli >= 0),
    keep_units_milli         INTEGER CHECK (keep_units_milli IS NULL OR keep_units_milli >= 0),
    reason                   TEXT,
    source                   TEXT NOT NULL DEFAULT 'stated'
                             CHECK (source IN ('stated', 'learned', 'household_toml', 'v1_import')),
    effective_from           TEXT NOT NULL,
    effective_until          TEXT,
    created_at               TEXT NOT NULL,
    CHECK ((sku_id IS NULL) <> (concept_pattern IS NULL))
) STRICT;

CREATE UNIQUE INDEX ux_product_policy_active_id
    ON product_policy (household_id, policy_id) WHERE effective_until IS NULL;
CREATE UNIQUE INDEX ux_product_policy_active_sku
    ON product_policy (household_id, policy, sku_id)
    WHERE sku_id IS NOT NULL AND effective_until IS NULL;
CREATE UNIQUE INDEX ux_product_policy_active_concept
    ON product_policy (household_id, policy, concept_pattern)
    WHERE concept_pattern IS NOT NULL AND effective_until IS NULL;
CREATE INDEX ix_product_policy_temporal
    ON product_policy (household_id, policy, effective_from, effective_until);
CREATE INDEX ix_product_policy_group
    ON product_policy (household_id, group_key) WHERE group_key IS NOT NULL;

CREATE TABLE substitutions (
    substitution_id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    from_sku_id     INTEGER NOT NULL REFERENCES sku(sku_id),
    to_sku_id       INTEGER NOT NULL REFERENCES sku(sku_id),
    reason          TEXT NOT NULL CHECK (reason IN ('discontinued', 'seasonal', 'size_change', 'user', 'learned')),
    confidence      REAL NOT NULL DEFAULT 0.5 CHECK (confidence > 0.0 AND confidence <= 1.0),
    source          TEXT NOT NULL DEFAULT 'stated'
                    CHECK (source IN ('stated', 'learned', 'catalogue', 'v1_import')),
    effective_from  TEXT NOT NULL,
    effective_until TEXT,
    created_at      TEXT NOT NULL,
    CHECK (from_sku_id <> to_sku_id)
) STRICT;

CREATE UNIQUE INDEX ux_substitutions_active
    ON substitutions (household_id, from_sku_id, to_sku_id) WHERE effective_until IS NULL;
CREATE INDEX ix_substitutions_temporal
    ON substitutions (household_id, from_sku_id, effective_from, effective_until);

CREATE TABLE pantry (
    household_id          TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    concept_key           TEXT NOT NULL CHECK (length(concept_key) BETWEEN 1 AND 256),
    item_id               INTEGER REFERENCES item(item_id),
    estimated_units_milli INTEGER NOT NULL DEFAULT 0 CHECK (estimated_units_milli >= 0),
    residual_dimension    TEXT CHECK (residual_dimension IS NULL OR residual_dimension IN ('mass', 'volume', 'count')),
    residual_amount_milli INTEGER CHECK (residual_amount_milli IS NULL OR residual_amount_milli >= 0),
    last_confirmed_at     TEXT,
    confirmed_units_milli INTEGER CHECK (confirmed_units_milli IS NULL OR confirmed_units_milli >= 0),
    confidence            REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    updated_at            TEXT NOT NULL,
    CHECK ((residual_dimension IS NULL) = (residual_amount_milli IS NULL)),
    PRIMARY KEY (household_id, concept_key)
) STRICT;

CREATE INDEX ix_pantry_item ON pantry (household_id, item_id) WHERE item_id IS NOT NULL;

CREATE TABLE pantry_usage (
    household_id   TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    concept_key    TEXT NOT NULL CHECK (length(concept_key) BETWEEN 1 AND 256),
    dinner_factor  REAL CHECK (dinner_factor IS NULL OR (dinner_factor >= 0.25 AND dinner_factor <= 4.0)),
    per_week_milli INTEGER NOT NULL DEFAULT 0,
    observations   INTEGER NOT NULL DEFAULT 0 CHECK (observations >= 0),
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (household_id, concept_key)
) STRICT;

-- ============================================================================
-- Module 6: composer (Proposals & Normalized Lines, 2 tables)
-- ============================================================================

CREATE TABLE cart_proposals (
    proposal_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id       TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key          TEXT NOT NULL REFERENCES store(store_key),
    cycle_id           TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    cycle_anchor_on    TEXT NOT NULL,
    horizon_days       INTEGER NOT NULL DEFAULT 7 CHECK (horizon_days > 0),
    total_minor        INTEGER NOT NULL DEFAULT 0 CHECK (total_minor >= 0),
    delivery_fee_minor INTEGER NOT NULL DEFAULT 0 CHECK (delivery_fee_minor >= 0),
    currency           TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    item_count         INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    dry_run            INTEGER NOT NULL DEFAULT 1 CHECK (dry_run IN (0, 1)),
    created_at         TEXT NOT NULL
) STRICT;

CREATE INDEX ix_cart_proposals_cycle
    ON cart_proposals (household_id, store_key, cycle_id, proposal_id DESC);

CREATE TABLE proposal_lines (
    proposal_id        INTEGER NOT NULL REFERENCES cart_proposals(proposal_id) ON DELETE CASCADE,
    sku_id             INTEGER NOT NULL REFERENCES sku(sku_id),
    name_snapshot      TEXT NOT NULL,
    quantity_milli     INTEGER NOT NULL CHECK (quantity_milli > 0),
    layer              TEXT NOT NULL,
    source             TEXT NOT NULL,
    reason_code        TEXT,
    reason_params_json TEXT,
    unit_price_minor   INTEGER CHECK (unit_price_minor IS NULL OR unit_price_minor >= 0),
    currency           TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    locked             INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
    confidence         REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    score              REAL,
    PRIMARY KEY (proposal_id, sku_id)
) STRICT;

CREATE INDEX ix_proposal_lines_sku ON proposal_lines (sku_id, proposal_id);

-- ============================================================================
-- Module 7: cart_sync (Baseline, Write Ledger, Human Edits & Order Amendments, 4 tables)
-- ============================================================================

CREATE TABLE cart_baseline (
    household_id   TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key      TEXT NOT NULL REFERENCES store(store_key),
    cycle_id       TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    sku_id         INTEGER NOT NULL REFERENCES sku(sku_id),
    group_ref      TEXT NOT NULL DEFAULT '',
    quantity_milli INTEGER NOT NULL CHECK (quantity_milli >= 0),
    proposal_id    INTEGER REFERENCES cart_proposals(proposal_id) ON DELETE SET NULL,
    from_recipe_id TEXT,
    from_list_ref  TEXT,
    written_at     TEXT NOT NULL,
    PRIMARY KEY (household_id, store_key, cycle_id, sku_id, group_ref)
) STRICT;

-- Durable pre-I/O intent ledger for crash recovery, reconciliation binding, and take_back
CREATE TABLE cart_write_ledger (
    write_id               TEXT NOT NULL PRIMARY KEY CHECK (length(write_id) BETWEEN 1 AND 64),
    household_id           TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key              TEXT NOT NULL REFERENCES store(store_key),
    cycle_id               TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    proposal_id            INTEGER REFERENCES cart_proposals(proposal_id) ON DELETE SET NULL,
    principal_authority    TEXT NOT NULL CHECK (principal_authority IN ('automated', 'mcp_agent', 'local_cli', 'confirmed_code')),
    source                 TEXT NOT NULL CHECK (source IN ('compose', 'mcp', 'cli', 'dinner_edit', 'stand_in', 'take_back')),
    idempotency_key        TEXT,
    snapshot_sha256        TEXT NOT NULL,
    before_ownership_json  TEXT NOT NULL,
    target_ownership_json  TEXT NOT NULL,
    verified_deltas_json   TEXT,
    status                 TEXT NOT NULL CHECK (status IN ('intent', 'in_flight', 'applied', 'partial_failure', 'aborted', 'rolled_back')),
    bound_purchase_id      INTEGER REFERENCES purchase_event(purchase_id) ON DELETE SET NULL,
    created_at             TEXT NOT NULL,
    completed_at           TEXT
) STRICT;

CREATE INDEX ix_cart_write_ledger_cycle
    ON cart_write_ledger (household_id, store_key, cycle_id, created_at DESC);

CREATE TABLE human_cart_edits (
    household_id         TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key            TEXT NOT NULL REFERENCES store(store_key),
    cycle_id             TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    expected_delivery_on TEXT,
    sku_id               INTEGER NOT NULL REFERENCES sku(sku_id),
    name_snapshot        TEXT,
    edit                 TEXT NOT NULL CHECK (edit IN ('removed', 'added', 'fewer', 'more')),
    agent_quantity_milli INTEGER CHECK (agent_quantity_milli IS NULL OR agent_quantity_milli >= 0),
    human_quantity_milli INTEGER CHECK (human_quantity_milli IS NULL OR human_quantity_milli >= 0),
    acknowledged         INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)),
    origin               TEXT NOT NULL DEFAULT 'cart' CHECK (origin IN ('cart', 'order', 'desk')),
    seen_at              TEXT NOT NULL,
    PRIMARY KEY (household_id, store_key, cycle_id, sku_id)
) STRICT;

CREATE INDEX ix_human_cart_edits_sku ON human_cart_edits (household_id, sku_id, edit);

CREATE TABLE order_amendments (
    household_id       TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key          TEXT NOT NULL REFERENCES store(store_key),
    external_ref       TEXT NOT NULL CHECK (length(external_ref) BETWEEN 1 AND 128),
    cycle_id           TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    cycle_anchor_on    TEXT NOT NULL,
    baseline_json      TEXT NOT NULL,
    extra_json         TEXT NOT NULL DEFAULT '{}',
    agent_removed_json TEXT NOT NULL DEFAULT '{}',
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (household_id, store_key, external_ref)
) STRICT;

-- ============================================================================
-- Module 8: learning (Reconciliations, Scorecards, Signals, Lessons, Posteriors, 5 tables)
-- ============================================================================

CREATE TABLE reconciliations (
    reconciliation_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id           TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    cycle_id               TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    cycle_anchor_on        TEXT NOT NULL,
    proposal_id            INTEGER REFERENCES cart_proposals(proposal_id) ON DELETE SET NULL,
    write_id               TEXT REFERENCES cart_write_ledger(write_id) ON DELETE SET NULL,
    purchase_id            INTEGER REFERENCES purchase_event(purchase_id) ON DELETE SET NULL,
    exact_sku_recall       REAL CHECK (exact_sku_recall IS NULL OR (exact_sku_recall >= 0.0 AND exact_sku_recall <= 1.0)),
    equivalent_fulfillment REAL CHECK (equivalent_fulfillment IS NULL OR (equivalent_fulfillment >= 0.0 AND equivalent_fulfillment <= 1.0)),
    precision_lines        REAL CHECK (precision_lines IS NULL OR (precision_lines >= 0.0 AND precision_lines <= 1.0)),
    unwanted_spend_minor   INTEGER CHECK (unwanted_spend_minor IS NULL OR unwanted_spend_minor >= 0),
    household_added_minor  INTEGER NOT NULL DEFAULT 0 CHECK (household_added_minor >= 0),
    unresolved_ingredients INTEGER NOT NULL DEFAULT 0 CHECK (unresolved_ingredients >= 0),
    currency               TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    diff_json              TEXT NOT NULL,
    created_at             TEXT NOT NULL,
    UNIQUE (household_id, cycle_id)
) STRICT;

CREATE TABLE retro_scorecards (
    household_id           TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    cycle_id               TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    cycle_anchor_on        TEXT NOT NULL,
    precision_lines        REAL NOT NULL CHECK (precision_lines >= 0.0 AND precision_lines <= 1.0),
    precision_spend        REAL NOT NULL CHECK (precision_spend >= 0.0 AND precision_spend <= 1.0),
    fp_lines               INTEGER NOT NULL CHECK (fp_lines >= 0),
    fp_spend_minor         INTEGER NOT NULL CHECK (fp_spend_minor >= 0),
    currency               TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    exact_sku_recall       REAL NOT NULL CHECK (exact_sku_recall >= 0.0 AND exact_sku_recall <= 1.0),
    equivalent_fulfillment REAL CHECK (equivalent_fulfillment IS NULL OR (equivalent_fulfillment >= 0.0 AND equivalent_fulfillment <= 1.0)),
    unresolved_ingredients INTEGER NOT NULL DEFAULT 0 CHECK (unresolved_ingredients >= 0),
    questions_period       INTEGER NOT NULL DEFAULT 0 CHECK (questions_period >= 0),
    gap_share              REAL NOT NULL DEFAULT 0.0 CHECK (gap_share >= 0.0 AND gap_share <= 1.0),
    computed_at            TEXT NOT NULL,
    PRIMARY KEY (household_id, cycle_id)
) STRICT;

CREATE TABLE implicit_signals (
    signal_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    kind            TEXT NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ('body', 'mcp')),
    anchor_kind     TEXT NOT NULL DEFAULT 'general',
    anchor_id       TEXT,
    sku_id          INTEGER REFERENCES sku(sku_id),
    recipe_id       TEXT,
    cycle_anchor_on TEXT,
    detail_json     TEXT,
    created_at      TEXT NOT NULL
) STRICT;

CREATE INDEX ix_implicit_signals_lookup
    ON implicit_signals (household_id, source, kind, created_at);
CREATE INDEX ix_implicit_signals_sku
    ON implicit_signals (household_id, sku_id, created_at) WHERE sku_id IS NOT NULL;

CREATE TABLE learned_lessons (
    household_id        TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    lesson_id           TEXT NOT NULL CHECK (length(lesson_id) BETWEEN 1 AND 64),
    kind                TEXT NOT NULL CHECK (kind IN (
                            'human_managed', 'weekly_cap', 'slow_staple', 'substitution', 'soft_exclude'
                        )),
    target_table        TEXT NOT NULL,
    target_key          TEXT NOT NULL,
    summary_reason_code TEXT,
    summary_params_json TEXT,
    summary_text        TEXT NOT NULL,
    evidence_json       TEXT NOT NULL,
    prior_state_json    TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    shown_in_summary_at TEXT,
    undone_at           TEXT,
    PRIMARY KEY (household_id, lesson_id)
) STRICT;

CREATE INDEX ix_learned_lessons_recent
    ON learned_lessons (household_id, created_at DESC);

CREATE TABLE learning_posteriors (
    household_id       TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    sku_id             INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    cycle_id           TEXT,
    alpha              REAL NOT NULL CHECK (alpha > 0.0),
    beta               REAL NOT NULL CHECK (beta > 0.0),
    refusal_count      INTEGER NOT NULL DEFAULT 0 CHECK (refusal_count >= 0),
    qty_cap_milli      INTEGER CHECK (qty_cap_milli IS NULL OR qty_cap_milli > 0),
    swap_target_sku_id INTEGER REFERENCES sku(sku_id),
    swap_count         INTEGER NOT NULL DEFAULT 0 CHECK (swap_count >= 0),
    last_event_on      TEXT,
    as_of_utc          TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (household_id, sku_id)
) STRICT;

-- ============================================================================
-- Inbox, Questions, Messages & Feedback (4 tables)
-- ============================================================================

CREATE TABLE inbox_items (
    household_id  TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    item_id       TEXT NOT NULL CHECK (length(item_id) BETWEEN 1 AND 128),
    fingerprint   TEXT NOT NULL,
    level         TEXT NOT NULL CHECK (level IN ('info', 'warning', 'error')),
    kind          TEXT NOT NULL,
    notify_tag    TEXT NOT NULL CHECK (
                      substr(notify_tag, 1, 9) = 'skafferi-'
                      AND length(notify_tag) BETWEEN 10 AND 73
                      AND substr(notify_tag, 10) NOT GLOB '*[^a-z0-9-]*'
                  ),
    error_code    TEXT,
    first_seen_at TEXT NOT NULL,
    claimed_at    TEXT,
    notified_at   TEXT,
    ignored_at    TEXT,
    opened_at     TEXT,
    resolved_at   TEXT,
    thread_id     TEXT CHECK (
                      thread_id IS NULL
                      OR (
                          length(thread_id) BETWEEN 1 AND 128
                          AND thread_id NOT GLOB '*[^A-Za-z0-9_.:-]*'
                          AND instr(thread_id, '..') = 0
                      )
                  ),
    PRIMARY KEY (household_id, item_id)
) STRICT;

CREATE INDEX ix_inbox_items_open
    ON inbox_items (household_id, level, first_seen_at)
    WHERE resolved_at IS NULL AND ignored_at IS NULL;
CREATE INDEX ix_inbox_items_error_dedup
    ON inbox_items (household_id, error_code, notified_at DESC)
    WHERE error_code IS NOT NULL;

CREATE TABLE questions (
    question_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id         TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    subject              TEXT,
    question_reason_code TEXT,
    question_params_json TEXT,
    question_text        TEXT NOT NULL,
    options_json         TEXT,
    form_json            TEXT,
    expected_value_minor INTEGER NOT NULL DEFAULT 0 CHECK (expected_value_minor >= 0),
    currency             TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    status               TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'expired', 'withdrawn')),
    answer               TEXT,
    answered_by          TEXT,
    answered_at          TEXT,
    asked_via            TEXT,
    asked_at             TEXT,
    expires_at           TEXT,
    created_at           TEXT NOT NULL
) STRICT;

CREATE INDEX ix_questions_open
    ON questions (household_id, status, expected_value_minor DESC);
CREATE INDEX ix_questions_asked
    ON questions (household_id, asked_at);

CREATE TABLE messages (
    message_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    role         TEXT NOT NULL CHECK (role IN ('user', 'agent')),
    content      TEXT NOT NULL,
    channel      TEXT NOT NULL CHECK (channel IN ('mcp', 'cli', 'notification', 't3', 'assist', 'ui')),
    author       TEXT,
    action_id    INTEGER REFERENCES action_log(action_id) ON DELETE SET NULL,
    created_at   TEXT NOT NULL
) STRICT;

CREATE INDEX ix_messages_thread ON messages (household_id, created_at);

CREATE TABLE feedback (
    feedback_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    channel      TEXT NOT NULL,
    author       TEXT,
    anchor_kind  TEXT NOT NULL DEFAULT 'general',
    anchor_id    TEXT,
    choice       TEXT,
    words        TEXT,
    status       TEXT NOT NULL,
    outcome      TEXT,
    became_json  TEXT,
    action_id    INTEGER REFERENCES action_log(action_id) ON DELETE SET NULL,
    reading      TEXT,
    missing      TEXT,
    gap_class    TEXT,
    fixed_in     TEXT,
    note         TEXT,
    told_at      TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT
) STRICT;

CREATE INDEX ix_feedback_status ON feedback (household_id, status, created_at);

COMMIT;
```

Notes on initialization:

* `skafferi.store.open_database()` inserts the `schema_migrations` row `(1, '001_initial.sql', sha256, now)` and the singleton `instance_state` row `(1, fresh_instance_id, 'active', NULL, NULL, now)` immediately upon creating a fresh database (`01 §3.8`, `01 §4.3`).

---

### 3.3 Canonical Table and Column Index

Authoritative reference for Specs 03 and 04. Kept in lockstep with `001_initial.sql` plus later migrations by `tools/schema_index.py` and `test_schema_index.py` (`01 §1.7`). Total tables: **52** (3 instance/global infrastructure, 7 shared store/SKU catalogue, 42 household-scoped; `recipe_jobs` comes from `002_recipe_cards.sql`).

| Table | Owner | Scope | Primary Key | Key Columns (complete column list) |
|---|---|---|---|---|
| `action_log` | `services` / `mcp` | Household | `action_id` | `action_id`, `household_id`, `actor`, `scope`, `tool_or_job`, `mutating`, `ok`, `error_code`, `idempotency_key`, `args_sha256`, `result_summary_json`, `duration_ms`, `created_at` |
| `api_tokens` | `mcp` / `cli` | Household | `token_id` | `token_id`, `household_id`, `label`, `scope`, `token_hash`, `created_at`, `expires_at`, `revoked_at`, `last_used_at` |
| `calendar_events` | `presence` | Household | `(household_id, source_key, uid)` | `household_id`, `source_key`, `uid`, `summary`, `summary_sha256`, `starts_at`, `ends_at`, `all_day`, `classification`, `classified_by`, `classified_at`, `affects_dinner`, `guests_adults`, `guests_children`, `confidence`, `attribution_json`, `last_seen_at`, `tombstoned_at` |
| `cart_baseline` | `cart_sync` | Household | `(household_id, store_key, cycle_id, sku_id, group_ref)` | `household_id`, `store_key`, `cycle_id`, `sku_id`, `group_ref`, `quantity_milli`, `proposal_id`, `from_recipe_id`, `from_list_ref`, `written_at` |
| `cart_proposals` | `composer` | Household | `proposal_id` | `proposal_id`, `household_id`, `store_key`, `cycle_id`, `cycle_anchor_on`, `horizon_days`, `total_minor`, `delivery_fee_minor`, `currency`, `item_count`, `dry_run`, `created_at` |
| `cart_write_ledger` | `cart_sync` | Household | `write_id` | `write_id`, `household_id`, `store_key`, `cycle_id`, `proposal_id`, `principal_authority`, `source`, `idempotency_key`, `snapshot_sha256`, `before_ownership_json`, `target_ownership_json`, `verified_deltas_json`, `status`, `bound_purchase_id`, `created_at`, `completed_at` |
| `dinner_pages` | `meals` | Household | `(household_id, plan_date, recipe_id)` | `household_id`, `plan_date`, `recipe_id`, `store_key`, `cycle_anchor_on`, `list_ref`, `title`, `description`, `products_json`, `state`, `image_done`, `checked_at`, `written_at` |
| `dinner_plan` | `meals` | Household | `(household_id, plan_date)` | `household_id`, `plan_date`, `cycle_anchor_on`, `recipe_id`, `status`, `rationale_json`, `portions`, `adjustments_json`, `chosen_by`, `rating`, `created_at`, `updated_at` |
| `facts` | `identity` | Household | `fact_id` | `fact_id`, `household_id`, `subject`, `predicate`, `value`, `confidence`, `source`, `evidence_json`, `learned_at`, `superseded_by`, `active` |
| `feedback` | `services` / `learning` | Household | `feedback_id` | `feedback_id`, `household_id`, `channel`, `author`, `anchor_kind`, `anchor_id`, `choice`, `words`, `status`, `outcome`, `became_json`, `action_id`, `reading`, `missing`, `gap_class`, `fixed_in`, `note`, `told_at`, `created_at`, `updated_at` |
| `household` | `identity` | Household | `household_id` | `household_id`, `display_name`, `timezone`, `locale`, `currency`, `delivery_address_ref`, `bootstrapped_at`, `created_at`, `updated_at` |
| `household_member` | `identity` | Household | `version_id` | `version_id`, `household_id`, `member_id`, `label`, `role`, `birth_year`, `portion_factor`, `external_entity_ref`, `diet_json`, `source`, `effective_from`, `effective_until`, `created_at` |
| `household_rules` | `identity` | Household | `version_id` | `version_id`, `household_id`, `rule_id`, `kind`, `pattern`, `match_on`, `eu14_code`, `severity`, `allow_may_contain`, `max_per_week`, `weekday`, `member_id`, `reason`, `source`, `effective_from`, `effective_until`, `created_at` |
| `household_setting` | `identity` | Household | `setting_id` | `setting_id`, `household_id`, `key`, `value_json`, `provenance`, `source`, `effective_from`, `effective_until`, `created_at` |
| `household_sku_allergen` | `identity` | Household | `attestation_id` | `attestation_id`, `household_id`, `sku_id`, `eu14_code`, `level`, `claim_status`, `gtin_at_observation`, `evidence_revision`, `confirmed_via`, `observed_at`, `known_at` |
| `household_trusted_sku` | `identity` | Household | `(household_id, sku_id, eu14_code, granted_at)` | `household_id`, `sku_id`, `eu14_code`, `basis`, `trust_scope`, `gtin_at_grant`, `granted_at`, `revoked_at`, `revoke_reason`, `note` |
| `human_cart_edits` | `cart_sync` | Household | `(household_id, store_key, cycle_id, sku_id)` | `household_id`, `store_key`, `cycle_id`, `expected_delivery_on`, `sku_id`, `name_snapshot`, `edit`, `agent_quantity_milli`, `human_quantity_milli`, `acknowledged`, `origin`, `seen_at` |
| `implicit_signals` | `learning` | Household | `signal_id` | `signal_id`, `household_id`, `kind`, `source`, `anchor_kind`, `anchor_id`, `sku_id`, `recipe_id`, `cycle_anchor_on`, `detail_json`, `created_at` |
| `inbox_items` | `services` / `notify` | Household | `(household_id, item_id)` | `household_id`, `item_id`, `fingerprint`, `level`, `kind`, `notify_tag`, `error_code`, `first_seen_at`, `claimed_at`, `notified_at`, `ignored_at`, `opened_at`, `resolved_at`, `thread_id` |
| `instance_state` | `store` / `runtime` | Instance | `id` (`= 1`) | `id`, `instance_id`, `state`, `decommissioned_at`, `moved_to_hint`, `updated_at` |
| `item` | `identity` | Shared | `item_id` | `item_id`, `canonical_name`, `dept`, `storage`, `created_at` |
| `item_sku` | `identity` | Shared | `(item_id, sku_id)` | `item_id`, `sku_id`, `evidence`, `confidence`, `verified_by`, `created_at` |
| `learned_lessons` | `learning` | Household | `(household_id, lesson_id)` | `household_id`, `lesson_id`, `kind`, `target_table`, `target_key`, `summary_reason_code`, `summary_params_json`, `summary_text`, `evidence_json`, `prior_state_json`, `created_at`, `shown_in_summary_at`, `undone_at` |
| `learning_posteriors` | `learning` | Household | `(household_id, sku_id)` | `household_id`, `sku_id`, `cycle_id`, `alpha`, `beta`, `refusal_count`, `qty_cap_milli`, `swap_target_sku_id`, `swap_count`, `last_event_on`, `as_of_utc`, `updated_at` |
| `mcp_idempotency` | `mcp` | Household | `(household_id, scope, tool, idempotency_key)` | `household_id`, `scope`, `tool`, `idempotency_key`, `args_sha256`, `result_json`, `created_at` |
| `messages` | `services` / `notify` | Household | `message_id` | `message_id`, `household_id`, `role`, `content`, `channel`, `author`, `action_id`, `created_at` |
| `offer_observation` | `identity` | Shared | `(sku_id, location_ref, observed_on, source)` | `sku_id`, `location_ref`, `observed_on`, `source`, `amount_minor`, `currency`, `is_discounted`, `available`, `observed_at`, `known_at` |
| `order_amendments` | `cart_sync` | Household | `(household_id, store_key, external_ref)` | `household_id`, `store_key`, `external_ref`, `cycle_id`, `cycle_anchor_on`, `baseline_json`, `extra_json`, `agent_removed_json`, `updated_at` |
| `pantry` | `inventory` | Household | `(household_id, concept_key)` | `household_id`, `concept_key`, `item_id`, `estimated_units_milli`, `residual_dimension`, `residual_amount_milli`, `last_confirmed_at`, `confirmed_units_milli`, `confidence`, `updated_at` |
| `pantry_usage` | `inventory` | Household | `(household_id, concept_key)` | `household_id`, `concept_key`, `dinner_factor`, `per_week_milli`, `observations`, `updated_at` |
| `poll_state` | `runtime` / `services` | Household | `(household_id, task_key)` | `household_id`, `task_key`, `ok`, `last_run_at`, `last_ok_at`, `duration_ms`, `error_code`, `detail_json` |
| `presence_slots` | `presence` | Household | `slot_id` | `slot_id`, `household_id`, `slot_date`, `dinner_needed`, `adults_home`, `kids_home`, `max_prep_minutes`, `occasion`, `confidence`, `evidence_json`, `source`, `effective_from`, `effective_until`, `computed_at` |
| `product_policy` | `inventory` | Household | `version_id` | `version_id`, `household_id`, `policy_id`, `policy`, `sku_id`, `concept_pattern`, `group_key`, `prefer_sku_id`, `bulk_threshold_milli`, `weeks_per_unit`, `max_units_per_week_milli`, `min_units_per_week_milli`, `member_min_units_milli`, `keep_units_milli`, `reason`, `source`, `effective_from`, `effective_until`, `created_at` |
| `proposal_lines` | `composer` | Household | `(proposal_id, sku_id)` | `proposal_id`, `sku_id`, `name_snapshot`, `quantity_milli`, `layer`, `source`, `reason_code`, `reason_params_json`, `unit_price_minor`, `currency`, `locked`, `confidence`, `score` |
| `purchase_event` | `identity` / `consumption` | Household | `purchase_id` | `purchase_id`, `household_id`, `store_key`, `external_ref`, `kind`, `kind_source`, `status`, `ordered_at`, `occurred_on`, `occurred_at`, `cutoff_at`, `total_minor`, `delivery_fee_minor`, `currency`, `is_special_event`, `pantry_absorbed_at`, `settled_at`, `fetched_at`, `known_at` |
| `purchase_line` | `identity` / `consumption` | Household | `(purchase_id, sku_id)` | `purchase_id`, `sku_id`, `name_at_purchase`, `quantity_milli`, `gross_minor`, `currency`, `had_discount`, `from_recipe_id` |
| `purchase_line_removal` | `identity` / `learning` | Household | `(purchase_id, sku_id, origin)` | `purchase_id`, `sku_id`, `removed_quantity_milli`, `removed_gross_minor`, `origin` |
| `purchase_recipe` | `identity` / `meals` | Household | `(purchase_id, recipe_id)` | `purchase_id`, `household_id`, `recipe_id`, `title_at_purchase`, `provider_name` |
| `questions` | `services` / `learning` | Household | `question_id` | `question_id`, `household_id`, `subject`, `question_reason_code`, `question_params_json`, `question_text`, `options_json`, `form_json`, `expected_value_minor`, `currency`, `status`, `answer`, `answered_by`, `answered_at`, `asked_via`, `asked_at`, `expires_at`, `created_at` |
| `recipe_jobs` | `meals` | Household | `job_id` | `job_id`, `household_id`, `recipe_id`, `kind`, `instruction`, `status`, `attempts`, `not_before`, `last_error`, `created_at`, `updated_at` |
| `recipes` | `meals` | Household | `(household_id, recipe_id)` | `household_id`, `recipe_id`, `source`, `store_ref`, `title`, `url`, `provider_name`, `prep_minutes`, `ingredients_json`, `kinds_json`, `base_portions`, `default_portions`, `store_list_ref`, `lead`, `steps_json`, `tips_json`, `amounts_json`, `difficulty`, `image_url`, `household_version_json`, `times_used`, `last_used_on`, `liked`, `created_at`, `updated_at`, `recipe_type`, `aliases_json` |
| `reconciliations` | `learning` | Household | `reconciliation_id` | `reconciliation_id`, `household_id`, `cycle_id`, `cycle_anchor_on`, `proposal_id`, `write_id`, `purchase_id`, `exact_sku_recall`, `equivalent_fulfillment`, `precision_lines`, `unwanted_spend_minor`, `household_added_minor`, `unresolved_ingredients`, `currency`, `diff_json`, `created_at` |
| `recurring_meals` | `meals` | Household | `version_id` | `version_id`, `household_id`, `meal_id`, `name`, `per_weekday_json`, `member_ids_json`, `source`, `effective_from`, `effective_until`, `updated_at` |
| `retro_scorecards` | `learning` | Household | `(household_id, cycle_id)` | `household_id`, `cycle_id`, `cycle_anchor_on`, `precision_lines`, `precision_spend`, `fp_lines`, `fp_spend_minor`, `currency`, `exact_sku_recall`, `equivalent_fulfillment`, `unresolved_ingredients`, `questions_period`, `gap_share`, `computed_at` |
| `schema_migrations` | `store` | Instance | `version` | `version`, `name`, `checksum`, `applied_at` |
| `sku` | `identity` | Shared | `sku_id` | `sku_id`, `store_key`, `ref`, `name`, `concept_key`, `brand`, `gtin`, `gtin_restricted`, `dept`, `storage`, `storage_confidence`, `store_category_key`, `store_category_label`, `generic_name`, `is_organic`, `qty_dimension`, `qty_amount_milli`, `qty_sale_unit`, `qty_pack_count`, `image_url`, `first_seen_on`, `last_seen_on`, `last_checked_at`, `last_unavailable_at`, `sold_out_announced_at` |
| `sku_allergen` | `identity` | Shared | `(sku_id, eu14_code, source, observed_at)` | `sku_id`, `eu14_code`, `level`, `source`, `claim_status`, `gtin_at_observation`, `observed_at`, `known_at` |
| `sku_similarity_prior` | `identity` | Shared | `(sku_a_id, sku_b_id, method)` | `sku_a_id`, `sku_b_id`, `method`, `score`, `computed_at` |
| `store` | `identity` | Shared | `store_key` | `store_key`, `kind`, `display_name`, `currency`, `created_at` |
| `substitutions` | `inventory` | Household | `substitution_id` | `substitution_id`, `household_id`, `from_sku_id`, `to_sku_id`, `reason`, `confidence`, `source`, `effective_from`, `effective_until`, `created_at` |
| `transport_budgets` | `transport` | Instance | `budget_key` | `budget_key`, `minute_window`, `minute_count`, `hour_window`, `hour_count`, `day_window`, `day_count`, `updated_at` |
| `written_recipes` | `meals` | Household | `(household_id, fingerprint)` | `household_id`, `fingerprint`, `recipe_id`, `portions`, `body_json`, `model`, `attempts`, `last_attempt_at`, `created_at`, `version`, `needs_rewrite`, `retired_at` |

### 3.4 Module Ownership & Zero-Leak Replay Contract

All 9 domain modules from `01 §2.1` map cleanly onto the schema:

| Module | Tables Owned / Read | Zero-Leak Replay Rule (`00 §5` item 7) |
|---|---|---|
| `identity` | `store`, `sku`, `offer_observation`, `item`, `item_sku`, `sku_similarity_prior`, `sku_allergen`, `household`, `household_setting`, `household_member`, `household_rules`, `household_trusted_sku`, `facts`, `purchase_event`, `purchase_line`, `purchase_line_removal`, `purchase_recipe` | `offer_observation` filtered strictly by `observed_on <= cutoff_on`; `household_setting`, `household_member`, `household_rules` filtered by `effective_from <= cutoff_at AND (effective_until IS NULL OR effective_until > cutoff_at)`; `household_trusted_sku` filtered by `granted_at <= cutoff_at AND (revoked_at IS NULL OR revoked_at > cutoff_at)`. |
| `presence` | `calendar_events`, `presence_slots` | `presence_slots` filtered by `effective_from <= cutoff_at AND (effective_until IS NULL OR effective_until > cutoff_at)`. |
| `consumption` | Stateless engine reading `purchase_event`, `purchase_line`, `presence_slots`, `sku`, `item_sku` | Zero stale `burn_rates` cache table (`F21`). Purchases strictly filtered by `occurred_on < cutoff_on AND status <> 'cancelled'`. |
| `inventory` | `product_policy`, `substitutions`, `pantry`, `pantry_usage` | `product_policy` and `substitutions` filtered by `effective_from <= cutoff_at AND (effective_until IS NULL OR effective_until > cutoff_at)`. Pantry replayed forward from historical purchases only. |
| `meals` | `recipes`, `dinner_plan`, `dinner_pages`, `recurring_meals`, `written_recipes`, `recipe_jobs` | `recurring_meals` effective-dated; `dinner_plan` and `purchase_recipe` filtered to `<= cutoff_on` (oracle-dinner vs staple-only replay split in Spec 03). |
| `composer` | `cart_proposals`, `proposal_lines` | Consumes only point-in-time snapshots from `identity`, `presence`, `consumption`, `inventory`, `meals`, and `learning`. |
| `cart_sync` | `cart_baseline`, `human_cart_edits`, `order_amendments` | `human_cart_edits` filtered strictly to `cycle_anchor_on < target_cycle` for learning. |
| `learning` | `reconciliations`, `retro_scorecards`, `implicit_signals`, `learned_lessons`, `learning_posteriors` | Rebuilt or queried strictly `before target_cycle`; never leaks current cycle outcomes backward. |
| `replay` | Stateless orchestrator over `HistoryView` (`01 §2.1`) reading the point-in-time slices above | Zero future peeking on availability, prices, policies, rules, substitutions, or household settings. |

### 3.5 Spec 01 Query & Contract Compatibility Verification

The DDL in §3.2 satisfies every SQL statement and constraint referenced in Spec 01 verbatim:

1. **`calendar_events` unclassified query (`01 §6.5`):**
   ```sql
   SELECT uid, summary, starts_at, ends_at
     FROM calendar_events
    WHERE household_id = ? AND classification IS NULL AND tombstoned_at IS NULL
      AND starts_at < ? AND ends_at > ?
    ORDER BY starts_at, uid
    LIMIT 20;
   ```
   Uses interval overlap bounds (catching multi-day trips already underway at `window.start`), served by `ix_calendar_events_unclassified`.
2. **`inbox_items` atomic claim (`01 §8.2`):**
   ```sql
   UPDATE inbox_items
      SET thread_id  = ?,
          claimed_at = ?,
          notified_at = CASE
              WHEN thread_id IS NOT DISTINCT FROM ? THEN notified_at
              ELSE NULL
          END
    WHERE household_id = ?
      AND item_id      = ?
      AND fingerprint  = ?
      AND ignored_at IS NULL
      AND resolved_at IS NULL;
   ```
   Separates claim state (`claimed_at` / `thread_id`) from delivery state (`notified_at`, sole writer `NotifyGate`), satisfying `PRIMARY KEY (household_id, item_id)`, `notify_tag` CHECK, and `thread_id` CHECK.

### 3.6 Explicit Exclusions

The following classes of data MUST NEVER appear in `skafferi.db`:

1. **`agent_limits` (spending ceilings & kill switch):** Structurally excluded from SQLite (`01 §3.3`, `00 §1.6`). Lives exclusively in `$SKAFFERI_HOME/config.toml` under `[limits]`, writable only by `skafferi.cli` via `skafferi.config.write`.
2. **Secrets and credentials:** Store passwords, API keys, Home Assistant tokens, ICS/CalDAV URLs/passwords, Apprise URLs, and raw MCP bearer tokens NEVER enter SQLite (`01 §3.5`). Only SHA-256 hashes of MCP tokens live in `api_tokens.token_hash`.
3. **Raw third-party payloads:** `orders.raw` (contains real street addresses and recipient names) and `calendar_events.raw` (contains attendees, locations, and descriptions) are dropped permanently (`01 §6.3`).
4. **v1 UI and in-body LLM runtime tables:** `agent_runs`, `agent_actions`, `agent_turns`, `burn_rates`, `cart_snapshot`, `cart_suggestions`, `context_digests`, `delivery_slots`, `discoveries`, `oda_checks`, `refresh_log`, and `schema_version` are excluded.

---

## 4. One-Way v1-to-v2 `skafferi.db` Importer (`skafferi.store.v1_import`)

The importer performs a deterministic, read-only-source, one-way migration from a v1 `oida.db` (at any v1 schema version up through migration 040) into a clean v2 `skafferi.db` plus a suggested TOML limits snippet.

### 4.1 Classification Overview of All 48 v1 Tables

Every one of the 48 tables present in v1 after migration 040 is accounted for below:

* **Durable household memory (migrated, 20 tables):** `agent_limits` *(exported to `limits.suggested.toml`, never SQLite)*, `dinner_plan`, `facts`, `feedback`, `household`, `household_members`, `household_rules`, `order_items`, `order_recipes`, `orders`, `pantry`, `pantry_usage`, `presence_slots`, `price_history`, `product_policy`, `products`, `recipes`, `recurring_meals`, `substitutions`, `written_recipes`.
* **Operational state (migrated selectively, 15 tables):** `api_tokens`, `calendar_events`, `cart_baseline`, `cart_edits`, `cart_proposals`, `dinner_pages`, `implicit_signals`, `inbox_state`, `learned_lessons`, `messages`, `order_amendments`, `proposal_lines`, `questions`, `reconciliations`, `retro_scorecards`.
* **v1 UI/runtime artifact (dropped, 13 tables):** `agent_actions`, `agent_runs`, `agent_turns`, `burn_rates`, `cart_snapshot`, `cart_suggestions`, `context_digests`, `delivery_slots`, `discoveries`, `mcp_idempotency`, `oda_checks`, `refresh_log`, `schema_version`.

### 4.2 Complete Table-by-Table, Column-by-Column Mapping (All 48 v1 Tables)

Notation:
* `H` = target `HouseholdId` from `[household] id` in `config.toml` (remapping v1 `'default'` to `H`; if a v1 DB has multiple distinct household IDs, `--household-id` selects which one to import, failing closed if ambiguous).
* `T0` = UTC timestamp of import run (`clock.now()`).
* `D0` = local date of import run in household timezone.
* `to_minor(val, cur)` = `Money.from_decimal(Decimal(str(val)), cur).amount_minor` (rejects `NaN`/`Inf`).
* `to_milli(val)` = `int((Decimal(str(val)) * Decimal(1000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))` (rejects `NaN`/`Inf`).
* `sku_map[product_id]` = deterministic surrogate `sku_id` assigned to `('oda', str(product_id))`.
* `canon_recipe(raw_id, source)` = returns `raw_id` if already prefixed (`oda:...` or `own:...`), else `f"oda:{raw_id}"` when `source == 'oda'` or bare digits, else `f"own:{raw_id}"`.

Before migrating any table, the importer seeds `store('oda', 'cart_store', 'Oda', household.currency, T0)`.

#### A. Durable Household Memory (20 Tables)

##### 1. `agent_limits` -> `$SKAFFERI_HOME/import/<UTC stamp>/limits.suggested.toml` (NOT SQLite)
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `household_id` | Report header comment | Match target household; reject `NULL` PK |
| `enabled` | `[limits] enabled` | `bool(enabled)` (`true` / `false`) |
| `max_cart_amount` *(REAL NOK)* | `[limits] max_cart_amount` | If non-NULL, Decimal string `f"{Decimal(str(v)).quantize(Decimal('0.01'), ROUND_HALF_UP)}"`; if NULL, commented out |
| `max_runs_per_day` | Dropped (report note) | Retired in-body LLM run cap |
| `max_usd_per_week` *(REAL USD)* | Dropped (report note) | Retired in-body LLM spend cap; Decimal-rounded USD value recorded in `report.json` |
| `halted_reason` | `[limits] halted_reason` | `halted_reason or ""` |
| `updated_at` | Report metadata | Recorded in `report.json` |

##### 2. `household` -> `household` + `household_setting`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `household_id` | `household.household_id` | Remap `'default'` -> `H`; reject `NULL` PK |
| `display_name` | `household.display_name` | Verbatim |
| `timezone` | `household.timezone` | Verbatim (validate with `ZoneInfo`) |
| `locale` | `household.locale` | Map `'nb_NO'` / `'nb'` / `'no'` -> `'nb'`, `'en*'` -> `'en'` |
| `currency` | `household.currency` | Uppercase ISO-4217 (default `'NOK'`) |
| `delivery_address_id` | `household.delivery_address_ref` | `str(delivery_address_id)` if non-NULL else `NULL` |
| `bootstrapped_at` | `household.bootstrapped_at` | Verbatim |
| `updated_at` | `household.updated_at` & `created_at` | `created_at = COALESCE(bootstrapped_at, updated_at)` |
| `provenance` *(JSON)* | `household_setting.provenance` | Per-field provenance lookup for exploded settings below (default `'observed'` if absent) |
| `order_weekday`, `order_cadence_days`, `deadline_weekday`, `deadline_time`, `dinner_time`, `dinners_per_week`, `organic_share`, `organic_policy`, `preferred_delivery_hour`, `slot_deadline_time`, `unattended_delivery`, `recipe_portions` | `household_setting` rows | One row per non-NULL scalar (`key = column_name`, `value_json`, `source = 'v1_import'`, `effective_from = COALESCE(bootstrapped_at, updated_at)`, `effective_until = NULL`) |
| `budget_target` *(REAL NOK)* | `household_setting` (`key = 'budget_target_minor'`) | `to_minor(budget_target, cur)` |
| `main_shop_threshold` *(REAL NOK)* | `household_setting` (`key = 'main_shop_threshold_minor'`) | `to_minor(main_shop_threshold, cur)` |
| `budget_headroom` *(REAL NOK)* | `household_setting` (`key = 'budget_headroom_minor'`) | `to_minor(budget_headroom, cur)` |
| `discovery_max_items`, `discovery_max_spend` *(REAL NOK)* | Dropped (report note) | Retired discovery scout settings (`F7`) |

##### 3. `household_members` -> `household_member`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `member_id` | `household_member.member_id` | Reject `NULL` PK |
| `household_id` | `household_member.household_id` | Remap -> `H` |
| `name` | `household_member.label` | Verbatim |
| `role` | `household_member.role` | Map unknown roles to `'adult'` with report note |
| `birth_year` | `household_member.birth_year` | Verbatim |
| `portion_factor` | `household_member.portion_factor` | Verbatim (clamp `> 0`) |
| `ha_person_entity` | `household_member.external_entity_ref` | Verbatim |
| `diet` *(JSON)* | `household_member.diet_json` + `household_rules` | `diet or '[]'`; any allergy/dietary restriction entries are also expanded into explicit active `household_rules` rows (`severity='hard'`, `member_id=member_id`, `source='v1_import'`) so the Novelty × Unknown gate covers member allergies. |
| `created_at` | `created_at`, `effective_from` | `effective_until = NULL`, `source = 'v1_import'` |

##### 4. `household_rules` -> `household_rules`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `rule_id` | `household_rules.rule_id` | Reject `NULL` PK |
| `household_id` | `household_rules.household_id` | Remap -> `H` |
| `kind` | `household_rules.kind` | Verbatim (`exclude \| prefer \| require \| limit`) |
| `pattern` | `household_rules.pattern` | Verbatim |
| `match_on` | `household_rules.match_on`, `eu14_code` | Map `'category'` -> `'dept'`, `'dinner'` -> `'dinner_kind'`. When `kind = 'exclude'` and `severity = 'hard'` and folded `pattern` unambiguously matches an EU-14 alias, set `match_on = 'eu14'` and `eu14_code`; if `pattern` is ambiguous `"nøtt"` / `"nøtter"`, fail safe by emitting **both** `tree_nuts` and `peanuts` rules and queuing a confirmation question asking the user if one can be relaxed. Keep `laktose` on `match_on = 'name'`. |
| `severity` | `household_rules.severity` | Verbatim (`hard \| soft`); `allow_may_contain = 0` |
| `reason` | `household_rules.reason` | Verbatim |
| `member_id` | `household_rules.member_id` | Verbatim (verified against migrated `household_member`) |
| `source` | `household_rules.source` | Map to `'stated'` / `'learned'` / `'v1_import'` |
| `active` | `household_rules.effective_until` | `NULL` if `active = 1` else `T0` |
| `created_at` | `created_at`, `effective_from` | Verbatim |
| `max_per_week`, `weekday` | `max_per_week`, `weekday` | Verbatim |

##### 5. `products` -> `sku` (+ availability snapshot in `offer_observation`)
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `product_id` | `sku.ref` (and surrogate `sku.sku_id`) | `store_key = 'oda'`, `ref = str(product_id)` (sorted ascending for deterministic `sku_id`) |
| `name` | `sku.name` | Verbatim |
| `concept` | `sku.concept_key` | Verbatim |
| `category`, `need_id`, `need`, `frozen` | `sku.dept`, `sku.storage`, `sku.storage_confidence`, `sku.store_category_key`, `sku.store_category_label` | Reads a standalone declarative Oda category-mapping data file (`oda_categories.toml`, decoupled from Phase 4 `skafferi-oda` package imports). `store_category_key = str(need_id)` if `need_id` non-NULL else `NULL`; `store_category_label = need`. |
| `brand` | `sku.brand` | Verbatim |
| `is_organic` | `sku.is_organic` | Verbatim |
| `unit_size` | `sku.qty_dimension`, `qty_amount_milli`, `qty_sale_unit`, `qty_pack_count` | Parse strictly via `Quantity` parser (`unit_size` first, then `name`) without conflating `g`/`ml`. Unparseable -> `NULL` dimension/amount. |
| `available`, `last_checked` | `sku.last_checked_at` + `offer_observation` | If `last_checked IS NOT NULL`, upsert availability on the latest `offer_observation` for `(sku_id, '', date(last_checked), 'catalogue')` (or attach `available` when price exists) so live stock survives cutover. |
| `first_seen`, `last_seen` | `sku.first_seen_on`, `sku.last_seen_on` | Verbatim dates |
| `last_unavailable`, `sold_out_announced` | `sku.last_unavailable_at`, `sku.sold_out_announced_at` | Verbatim |
| `generic_name`, `image_url` | `sku.generic_name`, `sku.image_url` | Verbatim |

*(No `item_sku` rows are fabricated from `concept` during import; weak same-concept pairs are recorded in `sku_similarity_prior(method='concept')` instead, preserving §1.4.)*

##### 6. `orders` -> `purchase_event` (+ `purchase_line_removal` extracted from `raw`)
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `order_number` | `purchase_event.external_ref` | Reject `NULL` PK; `household_id = H`, `store_key = 'oda'` |
| `delivered_on` | `purchase_event.occurred_on` | Verbatim |
| `delivered_at` | `purchase_event.occurred_at` | Parse to UTC ISO-8601 if valid ISO; else `NULL` (v1 sometimes stored Norwegian display strings) |
| `weekday` | Dropped | Derived deterministically from `occurred_on` |
| `gross_amount` *(REAL NOK)* | `purchase_event.total_minor` | `to_minor(gross_amount, currency)` |
| `currency` | `purchase_event.currency` | Verbatim (default `household.currency`) |
| `status` | `purchase_event.status` | Map Norwegian/v1 statuses (`Levert`/`delivered` -> `'settled'` if `occurred_on <= D0 - 3d` else `'delivered'`; `Kansellert` -> `'cancelled'`; open -> `'amendable'` or `'placed'`) |
| `is_main_shop` | `purchase_event.kind`, `kind_source` | `'main_order'` if `is_main_shop = 1` else `'top_up'`; `kind_source = 'inferred'` |
| `raw` *(JSON)* | **Extracted then dropped** | Extract negative `Fjernet` lines into `purchase_line_removal(origin='legacy_unknown')` (only rows matching migrated `order_amendments.agent_removed_json` receive `'agent_amendment'`; stockout credits receive `'stockout_credit'`, preventing learning from misreading past agent/stockout removals as human refusals) and `cutoff_at` for open unshipped orders; **discard `raw` JSON completely** (eliminates address/name PII). |
| `fetched_at` | `fetched_at`, `known_at`, `pantry_absorbed_at`, `settled_at` | `known_at = fetched_at`. Set `pantry_absorbed_at = fetched_at` and `settled_at = fetched_at` ONLY for `status IN ('delivered', 'settled', 'cancelled')`; leave both `NULL` for open/amendable orders so v2 keeps refetching them until settled. |

##### 7. `order_items` -> `purchase_line`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `order_number` | `purchase_line.purchase_id` | FK lookup in migrated `purchase_event` |
| `product_id` | `purchase_line.sku_id` | `sku_map[product_id]` (create minimal stub `sku` if missing from `products`, logged in report) |
| `name` | `purchase_line.name_at_purchase` | Verbatim |
| `quantity` *(REAL)* | `purchase_line.quantity_milli` | `to_milli(quantity)`; rows with `<= 0` routed to `purchase_line_removal` and skipped from `purchase_line` |
| `gross_amount` *(REAL NOK)* | `purchase_line.gross_minor` | `max(0, to_minor(gross_amount, cur))`; `currency = purchase_event.currency` |
| `category`, `is_organic` | Dropped | Normalized onto `sku` |
| `had_discount` | `purchase_line.had_discount` | Verbatim (`0 \| 1`) |

##### 8. `order_recipes` -> `purchase_recipe`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `order_number` | `purchase_recipe.purchase_id` | FK lookup in migrated `purchase_event`; `household_id = H` |
| `recipe_id` *(INTEGER)* | `purchase_recipe.recipe_id` *(TEXT)* | **Fixes type mismatch:** `f"oda:{int(recipe_id)}"`. If `(H, recipe_id)` does not exist in `recipes`, insert a minimal placeholder `recipes` row (`source='oda'`, `store_ref=str(recipe_id)`, `title=COALESCE(title, 'Oda recipe')`, `ingredients_json='[]'`) so the composite FK holds. |
| `title`, `provider` | `title_at_purchase`, `provider_name` | Verbatim |

##### 9. `price_history` -> `offer_observation`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `product_id` | `offer_observation.sku_id` | `sku_map[product_id]` (create stub `sku` if missing) |
| `observed_on` | `offer_observation.observed_on`, `observed_at`, `known_at` | `observed_at = observed_on || 'T00:00:00Z'`; `known_at = observed_at` (flagged `legacy_reconstructed` for replay); `location_ref = ''` |
| `price` *(REAL NOK)* | `offer_observation.amount_minor` | `to_minor(price, household.currency)` (nullable on availability-only rows); `currency = household.currency` |
| `is_discounted` | `offer_observation.is_discounted` | Verbatim |
| `source` | `offer_observation.source` | Map known values `'order' | 'receipt' | 'catalogue' | 'enricher'`; map unknown legacy source strings to `'other'` with a warning in `report.json` (never abort import). |

##### 10. `product_policy` -> `product_policy`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `policy_id` | `product_policy.policy_id` | Reject `NULL` PK |
| `household_id` | `product_policy.household_id` | Remap -> `H` |
| `policy` | `product_policy.policy` | Verbatim (`human_managed \| slow_staple \| weekly_cap \| keep_on_hand`) |
| `product_id`, `prefer_product_id` | `sku_id`, `prefer_sku_id` | Map via `sku_map` (create stub `sku` if missing) |
| `concept_pattern`, `group_key`, `reason` | Verbatim | Preserve XOR constraint `(sku_id IS NULL) <> (concept_pattern IS NULL)` |
| `bulk_threshold`, `max_units_per_week`, `min_units_per_week`, `member_min_units`, `keep_units` *(REAL)* | `*_milli` *(INTEGER)* | `to_milli(v)` if non-NULL else `NULL` |
| `weeks_per_unit` | `weeks_per_unit` | Verbatim (`> 0`) |
| `source` | `source` | Map to `'stated' \| 'learned' \| 'v1_import'` |
| `active`, `created_at` | `effective_from`, `effective_until`, `created_at` | `effective_from = created_at`; `effective_until = NULL` if `active = 1` else `T0`. **Deduplication:** if multiple v1 rows have `active = 1` for the same `(H, policy, sku_id)` or `(H, policy, concept_pattern)`, keep the newest `created_at` active and set `effective_until = newest.created_at` on older duplicates (logged in `report.json`). |

##### 11. `substitutions` -> `substitutions`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `from_product_id`, `to_product_id` | `from_sku_id`, `to_sku_id` | Map via `sku_map`; `household_id = H`; skip self-loops (`from == to`) with report warning |
| `reason` | `reason`, `source` | `reason` verbatim; `source = 'stated'` if `reason == 'user'` else `'catalogue'` |
| `confidence`, `created_at` | `confidence`, `effective_from`, `created_at` | `effective_until = NULL` |

##### 12. `pantry` -> `pantry`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `concept` | `pantry.concept_key` | Reject `NULL` PK; `household_id = H`, `item_id = NULL` |
| `estimated_units`, `confirmed_units` | `estimated_units_milli`, `confirmed_units_milli` | `max(0, to_milli(v))` (NULL preserved for `confirmed_units`) |
| `last_confirmed`, `confidence`, `updated_at` | `last_confirmed_at`, `confidence`, `updated_at` | Verbatim; `residual_dimension = NULL`, `residual_amount_milli = NULL` |

##### 13. `pantry_usage` -> `pantry_usage`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `concept` | `pantry_usage.concept_key` | Reject `NULL` PK; `household_id = H` |
| `per_dinner` | `pantry_usage.dinner_factor` | Clamp `[0.25, 4.0]` if non-NULL else `NULL` |
| `per_week` | `pantry_usage.per_week_milli` | `to_milli(per_week)` |
| `observations`, `updated_at` | `observations`, `updated_at` | Verbatim |

##### 14. `presence_slots` -> `presence_slots`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `slot_date` | `presence_slots.slot_date` | Reject `NULL` PK; `household_id = H`. Migrate ALL `source = 'stated'` rows (durable memory) plus `source = 'calendar'` rows with `slot_date >= D0`. |
| `dinner_needed`, `adults_home`, `kids_home`, `max_prep_minutes`, `confidence`, `source`, `computed_at` | Same names | `effective_from = computed_at`, `effective_until = NULL` |
| `occasion` | `occasion` | Validate against 7-value CHECK set; map any unknown legacy string to `'normal'` with report note |
| `evidence` *(JSON)* | `evidence_json` | `evidence or '[]'` |

##### 15. `recipes` -> `recipes`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `recipe_id` | `recipes.recipe_id`, `store_ref` | Reject `NULL` PK; `household_id = H`; `canon_recipe(recipe_id, source)`. For `source = 'oda'`, `store_ref` = numeric suffix after `'oda:'`. |
| `source`, `title`, `url`, `prep_minutes`, `base_portions`, `default_portions`, `lead`, `difficulty`, `image_url`, `times_used`, `last_used_on`, `liked`, `created_at` | Same names | `updated_at = created_at` |
| `provider` | `provider_name` | Verbatim |
| `oda_list_id` | `store_list_ref` | `str(oda_list_id)` if non-NULL else `NULL` |
| `ingredients`, `kinds`, `steps`, `tips`, `amounts`, `household_version` | `*_json` | Remap any embedded integer `product_id` fields inside `ingredients_json` to include `"sku_id": sku_map[pid]` alongside `"store_ref": str(pid)` |

##### 16. `dinner_plan` -> `dinner_plan`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `plan_date` | `dinner_plan.plan_date` | Reject `NULL` PK; `household_id = H` |
| `week_of` | `dinner_plan.cycle_anchor_on` | Verbatim |
| `recipe_id` | `dinner_plan.recipe_id` | `canon_recipe(recipe_id, ...)` if non-NULL (insert placeholder `recipes` row if orphaned, logged in report) |
| `status`, `portions`, `chosen_by`, `rating`, `created_at` | Same names | `updated_at = created_at`; map legacy non-standard `chosen_by` to `'household'`/`'planner'` |
| `rationale` | `rationale_json` | Wrap non-NULL text as `{"code": "legacy.v1_text", "params": {"text": rationale}}` |
| `adjustments` *(JSON)* | `adjustments_json` | Verbatim |

##### 17. `recurring_meals` -> `recurring_meals`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `meal_id` | `recurring_meals.meal_id` | Reject `NULL` PK |
| `household_id` | `recurring_meals.household_id` | Remap -> `H` |
| `name`, `updated_at` | `name`, `updated_at` | Verbatim |
| `per_weekday`, `member_ids` *(JSON)* | `per_weekday_json`, `member_ids_json` | Verbatim |
| `source`, `active` | `source`, `effective_from`, `effective_until` | `effective_from = updated_at`; `effective_until = NULL` if `active = 1` else `T0` |

##### 18. `written_recipes` -> `written_recipes`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `fingerprint` | `written_recipes.fingerprint` | Reject `NULL` PK; `household_id = H` |
| `recipe_id` | `written_recipes.recipe_id` | `canon_recipe(recipe_id, ...)` (skip with report warning if recipe missing) |
| `portions`, `model`, `attempts`, `created_at` | Same names | Verbatim |
| `body` *(JSON)*, `last_attempt` | `body_json`, `last_attempt_at` | Verbatim |

##### 19. `facts` -> `facts`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `fact_id` | `facts.fact_id` | Preserved in ascending order so `superseded_by` FK chain stays valid; `household_id = H` |
| `subject`, `predicate`, `value`, `confidence`, `source`, `learned_at`, `superseded_by`, `active` | Same names | Verbatim; all active rows audited for F12 unenforced statements in `report.json` |
| `evidence` *(JSON)* | `evidence_json` | Verbatim |

##### 20. `feedback` -> `feedback`
| v1 Column | v2 Destination | Transform / Rule |
|---|---|---|
| `feedback_id` | `feedback.feedback_id` | Preserved |
| `household_id` | `feedback.household_id` | Remap -> `H` |
| `channel`, `author`, `anchor_kind`, `anchor_id`, `choice`, `words`, `status`, `outcome`, `reading`, `missing`, `gap_class`, `fixed_in`, `note`, `told_at`, `created_at`, `updated_at` | Same names | Verbatim |
| `became` *(JSON)* | `became_json` | Verbatim |
| `run_id` *(FK -> `agent_runs`)* | **Dropped (`action_id = NULL`)** | Breaks FK hazard to dropped `agent_runs` table |

---

#### B. Operational State (Selective Migration, 15 Tables)

##### 21. `api_tokens` -> `api_tokens`
* **Selection filter:** Dropped by default to force clean v2 token rotation. Migrated ONLY when `--migrate-tokens` is passed explicitly: `revoked_at IS NULL AND expires_at > T0 AND scope IN ('mcp_chat', 'mcp_plan', 'mcp_retro')` (legacy `'read'` / `'integration'` web tokens are always dropped and logged).
* **Columns:** `token_id` (reject `NULL`), `household_id` (remap -> `H`), `label`, `scope`, `token_hash`, `created_at`, `expires_at`, `revoked_at`, `last_used_at` verbatim. Redundant `idx_api_tokens_hash` is eliminated.

##### 22. `calendar_events` -> `calendar_events`
* **Selection filter:** Upcoming events only (`ends_at >= D0 || 'T00:00:00Z'`).
* **Columns:** `household_id = H`, `source_key = 'ha:legacy'` (or `--calendar-source-key`), `uid` (reject `NULL`), `summary` (truncated to 200 chars), `summary_sha256 = sha256(summary)`, `starts_at`, `ends_at`, `all_day`, `classification` (validate 7-value set), `classified_by` preserved from v1 (`'human'` when manually edited, `'rule'` for rules, `'model'` otherwise; `NULL` iff `classification IS NULL`), `classified_at`, `affects_dinner`, `guests_adults`/`guests_children` parsed from `attribution` JSON (default `0`), `confidence`, `attribution -> attribution_json`, `last_seen_at = COALESCE(classified_at, T0)`, `tombstoned_at = NULL`. **`raw` JSON blob is dropped.**

##### 23. `cart_baseline` -> `cart_baseline` *(mid-week cutover state)*
* **Selection filter:** All rows (active cycle's last `sync_cart` baseline).
* **Columns:** `household_id = H`, `store_key = 'oda'`, `cycle_id = 'legacy-' || cycle_anchor_on` (derived from newest proposal/cycle), `product_id -> sku_id` (`sku_map`), `group_ref = ''`, `quantity -> quantity_milli` (`to_milli`), `proposal_id` (remapped to migrated `cart_proposals.proposal_id` or `NULL`), `from_recipe_id = NULL`, `from_list_ref = NULL`, `written_at`.

##### 24. `cart_edits` -> `human_cart_edits` *(mid-week cutover state + learning window)*
* **Selection filter:** `week_of >= D0 - 182 days` (26-week learning window plus active cycle).
* **Columns:** **Fixes missing `household_id` in PK** (`(household_id, store_key, cycle_id, sku_id)`). `household_id` (remap -> `H`), `store_key = 'oda'`, `cycle_id = 'legacy-' || week_of`, `week_of -> expected_delivery_on`, `product_id -> sku_id`, `name -> name_snapshot`, `edit`, `agent_quantity -> agent_quantity_milli`, `human_quantity -> human_quantity_milli`, `acknowledged`, `origin`, `seen_at`.

##### 25. `cart_proposals` -> `cart_proposals`
* **Selection filter:** Active cycle (`week_of >= D0 - 14 days`) UNION last 26 written baskets (`dry_run = 0`) UNION any `proposal_id` referenced by migrated `cart_baseline` or `reconciliations`.
* **Columns:** `proposal_id` preserved, `household_id = H`, `store_key = 'oda'`, `week_of -> cycle_anchor_on`, `horizon_days = 7`, `total_amount` *(REAL NOK)* `-> total_minor` (`to_minor`), `delivery_fee_minor = 0`, `currency = household.currency`, `item_count`, `dry_run`, `created_at`.
* **Deduplication of `items` JSON vs `proposal_lines`:** `cart_proposals.items` is dropped. If a migrated proposal has rows in v1 `proposal_lines`, those rows are authoritative (and count mismatches against `items` JSON are logged in `report.json`). If a legacy pre-007 proposal has zero `proposal_lines` rows, lines are unpacked from `items` JSON into `proposal_lines`.

##### 26. `proposal_lines` -> `proposal_lines`
* **Selection filter:** Rows whose `proposal_id` was migrated in #25.
* **Columns:** `proposal_id`, `product_id -> sku_id`, `name -> name_snapshot`, `quantity -> quantity_milli` (`to_milli`, skip `<= 0`), `layer`, `source`, `reason -> reason_code = 'legacy.v1_text'` + `reason_params_json = '{"text": ...}'` (if non-NULL), `unit_price` *(REAL NOK)* `-> unit_price_minor` (`to_minor`), `currency = household.currency`, `locked`, `confidence`, `score`.

##### 27. `dinner_pages` -> `dinner_pages` *(mid-week cutover state)*
* **Selection filter:** `plan_date >= D0 - 7 days` (active and upcoming Oda *Dine middager* pages).
* **Columns:** `household_id = H`, `plan_date`, `recipe_id` (`canon_recipe`), `store_key = 'oda'`, `week_of -> cycle_anchor_on`, `list_id -> list_ref` (`str(list_id)` if non-NULL), `title`, `description`, `products -> products_json` (remapping product ID keys to `sku_id`), `state`, `image_done`, `checked_at`, `written_at`.

##### 28. `order_amendments` -> `order_amendments` *(mid-week cutover state)*
* **Selection filter:** `week_of >= D0 - 14 days` (active amendable orders).
* **Columns:** `household_id = H`, `store_key = 'oda'`, `order_number -> external_ref` (reject `NULL` PK), `week_of -> cycle_anchor_on`, `baseline -> baseline_json`, `extra -> extra_json`, `agent_removed -> agent_removed_json` (remapping JSON dict keys from v1 `product_id` strings to v2 `sku_id` strings and quantities to `milli` integers), `updated_at`.

##### 29. `implicit_signals` -> `implicit_signals`
* **Selection filter:** Recent 12-week window (`created_at >= T0 - 84 days`).
* **Columns:** `signal_id`, `household_id` (remap -> `H`), `kind`, `source`, `anchor_kind`, `anchor_id`, `product_id -> sku_id`, `recipe_id` (`canon_recipe` if non-NULL), `week_of -> cycle_anchor_on`, `detail_json`, `created_at`.

##### 30. `inbox_state` -> `inbox_items`
* **Selection filter:** Active or recent dedupe entries (`notified_at >= T0 - 30 days OR ignored_at IS NOT NULL OR thread_id IS NOT NULL`).
* **Columns:** `household_id` (remap -> `H`), `item_id`, `fingerprint`, `level` & `kind` derived from `item_id` prefix (`error:* -> error`, `budget:* -> warning`, else `info`), `notify_tag = 'skafferi-' + slug(item_id)[:64]` (guaranteed to satisfy `notify_tag` CHECK), `error_code = NULL`, `first_seen_at = COALESCE(first_seen_at, notified_at, ignored_at, T0)`, `notified_at`, `ignored_at`, `opened_at`, `resolved_at = NULL`, `thread_id` (validated against `thread_id` CHECK; invalid legacy values nulled with report note).

##### 31. `learned_lessons` -> `learned_lessons`
* **Selection filter:** All active lessons (`undone_at IS NULL`) plus recently undone lessons (`undone_at >= T0 - 30 days`).
* **Columns:** `household_id` (remap -> `H`), `lesson_id` (reject `NULL`), `kind`, `target_table`, `target_key` (translate `product_id` targets to `sku_id`), `summary_reason_code = 'legacy.v1_text'`, `summary_params_json = '{"text": summary_nb}'`, `summary_text = summary_nb`, `evidence_json`, `prior_state_json` (annotated with `"v1_imported": true`), `created_at`, `shown_in_summary_at`, `undone_at`.

##### 32. `messages` -> `messages`
* **Selection filter:** Recent 30-day window (`created_at >= T0 - 30 days`, overridable via `--message-days`).
* **Columns:** `message_id`, `household_id` (remap -> `H`), `role`, `content`, `channel`, `author`, **`run_id` dropped (`action_id = NULL`)**, `created_at`.

##### 33. `questions` -> `questions`
* **Selection filter:** All `status = 'open'` unexpired questions (`expires_at IS NULL OR expires_at > T0`) plus answered questions from the last 30 days (`answered_at >= T0 - 30 days`).
* **Columns:** `question_id`, `household_id` (remap -> `H`), `subject`, `question_reason_code = 'legacy.v1_text'`, `question_params_json = '{"text": question}'`, `question_text = question`, `options -> options_json`, `form -> form_json`, `expected_value` *(REAL NOK)* `-> expected_value_minor` (`to_minor`), `currency = household.currency`, `status`, `answer`, `answered_by`, `answered_at`, `asked_via`, `asked_at`, `expires_at`, `created_at`.

##### 34. `reconciliations` -> `reconciliations`
* **Selection filter:** All rows matching migrated orders.
* **Columns:** `household_id = H`, `week_of -> cycle_id ('legacy-' || week_of), cycle_anchor_on` (reject `NULL`), `proposal_id` (remapped or `NULL`), `write_id = NULL`, `order_number -> purchase_id` (FK lookup or `NULL`), `recall -> exact_sku_recall`, `equivalent_fulfillment = NULL`, `precision_ -> precision_lines`, `unwanted_spend_minor` (extracted from `diff` JSON via `to_minor` if present, else `NULL`), `household_added_minor` (v1 `egne` via `to_minor`, default `0`), `unresolved_ingredients = 0`, `currency = household.currency`, `diff -> diff_json`, `created_at`.

##### 35. `retro_scorecards` -> `retro_scorecards`
* **Selection filter:** All rows.
* **Columns:** `household_id` (remap -> `H`), `week_of -> cycle_id ('legacy-' || week_of), cycle_anchor_on`, `precision_lines`, `precision_kr -> precision_spend`, `fp_lines`, `fp_kr` *(REAL NOK)* `-> fp_spend_minor` (`to_minor`), `currency = household.currency`, `recall -> exact_sku_recall`, `equivalent_fulfillment = NULL`, `unresolved_ingredients = 0`, `questions_week -> questions_period`, `gap_share`, `computed_at`.

---

#### C. v1 UI / Runtime Artifacts (Dropped, 13 Tables)

| # | v1 Table | Columns (including REAL money dropped) | Reason Dropped |
|---|---|---|---|
| 36 | `agent_actions` | `action_id`, `run_id`, `seq`, `tool`, `arguments`, `result`, `mutating`, `ok`, `duration_ms`, `created_at`, `turn`, `trace` | v1 tool trace telemetry; v2 writes fresh `action_log` |
| 37 | `agent_runs` | `run_id`, `household_id`, `trigger`, `mission`, `status`, `model`, `turns`, `input_tokens`, `output_tokens`, `cache_read`, `cache_write`, `cost_usd` *(REAL USD)*, `summary`, `error`, `started_at`, `ended_at`, `prompt` | v1 run log; lifetime Decimal-rounded `SUM(cost_usd)` logged in `report.json`; `feedback.run_id` & `messages.run_id` detached |
| 38 | `agent_turns` | `run_id`, `turn`, `text`, `stop_reason`, `input_tokens`, `output_tokens`, `cache_read`, `cache_write`, `created_at` | Retired pre-T3 in-body LLM loop turn log |
| 39 | `burn_rates` | `scope`, `key`, `units_per_week`, `median_gap_days`, `cv`, `observations`, `order_rate`, `typical_quantity`, `last_purchased`, `seasonality`, `computed_at` | Derived EWMA cache; v2 `consumption` computes live from `purchase_event` + `purchase_line` |
| 40 | `cart_snapshot` | `product_id`, `name`, `quantity`, `gross_price` *(REAL NOK)*, `from_recipe`, `fetched_at`, `from_list_id` | Ephemeral 10-min live cart poll cache; refetched on startup |
| 41 | `cart_suggestions` | `suggestion_id`, `household_id`, `week_of`, `kind`, `total` *(REAL NOK)*, `target` *(REAL NOK)*, `lines`, `status`, `created_at`, `resolved_at` | Ephemeral budget-watch UI card state; recomputed on next poll |
| 42 | `context_digests` | `digest_id`, `household_id`, `kind`, `content`, `fingerprint`, `est_tokens`, `built_at` | Retired pre-T3 prompt digest cache |
| 43 | `delivery_slots` | `slot_id`, `starts_at`, `ends_at`, `deadline_at`, `price` *(REAL NOK)*, `currency`, `is_full`, `is_available`, `is_cheapest`, `route_group`, `fetched_at`, `is_selected` | Ephemeral slot picker cache; refetched on startup |
| 44 | `discoveries` | `household_id`, `product_id`, `name`, `reason`, `subject`, `status`, `proposed_on`, `decided_on` | Retired discovery scout table (`F7`; no writer in v1) |
| 45 | `mcp_idempotency` | `scope`, `tool`, `idempotency_key`, `result_json`, `created_at` | Short-lived MCP retry cache; v2 creates fresh empty `mcp_idempotency` |
| 46 | `oda_checks` | `capability`, `ok`, `detail`, `checked_at` | v1 Oda dinner-page capability telemetry; `skafferi-oda` re-runs capability probe |
| 47 | `refresh_log` | `task`, `ok`, `detail`, `error`, `ran_at`, `duration_ms` | v1 prefetch telemetry; v2 starts fresh in `poll_state` |
| 48 | `schema_version` | `version`, `applied_at`, `name` | v1 migration tracker; v2 uses `schema_migrations` (`001_initial.sql`) |

---

### 4.3 Mandatory Data Repairs & Normalization Rules

1. **Exact `REAL` money conversion (all 16 NOK + 2 USD columns):** Every `REAL` monetary value is converted via `Decimal(str(val))` (never binary-float multiplication) and quantized with `ROUND_HALF_UP`. Non-finite (`NaN`, `±Inf`) or negative values where non-negative is required abort the import with the exact `(table, pk, column)` in `report.json`.
   * *16 NOK columns:* `agent_limits.max_cart_amount` (TOML), `cart_proposals.total_amount`, `household.budget_target`, `household.main_shop_threshold`, `household.budget_headroom`, `order_items.gross_amount`, `orders.gross_amount`, `price_history.price`, `proposal_lines.unit_price`, `questions.expected_value`, `retro_scorecards.fp_kr` (all converted via `Decimal`), plus `cart_snapshot.gross_price`, `cart_suggestions.total`, `cart_suggestions.target`, `delivery_slots.price`, `household.discovery_max_spend` (dropped with table/column).
   * *2 USD columns:* `agent_limits.max_usd_per_week` and `agent_runs.cost_usd` (dropped; Decimal-rounded summary logged in `report.json`).
2. **21 nullable single-column `TEXT` PKs:** Before inserting into v2 `STRICT` `NOT NULL` PKs, the importer scans all 18 non-dropped tables whose v1 PK lacked `NOT NULL` (`agent_limits`, `api_tokens`, `calendar_events`, `dinner_plan`, `household`, `household_members`, `household_rules`, `learned_lessons`, `order_amendments`, `orders`, `pantry`, `pantry_usage`, `presence_slots`, `product_policy`, `recipes`, `reconciliations`, `recurring_meals`, `written_recipes`; the other 3, namely `context_digests`, `oda_checks`, and `refresh_log`, are dropped). Any `NULL` PK row is reported and fails the import unless `--skip-corrupt-null-pks` is passed.
3. **`order_recipes.recipe_id` INTEGER vs TEXT:** Casts integer IDs to `'oda:' || CAST(recipe_id AS TEXT)` and synthesizes missing stub `recipes` rows so composite FK `(household_id, recipe_id)` passes `PRAGMA foreign_key_check`.
4. **`feedback.run_id` and `messages.run_id` FK detachment:** Both columns are omitted (`action_id = NULL`), eliminating the v1 drop-order FK hazard to `agent_runs`.
5. **`cart_proposals.items` deduplication:** Drops duplicate JSON column; uses `proposal_lines` as single truth and backfills only pre-007 proposals that lack `proposal_lines`.
6. **`cart_edits` PK fix & `household_id` backfill:** Backfills `household_id = H` across all 29 v1 tables that lacked it and includes `household_id` in `human_cart_edits`'s primary key.
7. **`product_policy` duplicate active rows:** Closes older duplicate active rows sharing `(household_id, policy, sku_id)` or `(household_id, policy, concept_pattern)` with `effective_until = newest.created_at` so v2 partial unique indexes hold.
8. **`household_trusted_sku` candidate list (no silent auto-grandfathering):** For every active migrated `household_rules` row with `match_on = 'eu14'` and `severity = 'hard'`, the importer scans settled `purchase_line` rows and writes a reviewable candidate list (`trusted_candidates.json`) into `$SKAFFERI_HOME/import/<UTC stamp>/` instead of silently granting trust. Operators approve exact SKUs explicitly via `skafferi safety trust --from-import`.
9. **F12 legacy `facts` audit & `legacy_reconstructed` replay marker:** Scans all active migrated `facts` rows for keywords indicating recurring schedules, quantities, or exclusions (`hver uke`, `alltid`, `aldri`, `allergi`, `maks`, `minst`) and prints an actionable review checklist in `report.md`. Also sets `household_setting('import_history_mode', 'legacy_reconstructed')` so replay reports clearly distinguish imported pre-cutover history from strict zero-leak v2-native history.
10. **Preserve halted v1 state automatically:** If v1 `agent_limits.enabled = 0`, the importer marks `household_setting('cutover_approved', false)` so even before `limits.suggested.toml` is applied, imported operational state stays safely disabled until local cutover approval.

---

### 4.4 `agent_limits` Export to `limits.suggested.toml`

Because `[limits]` lives solely in `$SKAFFERI_HOME/config.toml` (`01 §3.3`), the importer NEVER writes `config.toml` directly and NEVER creates an `agent_limits` table. Instead, it writes `$SKAFFERI_HOME/import/<UTC stamp>/limits.suggested.toml` with mode `0600`:

```toml
# Generated by `skafferi import-v1` at 2026-12-18T20:00:00Z from v1 agent_limits (household: default -> home).
# Review these values, then apply locally with:
#   skafferi limits apply-suggested "$SKAFFERI_HOME/import/20261218T200000Z/limits.suggested.toml"

[limits]
enabled = true
halted_reason = ""
max_cart_amount = "2500.00"
```

Rules:

1. If v1 `agent_limits.enabled = 0`, the snippet writes `enabled = false` and preserves `halted_reason` verbatim so a halted v1 install NEVER wakes up enabled in v2.
2. If v1 `agent_limits.max_cart_amount IS NULL`, `max_cart_amount` is omitted (commented out), preserving v2's fail-closed ceiling (`01 §3.3`).
3. `skafferi limits apply-suggested PATH` (`01 §3.3`) validates the snippet and updates `[limits]` in `config.toml` atomically via `skafferi.config.write` on a local TTY.

---

### 4.5 Dry-Run Report, Atomic Swap Procedure & Idempotency Contract

#### Dry-Run Mode (`skafferi import-v1 SOURCE_DB --dry-run`)

1. Opens `SOURCE_DB` strictly read-only (`file:<path>?mode=ro`). Never modifies `SOURCE_DB`.
2. Creates `$SKAFFERI_HOME/import/<UTC stamp>/` (`0700`) and executes the full migration into an ephemeral staging DB (`staging.db`, deleted on dry-run exit unless `--keep-staging` is given).
3. Runs `PRAGMA foreign_key_check` and `PRAGMA integrity_check` on the staging DB.
4. Writes `report.json` and `report.md` (`0600`) summarizing: per-table row counts across all 48 v1 tables, all repairs applied (§4.3), F12 `facts` audit items, `household_trusted_sku` grandfathering count, and the `limits.suggested.toml` preview.

#### Atomic Swap (`skafferi import-v1 SOURCE_DB`)

1. **Pre-flight guards:** Acquire a shared maintenance lease (refusing if `run/serve.lock` OR any active `run/turn-*.lock` / stdio handle is held), refuse if the decommission sentinel (`01 §4.3`) is present, and confirm `SOURCE_DB` is a valid SQLite DB with `schema_version` (v1) and `application_id = 0`. Snapshot `SOURCE_DB` via SQLite's online `.backup()` API to `$SKAFFERI_HOME/import/<UTC stamp>/source_snapshot.db` (never hashing a live WAL main file directly!).
2. **Stage in isolation:** Create `$SKAFFERI_HOME/import/<UTC stamp>/staging.db` (`0600`), apply `001_initial.sql`, run the entire import from `source_snapshot.db` inside one `BEGIN IMMEDIATE` transaction, record `household_setting(key='v1_import_digest', ...)` containing the SHA-256 of `source_snapshot.db`, target `household_id`, and importer version, then commit.
3. **Verify before swap:** Run `PRAGMA foreign_key_check` (must return 0 rows), `PRAGMA integrity_check` (must return `'ok'`), `PRAGMA wal_checkpoint(TRUNCATE)`, close connection, and `fsync` `staging.db`.
4. **Backup existing target:** If `$SKAFFERI_HOME/skafferi.db` already exists, drain & checkpoint handles under the maintenance lease and back it up via SQLite's online backup API to `$SKAFFERI_HOME/backups/pre-import-<UTC stamp>.db` (`0600`).
5. **Emit limits snippet & report:** Write `limits.suggested.toml`, `trusted_candidates.json`, `report.json`, and `report.md` (`0600`) inside `$SKAFFERI_HOME/import/<UTC stamp>/`.
6. **Atomic replacement:** Only after verifying zero open handles under the maintenance lease, remove leftover `$SKAFFERI_HOME/skafferi.db-wal` and `skafferi.db-shm` sidecars, call `os.replace(staging.db, $SKAFFERI_HOME/skafferi.db)`, `chmod 0600`, and `fsync` `$SKAFFERI_HOME`. Any failure before `os.replace` leaves `$SKAFFERI_HOME/skafferi.db` untouched.

#### Idempotency

1. **Refuse silent overwrite:** If `$SKAFFERI_HOME/skafferi.db` already contains a `household_setting` row with `key = 'v1_import_digest'`, `skafferi import-v1` refuses by default (exit code 78) and reports the prior import timestamp and source digest.
2. **Explicit deterministic rebuild (`--replace`):** Passing `--replace` backs up the existing `skafferi.db` to `backups/` and performs a fresh full staging rebuild + atomic swap from `SOURCE_DB`. The importer NEVER merges into an existing v2 DB, eliminating duplicate-row bugs.
3. **Deterministic surrogate assignment:** All source tables are read in deterministic primary-key order (`ORDER BY product_id`, `ORDER BY order_number`, etc.), so re-running against the same `SOURCE_DB` snapshot yields identical `sku_id`, `purchase_id`, and row contents.

---

## 5. Resolved Design Decisions

1. **Ambiguous v1 `"nøtt"` / `"nøtter"` hard rules on import (§4.2 #4) — Locked:** Fail safe by emitting both `tree_nuts` and `peanuts` hard rules and queuing a confirmation question asking if one can be relaxed via local CLI.
2. **`recipes` table scoping (§3.2) — Locked:** Household-scoped `PRIMARY KEY (household_id, recipe_id)` retained for v2.0.
3. **Cold-import allergen grandfathering (§1.8, §4.3 #8) — Locked:** Strict CLI bulk approval on cold import via `trusted_candidates.json` and `skafferi safety trust --from-import` (no silent cold-import auto-grandfathering). Post-cutover household-wide auto-grandfathering (`>= 2` settled online cart-store purchases strictly after `rule.effective_from` with clean lexicon scan) remains optional post-cutover only.
4. **Migration of v1 `api_tokens` (§4.2 #21) — Locked:** Drop by default (clean v2 token rotation); `--migrate-tokens` is opt-in only.
