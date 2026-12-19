"""Pure solar geometry and target calculation functions."""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime


def azimuth_delta(azimuth: float, reference: float) -> float:
    """Smallest absolute angular difference between two azimuths (0-180°).

    Handles the 0/360 wraparound: delta(350°, 10°) is 20°, not 340°.
    """
    delta = abs(azimuth - reference) % 360.0
    return 360.0 - delta if delta > 180.0 else delta


def azimuth_in_window(
    azimuth: float, az_min: float, az_max: float
) -> bool:
    """True if azimuth lies in the clockwise arc from az_min to az_max.

    Handles windows that cross north (e.g. a north-facing pergola with
    face ± 90° = [280°, 100°]) and raw config values outside 0-360
    (face_azimuth − 90 can be negative). A span of 360° or more means
    the whole circle.
    """
    if az_max - az_min >= 360.0:
        return True
    azimuth %= 360.0
    az_min %= 360.0
    az_max %= 360.0
    if az_min <= az_max:
        return az_min <= azimuth <= az_max
    return azimuth >= az_min or azimuth <= az_max


def compute_profile_angle(
    elevation: float, azimuth: float, face_azimuth: float
) -> float:
    """Compute the profile angle of the sun relative to the pergola face.

    Returns the angle in degrees (0-180).
    """
    delta_azim = azimuth_delta(azimuth, face_azimuth)
    if delta_azim >= 180:
        return 0.0

    elev_rad = math.radians(elevation)
    delta_rad = math.radians(delta_azim)
    cos_delta = math.cos(delta_rad)

    if abs(cos_delta) < 0.001:
        return 90.0

    tan_p = math.tan(elev_rad) / cos_delta
    angle = math.degrees(math.atan(tan_p))
    return angle + 180.0 if angle < 0 else angle


def compute_winter_target(
    profile_angle: float, calibration_offset: float, current_pos: float,
    max_opening_angle: float, step_size: float,
) -> float:
    """Compute winter mode target: follow sun up, hold maximum on descent."""
    raw_angle = profile_angle + calibration_offset
    percent = angle_to_percent(raw_angle, max_opening_angle)
    stepped = quantize(percent, step_size)
    return max(stepped, current_pos)


def compute_summer_target(
    profile_angle: float,
    calibration_offset: float,
    max_opening_angle: float,
    step_size: float,
    pitch_ratio: float,
    flip_profile_threshold: float,
    summer_blade_offset: float = 0.0,
    phase_a_intercept: float = 40.0,
    cloudy_target: float | None = None,
) -> float:
    """Compute summer mode target.

    Output: HA cover tilt position percent. 0% = blades flat (rain
    position, cover "closed"). 100% = blades at max_opening_angle.

    Two phases with DIFFERENT models — calibrated independently against
    field observations:

    - phase A (profile_angle < flip_profile_threshold): **linear** ramp
      from (0, phase_a_intercept) to (flip_profile_threshold, 100).
      Empirical fit; the geometric cutoff formula has the wrong slope
      for real-blade physics in this regime.

    - phase B (profile_angle >= flip_profile_threshold): **cutoff**
      geometry,
          blade = profile − 90° + arccos(P/W·sin profile) + offset
      where offset = calibration_offset + summer_blade_offset.
      Capped when ``cloudy_target`` is provided: perpendicular blades
      (90° of max_opening_angle) are the last position that still
      projects shade — past it the geometry keeps opening toward 100%,
      but that's tracking sun the blades can no longer block. The cap
      is ``min(cloudy_target, perpendicular)``: cloudy_target can only
      lower the resting point, never push tracking past perpendicular.
      Phase B ramps up to the cap and rests there.

    Calibration:
      - flip_profile_threshold = profile where rays first leak past
        fully-tilted blades.
      - phase_a_intercept = target at profile=0; tune so phase A's
        ramp passes through your observed "minimum closure to block"
        at any known profile (linear interpolation).
      - pitch_ratio + summer_blade_offset = phase B shape.
    """
    if profile_angle < flip_profile_threshold:
        # Phase A: linear ramp.
        if profile_angle <= 0:
            return quantize(phase_a_intercept, step_size)
        target_pct = (
            phase_a_intercept
            + (100.0 - phase_a_intercept)
            * profile_angle
            / flip_profile_threshold
        )
        return quantize(target_pct, step_size)

    # Phase B: cutoff geometry.
    sin_arg = pitch_ratio * math.sin(math.radians(profile_angle))
    if sin_arg >= 1.0:
        pct = 100.0  # degenerate (sun in face plane)
    else:
        delta = math.degrees(math.acos(sin_arg))
        blade = (
            profile_angle - 90.0
            + delta
            + calibration_offset + summer_blade_offset
        )
        if blade <= 0:
            pct = 100.0  # degenerate
        else:
            pct = quantize(
                angle_to_percent(blade, max_opening_angle), step_size
            )
    # Cap at the last shade-casting position: perpendicular blades, or
    # the cloudy resting position if the user set it lower. Quantized so
    # the capped target matches the coordinator's quantized final.
    if cloudy_target is not None:
        perpendicular = angle_to_percent(90.0, max_opening_angle)
        cap = quantize(min(float(cloudy_target), perpendicular), step_size)
        pct = min(pct, cap)
    return pct


def compute_pv_threshold(
    sun_elevation: float, sun_azimuth: float,
    panel_azimuth: float, panel_tilt: float,
    pv_max: float, ratio: float,
) -> float:
    """Compute dynamic PV threshold for sun/cloud detection.

    Uses the angle-of-incidence cosine for a panel with the given azimuth
    and tilt, so the model reflects the actual roof orientation.
    """
    elev_rad = math.radians(sun_elevation)
    tilt_rad = math.radians(panel_tilt)
    delta_rad = math.radians(azimuth_delta(sun_azimuth, panel_azimuth))

    cos_aoi = max(
        0.0,
        math.sin(elev_rad) * math.cos(tilt_rad)
        + math.cos(elev_rad) * math.sin(tilt_rad) * math.cos(delta_rad),
    )
    return cos_aoi * pv_max * ratio


def panel_cos_aoi(
    sun_elevation: float, sun_azimuth: float,
    panel_azimuth: float, panel_tilt: float,
) -> float:
    """Cosine of the angle of incidence on the panel. 0 if behind the panel."""
    elev_rad = math.radians(sun_elevation)
    tilt_rad = math.radians(panel_tilt)
    delta_rad = math.radians(azimuth_delta(sun_azimuth, panel_azimuth))
    return max(
        0.0,
        math.sin(elev_rad) * math.cos(tilt_rad)
        + math.cos(elev_rad) * math.sin(tilt_rad) * math.cos(delta_rad),
    )


@dataclass(frozen=True)
class CloudReading:
    """One cloud sensor's smoothed reading and the thresholds it is judged by.

    ``on_threshold`` ≥ ``off_threshold``; when they are equal the sensor
    behaves as a plain threshold.
    """

    value: float
    on_threshold: float
    off_threshold: float
    observable: bool

    def vote(self) -> bool | None:
        """True = sunny, False = cloudy, None = in the hold band."""
        if self.value > self.on_threshold:
            return True
        if self.value > self.off_threshold:
            return None
        return False


def decide_sunny(readings: Iterable[CloudReading], previous: bool) -> bool:
    """Combine the observable sensors' votes into the sunny state.

    Any sunny vote wins. Otherwise a sensor in its hold band — or no
    observable sensor at all — keeps the previous decision, so neither a
    geometry blind-spot nor a reading hovering at the limit flips the state.
    """
    votes = [reading.vote() for reading in readings if reading.observable]
    if True in votes:
        return True
    if not votes or None in votes:
        return previous
    return False


def is_sunny(
    pv_smooth: float, pv_threshold: float, pv_observable: bool,
    lux_smooth: float, lux_threshold: float, lux_observable: bool,
    previous_is_sunny: bool,
) -> bool:
    """`decide_sunny` for a PV and a lux sensor with plain thresholds."""
    return decide_sunny(
        (
            CloudReading(pv_smooth, pv_threshold, pv_threshold, pv_observable),
            CloudReading(
                lux_smooth, lux_threshold, lux_threshold, lux_observable
            ),
        ),
        previous_is_sunny,
    )


def is_recent_save(
    saved_at_iso: str | None, now: datetime, max_age_seconds: float,
) -> bool:
    """True if a persisted-state timestamp is same-day and recent.

    Used to decide whether a restored ``is_sunny`` can be trusted after a
    restart/reload: a save from a few minutes ago (entry reload, HA
    restart) is still valid; yesterday evening's save is not — the first
    morning decision must not inherit it.
    """
    if not saved_at_iso:
        return False
    try:
        saved_at = datetime.fromisoformat(saved_at_iso)
    except (ValueError, TypeError):
        return False
    if saved_at.date() != now.date():
        return False
    age = (now - saved_at).total_seconds()
    return 0 <= age <= max_age_seconds


def rain_hold_active(
    is_on: bool,
    seconds_since_last_on: float | None,
    clear_delay_minutes: float,
) -> bool:
    """True while rain should hold all movement.

    Rain is "active" when the sensor reads on, and stays active for
    ``clear_delay_minutes`` after it was last seen on — so a shower that
    flickers dry for a minute doesn't immediately resume tracking. A delay
    of 0 makes this a pass-through of ``is_on`` (for a source that already
    debounces itself, e.g. a template/input_boolean helper).

    ``seconds_since_last_on`` is measured from when the caller last
    *observed the sensor on*, and is ``None`` when rain has never been
    seen. It is deliberately NOT the entity's ``last_changed``: a Home
    Assistant restart resets that, which held the pergola for a full
    delay window after every restart even in clear weather (v1.20.0).
    Tracking the last-on moment instead means a dry sensor with no recent
    rain never holds, while a restart *during* rain still rides out the
    remaining delay from the persisted timestamp.
    """
    if is_on:
        return True
    if seconds_since_last_on is None:
        return False
    if clear_delay_minutes <= 0:
        return False
    return seconds_since_last_on < clear_delay_minutes * 60


def blades_wet(
    moisture_on: bool | None,
    seconds_since_rain: float | None,
    humidity: float | None,
    humidity_max: float,
    dry_floor_minutes: float,
    humid_dry_minutes: float,
) -> bool:
    """True while the blade channels should be assumed to hold rainwater.

    Only ever consulted to block opening a *closed* pergola. Closing or
    holding wet blades is safe — the water stays in the channels — and once
    they are open the channels have already drained, so the caller must not
    gate anything else on this.

    ``moisture_on`` is tri-state: True/False from a readable wetness pad,
    None when no pad is configured or it reads unavailable. A readable pad
    wins in *both* directions past the drying floor: it is the only signal
    that actually measures surface water, and letting humidity overrule a
    dry pad re-creates the day-long lockup this replaces (observed on the
    reference install: 83-90% RH for ten hours with the last rain a day
    old). Humidity is the pad's stand-in, not its supervisor.

    ``seconds_since_rain`` is measured from the persisted last-seen-on
    stamp of the rain sensor, exactly as in ``rain_hold_active``, so it
    survives a restart and runs from when the shower *ended*. None means
    rain has never been seen, which makes both time terms false: humid air
    with no rain on record never holds the pergola shut.
    """
    if moisture_on:
        return True
    if seconds_since_rain is None:
        return False
    if dry_floor_minutes > 0 and seconds_since_rain < dry_floor_minutes * 60:
        # The pad is small and exposed; the channels pool water and dry
        # slower. This floor covers the gap, and a pad stuck off.
        return True
    if moisture_on is False:
        return False
    # No pad reading at all — fall back to humidity, but only as evidence
    # about water that actually fell.
    return (
        humidity is not None
        and humidity >= humidity_max
        and humid_dry_minutes > 0
        and seconds_since_rain < humid_dry_minutes * 60
    )


def presence_is_away(state: str) -> bool:
    """True only when the entity positively reports nobody home.

    Covers both state vocabularies a presence source can use: ``not_home``
    (person, device_tracker, zone) and ``off`` (binary_sensor,
    input_boolean, switch, group). Anything else — including ``home``,
    ``on``, and the empty string the coordinator returns for
    unknown/unavailable — counts as present, so a broken or missing
    tracker leaves normal operation untouched rather than parking the
    pergola shut.
    """
    return state in ("not_home", "off")


def presence_resume_ready(
    seconds_present: float | None, resume_delay_minutes: float
) -> bool:
    """True once presence has been continuously back long enough to resume.

    ``seconds_present`` is measured from when the source last became
    present, or ``None`` when it currently reports away. The delay stops a
    brief return — or a geofence flap — from re-opening a pergola that has
    been parked closed. A delay of 0 resumes on the first present reading.
    """
    if seconds_present is None:
        return False
    return seconds_present >= resume_delay_minutes * 60


def presence_resume_remaining(
    seconds_present: float | None, resume_delay_minutes: float
) -> float | None:
    """Minutes left before a parked pergola resumes tracking.

    ``None`` only when there is no clock at all — the source reports away, so
    nothing has started. Never negative: this reads ``0.0`` from the exact
    instant ``presence_resume_ready`` flips to True, so the two helpers can't
    disagree at the boundary. UI readout only; ``presence_resume_ready``
    stays the authority on the decision.
    """
    if seconds_present is None:
        return None
    remaining = resume_delay_minutes * 60 - seconds_present
    return round(max(0.0, remaining) / 60, 1)


def smooth_pv(raw: float, previous: float, alpha: float) -> float:
    """Exponential smoothing of PV power reading."""
    return round(alpha * raw + (1 - alpha) * previous, 1)


def quantize(value: float, step: float) -> float:
    """Round value to nearest multiple of step, clamped to 0-100."""
    stepped = round(value / step) * step
    return float(max(0.0, min(100.0, stepped)))


def angle_to_percent(angle: float, max_opening_angle: float) -> float:
    """Convert angle in degrees to percentage of max opening."""
    return (angle / max_opening_angle) * 100
