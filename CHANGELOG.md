# Changelog

All notable changes to the rebuild are documented here. The legacy add-on changelog
remains in [`dao/CHANGELOG.md`](dao/CHANGELOG.md) until the M4 cutover.

## 2.3.4

### Fixed

- **The night's price fetch no longer fails on an unpublished day.** Day-ahead prices for
  the next day appear in the afternoon, so a 24-hour window solved between midnight and
  then always reaches into an unpublished date; its 404 raised, the engine answered 502
  `provider_error` and the hourly re-solve failed. The fetch now stops at the last
  published day, plans every published hour and picks the rest up on a later refresh. A
  missing first day is still a provider error.
- **A failed refresh no longer disarms while the plan still covers now.** Age alone
  disarmed control once the plan passed the age limit, even though its interval still
  said what to do this hour. Now age only triggers a refresh: a plan with an interval
  covering the present keeps driving, with the SOC guard, battery limits, phase ceiling
  and P1 correction still shaping the write. With no interval for now it still fails
  safe.

## 2.3.3

### Fixed

- **The price window is no longer truncated at midnight.** The public EnergyZero endpoint
  serves one `date=` per request, so asking only for the start's date left the rolling
  24-hour plan covering just the rest of the local day - four hourly intervals when the
  solve runs at 20:00, with no error and no repair to show for it. `fetch_prices` now
  requests every local day the window touches and merges the series. Export prices from
  every requested day are merged too, instead of only the first payload's.

## 2.3.2

### Fixed

- **The live grid correction now uses every battery.** The corrected setpoint is a fleet
  target, but it was split by the plan's proportions alone: a battery the plan gave no
  share in that interval stayed at 0 W however large the correction grew, and the part a
  battery could not carry past its own power limit was dropped instead of handed on. So
  with two units the loop could sit at one unit's 2.3 kW cap while the meter still
  imported and the other unit had 2.3 kW of headroom free. `allocate_battery_powers` now
  redistributes that residual over the batteries that still have headroom, in proportion
  to it, and nothing changes while no limit bites.
- **A battery's own power limit is no longer reported as `phase_limit`.** The phase guard
  applies the battery limits inside `phase_limit_clamp`, so reaching a battery's own
  2.3 kW cap set the `phase_limit` audit reason (and hid the `zero_grid` reason).
  Only a deviation past the battery limits is attributed to the phase ceiling now.

## 2.3.1

### Changed

- **The per-phase feature is a ceiling guard, not a balancer.** Battery setpoints are
  written exactly as the plan and the P1 correction decide, and are only touched when the
  battery's own phase is already past `grid.max_power_per_phase_kw`: a charging unit
  charges less by exactly the excess, an idle or discharging unit discharges. Phases are
  never equalised and energy is never moved between them, because a phase-blind LP has no
  business overriding the plan's economics for anything short of an overload.
- Settings section renamed `Phase balancing` → `Phase limits`, help texts rewritten, and
  `docs/phase-balancing.md` replaced by `docs/phase-load-limit.md`.

### Added

- A phase that is over its ceiling forces a write even when the plan's setpoint and the P1
  correction have nothing to change, so an otherwise idle battery still covers the excess.

## 2.3.0

### Added

- **Phase-level balancing.** `batteries[].phase` (1–3), `grid.phase_power_sensor_entities`
  and `grid.max_power_per_phase_kw` let the control loop correct each battery against the
  meter of its own phase instead of the P1 total. With two single-phase units on different
  phases, a net-zero house no longer hides one importing phase and one exporting phase:
  each phase is driven to the interval's target on its own, and no phase is allowed past
  `max_power_per_phase_kw` (5.75 kW for 3 × 25 A) in either direction.
- The phase total is split over the batteries on that phase in proportion to their planned
  share, corrections ramp from the setpoint each phase actually received, and writes carry
  the audit reason `phase`.
- `docs/phase-balancing.md` documents the config, the behaviour and its deliberate limits.

### Compatibility

- Opt-in and strictly additive: unset phase, no phase sensors, or a missing/unusable phase
  meter (a DSMR meter reporting a constant 0 W on L2) falls back to the previous aggregate
  correction. Old configurations are untouched.
- Requires the 2.3.0 engine for the new config fields; the integration alone cannot
  validate them.

## 2.2.5

### Fixed

- The "keep controlling on the existing plan" guard added in 2.2.4 used a flat 30-minute
  age limit, which is shorter than the loop's own refresh cadence: with
  `interval_minutes: 60` nothing re-solves until the plan is an hour old, so the first
  failed refresh of a perfectly healthy plan disarmed control. The limit is now
  `max(max_plan_age_minutes, 2 * interval_minutes)` — the same bound `decide_control`
  already uses — so a one-hour plan stays usable for two hours and a quarter-hour plan
  for thirty minutes.
- A plan whose age cannot be parsed but which covers the current interval is now treated
  as usable instead of being a disarm trigger.

### Added

- Both the warning and the `refresh_failed` repair issue now name what triggered the
  refresh (`forced`, `age=<s>`, `no_interval`, `no_plan`, `no_age`), so the next incident
  does not need a guessing round. The disarm path logs its own warning with the trigger.

## 2.2.4

### Changed

- The control loop no longer disarms on a failed plan refresh. When the engine cannot
  re-solve (e.g. an EnergyZero timeout surfacing as `502 provider_error`) but the plan it
  already has still covers the current interval and is younger than
  `max_plan_age_minutes` (default 30), control keeps driving the batteries on that plan,
  logs a warning, retries after `refresh_retry_seconds` (default 60) and raises a
  `refresh_failed` repair issue. Zero-and-disarm now happens only when the plan no longer
  covers now or exceeds the age limit.
- The SOC-versus-plan mismatch re-solve is softer and rate-limited: the threshold is
  `soc_mismatch_pct` (default 10% instead of a hard-coded 5%) and it forces at most one
  re-solve per interval, instead of every tick that drifts. A discharge hour used to
  trigger a refresh on almost every tick, and every forced refresh was a chance to hit a
  provider hiccup.
- Both knobs can be overridden from the engine config's `control` section
  (`max_plan_age_minutes`, `soc_mismatch_pct`, `refresh_retry_seconds`).

### Added

- A `control_disarmed` repair issue whenever control disarms itself (SOC unavailable,
  refresh failed with no usable plan, grid control failed), cleared when it applies again
  or when the switch is turned off deliberately.

## 2.2.3

### Added

- Integration sensor `sensor.<device>_day_ahead_energy_optimizer_hourly_prices`: the
  all-in import price curve the plan was solved against. Its state is the current
  interval's price and its `raw_prices` attribute holds one
  `{start, end, price, export_price}` entry per plan interval, plus `prices`,
  `hours`, `min_price`, `max_price` and `markup: 0.0` (the values are already
  all-in). Home Assistant has no other timestamped price series — the core
  EnergyZero integration only exposes scalars — so ApexCharts price cards had
  nothing to plot.

## 2.2.2

### Added

- Multi-battery support end to end:
  - every plan interval now carries a per-battery breakdown
    (`Interval.batteries`: name, AC charge/discharge, SOC), so a plan shows what
    each battery does instead of only the fleet total,
  - `POST /api/v1/optimize` accepts `battery_socs_pct` (live SOC per battery
    name) and `_solve` injects one SOC per battery, clamped to that battery's own
    limits; `battery_soc_pct` still applies to the first battery,
  - `GET /api/v1/health` reports `last_battery_socs_pct` next to
    `last_battery_soc_pct`,
  - the integration control loop drives **every** enabled battery: it reads each
    battery's SOC, writes each setpoint, verifies each write and falls back per
    battery; grid correction is computed for the fleet and split across batteries
    in proportion to the plan (or to their power limits when the plan has no
    breakdown),
  - `plan_expected_soc` uses the per-battery breakdown so SOC mismatch detection
    works per battery rather than on the fleet average.

### Fixed

- A second configured battery was planned at the default 50% SOC because only
  the first battery received the live SOC, and it was never written to.

## Unreleased — rebuild M0

### Added

- `docs/rebuild-proposal.md`: decisions, target architecture, domain/API contracts,
  Home Assistant integration, control safety, and milestones.
- `src/daeo/`: new engine package with:
  - strict Pydantic configuration schema for NL/BE,
  - `Plan` / `Interval` / `OptimizationInput` domain contracts,
  - deterministic demo solver and synthetic demo profile,
  - SQLite persistence for config, plans, and runs,
  - FastAPI app with token auth, config CRUD/validation/export, plans, runs,
    optimize, diagnostics, and a dependency-free plan viewer.
- Live EnergyZero price provider: `prices.source = "energyzero"` fetches all-in
  consumer prices from the public EnergyZero API, with 15-minute and hourly
  intervals, timezone conversion, gap detection, and a shorter horizon before
  tomorrow's auction results are published.
- `tests/daeo/`: unit, contract, API, solver, storage, provider, and English-only
  guard tests.
- `addon/`: experimental add-on scaffold (ingress-only, no host port).
- `docker-compose.yml`: standalone demo.
- `pyproject.toml` and a dedicated CI workflow.

### Fixed — 2.2.1

- EnergyZero prices now use `all_in_with_vat` for import and the `base`/market
  series for export. Export can be negative; a fixed export price or feed-in adder
  is an optional override. The example leaves the fixed export unset.
- Removed the ad-hoc PV-export penalty. Dispatch is driven by the real export price,
  curtailment opportunity cost, terminal SOC value, cycle cost, and a small
  zero-exchange preference.
- Grid correction now starts from the last applied battery setpoint, not the plan
  baseline. A closed-loop 900→700 W load-step test verifies the battery ramps down
  by exactly 200 W once the meter is at zero.
- Added a realistic sunny/cloudy simulation with EPEX-like export prices and a
  closed-loop control demonstration.

### Added — 2.2.0

- **Self-consumption is now the default grid strategy.** The solver prefers
  avoiding grid exchange and PV curtailment, charges the battery from PV surplus,
  and imports only when the battery cannot cover the load; it can still grid-charge
  or export when the price spread justifies it. `strategy.grid_mode: arbitrage`
  restores the previous cost-only behavior.
- Self-consumption remains cost-aware: curtailment is heavily penalised so PV is
  stored first; grid exchange has a small preference for zero; and the normal price
  objective may discharge the battery above the house load at expensive moments or
  charge ahead of a known cheap-to-expensive spread.
- The plan now carries a planned grid target per interval. The controller follows
  that target against the live P1 every 10 seconds, not only in zero-grid
  intervals. Explicitly idle battery intervals are left alone.
- Added self-consumption PV-charging, high-price export, and grid-charge-arbitrage
  solver tests, plus planned-grid-target/idle controller tests.
- EnergyZero prices now use two series: `all_in_with_vat` for import and the
  `base`/market series for export. Export can be negative; a fixed export price or
  feed-in adder is an optional override. The example no longer forces export to
  zero.
- Removed the ad-hoc PV-export penalty. Dispatch is driven by the real export price,
  curtailment opportunity cost, terminal SOC value, cycle cost, and a small
  zero-exchange preference.
- Grid correction now uses the last applied battery setpoint, not the planned
  baseline. Added a closed-loop 900→700 W load-step test: the battery ramps down by
  exactly 200 W once the meter is at zero.

### Fixed — 2.1.5

- A Forecast.Solar outage or rate limit no longer blocks config saves, load-profile
  recalculation, or battery control. The engine falls back to the synthetic PV curve
  and marks the plan source as `pv: synthetic` instead of returning HTTP 502.
- Config saves only recalculate the recorder load profile when the `load` section
  actually changed. Saving unrelated fields such as the P1 grid settings no longer
  triggers a 365-day statistics scan.

### Fixed — 2.1.4

- Every integration optimize path now sends the live battery SOC. The controller
  refresh already did; the Run optimization button and `daeo.optimize` service did
  not, so they could replace a live-SOC plan with one based on the default 50%
  initial SOC.
- The engine remembers the last live SOC and reuses it for UI, config-save, and
  load-profile re-solves that do not supply a SOC.
- The controller refuses to arm when a configured SOC entity is unavailable, and
  refreshes the plan when the actual SOC diverges from the plan trajectory by more
  than 5%.
- Added live P1 zero-grid correction. When the plan targets zero grid import/export
  and the battery is covering load or absorbing PV, the controller adjusts the
  setpoint against the live net-meter power. The correction is bounded by the
  battery limits, SOC guard, deadband, and maximum step; planned grid-charge/export
  intervals are left alone. Configure it under Grid → Realtime grid control.

### Fixed — 2.1.3

- Added the missing **Load profile** card to Settings. The `load` config section
  existed in the schema/API but was omitted from the Settings UI, so recorder mode
  and its sensor lists could not be configured there.
- Added a regression test that every top-level `Config` field has a Settings card.

### Fixed — 2.1.2

- UI assets, API calls, and navigation now use ingress-relative URLs, so the plan,
  settings, and setup pages work under `/api/hassio_ingress/...` as well as directly.
- Add-on image version bumped to 2.1.2 so Supervisor pulls the fixed image.

### Added — add-on image publishing

- `.github/workflows/daeo-image.yml` builds multi-arch amd64/arm64 images and
  pushes `ghcr.io/<owner>/daeo` on `v*` tags or manual dispatch.
- Add-on README documents version/tag alignment, GHCR visibility, local build, and
  token pairing.
- Add-on publishes token-protected API port 8099 for the integration; the token is
  printed in the add-on log and stored in `/data/api_token` (0600).
- HACS release workflow creates a GitHub release on `v*` tags.
- Add-on maps `homeassistant_config:ro` for recorder load profiles.

### Added — recorder load profiles

- `load` configuration section with `source: recorder`.
- Read-only HA SQLite recorder reader for `statistics`/`statistics_meta`.
- P1 import/export, PV, battery, EV, boiler, heat-pump, and machine sensors aggregated
  into 12×24 month/hour profiles.
- `GET /api/v1/load-profile`, `POST /api/v1/load-profile/calculate`.
- Startup and config-save recalculation; Settings button; plan `load: recorder` source.
- Add-on `homeassistant_config:ro` map and compose mount example.
- Recorder tests for energy/power sensors, resets, missing DB, and API integration.

### Added — Anker Modbus / vendor control mapping

- Battery control supports unsigned magnitude setpoints with a separate
  charge/discharge direction select (official Anker Solix integration: Power Control +
  Grid Flow).
- Operating-mode precondition and fallback (`third_party_control` /
  `self_consumption`), and an optional master control switch.
- Setpoint inversion and optional setpoint feedback entity for signed vendor
  conventions (Anker X1 community integration).
- `docs/anker-modbus.md` with exact entity mappings and a safety checklist.

### Added — battery control loop

- Opt-in `switch` arming for the first battery, plus `arm_control`,
  `disarm_control`, and `apply_now` services.
- Current-interval signed AC power setpoint with optional charge/discharge/idle mode.
- Read-back verification with one retry; disarms and falls back to idle after failure.
- Stale/mismatched plan fallback and automatic plan refresh while armed.
- SOC guard that blocks charging at the top and discharging at the bottom.
- `control_status`, `control_active`, and `battery_setpoint` entities.
- Audit trail and `daeo_control_*` events; diagnostics include the control state.
- HA harness tests for arming and applying a setpoint.

### Added — CBC adapter

- CBC MILP solver (`daeo.solver.cbc`) is now the default engine solver:
  - multiple batteries with efficiency, SOC limits, power limits, cycle cost, and
    terminal SOC,
  - multiple EVs with departure deadlines,
  - boiler, heat pump, and machine windows,
  - grid import/export exclusivity, limits, and PV curtailment,
  - battery charge/discharge stage curves with SOS2 interpolation,
  - battery AC/DC conversion efficiencies,
  - reduced-power SOC limits, minimum power, and configurable terminal SOC,
  - cost or import minimisation, MIP gap, and CBC runtime reporting.
- `mip` and `cbcbox` dependencies; Docker image builds with the CBC library.
- Forecast.Solar provider cache (15 minutes) to reduce rate-limit pressure.
- Plan table shows flexible load (EV, boiler, heat pump, machine) per interval.
- CBC unit tests for arbitrage, EV deadlines, boiler scheduling, terminal SOC,
  infeasibility, and grid balance.

### Added — M1/M2/M3

- Schema-driven Settings page and five-step Guided setup wizard.
- Live Forecast.Solar PV provider with timezone conversion, rate-limit handling, and
  per-array configuration.
- Plan `sources` metadata (prices/PV) in the API and UI.
- Home Assistant integration scaffold in `custom_components/daeo`: config flow,
  coordinator, sensors, binary sensors, EV charging calendar, run button, strategy
  select, services (`optimize`, `set_strategy`, `export_plan`), diagnostics, and
  HACS metadata.
- Integration contract tests for metadata and pure plan helpers.
- Home Assistant test-harness coverage for config flow, token errors, and full entry
  setup (sensors, binary sensors, calendar, button, select, services).

### Changed

- Root README is now English and describes the rebuild and the standalone demo.
- Legacy add-on metadata is English; the `刀` prefix is removed.
- Legacy add-on is ingress-only (host port 5000 removed), admin-only in the sidebar,
  and mounts the Home Assistant config directory read-only.
- Repository metadata points at the fork and the new project name.

### Security

- Removed the unauthenticated host-port exposure from both legacy add-on manifests.
- New engine requires a bearer token outside explicit demo mode.
- New secrets file is written with owner-only permissions and never returned by the
  API.
