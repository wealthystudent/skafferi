# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

### Added

- First public release (alpha): core engine, SQLite store, CLI (`init --demo`, `preflight`, `serve`), MCP server with scoped profiles, closed-loop order sync and settlement, scheduled catalogue refresh, budget and thaw alerts, daily WAL-safe backups, Oda provider (unofficial), Kassal.app allergen enricher, offline fixture store, Docker and systemd setups.

### Changed

- Dinner ratings over MCP are `again`, `fine` and `never`. `never` also clears later evenings the planner gave that recipe.
- Skipped, partial, short, long and offset weeks each get their own delivery cycle, and a week nobody eats at home is skipped.
- Small orders on the side no longer count as the weekly shop.
- A plan of two usual rounds or more is split into one cart per delivery.
- Dinners without food are not announced, thawed or marked as cooked.
- The household is told shortly before the cutoff when a paid order lacks food for a planned dinner.

### Fixed

- Food already bought is not bought again after a delivery, an early delivery or a moved plan.
- Cancelled and incomplete orders are shopped again.
- The deadline guard refreshes outdated carts and tells the household when it could not make one.
- Store edits and an emptied cart are respected when the delivery day moves.
- A cart line never exceeds the per line limit, which used to block the whole cart.
- Amounts written in a household recipe, such as 600 g for eight, decide how many packs are bought.
- The cart is emptied when everyone goes away for the period.
- Dinners before the delivery are not shopped for by that delivery, also when the slot is moved later.
- A new allergy rule clears the product from the cart at once, warns about it in a paid order, and the dinner is no longer announced.
- A stored recipe with one tip and several steps opens again instead of failing.
- Card tools that write a page put its path, height and title in the text reply and leave the HTML out.
- The household is told when a moved delivery comes too late for a dinner.
- A few items added in the store no longer stop the weekly cart from being filled.
- An order moved past a dinner no longer counts for that dinner.
- An unpaid week that runs out is followed by a full round instead of a few leftover staples.
- A cart that was only partly filled is finished on the next run.
- A failed cart write never claims what the household adds itself afterwards.
