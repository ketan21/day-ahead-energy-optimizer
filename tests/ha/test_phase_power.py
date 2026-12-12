"""Unit tests for the per-phase ceiling guard."""

from __future__ import annotations

import pytest

from custom_components.daeo.control import phase_limit_clamp

LIMIT_W = 5750.0  # 3x25 A at 230 V


def test_passes_a_safe_setpoint_through_untouched() -> None:
    """No phase is near its ceiling, so nothing is throttled or rebalanced."""
    assert (
        phase_limit_clamp(
            -750.0,
            400.0,
            phase_limit_w=LIMIT_W,
            max_charge_w=2300.0,
            max_discharge_w=2300.0,
        )
        == -750.0
    )
    assert (
        phase_limit_clamp(
            1200.0,
            -300.0,
            phase_limit_w=LIMIT_W,
            max_charge_w=2300.0,
            max_discharge_w=2300.0,
        )
        == 1200.0
    )


def test_never_touches_a_phase_with_problems_elsewhere() -> None:
    """Phase 3 exporting while phase 1 imports is not this guard's business."""
    assert (
        phase_limit_clamp(
            -240.0,
            -400.0,
            phase_limit_w=LIMIT_W,
            max_charge_w=2300.0,
            max_discharge_w=2300.0,
        )
        == -240.0
    )


def test_throttles_charging_that_would_cross_the_ceiling() -> None:
    """A charging unit is backed off by exactly the excess, staying in charge."""
    # 6000 W on phase 1 and 1000 W of charging: 250 W over the ceiling.
    power = phase_limit_clamp(
        1000.0,
        6000.0,
        phase_limit_w=LIMIT_W,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
    )
    assert power == pytest.approx(750.0)


def test_backs_off_further_when_the_excess_is_larger_than_the_charge() -> None:
    # 6500 W on the phase and 400 W of charging: cutting the charge entirely still
    # leaves 350 W of excess, so the unit goes to discharge.
    power = phase_limit_clamp(
        400.0,
        6500.0,
        phase_limit_w=LIMIT_W,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
    )
    assert power == pytest.approx(-350.0)


def test_discharges_from_idle_to_pull_the_phase_back() -> None:
    """Idle unit, phase over the ceiling on someone else's load."""
    power = phase_limit_clamp(
        0.0,
        6000.0,
        phase_limit_w=LIMIT_W,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
    )
    assert power == pytest.approx(-250.0)


def test_discharges_more_when_already_discharging() -> None:
    power = phase_limit_clamp(
        -500.0,
        6000.0,
        phase_limit_w=LIMIT_W,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
    )
    assert power == pytest.approx(-750.0)


def test_respects_the_battery_limit_when_the_phase_needs_more() -> None:
    """The guard cannot exceed what the unit can deliver."""
    power = phase_limit_clamp(
        0.0,
        9000.0,
        phase_limit_w=LIMIT_W,
        max_charge_w=2300.0,
        max_discharge_w=1200.0,
    )
    assert power == pytest.approx(-1200.0)


def test_export_ceiling_is_guarded_too() -> None:
    """The ceiling is symmetric: a phase may not export past it either."""
    power = phase_limit_clamp(
        -2300.0,
        -5850.0,
        phase_limit_w=LIMIT_W,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
    )
    # 100 W of export excess against a full 2300 W discharge: discharge 2200 W.
    assert power == pytest.approx(-2200.0)


def test_without_a_configured_ceiling_only_the_battery_limits_apply() -> None:
    assert (
        phase_limit_clamp(
            5000.0,
            9000.0,
            phase_limit_w=None,
            max_charge_w=2300.0,
            max_discharge_w=2300.0,
        )
        == 2300.0
    )
