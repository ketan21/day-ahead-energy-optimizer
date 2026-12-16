"""Pure battery-control decisions.

No Home Assistant imports, so the logic can be tested in the engine test suite.
The HA controller applies the decision to entities.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .plan import current_interval, parse_datetime, plan_age_seconds


@dataclass(frozen=True)
class ControlDecision:
    """What the control loop should do next."""

    action: str  # apply | fallback | blocked | none
    power_w: float = 0.0
    mode: str | None = None
    reason: str = ""
    interval_start: datetime | None = None


def battery_power_w(interval: dict[str, Any], interval_minutes: int) -> float:
    """Convert interval energy to a signed AC power setpoint in W.

    Positive means charging, negative means discharging, matching the battery
    setpoint entity contract in the configuration.
    """
    hours = interval_minutes / 60
    charge = float(interval.get("battery_charge_kwh", 0))
    discharge = float(interval.get("battery_discharge_kwh", 0))
    return (charge - discharge) / hours * 1000


def battery_weight_kw(battery: dict[str, Any], power_w: float) -> float:
    """Headroom used to split a shared target across batteries."""
    key = "max_charge_kw" if power_w >= 0 else "max_discharge_kw"
    weight = float(battery.get(key) or battery.get("max_charge_kw") or 0.0)
    if weight <= 0:
        weight = float(battery.get("max_charge_kw") or 0.0)
    return max(weight, 0.0)


def phase_limit_clamp(
    power_w: float,
    phase_power_w: float,
    *,
    phase_limit_w: float | None = None,
    max_charge_w: float,
    max_discharge_w: float,
) -> float:
    """Back a setpoint off by exactly how far its phase is past the ceiling.

    ``power_w`` is the setpoint the plan and the P1 correction asked for, ``phase_power_w``
    that phase's live net power (positive import). When the phase is over the ceiling the
    commanded action is reduced by the excess — a charging unit charges less, an idle or
    discharging unit discharges — and when the phase is under it the setpoint is returned
    untouched. So this only ever removes load; it never moves energy between phases.
    Pure, so it is testable.
    """
    adjusted = max(-max_discharge_w, min(max_charge_w, power_w))
    if phase_limit_w is None or phase_limit_w <= 0:
        return round(adjusted, 1)

    excess_w = phase_power_w - phase_limit_w
    if excess_w > 0:
        adjusted -= excess_w
    else:
        shortfall_w = -phase_limit_w - phase_power_w
        if shortfall_w > 0:
            adjusted += shortfall_w
    adjusted = max(-max_discharge_w, min(max_charge_w, adjusted))
    return round(adjusted, 1)


def planned_battery_powers(
    interval: dict[str, Any] | None,
    batteries: list[dict[str, Any]],
    interval_minutes: int,
) -> dict[str, float]:
    """Signed AC power target per battery name for one plan interval.

    Uses the engine's per-battery breakdown when it covers every battery.
    Otherwise the interval's aggregate power is split in proportion to each
    battery's maximum power, so the combined behaviour still matches the plan.
    """
    names = [str(battery.get("name") or "") for battery in batteries]
    if interval is None or not names:
        return {}
    hours = max(interval_minutes / 60, 1e-6)
    breakdown = interval.get("batteries") or []
    by_name = {
        str(entry.get("name")): entry
        for entry in breakdown
        if isinstance(entry, dict) and entry.get("name")
    }
    if len(by_name) >= len(names) and all(name in by_name for name in names):
        return {
            name: (
                float(by_name[name].get("charge_kwh", 0.0))
                - float(by_name[name].get("discharge_kwh", 0.0))
            )
            / hours
            * 1000
            for name in names
        }

    total = battery_power_w(interval, interval_minutes)
    weights = {
        name: battery_weight_kw(battery, total)
        for name, battery in zip(names, batteries, strict=True)
    }
    weight_sum = sum(weights.values())
    if weight_sum <= 0:
        return {name: total / len(names) for name in names}
    return {name: total * weights[name] / weight_sum for name in names}


def scale_battery_powers(
    powers: dict[str, float],
    total_w: float,
    batteries: list[dict[str, Any]],
) -> dict[str, float]:
    """Scale per-battery powers so they add up to ``total_w``."""
    planned = sum(powers.values())
    if not powers:
        return {}
    if abs(planned) > 1e-6:
        factor = total_w / planned
        return {name: power * factor for name, power in powers.items()}
    if abs(total_w) < 1e-6:
        return dict.fromkeys(powers, 0.0)
    weights = {
        str(battery.get("name") or ""): battery_weight_kw(battery, total_w)
        for battery in batteries
    }
    weight_sum = sum(weights.values())
    if weight_sum <= 0:
        return {name: total_w / len(powers) for name in powers}
    return {
        name: total_w * weights.get(name, 0.0) / weight_sum for name in powers
    }


def allocate_battery_powers(
    targets: dict[str, float],
    total_w: float,
    batteries: list[dict[str, Any]],
) -> dict[str, float]:
    """Split a fleet setpoint over the batteries and hand any residual on.

    ``scale_battery_powers`` keeps the plan's proportions, so a battery the plan gave
    no share stays at exactly 0 W however large the correction grows, and a battery
    that hits its own power limit simply loses the part it could not carry. The
    zero-grid correction is a fleet target, so whatever a clamped battery could not
    deliver is redistributed over the batteries that still have headroom, in
    proportion to that headroom. Nothing changes while no clamp bites.
    """
    allocation = scale_battery_powers(targets, total_w, batteries)
    if not allocation:
        return allocation

    limits: dict[str, tuple[float | None, float | None]] = {}
    for battery in batteries:
        name = str(battery.get("name") or battery.get("setpoint_entity") or "")
        if name not in allocation:
            continue
        charge_w = float(battery.get("max_charge_kw") or 0.0) * 1000
        discharge_w = float(battery.get("max_discharge_kw") or 0.0) * 1000
        limits[name] = (
            charge_w if charge_w > 0 else None,
            discharge_w if discharge_w > 0 else None,
        )

    def clamp(name: str, power_w: float) -> float:
        charge_w, discharge_w = limits.get(name, (None, None))
        if charge_w is not None:
            power_w = min(charge_w, power_w)
        if discharge_w is not None:
            power_w = max(-discharge_w, power_w)
        return power_w

    allocation = {name: clamp(name, power) for name, power in allocation.items()}
    for _ in range(len(allocation)):
        residual = total_w - sum(allocation.values())
        if abs(residual) < 0.5:
            break
        headroom: dict[str, float] = {}
        for name, power in allocation.items():
            charge_w, discharge_w = limits.get(name, (None, None))
            if residual < 0:
                room = (
                    abs(residual)
                    if discharge_w is None
                    else max(power + discharge_w, 0.0)
                )
            else:
                room = abs(residual) if charge_w is None else max(charge_w - power, 0.0)
            if room > 0.5:
                headroom[name] = room
        if not headroom:
            break
        room_sum = sum(headroom.values())
        for name, room in headroom.items():
            allocation[name] = clamp(name, allocation[name] + residual * room / room_sum)
    return {name: round(power, 1) for name, power in allocation.items()}


def clamp_battery_power(
    power_w: float,
    battery: dict[str, Any],
) -> float:
    """Clamp a battery setpoint to its own power limits.

    A battery without a configured limit is left unclamped rather than pinned to
    zero, so minimal configurations keep working.
    """
    max_charge_w = float(battery.get("max_charge_kw") or 0.0) * 1000
    max_discharge_w = float(battery.get("max_discharge_kw") or 0.0) * 1000
    power = power_w
    if max_charge_w > 0:
        power = min(max_charge_w, power)
    if max_discharge_w > 0:
        power = max(-max_discharge_w, power)
    minimum = float(battery.get("minimum_power_kw") or 0.0) * 1000
    if minimum > 0 and abs(power) < minimum:
        return 0.0
    return power


def setpoint_write_value(
    power_w: float,
    *,
    unsigned: bool,
    invert: bool,
) -> float:
    """Convert the controller's + charge / - discharge value for a vendor entity."""
    value = -power_w if invert else power_w
    return abs(value) if unsigned else value


def clamp_power_for_soc(
    power_w: float,
    soc_pct: float | None,
    min_soc_pct: float,
    max_soc_pct: float,
    tolerance: float = 0.5,
) -> float:
    """Prevent charging at the top and discharging at the bottom of the SOC range."""
    if soc_pct is None:
        return power_w
    if power_w > 1 and soc_pct >= max_soc_pct - tolerance:
        return 0.0
    if power_w < -1 and soc_pct <= min_soc_pct + tolerance:
        return 0.0
    return power_w


def desired_mode(battery: dict[str, Any], power_w: float) -> str | None:
    """Return the configured mode for a power setpoint."""
    if power_w > 1:
        return battery.get("mode_charge")
    if power_w < -1:
        return battery.get("mode_discharge")
    return battery.get("mode_idle")


def _fallback(battery: dict[str, Any] | None, reason: str) -> ControlDecision:
    return ControlDecision(
        action="fallback",
        power_w=0.0,
        mode=battery.get("mode_idle") if battery else None,
        reason=reason,
    )


def decide_control(
    plan: dict[str, Any] | None,
    health: dict[str, Any] | None,
    config: dict[str, Any] | None,
    now: datetime,
    *,
    armed: bool,
    last_interval_start: datetime | None,
    last_power_w: float | None,
    max_age_seconds: int,
) -> ControlDecision:
    """Decide whether to apply, fallback, block, or do nothing."""
    batteries = (config or {}).get("batteries") or []
    battery = batteries[0] if batteries else None
    if not armed:
        return _fallback(battery, "disarmed")
    if battery is None or not battery.get("setpoint_entity"):
        return ControlDecision(action="blocked", reason="no_setpoint")
    if plan is None:
        return _fallback(battery, "no_plan")
    age = plan_age_seconds(plan, now)
    if age is None or age > max_age_seconds:
        return _fallback(battery, "stale_plan")
    if health is None or plan.get("config_hash") != health.get("config_hash"):
        return _fallback(battery, "config_mismatch")
    interval = current_interval(plan, now)
    if interval is None:
        return _fallback(battery, "outside_plan")

    power = battery_power_w(interval, int(plan.get("interval_minutes", 15)))
    interval_start = parse_datetime(interval["start"])
    if (
        last_interval_start == interval_start
        and last_power_w is not None
        and abs(last_power_w - power) < 1
    ):
        return ControlDecision(
            action="none",
            power_w=power,
            mode=desired_mode(battery, power),
            reason="unchanged",
            interval_start=interval_start,
        )
    return ControlDecision(
        action="apply",
        power_w=power,
        mode=desired_mode(battery, power),
        reason="plan",
        interval_start=interval_start,
    )


def grid_corrected_power(
    base_power_w: float,
    actual_grid_w: float,
    target_grid_w: float,
    *,
    max_charge_w: float,
    max_discharge_w: float,
    deadband_w: float = 30.0,
    max_step_w: float = 1000.0,
    last_power_w: float | None = None,
    minimum_power_w: float = 0.0,
) -> float | None:
    """Correct a planned battery setpoint against the live grid meter.

    Positive battery power charges; positive grid power imports. The plan's own
    target is used, so the same function serves self-consumption (target zero)
    and arbitrage (planned import/export). Returns ``None`` when no write is
    needed. This is deliberately pure so it can be exhaustively scenario-tested.
    """
    error_w = actual_grid_w - target_grid_w
    if abs(error_w) <= deadband_w:
        return None

    adjusted = base_power_w - error_w
    adjusted = max(-max_discharge_w, min(max_charge_w, adjusted))

    if max_step_w > 0 and last_power_w is not None:
        delta = adjusted - last_power_w
        delta = max(-max_step_w, min(max_step_w, delta))
        adjusted = last_power_w + delta

    if abs(adjusted) < max(minimum_power_w, 1.0):
        adjusted = 0.0
    if last_power_w is not None and abs(adjusted - last_power_w) < deadband_w:
        return None
    return round(adjusted, 1)
