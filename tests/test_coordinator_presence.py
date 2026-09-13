"""Coordinator-level tests for summer presence parking.

An empty house doesn't stop the pergola on the spot — that would mean an
extra close/open pair every time someone steps out. Instead it keeps
tracking until the algorithm's *next natural close through 0%* (the descent
recalibration the summer phase A→B flip forces — the morning calibration no
longer closes anything), parks there, and stays shut across days until
presence has been back for the resume delay. A hand-opened parked pergola
releases the latch at once. Winter mode is untouched.

Run with the .venv-test interpreter; skipped when the HA test plugin is absent.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from coordinator_harness import (
    COVER,
    MOISTURE,
    PRESENCE,
    mock_working_cover,
    state_event,
)

from custom_components.pergola_bioclimatique.const import (
    MODE_MANUAL,
    MODE_WINTER,
)

from pytest_homeassistant_custom_component.common import async_mock_service


class TestAwayDoesNotActImmediately:
    """Leaving must not itself move anything."""

    async def test_away_keeps_tracking_until_a_close(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")
        close = async_mock_service(hass, "cover", "close_cover_tilt")

        # tilt 20 -> target is above it, so this cycle opens: no descent, no latch.
        coordinator = await make_coordinator(tilt=20, presence="off")
        await coordinator._async_update_data()

        assert coordinator.presence_away is True
        assert coordinator.presence_parked is False
        assert len(set_tilt) == 1, "still tracking before the first close"
        assert not close

    async def test_away_alone_does_not_park(
        self, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(presence="off")
        assert coordinator.presence_parked is False


class TestLatch:
    """The next close-through-0% is where an empty house parks."""

    async def test_descent_parks_instead_of_reopening(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The summer flip forces a descent; away, we stop at 0% and stay.

        Sun overhead and past the flip threshold (84°) puts us in phase B,
        whose target is ~15% — so the loop wants a big descent from 90%. The
        descent recalibration closes through 0%: that's the parking moment.
        """
        coordinator = await make_coordinator(
            tilt=90, presence="off", elevation="88", azimuth="180"
        )
        coordinator._descent_calibrated = False
        calls = mock_working_cover(hass)

        await coordinator._async_update_data()

        assert coordinator.presence_parked is True
        assert len(calls["close_cover_tilt"]) == 1, "the descent close happened"
        assert not calls["set_cover_tilt_position"], (
            "must NOT reopen to the computed target"
        )
        assert coordinator.final_target == 0.0

    async def test_parked_survives_a_restart(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Persisted, so the pergola stays shut the next day too."""
        coordinator = await make_coordinator(presence="off")
        coordinator._presence_parked = True
        await coordinator._save_state()

        second = await make_coordinator(presence="off")
        assert second._presence_parked is True

    async def test_parked_holds_target_at_zero(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        close = async_mock_service(hass, "cover", "close_cover_tilt")
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")

        coordinator = await make_coordinator(tilt=0, presence="off")
        coordinator._presence_parked = True
        await coordinator._async_update_data()

        assert coordinator.final_target == 0.0
        # Already at 0% — the deadband means no command at all.
        assert not close and not set_tilt


class TestManualOpenReleasesTheLatch:
    """A parked pergola is at 0% by construction, so an open one was opened
    by a person — and a person beats the automation.

    The regression: v1.23.1 drove a hand-opened pergola back to 0% ten
    minutes after the owners got home, because the 30 min resume debounce
    still had the latch set and the parked branch never asked *why* the
    cover was open.
    """

    async def test_manual_open_while_parked_resumes(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        close = async_mock_service(hass, "cover", "close_cover_tilt")
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")

        # Home for 10 of the 30 required minutes, pergola opened by remote.
        coordinator = await make_coordinator(tilt=69, presence="on")
        coordinator._presence_parked = True
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(
            minutes=10
        )

        await coordinator._async_update_data()

        assert coordinator._presence_parked is False
        assert not close, "must not fight the manual open"
        assert len(set_tilt) == 1, "tracking resumed on the same tick"
        assert coordinator.blocked_by != "parked_away"

    async def test_manual_open_while_away_resumes_then_reparks(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Whoever opened it wins; the next natural close re-parks."""
        calls = mock_working_cover(hass)

        coordinator = await make_coordinator(tilt=69, presence="off")
        coordinator._presence_parked = True

        await coordinator._async_update_data()
        assert coordinator._presence_parked is False
        assert not calls["close_cover_tilt"]

        # Phase-B sun → big descent → recalibration through 0% → park.
        hass.states.async_set(
            COVER, "open", {"current_tilt_position": 90}
        )
        hass.states.async_set("sensor.sun_elevation", "88")
        await hass.async_block_till_done()
        coordinator._descent_calibrated = False

        await coordinator._async_update_data()

        assert coordinator._presence_parked is True
        assert len(calls["close_cover_tilt"]) == 1

    async def test_manual_open_unlatch_survives_a_restart(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        async_mock_service(hass, "cover", "set_cover_tilt_position")
        coordinator = await make_coordinator(tilt=69, presence="on")
        coordinator._presence_parked = True

        await coordinator._async_update_data()
        assert coordinator._presence_parked is False

        second = await make_coordinator(tilt=69, presence="on")
        assert second._presence_parked is False

    async def test_closed_pergola_stays_parked(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Below CLOSED_THRESHOLD nothing was opened — the latch holds."""
        coordinator = await make_coordinator(tilt=1, presence="on")
        coordinator._presence_parked = True

        await coordinator._async_update_data()

        assert coordinator._presence_parked is True
        assert coordinator.blocked_by == "parked_away"

    async def test_unavailable_cover_stays_parked(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """An unreadable position reads 0% — fail-safe is to stay parked."""
        coordinator = await make_coordinator(tilt=0, presence="on")
        coordinator._presence_parked = True
        hass.states.async_set(COVER, "unavailable", {})
        await hass.async_block_till_done()

        await coordinator._async_update_data()

        assert coordinator._presence_parked is True

    async def test_manual_open_retries_a_skipped_calibration(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Parked across midnight, then opened by hand: the calibration that
        was skipped "because parked" must run now, so `ready` comes back."""
        async_mock_service(hass, "cover", "set_cover_tilt_position")
        coordinator = await make_coordinator(
            tilt=69, presence="on", ready=False
        )
        coordinator._presence_parked = True
        coordinator._calibration_deferred = True

        await coordinator._async_update_data()
        await hass.async_block_till_done()

        assert coordinator._presence_parked is False
        assert coordinator._pergola_ready is True


class TestResume:
    async def test_brief_return_does_not_resume(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """30 min of continuous presence is required — a flap isn't enough."""
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")

        coordinator = await make_coordinator(tilt=0, presence="on")
        coordinator._presence_parked = True
        await coordinator._async_update_data()

        assert coordinator._presence_parked is True, "still within the delay"
        assert not set_tilt

    async def test_resumes_after_the_delay(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")

        coordinator = await make_coordinator(tilt=0, presence="on")
        coordinator._presence_parked = True
        # Presence has been back for longer than presence_resume_delay.
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(minutes=31)

        await coordinator._async_update_data()

        assert coordinator._presence_parked is False
        assert len(set_tilt) == 1, "tracking resumes"

    async def test_zero_delay_resumes_at_once(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        async_mock_service(hass, "cover", "set_cover_tilt_position")
        coordinator = await make_coordinator(
            tilt=0, presence="on", presence_resume_delay=0
        )
        coordinator._presence_parked = True

        await coordinator._async_update_data()

        assert coordinator._presence_parked is False

    async def test_leaving_again_restarts_the_clock(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """A return that doesn't last must not bank credit toward the delay."""
        coordinator = await make_coordinator(presence="on")
        coordinator._presence_parked = True
        await coordinator._note_presence()
        assert coordinator._presence_on_since is not None

        hass.states.async_set(PRESENCE, "off")
        await hass.async_block_till_done()
        await coordinator._note_presence()

        assert coordinator._presence_on_since is None


class TestScopeAndSafety:
    async def test_winter_is_unaffected(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Presence parking is a summer feature only."""
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")

        coordinator = await make_coordinator(
            tilt=20, presence="off", mode=MODE_WINTER
        )
        coordinator._presence_parked = True

        assert coordinator.presence_parked is False
        await coordinator._async_update_data()
        assert len(set_tilt) == 1, "winter keeps tracking regardless"

    @pytest.mark.parametrize("state", ["unknown", "unavailable", "home", "on"])
    async def test_only_a_positive_away_counts(
        self, make_coordinator, state: str
    ) -> None:
        """A broken or missing tracker must never park the pergola."""
        coordinator = await make_coordinator(presence=state)
        assert coordinator.presence_away is False

    @pytest.mark.parametrize("state", ["off", "not_home"])
    async def test_both_away_vocabularies(
        self, make_coordinator, state: str
    ) -> None:
        """binary_sensor/input_boolean say `off`; person/device_tracker `not_home`."""
        coordinator = await make_coordinator(presence=state)
        assert coordinator.presence_away is True

    async def test_no_presence_entity_is_inert(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")

        coordinator = await make_coordinator(tilt=20, presence_entity=None)
        await coordinator._async_update_data()

        assert coordinator.presence_away is False
        assert coordinator.presence_parked is False
        assert len(set_tilt) == 1


class TestCalibrationInteraction:
    async def test_parked_skips_calibration(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Once parked, don't calibrate — `ready` stays off, nothing moves."""
        close = async_mock_service(hass, "cover", "close_cover_tilt")

        coordinator = await make_coordinator(
            tilt=0, presence="off", ready=False
        )
        coordinator._presence_parked = True

        await coordinator._async_calibrate()

        assert not close
        assert coordinator._pergola_ready is False
        assert coordinator._calibration_deferred is True

    async def test_calibration_never_closes(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The dawn step unlocks without moving, even when the position is
        not one the integration set — the first descent of the day zeroes
        the mechanism anyway. So it can't be the parking moment either.
        """
        calls = mock_working_cover(hass)
        coordinator = await make_coordinator(
            tilt=50, presence="off", ready=False
        )
        coordinator._last_known_position = None

        await coordinator._async_calibrate()

        assert not calls["close_cover_tilt"]
        assert coordinator._pergola_ready is True
        assert coordinator._descent_calibrated is False
        assert coordinator.calibrated_today is True
        assert coordinator._presence_parked is False

    async def test_dawn_opening_goes_straight_to_target(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Hand-opened to 69% the evening before, first target above it:
        no close, just the opening."""
        calls = mock_working_cover(hass)
        coordinator = await make_coordinator(
            tilt=69, presence="on", ready=False
        )
        coordinator._last_known_position = 0.0
        # Phase-A sun, so the target is well above 69%.
        hass.states.async_set("sensor.sun_elevation", "70")
        await hass.async_block_till_done()

        await coordinator._async_calibrate()
        await hass.async_block_till_done()
        await coordinator._async_update_data()

        assert not calls["close_cover_tilt"]
        moved = calls["set_cover_tilt_position"] + calls["open_cover_tilt"]
        assert len(moved) == 1

    async def test_dawn_descent_still_zeroes(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """When the first move IS a descent the existing rule closes
        through 0% first — the zero the dawn close used to provide."""
        calls = mock_working_cover(hass)
        coordinator = await make_coordinator(
            tilt=90, presence="on", ready=False, elevation="88"
        )
        coordinator._last_known_position = 0.0

        await coordinator._async_calibrate()
        # The refresh the calibration requests runs the first cycle.
        await hass.async_block_till_done()

        assert len(calls["close_cover_tilt"]) == 1
        assert coordinator._descent_calibrated is True

    async def test_drift_skip_does_not_latch(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Skipping the close means the blades aren't at 0% — so don't claim
        to be parked there. Only a close that actually ran can latch."""
        calls = mock_working_cover(hass)

        coordinator = await make_coordinator(
            tilt=50, presence="off", ready=False
        )
        coordinator._last_known_position = 50.0  # matches tilt → drift-skip

        await coordinator._async_calibrate()

        assert not calls["close_cover_tilt"], "drift-skip issues no command"
        assert coordinator._presence_parked is False


class TestPresenceListener:
    async def test_entity_added_does_not_refresh(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Same startup guard as the rain and lock listeners."""
        coordinator = await make_coordinator()

        with patch.object(
            coordinator, "async_request_refresh", new=AsyncMock()
        ) as refresh:
            coordinator._on_presence_change(
                state_event(PRESENCE, old=None, new="on")
            )
            await hass.async_block_till_done()

        refresh.assert_not_called()

    async def test_arrival_refreshes(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Starts the resume clock on the next cycle, not up to 5 min later."""
        coordinator = await make_coordinator()

        with patch.object(
            coordinator, "async_request_refresh", new=AsyncMock()
        ) as refresh:
            coordinator._on_presence_change(
                state_event(PRESENCE, old="off", new="on")
            )
            await hass.async_block_till_done()

        refresh.assert_called_once()


class TestResumeIsNotGatedOnTheWeather:
    """The regression class: bookkeeping runs before every movement guard.

    v1.22.0 called ``_note_presence`` *below* the elevation and humidity
    guards, so on the maintainer's install ten hours of humidity above the
    threshold meant the resume clock never started. The pergola stayed
    parked "for an empty house" a day and a half after everyone got home.
    """

    async def test_humidity_alone_no_longer_blocks_anything(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Muggy air is not wet blades — the original freeze, at the root.

        Humidity above the threshold used to skip the whole cycle. With no
        rain on record it must now be inert: the latch clears *and* the
        pergola tracks.
        """
        coordinator = await make_coordinator(
            tilt=20, presence="on", humidity="90"
        )
        assert coordinator._rain_last_on is None
        coordinator._presence_parked = True
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(
            minutes=31
        )
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator._presence_parked is False
        assert len(calls) == 1
        assert coordinator.blocked_by == ""

    async def test_wet_blades_still_resume(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """A guard that really does block movement must not block the clock."""
        coordinator = await make_coordinator(
            tilt=0, presence="on", moisture="on"
        )
        coordinator._presence_parked = True
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(
            minutes=31
        )
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator._presence_parked is False
        # …and nothing moved: the blades are still wet, as intended.
        assert len(calls) == 0
        assert coordinator.blocked_by == "wet_blades"

    async def test_clock_starts_below_min_elevation(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Coming home after dark banks the wait instead of losing it."""
        coordinator = await make_coordinator(
            tilt=0, presence="on", elevation="5"
        )
        coordinator._presence_parked = True
        calls = async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator._presence_on_since is not None
        assert coordinator._presence_parked is True
        assert len(calls) == 0
        assert coordinator.blocked_by == "low_sun"

    async def test_rain_hold_still_resumes(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Same for rain — the hold is about talking to the controller."""
        coordinator = await make_coordinator(
            tilt=0, presence="on", rain="on"
        )
        coordinator._presence_parked = True
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(
            minutes=31
        )

        await coordinator._async_update_data()

        assert coordinator._presence_parked is False
        assert coordinator.blocked_by == "rain"

    async def test_safety_lock_still_resumes(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """A closing lock holds the blades, not the bookkeeping."""
        coordinator = await make_coordinator(
            tilt=0, presence="on", lock="temperature"
        )
        coordinator._presence_parked = True
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(
            minutes=31
        )

        await coordinator._async_update_data()

        assert coordinator._presence_parked is False
        assert coordinator.blocked_by == "safety_lock"

    async def test_manual_mode_still_tracks_the_clock(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Manuel disables movement, not bookkeeping.

        Otherwise switching back to Ete would restart a wait that has
        already been served.
        """
        coordinator = await make_coordinator(presence="on", mode=MODE_MANUAL)

        await coordinator._async_update_data()

        assert coordinator._presence_on_since is not None
        assert coordinator.blocked_by == "manual"

    async def test_unlatch_survives_a_restart(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """An unlatch decided on a blocked cycle must be persisted.

        The cycle's normal save is past the humidity guard, so without
        ``_note_presence`` saving for itself the latch would come back on
        the next restart.
        """
        coordinator = await make_coordinator(
            tilt=0, presence="on", elevation="5"
        )
        coordinator._presence_parked = True
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(
            minutes=31
        )

        await coordinator._async_update_data()
        assert coordinator._presence_parked is False

        second = await make_coordinator(tilt=0, presence="on", elevation="5")
        assert second._presence_parked is False

    async def test_broken_tracker_fails_open(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """An unreadable source counts as present, here too.

        Holding the clock on a missing reading would be the worse failure
        mode: a deleted presence entity would keep the pergola shut for
        good. Unknown reads as present everywhere else in the integration
        for the same reason, and now does so on blocked cycles as well.
        """
        coordinator = await make_coordinator(
            tilt=0, presence="unknown", elevation="5"
        )
        coordinator._presence_parked = True
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(
            minutes=31
        )

        await coordinator._async_update_data()

        assert coordinator._presence_parked is False

    async def test_first_run_does_not_touch_the_clock(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The boot cycle can't trust the presence entity yet.

        At that point it often hasn't loaded, and an unreadable source
        counts as present — so stamping here would bank a false arrival and
        (now that the stamp is persisted) write it to the store. One cycle
        later the entity is there.
        """
        coordinator = await make_coordinator(presence="on")
        coordinator._first_run = True
        coordinator._presence_parked = True
        coordinator._presence_on_since = None

        await coordinator._async_update_data()

        assert coordinator._presence_on_since is None
        assert coordinator._presence_parked is True
        assert coordinator.blocked_by == "startup"


class TestDiagnostics:
    """`blocked_by` and the resume countdown, the two things that were
    invisible when this bug was diagnosed."""

    async def test_blocked_by_is_empty_when_moving(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(tilt=20)
        async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blocked_by == ""

    async def test_away_outranks_deadband(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """A parked pergola already at 0% reports why a human cares."""
        coordinator = await make_coordinator(tilt=0, presence="off")
        coordinator._presence_parked = True

        await coordinator._async_update_data()

        assert coordinator.blocked_by == "parked_away"

    async def test_countdown_while_waiting_out_the_delay(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(tilt=0, presence="on")
        coordinator._presence_parked = True
        coordinator._presence_on_since = dt_util.utcnow() - timedelta(
            minutes=10
        )

        remaining = coordinator.presence_resume_remaining

        assert remaining is not None
        assert 19.5 <= remaining <= 20.5

    async def test_countdown_is_none_when_not_parked(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        coordinator = await make_coordinator(presence="on")

        assert coordinator.presence_resume_remaining is None

    async def test_countdown_is_none_while_away(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The clock is reset while nobody's home, so there's nothing to show."""
        coordinator = await make_coordinator(tilt=0, presence="off")
        coordinator._presence_parked = True

        await coordinator._async_update_data()

        assert coordinator.presence_resume_remaining is None

    async def test_no_save_when_nothing_changed(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The persistence is gated on an actual mutation.

        A blocked cycle that finds the clock already stamped must not write
        the store — otherwise relocating the bookkeeping to the top of the
        loop would double every install's write rate.
        """
        coordinator = await make_coordinator(
            tilt=0, presence="on", elevation="5"
        )
        # First blocked cycle stamps the clock (and saves).
        await coordinator._async_update_data()
        assert coordinator._presence_on_since is not None

        with patch.object(
            coordinator, "_save_state", AsyncMock()
        ) as save:
            await coordinator._async_update_data()

        save.assert_not_called()

    async def test_clock_start_survives_a_restart(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """The stamp itself is persisted, not just the unlatch.

        Without it, a restart during the resume delay would restart the
        whole 30 minutes.
        """
        coordinator = await make_coordinator(
            tilt=0, presence="on", elevation="5"
        )
        await coordinator._async_update_data()
        stamped = coordinator._presence_on_since
        assert stamped is not None

        second = await make_coordinator(tilt=0, presence="on", elevation="5")
        assert second._presence_on_since == stamped

    async def test_reason_does_not_leak_across_cycles(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Cleared at the top of every cycle, so a stale reason can't stick."""
        coordinator = await make_coordinator(tilt=0, moisture="on")
        await coordinator._async_update_data()
        assert coordinator.blocked_by == "wet_blades"

        hass.states.async_set(MOISTURE, "off")
        await hass.async_block_till_done()
        async_mock_service(hass, "cover", "set_cover_tilt_position")

        await coordinator._async_update_data()

        assert coordinator.blocked_by == ""

    async def test_at_target_is_not_a_blocking_reason(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """Sitting on the target is the healthy state, not a block."""
        coordinator = await make_coordinator(tilt=20)
        async_mock_service(hass, "cover", "set_cover_tilt_position")
        await coordinator._async_update_data()
        target = coordinator.final_target

        hass.states.async_set(
            COVER, "open", {"current_tilt_position": target}
        )
        await hass.async_block_till_done()
        await coordinator._async_update_data()

        assert coordinator.blocked_by == ""
