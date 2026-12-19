"""Tests for the learned clear-sky reference (pure, no Home Assistant)."""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent / "custom_components" / "pergola_bioclimatique")
)
from clear_sky import (  # noqa: E402
    DAILY_DECAY,
    HOLD_BAND,
    HOUR_S,
    ClearSkyEnvelope,
    bin_of,
    clearness,
    epoch_day,
    seed_from_hourly_means,
    sunny_thresholds,
)
from solar import (  # noqa: E402
    CloudReading,
    azimuth_in_window,
    compute_pv_threshold,
    decide_sunny,
    panel_cos_aoi,
    smooth_pv,
)

DAY = 20000  # any epoch day
MIDNIGHT = DAY * 86400.0


def december_sun(timestamp: float) -> tuple[float, float]:
    """Sun position near the winter solstice at 43.7°N, solar noon 11:42 UTC."""
    lat, dec = math.radians(43.7), math.radians(-23.4)
    hour = (timestamp % 86400) / 3600
    angle = math.radians(15 * (hour - 11.7))
    elevation = math.asin(
        math.sin(lat) * math.sin(dec)
        + math.cos(lat) * math.cos(dec) * math.cos(angle)
    )
    azimuth = 180 + math.degrees(
        math.atan2(
            math.sin(angle),
            math.cos(angle) * math.sin(lat) - math.tan(dec) * math.cos(lat),
        )
    )
    return azimuth, math.degrees(elevation)


class TestBinOf:
    def test_sun_below_horizon_has_no_bin(self) -> None:
        assert bin_of(180, 0) is None

    def test_azimuth_wraps_at_north(self) -> None:
        assert bin_of(361, 10) == bin_of(1, 10)

    def test_nearby_positions_share_a_bin(self) -> None:
        assert bin_of(165.5, 21) == bin_of(168, 22)

    def test_distinct_elevations_split(self) -> None:
        assert bin_of(165, 21) != bin_of(165, 23)


class TestEnvelope:
    def test_unknown_position_has_no_reference(self) -> None:
        assert ClearSkyEnvelope().expected(165, 22) is None

    def test_remembers_a_reading(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1500, DAY)
        assert envelope.expected(165, 22) == 1500

    def test_keeps_the_highest_reading(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1500, DAY)
        envelope.observe(165, 22, 300, DAY)
        assert envelope.expected(165, 22) == 1500

    def test_decays_once_per_visited_day(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1000, DAY)
        envelope.observe(165, 22, 100, DAY + 1)
        envelope.observe(165, 22, 100, DAY + 1)
        assert envelope.expected(165, 22) == pytest.approx(
            1000 * (1 - DAILY_DECAY)
        )

    def test_a_long_absence_decays_only_once(self) -> None:
        """The sun returns to a position months later: nothing was lost."""
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1000, DAY)
        envelope.observe(165, 22, 100, DAY + 180)
        assert envelope.expected(165, 22) == pytest.approx(
            1000 * (1 - DAILY_DECAY)
        )

    def test_overcast_weeks_keep_most_of_the_reference(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1000, DAY)
        for offset in range(1, 22):
            envelope.observe(165, 22, 200, DAY + offset)
        assert envelope.expected(165, 22) > 800

    def test_clear_day_restores_a_decayed_reference(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1000, DAY)
        envelope.observe(165, 22, 1000, DAY + 1)
        assert envelope.expected(165, 22) == 1000

    def test_ceiling_caps_a_glitch(self) -> None:
        envelope = ClearSkyEnvelope(ceiling=3600)
        envelope.observe(165, 22, 65000, DAY)
        assert envelope.expected(165, 22) == 3600

    @pytest.mark.parametrize("value", [0, -40])
    def test_dead_or_negative_reading_teaches_nothing(self, value) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, value, DAY)
        assert len(envelope) == 0

    def test_night_reading_teaches_nothing(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, -3, 50, DAY)
        assert len(envelope) == 0

    def test_unlearned_bin_borrows_from_a_neighbour(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1500, DAY)
        assert envelope.expected(172, 22) == 1500

    def test_nearer_neighbour_weighs_more(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(160, 22, 1000, DAY)
        envelope.observe(175, 22, 2000, DAY)
        # 167° is one bin from 160°, two bins from 175°.
        assert envelope.expected(167, 22) == pytest.approx(4000 / 3)

    def test_far_bins_are_not_borrowed(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1500, DAY)
        assert envelope.expected(200, 22) is None

    def test_neighbours_wrap_around_north(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(358, 10, 400, DAY)
        assert envelope.expected(2, 10) == 400

    def test_observing_marks_dirty(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1500, DAY)
        assert envelope.dirty is True

    def test_lower_reading_same_day_stays_clean(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1500, DAY)
        envelope.dirty = False
        envelope.observe(165, 22, 300, DAY)
        assert envelope.dirty is False

    def test_round_trips_through_storage(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.observe(165, 22, 1500.04, DAY)
        restored = ClearSkyEnvelope()
        restored.load(envelope.to_dict())
        assert restored.to_dict() == {"33:8": [1500.0, DAY]}

    def test_load_skips_malformed_entries(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.load({"bad": [1, 2], "33:8": ["x"], "34:8": [900, DAY]})
        assert envelope.to_dict() == {"34:8": [900.0, DAY]}

    def test_load_accepts_nothing(self) -> None:
        envelope = ClearSkyEnvelope()
        envelope.load(None)
        assert len(envelope) == 0

    def test_merge_keeps_the_higher_value(self) -> None:
        live, seed = ClearSkyEnvelope(), ClearSkyEnvelope()
        live.observe(165, 22, 400, DAY)
        live.observe(200, 22, 1700, DAY)
        seed.observe(165, 22, 1500, DAY - 30)
        seed.observe(200, 22, 900, DAY - 30)
        live.merge(seed)
        assert (live.expected(165, 22), live.expected(200, 22)) == (1500, 1700)


class TestSunnyThresholds:
    def test_no_reference_keeps_the_fixed_threshold(self) -> None:
        assert sunny_thresholds(410, None, 0.6) == (410, 410)

    def test_ratio_zero_disables_the_reference(self) -> None:
        assert sunny_thresholds(410, 1550, 0) == (410, 410)

    def test_reference_raises_the_bar(self) -> None:
        assert sunny_thresholds(410, 1550, 0.6)[0] == pytest.approx(930)

    def test_cloudy_threshold_sits_below_the_sunny_one(self) -> None:
        assert sunny_thresholds(410, 1550, 0.6)[1] == pytest.approx(
            930 * HOLD_BAND
        )

    def test_reference_never_lowers_the_fixed_threshold(self) -> None:
        """An envelope that only ever saw overcast changes nothing."""
        assert sunny_thresholds(410, 450, 0.6) == (410, 410)


class TestClearness:
    def test_share_of_the_reference(self) -> None:
        assert clearness(451, 1550) == 0.29

    @pytest.mark.parametrize("expected", [None, 0])
    def test_unknown_without_a_reference(self, expected) -> None:
        assert clearness(451, expected) is None


class TestDecideSunny:
    def test_between_thresholds_holds_sunny(self) -> None:
        assert decide_sunny([CloudReading(800, 930, 620, True)], True) is True

    def test_between_thresholds_holds_cloudy(self) -> None:
        assert decide_sunny([CloudReading(800, 930, 620, True)], False) is False

    def test_below_the_cloudy_threshold_goes_cloudy(self) -> None:
        assert decide_sunny([CloudReading(500, 930, 620, True)], True) is False

    def test_one_sunny_vote_wins(self) -> None:
        readings = [
            CloudReading(500, 930, 620, True),
            CloudReading(60000, 36000, 24000, True),
        ]
        assert decide_sunny(readings, False) is True

    def test_unobservable_sensor_does_not_vote(self) -> None:
        readings = [
            CloudReading(5000, 930, 620, False),
            CloudReading(5000, 36000, 24000, True),
        ]
        assert decide_sunny(readings, True) is False

    def test_no_sensor_holds_previous(self) -> None:
        assert decide_sunny([], True) is True


class TestSeeding:
    def test_hourly_mean_lands_at_mid_hour(self) -> None:
        envelope = ClearSkyEnvelope()
        seed_from_hourly_means(
            envelope, [(MIDNIGHT + 11 * HOUR_S, 1845)], december_sun
        )
        assert envelope.expected(*december_sun(MIDNIGHT + 11.5 * HOUR_S)) == 1845

    def test_consecutive_hours_are_interpolated(self) -> None:
        envelope = ClearSkyEnvelope()
        rows = [(MIDNIGHT + 10 * HOUR_S, 1500), (MIDNIGHT + 11 * HOUR_S, 1800)]
        seed_from_hourly_means(envelope, rows, december_sun)
        # 11:00 is half-way between the two mid-hours.
        assert envelope.expected(*december_sun(MIDNIGHT + 11 * HOUR_S)) > 1600

    def test_gaps_are_not_interpolated(self) -> None:
        envelope = ClearSkyEnvelope()
        rows = [(MIDNIGHT + 9 * HOUR_S, 1100), (MIDNIGHT + 13 * HOUR_S, 1700)]
        seed_from_hourly_means(envelope, rows, december_sun)
        assert len(envelope) == 2

    def test_missing_and_dark_hours_are_skipped(self) -> None:
        envelope = ClearSkyEnvelope()
        rows = [(MIDNIGHT + 2 * HOUR_S, 0.0), (MIDNIGHT + 11 * HOUR_S, None)]
        seed_from_hourly_means(envelope, rows, december_sun)
        assert len(envelope) == 0

    def test_seeded_day_is_the_sample_day(self) -> None:
        envelope = ClearSkyEnvelope()
        seed_from_hourly_means(
            envelope, [(MIDNIGHT + 11 * HOUR_S, 1845)], december_sun
        )
        assert next(iter(envelope.to_dict().values()))[1] == epoch_day(MIDNIGHT)


# --- Replay of 2026-12-19: a heavily overcast day read as "sunny" -----------
#
# Reference install: 3 kWp, `pv_sunny_ratio` 0.2, panel declared 130°/30°,
# `lux_sunny_ratio` 25000, lux window 120–260°. Clear-sky hourly means are
# the best of the 30 previous days (recorder statistics, UTC hours 9–13).
CLEAR_PV = {9: 1135, 10: 1557, 11: 1845, 12: 1919, 13: 1736}
CLEAR_LUX = {9: 34222, 10: 61901, 11: 85008, 12: 98120, 13: 100000}
# One reading per 5 min cycle from 10:25 UTC. A thin patch of cloud lifted
# PV to ~700 then 515 W and lux to ~12 klx around 10:50.
OVERCAST_PV = [150, 180, 200, 170, 250, 718, 515, 300, 220, 180]
OVERCAST_LUX = [4200, 5000, 5600, 4800, 6500, 12047, 10015, 8000, 6000, 5000]
REPLAY_START = MIDNIGHT + 10 * HOUR_S + 25 * 60
CYCLE_S = 300
ALPHA = 0.4


def _reference(hourly: dict[int, float]) -> ClearSkyEnvelope:
    envelope = ClearSkyEnvelope()
    rows = [(MIDNIGHT - 86400 + h * HOUR_S, v) for h, v in hourly.items()]
    seed_from_hourly_means(envelope, rows, december_sun)
    return envelope


def _replay(
    pv_raw: list[float], lux_raw: list[float], ratio: float,
    start_sunny: bool = False,
) -> list[bool]:
    """Sunny decision per cycle, as the coordinator computes it."""
    pv_ref, lux_ref = _reference(CLEAR_PV), _reference(CLEAR_LUX)
    pv_smooth, lux_smooth = pv_raw[0], lux_raw[0]
    sunny = start_sunny
    decisions = []
    for index, (pv, lux) in enumerate(zip(pv_raw, lux_raw)):
        azimuth, elevation = december_sun(REPLAY_START + index * CYCLE_S)
        pv_smooth = smooth_pv(pv, pv_smooth, ALPHA)
        lux_smooth = smooth_pv(lux, lux_smooth, ALPHA)
        pv_on, pv_off = sunny_thresholds(
            compute_pv_threshold(elevation, azimuth, 130, 30, 3000, 0.2),
            pv_ref.expected(azimuth, elevation), ratio,
        )
        lux_on, lux_off = sunny_thresholds(
            25000 * math.sin(math.radians(elevation)),
            lux_ref.expected(azimuth, elevation), ratio,
        )
        readings = [
            CloudReading(
                pv_smooth, pv_on, pv_off,
                panel_cos_aoi(elevation, azimuth, 130, 30) > 0.4,
            ),
            CloudReading(
                lux_smooth, lux_on, lux_off,
                azimuth_in_window(azimuth, 120, 260),
            ),
        ]
        sunny = decide_sunny(readings, sunny)
        decisions.append(sunny)
    return decisions


class TestOvercastDayReplay:
    def test_replay_sun_matches_the_observed_position(self) -> None:
        """Sanity: ~22° / ~165° around 10:50 UTC, as logged that day."""
        azimuth, elevation = december_sun(MIDNIGHT + 10 * HOUR_S + 50 * 60)
        assert (round(azimuth, -1), round(elevation)) == (170, 22)

    def test_fixed_thresholds_alone_went_sunny(self) -> None:
        """The bug: the bright patch crossed the position-only threshold."""
        assert any(_replay(OVERCAST_PV, OVERCAST_LUX, ratio=0))

    def test_clear_sky_reference_keeps_it_cloudy(self) -> None:
        assert not any(_replay(OVERCAST_PV, OVERCAST_LUX, ratio=0.6))

    def test_clear_day_goes_sunny_at_once(self) -> None:
        clear_pv = [1500, 1550, 1600, 1650, 1700, 1750, 1800, 1820, 1840, 1850]
        clear_lux = [58000, 61000, 64000, 67000, 70000, 73000, 76000, 79000,
                     82000, 85000]
        assert all(_replay(clear_pv, clear_lux, ratio=0.6))

    def test_hazy_sun_still_counts_as_sunny(self) -> None:
        """Thin veil at 75% of clear sky: there are shadows, track the sun."""
        hazy_pv = [0.75 * 1600] * 10
        hazy_lux = [0.75 * 65000] * 10
        assert all(_replay(hazy_pv, hazy_lux, ratio=0.6))

    def test_passing_cloud_does_not_end_a_sunny_spell(self) -> None:
        """One cycle at half power stays inside the hold band."""
        pv = [1600, 1600, 800, 1600, 1600]
        lux = [65000, 65000, 32000, 65000, 65000]
        assert all(_replay(pv, lux, ratio=0.6, start_sunny=True))

    def test_overcast_ends_a_sunny_spell(self) -> None:
        pv = [1600, 1600, 300, 200, 200, 200]
        lux = [65000, 65000, 12000, 6000, 6000, 6000]
        assert _replay(pv, lux, ratio=0.6, start_sunny=True)[-1] is False
