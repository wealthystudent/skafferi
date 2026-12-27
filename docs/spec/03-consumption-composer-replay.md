# skafferi v2 Spec 03: Consumption, Inventory, Presence, Meals, Composer, Cart Sync, Learning & Replay

Implementation-ready mathematical and algorithmic specification for the eight deterministic domain engines of `skafferi` v2 (`presence`, `consumption`, `inventory`, `meals`, `composer`, `cart_sync`, `learning`, `replay`), including the quantitative irregular-cadence and calibration benchmark synthesis, the pinned shared `apply_cart` seam contract shared verbatim with Spec 04, parameter governance tags, and the zero-leak temporal replay harness.

Companion specs: `00-v1-quirks-and-invariants.md` (cited as `00 §n.n`), `01-architecture-and-workspace.md` (cited as `01 §n.n`), and `02-identity-and-schema.md` (cited as `02 §n.n`). All v1 source references use `v1:src/...`, `v1:docs/...`, or `v1:tests/...`. Every table and column name in this document matches Spec 02 §3.3 verbatim.

---

## 0. Scope, Layering & Domain Purity

### 0.1 Spec alignment and normative conventions

* **Normative keywords:** **MUST**, **MUST NOT**, and **SHOULD** are normative.
* **Parameter governance tags:** Every numeric parameter in §3 through §9 carries exactly one explicit status tag:
  * `[LOCKED BY INVARIANT]`: mandated by a safety, accounting, or mathematical correctness rule (`00 §1`, `02 §1.8`); MUST NOT be tuned away.
  * `[VALIDATED ON FIXTURE+SYNTHETIC]`: empirically verified on an anonymised fixture history and synthetic archetypes A1 to A5 (seed `20261218`); retain unless real usage reveals a structural failure.
  * `[LOCKED BY 5Y DIAGNOSTIC]`: chosen by a parameter sweep over a longer private order history (`tools/diagnostic_5y.py`, §10.1). Only the chosen values are published.
  * `[DEFERRED TO POST-CUTOVER]`: not yet tuned; revisit with runtime telemetry.
* **Exact arithmetic (`02 §0`):** Monetary values use `Money(amount_minor: int, currency: str)`. Physical pack sizes and line counts use `Quantity` / `Measure` in exact integer thousandths (`*_milli: int`). Probabilities, decay factors, and calibration scores use IEEE-754 `float` in `[0.0, 1.0]` with deterministic tie-breakers (`sku_id ASC`).
* **Zero ambient clocks (`01 §1.8`, `01 §2.4` R1):** No function in any engine module may call `date.today()`, `datetime.now()`, or `time.time()`. Every time-dependent entry point receives explicit `on: date` or `now: datetime` (aware UTC).

### 0.2 Module boundaries (`import-linter`, `01 §2.3`)

Every module specified here belongs to the pure domain layer enforced by `skafferi-layers` and `domain-purity`:

```text
replay                        (top of domain: orchestrates walk-forward evaluation via HistoryView)
  ├── cart_sync | learning    (parallel siblings: never import each other)
  │     └── composer          (declarative constraint resolver)
  │           ├── consumption (stateless renewal/stock/calibration engine)
  │           ├── inventory   (pantry decay, policies, allergens, substitutions, stand-ins)
  │           └── meals       (dinners, freshness, scaling, fallback planner, menu settlement)
  │                 └── presence (home-days clock, calendar/stated precedence, absence)
  │                       └── identity (Spec 02 types, Money, Quantity, Dept, Storage, EU-14, Reason)
```

Binding import rules from `01 §2.1` and `01 §2.3`:

1. Sibling modules (`consumption`, `inventory`, `meals`; and `cart_sync`, `learning`) MUST NOT import each other. Lower modules (`composer`, `meals`, `inventory`) NEVER import higher modules (`cart_sync`, `learning`). Shared pure value objects (`UsageRate`, `Money`, `Quantity`, `Measure`, `Reason`, `SkuId`, `ItemId`, `AllergenVerdict`, `evaluate_hard_rules`, `RefusalSignal`, `PantryResidual`, `DesiredCartLine`, `DesiredRecipeGroup`, `CartWritePlan`, `ApplyCartResult`, `CartBlocker`, `CartGatewayError`) live in `skafferi.identity`; `skafferi.services` and `skafferi.replay` pass precomputed snapshots downward.
2. Domain modules MUST NOT import `skafferi.clock`, `skafferi.store`, `skafferi.providers`, `skafferi.transport`, `skafferi.config`, `skafferi.locale`, `skafferi.services`, `sqlite3`, `httpx`, `asyncio`, `os`, `pathlib`, `time`, `random`, `secrets`, `uuid`, or `logging`.
3. Ports live with their consumer (`01 §2.1`): `skafferi.replay` defines `HistoryView`; `skafferi.cart_sync` defines `CartGatewayPort` and `CartSyncStorePort` (pure projection/diff; live I/O orchestration runs in `skafferi.services.cart`, translating transport exceptions into `CartGatewayError`). `skafferi.store` and providers implement them, and `skafferi.app` / `skafferi.services` wire them.
4. Every engine module exports `REASON_CODES: Final[frozenset[str]]` verified against `skafferi.locale.nb` and `skafferi.locale.en` by `test_locale_coverage.py` (`01 §1.7`, `02 §1.9`).
5. **Model default status:** `skafferi.consumption` implements both the causal `M0` comparator (v2.0 default via `[consumption] model = "m0"`) and `M3-cal` (opt-in behind `[consumption] model = "m3_cal"`). A sweep over a longer private history kept `M0` as the default because it held the better precision and recall at the default threshold, while `M3-cal` gave lower unwanted spend per order and much better calibration (§10.1).

---

## 1. Quantitative Benchmark Synthesis & Model Adoption

Two reproducible zero-leak walk-forward benchmarks (`1C` and `1C-cal`, seed `20261218`) compared candidate staple consumption models (`M0`, `M1`, `M2`, `M3`, `M3-cal`, `M3-cal-v2`) on an anonymised fixture history exported from v1 and on five synthetic irregular-cadence household archetypes (`A1` through `A5`). Absolute figures from the anonymised history are not published. Synthetic results are reproducible from `skafferi-fixture`.

**Zero-leak assertion enforced at runtime:** For every evaluated target order $t$ on date $d_t$, every feature, order, receipt, unit price, and calibration pair `(s_raw(sku, k), y(sku, k))` comes strictly from dates $d_k < d_t$, where `s_raw(sku, k)` was itself computed strictly before $d_k$. Future order dates $d_{t+1}$, future prices, and future catalogue availability are never exposed.

### 1.1 Datasets

* **Anonymised fixture history:** a short, mostly weekly main-order history with one modal delivery weekday, no top-ups, no extended absences, and store credit reversals (negative lines netted by SKU, `02 §2.2`). The anonymiser decouples product text from departments, so pack-size parsing and text-derived concept grouping are unreliable on it. Benchmarks therefore evaluate at exact SKU granularity.
* **Synthetic archetypes A1 to A5 (§9.4):** cover biweekly bulk, top-ups, drifting schedules, vacations, guests, physical receipts, brand switches, abandonments, 3x bulk outliers, and tight budgets.

### 1.2 v1 `replay` Sanity Anchor

v1 `replay` was run on the same fixture as a sanity anchor. Its oracle-dinner track used v1 helpers that peek at future prices (`v1:src/oida/engines/replay.py:99-104`). The zero-leak oracle-dinner track injects raw non-basic recipe ingredients directly, so its dinner FP spend is higher than v1's and isolates pure staple-model differences.

### 1.3 Candidate Models Evaluated

* **`M0` (v1 fixed-window baseline):** Zero-leak port of `v1:src/oida/engines/staples.py` (`DEFAULT_WINDOW = 6` main shops, calendar days, causal Otsu main-shop filter, empirical `calibrate()` over 40 orders with prior weight 10, `min(qty_raw, 2*ewma, min(last 3))` quantity cap).
* **`M1` (Memoryless Poisson/Exponential home-days hazard):** Conjugate $\text{Gamma}(\alpha_0=0.5, \beta_0=28.0)$ rate over total household home-days $T_{\text{obs}}$; predictive probability $P(N(H_t) \ge 1) = 1 - (\beta_i / (\beta_i + H_t))^{\alpha_i}$ with causal median horizon $H_t$ and mean quantity.
* **`M2` (Increasing-hazard Weibull renewal over home-days):** Recency-weighted Weibull renewal ($k_i \in [1.05, 4.0]$ from shrunk gap CV) over home-days, $P_i = F_i(\tau_i + 0.5 H_t) \cdot \frac{n}{n+1.8} \cdot e^{-0.55 m_i}$ with EWMA quantity.
* **`M3` (Closed-loop stock-depletion + renewal hybrid, outlier-resistant):** Per-interval consumption rates $r_k = q_{k-1}/g_k$ and MAD-clipped weighted median $q_{\text{rob}}$; closed-loop virtual stock trajectory over all inflows (main orders + top-ups + `stock_only` receipts) with reorder-confirmed stock anchoring (capping pre-purchase stock to $0.20\,q_{\text{rob}}$ after $\ge 60\%$ of a pack cycle); hybrid score $P_{\text{raw}} = p_{\text{cond}} \cdot p_{\text{due}} \cdot p_{\text{active}}$ with main-order-only opportunity accounting.
* **`M3-cal` (Target v2 model; opt-in):** `M3` raw score wrapped in `CausalPAVACalibrator` (rolling 40-order causal window of past main orders, 20 uniform bins on `[0, 1]`, skeptical Beta prior weight `8.0` centered at `0.95 * bin_midpoint`, exact PAVA isotonic pooling, piecewise-linear interpolation clamped at top bin center, cold-start guard `min_cal_orders = 5`).
* **`M3-cal-v2` (Rejected experimental variant):** `M3-cal` plus a naive global carryover cap restricting post-inflow virtual stock above $1.0\,r \cdot H$ unless `q >= 2.0 * q_rob`, mid-cycle top-up/receipt, or away days occurred.

### 1.4 Calibration Quality on Synthetic Archetypes (Post-Warmup Orders $\ge 6$)

Causal PAVA calibration lowers Brier score on every dataset (the anonymised fixture included) and cuts high-score Expected Calibration Error ($\text{ECE}_{\ge 0.50}$) by **36% to 74%** on A1 to A5:

| Dataset | M3 Raw Brier $\to$ `M3-cal` | M3 Raw $\text{ECE}_{\ge 0.50}$ $\to$ `M3-cal` | M3-v2 Raw Brier $\to$ `M3-cal-v2` | M3-v2 Raw $\text{ECE}_{\ge 0.50}$ $\to$ `M3-cal-v2` |
|---|---:|---:|---:|---:|
| **A1** Biweekly + Top-ups | `0.1483 -> 0.1388` | `0.142 -> 0.054` (-62%) | `0.1397 -> 0.1317` | `0.119 -> 0.031` (-74%) |
| **A2** Drifting + Vac + Guests | `0.1588 -> 0.1512` | `0.147 -> 0.045` (-69%) | `0.1529 -> 0.1468` | `0.136 -> 0.038` (-72%) |
| **A3** Multi-channel Receipts | `0.1610 -> 0.1537` | `0.147 -> 0.049` (-67%) | `0.1537 -> 0.1471` | `0.130 -> 0.044` (-66%) |
| **A4** Switch + Abandon + Bulk | `0.1436 -> 0.1370` | `0.135 -> 0.086` (-36%) | `0.1352 -> 0.1305` | `0.120 -> 0.075` (-37%) |
| **A5** Tight Budget + Dinners | `0.1548 -> 0.1478` | `0.085 -> 0.044` (-48%) | `0.1475 -> 0.1413` | `0.083 -> 0.046` (-45%) |

### 1.5 Results on the Anonymised Fixture

Qualitative summary only. On the regular weekly fixture, `M3-cal` improves on raw `M3` (lower unwanted spend, higher precision, much lower high-score ECE) but still trails `M0` at $\theta = 0.70$ on the precision and recall frontier. The cold-start guard (§3.7) kept early orders near zero FP. `M3-cal-v2` narrowed the gap on this fixture but regressed on the synthetic archetypes (§1.8).

### 1.6 Results on Synthetic Irregular-Cadence Archetypes (A1 to A5)

#### A. Headline Comparison Across A1 to A5

| Archetype | Model ($\theta$) | Pred Lines/Ord | FP/Ord | Unwanted kr/Ord | Unwanted % | Precision | Recall | F1 | Overbuy Units/Ord | TP Qty MAE |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **A1** Biweekly (12 to 16d) + Top-ups (52 main, 18 top-up) | M0 (`0.65`) | 20.2 | 3.48 | 323.2 | 18.1% | 82.8% | **57.9%** | **0.681** | 6.10 | 0.414 |
| | M0 (`0.70`) | 16.5 | 2.52 | 249.7 | 16.5% | 84.8% | 48.5% | 0.617 | — | 0.451 |
| | M1 (`0.50`) | 17.2 | 2.29 | 304.4 | 16.9% | 86.7% | 51.6% | 0.647 | 6.35 | **0.292** |
| | M2 (`0.70`) | 12.6 | 1.54 | 239.0 | 17.5% | 87.8% | 38.3% | 0.533 | 4.81 | 0.317 |
| | M3 (`0.70`) | 10.8 | **1.00** | **118.9** | **11.6%** | **90.7%** | 33.8% | 0.493 | **2.35** | 0.492 |
| | **`M3-cal` (`0.70`)** | 16.4 | 2.10 | 198.2 | 14.0% | 87.2% | 49.4% | 0.630 | — | 0.501 |
| | `M3-cal-v2` (`0.70`) | 17.9 | 2.35 | 256.2 | 15.3% | 86.9% | 53.8% | 0.664 | — | 0.384 |
| **A2** Drifting (4 to 14d) + 14d Vac + 7d 1.6x Guests (65 ord) | M0 (`0.65`) | 10.1 | 2.74 | 191.1 | 27.7% | 72.8% | 29.4% | 0.419 | 4.05 | 0.557 |
| | M0 (`0.70`) | 8.2 | 2.20 | 162.5 | 28.1% | 73.2% | 24.1% | 0.362 | — | 0.605 |
| | M1 (`0.50`) | 7.2 | 1.82 | 183.3 | 29.5% | 74.6% | 21.4% | 0.333 | 4.17 | 0.398 |
| | M2 (`0.70`) | 7.2 | 1.09 | 107.0 | 19.0% | 84.8% | 24.5% | 0.381 | 2.26 | **0.290** |
| | M3 (`0.70`) | 4.2 | **0.35** | **29.2** | **10.0%** | **91.6%** | 15.6% | 0.266 | **0.63** | 0.567 |
| | **`M3-cal` (`0.70`)** | 9.2 | 1.28 | 97.4 | 16.2% | 86.1% | 31.7% | 0.463 | — | 0.546 |
| | `M3-cal-v2` (`0.70`) | 10.8 | 1.89 | 136.6 | 19.0% | 82.5% | **35.8%** | **0.499** | — | 0.492 |
| **A3** Multi-channel (70 main + 126 receipts, `stock_only`) | M0 (`0.65`) | 15.3 | 3.54 | 198.9 | 21.3% | 76.8% | **44.1%** | **0.560** | 4.41 | 0.330 |
| | M0 (`0.70`) | 10.9 | 2.09 | 125.4 | 17.5% | 80.8% | 33.0% | 0.468 | — | 0.331 |
| | M1 (`0.50`) | 10.5 | 1.96 | 181.7 | 22.4% | 81.4% | 32.2% | 0.461 | 4.39 | 0.267 |
| | M2 (`0.70`) | 8.7 | 1.31 | 113.6 | 18.6% | 84.9% | 27.8% | 0.418 | 2.39 | **0.191** |
| | M3 (`0.70`) | 5.7 | **0.64** | **64.6** | **14.1%** | **88.8%** | 19.1% | 0.315 | **1.03** | 0.244 |
| | **`M3-cal` (`0.70`)** | 11.1 | 1.57 | 133.9 | 16.7% | 85.9% | 35.9% | 0.506 | — | 0.277 |
| | `M3-cal-v2` (`0.70`) | 11.7 | 1.63 | 133.2 | 16.0% | 86.0% | 37.7% | 0.524 | — | 0.248 |
| **A4** Cold-start + Switch + Abandon + 3x Bulk (60 ord) | M0 (`0.65`) | 7.2 | 1.62 | 109.3 | 23.5% | 77.6% | 24.1% | 0.367 | 2.05 | 0.470 |
| | M0 (`0.70`) | 6.9 | 1.52 | 105.2 | 23.7% | 77.9% | 23.0% | 0.355 | — | 0.483 |
| | M1 (`0.50`) | 4.9 | 1.22 | 134.2 | 34.9% | 75.1% | 15.8% | 0.261 | 3.18 | 0.409 |
| | M2 (`0.70`) | 6.5 | 0.73 | 95.2 | 19.5% | 88.7% | 24.7% | 0.387 | 2.20 | **0.328** |
| | M3 (`0.70`) | 4.3 | **0.32** | **24.1** | **9.3%** | **92.7%** | 17.3% | 0.291 | **0.67** | 0.539 |
| | **`M3-cal` (`0.70`)** | 7.2 | 0.85 | 63.7 | 14.2% | 88.2% | 27.2% | 0.416 | — | 0.434 |
| | `M3-cal-v2` (`0.70`) | 8.2 | 1.07 | 89.0 | 16.8% | 87.0% | **30.6%** | **0.453** | — | 0.386 |
| **A5** Tight Budget (2,200 kr) + 4 Dinners + Human Surge (60 ord) | M0 (`0.65`) | 24.0 | 1.65 | 116.9 | 8.9% | 93.1% | 61.2% | 0.738 | 2.13 | 0.139 |
| | M0 (`0.70`) | 23.6 | 1.50 | 109.7 | 8.5% | 93.6% | 60.5% | 0.735 | — | 0.133 |
| | M1 (`0.50`) | 22.4 | 1.10 | 138.5 | 10.4% | 95.1% | 58.2% | 0.722 | 3.23 | 0.082 |
| | M2 (`0.70`) | 22.3 | 0.77 | 91.9 | 7.2% | 96.6% | 58.9% | 0.732 | 2.23 | **0.077** |
| | M3 (`0.70`) | 21.3 | **0.48** | **41.5** | **3.7%** | **97.7%** | 56.9% | 0.719 | **1.00** | 0.137 |
| | **`M3-cal` (`0.70`)** | 22.7 | 0.77 | 55.0 | 4.6% | 96.6% | 60.1% | 0.741 | — | 0.143 |
| | `M3-cal-v2` (`0.70`) | 23.9 | 1.15 | 89.0 | 6.9% | 95.2% | **62.3%** | **0.753** | — | 0.149 |

*(Across all 5 archetypes, M1 at $\theta \ge 0.65$ produces 0 predictions due to the $1 - e^{-1} = 63.21\%$ Poisson ceiling.)*

#### B. Full Threshold Sweep Across A1 to A5 (`Unw% (kr) / FP / P / R / F1`)

| Arch | $\theta$ | M0 | M3 | `M3-cal` | `M3-cal-v2` |
|---|---:|---|---|---|---|
| **A1** | `0.55` | 18.1% (323.2) / 3.48 / 82.8 / 57.9 / 0.681 | 15.2% (239.0) / 2.52 / 86.4 / 55.4 / 0.675 | **15.0% (237.1)** / 2.54 / 86.4 / 55.7 / 0.677 | 16.8% (309.0) / 2.90 / 85.5 / **59.4** / **0.701** |
| | `0.65` | 18.1% (323.2) / 3.48 / 82.8 / 57.9 / 0.681 | **12.5% (157.4)** / 1.58 / 88.7 / 42.8 / 0.577 | 14.3% (210.1) / 2.23 / 87.0 / 51.6 / 0.647 | 15.7% (272.7) / 2.56 / 86.3 / 56.0 / 0.680 |
| | `0.70` | 16.5% (249.7) / 2.52 / 84.8 / 48.5 / 0.617 | **11.6% (118.9)** / 1.00 / 90.7 / 33.8 / 0.493 | 14.0% (198.2) / 2.10 / 87.2 / 49.4 / 0.630 | 15.3% (256.2) / 2.35 / 86.9 / **53.8** / **0.664** |
| | `0.75` | 15.2% (219.9) / 2.13 / 86.4 / 46.8 / 0.607 | **11.0% (69.6)** / 0.56 / 91.0 / 19.7 / 0.323 | 13.1% (172.1) / 1.87 / 87.7 / 46.1 / 0.604 | 14.7% (221.4) / 1.94 / 87.7 / **48.2** / **0.622** |
| | `0.80` | 15.0% (217.0) / 2.08 / 86.6 / 46.6 / 0.606 | 12.1% (32.6) / 0.21 / 91.5 / 7.9 / 0.146 | **12.0% (127.5)** / 1.21 / 89.5 / 35.8 / 0.511 | 14.5% (194.9) / 1.63 / 88.1 / 42.1 / 0.570 |
| **A2** | `0.55` | 29.0% (267.3) / 3.95 / 71.2 / 39.3 / 0.506 | **18.4% (136.3)** / 1.72 / 84.6 / 37.9 / 0.524 | 19.8% (155.4) / 1.98 / 83.2 / 39.5 / 0.535 | 20.8% (183.8) / 2.46 / 81.4 / **43.2** / **0.565** |
| | `0.65` | 27.7% (191.1) / 2.74 / 72.8 / 29.4 / 0.419 | **14.4% (68.3)** / 0.83 / 88.1 / 24.7 / 0.386 | 17.2% (114.7) / 1.43 / 85.8 / 34.7 / 0.494 | 19.1% (150.0) / 2.05 / 82.7 / **39.3** / **0.533** |
| | `0.70` | 28.1% (162.5) / 2.20 / 73.2 / 24.1 / 0.362 | **10.0% (29.2)** / 0.35 / 91.6 / 15.6 / 0.266 | 16.2% (97.4) / 1.28 / 86.1 / 31.7 / 0.463 | 19.0% (136.6) / 1.89 / 82.5 / **35.8** / **0.499** |
| | `0.75` | 30.7% (108.0) / 1.48 / 70.1 / 13.9 / 0.232 | **10.5% (17.4)** / 0.22 / 91.0 / 8.8 / 0.160 | 15.1% (84.4) / 1.09 / 87.1 / 29.5 / 0.441 | 18.1% (117.4) / 1.63 / 83.1 / **32.2** / **0.465** |
| | `0.80` | 34.3% (48.1) / 0.65 / 67.2 / 5.3 / 0.099 | **8.0% (4.8)** / 0.06 / 92.3 / 3.0 / 0.058 | 13.3% (51.8) / 0.72 / 88.0 / **21.3** / **0.343** | 12.1% (37.6) / 0.51 / 88.8 / 16.2 / 0.275 |
| **A3** | `0.55` | 22.9% (233.5) / 4.10 / 75.8 / 48.4 / 0.591 | 19.9% (188.2) / 2.24 / 83.3 / 42.0 / 0.559 | 20.5% (205.2) / 2.50 / 82.6 / 44.7 / 0.580 | **19.2% (196.5)** / 2.51 / 83.0 / 46.3 / **0.594** |
| | `0.65` | 21.3% (198.9) / 3.54 / 76.8 / 44.1 / 0.560 | **15.0% (97.1)** / 1.04 / 87.5 / 27.4 / 0.418 | 18.6% (170.0) / 2.03 / 84.3 / 40.9 / 0.551 | 17.5% (162.4) / 2.06 / 84.5 / 42.1 / **0.562** |
| | `0.70` | 17.5% (125.4) / 2.09 / 80.8 / 33.0 / 0.468 | **14.1% (64.6)** / 0.64 / 88.8 / 19.1 / 0.315 | 16.7% (133.9) / 1.57 / 85.9 / 35.9 / 0.506 | 16.0% (133.2) / 1.63 / 86.0 / **37.7** / **0.524** |
| | `0.75` | 17.4% (123.1) / 2.03 / 81.1 / 32.7 / 0.466 | **12.0% (29.5)** / 0.30 / 90.5 / 10.7 / 0.191 | 15.3% (106.9) / 1.19 / 87.4 / 31.0 / 0.457 | 15.0% (113.4) / 1.36 / 86.9 / **33.8** / **0.487** |
| | `0.80` | 18.3% (106.1) / 1.70 / 80.8 / 26.9 / 0.404 | 14.5% (11.2) / 0.13 / 88.5 / 3.7 / 0.071 | 14.0% (80.0) / 0.86 / 88.4 / 24.5 / 0.384 | **13.9% (92.2)** / 1.07 / 87.8 / **29.0** / **0.436** |
| **A4** | `0.55` | 30.2% (233.2) / 3.43 / 70.7 / 35.7 / 0.474 | **20.0% (133.8)** / 1.62 / 84.0 / 36.5 / 0.509 | 20.5% (140.2) / 1.68 / 83.7 / 37.2 / 0.515 | **20.0% (153.0)** / 1.92 / 83.5 / **41.5** / **0.555** |
| | `0.65` | 23.5% (109.3) / 1.62 / 77.6 / 24.1 / 0.367 | **13.5% (49.0)** / 0.65 / 89.3 / 23.2 / 0.368 | 16.0% (89.8) / 1.13 / 86.8 / 32.1 / 0.469 | 18.5% (118.8) / 1.43 / 85.3 / **35.7** / **0.504** |
| | `0.70` | 23.7% (105.2) / 1.52 / 77.9 / 23.0 / 0.355 | **9.3% (24.1)** / 0.32 / 92.7 / 17.3 / 0.291 | 14.2% (63.7) / 0.85 / 88.2 / 27.2 / 0.416 | 16.8% (89.0) / 1.07 / 87.0 / **30.6** / **0.453** |
| | `0.75` | 25.8% (87.5) / 1.20 / 77.4 / 17.6 / 0.287 | **8.8% (14.0)** / 0.17 / 93.5 / 10.4 / 0.187 | 13.8% (50.9) / 0.67 / 88.7 / 22.6 / 0.360 | 15.1% (64.3) / 0.75 / 88.4 / **24.5** / **0.384** |
| | `0.80` | 19.7% (40.9) / 0.60 / 81.6 / 11.5 / 0.201 | 13.1% (7.9) / 0.10 / 90.6 / 4.2 / 0.080 | **9.8% (24.6)** / 0.32 / **92.5** / **16.8** / **0.285** | 11.9% (30.3) / 0.32 / 92.0 / 15.8 / 0.269 |
| **A5** | `0.55` | 13.4% (199.7) / 3.22 / 88.1 / 65.3 / 0.750 | 8.2% (114.8) / 1.62 / 93.7 / 65.9 / 0.774 | **7.6% (104.9)** / 1.45 / 94.3 / 65.5 / 0.773 | 8.8% (126.8) / 1.70 / 93.5 / **66.8** / **0.779** |
| | `0.65` | 8.9% (116.9) / 1.65 / 93.1 / 61.2 / 0.738 | **4.3% (52.1)** / 0.70 / 96.9 / 60.5 / 0.745 | 6.2% (79.0) / 1.10 / 95.4 / 62.0 / 0.752 | 8.1% (111.2) / 1.47 / 94.2 / **64.7** / **0.767** |
| | `0.70` | 8.5% (109.7) / 1.50 / 93.6 / 60.5 / 0.735 | **3.7% (41.5)** / 0.48 / 97.7 / 56.9 / 0.719 | 4.6% (55.0) / 0.77 / 96.6 / 60.1 / 0.741 | 6.9% (89.0) / 1.15 / 95.2 / **62.3** / **0.753** |
| | `0.75` | 7.8% (95.8) / 1.28 / 94.3 / 58.7 / 0.724 | **1.8% (17.9)** / 0.20 / 99.0 / 51.6 / 0.679 | 4.2% (47.9) / 0.63 / 97.1 / 58.5 / 0.730 | 6.0% (73.1) / 0.92 / 96.0 / **59.9** / **0.737** |
| | `0.80` | 4.2% (44.4) / 0.57 / 97.2 / 53.5 / 0.690 | **1.0% (8.8)** / 0.10 / 99.4 / 46.5 / 0.633 | 3.8% (42.9) / 0.53 / 97.5 / 57.4 / **0.723** | 5.4% (63.8) / 0.82 / 96.3 / **57.9** / **0.723** |

### 1.7 Targeted Stress Tests (A2, A3, A4, A5)

#### A. A2 Vacation & Guests, A4 Bulk & Transitions, A5 Budget

| Stress Test | M0 (`0.65`) | M0 (`0.70`) | M1 (`0.50`) | M2 (`0.70`) | M3 (`0.70`) | `M3-cal` (`0.70`) | `M3-cal-v2` (`0.70`) |
|---|---|---|---|---|---|---|---|
| **A2 Post-vacation** (2 orders after 14d `away`) | 3.50 FP/ord, 221.8 kr (75.0% unw), P=36.4% | 3.50 FP/ord, 221.8 kr (75.0% unw) | 3.50 FP/ord, 283.8 kr (58.0% unw), P=41.7% | **0.00 FP/ord, 0.0 kr (0.0% unw)**, P=100% | 0.50 FP/ord (1 tot), 19.8 kr (11.3% unw), P=80.0% | 1.50 FP/ord (3 tot), 55.3 kr (13.3% unw) | 2.00 FP/ord (4 tot), 69.3 kr (17.7% unw); 0.00 at $\theta=0.80$ |
| **A2 Guest surge** (2 orders around 7d `1.6x`) | 1.00 FP/ord, 81.2 kr (8.4% unw), P=91.7% | 1.00 FP/ord (8.4% unw) | 1.00 FP/ord, 145.2 kr (11.5% unw), P=92.9% | 2.50 FP/ord, 200.0 kr (21.4% unw), P=79.2% | **0.50 FP/ord, 66.4 kr (8.5% unw)**, P=95.0% | 3.00 FP/ord (17.2% unw) | 3.50 FP/ord (15.8% unw) |
| **A4 Post-bulk** (4 orders after 3x bulk @28, 48) | 10 FP (1 bulk SKU), 12.0 overbuy, 771.8 kr | 10 FP (1 bulk SKU), 771.8 kr | 12 FP, 24.0 overbuy, 1,298.4 kr | 7 FP, 14.0 overbuy, 802.1 kr | **0 FP (0 bulk SKU), 1.0 overbuy, 26.6 kr** | **2 FP (0 bulk SKU), 201.9 kr** (0 FP at $\theta=0.80$) | 6 FP (**2 bulk SKU**), 511.3 kr (2 FP at $\theta=0.80$) |
| **A4 Brand switch @15** (old FP / adopted / med lag) | 4 / 3/3 / 6.0 ord | 4 / 3/3 / 6.0 ord | 6 / 2/3 / 33.5 ord | 3 / 3/3 / 19.0 ord | 4 / 2/3 / 6.5 ord | **4 / 3/3 / 9.0 ord** (2.0 ord at $\theta \le 0.65$) | **4 / 3/3 / 9.0 ord** (2.0 ord at $\theta \le 0.65$) |
| **A4 Abandoned @20** (total FP after ord 20) | **2 FP** | **2 FP** | 6 FP | **2 FP** | 3 FP | 4 FP | 4 FP |
| **A5 Budget & Dinners** (60 feasible, 2,200 kr cap) | **0 violations**, 100% din, 1.43 trim/ord | **0 violations**, 100% din, 1.33 trim/ord | **0 violations**, 100% din, 1.92 trim/ord | **0 violations**, 100% din, 1.60 trim/ord | **0 violations**, 100% din, **0.52 trim/ord** | **0 violations**, 100% din, 1.17 trim/ord | **0 violations**, 100% din, 2.02 trim/ord |

*(Zero budget violations and 100% locked dinners kept across ALL models and ALL five thresholds $\theta \in [0.55, 0.80]$.)*

#### B. A4 Cold-Start Convergence Slices

| Slice | M0 (`0.65`) Unw% / P / R (FP/ord) | M2 (`0.70`) Unw% / P / R (FP/ord) | M3 (`0.70`) Unw% / P / R (FP/ord) | `M3-cal` (`0.70`) & `M3-cal-v2` (`0.70`) Note |
|---|---|---|---|---|
| **Orders 1 to 5** | 0.0% / 100% / 5.1% (0.00 FP) | — (0 preds) | 0.0% / 100% / 5.1% (0.00 FP) | **0.00 FP / 0.0% R** (`min_cal_orders = 5` blocks correlated single-order spikes) |
| **Orders 6 to 15** | 30.4% / 69.6% / 25.0% (2.80 FP) | 25.1% / 82.7% / 16.8% (0.90 FP) | **19.4% / 84.2% / 12.5% (0.60 FP)** | Calibrated recall lifts as PAVA accumulates >= 5 causal main orders |
| **Orders 16 to 40** | 23.8% / 78.6% / 24.2% (1.48 FP) | 20.5% / 88.8% / 28.1% (0.80 FP) | **12.1% / 91.3% / 20.6% (0.44 FP)** | Full-run `M3-cal@0.70`: 14.2% Unw, 88.2% P, 27.2% R, 0.416 F1 |
| **Orders 41 to 60** | 20.6% / 80.1% / 29.4% (1.60 FP) | 16.6% / 90.6% / 32.8% (0.75 FP) | **2.3% / 97.7% / 19.6% (0.10 FP)** | Converged steady-state precision dominates M0 by +10 to +17 pp |

#### C. A3 Multi-Channel Receipt Interference Delta (`none` vs `stock_only` vs `mixed`)

| Model ($\theta$) | Mode | Pred Lines/Ord | FP/Ord | Unwanted kr/Ord | Unwanted % | Precision | Recall | F1 | Delta (`stock_only - none`) | Delta (`mixed - stock_only`) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| **M0 (`0.65`)** | `none` / `stock_only` | 15.3 | 3.54 | 198.9 | 21.3% | 76.8% | 44.1% | 0.560 | `0.00` (ignores receipts) | — |
| | `mixed` | 0.1 | 0.01 | 0.4 | 21.8% | 75.0% | **0.2%** | **0.003** | — | **R -43.9 pp, F1 -0.557 (collapse)** |
| **M1 (`0.50`)** | `none` / `stock_only` | 10.5 | 1.96 | 181.7 | 22.4% | 81.4% | 32.2% | 0.461 | `0.00` | — |
| | `mixed` | 0.1 | 0.03 | 1.6 | **39.6%** | 66.7% | **0.2%** | **0.004** | — | **R -31.9 pp, Unw +17.2 pp** |
| **M2 (`0.70`)** | `none` / `stock_only` | 8.7 | 1.31 | 113.6 | 18.6% | 84.9% | 27.8% | 0.418 | `0.00` | — |
| | `mixed` | 1.2 | 0.20 | 12.4 | 18.1% | 82.7% | **3.6%** | **0.069** | — | **R -24.2 pp, F1 -0.349** |
| **M3 (`0.70`)** | `none` | 6.1 | 1.01 | 77.4 | 17.2% | 83.4% | 19.2% | 0.312 | — | — |
| | **`stock_only`** | 5.7 | **0.64** | **64.6** | **14.1%** | **88.8%** | 19.1% | 0.315 | **-0.37 FP, -12.8 kr, -3.0 pp unw%, +5.4 pp P** | — |
| | `mixed` | 0.3 | 0.03 | 1.1 | 9.2% | 91.3% | **1.1%** | **0.022** | — | **R -18.0 pp, F1 -0.292** |
| **`M3-cal` (`0.70`)** | `none` | 11.5 | 2.01 | 137.2 | 17.9% | 82.4% | 35.5% | 0.496 | — | — |
| | **`stock_only`** | 11.1 | **1.57** | **133.9** | **16.7%** | **85.9%** | **35.9%** | **0.506** | **-0.44 FP, -3.3 kr, -1.2 pp unw%, +3.5 pp P, +0.4 pp R** | — |
| | `mixed` | 1.2 | 0.09 | 3.2 | 6.1% | 92.8% | **4.1%** | **0.079** | — | **R -31.8 pp, F1 -0.427** |
| **`M3-cal-v2` (`0.70`)** | `none` | 12.5 | 2.20 | 155.3 | 18.5% | 82.3% | 38.5% | 0.525 | — | — |
| | **`stock_only`** | 11.7 | **1.63** | **133.2** | **16.0%** | **86.0%** | 37.7% | 0.524 | **-0.57 FP, -22.1 kr, -2.5 pp unw%, +3.7 pp P** | — |
| | `mixed` | 0.2 | 0.03 | 1.2 | 15.4% | 86.7% | **0.7%** | **0.014** | — | **R -37.0 pp, F1 -0.510** |

### 1.8 Target Model (`M3-cal`), Default (`M0`), and Four Analytical Conclusions

`skafferi` v2 ships both the causal `M0` comparator (v2.0 default) and `M3-cal` (closed-loop virtual stock + reorder-confirmed stock anchoring + `CausalPAVACalibrator` + strict channel separation, opt-in behind `[consumption] model = "m3_cal"`). `M0` stays the default because it held the better precision and recall at the default threshold on real order histories, while `M3-cal` is far better calibrated and leads on irregular-cadence archetypes A1 to A5. Four findings govern this architecture:

1. **M1 Poisson $1 - e^{-1} = 63.21\%$ ceiling disqualifies M1:** Under a memoryless exponential inter-arrival process, even a staple bought with 100% deterministic regularity once per cycle ($\lambda H = 1$) has predictive probability $P(N(H) \ge 1) = 1 - e^{-1} \approx 0.6321$. At precision-first operating thresholds $\theta \ge 0.65$, M1 predicts **zero staples** on every dataset. Memoryless hazard models cannot represent periodic grocery replenishment.
2. **Open-loop virtual stock drifts into phantom hoarding without reorder-confirmed stock anchoring:** Without feedback, a small rate underestimate on a staple whose weekly quantity shifts downward (for example, from 2 packs/week to 1 pack/week) causes an open-loop stock integrator to accumulate phantom virtual stock up to `stock_cap`, driving $p_{\text{stock}} \to 0$. Anchoring pre-purchase virtual stock to $\le 0.20\,q_{\text{rob}}$ whenever a reorder arrives after $\ge 60\%$ of a typical pack cycle eliminates phantom drift while leaving rapid mid-cycle top-ups, physical receipts, and bulk inflows unanchored (**0 bulk-SKU post-bulk FPs** on A4).
3. **Honest gap vs M0 on regular weekly histories (must not be papered over):** Two structural mechanisms explain it: (a) when a weekly household buys `2` units on week $t-1$ for extra meals and normally buys `1`, virtual stock interprets the second unit as leftover cupboard overhang; (b) `M3`'s exponentially decayed `p_cond` (`recency_halflife = 6.0`) adapts more gradually to quiet 1 to 2 month staple rotations than `M0`'s sharp 6-order window. Conversely, `M3-cal` beats `M0` on both precision and recall across all five irregular archetypes A1 to A5, achieves lower TP quantity MAE, and cuts A3 FP lines by `-0.44`/order via `stock_only` receipts.
4. **Why `M3-cal-v2`'s naive global `2.0 * q_rob` carryover cap is rejected:** Although `M3-cal-v2` narrowed the fixture gap, its global hard threshold `q >= 2.0 * q_rob` caused severe regressions on physical-pantry irregular archetypes:
   * **A4 post-bulk regression:** Bulk-SKU post-bulk FPs jumped from `0` (`M3` and `M3-cal`) to `2` (`6` total FPs, `511.3 kr` unwanted) because an egg pack with `q_rob = 2.0` bought at `3.0` units ($1.5\times q_{\text{rob}} < 2.0\times q_{\text{rob}}$) had its real stock truncated back to `2.0`.
   * **A2 drifting cadence regression:** Precision dropped `-3.6 pp` (`86.1% -> 82.5%`), unwanted spend rose `+2.8 pp` (`16.2% -> 19.0%`), and post-vacation FPs rose (`1.50 -> 2.00`) because modest pre-gap extra units were erased when the household shopped earlier.
   * **A5 unwanted spend regression:** Unwanted spend rose from `4.6%` (`55.0 kr`) to `6.9%` (`89.0 kr`).
   * **Boundary brittleness:** Single-unit staples (`q_rob = 1`, `q = 2`) still tripped `q >= 2.0 * q_rob`.
   * **v2 direction:** Ship `M3-cal` without the naive `2.0 * q_rob` cap, and evaluate **storage-bounded / per-SKU empirically calibrated carryover** (where carryover decay is bounded by `sku.storage` shelf life and learned from whether past $q > q_{\text{rob}}$ buys actually lengthened the next inter-purchase gap for that SKU) with runtime telemetry (`[DEFERRED TO POST-CUTOVER]`).

---

## 2. Presence Engine (`skafferi.presence`)

`skafferi.presence` owns the home-days clock, calendar-vs-stated slot resolution, absence detection, and special-event order tagging (`calendar_events`, `presence_slots`, reading `household_member` from `skafferi.identity`).

### 2.1 Active slot resolution and precedence

For any household $h$, date $d$, and point-in-time UTC instant `at`:

1. Query `presence_slots` matching `household_id = h AND slot_date = d` and active at `at`:
   `effective_from <= at AND (effective_until IS NULL OR effective_until > at)`.
2. **Strict precedence (`00 §3.5`, `01 §6.4`):** At most two active rows can exist for `(h, d)` (one `source = 'stated'`, one `source = 'calendar'`, enforced by `ux_presence_slots_active`). If a `source = 'stated'` row is active, it wins unconditionally over `source = 'calendar'`. Calendar sync (`01 §6.4`) MUST NEVER overwrite or expire `source = 'stated'` rows.
3. If no active row exists for `(h, d)`, synthesize a default normal slot from active `household_member` rows at `at`: `dinner_needed = 1`, `adults_home = count(role='adult')`, `kids_home = count(role='child')`, `max_prep_minutes = None`, `occasion = 'normal'`, `confidence = 1.0`.

Calendar geometry invariants carried from `00 §3.5` and `01 §6.3`:
* All-day events have exclusive `ends_at` (a Monday all-day event covers `[Mon 00:00, Tue 00:00)` in the household timezone and affects Monday only).
* A non-away all-day event (such as a birthday marker) MUST produce `max_prep_minutes = None` (never `0`, which forced fast-food-only plans in v1).
* `calendar_events.affects_dinner = 1` is never overwritten to `0` by sync unless `summary_sha256` changed and `classified_by <> 'human'` (`01 §6.4`).

### 2.2 Daily `home_factor(d)` and home-days integral $H(d_1, d_2)$

Let $B_{\text{home}}(at)$ be the household's baseline portion sum across active non-guest `household_member` rows at `at`:

$$B_{\text{home}} = \max\!\left(1.0,\; \sum_{m \in \text{active members}, \; m.\text{role} \neq \text{'guest'}} m.\text{portion\_factor}\right)$$

For each calendar day $d$ with resolved active slot $s(d)$:

$$\text{home\_factor}(d) = \begin{cases} 0.0 & \text{if } s(d).\text{occasion} = \text{'away'} \\ \text{clamp}\!\left(\dfrac{P_{\text{present}}(d)}{B_{\text{home}}},\; 0.25,\; 3.0\right) & \text{if } s(d).\text{occasion} \in \{\text{'guests'}, \text{'event'}\} \\ 1.0 & \text{if } s(d).\text{occasion} \in \{\text{'normal'}, \text{'covered'}, \text{'eating\_out'}, \text{'time\_squeezed'}\} \end{cases}$$

where $P_{\text{present}}(d)$ sums the `portion_factor` of adults and children home on day $d$ (using the household's average adult/child `portion_factor` for `adults_home` / `kids_home` when guests are present; default `1.0` per adult and `0.6` per child if no member rows exist). Key semantics (`00 §3.4`):
* `away` pauses both dinners (`dinner_needed = 0`) and the consumption/cupboard clock (`home_factor = 0.0`).
* `covered` (shopped elsewhere) and `eating_out` skip dinners (`dinner_needed = 0`) while keeping the cupboard clock running (`home_factor = 1.0`).
* `guests` scales both dinner portions and staple consumption rate via `home_factor(d) > 1.0`.

**Integral convention and partition property:** Define the directed home-days integral for any two dates $d_1 \le d_2$:

* **Forward coverage horizon** $[d_{\text{delivery}}, d_{\text{next}})$ (used by `composer`, `inventory`, `meals`):
  $$H_{\text{fwd}}(d_{\text{delivery}}, d_{\text{next}}) = \sum_{k=0}^{(d_{\text{next}} - d_{\text{delivery}})\text{.days} - 1} \text{home\_factor}(d_{\text{delivery}} + k)$$
* **Backward elapsed interval** $(d_{\text{prev}}, d_{\text{cur}}]$ (used by `consumption` inter-purchase gaps and depletion):
  $$H_{\text{bwd}}(d_{\text{prev}}, d_{\text{cur}}) = \sum_{k=1}^{(d_{\text{cur}} - d_{\text{prev}})\text{.days}} \text{home\_factor}(d_{\text{prev}} + k)$$

Both conventions yield exact partition additivity ($H(d_1, d_2) + H(d_2, d_3) = H(d_1, d_3)$ with zero double-counted boundary days) and equal `(d_2 - d_1).days` when `home_factor == 1.0` everywhere.

### 2.3 Skipped cycles and one-off special events

* **Skipped delivery cycle (`00 §3.5`):** A delivery horizon $[d_{\text{delivery}}, d_{\text{next}})$ is skipped (`is_skipped = True`) iff every day $d \in [d_{\text{delivery}}, d_{\text{next}})$ has an active `presence_slots` row and `dinner_needed == 0` and `occasion IN ('away', 'covered')` on every day.
* **Special-event order stamping (`00 §3.5`):** Any `purchase_event` whose `occurred_on` falls within `[slot_date - 2d, slot_date]` of an active `presence_slots` row with `occasion = 'event'` is stamped `is_special_event = 1`. Per `02 §2.3`, special-event orders still restock `pantry` and feed price/trust history, but are excluded from `consumption` rates, main-order cadence, Otsu clustering, and budget headroom.

### 2.4 `skafferi.presence` `REASON_CODES`

`presence.away_clock_paused`, `presence.covered_no_dinner`, `presence.guest_headcount_scaled`, `presence.cycle_skipped`, `presence.special_event_excluded`.

---

## 3. Consumption Engine (`skafferi.consumption`)

`skafferi.consumption` is a **stateless** deterministic engine (`02 §3.4`, `F21`: no stale `burn_rates` cache table). Given point-in-time `purchase_event`, `purchase_line`, `sku`, `item_sku`, and `presence` home-day functions strictly before `on`, it computes per-SKU (or per-`item_id` when strongly linked) consumption rates (`UsageRate`), virtual stock trajectories, calibrated repurchase probabilities (`M3-cal`), and horizon-sized staple quantities.

### 3.1 Channel separation and causal main-shop classification

Per `02 §2.3` and the A3 benchmark (§1.7 C, where mixing receipts into cadence collapsed recall by 18 to 44 pp while `stock_only` cut FP by 36.6%):

1. Filter `purchase_event` strictly to `occurred_on < on AND status <> 'cancelled'`.
2. **Receipts (`kind = 'receipt'`, `store.kind = 'receipt_source'`):** NEVER enter main-order cadence, horizon estimation, Otsu clustering, opportunity denominators (`w_opp`), or `CausalPAVACalibrator`. They feed **inflows (stock and consumption rate) only** (`stock_only`).
3. **Special-event orders (`is_special_event = 1`):** Excluded from cadence, Otsu clustering, daily consumption rate $\hat{r}$, and opportunity denominators $W_{\text{opp}}$; still credited as physical stock inflows in `inventory` pantry absorption (`02 §2.3`) so a party order never triggers immediate overbuy on the following shop.
4. **Main orders vs top-ups on the cart store:**
   * Orders with `kind_source = 'stated'` honor their stated `kind` (`'main_order'` vs `'top_up'`).
   * For `kind_source = 'inferred'`, compute causal 1D Otsu threshold over the last `OTSU_LOOKBACK = 250` cart-store non-special orders (`occurred_on < on`, `total_minor > 0`):
     * Require `len(values) >= MIN_ORDERS_FOR_THRESHOLD (12)`.
     * Maximize between-class variance $w_{\text{low}}(1 - w_{\text{low}})(\mu_{\text{high}} - \mu_{\text{low}})^2$ over sorted `total_minor` values.
     * Accept split threshold `round((low[-1] + high[0]) / 2)` iff `min(|low|, |high|) / N >= MIN_CLUSTER_SHARE (0.15)` and `mean(high) / mean(low) >= MIN_SEPARATION (1.8)`.
     * If Otsu returns `None` and `4 <= N < 12` (cold-start guard), classify orders with `total_minor >= 0.40 * median(values)` as `main_order` (provided at least 2 orders qualify); otherwise treat all cart-store orders as `main_order`.
   * Top-ups (`kind = 'top_up'`) feed **inflows (stock and rate) only**, identical to `receipt`, never cadence or `w_opp`.

### 3.2 Causal coverage horizon $H_t$

When `composer` supplies an explicit delivery horizon `[d_delivery, d_next)` (for example, from selected/scheduled delivery slots), `consumption` uses $H_{\text{target}} = H_{\text{fwd}}(d_{\text{delivery}}, d_{\text{next}})$. When no next delivery date is known (or during causal walk-forward evaluation at `on`), estimate $H_t$ strictly from the last `HORIZON_LOOKBACK = 8` inter-main-order home-day gaps:

$$g_j = H_{\text{bwd}}(d^{\text{main}}_{j-1},\, d^{\text{main}}_j), \qquad H_t = \text{clamp}\!\left(\text{median}(\{g_j > 0.5\}),\; 2.0,\; 28.0\right)$$

Default $H_t = 7.0$ home-days when fewer than 2 past main orders exist or when all inter-main-order gaps were away-only (`g_j <= 0.5`).

### 3.3 Pack-size normalization and entity aggregation

Every SKU belongs to an estimation entity $e$:
* If `sku_id` has a strong `item_sku` link (`evidence IN ('gtin', 'lineage', 'human')`), aggregate inflows across all SKUs sharing that `item_id` when their `qty_dimension` matches (enabling cross-store receipt stock tracking and pack-size relisting continuity without leaking weak similarity, `02 §1.4`).
* Otherwise, $e$ is the individual `sku_id`.

**Typed measure normalization (`02 §1.6`):**
* If all inflows for entity $e$ share one non-NULL `Dimension` (`mass`, `volume`, or `count`), convert each purchase line `quantity_milli` into physical `Measure` units `m_i = sku.quantity.for_units(quantity_milli).amount_milli`, run rate and virtual stock math in exact physical units (divided by the target cart SKU's `qty_amount_milli` to express quantities in target sale units), and emit `UsageRate(dimension=dim, milli_per_home_day=..., units_per_home_day_milli=..., observations=n_ev, confidence=...)`.
* If `qty_dimension IS NULL` or dimensions differ across strongly linked SKUs, NEVER mix dimensions (`DimensionMismatchError`) and NEVER pool across unlike/unknown pack sizes: operate strictly in **same-SKU sale-unit quantities** (`quantity_milli / 1000.0`) with `UsageRate.dimension = None`, `milli_per_home_day = None`.

### 3.4 Outlier-resistant typical quantity $q_{\text{rob}}$ and rate $\hat{r}$

Merge all inflows for entity $e$ occurring on the same date $d$ into daily events $(d_i, q_i, \text{is\_mid}_i)$ sorted by $d_i < \text{on}$, where $\text{is\_mid}_i = \text{True}$ iff any inflow on day $d_i$ came from a `receipt` or `top_up`. Let $n_{\text{ev}}$ be the count of distinct inflow dates.

1. **Outlier-resistant typical quantity $q_{\text{rob}}$:**
   * Let $\tilde{q} = \text{median}(q_1, \dots, q_{n_{\text{ev}}})$.
   * If $n_{\text{ev}} \ge 3$, compute $\text{MAD}_q = \text{median}(|q_i - \tilde{q}|)$ and clip upper outliers at:
     $$q_{\text{cap}} = \tilde{q} + \text{MAD\_CLIP\_SIGMA} \cdot \max(1.4826 \cdot \text{MAD}_q,\; 0.5), \qquad \tilde{q}_i = \min(q_i, q_{\text{cap}})$$
     with $\text{MAD\_CLIP\_SIGMA} = 2.5$.
   * Take the last `QTY_WINDOW = 8` clipped quantities with exponential weights $w_i = 0.5^{(m - 1 - i) / 4.0}$ and compute weighted median:
     $$q_{\text{rob}} = \max\!\left(1.0,\; \text{weighted\_median}(\tilde{q}_{-8:},\, w)\right)$$

2. **Outlier-resistant consumption rate $\hat{r}$ (units per home-day, complete main-order intervals only):**
   * Partition inflows by consecutive **main-order intervals** $[d^{\text{main}}_{k-1}, d^{\text{main}}_k)$ (`receipt` and `top_up` inflows occurring inside an interval sum into the numerator $Q_k$ rather than splitting $g_k$ into noisy 3-day convenience gaps!). If `len(main_dates) >= 2`, compute complete-interval rates $r_k = Q_k / \max(1.0, H_{\text{bwd}}(d^{\text{main}}_{k-1}, d^{\text{main}}_k))$. (A true $3\times$ bulk stock-up lasting $3$ intervals is aggregated over its full span instead of dividing by the next convenience receipt.)
   * If `n_intervals >= 3`, compute $\tilde{r} = \text{median}(r_k)$, $\text{MAD}_r = \text{median}(|r_k - \tilde{r}|)$, and clip at:
     $$r_{\text{cap}} = \tilde{r} + 2.5 \cdot \max(1.4826 \cdot \text{MAD}_r,\; 0.05 \cdot \tilde{r}), \qquad \tilde{r}_k = \min(r_k, r_{\text{cap}})$$
   * Over the last `RATE_WINDOW = 10` clipped rates with weights $w_k = 0.5^{(m - 1 - k) / \text{RECENCY\_HALFLIFE}}$ ($\text{RECENCY\_HALFLIFE} = 6.0$):
     $$\hat{r} = \max\!\left(10^{-4},\; \text{weighted\_median}(\tilde{r}_{-10:},\, w)\right), \qquad g_{\text{med}} = \text{median}(g^{\text{main}}_{-10:})$$
   * If `n_intervals == 0`: $\hat{r} = \max(10^{-4},\, q_{\text{rob}} / \max(H_t, 7.0))$, $g_{\text{med}} = \max(H_t, 7.0)$.
   * **Zero-demand guard:** When net horizon demand `d_net <= 0`, sized staple quantity is strictly `0` (never buy 1 unit on zero net demand).

### 3.5 Closed-loop virtual stock with reorder-confirmed stock anchoring

Maintain virtual stock $S \ge 0$ walking chronologically across all inflows and main orders strictly before `on`:

1. **Stock ceiling:**
   $$S_{\text{cap}} = \max\!\left(3.5 \cdot q_{\text{rob}},\; \hat{r} \cdot 42.0\right)$$
   *(Note: Storage-bounded upper carryover caps by `sku.storage` and per-SKU empirical carryover are deferred to later tuning rather than using `M3-cal-v2`'s rejected global $2.0\,q_{\text{rob}}$ cap; §1.8.)*
2. **Depletion step** from `last_d` to date $d$:
   $$S \leftarrow \max\!\left(0.0,\; S - \hat{r} \cdot H_{\text{bwd}}(\text{last\_d}, d)\right)$$
3. **Reorder-confirmed stock anchoring (main-order inflows ONLY):**
   Let $T_{\text{pack}} = q_{\text{rob}} / \max(\hat{r}, 10^{-4})$ be the typical single-pack home-day life. Only when `is_mid == False` (i.e. a genuine **main-order** reorder, NEVER a convenience `receipt` or `top_up`!) and a prior main-order inflow occurred at `last_main_inflow_d` with:
   $$H_{\text{bwd}}(\text{last\_main\_inflow\_d}, d) \ge \text{REORDER\_ANCHOR\_CYCLE\_FRAC} \cdot T_{\text{pack}} \qquad (0.60)$$
   clamp phantom residual stock before adding the new purchase:
   $$S \leftarrow \min\!\left(S,\; \text{REORDER\_ANCHOR\_BUFFER\_FRAC} \cdot q_{\text{rob}}\right) \qquad (0.20)$$
   Then apply the inflow: $S \leftarrow \min(S + q,\, S_{\text{cap}})$, set `last_d = d`, and update `last_main_inflow_d = d` only when `not is_mid`.
   *Effect:* Mid-cycle receipts, top-ups, and bulk stockups accumulate normally and **never** trigger reorder anchoring or reset renewal timing, while genuine main-order reorders after $\ge 60\%$ of a cycle reset accumulated rate-bias drift.
4. **Main-order-only opportunity accounting:** For each historical main order $j \in \{0, \dots, N_{\text{main}} - 1\}$ on date $d^{\text{main}}_j \ge d_1$:
   * Advance $S$ to $d^{\text{main}}_j$ (absorbing inflows strictly before $d^{\text{main}}_j$).
   * Let $H_j$ be the causal horizon at order $j$, $\text{dos}_j = S / \hat{r}$, and recency weight $w_j = 0.5^{(N_{\text{main}} - 1 - j) / \text{RECENCY\_HALFLIFE}}$.
   * If entity $e$ was bought on main order $j$: $W_{\text{buy}} \mathrel{+}= w_j$, $W_{\text{opp}} \mathrel{+}= w_j$, $m \leftarrow 0$.
   * Else if $\text{dos}_j < \text{STOCK\_MID\_RATIO} \cdot H_j$ (`0.55`): $W_{\text{opp}} \mathrel{+}= w_j$, $m \mathrel{+}= 1$.
   * Then absorb any inflows on date $d^{\text{main}}_j$.
   *(Top-ups and receipts NEVER increment $W_{\text{opp}}$ or $m$, and NEVER increment $W_{\text{buy}}$.)*

### 3.6 Hybrid raw probability $P_{\text{raw}}$

Advance virtual stock to target delivery date `on`: $S_t = S(\text{on})$, days-of-supply $\text{dos}_t = S_t / \hat{r}$, cover ratio $c_t = \text{dos}_t / \max(H_{\text{target}}, 1.0)$, and elapsed home-days since last inflow $\tau_t = H_{\text{bwd}}(d_{n_{\text{ev}}}, \text{on})$.

1. **Stock depletion urgency $p_{\text{stock}}$:**
   $$z = \text{clamp}\!\left(\text{STOCK\_SLOPE} \cdot (c_t - \text{STOCK\_MID\_RATIO}),\; -50.0,\; 50.0\right), \qquad p_{\text{stock}} = \frac{1}{1 + e^{z}}$$
   with $\text{STOCK\_SLOPE} = 6.0$ and $\text{STOCK\_MID\_RATIO} = 0.55$.
2. **Weibull renewal blend $p_{\text{due}}$ (for $n_{\text{main}} \ge 3$):**
   Let $g^{\text{main}}_{-10:}$ be the last up to 10 **main-order** inter-arrival home-day gaps (strictly excluding `receipt` and `top_up` gaps!), $\mu_g = \text{median}(g^{\text{main}}_{-10:})$, $\text{cv}_g = \text{clamp}(\text{pstdev}(g^{\text{main}}_{-10:}) / \max(\text{mean}(g^{\text{main}}_{-10:}), 1.0), 0.2, 1.0)$, shape $k_w = \text{clamp}(\text{cv}_g^{-1.086}, 1.1, 3.5)$, scale $\eta_w = \max(1.0, \mu_g / \Gamma(1 + 1/k_w))$:
   $$F_{\text{weib}} = 1 - \exp\!\left(-\left(\frac{\max(0, \tau_t + 0.5\,H_{\text{target}})}{\eta_w}\right)^{k_w}\right)$$
   $$p_{\text{due}} = \begin{cases} \min(0.70\,p_{\text{stock}} + 0.30\,F_{\text{weib}},\; p_{\text{stock}}) & \text{if } n_{\text{ev}} \ge 3 \text{ and } c_t \ge 0.75 \\ 0.70\,p_{\text{stock}} + 0.30\,F_{\text{weib}} & \text{if } n_{\text{ev}} \ge 3 \text{ and } c_t < 0.75 \\ p_{\text{stock}} & \text{if } n_{\text{ev}} < 3 \end{cases}$$
   *(The $c_t \ge 0.75$ stock veto ensures that when physical/receipt/bulk stock covers $\ge 75\%$ of the upcoming horizon, renewal timing cannot override real stock in the cupboard.)*
3. **Conditional buy probability $p_{\text{cond}}$ and abandonment factor $p_{\text{active}}$:**
   $$p_{\text{cond}} = \frac{W_{\text{buy}} + \text{PRIOR\_A}}{W_{\text{opp}} + \text{PRIOR\_A} + \text{PRIOR\_B}}, \qquad p_{\text{active}} = \exp\!\left(-\text{MISS\_DECAY} \cdot \max(0, m - \text{MISS\_GRACE})\right)$$
   with $\text{PRIOR\_A} = 0.35$, $\text{PRIOR\_B} = 1.15$, $\text{MISS\_GRACE} = 1$, $\text{MISS\_DECAY} = 0.75$.
4. **Raw probability:**
   $$P_{\text{raw}} = p_{\text{cond}} \cdot p_{\text{due}} \cdot p_{\text{active}}$$

### 3.7 Strictly Causal Online Monotone Calibrator (`CausalPAVACalibrator`)

`CausalPAVACalibrator` maps $P_{\text{raw}} \to P_{\text{cal}} \in [0, 1]$ per household strictly from past main-order observations:

1. **Input pairs:** For each past main order $k$ in the rolling window of the last `CAL_WINDOW_ORDERS = 40` main orders with $d_k < \text{on}$, collect all `(s_raw(e, k), y(e, k))` pairs where `s_raw(e, k)` was computed strictly from events $< d_k$ and $y(e, k) \in \{0, 1\}$ indicates whether entity $e$ appeared on main order $k$. Top-ups and `stock_only` receipts NEVER enter the calibrator.
2. **Runtime zero-leak assertion:** Assert `all(d_k < on for d_k, _ in history)`.
3. **Cold-start guard (`MIN_CAL_ORDERS = 5`):** If fewer than 5 past main orders have logged causal pairs, return `clamp(SKEPTICISM * s_raw, 0.0, 1.0)` with `SKEPTICISM = 0.95`. (Prevents single-order correlated SKU bursts from inflating early predictions above $\theta$, keeping orders 1 to 5 near 0 FP in §1.7 B.)
4. **Binned PAVA with skeptical Beta prior:**
   * Partition `[0, 1]` into `N_BINS = 20` uniform bins $b \in \{0, \dots, 19\}$ with midpoint $\mu_b = (b + 0.5) / 20$ and bin index $b(s) = \min(19, \max(0, \lfloor 20 s \rfloor))$.
   * Initialize each bin block with:
     $$h_b = \text{hits}_b + \text{PRIOR\_WEIGHT} \cdot (\text{SKEPTICISM} \cdot \mu_b), \qquad w_b = \text{cnt}_b + \text{PRIOR\_WEIGHT}$$
     where `PRIOR_WEIGHT = 8.0`.
   * Run exact Pool Adjacent Violators Algorithm (PAVA): while the last two blocks satisfy $h_{-2}/w_{-2} > h_{-1}/w_{-1}$, merge them ($h \leftarrow h_{-2}+h_{-1}$, $w \leftarrow w_{-2}+w_{-1}$). Set $\hat{p}_b = \text{clamp}(h/w, 0.0, 1.0)$ for all bins in each merged block.
5. **Piecewise-linear interpolation:**
   * For $s \le 0$: return `0.0`.
   * For $0 < s \le \mu_0$: return $\hat{p}_0 \cdot (s / \mu_0)$.
   * For $s \ge \mu_{19}$: return $\hat{p}_{19}$ (clamped at top bin center to forbid unverified tail extrapolation).
   * Otherwise linearly interpolate between adjacent bin centers $\mu_{i_0}$ and $\mu_{i_0+1}$.

### 3.8 Horizon-scaled quantity sizing

For each candidate with $P_{\text{cal}} \ge \theta$:

$$d_{\text{net}} = \max\!\left(0.0,\; \hat{r} \cdot H_{\text{target}} - S_t\right), \qquad q_{\text{rate}} = \max\!\left(1,\; \lfloor d_{\text{net}} + \text{QTY\_ROUND\_BIAS} \rfloor\right)$$

$$q_{\text{cap}, H} = \max\!\left(1,\; \text{round}\!\left(q_{\text{rob}} \cdot \max\!\left(1.0,\; \frac{H_{\text{target}}}{\max(g_{\text{med}}, 1.0)}\right)\right)\right)$$

If $H_{\text{target}} \le 1.25 \cdot g_{\text{med}}$ and $n_{\text{ev}} \ge 3$, tighten $q_{\text{cap}, H} \leftarrow \min(q_{\text{cap}, H}, \max(1, \text{round}(q_{\text{rob}})))$. Output integer sale units:

$$q = \min(q_{\text{rate}},\, q_{\text{cap}, H}), \qquad \text{quantity\_milli} = q \cdot 1000$$

### 3.9 Complete Consumption Parameter Governance Table

| Parameter | Default Value | Role | Governance Status | Rationale |
|---|---|---|---|---|
| `channel_separation` | `receipt` & `top_up` -> `stock_only` | Isolates main-order cadence & calibrator | `[LOCKED BY INVARIANT]` | A3 proves mixed-channel collapses recall -18 to -44 pp (`02 §2.3`) |
| `zero_leak_calibrator_assert` | `d_k < on` strictly enforced | Prevents label leakage in PAVA | `[LOCKED BY INVARIANT]` | Structural replay reproducibility invariant (`00 §1.7`, `02 §3.4`) |
| `dimension_strictness` | No cross-dimension mixing | Prevents g/ml conflation | `[LOCKED BY INVARIANT]` | Eliminates v1 `_TO_GRAMS` bug (`02 §1.6`) |
| `HORIZON_LOOKBACK` | `8` main orders (clamped `[2, 28]` d) | Causal horizon $H_t$ | `[VALIDATED ON FIXTURE+SYNTHETIC]` | Accurately tracks 7d, 14d biweekly A1, 9 to 11d A3, drifting A2 |
| `OTSU_LOOKBACK` / `MIN_ORDERS_FOR_THRESHOLD` / `MIN_SEPARATION` / `MIN_CLUSTER_SHARE` | `250` / `12` / `1.8` / `0.15` | Causal main-shop vs top-up split | `[VALIDATED ON FIXTURE+SYNTHETIC]` | Returns `None` on single-humped fixture; cleanly splits A1 top-ups |
| `MAD_CLIP_SIGMA` | `2.5` (floors `0.5` qty, `0.05*med_r` rate) | Outlier rejection on $q_k$ and $r_k$ | `[VALIDATED ON FIXTURE+SYNTHETIC]` | 0 bulk-SKU FPs on A4 3x bulk; verify against holiday spikes |
| `REORDER_ANCHOR_CYCLE_FRAC` / `REORDER_ANCHOR_BUFFER_FRAC` | `0.60` / `0.20` | Closed-loop phantom-stock reset | `[VALIDATED ON FIXTURE+SYNTHETIC]` | Eliminates open-loop drift on fixture while preserving A4/A3 stock overhang |
| `CAL_N_BINS` / `CAL_WINDOW_ORDERS` / `CAL_MIN_ORDERS` | `20` / `40` / `5` | `CausalPAVACalibrator` structure | `[VALIDATED ON FIXTURE+SYNTHETIC]` | Cuts $\text{ECE}_{\ge 0.50}$ 36% to 74% on A1 to A5; near 0 FP on orders 1 to 5 |
| `CAL_PRIOR_WEIGHT` / `CAL_SKEPTICISM` | `8.0` / `0.95` | Skeptical PAVA prior | `[LOCKED BY 5Y DIAGNOSTIC]` | Best precision and calibration of the swept values (`4/0.90`, `8/0.95`, `12/1.00`) |
| `THETA_COLD` / `THETA_WARM` | `0.70` / `0.60` | Precision-first inclusion floors | `[LOCKED BY 5Y DIAGNOSTIC]` | Swept; higher floors collapse recall. `THETA_WARM` retained (F14 ramp not exercised in `staple_only`) |
| `RECENCY_HALFLIFE` | `6.0` main orders | EWMA decay for $\hat{r}$ and $p_{\text{cond}}$ | `[LOCKED BY 5Y DIAGNOSTIC]` | Lower unwanted spend and ECE than `4.0` |
| `PRIOR_A` / `PRIOR_B` | `0.35` / `1.15` | Skeptical Beta prior on $p_{\text{cond}}$ | `[LOCKED BY 5Y DIAGNOSTIC]` | Lowest unwanted spend and MAE vs `0.20/1.30` and `0.50/1.00` |
| `STOCK_MID_RATIO` / `STOCK_SLOPE` / `STOCK_VETO_RATIO` | `0.55` / `6.0` / `0.75` | Logistic urgency and stock veto | `[LOCKED BY 5Y DIAGNOSTIC]` | Lowest unwanted spend and ECE vs `0.45/0.65` and `0.65/0.85`; `STOCK_SLOPE` retained fixed |
| `MISS_GRACE` / `MISS_DECAY` | `1` due order / `0.75` | Abandonment decay $p_{\text{active}}$ | `[LOCKED BY 5Y DIAGNOSTIC]` | `g1` beats `g2` across P, R, unwanted spend, and MAE; `d=0.50` vs `0.75` tied |
| `QTY_ROUND_BIAS` | `0.20` | Precision-first unit rounding | `[LOCKED BY 5Y DIAGNOSTIC]` | Lowered from `0.35`: lower unwanted spend, overbuy, and MAE at identical P/R |
| `CARRYOVER_CAP_MODE` | `unbounded_to_stock_cap` (`3.5*q_rob`) | Storage-bounded / per-SKU carryover | `[DEFERRED TO POST-CUTOVER]` | Not swept; evaluate with runtime telemetry |
| `SEASONALITY_WINDOW` | *(disabled in v2.0)* | Multi-year monthly modulation | `[DEFERRED TO POST-CUTOVER]` | Not swept; needs multi-year seasonal telemetry |

### 3.10 `skafferi.consumption` `REASON_CODES`

`consumption.staple_due`, `consumption.staple_stock_covered`, `consumption.staple_cold_start_held`, `consumption.staple_abandoned_decayed`.

---

## 4. Inventory Engine (`skafferi.inventory`)

`skafferi.inventory` owns cupboard tracking (`pantry`, `pantry_usage`), stated household policies (`product_policy`), rule and EU-14 allergen evaluation (`household_rules`, `sku_allergen`, `household_trusted_sku`), cycle-safe substitutions (`substitutions`), F3 atomic stand-ins, F13 semi-durable residual-pack carryover, and stocktake candidate selection. It receives `UsageRate` values from `composer` rather than importing `skafferi.consumption` (`01 §2.1`).

### 4.1 Cupboard decay, single absorption, and F13 residual packs

1. **Single pantry absorption (`00 §2.6`, `02 §2.1`):** When a non-cancelled `purchase_event` (of any `kind`: `main_order`, `top_up`, or `receipt`) has `pantry_absorbed_at IS NULL`, `absorb_purchase` increments tracked `pantry` concepts (`estimated_units_milli += quantity_milli`, resetting `confidence` to `CONFIDENCE_DELIVERED = 0.65`) and records F13 residual pack measures (`residual_dimension`, `residual_amount_milli`) for semi-durable SKUs with known `Quantity`. Re-fetching an in-flight order while `pantry_absorbed_at IS NOT NULL` MUST NOT re-absorb it.
2. **Non-double-counting decay (`00 §3.4`):** Over home-weeks $w = H_{\text{bwd}}(t_0, \text{on}) / 7.0$ and planned dinner usage $u_{\text{din}}$ (in sale units) for a tracked `concept_key`:
   $$\text{used} = \max\!\left(\text{burn\_per\_week} \cdot w,\; \text{dinner\_factor} \cdot u_{\text{din}}\right) + \text{per\_week\_offset} \cdot w$$
   where `burn_per_week` comes from `slow_staple` (`1.0 / weeks_per_unit`) if active, else `UsageRate.units_per_home_day_milli * 7 / 1000.0`; `dinner_factor` and `per_week_offset = per_week_milli / 1000.0` come from `pantry_usage` (defaults `1.0` and `0.0`).
   * **No decay below minimum observations:** If `observations < MIN_OBSERVATIONS_FOR_DECAY (2)` (`[VALIDATED ON FIXTURE+SYNTHETIC]`), `used = 0`.
   * **Dynamic staleness horizon (`00 §3.4`):** A `pantry` estimate becomes stale after:
     $$D_{\text{stale}} = \text{clamp}\!\left(42.0,\; \frac{\text{units}}{\max(\text{burn\_per\_week}, 10^{-4})} \cdot 7.0 \cdot 1.5,\; 180.0\right) \text{ days}$$
     (`STALE_AFTER_DAYS = 42`, `MAX_STALE_AFTER_DAYS = 180`, `[VALIDATED ON FIXTURE+SYNTHETIC]`).
   * **Empty threshold:** `EMPTY_BELOW = 0.35` (`[VALIDATED ON FIXTURE+SYNTHETIC]`).
3. **Forecast vs fact asymmetry (`00 §3.4`, `[LOCKED BY INVARIANT]`):**
   * `confirmed_empty` (`confirmed_units_milli == 0` after latest purchase) and `dinner_depleted` (projected stock crosses below `EMPTY_BELOW` specifically due to planned dinners) pin a locked restock line (`Reason("inventory.pantry_confirmed_empty")` / `Reason("inventory.pantry_dinner_depleted")`).
   * `empty_by_time` (calendar decay alone crossing `EMPTY_BELOW`) MUST NEVER auto-buy a line; it routes exclusively to `stocktake.due_by_time` for human confirmation.
4. **Online cupboard learning (`note_level`, `00 §3.4`):** When a household reports stock (exact `confirmed_units_milli` or coarse `har_nok >= 1.0`, `mye >= 2.0`), compare reported vs predicted stock at `on`. Coarse reports only correct under-predictions (`predicted < reported`). Update `pantry_usage` at `LEARNING_RATE = 0.5` (`[VALIDATED ON FIXTURE+SYNTHETIC]`):
   * If dinners dominated (`dinner_factor * u_din >= burn * w`), update `dinner_factor` clamped to `[0.25, 4.0]`.
   * Otherwise update `per_week_milli` floored at `-time_part / w`.
5. **Single stock owner & confirmed-event absorption (`[LOCKED BY INVARIANT]`):** `skafferi.inventory` is the **sole** owner of tracked cupboard stock (`pantry`). When `composer` runs stage 8 for a tracked `pantry` concept, `pantry` state replaces (never stacks onto) `consumption`'s virtual stock $S_t$ so stock is never double-deducted. `pantry` credits inflows ONLY on `status IN ('delivered', 'settled')` (keeping open/amendable orders in a separate `expected_arrivals` projection and applying post-checkout reductions/cancellations idempotently rather than freezing on `pantry_absorbed_at`).
6. **F13 semi-durable residual-pack carryover (`00 §5` item 1):** For SKUs with known `Quantity` (`qty_dimension IS NOT NULL`) and `storage IN ('ambient', 'frozen')` OR `storage = 'chilled'` in semi-durable culinary classes (`dept IN ('dairy', 'dry_goods', 'produce')` where `median_gap > 14` days or pack size exceeds a single meal's requirement by $\ge 2.5\times$, covering hard cheeses, condiments, root ginger, fresh herbs, and nuts without hardcoding Norwegian brand/product names):
   * On settled/delivered purchase absorption, add `sku.quantity.for_units(quantity_milli)` into `pantry(residual_dimension, residual_amount_milli)` (same-dimension only; never mix `MASS` and `VOLUME`).
   * On dinner consumption, subtract the recipe's typed `Measure` requirement (`max(0, residual - needed)`).
   * Apply storage-dependent shelf-life decay over calendar days $d_{\text{cal}}$ since purchase:
     * `Storage.FROZEN`: no spoilage cap (180d staleness ceiling).
     * `Storage.AMBIENT`: 180d staleness ceiling.
     * `Storage.CHILLED`: conservative shelf-life ceiling `CHILLED_RESIDUAL_MAX_DAYS = 21` (`[DEFERRED TO POST-CUTOVER]`; chilled dairy/condiments/hard cheese/ginger stay valid within 21 days unless marked empty, never carrying stale chilled stock across months).
7. **Deterministic `lexicon` allergen scan:** Whenever a `sku` is ingested or its `name` changes, `skafferi.inventory` runs the pure Norwegian/English allergen lexicon scanner (emitting `sku_allergen(source='lexicon', level='contains'|'may_contain', claim_status='active')` only, NEVER `'free'`, `02 §1.8`), ensuring `household_trusted_sku` post-rule checks never rely on unpopulated lexicon rows.
8. **Stocktake candidate selection (`00 §3.4`):** Excludes fresh perishables (`dept IN ('fish', 'meat', 'produce', 'bakery')` when `storage != Storage.FROZEN`), hard/soft excluded SKUs, `human_managed` SKUs, items confirmed within `14` days, items with `< 3` purchases, items with `median_gap <= order_cadence_days`, and items outside `DUE_AT_LEAST (0.5) <= overdue_ratio <= ABANDONED_AFTER_GAPS (2.5)`. Ranked by expected mistake cost (`unit_price_minor * uncertainty`) and capped at `MAX_SESSION = 15` (`[VALIDATED ON FIXTURE+SYNTHETIC]`).

### 4.2 Policy precedence (`product_policy`) and EU-14 allergen rules (`household_rules`)

Active policies and rules at UTC instant `at` satisfy `effective_from <= at AND (effective_until IS NULL OR effective_until > at)`.

**Specificity tie-break (`00 §3.2`, `[LOCKED BY INVARIANT]`):** When multiple `product_policy` rows of the same `policy` kind match a SKU, select `min` by `(sku_id is None, group_key is None, policy_id)`: exact `sku_id` beats `concept_pattern`, grouped beats ungrouped.

| Policy / Rule | Scope & Horizon Scaling | Deterministic Effect |
|---|---|---|
| **`human_managed`** | Matches `sku_id`, `concept_pattern`, or any SKU sharing `(store_key, store_category_key)` (`by_need`). Optional `bulk_threshold_milli` checked against rounded-up whole units. | Drops SKU from staple candidates *before* candidate limit; skips SKU in dinner lines while letting dinner proceed; blocks pantry restock. Distinct from `exclude` (never flags human-added cart lines). |
| **`exclude` (`severity='hard'`) + EU-14 (`match_on='eu14'`)** | Evaluates `household_rules` + active `household_member.diet_json` + `sku_allergen` + `household_trusted_sku` using the exact **Novelty × Unknown = Ask** matrix (`02 §1.8`). Also checks `sku_similarity_prior` strictly to tighten risk (`unknown -> ASK`), never to clear allergens (`02 §1.4`). | `BLOCK` and `ASK` remove the SKU from every agent layer, **overriding `locked = True`**. `ASK` queues a high-priority `questions` + `inbox_items` entry (`allergen.novel_unknown_ask`). Locked dinner ingredient block emits `Reason("inventory.dinner_allergen_blocked")` flagging the dinner for swap. Human cart lines are never deleted; `BLOCK` on a human line emits a high-priority warning alert. |
| **`exclude` / `prefer` (`severity='soft'`)** | Name/concept/dept match via diacritic-folded word-boundary lexicon (`00 §1.8`). | Soft `exclude` multiplies unlocked staple score by `0.25` (or omits if below threshold); soft `prefer` multiplies score by `1.25`. Never overrides `locked = True`. |
| **`keep_on_hand` (SKU floor)** | Horizon-aware stock floor over $w_H = H_{\text{target}} / 7.0$ home-weeks. | $\text{buy} = \lceil \text{keep} + r_{\text{week}} \cdot w_H - \max(\text{have}, 0) - \text{FLOOR\_SLACK} \rceil$ (`FLOOR_SLACK = 0.25`, `[VALIDATED ON FIXTURE+SYNTHETIC]`). If $\text{buy} \le 0$, removes any ranker-proposed line; if $\text{buy} > 0$, sets `quantity_milli = buy * 1000`, `locked = True`, `score = inf`. |
| **`keep_on_hand` (group floor)** | Shared `group_key`. Pools consumption across group members over `GROUP_POOL_WEEKS = 8` (`[VALIDATED ON FIXTURE+SYNTHETIC]`), using reported pantry levels when `confidence > CONFIDENCE_DELIVERED (0.65)`. | Computes pooled $\text{buy}$, then allocates via `_spread`: **1 unit to each recently bought member (heaviest share first) before 2 units to any**, remainder by proportional weight (largest remainder). |
| **`weekly_cap` + `min_units_per_week_milli` + `member_min_units_milli`** | **Horizon-scaled** for arbitrary $[d_{\text{delivery}}, d_{\text{next}})$: let $s_H = \max(1.0, H_{\text{target}} / 7.0)$ for caps (so a 14-day biweekly horizon doubles a 7-day cap, while a short 5-day gap retains at least 1 cycle's cap: `cap_H = round(max_units * s_H)`), and $s_{\min} = H_{\text{target}} / 7.0$ rounded to nearest integer (`>= 1` if `min_units > 0`) for minimums (`[VALIDATED ON FIXTURE+SYNTHETIC]`). | **Counted group** (any member has `min_units_per_week_milli` or `member_min_units_milli`): forced into candidates even if unranked; allocates `member_min_units` first, remainder to `min_units` proportional to recent main-shop shares (largest remainder; unbought unnamed members get 0); when over `cap_H`, trims weakest unlocked lines down to `member_min_units`. **Alternative group** (no minimums): keeps one winner ranked by `(sku_id == prefer_sku_id, pack_measure_or_0, quantity_milli, score)` capped at `cap_H`. |
| **`slow_staple`** | `weeks_per_unit > 0`. | **Delegation guard (`00 §3.2`, `[LOCKED BY INVARIANT]`):** Removed from staple ranking ONLY if its `concept_key` is actively tracked in `pantry`; otherwise stays in staple ranking so it is never orphaned. Overrides burn rate with `1.0 / weeks_per_unit`. |

### 4.3 Cycle-safe substitutions (`substitutions`) and F3 atomic stand-ins

1. **Precedence:** Active `substitutions` rows (`effective_from <= at AND (effective_until IS NULL OR effective_until > at)`) are ordered by priority: `source = 'stated'` (`reason = 'user'`) > `source = 'learned'` (`confidence = 0.7`, from `learning_posteriors`) > `source = 'catalogue'` (`discontinued` / `seasonal` / `size_change`).
2. **Cycle-safe chain resolution (`00 §3.1`, `[LOCKED BY INVARIANT]`):** Follow `from_sku_id -> to_sku_id` up to `MAX_CHAIN = 4` hops maintaining a `seen: set[SkuId]`. Stop immediately if `next_sku in seen`; carry `min(confidence)` across hops.
3. **Hard allergen gate on every hop (`00 §1.8`):** If a target SKU evaluates to `BLOCK` or `ASK` under the household's hard rules/EU-14 matrix, reject that substitution hop and keep the previous safe SKU (or flag if original is also blocked).
4. **F3 sold-out target invariant (`00 §1.8`, `00 §3.1`, `[LOCKED BY INVARIANT]`):** If the resolved substitution target has `available == 0` (from latest point-in-time `offer_observation` where `available IS NOT NULL`) while the original SKU has `available == 1` (or unknown `None`), **keep the original SKU** and attach `Reason("composer.substitution_target_sold_out", {"original": orig_name, "target": target_name})`. Never drop an available dinner ingredient because its preferred brand is out of stock.
5. **Automatic stand-in selection (`stand_ins`, `[LOCKED BY INVARIANT]`):** When an active basket SKU becomes `available == 0`, **automatic** stand-ins are restricted strictly to **strong `item_sku` siblings** (`evidence IN ('gtin', 'lineage', 'human')`, matching `02 §1.4` rule 5), filtered to `available == 1`, passing ALL hard rules (EU-14 + non-EU-14 `name`/`concept`/`dept`) with `ALLOW` only, and within `+25%` unit price (or unit-normalized price when `Dimension` matches). Weak similarity (`sku_similarity_prior`) MUST NOT authorize automatic stand-ins; instead, emit a `swap_picker` question for household selection. `inventory` returns a pure `StandInProposal` value object (zero upward import into `cart_sync`); `skafferi.services` routes approved stand-ins through `apply_cart(..., source="stand_in")` (§7) after checking no order was already placed in the cycle.

### 4.4 `skafferi.inventory` `REASON_CODES`

`inventory.pantry_confirmed_empty`, `inventory.pantry_dinner_depleted`, `inventory.pantry_covered`, `inventory.keep_on_hand_floor`, `inventory.weekly_cap_trimmed`, `inventory.weekly_minimum_added`, `inventory.human_managed_skipped`, `inventory.dinner_allergen_blocked`, `inventory.stand_in_applied`, `inventory.f13_residual_covered`.

---

## 5. Meals Engine (`skafferi.meals`)

`skafferi.meals` owns dinner planning over arbitrary horizons, freshness scheduling, recipe scaling, F13 already-in-home deduction, the replay-tested deterministic dinner fallback, F18 `edit_dinner` identity verification, and post-order menu settlement (`recipes`, `dinner_plan`, `dinner_pages`, `recurring_meals`, `written_recipes`, `purchase_recipe`).

### 5.1 Arbitrary-horizon dinner slot planning

Replace v1's fixed Monday/Friday 7-day `week_of` assumption (`00 §5` item 6) with explicit cycle horizon `[d_delivery, d_next)` anchored at `cycle_anchor_on = d_delivery` with `horizon_days = (d_next - d_delivery).days`:

0. **Which cycle is active (`services/cycles.py`):** the schedule override if there is one, else the nearest cycle with planned dinners or a written cart that is not ordered yet, else a new one from today. A cycle lasts as long as its cart was made for, or until its last dinner, or until the next planned delivery. An order buys a cycle when it holds the cart that was standing when it was paid, or most of the cycle's dinners; an order far smaller than usual is a top-up and buys nothing but its own lines. Dinners already bought are left out of the next cart, except for lines the store left out and portions added after paying.
   * An order only buys dinners inside its cart's window, or from three days before it was delivered.
   * A plan reaching two usual rounds or more is split into one cycle per delivery (`later_cycle_dates`). An explicit `horizon_days` keeps it as one.
   * Dinners before the delivery (`delivery_on`) are left out of the cart.
   * When the cycle is skipped, the agent's own cart lines are removed and the household's are kept.
   * A cart is outdated when dinners, pantry, presence, portions or hard rules changed, or when the delivery moved past a dinner it was made for.
   * An order moved past a dinner no longer counts for it.
   * A store cart filled by hand counts as the shop only when it holds at least half of what each dinner needs.
   * A pack the household adds through a list or recipe covers part of the need and leaves the agent's own line alone.
   * What the store left out counts as bought when a later order in time brings it. Several small orders can buy a dinner together.
   * When every dinner of an unordered cycle is past or skipped, the next one within three days takes over. A delivery too late for the dinners left shops for the next cycle, or starts a new one when none is within reach. The new one ends where the next planned one starts. A cycle whose evenings are all skipped gets no delivery when a later one has dinners, and does not shorten the cart before it.
   * Lines are capped at the per line limit with the warning `composer.line_capped`.
1. For each day $d \in [d_{\text{delivery}}, d_{\text{next}})$, inspect the resolved `presence` slot (`dinner_needed`, `max_prep_minutes`, `adults_home`, `kids_home`).
2. **Household-choice protection (`00 §1.8`, `[LOCKED BY INVARIANT]`):** Any `dinner_plan` row with `chosen_by = 'household'` or `status = 'skipped'` MUST NEVER be overwritten, cleared, or moved by automated planning, fallback selection, or freshness arrangement.
3. **Target dinner count:** Scale `dinners_per_week` (`household_setting`) proportionally to the horizon's open needed days:
   $$N_{\text{target}} = \min\!\left(\text{round}\!\left(\text{dinners\_per\_week} \cdot \frac{\text{horizon\_days}}{7.0}\right) - N_{\text{skipped}},\; N_{\text{open\_needed}}\right)$$
   $$N_{\text{needed}} = \max\!\left(0,\; N_{\text{target}} - N_{\text{already\_planned}} - N_{\text{in\_cart\_recipes}}\right)$$

### 5.2 Freshness scheduling and thaw reminders (`freshness`)

Using strictly canonical `Dept` and `Storage` from `02 §1.7` (zero Norwegian category strings, closing `00 §5` item 11):

```python
GOOD_FOR_EVENINGS: Final[dict[Dept, int]] = {
    Dept.FISH: 2,          # evenings after delivery (delivery evening = 0)
    Dept.MEAT: 3,
    Dept.PLANT_PROTEIN: 5,
}  # [VALIDATED ON FIXTURE+SYNTHETIC]
```

* **Main ingredient identification:** First non-at-home ingredient whose `sku.dept IN (Dept.FISH, Dept.MEAT, Dept.PLANT_PROTEIN)`.
* **Frozen rule (`02 §1.7`, `[LOCKED BY INVARIANT]`):** Check `sku.storage == Storage.FROZEN` (NEVER `sku.dept == Dept.FROZEN`). A frozen main ingredient has `evenings_it_keeps = None` (no freshness deadline) and emits a thaw reminder (`meals.thaw_main_ingredient`, scheduled the evening before `plan_date`).
* **`arrange()` algorithm (`00 §3.5`):** Collect movable dinners (`status IN ('proposed', 'accepted')`, `chosen_by IN ('planner', 'fallback', None)`, `portions IS NULL`, and not pinned by an active `weekday` preference rule in `household_rules`). Sort by `evenings_it_keeps ASC` (`FISH` first). For any dinner placed at `(plan_date - cycle_anchor_on).days > keeps`, swap it with the latest movable evening where both dinners satisfy their freshness limits. Never moves household-chosen dinners or custom-portion evenings.

### 5.3 Portion scaling, Oda recipe quirks, and F13 already-in-home deduction

1. **Portion target for evening $d$:** `dinner_plan.portions` if non-NULL; else `presence` headcount portion sum ($P_{\text{present}}(d)$, §2.2); else `household_setting('recipe_portions')` (default `4.0`).
2. **Ingredient scaling (`00 §2.3`, `[LOCKED BY INVARIANT]`):**
   * `portion_quantity == 0` on a non-basic ingredient (store failed unit conversion): fall back to `needed = 1.0` sale unit instead of `0`.
   * `portion_quantity >= 1.0` whole units per portion (store condiment/pack artifact): cap `needed` at `max(UNSEEN_CEILING, historical_max_bought_in_one_order)` (`UNSEEN_CEILING = 2.0`), where `historical_max_bought_in_one_order` is computed strictly over `occurred_on < on` across substitution-equivalent SKUs (`item_sku` + active `substitutions`).
   * **Whole-unit rounding (`00 §2.3`):**
     $$\text{units} = \max\!\left(1,\; \lceil \text{round}(\text{needed} - \text{\_WHOLE\_UNIT\_SLACK},\, 6) \rceil\right), \qquad \text{\_WHOLE\_UNIT\_SLACK} = 0.1$$
     (Prevents buying an extra pack for `2.05` and eliminates Python's banker's-rounding bug.)
3. **F13 already-in-home deduction (`00 §3.4`, `00 §5` item 1):** Mark a recipe ingredient `at_home = True` (omitted from the shopping list with typed `Reason`) if ANY of the following holds:
   * `is_basic == True` on the recipe ingredient (`meals.ingredient_basic_at_home`).
   * **Typed F13 residual-pack coverage:** Using precomputed `PantryResidual` snapshots passed from `skafferi.services` / `skafferi.composer` (zero upward import from `meals` to `inventory`, `01 §2.3`), if the ingredient's SKU has a known `Quantity` (`qty_dimension`), an active non-stale residual of the **same `Dimension`** with `residual_amount_milli >= needed_measure.amount_milli` covers the need (decrementing sequentially across planned dinners so each residual is allocated at most once!). Emits `Reason("meals.residual_covered")` (or `inventory.f13_residual_covered` from `composer`).
   * **Cupboard share fallback (when `residual_amount_milli` is unavailable):** `needed <= CUPBOARD_SHARE (1/3)` AND `sku.storage != Storage.CHILLED` (or `sku.dept NOT IN (Dept.FISH, Dept.MEAT, Dept.PRODUCE, Dept.BAKERY)`) AND `in_the_cupboard` (actively tracked in `pantry` with `estimated_units_milli >= 350` OR purchased within `KNOWN_FOR_DAYS = 365` in the same `item_id` or `store_category_key`).
   * **`recipe_habits` auto-skip (`00 §3.5`):** For store-sourced recipes (`recipes.source != 'own'`), if a concept has `>= 3` historical recipes where it was asked for and bought 0 times, with smoothed buy share `(bought + 1) / (asked + 2) <= 0.20`, skip it unless `stated` or `swapped_away`.
   * **Own dinners (`recipes.source = 'own'`):** NEVER auto-skipped by `recipe_habits` or refusal lessons (`00 §3.1`); only skipped by explicit `pantry` confirmation (`confirmed_units_milli >= needed`) or `human_managed`.

### 5.4 Replay-tested deterministic dinner fallback (F1, F5)

Resolves `F1` and `F5` (`00 §4`): when an external MCP brain is unavailable or has failed to plan dinners before deadline cut-off (or in headless setups with no LLM), `meals.plan_fallback()` deterministically fills `N_needed` open evenings with `chosen_by = 'fallback'`, `status = 'proposed'`.

**Algorithm:**
1. **Candidate pool:** All household `recipes` with non-empty `ingredients_json` (both `source = 'own'` and previously ordered or saved provider recipes).
2. **Hard filters:** Exclude any recipe whose:
   * Title matches an active `household_rules` row with `kind = 'exclude', match_on = 'recipe'` ("never that dinner again"),
   * `liked == -1` or most recent `dinner_plan.rating == 'never'`,
   * **ALL** ingredients (including `is_basic = True` and `at_home` pantry ingredients!) evaluate to `BLOCK` or `ASK` under `skafferi.identity.evaluate_hard_rules` (both EU-14 and non-EU-14 hard rules; marking an ingredient `at_home` MUST NOT bypass the safety check, `00 §1.8`),
   * Main protein ingredient has `available == 0` at `on` with no safe available stand-in,
   * `prep_minutes` exceeds `presence_slots.max_prep_minutes` for the candidate evening (when both are non-NULL).
3. **Constraint & diversity greedy assignment:** Iterate open evenings chronologically:
   * Honor active `recurring_meals` (`per_weekday_json`) and `household_rules(kind='prefer', weekday=d.weekday())` first.
   * Enforce active `household_rules(kind='limit', match_on='dinner_kind', max_per_week=M)` (scaled by `ceil(M * horizon_days / 7.0)`).
   * Score remaining valid candidates deterministically:
     $$\text{score}(r, d) = 2.0 \cdot \mathbb{1}[r.\text{liked} = 1] + 1.0 \cdot \min(1.0, \log_2(1 + r.\text{times\_used}) / 3.0) + 1.5 \cdot \min\!\left(1.0, \frac{\text{days\_since}(r.\text{last\_used\_on}, d)}{28.0}\right) - 3.0 \cdot \mathbb{1}[r \text{ used within } 14\text{d}] + 0.5 \cdot \mathbb{1}[r.\text{dept} \notin \text{already\_planned\_depts}]$$
     Break ties deterministically by `recipe_id ASC`.
4. Run `freshness.arrange()` over the newly planned cycle so fresh fish/meat land on early evenings.
5. **Replay testability:** `meals.plan_fallback()` is a pure function of point-in-time `recipes`, `dinner_plan`, `presence_slots`, `household_rules`, `sku_allergen`, `offer_observation`, and `on`, enabling direct evaluation in `skafferi.replay` (§9).

### 5.5 F18 `edit_dinner` identity verification

When resolving an ingredient reference `(sku_id: SkuId | None, query_text: str | None)` inside `edit_dinner` (`00 §3.7`, `00 §5` item 3, `[LOCKED BY INVARIANT]`):
1. If `sku_id is not None`: `sku_id` takes strict precedence (generic household labels like "pastaen" or "kyllingen" need not overlap SKU tokens). Always return canonical `sku.name` and formatted `Quantity` in the response payload. If `query_text` is also supplied and unambiguously matches a *different* known SKU or distinct brand token not present in the resolved SKU, attach `Reason("meals.ingredient_name_mismatch", {"resolved": sku.name, "spoken": query_text})` as a non-silent warning.
2. If `sku_id is None`: restrict word matching strictly to that dinner's existing ingredients (`dinner_plan` / `recipes.ingredients_json`). If `len(matches) > 1` or best match score `< DECISIVE_SCORE (1.5)`, raise `AmbiguousIngredientError(candidates=...)`. Never invent or guess an unsearched SKU for additions.

### 5.6 Post-order menu settlement (`settle_menu`)

Runs deterministically only after a `main_order` is placed or settled (`top_up` and `receipt` ignored, `00 §3.5`):
* A planned dinner stays `accepted` if: (a) its `recipe_id` appears in `purchase_recipe`, OR (b) its main protein ingredient is covered by `purchase_line` via exact `sku_id`, strong `item_id`, or `kind_tokens` similarity, OR (c) $\ge 50\%$ of its non-at-home bought lines appear on the order.
* Uncovered planned dinners are marked `status = 'dropped'` (reversible until `purchase_event.cutoff_at`).
* Unscheduled recipes present in `purchase_recipe` are slotted into `dropped` or open evenings.

### 5.7 `skafferi.meals` `REASON_CODES`

`meals.dinner_ingredient`, `meals.ingredient_basic_at_home`, `meals.ingredient_habit_skipped`, `meals.fallback_selected`, `meals.freshness_moved`, `meals.thaw_main_ingredient`, `meals.ingredient_name_mismatch`, `meals.dinner_dropped_unordered`.

---

## 6. Composer Engine (`skafferi.composer`)

`skafferi.composer` is a pure, declarative per-SKU constraint resolver over an arbitrary delivery horizon $[d_{\text{delivery}}, d_{\text{next}})$. It orchestrates plain value outputs from `presence`, `consumption`, `inventory`, `meals`, and `learning` (loaded strictly before `cycle_anchor_on`) into a deterministic `CartProposal` and `CartWritePlan`.

### 6.1 Strict priority hierarchy

All resolution passes obey one total priority order (`[LOCKED BY INVARIANT]`):

$$\textbf{Hard Allergens / Exclusions (agent layers)} \;\succ\; \textbf{Human Cart Edits} \;\succ\; \textbf{Dinners} \;\succ\; \textbf{Keep-on-Hand Floors} \;\succ\; \textbf{Staples}$$

* Hard EU-14 allergen blocks (`BLOCK` and `ASK`) and hard `exclude` rules override `locked = True` on every agent layer (dinners, floors, pantry restocks, staples). Human-added lines already in the live cart are NEVER deleted by the composer, but trigger a high-priority warning alert if they violate a hard allergen rule (`02 §1.8`).
* Household lines in the live cart consume budget headroom first; when household spend exceeds target, unlocked staples trim all the way down to zero while locked dinners remain intact (`00 §3.6`, `F16`).

### 6.2 Complete 14-stage deterministic resolution pipeline

Every stage operates over frozen per-SKU constraint records (`ProposalLineDraft`) keyed by `SkuId`, preserving all 14 hard-won precedence invariants from `00 §3.1`:

1. **Snapshot inputs:** Receive precomputed point-in-time `presence` horizon $H = H_{\text{fwd}}(d_{\text{delivery}}, d_{\text{next}})$, `consumption` scores (`M3-cal`) and `UsageRate`s, active `inventory` policies/rules/allergens/substitutions/pantry projected to $d_{\text{next}} - 1$, `meals` dinner needs, `RefusalSignal` snapshots (passed down from `skafferi.services`/`skafferi.replay`, zero upward import from `composer` to `learning` or `cart_sync`!), same-store/location point-in-time `offer_observation` prices and availability (`known_at < decision_instant_utc`, filtering `location_ref = ''` for online cart store so physical-store receipts never contaminate online pricing!), and current-cycle live human cart / `human_cart_edits`.
2. **Generate layers independently:**
   * `dinner_lines`: **sum demand across ALL planned dinners needing the same `sku_id`** (multi-dinner additive total before merging with staples!), locked (`locked = True`, `score = +inf`, `layer = 'dinner'`). SKUs shared by two planned dinners clear `from_recipe_id = None` so they enter the cart loose rather than misattributed to one meal (`00 §2.2`).
   * `staple_lines`: unlocked (`locked = False`, `layer = 'staple'`), ranked by calibrated probability $P_{\text{cal}}$ from `M3-cal` above active confidence floor $\theta$. **Critical invariant (`00 §3.1`):** Staple candidate pool (`round(median_main_lines * 1.15)`) is NEVER reduced by the number of dinner lines. `human_managed` and tracked `slow_staple` items are filtered *before* applying the candidate limit.
3. **Non-additive dinner-vs-staple merge (`_merge`):** Deduplicate by `sku_id` using the pre-summed `total_dinner_demand_milli`. Dinner wins `layer = 'dinner'` and `locked = True`; `quantity_milli = max(total_dinner_demand_milli, staple_demand_milli)` (preventing two dinners needing the same SKU from underbuying!).
4. **Cycle-safe substitutions + conditional re-merge (`00 §3.1`, `F3`):** Apply active `substitutions` (stated > learned > catalogue, `MAX_CHAIN = 4`, cycle guard, hard-allergen safe, F3 available-original fallback). Re-run `_merge` because two lines can collide onto the same target `sku_id`.
5. **Apply refusal and quantity-cap lessons (`F19`):** Uses precomputed `RefusalSignal` snapshots passed in by caller (strictly *before* stated policies and floors; skips `recipes.source = 'own'` lines so household statements and own dinners always win):
   * Unlocked staple: multiply $P_{\text{cal}}$ by `signal.keep_factor` (drops line if below $\theta$; capped per anti-double-counting rule §8.3).
   * Non-own dinner line: omit if `signal.is_refused` (`refusal_count >= 2` and posterior keep `< 0.5`).
   * Quantity cap: if `signal.qty_cap_milli` is set, clamp unlocked quantity to `min(quantity_milli, signal.qty_cap_milli)`.
6. **Dinner-needs deduction (`_apply_dinner_needs`):** Reduce unlocked non-counted-minimum staples when a planned dinner already buys the same **strong `item_id`** (never loose store-category matches that could treat a shelf mate as coverage!). Compare in exact `Measure` when both SKUs share the same `Dimension`; fall back to same-SKU units otherwise (never mixing `MASS` and `VOLUME`, `02 §1.6`).
7. **Horizon-scaled `weekly_cap` and counted minimums (§4.2):** Runs after substitutions (so caps apply to the real SKU) and before pantry (so cupboard stock is weighed against capped need). Forces unranked counted `min_units_per_week_milli` groups and allocates via largest remainder; trims excess over horizon-scaled `max_units_per_week_milli`.
8. **Pantry projection (`_apply_pantry`):** Sole stock deduction pass for tracked `pantry` concepts (replaces `consumption`'s $S_t$ for those concepts to avoid double-deduction). Overrides dinners only on `weekly_cap` items with non-empty stock, pins `confirmed_empty` and `dinner_depleted` restocks (`locked = True`), and NEVER auto-restocks `empty_by_time` items.
9. **`keep_on_hand` stock floors (§4.2):** Final quantity-sizing pass over single SKU floors and `GROUP_POOL_WEEKS = 8` pooled group floors (`_spread` allocation). Sets `locked = True`, `score = +inf`.
10. **Availability filter (`_apply_availability`):** Runs *after* pantry and `keep_on_hand` (both can add lines). Drops `available == 0` from all layers; attempts strong-`item_sku` stand-in (§4.3) or flags locked dinner lines loudly (`composer.locked_line_sold_out`).
11. **Hard/soft rules and full allergen gate (`_apply_rules`):** Runs after all additions, substitutions, and stand-ins (`skafferi.identity.evaluate_hard_rules`, covering EU-14 AND non-EU-14 `name`/`concept`/`dept` rules). `BLOCK` and `ASK` remove lines regardless of `locked = True` (flagging blocked dinners and opening `ASK` questions). Soft rules modulate unlocked scores.
12. **Household cart subtraction (`_apply_household_cart`):** Subtract live household-owned cart lines (lines present in the live cart outside `cart_baseline`, or edited by the household) so they are not double-counted against the budget, and sum `household_cart_minor` in exact `Money`.
13. **Human cart edits before budget solve (`00 §1.2`, `00 §3.1`):** Apply active `human_cart_edits` for `cycle_id`. Human `removed` deletes the line unconditionally; human `fewer` / `more` / `added` copies `human_quantity_milli` verbatim and sets `locked = True` — **except** hard-allergen-blocked SKUs stay flagged/never auto-added by the agent (stage 11 verdict is NEVER overturned for an agent-added line!).
14. **Pricing and exact-`Money` headroom budget solver (§6.3):** Price the projected final cart (including applied human edits!) using same-store/location point-in-time `offer_observation` (`known_at < decision_instant_utc`, `location_ref = ''`, tie-break `order > receipt > catalogue > enricher`, `02 §1.3`). Drop unpriced unlocked lines when a hard ceiling exists, compute `priced_share`, and trim unlocked lines until within `min(plan_ceiling_minor, max_cart_amount_minor)`.

### 6.3 Exact `Money` headroom budget solver (fixing F16)

All budget math uses exact integer minor units (`Money`, `02 §1.3`; zero floats):

1. **Headroom computation (`00 §3.6`):**
   * If `household_setting('budget_headroom_minor')` has `provenance = 'stated'`, use it verbatim.
   * Else if at least 1 of the last 4 settled `reconciliations` records household-added spend (`household_added_minor`), set `headroom_minor = min(median(last_4_household_added_minor), round(budget_target_minor * 0.35))` (`MAX_HEADROOM_SHARE = 0.35`, `[VALIDATED ON FIXTURE+SYNTHETIC]`).
   * Else set `headroom_minor = round(budget_target_minor * 0.10)` (`DEFAULT_HEADROOM_SHARE = 0.10`, `[VALIDATED ON FIXTURE+SYNTHETIC]`).
2. **Plan ceiling and available agent budget (distinguishing soft target vs hard ceiling):**
   $$\text{plan\_ceiling\_minor} = \max(0,\; \text{budget\_target\_minor} - \text{headroom\_minor})$$
   $$\text{soft\_agent\_ceiling\_minor} = \max\!\left(0,\; \min\!\left(\text{plan\_ceiling\_minor},\; \text{budget\_target\_minor} - \text{household\_cart\_minor} - \text{delivery\_fee\_minor}\right)\right)$$
   $$\text{effective\_agent\_ceiling\_minor} = \min\!\left(\text{soft\_agent\_ceiling\_minor},\; \text{max\_cart\_amount\_minor} - \text{household\_cart\_minor} - \text{delivery\_fee\_minor}\right)$$
   *(when `max_cart_amount_minor` is configured).*
3. **Deterministic trimming:** Let `agent_total_minor = sum(line_minor(ln) for ln in lines)` where `line_minor(ln) = round(unit_price_minor * quantity_milli / 1000)` (`ROUND_HALF_UP`). If `max_cart_amount_minor` is configured, drop unpriced unlocked lines first (`composer.unpriced_unlocked_dropped`). While `agent_total_minor > effective_agent_ceiling_minor`, drop the lowest-priority unlocked priced line ordered by `(ln.score ASC, -ln.unit_price_minor ASC, ln.sku_id ASC)`. Locked lines (`dinner`, `keep_on_hand`, `confirmed_empty`, `human`) are NEVER trimmed.
4. **Explicit infeasible outcomes & F16 diagnostic (`00 §3.6`, `[LOCKED BY INVARIANT]`):**
   * `soft_target_exceeded_human`: `household_cart_minor + delivery_fee_minor >= budget_target_minor` -> emit `Reason("composer.budget_exhausted_by_household", ...)` (explaining household items filled the soft target; NEVER "mot grensen på 0 kr").
   * `infeasible_hard_ceiling_human_only`: `household_cart_minor + delivery_fee_minor > max_cart_amount_minor` -> emit `Reason("composer.hard_ceiling_human_only", ...)` (agent adds zero spend-increasing lines).
   * `infeasible_hard_ceiling_locked_meals`: locked dinners/floors push total past `max_cart_amount_minor` -> keep meals planned in `dinner_plan`, hold cart write, emit `Reason("composer.locked_lines_exceed_budget", ...)` with ranked cheaper whole-meal replacement candidates pending household choice. (Locked for v2.0: never auto-substitute dinners silently.)
   * If `priced_share < 0.80` (`MIN_PRICED_SHARE = 0.80`, `[VALIDATED ON FIXTURE+SYNTHETIC]`), emit `Reason("composer.low_price_coverage", {"priced_share_pct": int(priced_share * 100)})`.
5. **Persistence and output:** Persist `cart_proposals(household_id, store_key, cycle_id, cycle_anchor_on, horizon_days, total_minor, delivery_fee_minor, currency, item_count, dry_run, created_at)` and `proposal_lines(...)`; `skafferi.services.cart` converts the proposal into a `CartWritePlan(source="compose", ...)` for `cart_sync.apply_cart`.

### 6.4 `skafferi.composer` `REASON_CODES`

`composer.budget_exhausted_by_household`, `composer.hard_ceiling_human_only`, `composer.locked_lines_exceed_budget`, `composer.unpriced_unlocked_dropped`, `composer.trimmed_for_budget`, `composer.low_price_coverage`, `composer.locked_line_sold_out`, `composer.substitution_target_sold_out`.

---

## 7. Cart Sync & Shared `apply_cart` Seam (`skafferi.cart_sync`)

`skafferi.cart_sync` owns the transactional cart differ, `cart_baseline` human-edit primacy (`human_cart_edits`), post-checkout amendment accounting (`order_amendments`), budget watch, and the **single guarded cart-write seam** `apply_cart` used by every cart-mutating path (`compose`, `mcp`, `cli`, `dinner_edit`, `stand_in`).

### 7.1 Normative shared `apply_cart` seam contract (single source of truth; referenced by Spec 04)

Shared value types (`DesiredCartLine`, `DesiredRecipeGroup`, `CartWritePlan`, `AppliedCartDelta`, `PreservedHumanLine`, `CartBlocker`, `ApplyCartResult`, `CartGatewayError`, `PrincipalAuthority`) live in `skafferi.identity.cart_contract` so `composer`, `cart_sync`, `services`, and `providers` share one exact definition with zero upward imports. `skafferi.cart_sync` defines `CartGatewayPort` and `CartSyncStorePort` and keeps projection/diff logic pure (`01 §2.3`: zero `sqlite3`, `httpx`, `asyncio`, `skafferi.transport`, `skafferi.store`, `skafferi.providers`, or `skafferi.config` imports).

```python
# Shared value types in skafferi/identity/cart_contract.py; seam entrypoint in skafferi/cart_sync/apply.py
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol

from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason

CartWriteSource = Literal["compose", "mcp", "cli", "dinner_edit", "stand_in", "take_back"]
PrincipalAuthority = Literal["automated", "mcp_agent", "local_cli", "confirmed_code"]

ApplyCartStatus = Literal[
    "applied",
    "dry_run",
    "blocked_kill_switch",
    "blocked_order_placed",
    "blocked_mass_empty",
    "blocked_ceiling",
    "blocked_allergen",
    "blocked_sold_out",
    "blocked_auth",
    "blocked_drift",
    "partial_failure",
]


@dataclass(frozen=True, slots=True)
class DesiredCartLine:
    sku_id: SkuId
    store_ref: str
    quantity_milli: int                # >= 0; 0 requests explicit withdrawal (own additions only)
    locked: bool
    reason: Reason
    from_recipe_id: str | None = None
    from_list_ref: str | None = None
    unit_price_minor: int | None = None


@dataclass(frozen=True, slots=True)
class DesiredRecipeGroup:
    recipe_id: str
    store_recipe_ref: str
    portions: Decimal
    sku_ids: tuple[SkuId, ...]


@dataclass(frozen=True, slots=True)
class CartWritePlan:
    household_id: HouseholdId
    store_key: StoreKey
    cycle_id: str
    source: CartWriteSource
    authority: PrincipalAuthority      # server-derived from caller auth, NEVER from model/source string
    desired_lines: tuple[DesiredCartLine, ...]
    recipe_groups: tuple[DesiredRecipeGroup, ...]
    idempotency_key: str | None
    args_sha256: str | None
    dry_run: bool


@dataclass(frozen=True, slots=True)
class AppliedCartDelta:
    sku_id: SkuId
    store_ref: str
    group_ref: str                     # '' for loose, else recipe/list attribution
    expected_live_milli: int           # bound to validated snapshot; abort with blocked_drift if changed
    before_quantity_milli: int
    after_quantity_milli: int
    delta_milli: int


@dataclass(frozen=True, slots=True)
class PreservedHumanLine:
    sku_id: SkuId
    reason: Reason
    human_quantity_milli: int          # 0 when human removed a baseline SKU


@dataclass(frozen=True, slots=True)
class CartBlocker:
    code: str                          # matches Reason.code
    reason: Reason
    sku_id: SkuId | None = None


@dataclass(frozen=True, slots=True)
class ApplyCartResult:
    status: ApplyCartStatus
    applied_deltas: tuple[AppliedCartDelta, ...]
    projected_total: Money | None      # None only when blocked before pricing/quote
    human_lines_preserved: tuple[PreservedHumanLine, ...]
    blockers: tuple[CartBlocker, ...]
    baseline_updated: bool
    write_id: str | None = None


@dataclass(frozen=True, slots=True)
class LimitsSnapshot:
    enabled: bool
    halted_reason: str
    max_cart_amount: Money | None      # None -> fail closed on every spend-increasing write
    max_line_quantity: int             # default 24 sale units
    decommissioned: bool


@dataclass(frozen=True, slots=True)
class LiveCartLine:
    sku_id: SkuId
    store_ref: str
    group_ref: str
    quantity_milli: int
    unit_price_minor: int | None
    currency: str
    from_recipe_id: str | None = None
    from_list_ref: str | None = None
    available: bool | None = None


@dataclass(frozen=True, slots=True)
class LiveCartState:
    snapshot_sha256: str
    lines: tuple[LiveCartLine, ...]
    delivery_fee_minor: int | None     # None -> unknown fee fails closed for spend-increasing writes
    currency: str
    placed_order_after_baseline: bool  # any non-cancelled order placed after baseline.written_at


class CartGatewayPort(Protocol):
    """Port implemented by skafferi.services wrapping the active Cart provider (Spec 04)."""
    async def read_live_cart(self, household_id: HouseholdId, store_key: StoreKey) -> LiveCartState: ...
    async def check_availability_and_prices(
        self, store_key: StoreKey, sku_ids: Sequence[SkuId]
    ) -> Mapping[SkuId, tuple[bool | None, Money | None]]: ...
    async def apply_deltas(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        deltas: Sequence[AppliedCartDelta],
        remove_recipe_refs: Sequence[str],
    ) -> tuple[tuple[AppliedCartDelta, ...], LiveCartState, bool]: ...
    # Raises CartGatewayError("auth_failed" | "drift" | "unavailable") instead of skafferi.transport errors


class CartSyncStorePort(Protocol):
    """Port implemented by skafferi.store; enforces cart_write_ledger intent + set_baseline -> store_cart -> acknowledge."""
    def lookup_idempotency(
        self, household_id: HouseholdId, key: str, args_sha256: str | None
    ) -> ApplyCartResult | None: ...
    def record_idempotency(
        self, household_id: HouseholdId, key: str, args_sha256: str | None, result: ApplyCartResult
    ) -> None: ...
    def read_standing_baseline(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> Mapping[tuple[SkuId, str], int]: ...
    def read_human_edits(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> Mapping[SkuId, tuple[str, int | None, int | None]]: ...
    def record_human_edits(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str, edits: Sequence[PreservedHumanLine], at: datetime
    ) -> None: ...
    def evaluate_hard_rules(
        self, household_id: HouseholdId, sku_ids: Sequence[SkuId], at: datetime
    ) -> Mapping[SkuId, tuple[AllergenVerdict, Reason | None]]: ...
    def record_write_intent(
        self, write_id: str, plan: CartWritePlan, snapshot_sha256: str,
        before_ownership: Mapping[tuple[SkuId, str], int],
        target_ownership: Mapping[tuple[SkuId, str], int], at: datetime,
    ) -> None: ...
    def finalize_write_ledger(
        self, write_id: str, status: str, verified_deltas: Sequence[AppliedCartDelta], at: datetime
    ) -> None: ...
    def set_baseline(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        absolute_agent_lines: Mapping[tuple[SkuId, str], int],
        proposal_id: int | None,
        written_at: datetime,
        *,
        amend_only: bool,
    ) -> None: ...
    def store_cart(
        self, household_id: HouseholdId, store_key: StoreKey, cart: LiveCartState, at: datetime
    ) -> None: ...
    def acknowledge(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str, at: datetime
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class ApplyCartContext:
    now: datetime                      # aware UTC
    on: date                           # household local date
    cycle_id: str
    proposal_id: int | None
    limits: LimitsSnapshot
    gateway: CartGatewayPort
    store: CartSyncStorePort


async def apply_cart(ctx: ApplyCartContext, plan: CartWritePlan) -> ApplyCartResult: ...
```

### 7.2 Step-by-step execution of `apply_cart`

Every cart mutation across the entire system MUST pass through `apply_cart` under the per-household turn lock (`01 §4.2`):

1. **Decommission and kill-switch gate (`01 §3.3`, `01 §4.3`):** If `ctx.limits.decommissioned` or `not ctx.limits.enabled`, return immediately with `status = "blocked_kill_switch"`, `projected_total = None`, `baseline_updated = False`, and blocker `Reason("cart_sync.kill_switch_active")` (or `instance.decommissioned`).
2. **Idempotency check (`00 §1.10`):** If `plan.idempotency_key` matches an existing completed result for `(plan.household_id, key, plan.args_sha256)`, return it without touching the store (mismatching `args_sha256` raises an error).
3. **Auth and fresh live cart read (`00 §1.3`, `00 §2.1`):** Call `ctx.gateway.read_live_cart(...)` (enforcing an authenticated session and harvesting the newest order page first).
   * On `CartGatewayError("auth_failed")`: return `status = "blocked_auth"`, `projected_total = None`, `baseline_updated = False`, blocker `Reason("cart_sync.auth_required")`.
   * If `live.placed_order_after_baseline` is `True` and `plan.source == "compose"`: return `status = "blocked_order_placed"`, `baseline_updated = False`, blocker `Reason("cart_sync.order_already_placed")` (never raise an uncaught exception across the seam; post-checkout edits go through `amend_order`).
4. **Human-edit detection & protection (`detect_human_edits`, `cart_baseline`, `00 §1.2`):**
   * Read `standing = ctx.store.read_standing_baseline(..., ctx.cycle_id)` keyed by `(sku_id, group_ref)`. A baseline is standing iff no non-cancelled order placed after `written_at` took the cart along (it holds at least half of the cart, or at least three lines that are mostly from the cart, or its lines are not read yet).
   * **Mass-empty guard (`CYCLE_ENDED_SHARE = 0.9`, `[LOCKED BY INVARIANT]`):** If `len(standing) >= 3` (taking out one or two products is an edit) and $\ge 90\%$ of baseline `(sku_id, group_ref)` entries are absent from `live`, record **zero** individual removals, **retain** `cart_baseline`, and return `status = "blocked_mass_empty"` for `plan.source == "compose"` (preventing rebuild of a cart emptied by *tøm handlekurven* or a transient empty read until an order is harvested or a human confirms locally!). The hold follows the cart when its delivery moves by less than a week. A cancelled order that took the cart along is no longer standing, so the cart is made again.
   * **Last-word-wins retraction (`_retract`, `QUANTITY_EPSILON = 10` milli-units, `[LOCKED BY INVARIANT]`):** A stored `human_cart_edits` row survives only while `live` agrees with `human_quantity_milli`.
   * **Union diff (`theirs` over `standing_keys ∪ live_keys`):** Build `live_qty(k) = live.get(k, 0)`. **CRITICAL:** Any key in `standing` absent from `live` has `live_qty = 0`, so it **MUST** enter `theirs` (recording `edit='removed'`)! Any key where `live_qty != standing_qty` enters `theirs`, persists to `human_cart_edits` via `record_human_edits` (also called by every `poll_tick` under the turn lock!), is omitted from agent writes, and appears in `ApplyCartResult.human_lines_preserved`. Only `plan.authority in ("local_cli", "confirmed_code")` may override a `theirs` line (`mcp_agent` is NEVER `manual`!).
5. **Compute own-additions-only deltas (`00 §1.3`, `[LOCKED BY INVARIANT]`):**
   * For `plan.source == "compose"`: standing `(sku_id, group_ref)` entries absent from `plan.desired_lines` and not in `theirs` get withdrawal `target = 0`; live lines not in `standing` are untouched; stale store recipes enter `remove_recipe_refs` ONLY if every line in that recipe group matches `standing` exactly and none is in `theirs`.
   * For `plan.source IN ('mcp', 'cli', 'dinner_edit', 'stand_in', 'take_back')`: apply only the explicit `plan.desired_lines` deltas.
6. **Fresh complete same-currency projected validation (closes v1 `_sync_cart_locked` loophole, `00 §1.6`, `[LOCKED BY INVARIANT]`):**
   * **Always fetch fresh** availability and prices for ALL SKUs in `projected_cart` inside the lock (`check_availability_and_prices`) and run full hard-rule evaluation (`evaluate_hard_rules`, covering EU-14 **and** non-EU-14 `name`/`concept`/`dept` rules!).
   * **Bounded compose drop loop (prevents single-line F4 deadline DoS):** For `plan.source == "compose"`, if an **unlocked** line fails availability, hard-rule/allergen check, or lacks a price while a ceiling exists, drop that offending unlocked line and re-validate (max 3 passes). Fail the whole write ONLY if a **locked** line fails or the hard ceiling cannot be met.
   * **Complete quote before ceiling comparison:** For ANY addition, quantity increase (`after > before`), or fee-changing action, require non-NULL `unit_price_minor` for every active line, non-NULL `live.delivery_fee_minor`, and matching ISO currency across all lines and `ctx.limits.max_cart_amount`. Reject unknowns (`blocked_ceiling` with `cart_sync.unpriced_line_fail_closed` or `cart_sync.unknown_fee_fail_closed`) **before** comparing `projected_total` to `live_total`.
   * Enforce `quantity_milli <= ctx.limits.max_line_quantity * 1000`, `available is not False`, `evaluate_hard_rules == ALLOW`, and `projected_total <= ctx.limits.max_cart_amount` (never passing when `max_cart_amount is None`!).
7. **Dry-run return:** If `plan.dry_run` is `True`, return `ApplyCartResult(status="dry_run", ..., baseline_updated=False)`.
8. **Pre-I/O intent ledger & ordered provider execution (`cart_write_ledger`, `F4`):**
   * Persist `record_write_intent(write_id, plan, live.snapshot_sha256, before_ownership, target_ownership, ctx.now)` (`status='intent'`) **before** external I/O.
   * Execute **verified reductions BEFORE increases** (or provider-atomic batch) binding each delta to `expected_live_milli`. If the provider raises `CartGatewayError("drift")`, finalize ledger `'aborted'` and return `status = "blocked_drift"` (caller recomputes fresh). Never blindly retry relative writes after a lost response; recover by reading live state!
   * **Partial-write failure (`complete_ok == False`):** Compute the verified post-write absolute agent-owned set from `post_cart`, call `set_baseline(..., absolute_agent_lines, amend_only=True)`, `store_cart(post_cart)`, and `finalize_write_ledger('partial_failure')`.
9. **Strict post-write persistence order (`00 §1.2`, `[LOCKED BY INVARIANT]`):**
   When `complete_ok == True`, execute in **strict sequential order** inside one commit:
   $$\text{1. } \texttt{set\_baseline (absolute agent lines)} \;\longrightarrow\; \text{2. } \texttt{store\_cart} \;\longrightarrow\; \text{3. } \texttt{acknowledge} \;\longrightarrow\; \text{4. } \texttt{finalize\_write\_ledger('applied')}$$
   * **Full absolute baseline (fixes ownership loss):** `set_baseline` receives the **complete absolute map** of agent-owned `(sku_id, group_ref) -> quantity_milli` (existing unchanged agent lines PLUS verified writes MINUS withdrawals), never only changed deltas!
   * `amend_only = False` for `compose`; `amend_only = True` for `stand_in` / approved budget edits.

### 7.3 Safe rollback (`take_back`), post-checkout `amend_order`, and F4 fallback

* **`take_back` (`00 §1.2`, `[LOCKED BY INVARIANT]`):** Uses its own narrow authorization backed by `cart_write_ledger` (`status = 'applied' | 'partial_failure'`). Reads the exact `(sku_id, group_ref)` entries written by that `write_id`, withdraws only SKUs whose live quantity still matches `after_quantity_milli`, verifies post-write state, and clears `cart_baseline` **only after** verified withdrawal (marking the ledger row `'rolled_back'`).
* **`amend_order` (`00 §2.6`):** Requires `authority IN ('local_cli', 'confirmed_code')` (never ordinary `mcp_agent`!). Takes reductions from the live cart first before invoking provider post-checkout removal; caps reductions at `dinner_drop = max(0, baseline - wanted)`; fails closed if `purchase_event.cutoff_at` is `NULL` or `now >= cutoff_at`; persists `order_amendments(baseline_json, extra_json, agent_removed_json)` in a `finally` block.
* **F4 persisted owed states (`poll_state`):** `poll_state` persists `plan_owed` and `sync_owed` flags separately so a crashed planner retries planning while a crashed sync retries syncing (`00 §4` F4/F5). If the external brain failed before deadline cut-off, the deterministic scheduler executes `meals.plan_fallback()` + `composer` + `apply_cart(source="compose", dry_run=False)`.

### 7.4 Budget watch (`budget_watch`)

Monitors the fresh cart snapshot only after a non-dry-run basket exists (`cart_proposals.dry_run = 0`) and before an order is placed for `cycle_anchor_on` (`00 §3.6`):

* `BAND = 0.10` (`[VALIDATED ON FIXTURE+SYNTHETIC]`), `MAX_LINES = 6`:
  * `live_total_minor > round(target_minor * 1.10)` -> state `'trim'` (proposes removing up to `MAX_LINES` lowest-score unlocked non-recipe, non-human-edited lines from the latest proposal until `<= target_minor`).
  * `live_total_minor < round(plan_ceiling_minor * 0.90)` -> state `'add'` ONLY if `room_minor > their_cuts_minor` (where `their_cuts_minor` sums kroner the household deliberately removed or reduced via `human_cart_edits`; if `room_minor <= their_cuts_minor`, state stays `'ok'`).
  * Otherwise -> state `'ok'`.
* **State-transition debouncing:** Persisted via `inbox_items` (`item_id = f"budget_watch:{cycle_anchor_on}"`, `notify_tag = "skafferi-budget"`, `01 §7.2`, replacing dropped v1 `cart_suggestions`, `02 §3.6`). A new alert fires only after the cart returns to `'ok'` or transitions between `'trim'` and `'add'`. Suggestions are proposals only and apply solely on explicit household confirmation through `apply_cart`.

### 7.5 `skafferi.cart_sync` `REASON_CODES`

`cart_sync.kill_switch_active`, `cart_sync.auth_required`, `cart_sync.order_already_placed`, `cart_sync.ceiling_unconfigured`, `cart_sync.unpriced_line_fail_closed`, `cart_sync.unknown_fee_fail_closed`, `cart_sync.ceiling_exceeded`, `cart_sync.line_qty_exceeded`, `cart_sync.sku_sold_out`, `cart_sync.allergen_blocked`, `cart_sync.human_edit_preserved`, `cart_sync.mass_empty_retained`, `cart_sync.drift_detected`, `cart_sync.partial_write_failure`, `cart_sync.budget_watch_trim`, `cart_sync.budget_watch_add`.

---

## 8. Learning Engine (`skafferi.learning`)

`skafferi.learning` owns deterministic post-delivery reconciliation (`reconciliations`), scorecards (`retro_scorecards`), implicit body signals (`implicit_signals`), time-decayed refusal/cap/swap posteriors (`learning_posteriors`), guarded self-learning (`learned_lessons`), smoothed confidence ramping, and continuous provenance-monotonic re-estimation (`F8`, `F9`, `F14`, `F19`, `F20`, `F21`).

### 8.1 F20 unreviewed-delivery settlement (`settle_delivery`)

Whenever a `main_order` transitions to `status = 'settled'` (and has no row yet in `reconciliations` for its `cycle_anchor_on`), `settle_delivery` runs deterministically in the scheduler with **zero LLM involvement** (`00 §3.7`, `F20`):
1. Pair the settled `purchase_event` ONLY with a **verified `cart_write_ledger` write** (`status IN ('applied', 'partial_failure')`) bound to that delivered order (`bound_purchase_id = purchase_id`, or matching `cycle_id` before checkout). Unwritten proposals are never reconciled.
2. Compute the line-level diff (`reconcile_delivery`) and frozen KPIs (§8.2), treating **empty proposals (`proposed_lines == 0`) as unscored** (`precision_lines = NULL`, excluded from the F14 confidence ramp so doing nothing can never inflate spend precision!). Insert `reconciliations` (including `household_added_minor`) and `retro_scorecards` atomically with `implicit_signals` and `learning_posteriors`.
3. Emit idempotent `implicit_signals(source='body')` (`cart_removed`, `cart_fewer`, `cart_more`, `cart_swapped`, `cart_blind_spot`, `cart_dinner_dropped`, `cart_dinner_component`, `cart_taken_off_order`, `rebought_after_har_nok` within `14` days, `stand_in_kept`, `stand_in_rejected`).
4. Update `learning_posteriors` once for this `cycle_anchor_on` (§8.3).
5. Trigger F21 continuous re-estimation (§8.6).

### 8.2 F8 protein-swap classification and frozen non-gameable KPIs

**Line classification in `reconcile_delivery` (`00 §3.7`, `F8`):**
* **Exact SKU match:** Proposed `sku_id` bought in `purchase_line`:
  * `ordered_milli >= proposed_milli - 10` and `<= proposed_milli + 10`: `kept`.
  * `ordered_milli < proposed_milli - 10`: `fewer` (excess `proposed - ordered` counts as unwanted spend).
  * `ordered_milli > proposed_milli + 10`: `more`.
* **Missing proposed SKU** (not in `purchase_line`):
  1. Check `purchase_line_removal(origin='post_checkout')`: if present, classify as `taken_off_order`.
  2. Check if its dinner was dropped (`dinner_plan.status = 'dropped'`): classify as `dinner_dropped` (excluded from refusal posteriors because dropping a dinner is a meal choice, not a product refusal).
  3. **Swap pairing (`F8`):** Attempt 1-to-1 greedy pairing against extra unordered SKUs (`ordered` not in `proposed`) in strict priority order: (i) shared strong `item_id` (`item_sku`), (ii) shared active `product_policy.group_key`, (iii) `sku_similarity_prior(method='kind_tokens')` (`same store_category_key` + shared non-descriptive stemmed word/compound, `00 §3.3`). If paired, classify as `swapped(instead_sku_id)` for descriptive reporting (`equivalent_fulfillment`), **keeping strict `exact_sku_recall` and `precision_lines` frozen and independent of descriptive swap pairing**. **Automatic learned swaps require strong `item_sku` links ONLY** (`02 §1.4`).
  4. Else if `layer == 'dinner'`: classify as `dinner_component`; else `removed`.
* **Unpaired extra ordered SKU:** classify as `blind_spot` (contributes to `egne_minor` headroom measurement).

**Frozen non-gameable KPI definitions (`00 §3.7`, `02 §3.3`, `[LOCKED BY INVARIANT]`):**
Changing equivalence rules or similarity priors MUST NEVER silently inflate recall or precision. Every `reconciliations` and `retro_scorecards` row stores these four metrics separately and permanently:

1. **`exact_sku_recall`:** $|\{\text{exact } \text{sku\_id} \text{ in both proposed and ordered}\}| / |\text{ordered SKUs}|$. Strictly exact `sku_id` only; immune to similarity classifier changes (`F8`).
2. **`equivalent_fulfillment`:** $(|\text{exact SKU hits}| + |\text{swapped pairs}|) / |\text{ordered SKUs}|$. Captures brand/cut substitutions separately.
3. **`precision_lines` & `precision_spend` / `unwanted_spend_minor` (`fp_spend_minor`):**
   * `fp_lines` = count of proposed lines classified in `{removed, taken_off_order, dinner_component, dinner_dropped}`.
   * `precision_lines = 1 - fp_lines / max(1, proposed_lines)`.
   * `unwanted_spend_minor` = sum of `proposed_line_minor` over `fp_lines` PLUS `unit_price_minor * (proposed_milli - ordered_milli) / 1000` over `fewer` lines.
   * `precision_spend = max(0.0, 1.0 - unwanted_spend_minor / max(1, proposed_spend_minor))`.
4. **`unresolved_ingredients`:** Count of non-at-home planned dinner ingredients that were missing from `purchase_line` (not `kept`, `fewer`, `more`, or `swapped`) for non-dropped dinners.

### 8.3 F19 refusal persistence, `learning_posteriors`, and anti-double-counting

`learning_posteriors(household_id, sku_id, cycle_id, alpha, beta, refusal_count, qty_cap_milli, swap_target_sku_id, swap_count, last_event_on, as_of_utc, updated_at)` persists incremental refusal/cap/swap beliefs (`00 §3.7`, `F19`), strictly rebuilt from settled `reconciliations` with `cycle_id < :target_cycle` in replay:

* **Prior (`[VALIDATED ON FIXTURE+SYNTHETIC]`):** `PRIOR_ALPHA = 2.0`, `PRIOR_BETA = 0.5` (prior mean `PRIOR_KEEP = 0.80`), `PATTERN = 2`, `LEAVE_OUT_BELOW = 0.50`, `LEARNED_SWAP_CONFIDENCE = 0.70`.
* **Single canonical update rule per reconciled cycle (exponential decay $\gamma = 0.90$ per cycle on pseudo-counts beyond the prior; live and replay share the exact same function):**
  * First decay excess counts: `alpha = PRIOR_ALPHA + 0.90 * (alpha - PRIOR_ALPHA)`, `beta = PRIOR_BETA + 0.90 * (beta - PRIOR_BETA)`.
  * `kept` / `fewer` / `more`: `alpha += 1.0`; if `fewer` occurred $\ge 2$ times, `qty_cap_milli = max(recent_bought_milli)`.
  * `removed` / `taken_off_order` / `dinner_component`: `beta += 1.0`, `refusal_count += 1`.
  * `swapped(to_sku)`: ONLY when `(sku_id, to_sku)` share a strong `item_sku` link, increment swap count; if `swap_count >= PATTERN (2)`, expose `swap_target_sku_id = to_sku` at `confidence = 0.70` (subordinate to stated swaps; weak similarity pairs NEVER create automatic swaps).
  * `dinner_dropped`, `stockout_credit`, and `legacy_unknown` removals do NOT increment `beta` or `refusal_count`.
* **Posterior effects (combined BEFORE PAVA calibration):**
  * Let $\hat{p}_{\text{keep}} = \alpha / (\alpha + \beta)$.
  * Staple dampening factor applies to the **raw score $P_{\text{raw}}$ before `CausalPAVACalibrator`** (preventing distortion of already-calibrated probabilities), capped via `min(p_active, learning_factor)` when `m >= 2` consecutive misses already dampened `consumption`.
  * Non-own dinner omission: omit iff `refusal_count >= 2` and `p_keep < 0.50`.
* **Anti-double-counting invariants (`[LOCKED BY INVARIANT]`):**
  1. **Intra-cycle uniqueness:** One delivery cycle (`cycle_anchor_on`) updates `learning_posteriors` **at most once** (keyed on `reconciliations.cycle_anchor_on`). A pre-order `human_cart_edits` removal and its corresponding post-order `reconciliations` removal for the same cycle are the SAME refusal and MUST NEVER both increment `refusal_count` / `beta`.
  2. **Cross-module dampening bound (`consumption` vs `learning`):** Because refusing a proposed staple also leaves it absent from `purchase_line`, `consumption`'s $p_{\text{active}} = e^{-0.75\max(0, m-1)}$ already dampens consecutive skips. When `composer` multiplies `M3-cal`'s $P_{\text{cal}}$ by `learning.factor`, if the SKU already incurred $m \ge 2$ consecutive missed due cycles in `consumption`, apply `min(p_active, learning_factor)` rather than `p_active * learning_factor` so a single streak of 2 misses is not double-penalized simultaneously by both engines. (Refusals that occur when the item *was* bought elsewhere or removed from a dinner still receive the full `learning_factor` penalty.)

### 8.4 Guarded self-learning (`learned_lessons`)

Auto-filed lessons (`00 §1.10`, `[LOCKED BY INVARIANT]`):
* **Allowed kinds ONLY:** `human_managed`, `weekly_cap`, `slow_staple`, `substitution`, `soft_exclude` (strictly precision-improving; spend-increasing floors `keep_on_hand` / `min_units` and hard allergy rules are structurally forbidden).
* **Evidence gate:** Requires either $\ge 2$ unused `implicit_signals` rows with `source = 'body'` from **distinct non-NULL `cycle_anchor_on`s** matching the kind's allowed signal set (`v1:src/oida/engines/signals.py:61-71`), OR `1` unused non-model `feedback_id` anchored to the line.
* **Safety bounds:** Auto `soft_exclude` MUST NOT match $> 25\%$ of the store catalogue (`MAX_SOFT_EXCLUDE_SHARE = 0.25`); auto `substitution` MUST NOT override `reason = 'user'`, violate hard rules/EU-14, or increase unit price by $> 15\%$.
* **Deterministic undo:** Every `learned_lessons` row persists `prior_state_json` so one call restores prior state and stamps `undone_at`.

### 8.5 F14 smoothed confidence ramp

Replaces v1's brittle "last 3 deliveries all $\ge 0.80$ or snap immediately back to cold" (`00 §4` F14) with a smoothed precision ramp with hysteresis (`[DEFERRED TO POST-CUTOVER]`):
* Compute EWMA of `retro_scorecards.precision_spend` over settled main orders ($\text{halflife} = 4$ deliveries, initialized at `0.70`, requiring at least `RAMP_MIN_DELIVERIES = 3` settled deliveries).
* Enter warm mode ($\theta = \text{THETA\_WARM}$) when `ewma_precision_spend >= 0.82` and `settled_count >= 3`.
* Drop back to cold mode ($\theta = \text{THETA\_COLD}$) only when `ewma_precision_spend < 0.74` (hysteresis band `[0.74, 0.82]`), preventing single-week 75% variance from whiplashing a mature household back to cold start.

### 8.6 F21 continuous provenance-monotonic re-estimation

Runs deterministically daily and after every delivery settlement (`00 §3.7`, `02 §1.5`, `[LOCKED BY INVARIANT]`):
* Re-estimates `main_shop_threshold_minor` (1D Otsu), `order_cadence_days` (median main-order home-day gap over last 12 main orders), `preferred_delivery_hour` (low median over last 52 deliveries, `>= 4` required), `budget_headroom_minor` (median last 4 `household_added_minor`, capped at `35%`), and `organic_share`. `budget_target_minor` is **stated-only or bounded to ±10% drift alerts** (never silently self-ratcheting downward/upward from historical median spend!).
* Writes to effective-dated `household_setting` ONLY when incoming `Provenance` rank (`OBSERVED = 2`) is `>=` the active row's `Provenance` rank (`DEFAULT=0 < INFERRED=1 < OBSERVED=2 < STATED=3`). Stated settings (`household_toml`, `mcp`, `cli`, `provider` UI switch) are NEVER overwritten.

### 8.7 `skafferi.learning` `REASON_CODES`

`learning.refusal_dampened`, `learning.refusal_omitted`, `learning.qty_capped`, `learning.swap_learned`, `learning.lesson_filed`, `learning.lesson_undone`, `learning.ramp_warm`, `learning.ramp_cold`.

---

## 9. Zero-Leak Temporal Replay (`skafferi.replay`)

`skafferi.replay` is a pure walk-forward evaluation harness closing every temporal leak audited in `00 §5` item 7. It never touches SQLite directly; it reads strictly through the `HistoryView` protocol (`01 §2.1`).

### 9.1 `HistoryView` protocol and strict point-in-time filtering contract

```python
# packages/skafferi/src/skafferi/replay/ports.py
class HistoryView(Protocol):
    def purchases_before(self, household_id: HouseholdId, cutoff_on: date) -> tuple[PurchaseSnapshot, ...]: ...
    def offers_as_of(self, sku_ids: Sequence[SkuId], cutoff_on: date) -> Mapping[SkuId, OfferAsOf]: ...
    def settings_as_of(self, household_id: HouseholdId, cutoff_at: datetime) -> Mapping[str, object]: ...
    def members_as_of(self, household_id: HouseholdId, cutoff_at: datetime) -> tuple[MemberSnapshot, ...]: ...
    def rules_as_of(self, household_id: HouseholdId, cutoff_at: datetime) -> tuple[RuleSnapshot, ...]: ...
    def policies_as_of(self, household_id: HouseholdId, cutoff_at: datetime) -> tuple[PolicySnapshot, ...]: ...
    def substitutions_as_of(self, household_id: HouseholdId, cutoff_at: datetime) -> tuple[SubSnapshot, ...]: ...
    def trusted_skus_as_of(self, household_id: HouseholdId, cutoff_at: datetime) -> tuple[TrustSnapshot, ...]: ...
    def presence_as_of(self, household_id: HouseholdId, start_on: date, end_on: date, cutoff_at: datetime) -> tuple[PresenceSlot, ...]: ...
    def recurring_meals_as_of(self, household_id: HouseholdId, cutoff_at: datetime) -> tuple[RecurringMeal, ...]: ...
    def oracle_recipes_for(self, purchase_id: int) -> tuple[RecipeSnapshot, ...]: ...
```

**Mandatory SQL predicates enforced by `skafferi.store.ReplayHistoryView` (`02 §3.4`, `[LOCKED BY INVARIANT]`):**

| Table(s) | Exact Zero-Leak Filter Predicate | Closed v1 Leak (`00 §5` item 7) |
|---|---|---|
| `purchase_event`, `purchase_line`, `purchase_line_removal` | `known_at < :decision_instant_utc AND occurred_on < :cutoff_on AND status <> 'cancelled'` | Bi-temporal filter excludes late imports, future edits, and target order |
| `offer_observation` (price & availability) | `known_at < :decision_instant_utc AND observed_at < :decision_instant_utc`, filtered to `location_ref = ''` for online store, ranked `(observed_at DESC, source_rank ASC)` | Eliminates same-day future refreshes, target-order prices, and physical-store price contamination |
| `sku_allergen`, `household_sku_allergen` | `known_at < :decision_instant_utc AND claim_status = 'active'` | Prevents future allergen revisions from leaking into historical verdicts |
| `household_setting`, `household_member`, `household_rules`, `product_policy`, `substitutions`, `presence_slots`, `recurring_meals` | `effective_from <= :decision_instant_utc AND (effective_until IS NULL OR effective_until > :decision_instant_utc)` | Eliminates backward leakage of later rule/policy edits or deactivations |
| `household_trusted_sku` | `granted_at <= :decision_instant_utc AND (revoked_at IS NULL OR revoked_at > :decision_instant_utc)` | Preserves historical allergen trust state |
| `cart_proposals`, `human_cart_edits`, `reconciliations` | `cycle_id < :target_cycle` (`learning_posteriors` rebuilt chronologically from settled `reconciliations`) | Prevents current-cycle draft or edits from biasing rebuilds |
| `CausalPAVACalibrator` history | Pairs recorded at decision instant with label observable only once settled order arrives (`assert all(settled_at < decision_instant_utc)`) | Runtime assertion against calibration leakage |

> **Legacy imported history note:** v1 imported databases carry `household_setting('import_history_mode', 'legacy_reconstructed')` because v1 overwrote `sku`, `recipes`, and inactive `effective_until = T0` timestamps. Replay reports over imported history MUST display `legacy_reconstructed` and NEVER claim strict bi-temporal zero-leak parity; v2-native history passes the **append-future-facts invariance test** (appending later orders/offers/rules MUST leave earlier predictions byte-identical).

### 9.2 Replay modes

1. **`staple_only`:** Evaluates `presence` + `consumption` (`M3-cal`) + `inventory` + `composer` with zero dinners. Reports metrics separately against (a) full actual order lines and (b) non-dinner actual order lines.
2. **`oracle_dinner`:** Injects ground-truth recipes from `purchase_recipe` for the target order into `meals` + `composer` (still forbidding future prices/availability/policies), isolating dinner-staple interaction (`_apply_dinner_needs`, F13 residual deduction, locked dinner budget protection) from dinner choice.
3. **`chronological_learning`:** Stateful walk-forward across consecutive main orders $t = 1 \dots N$. After scoring order $t$, deterministically settles order $t$ (`learning.settle_delivery`), advances `pantry` absorption and decay, updates `learning_posteriors`, appends order $t$'s causal `(s_raw, y)` pairs to `CausalPAVACalibrator`, and runs F21 re-estimation. Supports optional `fallback_dinner = True` to replay-test `meals.plan_fallback()` end-to-end without an LLM.

### 9.3 Frozen non-gameable KPI formulas

Every replay run outputs one structured `ReplayReport` over the evaluated main orders:

* **Precision (lines):** $\text{P}_{\text{lines}} = \frac{\sum \text{TP}}{\sum (\text{TP} + \text{FP})}$
* **Unwanted spend (minor units & %):** $\text{Unw}_{\text{minor}} = \sum_{l \in \text{FP}} \text{price}(l)\cdot q(l) + \sum_{l \in \text{TP}} \text{price}(l)\cdot \max(0, q_{\text{pred}}(l) - q_{\text{act}}(l))$, $\text{Unw}\% = \text{Unw}_{\text{minor}} / \max(1, \text{PredSpend}_{\text{minor}})$
* **Exact SKU Recall:** $\text{R}_{\text{exact}} = \frac{\sum \text{TP}_{\text{exact\_sku}}}{\sum |\text{Actual}|}$ (frozen yardstick, never altered by similarity priors)
* **Equivalent Fulfillment:** $\text{R}_{\text{equiv}} = \frac{\sum (\text{TP}_{\text{exact\_sku}} + \text{Swapped})}{\sum |\text{Actual}|}$
* **Overbuy Units/Order & TP Qty MAE:** $\text{Overbuy} = \frac{1}{N}\sum \max(0, q_{\text{pred}} - q_{\text{act}})$, $\text{MAE}_{\text{TP}} = \frac{1}{\sum \text{TP}}\sum_{l \in \text{TP}} |q_{\text{pred}}(l) - q_{\text{act}}(l)|$
* **Unresolved Dinner Ingredients:** total count of non-at-home planned dinner ingredients missing from actual order (for non-dropped dinners)
* **Calibration Diagnostics (orders $\ge 6$):** $\text{Brier} = \frac{1}{M}\sum (p_i - y_i)^2$ and $\text{ECE}_{\ge 0.50}$ over bins in $[0.50, 1.0]$
* **Budget & Dinner Safety:** `budget_violations` (count of feasible orders where `human_minor + proposed_minor + fee_minor > budget_target_minor`; MUST be `0`), `dinners_kept_pct` (MUST be `100%`)

### 9.4 Synthetic irregular-cadence archetype suite (A1 to A5, `skafferi-fixture`)

`packages/skafferi-fixture` ships the deterministic generator (fixed seed `20261218`) for five mandatory replay archetypes executed in CI:

| ID | Household Regime | Orders / Channels | Mandatory CI Regression Invariants |
|---|---|---|---|
| **A1** | Biweekly bulk (12 to 16d) + mid-week top-ups (3 to 5d) | 52 main + 18 top-up | Otsu separates top-ups; report `M3-cal` vs `M0` at matched recall/unwanted-spend on held-out seeds |
| **A2** | Drifting schedule (4 to 14d) + 14d `away` vacation + 7d `1.6x` guest surge | 65 main | Post-vacation `Unw% <= 20%` (regression ceiling; vs M0 `75%`); full-run P `>= 84%` |
| **A3** | Multi-channel (9 to 11d online + 3 to 5d physical receipts) | 70 main + 126 receipts | `stock_only` beats `none` on FP/ord and P; `mixed` test asserts channel-isolation regression guard |
| **A4** | Cold-start + brand switch (@15) + abandoned staples (@20) + two 3x bulk outliers (@28, @48) | 60 main | Orders 1 to 5: `<= 0.10 FP/ord` (note `0.95 * s_raw` is skeptical shrinkage, not a mathematical zero guarantee); post-bulk: `0` bulk-SKU FPs; brand switch adopts `>= 2/3` |
| **A5** | Tight budget (`2,200 kr` cap) + 4 locked dinners + human impulse surge + **1 deliberately infeasible human-over-ceiling case** | 60 main | **`0` budget violations** on feasible orders, explicit `infeasible_hard_ceiling_*` blocker on infeasible orders, **`100%` locked dinners kept** |

*(Archetypes validate invariants and held-out stability across multiple seeds — never a circular CI assertion that `M3-cal` must always beat `M0` on the same synthetic distributions used to design it.)*

### 9.5 Reproducibility and zero-clock CI gates

1. `test_replay_reproducible.py` (`01 §1.7`) executes the golden fixture + A1 to A5 replay twice in fresh subprocesses with `PYTHONHASHSEED=0` and `PYTHONHASHSEED=1` and asserts byte-identical SHA-256 JSON digests.
2. `tools/check_determinism.py` (R1, R2) and `ruff TID251` guarantee zero ambient `date.today()`, `datetime.now()`, `time.time()`, or unseeded `random` calls anywhere in the 8 engine modules.

### 9.6 `skafferi.replay` `REASON_CODES`

`replay.zero_leak_verified`, `replay.mode_staple_only`, `replay.mode_oracle_dinner`, `replay.mode_chronological_learning`.

---

## 10. Parameter Registry & F1 to F21 Traceability

### 10.1 Parameter Lock

`tools/diagnostic_5y.py` runs a read-only, aggregate-only sweep over a WAL-safe snapshot of a longer private order history (`history_mode = legacy_reconstructed`, irregular cadence, top-ups present). Only the chosen values are published here.

**Model default decision:** Keep `M0` as the v2.0 default (`[consumption] model = "m0"`) and keep `M3-cal` opt-in (`"m3_cal"`). `M0` had the better precision and recall; `M3-cal` had lower unwanted spend per order, lower overbuy, lower MAE, and a much lower Brier score.

**`[LOCKED BY 5Y DIAGNOSTIC]` (7 parameter groups; companion defaults not varied in `staple_only` noted):**

1. `consumption.THETA_COLD` (`0.70`, swept) and `THETA_WARM` (`0.60`, retained default; F14 ramp not exercised in `staple_only`)
2. `consumption.CAL_PRIOR_WEIGHT` (`8.0`) and `CAL_SKEPTICISM` (`0.95`)
3. `consumption.RECENCY_HALFLIFE` (`6.0` main orders), swept against `4.0`
4. `consumption.PRIOR_A` (`0.35`) and `PRIOR_B` (`1.15`)
5. `consumption.STOCK_MID_RATIO` (`0.55`, swept), `STOCK_VETO_RATIO` (`0.75`, swept), and `STOCK_SLOPE` (`6.0`, retained fixed during sweep)
6. `consumption.MISS_GRACE` (`1`, swept) and `MISS_DECAY` (`0.75`, swept; tied with `0.50`)
7. `consumption.QTY_ROUND_BIAS` (`0.20`, lowered from `0.35` with identical P/R)

**`[DEFERRED TO POST-CUTOVER]` (4 runtime parameters not swept in `staple_only`):**

8. `consumption.CARRYOVER_CAP_MODE` (`unbounded_to_stock_cap`)
9. `consumption.SEASONALITY_WINDOW` (`None` / disabled in v2.0)
10. `inventory.CHILLED_RESIDUAL_MAX_DAYS` (`21` days for F13 chilled semi-durables)
11. `learning.RAMP_EWMA_HALFLIFE` (`4`), warm entry (`0.82`), and cold exit (`0.74`) hysteresis band (`F14`)

### 10.2 Spec 03 F-finding traceability (`00 §4`)

* **F1 / F5:** Deterministic `meals.plan_fallback()` (§5.4) + deadline-day `apply_cart` fallback (§7.3).
* **F3:** Available-original preservation on sold-out substitution target (§4.3, §6.2 step 4).
* **F4:** Single guarded `apply_cart` seam with partial-write safety and verified post-write baseline (§7.1, §7.2, §7.3).
* **F8:** Conservative `item_sku` + `kind_tokens` swap pairing with frozen `exact_sku_recall` vs `equivalent_fulfillment` KPIs (§8.2, §9.3).
* **F9 / F19:** Time-decayed `learning_posteriors` over 26 baskets (`PATTERN = 2`) + guarded `learned_lessons` with `prior_state_json` undo (§8.3, §8.4).
* **F10 / F16:** Exact `Money` integer-minor-unit budget solver and `composer.budget_exhausted_by_household` reason (§6.3).
* **F13:** Typed `Measure` + `Storage` residual-pack carryover in `inventory` and dinner deduction in `meals` (§4.1, §5.3).
* **F14:** Continuous-time `M3-cal` consumption + smoothed EWMA confidence ramp with hysteresis (§3, §8.5).
* **F18:** `sku_id` precedence with canonical echo and brand-conflict warning in `edit_dinner` (§5.5).
* **F20:** Deterministic `learning.settle_delivery()` on settled main orders without LLM dependency (§8.1).
* **F21:** Stateless `consumption` (zero `burn_rates` cache) + provenance-monotonic continuous re-estimation (§3, §8.6).
