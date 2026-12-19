"""Coordinator-level tests for cloud detection against the clear-sky reference.

On 2026-12-19, a heavily overcast day, a thin patch of cloud lifted PV and
lux just over their position-only thresholds and the pergola left its cloudy
position to track a sun that wasn't there. A sensor now also has to exceed a
share of what it reads under a clear sky *at that sun position*, learned
from the recorder's history and from live readings.

Run with the .venv-test interpreter; skipped when the HA test plugin is absent.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.pergola_bioclimatique.clear_sky_store import (
    SENSOR_LUX,
    SENSOR_PV,
    ClearSkyStore,
)
from custom_components.pergola_bioclimatique.const import MODE_WINTER

PV = "sensor.pv_power"
LUX = "sensor.outdoor_lux"
# Sun position when the pergola wrongly went sunny.
AZIM, ELEV = 165.0, 22.0
# The reference install's cloud settings.
CLOUD = {
    "pv_power_entity": PV,
    "light_sensor_entity": LUX,
    "pv_max_watts": 3000,
    "pv_sunny_ratio": 0.2,
    "pv_panel_azimuth": 130,
    "pv_panel_tilt": 30,
    "lux_sunny_ratio": 25000,
    "azimuth": str(AZIM),
    "elevation": str(ELEV),
    "mode": MODE_WINTER,
}
# Cycle-by-cycle readings of that morning, bright patch included.
OVERCAST = [(180, 5000), (250, 6500), (718, 12047), (515, 10015), (300, 8000)]


async def _coordinator(make_coordinator, *, learned: bool = True, **config):
    coordinator = await make_coordinator(**{**CLOUD, **config})
    coordinator._is_sunny = False
    if learned:
        coordinator._clear_sky.observe(SENSOR_PV, AZIM, ELEV, 1557)
        coordinator._clear_sky.observe(SENSOR_LUX, AZIM, ELEV, 61901)
    return coordinator


def _run(hass: HomeAssistant, coordinator, readings) -> list[bool]:
    """Feed one (PV, lux) pair per cycle; return the sunny state after each."""
    states = []
    for pv, lux in readings:
        hass.states.async_set(PV, str(pv))
        hass.states.async_set(LUX, str(lux))
        coordinator._update_cloud_detection(AZIM, ELEV)
        states.append(coordinator.is_sunny)
    return states


class TestOvercastDay:
    async def test_bright_patch_stays_cloudy(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await _coordinator(make_coordinator)
        assert not any(_run(hass, coordinator, OVERCAST))

    async def test_without_a_reference_the_fixed_thresholds_decide(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Day one, nothing learned yet: behaviour is unchanged."""
        coordinator = await _coordinator(make_coordinator, learned=False)
        assert any(_run(hass, coordinator, OVERCAST))

    async def test_ratio_zero_restores_the_fixed_thresholds(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await _coordinator(make_coordinator, clear_sky_ratio=0)
        assert any(_run(hass, coordinator, OVERCAST))

    async def test_overcast_readings_do_not_teach_a_sunny_reference(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Nothing learned but grey days: a second grey day is no sunnier."""
        coordinator = await _coordinator(make_coordinator, learned=False)
        _run(hass, coordinator, [(300, 8000)] * 3)
        assert not any(_run(hass, coordinator, [(350, 9000)] * 3))

    async def test_pergola_keeps_its_cloudy_position(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """End to end: the cycle with the bright patch commands nothing."""
        coordinator = await _coordinator(make_coordinator, tilt=65)
        hass.states.async_set(PV, "718")
        hass.states.async_set(LUX, "12047")

        await coordinator._async_update_data()

        assert (coordinator.is_sunny, coordinator.final_target) == (False, 65)


class TestClearDay:
    async def test_clear_sky_goes_sunny(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await _coordinator(make_coordinator)
        assert _run(hass, coordinator, [(1500, 60000)]) == [True]

    async def test_clear_day_raises_the_reference(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await _coordinator(make_coordinator, learned=False)
        _run(hass, coordinator, [(1557, 61901)])
        assert coordinator._clear_sky.expected(SENSOR_PV, AZIM, ELEV) == 1557

    async def test_pv_glitch_is_capped(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await _coordinator(make_coordinator, learned=False)
        _run(hass, coordinator, [(65000, 61901)])
        assert coordinator._clear_sky.expected(SENSOR_PV, AZIM, ELEV) == 3600


class TestDiagnostics:
    async def test_sunny_sensor_explains_the_decision(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await _coordinator(make_coordinator)
        _run(hass, coordinator, [(250, 6500)])
        assert coordinator.cloud_diagnostics == {
            "pv_smooth": 250,
            "pv_clear_sky": 1557,
            "pv_clearness": 0.16,
            "pv_sunny_above": 934,
            "pv_observable": True,
            "lux_smooth": 6500,
            "lux_clear_sky": 61901,
            "lux_clearness": 0.11,
            "lux_sunny_above": 37141,
            "lux_observable": True,
        }


class TestPersistence:
    async def test_reference_survives_a_restart(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await _coordinator(make_coordinator)
        await coordinator._save_state()

        restored = ClearSkyStore(hass, PV, LUX, 3600)
        await restored.async_load()

        assert restored.expected(SENSOR_LUX, AZIM, ELEV) == 61901

    async def test_reference_is_dropped_when_the_sensor_changes(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await _coordinator(make_coordinator)
        await coordinator._save_state()

        restored = ClearSkyStore(hass, "sensor.other_inverter", LUX, 3600)
        await restored.async_load()

        assert restored.expected(SENSOR_PV, AZIM, ELEV) is None


def _hourly_rows(mean: float) -> list[dict]:
    """Yesterday's statistics: one clear hour around solar noon (UTC)."""
    noon = dt_util.utcnow().replace(
        hour=11, minute=0, second=0, microsecond=0
    ) - timedelta(days=1)
    return [{"start": noon.timestamp(), "mean": mean}]


@pytest.fixture
def recorder_stats(hass: HomeAssistant):
    """Pretend the recorder is loaded and serves the given statistics."""
    hass.config.components.add("recorder")
    hass.config.latitude, hass.config.longitude = 43.7, 3.9
    instance = MagicMock()
    instance.async_add_executor_job = hass.async_add_executor_job
    with (
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=instance,
        ),
        patch(
            "homeassistant.components.recorder.statistics"
            ".statistics_during_period",
        ) as query,
    ):
        yield query


def _learned_bins(store: ClearSkyStore, sensor: str) -> int:
    return len(store._refs[sensor].envelope)


class TestSeeding:
    async def test_seeds_from_recorder_statistics(
        self, hass: HomeAssistant, recorder_stats
    ) -> None:
        recorder_stats.return_value = {PV: _hourly_rows(1845)}
        store = ClearSkyStore(hass, PV, None, 3600)

        await store.async_seed()

        assert _learned_bins(store, SENSOR_PV) == 1

    async def test_accepts_datetime_hour_starts(
        self, hass: HomeAssistant, recorder_stats
    ) -> None:
        """Older recorders return `start` as a datetime, not epoch seconds."""
        row = _hourly_rows(1845)[0]
        row["start"] = dt_util.utc_from_timestamp(row["start"])
        recorder_stats.return_value = {PV: [row]}
        store = ClearSkyStore(hass, PV, None, 3600)

        await store.async_seed()

        assert _learned_bins(store, SENSOR_PV) == 1

    async def test_seeding_runs_once_per_sensor(
        self, hass: HomeAssistant, recorder_stats
    ) -> None:
        recorder_stats.return_value = {PV: _hourly_rows(1845)}
        store = ClearSkyStore(hass, PV, None, 3600)
        await store.async_seed()

        reloaded = ClearSkyStore(hass, PV, None, 3600)
        await reloaded.async_load()
        await reloaded.async_seed()

        assert recorder_stats.call_count == 1

    async def test_sensor_without_statistics_learns_live(
        self, hass: HomeAssistant, recorder_stats
    ) -> None:
        recorder_stats.return_value = {}
        store = ClearSkyStore(hass, PV, LUX, 3600)

        await store.async_seed()

        assert _learned_bins(store, SENSOR_LUX) == 0

    async def test_recorder_failure_is_not_fatal(
        self, hass: HomeAssistant, recorder_stats
    ) -> None:
        recorder_stats.side_effect = RuntimeError("database is locked")
        store = ClearSkyStore(hass, PV, None, 3600)

        await store.async_seed()

        assert store._refs[SENSOR_PV].seeded is False

    async def test_no_recorder_no_seeding(self, hass: HomeAssistant) -> None:
        store = ClearSkyStore(hass, PV, None, 3600)

        await store.async_seed()

        assert store._refs[SENSOR_PV].seeded is False
