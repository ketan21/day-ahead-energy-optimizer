# Phase-level balancing (2.3.0)

The plan and the zero-grid correction both work on the **total** P1 power. A house with
two single-phase batteries on different phases can therefore look balanced while it is
not: phase 1 importing 750 W, phase 3 exporting 750 W and the meter reading 0 W. The
correction sees a perfectly balanced total and does nothing, and one phase pays import
price while the other gives energy away — or worse, one phase approaches its fuse rating
while the total still looks fine.

Phase balancing corrects each battery against **its own phase**.

## Configuration

Engine config, both sections in the settings UI:

- `batteries[].phase` — `1`, `2` or `3`. Leave it unset (the default) for the previous
  aggregate-only behaviour; the loop then ignores everything below.
- `grid.phase_power_sensor_entities` — one net power sensor per phase, phase 1 first,
  positive means import. Typically `sensor.p1_meter_power_phase_1/2/3`.
- `grid.max_power_per_phase_kw` — the hard ceiling per phase, e.g. **5.75** for a
  3 × 25 A connection (25 A × 230 V). Battery setpoints are trimmed so no phase crosses it
  in either direction.

Phase balancing is active only when **every** enabled battery has a valid phase, the grid
has phase sensors, and every phase that carries a battery has a usable meter reading.
Anything missing falls back to the aggregate correction, which is exactly the pre-2.3.0
behaviour — a dead phase meter (some meters report a constant 0 W on L2) cannot break
control.

## What it does

Per control tick, for each phase that carries batteries:

1. read that phase's net power and the interval's planned grid target, shared across the
   phases that carry batteries (a self-consumption interval targets zero per phase),
2. correct that phase's batteries incrementally — the same `error = actual − target`
   logic the aggregate correction uses, so device lag still converges,
3. trim the result so `phase_power + Δ` stays inside `±max_power_per_phase_kw`,
4. clamp to the batteries' own charge/discharge limits and the configured ramp, then
   split the phase total over the batteries on it in proportion to their planned share.

The fleet total is no longer forced to zero — each phase is. In the example above the
battery on phase 1 discharges 400 W into its load and the battery on phase 3 charges
400 W from its surplus, so both phases sit on zero with the same total energy moved.

Audit entries record the reason as `phase` for these writes, so the control log shows
which mechanism produced a setpoint.

## Deliberate limits

- **Idle intervals stay idle.** A plan interval with no battery charge or discharge is
  never turned into battery activity, so surplus absorption remains a planning decision,
  not a runtime surprise.
- **Planning is still aggregate.** The LP optimises the total, so the *amount* of energy
  it allocates per interval is phase-blind; only the distribution across the batteries
  within that interval is phase-aware. A phase-aware load profile would need per-phase
  energy history, which most meters do not record.
- **One meter per phase.** Phase 2 on many DSMR meters reports a constant 0 W; leave it
  unset in `phase_power_sensor_entities` if no battery sits on it, or accept the fallback.
