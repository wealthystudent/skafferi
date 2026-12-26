# Provenance

`synthetic_40.json` is fully synthetic. It is written by `tools/gen_synthetic_fixture.py` from a fixed seed and contains no data from any real household, store account or person.

- Products come from a hand written generic grocery vocabulary with invented prices.
- Refs (`p1001`, `fixture:r001`, `SYN0001`) are sequential ids issued by the generator, not store ids.
- Order dates, delivery times, quantities, discounts, removals and totals are drawn from the seeded RNG.
- Recipe titles are combinations of a protein, a cooking method and a side. Recipe creators are placeholders (`Testkjøkken A`, `Eksempelkokk 1`) or empty.

Regenerate with `uv run python tools/gen_synthetic_fixture.py`. The test suite runs it with `--check` and fails if the packaged file drifts from the generator.
