"""Multi-battery tests: per-battery plan dispatch and controller split.

Covers the engine side (CBC emits a per-battery breakdown; the API injects one
live SOC per battery) and the Home Assistant side (pure helpers that turn an
interval into one setpoint per battery).
"""

from __future__ import annotations

import importlib
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("mip")

from daeo.api.app import _solve  # noqa: E402
from daeo.config.models import BatteryConfig, Config  # noqa: E402
from daeo.domain.enums import GridMode  # noqa: E402
from daeo.domain.inputs import (  # noqa: E402
    BatteryInput,
    OptimizationInput,
    PricePoint,
)
from daeo.solver.cbc import CbcSolver  # noqa: E402
from daeo.storage.sqlite import SqliteStore  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
INTEGRATION = ROOT / "custom_components" / "daeo"
START = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def _integration_module(name: str):
    """Import a pure module of the HA integration without Home Assistant."""
    package = "daeo_integration_under_test"
    if package not in sys.modules:
        module = types.ModuleType(package)
        module.__path__ = [str(INTEGRATION)]  # type: ignore[attr-defined]
        sys.modules[package] = module
    return importlib.import_module(f"{package}.{name}")


def _two_battery_inputs(initial: tuple[float, float]) -> OptimizationInput:
    prices = [0.10, 0.10, 0.30, 0.30]
    batteries = [
        BatteryInput(
            name="One",
            capacity_kwh=7.2,
            max_charge_kw=2.3,
            max_discharge_kw=2.3,
            efficiency=0.92,
            min_soc_pct=10,
            max_soc_pct=100,
            initial_soc_pct=initial[0],
        ),
        BatteryInput(
            name="Two",
            capacity_kwh=7.0,
            max_charge_kw=2.3,
            max_discharge_kw=2.3,
            efficiency=0.92,
            min_soc_pct=5,
            max_soc_pct=100,
            initial_soc_pct=initial[1],
        ),
    ]
    return OptimizationInput(
        now=START,
        interval_minutes=60,
        horizon_hours=len(prices),
        prices=[
            PricePoint(
                start=START + timedelta(hours=index),
                import_eur_kwh=price,
                export_eur_kwh=price,
            )
            for index, price in enumerate(prices)
        ],
        load_kwh=[0.5] * len(prices),
        pv_kwh=[0.0] * len(prices),
        batteries=batteries,
        evs=[],
        boiler=None,
        grid_max_import_kw=50,
        grid_max_export_kw=50,
        grid_mode=GridMode.ARBITRAGE,
        allow_export=True,
        reserve_soc_pct=0,
        cycle_cost_eur_kwh=0.01,
    )


def test_cbc_plan_carries_per_battery_breakdown() -> None:
    plan = CbcSolver().solve(_two_battery_inputs((20.0, 55.0)))

    assert len(plan.intervals) == 4
    for interval in plan.intervals:
        assert [entry.name for entry in interval.batteries] == ["One", "Two"]
        assert (
            abs(
                sum(entry.charge_kwh for entry in interval.batteries)
                - interval.battery_charge_kwh
            )
            < 1e-6
        )
        assert (
            abs(
                sum(entry.discharge_kwh for entry in interval.batteries)
                - interval.battery_discharge_kwh
            )
            < 1e-6
        )

    first = plan.intervals[0]
    for entry, initial, capacity in zip(
        first.batteries, (20.0, 55.0), (7.2, 7.0), strict=True
    ):
        # Reconstruct the interval's start SOC from its own dispatch.
        start_soc = entry.soc_pct - (
            entry.charge_kwh * 0.92 - entry.discharge_kwh / 0.92
        ) / capacity * 100
        assert abs(start_soc - initial) < 0.2


def test_solve_injects_one_live_soc_per_battery(tmp_path: Path) -> None:
    config = Config.default()
    config.batteries = [
        BatteryConfig(
            name="One",
            capacity_kwh=7.2,
            max_charge_kw=2.3,
            max_discharge_kw=2.3,
            min_soc_pct=10,
        ),
        BatteryConfig(
            name="Two",
            capacity_kwh=7.0,
            max_charge_kw=2.3,
            max_discharge_kw=2.3,
            min_soc_pct=5,
        ),
    ]
    store = SqliteStore(tmp_path / "daeo.sqlite3")

    plan = _solve(
        store,
        CbcSolver(),
        config,
        "a" * 64,
        battery_socs_pct={"One": 20.0, "Two": 55.0},
    )

    first = plan.intervals[0]
    socs = {entry.name: entry.soc_pct for entry in first.batteries}
    assert set(socs) == {"One", "Two"}
    # Battery two is no longer planned at the 50% placeholder.
    assert socs["Two"] > socs["One"] + 20

    # The plan must start from the capacity-weighted mix of the live SOCs. The interval's
    # own soc_pct is the value at its *end*, so back out whatever the first interval moved:
    # that keeps the check independent of the time of day the suite happens to run at.
    total_capacity = 7.2 + 7.0
    charged = sum(entry.charge_kwh for entry in first.batteries)
    discharged = sum(entry.discharge_kwh for entry in first.batteries)
    start_soc = first.soc_pct + (discharged - charged) / total_capacity * 100
    expected = (20.0 * 7.2 + 55.0 * 7.0) / total_capacity
    assert abs(start_soc - expected) < 1.5


def test_solve_clamps_per_battery_soc_to_device_limits(tmp_path: Path) -> None:
    config = Config.default()
    config.batteries = [
        BatteryConfig(
            name="One",
            capacity_kwh=7.2,
            max_charge_kw=2.3,
            max_discharge_kw=2.3,
            min_soc_pct=20,
            max_soc_pct=90,
        )
    ]
    store = SqliteStore(tmp_path / "daeo.sqlite3")
    plan = _solve(
        store,
        CbcSolver(),
        config,
        "b" * 64,
        battery_socs_pct={"One": 2.0},
    )
    first = plan.intervals[0].batteries[0]
    assert first.soc_pct >= 19.5


def test_optimize_endpoint_accepts_per_battery_soc(client, auth_headers) -> None:
    payload = Config.default().model_dump(mode="json")
    payload["batteries"] = [
        {
            "name": "One",
            "capacity_kwh": 7.2,
            "max_charge_kw": 2.3,
            "max_discharge_kw": 2.3,
            "min_soc_pct": 10,
        },
        {
            "name": "Two",
            "capacity_kwh": 7.0,
            "max_charge_kw": 2.3,
            "max_discharge_kw": 2.3,
            "min_soc_pct": 5,
        },
    ]
    response = client.put("/api/v1/config", headers=auth_headers, json=payload)
    assert response.status_code == 200, response.text

    response = client.post(
        "/api/v1/optimize",
        headers=auth_headers,
        json={"battery_socs_pct": {"One": 20.0, "Two": 55.0}},
    )
    assert response.status_code == 200, response.text
    plan = response.json()["plan"]
    interval = plan["intervals"][0]
    assert [entry["name"] for entry in interval["batteries"]] == ["One", "Two"]

    health = client.get("/api/v1/health").json()
    assert health["last_battery_socs_pct"] == {"One": 20.0, "Two": 55.0}


def test_planned_battery_powers_uses_breakdown() -> None:
    control = _integration_module("control")
    batteries = [
        {"name": "One", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
        {"name": "Two", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
    ]
    interval = {
        "battery_charge_kwh": 1.5,
        "battery_discharge_kwh": 0.0,
        "batteries": [
            {"name": "One", "charge_kwh": 1.0, "discharge_kwh": 0.0, "soc_pct": 60},
            {"name": "Two", "charge_kwh": 0.5, "discharge_kwh": 0.0, "soc_pct": 70},
        ],
    }
    powers = control.planned_battery_powers(interval, batteries, 60)
    assert powers["One"] == pytest.approx(1000.0)
    assert powers["Two"] == pytest.approx(500.0)


def test_planned_battery_powers_splits_aggregate_without_breakdown() -> None:
    control = _integration_module("control")
    batteries = [
        {"name": "One", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
        {"name": "Two", "max_charge_kw": 1.0, "max_discharge_kw": 1.0},
    ]
    interval = {"battery_charge_kwh": 0.0, "battery_discharge_kwh": 1.65}
    powers = control.planned_battery_powers(interval, batteries, 60)
    assert sum(powers.values()) == pytest.approx(-1650.0)
    assert powers["One"] == pytest.approx(-1650.0 * 2.3 / 3.3)
    assert powers["Two"] == pytest.approx(-1650.0 * 1.0 / 3.3)


def test_scale_battery_powers_matches_grid_correction() -> None:
    control = _integration_module("control")
    batteries = [
        {"name": "One", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
        {"name": "Two", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
    ]
    powers = {"One": 700.0, "Two": 300.0}
    scaled = control.scale_battery_powers(powers, 2000.0, batteries)
    assert sum(scaled.values()) == pytest.approx(2000.0)
    assert scaled["One"] == pytest.approx(1400.0)
    assert scaled["Two"] == pytest.approx(600.0)

    idle = control.scale_battery_powers({"One": 0.0, "Two": 0.0}, 800.0, batteries)
    assert sum(idle.values()) == pytest.approx(800.0)
    assert idle["One"] == pytest.approx(400.0)


def test_allocate_recruits_the_idle_battery_when_the_planned_one_clamps() -> None:
    """The fleet correction is a fleet target: what one unit cannot carry, the other does."""
    control = _integration_module("control")
    batteries = [
        {"name": "One", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
        {"name": "Two", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
    ]
    # The plan put the whole 819 W on Two; the zero-grid correction wants 3058 W.
    targets = {"One": 0.0, "Two": -819.0}
    allocation = control.allocate_battery_powers(targets, -3058.0, batteries)
    assert allocation["Two"] == pytest.approx(-2300.0)
    assert allocation["One"] == pytest.approx(-758.0)
    assert sum(allocation.values()) == pytest.approx(-3058.0)


def test_allocate_recruits_in_the_charging_direction_too() -> None:
    control = _integration_module("control")
    batteries = [
        {"name": "One", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
        {"name": "Two", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
    ]
    allocation = control.allocate_battery_powers({"One": 0.0, "Two": 1000.0}, 4000.0, batteries)
    assert allocation["Two"] == pytest.approx(2300.0)
    assert allocation["One"] == pytest.approx(1700.0)


def test_allocate_matches_the_proportional_split_when_nothing_clamps() -> None:
    control = _integration_module("control")
    batteries = [
        {"name": "One", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
        {"name": "Two", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
    ]
    allocation = control.allocate_battery_powers({"One": 700.0, "Two": 300.0}, 2000.0, batteries)
    assert allocation["One"] == pytest.approx(1400.0)
    assert allocation["Two"] == pytest.approx(600.0)


def test_allocate_leaves_the_shortfall_when_the_fleet_has_no_headroom() -> None:
    control = _integration_module("control")
    batteries = [
        {"name": "One", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
        {"name": "Two", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
    ]
    allocation = control.allocate_battery_powers({"One": 0.0, "Two": -819.0}, -5000.0, batteries)
    assert allocation["One"] == pytest.approx(-2300.0)
    assert allocation["Two"] == pytest.approx(-2300.0)


def test_allocate_respects_a_smaller_second_battery() -> None:
    """A 1.2 kW unit on the same phase never absorbs more than its own limit."""
    control = _integration_module("control")
    batteries = [
        {"name": "One", "max_charge_kw": 1.2, "max_discharge_kw": 1.2},
        {"name": "Two", "max_charge_kw": 2.3, "max_discharge_kw": 2.3},
    ]
    allocation = control.allocate_battery_powers({"One": 0.0, "Two": -819.0}, -3500.0, batteries)
    assert allocation["One"] == pytest.approx(-1200.0)
    assert allocation["Two"] == pytest.approx(-2300.0)


def test_clamp_battery_power_respects_device_limits() -> None:
    control = _integration_module("control")
    battery = {
        "name": "Two",
        "max_charge_kw": 2.3,
        "max_discharge_kw": 1.2,
        "minimum_power_kw": 0.1,
    }
    assert control.clamp_battery_power(5000.0, battery) == pytest.approx(2300.0)
    assert control.clamp_battery_power(-5000.0, battery) == pytest.approx(-1200.0)
    assert control.clamp_battery_power(50.0, battery) == 0.0


def test_plan_expected_soc_uses_per_battery_breakdown() -> None:
    plan_module = _integration_module("plan")
    now = datetime(2026, 1, 1, 0, 30, tzinfo=UTC)
    plan = {
        "created_at": "2026-01-01T00:00:00+00:00",
        "interval_minutes": 60,
        "intervals": [
            {
                "start": "2026-01-01T00:00:00+00:00",
                "end": "2026-01-01T01:00:00+00:00",
                "battery_charge_kwh": 0.0,
                "battery_discharge_kwh": 0.0,
                "soc_pct": 40.0,
                "batteries": [
                    {"name": "One", "charge_kwh": 0.0, "discharge_kwh": 0.0, "soc_pct": 20.0},
                    {"name": "Two", "charge_kwh": 0.0, "discharge_kwh": 0.0, "soc_pct": 55.0},
                ],
            }
        ],
    }
    one = {"name": "One", "capacity_kwh": 7.2, "efficiency": 0.92}
    two = {"name": "Two", "capacity_kwh": 7.0, "efficiency": 0.92}
    assert plan_module.plan_expected_soc(plan, one, now) == pytest.approx(20.0)
    assert plan_module.plan_expected_soc(plan, two, now) == pytest.approx(55.0)
