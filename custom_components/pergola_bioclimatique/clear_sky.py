"""Learned clear-sky reference per sun position.

A fixed threshold cannot tell "bright overcast" from "sunny" all year round:
what a sensor reads under a clear sky depends on the sun's position, on the
sensor's real orientation and on whatever shades it. Rather than model any
of that, the envelope *remembers* the highest reading seen at each sun
position — the same position always means the same clear-sky reading,
whatever the season — and "sunny" becomes a fraction of that.

No Home Assistant imports: the test suite loads this module standalone.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator

# Bin size. Small enough that a clear-sky reading varies little inside one
# bin (≈12% across 2.5° of elevation at 20°), large enough to fill quickly.
AZ_BIN_DEG = 5.0
EL_BIN_DEG = 2.5
_AZ_BINS = int(360 / AZ_BIN_DEG)

# A bin loses this share once per day it is visited, before the day's
# readings can raise it again. Lets the reference follow soiling, ageing or
# new shade, and forget an outlier. Unvisited bins keep their value: the sun
# only returns to a position months later.
DAILY_DECAY = 0.01

# An unlearned bin borrows from learned neighbours this many bins away.
NEIGHBOUR_AZ_BINS = 2
NEIGHBOUR_EL_BINS = 1

# The "cloudy" threshold sits at this share of the "sunny" one; in between
# the previous state is kept, so a reading hovering at the limit can't flap.
HOLD_BAND = 2 / 3

HOUR_S = 3600
DAY_S = 86400
# Sub-step used to spread hourly statistics along the sun's path.
SEED_STEP_S = 600

Bin = tuple[int, int]
# Epoch seconds → (azimuth, elevation) in degrees.
SunPosition = Callable[[float], tuple[float, float]]


def bin_of(azimuth: float, elevation: float) -> Bin | None:
    """Bin holding this sun position, or None when the sun is down."""
    if elevation <= 0:
        return None
    return (
        int((azimuth % 360.0) // AZ_BIN_DEG),
        int(elevation // EL_BIN_DEG),
    )


def epoch_day(timestamp: float) -> int:
    """UTC day number, the clock the daily decay runs on."""
    return int(timestamp // DAY_S)


class ClearSkyEnvelope:
    """Highest reading seen at each sun position, slowly forgotten."""

    def __init__(self, ceiling: float | None = None) -> None:
        """``ceiling`` caps what a reading may teach (sensor glitches)."""
        self._bins: dict[Bin, tuple[float, int]] = {}
        self._ceiling = ceiling
        self.dirty = False

    def __len__(self) -> int:
        return len(self._bins)

    def observe(
        self, azimuth: float, elevation: float, value: float, day: int
    ) -> None:
        """Teach the envelope one reading taken on ``day`` (see epoch_day)."""
        key = bin_of(azimuth, elevation)
        if key is None or value <= 0:
            return
        if self._ceiling is not None:
            value = min(value, self._ceiling)
        known = self._bins.get(key)
        learned, last_day = known if known else (0.0, day)
        if day > last_day:
            learned *= 1 - DAILY_DECAY
        updated = (max(learned, value), max(day, last_day))
        if updated != known:
            self._bins[key] = updated
            self.dirty = True

    def expected(self, azimuth: float, elevation: float) -> float | None:
        """Clear-sky reading expected at this sun position, None if unknown."""
        key = bin_of(azimuth, elevation)
        if key is None:
            return None
        known = self._bins.get(key)
        if known:
            return known[0]
        return self._from_neighbours(key)

    def _from_neighbours(self, key: Bin) -> float | None:
        """Mean of the learned bins around ``key``, nearer ones weighing more."""
        total = 0.0
        weights = 0.0
        for d_az in range(-NEIGHBOUR_AZ_BINS, NEIGHBOUR_AZ_BINS + 1):
            for d_el in range(-NEIGHBOUR_EL_BINS, NEIGHBOUR_EL_BINS + 1):
                known = self._bins.get(
                    ((key[0] + d_az) % _AZ_BINS, key[1] + d_el)
                )
                if known:
                    weight = 1.0 / (abs(d_az) + abs(d_el))
                    total += weight * known[0]
                    weights += weight
        return total / weights if weights else None

    def merge(self, other: ClearSkyEnvelope) -> None:
        """Keep, bin by bin, the higher of the two envelopes."""
        for key, (value, day) in other._bins.items():
            known = self._bins.get(key)
            if known is None or value > known[0]:
                self._bins[key] = (value, max(day, known[1] if known else day))
                self.dirty = True

    def to_dict(self) -> dict[str, list[float]]:
        """JSON-serialisable form: ``"az:el" → [value, day]``."""
        return {
            f"{az}:{el}": [round(value, 1), day]
            for (az, el), (value, day) in self._bins.items()
        }

    def load(self, data: dict[str, list[float]] | None) -> None:
        """Restore from ``to_dict`` output, skipping anything malformed."""
        for key, item in (data or {}).items():
            try:
                az, el = (int(part) for part in key.split(":"))
                self._bins[(az, el)] = (float(item[0]), int(item[1]))
            except (ValueError, TypeError, IndexError):
                continue


def sunny_thresholds(
    fixed_threshold: float, expected: float | None, ratio: float
) -> tuple[float, float]:
    """(sunny above, cloudy at or below) for one sensor.

    ``fixed_threshold`` is the configured, position-only threshold; the
    learned reference can only raise the bar above it, never lower it. So
    an envelope that has only ever seen overcast days changes nothing, and
    the fixed threshold stays the floor that makes day one safe. With no
    reference (or ``ratio`` 0) both values equal the fixed threshold.
    """
    if expected is None or ratio <= 0:
        return fixed_threshold, fixed_threshold
    sunny_above = max(fixed_threshold, ratio * expected)
    cloudy_below = max(fixed_threshold, ratio * HOLD_BAND * expected)
    return sunny_above, cloudy_below


def clearness(value: float, expected: float | None) -> float | None:
    """Reading as a share of the clear-sky reference (diagnostics)."""
    if not expected:
        return None
    return round(value / expected, 2)


def _along_the_path(
    samples: list[tuple[float, float]],
) -> Iterator[tuple[float, float]]:
    """Hourly samples, plus linear sub-steps between consecutive hours.

    An hourly mean alone would teach one sun position per hour and leave
    the bins in between empty. Between two clear hours the straight line
    sits just under the real curve; next to a cloudy hour it sits lower
    still — it never overshoots the clear-sky reading.
    """
    for (t0, v0), (t1, v1) in zip(samples, samples[1:]):
        yield t0, v0
        if t1 - t0 == HOUR_S:
            for step in range(SEED_STEP_S, HOUR_S, SEED_STEP_S):
                yield t0 + step, v0 + (v1 - v0) * step / HOUR_S
    if samples:
        yield samples[-1]


def seed_from_hourly_means(
    envelope: ClearSkyEnvelope,
    rows: Iterable[tuple[float, float | None]],
    sun_position: SunPosition,
) -> None:
    """Teach the envelope from ``(hour start, mean)`` statistics rows.

    Means, not maxima: an hourly maximum is an instantaneous peak, often
    cloud-edge enhancement above the clear-sky value. The mean of a clear
    hour is the reading at mid-hour.
    """
    samples = sorted(
        (start + HOUR_S / 2, mean) for start, mean in rows if mean is not None
    )
    for timestamp, value in _along_the_path(samples):
        if value <= 0:
            continue
        azimuth, elevation = sun_position(timestamp)
        envelope.observe(azimuth, elevation, value, epoch_day(timestamp))
