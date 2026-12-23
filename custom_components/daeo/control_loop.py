"""Battery control loop for the DAEO integration.

The engine plans; this controller applies the current interval's battery power to
Home Assistant entities, with explicit arming, verification, fallback, and audit.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_MAX_PLAN_AGE_MINUTES,
    DEFAULT_REFRESH_RETRY,
    DEFAULT_SOC_MISMATCH_PCT,
    DOMAIN,
    ISSUE_CONTROL_DISARMED,
    ISSUE_REFRESH_FAILED,
)
from .control import (
    ControlDecision,
    allocate_battery_powers,
    clamp_battery_power,
    clamp_power_for_soc,
    decide_control,
    desired_mode,
    grid_corrected_power,
    phase_limit_clamp,
    planned_battery_powers,
    setpoint_write_value,
)
from .coordinator import DaeoCoordinator
from .plan import (
    current_interval,
    parse_datetime,
    plan_age_seconds,
    plan_expected_soc,
)

_LOGGER = logging.getLogger(__name__)

TICK_INTERVAL = timedelta(seconds=10)
REFRESH_THROTTLE = timedelta(minutes=5)
# A plan whose interval still covers now stays usable however old it is: the interval's
# dispatch is the best instruction on hand, and the SOC guard, battery limits, phase
# ceiling and P1 correction still shape what gets written. Age only triggers a refresh.
COVERED_PLAN_MAX_AGE_SECONDS = 10 * 365 * 24 * 3600
POWER_TOLERANCE_W = 10.0


class ControlError(RuntimeError):
    """A control write or verification failed."""


class BatteryController:
    """Apply the current plan interval to the configured battery entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry,
        coordinator: DaeoCoordinator,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._armed = False
        self._status = "disarmed"
        self._last_power_w: float | None = None
        self._last_plan_power_w: float | None = None
        self._last_mode: str | None = None
        self._last_interval_start: datetime | None = None
        self._last_apply: datetime | None = None
        self._last_error: str | None = None
        self._last_refresh: datetime | None = None
        self._force_refresh = False
        self._mismatch_forced_for: datetime | None = None
        self._fallback_applied = False
        self._last_fallback_reason: str | None = None
        self._audit: list[dict[str, Any]] = []
        self._listeners: list[Callable[[], None]] = []
        self._lock = asyncio.Lock()

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def status(self) -> str:
        return self._status

    @property
    def active(self) -> bool:
        return self._armed and self._status == "applied"

    @property
    def last_power_w(self) -> float | None:
        return self._last_power_w

    @property
    def last_mode(self) -> str | None:
        return self._last_mode

    @property
    def last_apply(self) -> datetime | None:
        return self._last_apply

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def audit(self) -> list[dict[str, Any]]:
        return list(self._audit)

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - listener may be removed
                _LOGGER.debug("Control listener failed", exc_info=True)

    def _report_disarmed(self, reason: str) -> None:
        """Raise a repair issue when control disarms itself, so it is not silent."""
        try:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_CONTROL_DISARMED,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_CONTROL_DISARMED,
                translation_placeholders={"reason": reason},
            )
        except Exception:  # noqa: BLE001 - never let reporting break control
            _LOGGER.debug("Could not raise the disarm repair issue", exc_info=True)

    def _clear_disarmed(self) -> None:
        try:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_CONTROL_DISARMED)
        except Exception:  # noqa: BLE001 - ignore a missing issue
            _LOGGER.debug("Could not clear the disarm repair issue", exc_info=True)

    def _report_refresh_failed(self, error: str | None, trigger: str = "unknown") -> None:
        """Surface a failed plan refresh without stopping control."""
        try:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_REFRESH_FAILED,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_REFRESH_FAILED,
                translation_placeholders={
                    "error": f"{str(error or 'unknown')[:160]} (trigger: {trigger})"
                },
            )
        except Exception:  # noqa: BLE001 - never let reporting break control
            _LOGGER.debug("Could not raise the refresh repair issue", exc_info=True)

    def _clear_refresh_failed(self) -> None:
        try:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_REFRESH_FAILED)
        except Exception:  # noqa: BLE001 - ignore a missing issue
            _LOGGER.debug("Could not clear the refresh repair issue", exc_info=True)

    def _batteries(self) -> list[dict[str, Any]]:
        """Every enabled battery that has a controllable setpoint."""
        if not self.coordinator.data:
            return []
        batteries = self.coordinator.data.config.get("batteries") or []
        return [
            battery
            for battery in batteries
            if isinstance(battery, dict)
            and battery.get("setpoint_entity")
            and battery.get("enabled", True)
        ]

    def _battery(self) -> dict[str, Any] | None:
        batteries = self._batteries()
        return batteries[0] if batteries else None

    def _live_soc_pct(self, battery: dict[str, Any] | None) -> float | None:
        """Read the configured battery SOC; raise when configured but unavailable."""
        if not battery:
            return None
        soc_entity = battery.get("soc_entity")
        if not soc_entity:
            return None
        state = self.hass.states.get(soc_entity)
        if state is None or state.state in ("unknown", "unavailable"):
            raise ControlError(f"SOC entity {soc_entity} is unavailable")
        try:
            return float(state.state)
        except ValueError as error:
            raise ControlError(f"SOC entity {soc_entity} is not numeric") from error

    def _live_socs_pct(self, batteries: list[dict[str, Any]]) -> dict[str, float]:
        """Live SOC for every battery that exposes a SOC entity."""
        socs: dict[str, float] = {}
        for battery in batteries:
            if not battery.get("soc_entity"):
                continue
            soc = self._live_soc_pct(battery)
            if soc is not None:
                socs[str(battery.get("name") or "")] = soc
        return socs

    def _phase_power(
        self,
        sensors: list[Any],
        phase: int,
        invert: bool,
    ) -> float | None:
        """Live power of one phase in W, positive import; None when unusable."""
        if phase < 1 or phase > len(sensors):
            return None
        entity_id = sensors[phase - 1]
        if not entity_id:
            return None
        state = self.hass.states.get(str(entity_id))
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        return -value if invert else value

    def _phase_limit_settings(self) -> tuple[list[Any], float | None, bool]:
        """Configured phase meters, ceiling in W, and meter inversion."""
        config = self.coordinator.data.config if self.coordinator.data else {}
        grid = (config or {}).get("grid") or {}
        sensors = list(grid.get("phase_power_sensor_entities") or [])
        try:
            limit_kw = float(grid.get("max_power_per_phase_kw") or 0.0)
        except (TypeError, ValueError):
            limit_kw = 0.0
        limit_w = limit_kw * 1000 if limit_kw > 0 else None
        return sensors, limit_w, bool(grid.get("power_sensor_invert"))

    def _apply_phase_limits(
        self,
        scaled: dict[str, float],
        batteries: list[dict[str, Any]],
    ) -> tuple[dict[str, float], bool]:
        """Keep every phase inside its ceiling; never move load between phases.

        A setpoint is only touched when the phase it sits on would otherwise cross
        ``max_power_per_phase_kw``: a charging unit is backed off first, and if backing
        off is not enough it goes to (slight) discharge to pull the phase back under the
        ceiling. Everything else passes through exactly as planned.
        """
        sensors, limit_w, invert = self._phase_limit_settings()
        if not sensors or limit_w is None or not batteries:
            return scaled, False

        changed = False
        for battery in batteries:
            name = str(battery.get("name") or battery.get("setpoint_entity") or "")
            if name not in scaled:
                continue
            raw_phase = battery.get("phase")
            try:
                phase = int(raw_phase) if raw_phase is not None else 0
            except (TypeError, ValueError):
                continue
            if phase < 1 or phase > 3:
                continue
            phase_power = self._phase_power(sensors, phase, invert)
            if phase_power is None:
                continue
            own = clamp_battery_power(scaled[name], battery)
            limited = phase_limit_clamp(
                scaled[name],
                phase_power,
                phase_limit_w=limit_w,
                max_charge_w=float(battery.get("max_charge_kw", 0.0)) * 1000,
                max_discharge_w=float(battery.get("max_discharge_kw", 0.0)) * 1000,
            )
            # phase_limit_clamp applies the battery's own limits too; only a deviation
            # that goes past them came from the phase ceiling.
            if abs(limited - own) > 0.5:
                scaled[name] = limited
                changed = True
        return scaled, changed

    def _phase_limit_breached(self, batteries: list[dict[str, Any]]) -> bool:
        """True when a phase carrying a battery is already outside its ceiling."""
        sensors, limit_w, invert = self._phase_limit_settings()
        if not sensors or limit_w is None:
            return False
        for battery in batteries:
            raw_phase = battery.get("phase")
            try:
                phase = int(raw_phase) if raw_phase is not None else 0
            except (TypeError, ValueError):
                continue
            if phase < 1 or phase > 3:
                continue
            phase_power = self._phase_power(sensors, phase, invert)
            if phase_power is not None and abs(phase_power) > limit_w:
                return True
        return False

    def _zero_grid_adjustment(
        self,
        base_power_w: float,
        interval: dict[str, Any] | None,
        batteries: list[dict[str, Any]],
    ) -> float | None:
        """Return a setpoint corrected to the interval's planned grid target.

        The plan's own grid target is used, so self-consumption intervals target
        zero while arbitrage intervals follow their planned import/export. A
        battery explicitly marked idle (no charge/discharge) is never corrected.
        Limits are summed across the configured batteries: the correction is an
        aggregate for the whole fleet and is split further down.
        """
        if not interval or not batteries:
            return None
        if (
            float(interval.get("battery_charge_kwh", 0.0)) <= 1e-6
            and float(interval.get("battery_discharge_kwh", 0.0)) <= 1e-6
        ):
            # Explicitly idle: do not invent battery activity.
            return None
        config = self.coordinator.data.config if self.coordinator.data else {}
        grid = config.get("grid") or {}
        entity_id = grid.get("power_sensor_entity")
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            grid_w = float(state.state)
        except ValueError:
            return None
        if grid.get("power_sensor_invert"):
            grid_w = -grid_w

        start = parse_datetime(interval["start"])
        end = parse_datetime(interval["end"])
        hours = max((end - start).total_seconds() / 3600, 1e-6)
        target_w = (
            float(interval.get("grid_import_kwh", 0.0))
            - float(interval.get("grid_export_kwh", 0.0))
        ) / hours * 1000

        return grid_corrected_power(
            base_power_w,
            grid_w,
            target_w,
            max_charge_w=sum(
                float(battery.get("max_charge_kw", 0.0)) * 1000
                for battery in batteries
            ),
            max_discharge_w=sum(
                float(battery.get("max_discharge_kw", 0.0)) * 1000
                for battery in batteries
            ),
            deadband_w=float(grid.get("zero_grid_deadband_w", 30.0)),
            max_step_w=float(grid.get("zero_grid_max_step_w", 1000.0)),
            last_power_w=self._last_power_w,
            minimum_power_w=sum(
                float(battery.get("minimum_power_kw", 0.0)) * 1000
                for battery in batteries
            ),
        )

    def _control_settings(self) -> dict[str, float]:
        """Resilience knobs, overridable from the engine's config."""
        config = self.coordinator.data.config if self.coordinator.data else {}
        control = (config or {}).get("control") or {}

        def number(key: str, default: float) -> float:
            try:
                return float(control.get(key, default))
            except (TypeError, ValueError):
                return default

        return {
            "max_plan_age_minutes": number(
                "max_plan_age_minutes", DEFAULT_MAX_PLAN_AGE_MINUTES
            ),
            "soc_mismatch_pct": number("soc_mismatch_pct", DEFAULT_SOC_MISMATCH_PCT),
            "refresh_retry_seconds": number(
                "refresh_retry_seconds", DEFAULT_REFRESH_RETRY.total_seconds()
            ),
        }

    def _plan_usable(self, plan: dict[str, Any] | None, now: datetime) -> bool:
        """True while the plan still says what to do at ``now``.

        Age is deliberately not part of this. A plan whose interval still covers
        ``now`` is the best instruction on hand, and the SOC guard, the battery
        limits, the phase ceiling and the P1 correction still shape what is written.
        Only a plan with no interval for now leaves nothing to drive.
        """
        return bool(plan) and current_interval(plan, now) is not None

    def _plan_soc_mismatch(
        self,
        plan: dict[str, Any] | None,
        batteries: list[dict[str, Any]],
        now: datetime,
        threshold_pct: float = DEFAULT_SOC_MISMATCH_PCT,
    ) -> bool:
        """True when any battery's SOC no longer matches the plan's trajectory."""
        if not plan or not batteries:
            return False
        for battery in batteries:
            if not battery.get("soc_entity"):
                continue
            actual = self._live_soc_pct(battery)
            expected = plan_expected_soc(plan, battery, now)
            if actual is None or expected is None:
                continue
            if abs(actual - expected) > threshold_pct:
                return True
        return False

    def _audit_add(
        self,
        action: str,
        *,
        reason: str,
        power_w: float | None,
        mode: str | None,
        batteries: list[dict[str, Any]] | None = None,
    ) -> None:
        now = dt_util.now()
        plan = self.coordinator.data.plan if self.coordinator.data else None
        entry = {
            "at": now.isoformat(),
            "action": action,
            "reason": reason,
            "power_w": power_w,
            "mode": mode,
            "plan_id": plan.get("id") if plan else None,
            "interval_start": (
                self._last_interval_start.isoformat()
                if self._last_interval_start
                else None
            ),
        }
        if batteries:
            entry["batteries"] = batteries
        self._audit.append(entry)
        del self._audit[:-50]
        self.hass.bus.async_fire(f"{DOMAIN}_control_{action}", entry)

    async def async_set_armed(self, armed: bool) -> None:
        async with self._lock:
            if armed == self._armed:
                return
            self._armed = armed
            self._last_fallback_reason = None
            if not armed:
                await self._fallback("disarmed")
                self._clear_disarmed()
            else:
                self._fallback_applied = False
                self._force_refresh = any(
                    battery.get("soc_entity") for battery in self._batteries()
                )
                self._status = "waiting"
                self._notify()
                await self._async_tick()

    async def async_tick(self, _now: datetime | None = None) -> None:
        async with self._lock:
            await self._async_tick()

    async def _async_tick(self) -> None:
        if not self._armed:
            if not self._fallback_applied:
                await self._fallback("disarmed")
            return

        if not self.coordinator.data:
            self._status = "no_data"
            self._notify()
            return

        data = self.coordinator.data
        plan = data.plan
        batteries = self._batteries()
        if not batteries:
            self._status = "not_configured"
            self._notify()
            return

        now = dt_util.now()
        settings = self._control_settings()
        try:
            if self._plan_soc_mismatch(
                plan, batteries, now, settings["soc_mismatch_pct"]
            ):
                # One forced re-solve per interval: a discharge hour drifts past the
                # threshold routinely, and every forced refresh is a chance to hit a
                # provider hiccup.
                interval_key = (current_interval(plan, now) or {}).get("start")
                if interval_key != self._mismatch_forced_for:
                    self._mismatch_forced_for = interval_key
                    self._force_refresh = True
        except ControlError as error:
            self._last_error = str(error)
            self._status = "error"
            _LOGGER.error("Battery SOC check failed: %s", error)
            await self._fallback("soc_unavailable")
            self._armed = False
            self._report_disarmed("soc_unavailable")
            self._notify()
            return

        age = plan_age_seconds(plan, now)
        minutes = int((plan or {}).get("interval_minutes", 15))
        forced = self._force_refresh
        self._force_refresh = False
        if forced:
            self._last_refresh = None
        needs_refresh = (
            forced
            or plan is None
            or age is None
            or age > max(minutes * 60, 900)
            or current_interval(plan, now) is None
        )
        trigger = (
            "forced"
            if forced
            else "no_plan"
            if plan is None
            else "no_age"
            if age is None
            else f"age={age:.0f}s"
            if age > max(minutes * 60, 900)
            else "no_interval"
        )
        if needs_refresh:
            refreshed = await self._refresh(now)
            data = self.coordinator.data
            plan = data.plan if data else None
            if not refreshed:
                if self._plan_usable(plan, now):
                    # The refresh failed but the plan we already have still covers
                    # now: keep driving the batteries instead of disarming.
                    self._last_refresh = now - REFRESH_THROTTLE + timedelta(
                        seconds=settings["refresh_retry_seconds"]
                    )
                    _LOGGER.warning(
                        "Plan refresh failed (%s); continuing on plan %s until %s"
                        " [trigger=%s]",
                        self._last_error,
                        (plan or {}).get("id"),
                        (plan or {}).get("horizon_end"),
                        trigger,
                    )
                    self._report_refresh_failed(self._last_error, trigger)
                    self._status = "applied" if self._last_apply else "waiting"
                else:
                    _LOGGER.warning(
                        "Disarming: no usable plan (%s) [trigger=%s]", self._last_error, trigger
                    )
                    await self._fallback("refresh_failed")
                    self._armed = False
                    self._report_disarmed("refresh_failed")
                    self._notify()
                    return

        decision = decide_control(
            plan,
            data.health if data else None,
            data.config if data else None,
            now,
            armed=self._armed,
            last_interval_start=self._last_interval_start,
            last_power_w=self._last_plan_power_w,
            max_age_seconds=(
                COVERED_PLAN_MAX_AGE_SECONDS
                if current_interval(plan, now) is not None
                else max(2 * minutes * 60, 1800)
            ),
        )

        interval = current_interval(plan, now)
        adjusted = None
        if decision.action in ("apply", "none"):
            try:
                correction_base = (
                    self._last_power_w
                    if self._last_power_w is not None
                    else 0.0
                )
                adjusted = self._zero_grid_adjustment(
                    correction_base, interval, batteries
                )
            except ControlError as error:
                self._last_error = str(error)
                self._status = "error"
                _LOGGER.error("Zero-grid correction failed: %s", error)
                await self._fallback("grid_control_failed")
                self._armed = False
                self._report_disarmed("grid_control_failed")
                self._notify()
                return

        if decision.action == "apply":
            await self._apply(
                decision,
                batteries,
                interval=interval,
                power_w=adjusted if adjusted is not None else decision.power_w,
                plan_power_w=decision.power_w,
                interval_minutes=minutes,
            )
        elif decision.action == "none" and (
            adjusted is not None or self._phase_limit_breached(batteries)
        ):
            await self._apply(
                decision,
                batteries,
                interval=interval,
                power_w=adjusted,
                plan_power_w=decision.power_w,
                record_plan=False,
                interval_minutes=minutes,
            )
        elif decision.action == "fallback":
            if (
                not self._fallback_applied
                or self._last_fallback_reason != decision.reason
            ):
                await self._fallback(decision.reason)
        elif decision.action == "blocked":
            self._status = f"blocked:{decision.reason}"
            self._notify()
        else:
            self._status = "applied" if self._last_apply else "waiting"
            self._notify()

    async def _refresh(self, now: datetime) -> bool:
        if self._last_refresh and now - self._last_refresh < REFRESH_THROTTLE:
            return True
        self._last_refresh = now
        batteries = self._batteries()
        try:
            socs = self._live_socs_pct(batteries)
            primary = None
            if batteries:
                primary = socs.get(str(batteries[0].get("name") or ""))
            await self.coordinator.api.async_optimize(
                battery_soc_pct=primary,
                battery_socs_pct=socs or None,
            )
            await self.coordinator.async_request_refresh()
            self._last_error = None
            self._clear_refresh_failed()
            return True
        except Exception as error:  # noqa: BLE001 - control must keep running
            self._last_error = str(error)
            self._status = "refresh_failed"
            self._notify()
            _LOGGER.warning("Plan refresh failed: %s", error)
            return False

    def _apply_soc_guard(
        self,
        decision: ControlDecision,
        battery: dict[str, Any],
    ) -> ControlDecision:
        soc_entity = battery.get("soc_entity")
        if not soc_entity:
            return decision
        state = self.hass.states.get(soc_entity)
        if state is None or state.state in ("unknown", "unavailable"):
            raise ControlError(f"SOC entity {soc_entity} is unavailable")
        try:
            soc_pct = float(state.state)
        except ValueError as error:
            raise ControlError(f"SOC entity {soc_entity} is not numeric") from error
        power = clamp_power_for_soc(
            decision.power_w,
            soc_pct,
            float(battery.get("min_soc_pct", 0)),
            float(battery.get("max_soc_pct", 100)),
        )
        if power == decision.power_w:
            return decision
        return ControlDecision(
            action="apply",
            power_w=power,
            mode=desired_mode(battery, power),
            reason="soc_limit",
            interval_start=decision.interval_start,
        )

    async def _apply(
        self,
        decision: ControlDecision,
        batteries: list[dict[str, Any]],
        *,
        interval: dict[str, Any] | None = None,
        power_w: float | None = None,
        plan_power_w: float | None = None,
        record_plan: bool = True,
        interval_minutes: int = 15,
    ) -> None:
        """Write the interval's setpoint to every configured battery."""
        aggregate = decision.power_w if power_w is None else power_w
        correction_reason = decision.reason
        if abs(aggregate - decision.power_w) > 1e-6:
            correction_reason = "zero_grid"
        targets = planned_battery_powers(interval, batteries, interval_minutes)
        if not targets:
            targets = {
                str(battery.get("name") or battery.get("setpoint_entity") or ""): 0.0
                for battery in batteries
            }
        scaled = allocate_battery_powers(targets, aggregate, batteries)
        scaled, phase_limited = self._apply_phase_limits(scaled, batteries)
        if phase_limited:
            # The plan and the P1 correction asked for something a phase cannot carry.
            correction_reason = "phase_limit"

        written: list[dict[str, Any]] = []
        failures: list[str] = []
        for battery in batteries:
            name = str(battery.get("name") or battery.get("setpoint_entity") or "")
            power = clamp_battery_power(scaled.get(name, 0.0), battery)
            reason = correction_reason
            if abs(power - aggregate) > 1e-6:
                reason = (
                    "split" if correction_reason in ("plan", "zero_grid") else reason
                )
            battery_decision = ControlDecision(
                action="apply",
                power_w=power,
                mode=desired_mode(battery, power),
                reason=reason,
                interval_start=decision.interval_start,
            )
            try:
                battery_decision = self._apply_soc_guard(battery_decision, battery)
                await self._write_and_verify(battery_decision, battery)
            except Exception as error:  # noqa: BLE001 - one battery must not stop others
                failures.append(f"{name}: {error}")
                _LOGGER.error("Battery control failed for %s: %s", name, error)
                continue
            written.append(
                {
                    "name": name,
                    "power_w": round(battery_decision.power_w, 1),
                    "mode": battery_decision.mode,
                    "reason": battery_decision.reason,
                }
            )

        if not written:
            self._last_error = "; ".join(failures) or "no battery accepted the setpoint"
            self._status = "error"
            self._audit_add(
                "failed",
                reason=self._last_error,
                power_w=aggregate,
                mode=None,
            )
            _LOGGER.error("Battery control failed: %s", self._last_error)
            self._armed = False
            await self._fallback("write_failed")
            self._notify()
            return

        self._last_error = "; ".join(failures) if failures else None
        self._last_interval_start = decision.interval_start
        self._last_power_w = round(
            sum(float(entry["power_w"]) for entry in written), 1
        )
        if record_plan:
            self._last_plan_power_w = (
                decision.power_w if plan_power_w is None else plan_power_w
            )
        self._last_mode = written[0]["mode"] if len(written) == 1 else None
        self._last_apply = dt_util.now()
        self._fallback_applied = False
        self._status = "applied"
        self._clear_disarmed()
        self._audit_add(
            "applied",
            reason=decision.reason,
            power_w=self._last_power_w,
            mode=self._last_mode,
            batteries=written,
        )
        self._notify()

    async def _write_and_verify(
        self,
        decision: ControlDecision,
        battery: dict[str, Any],
    ) -> None:
        mode_entity = battery.get("mode_entity")
        setpoint_entity = battery.get("setpoint_entity")
        feedback_entity = battery.get("setpoint_feedback_entity")
        power = round(decision.power_w, 1)
        mode = decision.mode if mode_entity else None
        write_power = setpoint_write_value(
            power,
            unsigned=bool(battery.get("setpoint_is_unsigned")),
            invert=bool(battery.get("invert_setpoint")),
        )

        await self._ensure_control_mode(battery)
        if setpoint_entity:
            await self._wait_for_available(setpoint_entity)
        if mode_entity:
            await self._wait_for_available(mode_entity)

        for attempt in range(2):
            if abs(power) > 1:
                if mode:
                    await self._set_mode(mode_entity, mode)
                await self._set_power(setpoint_entity, write_power)
            else:
                await self._set_power(setpoint_entity, 0)
                if mode:
                    await self._set_mode(mode_entity, mode)

            await asyncio.sleep(0.2)
            try:
                await self._verify(
                    feedback_entity or setpoint_entity,
                    write_power,
                    mode_entity,
                    mode,
                )
                return
            except ControlError:
                if attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                raise

    async def async_optimize_live(self) -> bool:
        """Force a plan refresh using the live battery SOC."""
        async with self._lock:
            self._last_refresh = None
            return await self._refresh(dt_util.now())

    async def _ensure_control_mode(self, battery: dict[str, Any]) -> None:
        switch_entity = battery.get("control_switch_entity")
        if switch_entity:
            state = self.hass.states.get(switch_entity)
            if state is None or state.state != "on":
                await self._set_switch(switch_entity, True)
                await asyncio.sleep(0.2)
                state = self.hass.states.get(switch_entity)
                if state is None or state.state != "on":
                    raise ControlError(f"{switch_entity} did not turn on")

        entity_id = battery.get("control_mode_entity")
        value = battery.get("control_mode_value")
        if not entity_id or not value:
            return
        state = self.hass.states.get(entity_id)
        if state is not None and state.state == value:
            return
        await self._set_mode(entity_id, value)
        await asyncio.sleep(0.2)
        state = self.hass.states.get(entity_id)
        if state is None or state.state != value:
            raise ControlError(
                f"{entity_id} reported {state.state if state else 'missing'}, "
                f"expected {value!r}"
            )

    async def _wait_for_available(
        self,
        entity_id: str,
        timeout: float = 10.0,
    ) -> None:
        """Wait for vendor entities that only become available after a mode change."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state not in ("unknown", "unavailable"):
                return
            await asyncio.sleep(0.5)
        raise ControlError(f"{entity_id} did not become available")

    async def _set_switch(self, entity_id: str, on: bool) -> None:
        domain = entity_id.split(".", 1)[0]
        if domain not in ("switch", "input_boolean"):
            raise ControlError(
                f"Unsupported control switch domain {domain!r}; "
                "use a switch or input_boolean entity"
            )
        await self.hass.services.async_call(
            domain,
            "turn_on" if on else "turn_off",
            {"entity_id": entity_id},
            blocking=True,
        )

    async def _set_power(self, entity_id: str | None, power_w: float) -> None:
        if not entity_id:
            raise ControlError("Battery setpoint entity is not configured")
        domain = entity_id.split(".", 1)[0]
        if domain not in ("input_number", "number"):
            raise ControlError(
                f"Unsupported setpoint entity domain {domain!r}; "
                "use a number or input_number entity"
            )
        await self.hass.services.async_call(
            domain,
            "set_value",
            {"entity_id": entity_id, "value": round(power_w, 1)},
            blocking=True,
        )

    async def _set_mode(self, entity_id: str, mode: str) -> None:
        domain = entity_id.split(".", 1)[0]
        if domain not in ("input_select", "select"):
            raise ControlError(
                f"Unsupported mode entity domain {domain!r}; "
                "use a select or input_select entity"
            )
        await self.hass.services.async_call(
            domain,
            "select_option",
            {"entity_id": entity_id, "option": mode},
            blocking=True,
        )

    async def _verify(
        self,
        setpoint_entity: str,
        power_w: float,
        mode_entity: str | None,
        mode: str | None,
    ) -> None:
        state = self.hass.states.get(setpoint_entity)
        if state is None or state.state in ("unknown", "unavailable"):
            raise ControlError(f"{setpoint_entity} is unavailable")
        try:
            actual = float(state.state)
        except ValueError as error:
            raise ControlError(f"{setpoint_entity} is not numeric") from error
        tolerance = max(POWER_TOLERANCE_W, abs(power_w) * 0.05)
        if abs(actual - power_w) > tolerance:
            raise ControlError(
                f"{setpoint_entity} reported {actual} W, expected {power_w} W"
            )
        if mode_entity and mode:
            mode_state = self.hass.states.get(mode_entity)
            if mode_state is None or mode_state.state != mode:
                raise ControlError(
                    f"{mode_entity} reported {mode_state.state if mode_state else 'missing'}, "
                    f"expected {mode!r}"
                )

    async def _fallback(self, reason: str) -> None:
        if self._fallback_applied and self._last_fallback_reason == reason:
            return
        self._fallback_applied = True
        self._last_fallback_reason = reason
        self._last_interval_start = None
        self._last_power_w = 0.0
        self._last_plan_power_w = None
        self._last_mode = None
        for battery in self._batteries():
            if not battery.get("setpoint_entity"):
                continue
            try:
                await self._set_power(battery.get("setpoint_entity"), 0)
                if battery.get("mode_entity") and battery.get("mode_idle"):
                    await self._set_mode(
                        battery["mode_entity"], battery["mode_idle"]
                    )
                if battery.get("control_mode_entity") and battery.get(
                    "control_mode_fallback"
                ):
                    await self._set_mode(
                        battery["control_mode_entity"],
                        battery["control_mode_fallback"],
                    )
                if battery.get("control_switch_entity"):
                    await self._set_switch(battery["control_switch_entity"], False)
            except Exception as error:  # noqa: BLE001 - fallback must not raise
                _LOGGER.warning(
                    "Battery fallback failed for %s: %s",
                    battery.get("name"),
                    error,
                )
                self._last_error = str(error)
        self._status = f"fallback:{reason}"
        self._audit_add("fallback", reason=reason, power_w=0, mode=None)
        self._notify()

    async def async_shutdown(self) -> None:
        async with self._lock:
            if self._armed or self._last_power_w not in (None, 0):
                await self._fallback("shutdown")
            self._armed = False
            self._notify()
