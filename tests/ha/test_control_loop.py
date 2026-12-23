"""Battery controller live-SOC tests."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.core import ServiceCall
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.daeo.const import DOMAIN
from custom_components.daeo.control_loop import BatteryController


def battery_config() -> dict:
    return {
        "name": "Battery",
        "capacity_kwh": 7.2,
        "max_charge_kw": 1.2,
        "max_discharge_kw": 1.2,
        "efficiency": 0.95,
        "min_soc_pct": 20.0,
        "max_soc_pct": 100.0,
        "soc_entity": "sensor.battery_soc",
        "setpoint_entity": "input_number.battery_setpoint",
        "mode_entity": "input_select.battery_mode",
        "mode_charge": "charge",
        "mode_discharge": "discharge",
        "mode_idle": "idle",
    }


def plan_payload(
    soc_pct: float,
    *,
    now=None,
    grid_import_kwh: float = 0.0,
    grid_export_kwh: float = 0.0,
    battery_discharge_kwh: float = 0.143,
) -> dict:
    now = now or dt_util.now()
    start = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    return {
        "id": "plan_soc_test",
        "created_at": now.isoformat(),
        "horizon_start": start.isoformat(),
        "horizon_end": (start + timedelta(minutes=15)).isoformat(),
        "interval_minutes": 15,
        "currency": "EUR",
        "intervals": [
            {
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=15)).isoformat(),
                "price_import_eur_kwh": 0.25,
                "price_export_eur_kwh": 0.0,
                "load_kwh": 0.143,
                "pv_kwh": 0.0,
                "battery_charge_kwh": 0.0,
                "battery_discharge_kwh": battery_discharge_kwh,
                "soc_pct": soc_pct,
                "ev_kwh": 0.0,
                "boiler_kwh": 0.0,
                "heat_pump_kwh": 0.0,
                "machine_kwh": 0.0,
                "grid_import_kwh": grid_import_kwh,
                "grid_export_kwh": grid_export_kwh,
                "cost_eur": 0.0,
                "reason": "idle",
                "explanation": "test",
            }
        ],
        "summary": {
            "cost_eur": 0.0,
            "baseline_cost_eur": 0.0,
            "savings_eur": 0.0,
            "import_kwh": 0.0,
            "export_kwh": 0.0,
            "pv_kwh": 0.0,
            "load_kwh": 0.143,
            "battery_cycles": 0.01,
            "terminal_soc_value_eur": 0.0,
        },
        "solver": {
            "name": "cbc",
            "status": "optimal",
            "runtime_ms": 1,
            "objective_eur": 0.0,
            "mip_gap": 0.0,
        },
        "config_hash": "a" * 64,
        "sources": {"prices": "test", "pv": "test", "load": "recorder"},
    }


class FakeApi:
    def __init__(self) -> None:
        self.soc_values: list[float | None] = []
        self.soc_maps: list[dict[str, float] | None] = []
        self.fail_with: Exception | None = None

    async def async_optimize(
        self,
        battery_soc_pct: float | None = None,
        battery_socs_pct: dict[str, float] | None = None,
    ) -> dict:
        self.soc_values.append(battery_soc_pct)
        self.soc_maps.append(battery_socs_pct)
        if self.fail_with is not None:
            raise self.fail_with
        return {}


class FakeCoordinator:
    def __init__(
        self,
        plan: dict,
        live_plan: dict,
        grid: dict | None = None,
        batteries: list[dict] | None = None,
    ) -> None:
        config = {"batteries": batteries or [battery_config()]}
        if grid:
            config["grid"] = grid
        self.data = SimpleNamespace(
            plan=plan,
            health={"config_hash": "a" * 64},
            config=config,
        )
        self.live_plan = live_plan
        self.api = FakeApi()

    async def async_request_refresh(self) -> None:
        self.data.plan = self.live_plan


@pytest.mark.asyncio
async def test_arm_forces_live_soc_plan_when_plan_soc_is_from_default(hass) -> None:
    """A plan built with the default 50% SOC must be replaced before applying."""
    now = dt_util.now()
    old_plan = plan_payload(47.9, now=now)  # implies ~50% initial SOC
    live_plan = plan_payload(27.0, now=now)  # 29% initial minus 0.143 kWh
    coordinator = FakeCoordinator(old_plan, live_plan)

    hass.states.async_set("sensor.battery_soc", "29")
    hass.states.async_set("input_number.battery_setpoint", "0")
    hass.states.async_set("input_select.battery_mode", "idle")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    async def select_option(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("input_select", "select_option", select_option)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    assert coordinator.api.soc_values == [29.0]
    assert controller.armed is True
    assert controller.status == "applied"
    assert controller.last_power_w == -572.0
    assert hass.states.get("input_number.battery_setpoint").state == "-572.0"
    assert hass.states.get("input_select.battery_mode").state == "discharge"


@pytest.mark.asyncio
async def test_arm_refuses_when_configured_soc_is_unavailable(hass) -> None:
    """Never reuse the 50% default when a configured SOC entity is unavailable."""
    now = dt_util.now()
    plan = plan_payload(47.9, now=now)
    coordinator = FakeCoordinator(plan, plan)

    hass.states.async_set("sensor.battery_soc", "unavailable")
    hass.states.async_set("input_number.battery_setpoint", "0")
    hass.states.async_set("input_select.battery_mode", "idle")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    async def select_option(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("input_select", "select_option", select_option)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    assert controller.armed is False
    assert controller.last_error is not None
    assert coordinator.api.soc_values == []
    assert hass.states.get("input_number.battery_setpoint").state in ("0", "0.0")


@pytest.mark.asyncio
async def test_zero_grid_correction_uses_live_p1_power(hass) -> None:
    """In a zero-grid interval, the P1 error is added to the planned setpoint."""
    now = dt_util.now()
    old_plan = plan_payload(47.9, now=now)
    live_plan = plan_payload(27.0, now=now)
    coordinator = FakeCoordinator(
        old_plan,
        live_plan,
        {
            "power_sensor_entity": "sensor.grid_power",
            "power_sensor_invert": False,
            "zero_grid_deadband_w": 30,
            "zero_grid_max_step_w": 2000,
        },
    )

    hass.states.async_set("sensor.battery_soc", "29")
    hass.states.async_set("sensor.grid_power", "500")
    hass.states.async_set("input_number.battery_setpoint", "0")
    hass.states.async_set("input_select.battery_mode", "idle")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    async def select_option(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("input_select", "select_option", select_option)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    # First correction starts from the last applied setpoint (0 W), not the plan base.
    assert controller.last_power_w == -500.0
    assert hass.states.get("input_number.battery_setpoint").state == "-500.0"
    assert hass.states.get("input_select.battery_mode").state == "discharge"


@pytest.mark.asyncio
async def test_grid_correction_follows_planned_grid_target(hass) -> None:
    """A planned grid target of 800 W is followed instead of forcing zero."""
    now = dt_util.now()
    old_plan = plan_payload(47.9, now=now, grid_import_kwh=0.2)
    live_plan = plan_payload(27.0, now=now, grid_import_kwh=0.2)
    coordinator = FakeCoordinator(
        old_plan,
        live_plan,
        {
            "power_sensor_entity": "sensor.grid_power",
            "zero_grid_deadband_w": 30,
            "zero_grid_max_step_w": 2000,
        },
    )

    hass.states.async_set("sensor.battery_soc", "29")
    hass.states.async_set("sensor.grid_power", "500")
    hass.states.async_set("input_number.battery_setpoint", "0")
    hass.states.async_set("input_select.battery_mode", "idle")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    async def select_option(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("input_select", "select_option", select_option)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    # Planned target is 800 W import. Last applied is 0 W and actual is 500 W,
    # so charge 300 W to reach the target.
    assert controller.last_power_w == 300.0
    assert hass.states.get("input_number.battery_setpoint").state == "300.0"


@pytest.mark.asyncio
async def test_grid_correction_skips_explicitly_idle_battery(hass) -> None:
    """An idle plan interval must not be turned into battery activity."""
    now = dt_util.now()
    old_plan = plan_payload(47.9, now=now, battery_discharge_kwh=0.0)
    live_plan = plan_payload(29.0, now=now, battery_discharge_kwh=0.0)
    coordinator = FakeCoordinator(
        old_plan,
        live_plan,
        {"power_sensor_entity": "sensor.grid_power"},
    )

    hass.states.async_set("sensor.battery_soc", "29")
    hass.states.async_set("sensor.grid_power", "500")
    hass.states.async_set("input_number.battery_setpoint", "0")
    hass.states.async_set("input_select.battery_mode", "idle")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    async def select_option(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("input_select", "select_option", select_option)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    assert controller.last_power_w == 0.0
    assert hass.states.get("input_number.battery_setpoint").state in ("0", "0.0")


def two_battery_config() -> list[dict]:
    first = battery_config()
    first["name"] = "One"
    second = battery_config()
    second.update(
        {
            "name": "Two",
            "max_charge_kw": 2.3,
            "max_discharge_kw": 2.3,
            "soc_entity": "sensor.battery_two_soc",
            "setpoint_entity": "input_number.battery_two_setpoint",
            "mode_entity": "input_select.battery_two_mode",
        }
    )
    return [first, second]


@pytest.mark.asyncio
async def test_control_writes_every_configured_battery(hass) -> None:
    """Both batteries get their own share of the planned interval."""
    now = dt_util.now()
    plan = plan_payload(27.0, now=now)
    plan["intervals"][0]["batteries"] = [
        {"name": "One", "charge_kwh": 0.0, "discharge_kwh": 0.10, "soc_pct": 27.0},
        {"name": "Two", "charge_kwh": 0.0, "discharge_kwh": 0.043, "soc_pct": 55.0},
    ]
    coordinator = FakeCoordinator(plan, plan, batteries=two_battery_config())

    hass.states.async_set("sensor.battery_soc", "29")
    hass.states.async_set("sensor.battery_two_soc", "57")
    hass.states.async_set("input_number.battery_setpoint", "0")
    hass.states.async_set("input_number.battery_two_setpoint", "0")
    hass.states.async_set("input_select.battery_mode", "idle")
    hass.states.async_set("input_select.battery_two_mode", "idle")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    async def select_option(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("input_select", "select_option", select_option)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    assert controller.status == "applied"
    assert hass.states.get("input_number.battery_setpoint").state == "-400.0"
    assert hass.states.get("input_number.battery_two_setpoint").state == "-172.0"
    assert hass.states.get("input_select.battery_two_mode").state == "discharge"
    assert controller.last_power_w == -572.0
    # Both live SOCs travel to the engine, not just the first battery's.
    assert coordinator.api.soc_maps[-1] == {"One": 29.0, "Two": 57.0}


def _prepare_entities(hass, soc: str = "29") -> None:
    """Register the helper services and seed the entity states the tests use."""
    hass.states.async_set("sensor.battery_soc", soc)
    hass.states.async_set("input_number.battery_setpoint", "0")
    hass.states.async_set("input_select.battery_mode", "idle")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    async def select_option(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("input_select", "select_option", select_option)


@pytest.mark.asyncio
async def test_refresh_failure_keeps_driving_the_current_plan(hass) -> None:
    """A provider hiccup must not zero the fleet while the plan still covers now."""
    now = dt_util.now()
    plan = plan_payload(27.0, now=now)
    coordinator = FakeCoordinator(plan, plan)
    coordinator.api.fail_with = RuntimeError(
        'Engine returned HTTP 502: {"error":{"code":"provider_error"}}'
    )
    _prepare_entities(hass)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    assert controller.armed is True
    assert controller.status == "applied"
    # -0.143 kWh over 15 minutes is a 572 W discharge, taken from the existing plan.
    assert float(hass.states.get("input_number.battery_setpoint").state) == pytest.approx(
        -572.0
    )
    issues = ir.async_get(hass).issues
    assert (DOMAIN, "control_disarmed") not in issues
    refresh_issue = issues[(DOMAIN, "refresh_failed")]
    assert "502" in refresh_issue.translation_placeholders["error"]


@pytest.mark.asyncio
async def test_refresh_failure_on_an_aged_plan_keeps_driving(hass) -> None:
    """An old plan that still covers now keeps control armed; age alone never disarms."""
    now = dt_util.now()
    plan = plan_payload(27.0, now=now)
    plan["created_at"] = (now - timedelta(hours=3)).isoformat()
    interval = plan["intervals"][0]
    interval["start"] = (now - timedelta(hours=2)).isoformat()
    interval["end"] = (now + timedelta(hours=2)).isoformat()
    coordinator = FakeCoordinator(plan, plan)
    coordinator.api.fail_with = RuntimeError(
        'Engine returned HTTP 502: {"error":{"code":"provider_error"}}'
    )
    _prepare_entities(hass)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    assert controller.armed is True
    assert controller.status == "applied"
    assert float(hass.states.get("input_number.battery_setpoint").state) == pytest.approx(
        -572.0
    )
    issues = ir.async_get(hass).issues
    assert (DOMAIN, "control_disarmed") not in issues
    assert (DOMAIN, "refresh_failed") in issues


@pytest.mark.asyncio
async def test_refresh_failure_without_a_usable_plan_disarms(hass) -> None:
    """With no plan covering the current interval, control still fails safe."""
    now = dt_util.now()
    stale = plan_payload(27.0, now=now - timedelta(hours=3))
    coordinator = FakeCoordinator(stale, stale)
    coordinator.api.fail_with = RuntimeError("Engine returned HTTP 502")
    _prepare_entities(hass)

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    assert controller.armed is False
    assert controller.status == "fallback:refresh_failed"
    assert float(hass.states.get("input_number.battery_setpoint").state) == 0.0
    issues = ir.async_get(hass).issues
    assert (DOMAIN, "control_disarmed") in issues
    assert issues[(DOMAIN, "control_disarmed")].translation_placeholders == {
        "reason": "refresh_failed"
    }


@pytest.mark.asyncio
async def test_soc_mismatch_forces_one_refresh_per_interval(hass) -> None:
    """Drifting SOC re-solves once per interval, not on every tick."""
    now = dt_util.now()
    plan = plan_payload(27.0, now=now)
    coordinator = FakeCoordinator(plan, plan)
    _prepare_entities(hass, soc="27")

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)
    after_arm = len(coordinator.api.soc_values)

    # SOC now sits 22 points below the plan's trajectory: that forces a re-solve.
    hass.states.async_set("sensor.battery_soc", "5")
    await controller.async_tick()
    after_mismatch = len(coordinator.api.soc_values)
    assert after_mismatch > after_arm, "the SOC drift should force a re-solve"

    await controller.async_tick()
    await controller.async_tick()
    assert len(coordinator.api.soc_values) == after_mismatch


@pytest.mark.asyncio
async def test_hourly_plan_survives_a_failed_refresh(hass) -> None:
    """An hourly plan is legitimately ~an hour old; a hiccup must not disarm on age."""
    now = dt_util.now()
    start = now.replace(minute=0, second=0, microsecond=0)
    plan = plan_payload(27.0, now=now)
    plan["interval_minutes"] = 60
    plan["intervals"][0]["start"] = start.isoformat()
    plan["intervals"][0]["end"] = (start + timedelta(minutes=60)).isoformat()
    plan["horizon_start"] = start.isoformat()
    plan["horizon_end"] = (start + timedelta(minutes=60)).isoformat()
    # Solved 50 minutes ago: past the flat 30-minute default, inside one hourly cadence.
    plan["created_at"] = (now - timedelta(minutes=50)).isoformat()

    coordinator = FakeCoordinator(plan, plan)
    coordinator.api.fail_with = RuntimeError("Engine returned HTTP 502")
    _prepare_entities(hass, soc="27")

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    assert controller.armed is True
    assert controller.status == "applied"
    issues = ir.async_get(hass).issues
    assert (DOMAIN, "control_disarmed") not in issues
    assert (DOMAIN, "refresh_failed") in issues


def _two_battery_phase_entities(hass, *, phase_one: str = "400", phase_three: str = "-400") -> None:
    hass.states.async_set("sensor.battery_soc", "29")
    hass.states.async_set("sensor.battery_two_soc", "57")
    hass.states.async_set("input_number.battery_setpoint", "0")
    hass.states.async_set("input_number.battery_two_setpoint", "0")
    hass.states.async_set("input_select.battery_mode", "idle")
    hass.states.async_set("input_select.battery_two_mode", "idle")
    hass.states.async_set("sensor.phase_1_power", phase_one)
    hass.states.async_set("sensor.phase_2_power", "0")
    hass.states.async_set("sensor.phase_3_power", phase_three)

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    async def select_option(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("input_select", "select_option", select_option)


def _phase_grid(**overrides) -> dict:
    grid = {
        "phase_power_sensor_entities": [
            "sensor.phase_1_power",
            "sensor.phase_2_power",
            "sensor.phase_3_power",
        ],
        "max_power_per_phase_kw": 5.75,
        "zero_grid_deadband_w": 20,
        "zero_grid_max_step_w": 0,
    }
    grid.update(overrides)
    return grid


@pytest.mark.asyncio
async def test_phase_ceiling_throttles_a_charging_battery(hass) -> None:
    """A phase already over its ceiling has its charging backed off, not rebalanced."""
    now = dt_util.now()
    plan = plan_payload(27.0, now=now, battery_discharge_kwh=0.0)
    interval = plan["intervals"][0]
    interval["battery_charge_kwh"] = 0.5
    interval["batteries"] = [
        {"name": "One", "charge_kwh": 0.25, "discharge_kwh": 0.0, "soc_pct": 27.0},
        {"name": "Two", "charge_kwh": 0.25, "discharge_kwh": 0.0, "soc_pct": 55.0},
    ]
    batteries = two_battery_config()
    batteries[0]["phase"] = 1
    batteries[1]["phase"] = 3
    coordinator = FakeCoordinator(plan, plan, grid=_phase_grid(), batteries=batteries)
    _two_battery_phase_entities(hass, phase_one="6000", phase_three="0")

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    # The plan charges each unit 1000 W. Phase 3 is idle so its unit is untouched;
    # phase 1 already sits at 6000 W, so that unit charges 250 W less instead of
    # being flipped to discharge or having the other phase dragged into it.
    assert float(hass.states.get("input_number.battery_setpoint").state) == pytest.approx(750.0)
    assert hass.states.get("input_select.battery_mode").state == "charge"
    assert float(hass.states.get("input_number.battery_two_setpoint").state) == pytest.approx(
        1000.0
    )
    reasons = {entry["name"]: entry["reason"] for entry in controller.audit[-1]["batteries"]}
    assert reasons["One"] == "phase_limit"


@pytest.mark.asyncio
async def test_phase_ceiling_discharges_an_idle_battery(hass) -> None:
    """An idle unit on an overloaded phase discharges just enough to get under it."""
    now = dt_util.now()
    plan = plan_payload(27.0, now=now, battery_discharge_kwh=0.0)
    plan["intervals"][0]["batteries"] = [
        {"name": "One", "charge_kwh": 0.0, "discharge_kwh": 0.0, "soc_pct": 27.0},
    ]
    batteries = two_battery_config()
    batteries[0]["phase"] = 1
    batteries[1]["phase"] = 3
    coordinator = FakeCoordinator(plan, plan, grid=_phase_grid(), batteries=batteries)
    _two_battery_phase_entities(hass, phase_one="6300", phase_three="0")

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    # 6300 W on phase 1 against a 5750 W ceiling: 550 W of discharge, nothing more.
    assert float(hass.states.get("input_number.battery_setpoint").state) == pytest.approx(-550.0)
    assert hass.states.get("input_select.battery_mode").state == "discharge"


@pytest.mark.asyncio
async def test_phases_are_ignored_without_a_configured_ceiling(hass) -> None:
    """Only the ceiling triggers phase logic; otherwise the plan is untouched."""
    now = dt_util.now()
    plan = plan_payload(27.0, now=now)
    plan["intervals"][0]["batteries"] = [
        {"name": "One", "charge_kwh": 0.0, "discharge_kwh": 0.10, "soc_pct": 27.0},
        {"name": "Two", "charge_kwh": 0.0, "discharge_kwh": 0.043, "soc_pct": 55.0},
    ]
    batteries = two_battery_config()
    batteries[0]["phase"] = 1
    batteries[1]["phase"] = 3
    coordinator = FakeCoordinator(
        plan,
        plan,
        grid=_phase_grid(max_power_per_phase_kw=None),
        batteries=batteries,
    )
    _two_battery_phase_entities(hass, phase_one="6000", phase_three="6000")

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    # Both meters report 6000 W, but no ceiling is configured, so the plan's 400/172 W
    # split is written unchanged — nothing is balanced across phases.
    assert float(hass.states.get("input_number.battery_setpoint").state) == pytest.approx(-400.0)
    assert float(hass.states.get("input_number.battery_two_setpoint").state) == pytest.approx(
        -172.0
    )


def _two_battery_discharge_plan(now) -> dict:
    """Plan whose whole 1000 W discharge sits on battery Two."""
    plan = plan_payload(27.0, now=now, battery_discharge_kwh=0.25)
    plan["intervals"][0]["batteries"] = [
        {"name": "One", "charge_kwh": 0.0, "discharge_kwh": 0.0, "soc_pct": 27.0},
        {"name": "Two", "charge_kwh": 0.0, "discharge_kwh": 0.25, "soc_pct": 55.0},
    ]
    return plan


@pytest.mark.asyncio
async def test_fleet_correction_recruits_the_idle_battery(hass) -> None:
    """What the planned unit cannot carry goes to the sibling that still has headroom."""
    now = dt_util.now()
    plan = _two_battery_discharge_plan(now)
    coordinator = FakeCoordinator(
        plan,
        plan,
        {
            "power_sensor_entity": "sensor.grid_power",
            "power_sensor_invert": False,
            "zero_grid_deadband_w": 30,
            "zero_grid_max_step_w": 0,
        },
        batteries=two_battery_config(),
    )
    _two_battery_phase_entities(hass)
    hass.states.async_set("sensor.grid_power", "2500")

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    # 2500 W of import against a 0 W target: Two takes its 2300 W limit, One the rest.
    assert (
        float(hass.states.get("input_number.battery_two_setpoint").state)
        == pytest.approx(-2300.0)
    )
    assert float(hass.states.get("input_number.battery_setpoint").state) == pytest.approx(-200.0)
    assert hass.states.get("input_select.battery_two_mode").state == "discharge"
    assert controller.last_power_w == pytest.approx(-2500.0)


@pytest.mark.asyncio
async def test_a_battery_limit_is_not_reported_as_a_phase_limit(hass) -> None:
    """The audit reason names the constraint that actually bit, not the phase guard."""
    now = dt_util.now()
    plan = _two_battery_discharge_plan(now)
    batteries = two_battery_config()
    batteries[0]["phase"] = 1
    batteries[1]["phase"] = 3
    coordinator = FakeCoordinator(
        plan,
        plan,
        grid=_phase_grid(power_sensor_entity="sensor.grid_power"),
        batteries=batteries,
    )
    _two_battery_phase_entities(hass)
    hass.states.async_set("sensor.grid_power", "2500")

    controller = BatteryController(hass, None, coordinator)
    await controller.async_set_armed(True)

    # Both phases are far inside the 5750 W ceiling, so only Two's own 2.3 kW limit
    # and the fleet redistribution shaped this write.
    reasons = {entry["name"]: entry["reason"] for entry in controller.audit[-1]["batteries"]}
    assert "phase_limit" not in reasons.values()
    assert (
        float(hass.states.get("input_number.battery_two_setpoint").state)
        == pytest.approx(-2300.0)
    )
    assert float(hass.states.get("input_number.battery_setpoint").state) == pytest.approx(-200.0)
