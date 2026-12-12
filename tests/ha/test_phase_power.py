"""Unit tests for the per-phase correction (2.3.0)."""

from __future__ import annotations

import pytest

from custom_components.daeo.control import phase_corrected_power

LIMIT_W = 5750.0  # 3x25 A at 230 V


def test_zeroes_an_importing_phase_with_more_discharge() -> None:
    """A phase importing 400 W with the unit already discharging gets pushed harder."""
    power = phase_corrected_power(
        -750.0,
        400.0,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
    )
    # 400 W import on top of a 750 W discharge means 1150 W of load on that phase.
    assert power == pytest.approx(-1150.0)


def test_zeroes_an_exporting_phase_by_charging() -> None:
    """A phase exporting 400 W while the unit discharges flips it to charging."""
    power = phase_corrected_power(
        -240.0,
        -400.0,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
    )
    assert power == pytest.approx(160.0)


def test_no_write_inside_the_deadband() -> None:
    assert (
        phase_corrected_power(
            0.0,
            20.0,
            max_charge_w=2300.0,
            max_discharge_w=2300.0,
            deadband_w=30.0,
        )
        is None
    )


def test_respects_the_phase_ceiling_on_export() -> None:
    """Never push a phase past the limit, even when the plan asks for it."""
    power = phase_corrected_power(
        0.0,
        -4000.0,
        target_grid_w=-6000.0,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
        phase_limit_w=LIMIT_W,
    )
    assert power == pytest.approx(-1750.0)
    assert -4000.0 + power == pytest.approx(-LIMIT_W)


def test_respects_the_phase_ceiling_on_import() -> None:
    """A correction that would cross the ceiling is trimmed back to it."""
    power = phase_corrected_power(
        0.0,
        900.0,
        target_grid_w=1500.0,  # the plan targets more import than the phase may carry
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
        phase_limit_w=1000.0,
        deadband_w=10.0,
    )
    assert power == pytest.approx(100.0)
    assert 900.0 + power == pytest.approx(1000.0)


def test_clamps_to_the_battery_power_limits() -> None:
    power = phase_corrected_power(
        -2300.0,
        3000.0,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
    )
    assert power == pytest.approx(-2300.0)


def test_ramps_by_the_step_limit() -> None:
    power = phase_corrected_power(
        -500.0,
        1500.0,
        max_charge_w=2300.0,
        max_discharge_w=2300.0,
        max_step_w=400.0,
        last_power_w=-500.0,
        deadband_w=10.0,
    )
    assert power == pytest.approx(-900.0)


def test_snaps_tiny_corrections_to_zero() -> None:
    assert (
        phase_corrected_power(
            0.0,
            40.0,
            max_charge_w=2300.0,
            max_discharge_w=2300.0,
            deadband_w=10.0,
        )
        == -40.0
    )
    # Below the minimum power a unit should not run at all.
    assert (
        phase_corrected_power(
            -10.0,
            20.0,
            max_charge_w=2300.0,
            max_discharge_w=2300.0,
            deadband_w=10.0,
            minimum_power_w=50.0,
        )
        == 0.0
    )


def test_keeps_two_phases_balanced_together() -> None:
    """The motivating case: net zero while one phase imports and the other exports."""
    phase_one = phase_corrected_power(-750.0, 400.0, max_charge_w=2300.0, max_discharge_w=2300.0)
    phase_three = phase_corrected_power(-240.0, -400.0, max_charge_w=2300.0, max_discharge_w=2300.0)
    assert phase_one == pytest.approx(-1150.0)
    assert phase_three == pytest.approx(160.0)
    # Same fleet energy as before the correction (990 W of discharge), but each phase
    # lands on zero instead of +400 / -400.
    assert phase_one + phase_three == pytest.approx(-990.0)
    assert 400.0 + (phase_one - -750.0) == pytest.approx(0.0)
    assert -400.0 + (phase_three - -240.0) == pytest.approx(0.0)
