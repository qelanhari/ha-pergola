"""Coordinator-level tests for the wet-blade gate.

The blade channels hold rainwater, so *opening* tips it onto whoever is
underneath. The gate is deliberately narrow: it only ever keeps a pergola
that is already at 0% from opening. Anything above 0% means something has
already opened it and already drained the channels — including a manual
remote command, which must resume tracking rather than be fought back shut.

Closing, holding, the rain hold's absolute veto and the controller's
temperature/security freeze guard are all untouched by it.

Run with the .venv-test interpreter; skipped when the HA test plugin is absent.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from coordinator_harness import COVER, MOISTURE, mock_working_cover

from pytest_homeassistant_custom_component.common import async_mock_service


class TestClosedAndWet:
    """The case the feature exists for."""

    async def test_wet_pad_keeps_a_closed_pergola_closed(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(tilt=0, moisture="on")
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")
        opens = async_mock_service(hass, "cover", "open_cover_tilt")

        await coordinator._async_update_data()

        assert coordinator.blades_wet is True
        assert coordinator.blocked_by == "wet_blades"
        assert len(calls) == 0
        assert len(opens) == 0

    async def test_target_still_reports_where_it_wants_to_go(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """`final_target` stays honest; `blocked_by` explains the gap.

        Clamping the target to the current position instead would fall into
        the deadband branch, which claims no reason — the user would see a
        pergola silently refusing to open with nothing to look at.
        """
        coordinator = await make_coordinator(tilt=0, moisture="on")
        async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.final_target > 0
        assert coordinator.blocked_by == "wet_blades"

    async def test_blocked_open_does_not_clear_descent_calibration(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Otherwise the next real descent would skip its pass through 0%."""
        coordinator = await make_coordinator(tilt=0, moisture="on")
        coordinator._descent_calibrated = True
        async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator._descent_calibrated is True

    async def test_blocked_open_does_not_touch_last_known_position(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """No command was issued, so tomorrow's drift check stays valid."""
        coordinator = await make_coordinator(tilt=0, moisture="on")
        coordinator._last_known_position = 0.0
        async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator._last_known_position == 0.0


class TestOpenMeansResume:
    """Rule: 0% is the only value that means closed."""

    async def test_partly_open_and_wet_still_tracks(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The manual-override case, and the reason the gate is 0%-scoped.

        If someone opened the pergola from the remote, the channels have
        already emptied. Re-closing it would be the integration fighting
        the person holding the remote.
        """
        coordinator = await make_coordinator(tilt=50, moisture="on")
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blades_wet is True
        assert coordinator.blocked_by == ""
        assert len(calls) == 1

    async def test_manual_open_between_cycles_resumes(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Held closed, then opened by hand — the next tick tracks."""
        coordinator = await make_coordinator(tilt=0, moisture="on")
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")
        await coordinator._async_update_data()
        assert coordinator.blocked_by == "wet_blades"
        assert len(calls) == 0

        hass.states.async_set(COVER, "open", {"current_tilt_position": 50})
        await hass.async_block_till_done()

        await coordinator._async_update_data()

        assert coordinator.blocked_by == ""
        assert len(calls) == 1

    async def test_closing_is_never_gated(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Water stays in the channels on the way down."""
        coordinator = await make_coordinator(tilt=100, moisture="on")
        calls = mock_working_cover(hass)

        await coordinator._async_update_data()

        commanded = (
            calls["set_cover_tilt_position"]
            + calls["close_cover_tilt"]
        )
        assert commanded, "a downward move must still be issued"

    async def test_just_above_the_closed_threshold_tracks(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """A cover reporting a couple of percent is still mechanically shut."""
        closed = await make_coordinator(tilt=4, moisture="on")
        async_mock_service(hass, "cover", "set_cover_tilt_position")
        await closed._async_update_data()
        assert closed.blocked_by == "wet_blades"

        openish = await make_coordinator(tilt=6, moisture="on")
        await openish._async_update_data()
        assert openish.blocked_by == ""


class TestRainDerivedWetness:
    """The drying floor, timed off the persisted rain stamp."""

    async def test_floor_blocks_shortly_after_rain(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        # rain_clear_delay=0 isolates the floor from the rain hold, which
        # would otherwise return long before the gate.
        coordinator = await make_coordinator(
            tilt=0, moisture="off", rain_clear_delay=0
        )
        coordinator._rain_last_on = dt_util.utcnow() - timedelta(minutes=30)
        async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blocked_by == "wet_blades"

    async def test_floor_releases_past_the_window(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(
            tilt=0, moisture="off", rain_clear_delay=0
        )
        coordinator._rain_last_on = dt_util.utcnow() - timedelta(minutes=120)
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blocked_by == ""
        assert len(calls) == 1

    async def test_dew_does_not_start_a_drying_floor(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The pad fires on dew ~half the nights; that clock is the rain
        sensor's, not the pad's."""
        coordinator = await make_coordinator(tilt=0, moisture="on")
        await coordinator._async_update_data()

        assert coordinator._rain_last_on is None


class TestFallbackAndFailureModes:
    async def test_unreadable_pad_falls_back_to_humidity(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(
            tilt=0, moisture="unavailable", humidity="85", rain_clear_delay=0
        )
        coordinator._rain_last_on = dt_util.utcnow() - timedelta(hours=2)
        async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blocked_by == "wet_blades"

    async def test_unreadable_pad_and_dry_air_fails_open(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(
            tilt=0, moisture="unavailable", humidity="50", rain_clear_delay=0
        )
        coordinator._rain_last_on = dt_util.utcnow() - timedelta(hours=2)
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blocked_by == ""
        assert len(calls) == 1

    async def test_unreadable_humidity_is_not_read_as_dry(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """`_get_float` would return 0.0 here — that would be a lie."""
        coordinator = await make_coordinator(
            tilt=0, moisture="unavailable", humidity="unavailable"
        )

        assert coordinator._get_optional_float("sensor.humidity") is None

    async def test_no_wet_sensors_configured_never_holds(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(
            tilt=0, moisture_entity=None, humidity_entity=None
        )
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blades_wet is False
        assert len(calls) == 1


class TestOtherGuardsStillOutrank:
    async def test_rain_still_vetoes_everything_even_when_open(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Rule: the rain sensor is a full no-movement, open or not."""
        coordinator = await make_coordinator(tilt=50, rain="on")
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blocked_by == "rain"
        assert len(calls) == 0

    async def test_freeze_guard_is_not_overridden_by_being_open(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Rule: the temperature lock outranks "we're open, so resume"."""
        coordinator = await make_coordinator(
            tilt=50, lock="temperature", moisture="off"
        )
        calls = mock_working_cover(hass)

        await coordinator._async_update_data()

        assert coordinator.blocked_by == "safety_lock"
        assert calls["close_cover_tilt"], "the freeze guard must still close"

    async def test_humidity_no_longer_blocks_on_its_own(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The day-long freeze, at coordinator level."""
        coordinator = await make_coordinator(tilt=20, humidity="95")
        assert coordinator._rain_last_on is None
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blades_wet is False
        assert coordinator.blocked_by == ""
        assert len(calls) == 1


class TestCalibrationInteraction:
    async def test_rain_closed_overnight_stays_shut_at_dawn(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The controller's rain close left it at 0% and the pad is wet.

        The dawn step unlocks without moving (it never closes any more);
        the first tick then hits the wet gate. Intended posture — the
        pergola sits at 0% rather than the morning target until the
        blades dry.
        """
        coordinator = await make_coordinator(
            tilt=0, moisture="on", ready=False
        )
        coordinator._last_known_position = 50.0
        calls = mock_working_cover(hass)

        await coordinator._async_calibrate()

        assert coordinator._pergola_ready is True
        assert not calls["close_cover_tilt"], "dawn step moves nothing"

        await coordinator._async_update_data()

        assert coordinator.blocked_by == "wet_blades"
        assert not calls["set_cover_tilt_position"]

    async def test_hand_opened_wet_pergola_tracks_at_dawn(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Opened by hand the evening before, pad still wet: the channels
        were drained by that open, and the dawn step no longer closes it
        back into the gate's scope — so it simply tracks."""
        coordinator = await make_coordinator(
            tilt=50, moisture="on", ready=False
        )
        coordinator._last_known_position = 0.0
        calls = mock_working_cover(hass)

        await coordinator._async_calibrate()
        await hass.async_block_till_done()

        assert not calls["close_cover_tilt"]
        assert coordinator.blocked_by != "wet_blades"
        assert calls["set_cover_tilt_position"], "tracking, not gated"

    async def test_descent_through_zero_parks_instead_of_reopening(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The summer flip closes through 0% then wants to reopen.

        The gate above the descent block reads the *pre*-descent position,
        so it can't catch this. The re-check after a successful
        recalibration can: at that instant the pergola is at 0%, which is
        exactly the state the rule protects.
        """
        coordinator = await make_coordinator(
            tilt=90, moisture="on", elevation="88", azimuth="180"
        )
        coordinator._descent_calibrated = False
        calls = mock_working_cover(hass)

        await coordinator._async_update_data()

        assert calls["close_cover_tilt"], "the descent itself must happen"
        assert not calls["set_cover_tilt_position"], "but not the reopen"
        assert coordinator.blocked_by == "wet_blades"
        assert coordinator.final_target == 0.0
