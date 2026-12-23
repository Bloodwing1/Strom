from __future__ import annotations

import pandas as pd
import pytest

from strom.errors import ConfigurationError, InfeasibleProblemError, InvalidScheduleError
from strom.optimization_utils import House, find_heating_output
from strom.thermal_state import (
    advance_temperature, plan_temperature, restore_state, save_state, temperature_plan,
)

NOW = pd.Timestamp("2025-01-01 12:00", tz="UTC")


def test_next_process_restores_estimates_and_models_idle_cooling(tmp_path):
    path = tmp_path / "thermal_state.json"
    configured = House()
    save_state(path, configured, "1.2.3.4", (19.0, 18.0), now=NOW)
    restored = restore_state(path, configured, "1.2.3.4", 5.0, now=NOW)
    assert restored is not configured
    assert restored.T_interior_init == 19.0
    assert configured.T_interior_init == 18.5
    later = restore_state(path, configured, "1.2.3.4", 5.0, now=NOW + pd.Timedelta(hours=1))
    assert (later.T_interior_init, later.T_wall_init) == pytest.approx(
        advance_temperature(restored, 5.0, 3600)
    )


def test_a_different_plug_or_changed_configuration_does_not_reuse_state(tmp_path):
    path = tmp_path / "thermal_state.json"
    save_state(path, House(), "1.2.3.4", (21., 20.), now=NOW)
    for house, address in ((House(), "1.2.3.5"), (House(Q_heater=3), "1.2.3.4")):
        assert restore_state(path, house, address, 10., now=NOW) is house


def test_corrupt_state_fails_instead_of_guessing(tmp_path):
    path = tmp_path / "thermal_state.json"
    path.write_text("invalid json")
    with pytest.raises(ConfigurationError):
        restore_state(path, House(), "1.2.3.4", 10., now=NOW)


def test_repeated_cycles_use_the_previous_physical_temperature(tmp_path):
    configured = House()
    path = tmp_path / "thermal_state.json"
    first_output = None
    later_outputs = []
    for cycle in range(12):
        now = NOW + pd.Timedelta(hours=cycle)
        house = restore_state(path, configured, "1.2.3.4", 10., now=now)
        frame = pd.DataFrame(
            {"ExteriorTemperature": 10., "Price": .1},
            index=pd.date_range(now, periods=24, freq="h"),
        )
        schedule = find_heating_output(frame, house, "optimal")
        output = schedule.HeaterOutput.iloc[0]
        if first_output is None:
            first_output = output
        else:
            later_outputs.append(output)
        plan = temperature_plan(house, 10., schedule.InteriorTemperature.iloc[1], 3600)
        temperatures = plan_temperature(house, 10., plan)
        save_state(path, configured, "1.2.3.4", temperatures, now=now + pd.Timedelta(hours=1))
    assert max(later_outputs) > first_output + .1
    assert temperatures[0] >= 18.0 - .001


@pytest.mark.parametrize("upper", [24., 18.2])
def test_real_relay_pulses_keep_comfort_and_match_the_next_temperature(upper):
    import copy
    import numpy as np

    house = House(T_interior_init=18., T_wall_init=18., T_max=upper)
    plan = temperature_plan(house, 5., 18., 3600)
    assert plan_temperature(house, 5., plan)[0] == pytest.approx(18., abs=.001)
    if upper == 18.2:
        assert len(plan.segments) > 2
    state = copy.copy(house)
    for segment in plan.segments:
        assert not segment.on or segment.seconds >= 60
        for elapsed in np.linspace(0, segment.seconds, 31):
            interior, _ = advance_temperature(state, 5., elapsed, float(segment.on))
            assert 17.999 <= interior <= upper + .001
        state.T_interior_init, state.T_wall_init = advance_temperature(
            state, 5., segment.seconds, float(segment.on)
        )


def test_heating_can_be_delayed_when_on_first_would_overheat():
    from strom.control import ActuationPlan, ActuationSegment, MIN_PULSE_SECONDS
    from strom.thermal_state import _within_comfort

    house = House(T_interior_init=24., T_wall_init=23.)
    feasible = ActuationPlan((
        ActuationSegment(False, 1876.268138),
        ActuationSegment(True, 1723.731862),
    ), 3600.)
    assert _within_comfort(house, 5., feasible)
    assert plan_temperature(house, 5., feasible)[0] == pytest.approx(24., abs=.001)

    plan = temperature_plan(house, 5., 24., 3600.)
    assert [segment.on for segment in plan.segments] == [False, True]
    assert sum(segment.seconds for segment in plan.segments) == pytest.approx(3600.)
    assert all(segment.seconds >= MIN_PULSE_SECONDS
               for segment in plan.segments if segment.on)
    assert _within_comfort(house, 5., plan)
    assert plan_temperature(house, 5., plan)[0] == pytest.approx(24., abs=.001)
    # Reversing a feasible delayed pulse must not bypass the comfort checker.
    assert not _within_comfort(
        house, 5., ActuationPlan(tuple(reversed(plan.segments)), 3600.)
    )


def test_unachievable_comfort_with_minimum_relay_pulse_is_rejected():
    house = House(T_interior_init=18., T_wall_init=18., T_max=18.02)
    with pytest.raises(InvalidScheduleError, match="No relay plan"):
        temperature_plan(house, 5., 18., 3600)


def test_clock_correction_keeps_the_estimate_without_idle_cooling(tmp_path):
    path = tmp_path / "thermal_state.json"
    save_state(path, House(), "1.2.3.4", (19., 18.), now=NOW + pd.Timedelta(hours=1))
    restored = restore_state(path, House(), "1.2.3.4", 5., now=NOW)
    assert (restored.T_interior_init, restored.T_wall_init) == (19., 18.)


@pytest.mark.parametrize("exterior", [0., 10.])
def test_cold_house_heats_fully_until_comfort_is_reachable(tmp_path, exterior):
    path = tmp_path / "thermal_state.json"
    configured = House()
    save_state(path, configured, "1.2.3.4", (18., 17.5), now=NOW - pd.Timedelta(hours=12))
    interiors = []
    for cycle in range(24):
        now = NOW + pd.Timedelta(hours=cycle)
        house = restore_state(path, configured, "1.2.3.4", exterior, now=now)
        frame = pd.DataFrame(
            {"ExteriorTemperature": exterior, "Price": .1},
            index=pd.date_range(now, periods=24, freq="h"),
        )
        schedule = find_heating_output(frame, house, "optimal")
        plan = temperature_plan(
            house, exterior, schedule.InteriorTemperature.iloc[1], 3600,
        )
        temperatures = plan_temperature(house, exterior, plan)
        if temperatures[0] < configured.T_min - .001:
            assert plan.total_on_seconds == 3600
        interiors.append(temperatures[0])
        save_state(path, configured, "1.2.3.4", temperatures, now=now + pd.Timedelta(hours=1))
    assert interiors[0] < configured.T_min
    if exterior == 10.:
        assert interiors[-1] == pytest.approx(configured.T_min, abs=.002)
    else:
        assert interiors[-1] > interiors[0]


def test_estimate_that_cannot_hold_comfort_still_heats():
    house = House(T_interior_init=18.015, T_wall_init=16.)
    frame = pd.DataFrame(
        {"ExteriorTemperature": -5., "Price": .1},
        index=pd.date_range(NOW, periods=24, freq="h"),
    )
    with pytest.raises(InfeasibleProblemError):
        find_heating_output(frame, house, "optimal")
    house.is_estimate = True
    schedule = find_heating_output(frame, house, "optimal")
    plan = temperature_plan(house, -5., schedule.InteriorTemperature.iloc[1], 3600)
    assert plan.total_on_seconds == 3600


def test_overheated_house_stays_off_instead_of_failing(tmp_path):
    path = tmp_path / "thermal_state.json"
    save_state(path, House(), "1.2.3.4", (23.9, 23.9), now=NOW - pd.Timedelta(hours=12))
    house = restore_state(path, House(), "1.2.3.4", 28., now=NOW)
    assert house.T_interior_init > house.T_max
    frame = pd.DataFrame(
        {"ExteriorTemperature": 28., "Price": .1},
        index=pd.date_range(NOW, periods=24, freq="h"),
    )
    schedule = find_heating_output(frame, house, "optimal")
    plan = temperature_plan(house, 28., schedule.InteriorTemperature.iloc[1], 3600)
    assert plan.total_on_seconds == 0


def test_cooling_the_plug_cannot_provide_leaves_the_heater_off():
    house = House(Q_cooling=2., T_interior_init=23.5, T_wall_init=24.)
    frame = pd.DataFrame(
        {"ExteriorTemperature": 32., "Price": .1},
        index=pd.date_range(NOW, periods=24, freq="h"),
    )
    schedule = find_heating_output(frame, house, "optimal")
    plan = temperature_plan(house, 32., schedule.InteriorTemperature.iloc[1], 3600)
    assert plan.total_on_seconds == 0
