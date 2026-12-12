# Per-phase load limit (2.3.1)

The plan and the zero-grid correction both work on the **total** P1 power. A house with
two single-phase batteries on different phases can therefore be far from safe while it
looks balanced: one phase at 6.2 kW, another exporting 1 kW, meter at 5.2 kW. Single-phase
loads are what blow fuses, and the aggregate never sees them.

This feature is a **ceiling, not a balancer**: it does not move energy from one phase to
another and does not aim for zero per phase. It only stops a battery from keeping its own
phase above the configured maximum.

## Configuration

Engine config, both in the settings UI:

- `batteries[].phase` — `1`, `2` or `3`. Unset (default) means the battery is never
  throttled by phase logic.
- `grid.phase_power_sensor_entities` — one net power sensor per phase, phase 1 first,
  positive means import. Typically `sensor.p1_meter_power_phase_1/2/3`.
- `grid.max_power_per_phase_kw` — the maximum load per phase, e.g. **5.75** for a
  3 × 25 A connection (25 A × 230 V).

Nothing happens unless a battery has a phase, a ceiling is set, and that phase has a usable
meter reading. A phase sensor that is missing, `unknown` or `unavailable` is skipped, so a
dead meter (some DSMR meters report a constant 0 W on L2) cannot break control.

## What it does

Once per control tick, after the plan and the P1 correction have produced a setpoint:

1. read that battery's own phase power,
2. if the phase is above `+max_power_per_phase_kw`, reduce the commanded action by exactly
   the excess — a charging unit charges less, an idle or discharging unit discharges,
3. if the phase is below `-max_power_per_phase_kw`, likewise reduce the discharge,
4. clamp to the battery's own charge/discharge limits and write as usual.

So with a 5750 W ceiling and a phase sitting at 6000 W:

- battery charging 1000 W → charges **750 W** (throttled, still charging),
- battery idle → discharges **250 W**,
- battery discharging 500 W → discharges **750 W**.

Writes carry the audit reason `phase_limit`, so the control log distinguishes them from
`plan`, `split` and `zero_grid`.

## Why it is not a balancer

Exporting 400 W on one phase while importing 400 W on another costs money, but it does not
overload anything. When the total is right and no phase is above its ceiling, every
setpoint is written exactly as planned — the phases are not consulted at all. Balancing
each phase to zero was considered and deliberately dropped: it overrides the plan's
economics and, on a phase-blind LP, it moves energy for no safety gain.

## Limits

- **Reactive, not predictive.** The guard reacts to the measured phase power; it does not
  forecast a phase's load ahead like the plan does. A load that ramps faster than a control
  tick (10 s) will briefly exceed the ceiling before the battery backs off.
- **A battery can only remove its own share.** If the phase exceeds the ceiling because of
  ordinary house load and the battery is already at its discharge limit, nothing more can
  be done — the ceiling is not a guarantee, the fuse is.
- **Planning is still aggregate.** The interval's energy is allocated by a phase-blind LP.
  Only the per-battery setpoint within that interval is phase-aware.
