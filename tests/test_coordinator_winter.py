"""Coordinator-level tests for the winter day start.

Winter holds `max(target, position)` so the pergola never descends mid-day.
Up to v1.24.0 that hold also carried yesterday's evening position (≈95%)
into the next day: the dawn step no longer closes, so nothing reset it.
`_winter_day_start` releases the hold from the morning calibration until the
first move, so the low dawn target becomes a descent through 0%.

Run with the .venv-test interpreter; skipped when the HA test plugin is absent.
"""

from __future__ import annotations

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant

from coordinator_harness import mock_working_cover

from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.pergola_bioclimatique.const import MODE_WINTER

# face_azimuth=180, sun at az 180 / elev 30 → profile 30° → 20% target.
DAWN = {"elevation": "30", "mode": MODE_WINTER}


@pytest.mark.usefixtures("no_sleeping")
class TestDayStart:
    async def test_calibration_starts_the_day_closed_then_tracking(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """End to end: calibration's own refresh runs the dawn descent."""
        coordinator = await make_coordinator(tilt=95, ready=False, **DAWN)
        calls = mock_working_cover(hass)

        await coordinator._async_calibrate()
        await hass.async_block_till_done()

        assert (
            len(calls["close_cover_tilt"]),
            calls["set_cover_tilt_position"][-1].data["tilt_position"],
        ) == (1, 20)

    async def test_dawn_closes_from_yesterdays_position(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(tilt=95, **DAWN)
        coordinator._winter_day_start = True
        coordinator._descent_calibrated = False
        calls = mock_working_cover(hass)

        await coordinator._async_update_data()

        assert len(calls["close_cover_tilt"]) == 1

    async def test_dawn_ends_at_the_solar_target(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(tilt=95, **DAWN)
        coordinator._winter_day_start = True
        coordinator._descent_calibrated = False
        calls = mock_working_cover(hass)

        await coordinator._async_update_data()

        assert calls["set_cover_tilt_position"][-1].data["tilt_position"] == 20

    async def test_successful_move_restores_the_hold(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(tilt=95, **DAWN)
        coordinator._winter_day_start = True
        coordinator._descent_calibrated = False
        mock_working_cover(hass)

        await coordinator._async_update_data()

        assert coordinator._winter_day_start is False

    async def test_already_at_target_restores_the_hold(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(tilt=20, **DAWN)
        coordinator._winter_day_start = True

        await coordinator._async_update_data()

        assert coordinator._winter_day_start is False

    async def test_failed_descent_keeps_the_release(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """A refused close must be retried next cycle, not held at 95%."""
        coordinator = await make_coordinator(tilt=95, **DAWN)
        coordinator._winter_day_start = True
        coordinator._descent_calibrated = False
        async_mock_service(hass, "cover", "close_cover_tilt")

        await coordinator._async_update_data()

        assert coordinator._winter_day_start is True


@pytest.mark.usefixtures("no_sleeping")
class TestMidDayHold:
    async def test_winter_still_never_descends_mid_day(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(tilt=95, **DAWN)
        calls = mock_working_cover(hass)

        await coordinator._async_update_data()

        assert coordinator.final_target == 95
        assert not calls["close_cover_tilt"]
