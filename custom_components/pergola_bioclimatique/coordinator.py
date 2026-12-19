"""DataUpdateCoordinator for Pergola Bioclimatique."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import clear_sky, solar
from .clear_sky_store import SENSOR_LUX, SENSOR_PV, ClearSkyStore
from .const import (
    CONF_BLADE_PITCH_RATIO,
    CONF_CALIBRATION_OFFSET,
    CONF_CLEAR_SKY_RATIO,
    CONF_CLOUDY_TARGET,
    CONF_COVER_ENTITY,
    CONF_DEADBAND,
    CONF_FACE_AZIMUTH,
    CONF_HUMIDITY_ENTITY,
    CONF_HUMIDITY_MAX,
    CONF_HYSTERESIS_DURATION,
    CONF_LIGHT_SENSOR_ENTITY,
    CONF_LUX_AZ_MAX,
    CONF_LUX_AZ_MIN,
    CONF_LUX_SUNNY_RATIO,
    CONF_MAX_OPENING_ANGLE,
    CONF_MIN_ELEVATION,
    CONF_MIN_USEFUL_PERCENT,
    CONF_MOISTURE_ENTITY,
    CONF_DRY_FLOOR_DELAY,
    CONF_HUMID_DRY_DELAY,
    CONF_PRESENCE_ENTITY,
    CONF_PRESENCE_RESUME_DELAY,
    CONF_PRIORITY_LOCK_ENTITY,
    CONF_PV_MAX_WATTS,
    CONF_PV_OBSERVABLE_COS,
    CONF_PV_PANEL_AZIMUTH,
    CONF_PV_PANEL_TILT,
    CONF_PV_POWER_ENTITY,
    CONF_PV_SMOOTH_ALPHA,
    CONF_PV_SUNNY_RATIO,
    CONF_RAIN_CLEAR_DELAY,
    CONF_RAIN_ENTITY,
    CONF_FLIP_PROFILE_THRESHOLD,
    CONF_PHASE_A_INTERCEPT,
    CONF_STEP_SIZE,
    CONF_SUMMER_BLADE_OFFSET,
    CONF_SUN_AZ_MAX,
    CONF_SUN_AZ_MIN,
    CONF_SUN_AZIMUTH_ENTITY,
    CONF_SUN_ELEVATION_ENTITY,
    CONF_UPDATE_INTERVAL,
    DEFAULT_BLADE_PITCH_RATIO,
    DEFAULT_CALIBRATION_OFFSET,
    DEFAULT_CLEAR_SKY_RATIO,
    DEFAULT_CLOUDY_TARGET,
    DEFAULT_DEADBAND,
    DEFAULT_FACE_AZIMUTH,
    DEFAULT_HUMIDITY_MAX,
    DEFAULT_HYSTERESIS_DURATION,
    DEFAULT_LUX_AZ_MAX,
    DEFAULT_LUX_AZ_MIN,
    DEFAULT_LUX_SUNNY_RATIO,
    DEFAULT_MAX_OPENING_ANGLE,
    DEFAULT_MIN_ELEVATION,
    DEFAULT_MIN_USEFUL_PERCENT,
    DEFAULT_DRY_FLOOR_DELAY,
    DEFAULT_HUMID_DRY_DELAY,
    DEFAULT_PV_MAX_WATTS,
    DEFAULT_PV_OBSERVABLE_COS,
    DEFAULT_PV_PANEL_AZIMUTH,
    DEFAULT_PV_PANEL_TILT,
    DEFAULT_PV_SMOOTH_ALPHA,
    DEFAULT_PRESENCE_RESUME_DELAY,
    DEFAULT_PV_SUNNY_RATIO,
    DEFAULT_RAIN_CLEAR_DELAY,
    DEFAULT_FLIP_PROFILE_THRESHOLD,
    DEFAULT_PHASE_A_INTERCEPT,
    DEFAULT_STEP_SIZE,
    DEFAULT_SUMMER_BLADE_OFFSET,
    DEFAULT_SUN_AZ_HALF_WIDTH,
    DEFAULT_UPDATE_INTERVAL,
    CLOSED_THRESHOLD,
    DOMAIN,
    entry_value,
    LOCK_CLOSING_ORIGINS,
    LOCK_ORIGINS,
    MODE_MANUAL,
    MODE_SUMMER,
    MODE_WINTER,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.state"

# A PV reading above this multiple of `pv_max_watts` is a sensor glitch.
PV_CEILING_FACTOR = 1.2


def _parse_utc(value: Any) -> datetime | None:
    """Restore a persisted UTC timestamp, or None if unusable.

    Must be tz-aware to subtract from ``dt_util.utcnow()`` — a naive or
    malformed value is dropped rather than raising on every read.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo is not None else None


class PergolaCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that manages the pergola bioclimatique control loop."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(
                minutes=self._opt(
                    entry, CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
                )
            ),
            config_entry=entry,
        )
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._unsub_listeners: list[Any] = []
        # Learned clear-sky reading per sun position, per cloud sensor. The
        # ceiling keeps a PV glitch from teaching an impossible reference.
        self._clear_sky = ClearSkyStore(
            hass,
            self._entity(CONF_PV_POWER_ENTITY),
            self._entity(CONF_LIGHT_SENSOR_ENTITY),
            PV_CEILING_FACTOR
            * self._cfg(CONF_PV_MAX_WATTS, DEFAULT_PV_MAX_WATTS),
        )
        self._seed_task: asyncio.Task[None] | None = None
        # Last cloud readings and thresholds, surfaced as attributes of the
        # sunny binary sensor. Not persisted: derived from live inputs.
        self._cloud_diagnostics: dict[str, Any] = {}

        # Internal state (replaces all helper entities)
        self._mode: str = MODE_WINTER
        self._pv_smooth: float = 0.0
        self._lux_smooth: float = 0.0
        self._pv_smooth_stale: bool = True
        self._is_sunny: bool = False
        self._sunny_restore_fresh: bool = False
        self._sunny_changed_at: datetime = datetime.min
        self._last_calibration: date | None = None
        self._pergola_ready: bool = False
        self._descent_calibrated: bool = False
        self._calibrating: bool = False
        # Set when rain or a safety lock turned calibration away; the next
        # unblocked cycle retries it. Not persisted — a restart re-arms the
        # elevation listener anyway.
        self._calibration_deferred: bool = False
        # Summer presence parking. `_presence_parked` latches when the
        # algorithm's next close-through-0% happens while nobody is home, and
        # is deliberately NOT cleared at midnight — staying shut across days
        # is the point. `_presence_on_since` is when presence last became
        # non-away, used for the resume delay. Both persisted.
        self._presence_parked: bool = False
        self._presence_on_since: datetime | None = None
        # Which guard, if any, stopped the last cycle before it could command
        # a position. Diagnostics only — a stable slug surfaced as an
        # attribute on the final-target sensor, not the verbose `reason` log
        # string built further down. "" = nothing blocking.
        self._blocked_by: str = ""
        # Last moment the rain sensor was observed on (UTC). Persisted, so a
        # restart mid-shower resumes the remaining clear delay instead of
        # holding for a fresh full window. None = rain never seen.
        self._rain_last_on: datetime | None = None
        self._consecutive_failures: int = 0
        self._first_run: bool = True
        self._mode_just_changed: bool = False
        self._sunny_just_changed: bool = False
        # Winter hold released for the day's first move: set by the morning
        # calibration, cleared once the pergola reaches a target. Without it
        # yesterday's evening position (≈95%) would be held all day.
        self._winter_day_start: bool = False
        # Last position the integration successfully commanded; survives
        # restarts via Store. Used to skip the morning calibration cycle
        # when the cover hasn't drifted overnight.
        self._last_known_position: float | None = None

        # Computed values exposed to sensors
        self._profile_angle: float = 0.0
        self._solar_target: float = 0.0
        self._final_target: float = 0.0

    # --- Properties for entities ---

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def pv_smooth(self) -> float:
        return self._pv_smooth

    @property
    def is_sunny(self) -> bool:
        return self._is_sunny

    @property
    def cloud_diagnostics(self) -> dict[str, Any]:
        """What the last cloud decision was based on, per sensor."""
        return dict(self._cloud_diagnostics)

    @property
    def pergola_ready(self) -> bool:
        return self._pergola_ready

    @property
    def calibrated_today(self) -> bool:
        return self._last_calibration == date.today()

    @property
    def profile_angle(self) -> float:
        return self._profile_angle

    @property
    def solar_target(self) -> float:
        return self._solar_target

    @property
    def final_target(self) -> float:
        return self._final_target

    @property
    def movement_ok(self) -> bool:
        return self._consecutive_failures == 0

    @property
    def presence_away(self) -> bool:
        """True when the presence source positively reports nobody home."""
        entity_id = self._entity(CONF_PRESENCE_ENTITY)
        if not entity_id:
            return False
        return solar.presence_is_away(self._get_state(entity_id))

    @property
    def presence_parked(self) -> bool:
        """True while the pergola is being held shut for an empty house.

        Summer only: winter tracking is unaffected by presence.

        Deliberately does NOT also require ``presence_away``. The latch has
        to outlive the moment someone gets home, or the resume delay would
        be meaningless — arriving would unpark instantly. ``_note_presence``
        is what clears it, once presence has held for the delay.
        """
        return self._mode == MODE_SUMMER and self._presence_parked

    @property
    def presence_resume_remaining(self) -> float | None:
        """Minutes until a parked pergola resumes, or None.

        None whenever there is nothing to wait for: not parked, nobody home
        (the clock is reset), no present reading yet, or the delay already
        elapsed.
        """
        if not self.presence_parked or self._presence_on_since is None:
            return None
        delay = self._cfg(
            CONF_PRESENCE_RESUME_DELAY, DEFAULT_PRESENCE_RESUME_DELAY
        )
        seconds = (dt_util.utcnow() - self._presence_on_since).total_seconds()
        return solar.presence_resume_remaining(seconds, float(delay))

    @property
    def blocked_by(self) -> str:
        """Guard that stopped the last cycle, or "" — diagnostics only."""
        return self._blocked_by

    @property
    def blades_wet(self) -> bool:
        """True while opening would tip water out of the blade channels.

        Consulted only to keep a *closed* pergola closed — see the wet gate
        in `_async_update_data`. Never gates a close, a hold, or a pergola
        that is already open.
        """
        seconds: float | None = None
        if self._rain_last_on is not None:
            seconds = (dt_util.utcnow() - self._rain_last_on).total_seconds()
        return solar.blades_wet(
            self._moisture_on(),
            seconds,
            self._get_optional_float(self._entity(CONF_HUMIDITY_ENTITY)),
            float(self._cfg(CONF_HUMIDITY_MAX, DEFAULT_HUMIDITY_MAX)),
            float(self._cfg(CONF_DRY_FLOOR_DELAY, DEFAULT_DRY_FLOOR_DELAY)),
            float(self._cfg(CONF_HUMID_DRY_DELAY, DEFAULT_HUMID_DRY_DELAY)),
        )

    def _claim_block(self, slug: str) -> None:
        """Record why this cycle isn't commanding a position. First claim wins.

        Cleared at the top of every cycle, so on the early-return guards
        this is a plain assignment. It matters only where two reasons
        overlap: a pergola parked for absence and already sitting inside the
        deadband should report `away`, the reason a human cares about, not
        the mechanical `deadband` that follows from it.
        """
        if not self._blocked_by:
            self._blocked_by = slug

    @property
    def lock_origin(self) -> str:
        """Lock the controller reports, or "" — for diagnostics on entities."""
        return self._lock_origin()

    @property
    def rain_hold(self) -> bool:
        """True while the rain sensor holds all movement.

        The pergola control unit gets the rain signal directly and closes
        itself, so the integration's only job is to stop issuing commands
        (which the unit would refuse anyway) until it's dry again.

        Pure read — the ``_rain_last_on`` timestamp it consumes is stamped
        by ``_note_rain_state`` and ``_on_rain_change``.
        """
        entity_id = self._entity(CONF_RAIN_ENTITY)
        if not entity_id:
            return False
        state = self.hass.states.get(entity_id)
        if state is None:
            return False
        delay = self._cfg(CONF_RAIN_CLEAR_DELAY, DEFAULT_RAIN_CLEAR_DELAY)
        age: float | None = None
        if self._rain_last_on is not None:
            age = (dt_util.utcnow() - self._rain_last_on).total_seconds()
        # unknown/unavailable reads as "not raining" — the control unit is
        # the real protection, so fail open rather than freezing forever.
        return solar.rain_hold_active(
            state.state == STATE_ON, age, float(delay)
        )

    async def _note_presence(self) -> bool:
        """Track how long presence has been back; unlatch when long enough.

        Returns True if the pergola is currently parked closed for absence.
        Called once per control cycle, deliberately ahead of every guard
        that can suppress movement — see the call site in
        `_async_update_data` for why, and why `_first_run` is the one
        exception.

        Persists on its own when it changes something. The cycle's normal
        save at the end of `_async_update_data` is unreachable from most
        guards, so without this an unlatch decided during high humidity
        would be lost on the next restart.
        """
        entity_id = self._entity(CONF_PRESENCE_ENTITY)
        if not entity_id:
            return False

        before = (self._presence_parked, self._presence_on_since)

        # A parked pergola is at 0% by construction: the latch is only ever
        # set right after a verified close. So any position at or above
        # CLOSED_THRESHOLD while parked can only mean a human opened it, and
        # a human command beats the automation — release the latch at once,
        # whoever is home. The resume delay below still governs *automatic*
        # resume after an arrival; it must not be used to drive a hand-opened
        # pergola back shut (v1.23.1 did exactly that, 10 min after the
        # owners got home). Same rule the wet gate applies to manual opens.
        # Safe at boot only because this runs below `_first_run`: an
        # unavailable cover reads 0%, which fails this check and stays parked.
        if self._presence_parked and self._get_cover_tilt() >= CLOSED_THRESHOLD:
            self._presence_parked = False
            # A calibration skipped "because parked" left
            # `_calibration_deferred` set; the retry in the loop picks it up
            # this same cycle now that `parked` is False.
            _LOGGER.info(
                "Pergola: opened by hand while parked — resuming tracking"
            )

        if solar.presence_is_away(self._get_state(entity_id)):
            self._presence_on_since = None
        else:
            # Present — including an unknown/unavailable source, which counts
            # as present everywhere else too (the fail-safe that stops a
            # broken tracker from parking the pergola). Holding the clock on
            # a missing reading instead would be the worse failure: a deleted
            # presence entity would keep the pergola shut for good. The boot
            # window, where the entity genuinely hasn't loaded yet, is
            # handled by running below the `_first_run` guard.
            #
            # Start the clock on the first cycle that sees them back.
            if self._presence_on_since is None:
                self._presence_on_since = dt_util.utcnow()

            if self._presence_parked:
                delay = self._cfg(
                    CONF_PRESENCE_RESUME_DELAY, DEFAULT_PRESENCE_RESUME_DELAY
                )
                seconds = (
                    dt_util.utcnow() - self._presence_on_since
                ).total_seconds()
                if solar.presence_resume_ready(seconds, float(delay)):
                    self._presence_parked = False
                    _LOGGER.info(
                        "Pergola: presence back for %d min — resuming tracking",
                        int(seconds / 60),
                    )
                else:
                    _LOGGER.debug(
                        "Presence back %ds of %d min required before resuming",
                        int(seconds), int(delay),
                    )

        if (self._presence_parked, self._presence_on_since) != before:
            await self._save_state()
        return self.presence_parked

    def _lock_origin(self) -> str:
        """Origin the pergola controller currently reports, or "".

        Values outside ``LOCK_ORIGINS`` (notably `unknown`, which is what a
        Somfy io box reports when idle) come back as "".
        """
        origin = self._get_state(self._entity(CONF_PRIORITY_LOCK_ENTITY))
        return origin if origin in LOCK_ORIGINS else ""

    def _note_rain_state(self) -> bool:
        """Stamp ``_rain_last_on`` while the sensor reads on, return the hold.

        Called from the control loop so a continuously-wet sensor keeps the
        timestamp current; without this the delay would be measured from
        the *start* of a long shower and release the moment it ended.
        """
        entity_id = self._entity(CONF_RAIN_ENTITY)
        if entity_id:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state == STATE_ON:
                self._rain_last_on = dt_util.utcnow()
        return self.rain_hold

    # --- Config helpers ---

    _opt = staticmethod(entry_value)

    def _cfg(self, key: str, default: Any = None) -> Any:
        return self._opt(self.config_entry, key, default)

    def _entity(self, key: str) -> str | None:
        val = self._cfg(key)
        return val if val else None

    # --- State reading helpers ---

    def _get_float(self, entity_id: str | None, default: float = 0.0) -> float:
        if not entity_id:
            return default
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return default
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return default

    def _get_state(self, entity_id: str | None, default: str = "") -> str:
        if not entity_id:
            return default
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return default
        return state.state

    def _get_optional_float(self, entity_id: str | None) -> float | None:
        """Like `_get_float`, but None instead of 0.0 when unreadable.

        `_get_float` collapses unknown/unavailable to 0.0, which is the
        right fail-open for a threshold like humidity-blocks-movement. For
        the wet predicate it would be a lie in the dangerous direction: a
        dead humidity sensor would read bone dry.
        """
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    def _moisture_on(self) -> bool | None:
        """Tri-state read of the wetness pad: on / off / no reading.

        None (unconfigured, unknown, unavailable) is not the same as off —
        `solar.blades_wet` treats a readable dry pad as authoritative but
        falls back to humidity when there is no reading at all.
        """
        entity_id = self._entity(CONF_MOISTURE_ENTITY)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        return state.state == STATE_ON

    def _get_cover_tilt(self) -> float:
        cover_id = self._entity(CONF_COVER_ENTITY)
        if not cover_id:
            return 0.0
        state = self.hass.states.get(cover_id)
        if state is None:
            return 0.0
        tilt = state.attributes.get("current_tilt_position")
        if tilt is None:
            return 0.0
        try:
            return float(tilt)
        except (ValueError, TypeError):
            return 0.0

    # --- Lifecycle ---

    async def async_setup(self) -> None:
        """Load persisted state and register listeners."""
        await self._load_state()
        await self._clear_sky.async_load()
        # In the background: a year of statistics must not delay startup.
        self._seed_task = self.config_entry.async_create_background_task(
            self.hass, self._clear_sky.async_seed(), "pergola clear-sky seed"
        )
        self._register_listeners()

    async def async_teardown(self) -> None:
        """Unregister listeners."""
        if self._seed_task and not self._seed_task.done():
            self._seed_task.cancel()
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()

    def _register_listeners(self) -> None:
        # Watchdog: listen for safety lock changes
        lock_entity = self._entity(CONF_PRIORITY_LOCK_ENTITY)
        if lock_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, lock_entity, self._on_lock_change
                )
            )

        # Rain hold: react immediately instead of waiting for the next tick
        moisture_entity = self._entity(CONF_MOISTURE_ENTITY)
        if moisture_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, moisture_entity, self._on_moisture_change
                )
            )

        rain_entity = self._entity(CONF_RAIN_ENTITY)
        if rain_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, rain_entity, self._on_rain_change
                )
            )

        # Presence: react to arrivals/departures without waiting for a tick
        presence_entity = self._entity(CONF_PRESENCE_ENTITY)
        if presence_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, presence_entity, self._on_presence_change
                )
            )

        # Calibration: listen for sun elevation crossing threshold
        elev_entity = self._entity(CONF_SUN_ELEVATION_ENTITY)
        if elev_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, elev_entity, self._on_elevation_change
                )
            )

        # Midnight reset
        self._unsub_listeners.append(
            async_track_time_change(
                self.hass, self._midnight_reset, hour=0, minute=0, second=0
            )
        )

    # --- Persistence ---

    async def _load_state(self) -> None:
        data = await self._store.async_load()
        if data:
            self._pv_smooth = data.get("pv_smooth", 0.0)
            self._lux_smooth = data.get("lux_smooth", 0.0)
            # Persisted pv/lux are stale across long gaps (overnight); the
            # first morning cycle reseeds them from the live sensor.
            self._pv_smooth_stale = True
            self._is_sunny = data.get("is_sunny", False)
            # A same-day save from the last hour (entry reload, quick HA
            # restart) means the restored is_sunny is still valid — don't
            # let the stale-reseed cycle wipe it. Crucial when the reload
            # lands in a sensor blind-spot: with neither PV nor lux
            # observable, a wiped is_sunny would stay False (held) for
            # the rest of the day.
            self._sunny_restore_fresh = solar.is_recent_save(
                data.get("saved_at"), datetime.now(), 3600
            )
            self._mode = data.get("mode", MODE_WINTER)
            last_cal = data.get("last_calibration")
            if last_cal:
                try:
                    self._last_calibration = date.fromisoformat(last_cal)
                except ValueError:
                    self._last_calibration = None
            self._pergola_ready = data.get("pergola_ready", False)
            self._descent_calibrated = data.get("descent_calibrated", False)
            self._winter_day_start = data.get("winter_day_start", False)
            self._consecutive_failures = data.get("consecutive_failures", 0)
            self._last_known_position = data.get("last_known_position")
            self._rain_last_on = _parse_utc(data.get("rain_last_on"))
            # Parking survives restarts and days — that's the whole point.
            self._presence_parked = data.get("presence_parked", False)
            self._presence_on_since = _parse_utc(data.get("presence_on_since"))
            # Do NOT restore sunny_changed_at — after restart, the first
            # cloud detection reading should decide immediately without
            # waiting for the hysteresis timer to expire.

    async def _save_state(self) -> None:
        await self._store.async_save({
            "saved_at": datetime.now().isoformat(),
            "pv_smooth": self._pv_smooth,
            "lux_smooth": self._lux_smooth,
            "is_sunny": self._is_sunny,
            "mode": self._mode,
            "last_calibration": (
                self._last_calibration.isoformat() if self._last_calibration else None
            ),
            "pergola_ready": self._pergola_ready,
            "descent_calibrated": self._descent_calibrated,
            "winter_day_start": self._winter_day_start,
            "consecutive_failures": self._consecutive_failures,
            "last_known_position": self._last_known_position,
            "rain_last_on": (
                self._rain_last_on.isoformat() if self._rain_last_on else None
            ),
            "presence_parked": self._presence_parked,
            "presence_on_since": (
                self._presence_on_since.isoformat()
                if self._presence_on_since else None
            ),
        })
        await self._clear_sky.async_save_if_dirty()

    # --- Mode control (called from SelectEntity) ---

    async def async_set_mode(self, mode: str) -> None:
        self._mode_just_changed = True
        self._mode = mode
        await self._save_state()
        await self.async_request_refresh()

    # --- Movement with verification ---

    def _open_tilt_is_full(self, cover_id: str) -> bool:
        """Whether `open_cover_tilt` drives the slats to 100%.

        Since HA 2026.12 the Overkiz bioclimatic pergola opens its tilt to
        `open_tilt_position` (60, slats vertical) instead of sending the native
        open. A cover without the attribute (HA < 2026.12) opens to 100%.
        """
        state = self.hass.states.get(cover_id)
        if state is None:
            return True
        return state.attributes.get("open_tilt_position", 100) == 100

    async def _async_move_and_verify(
        self, cover_id: str, target: int, tolerance: int = 5, wait: int = 30,
    ) -> bool:
        """Send move command, wait, verify position reached.

        Uses open/close commands for 100%/0% to preserve motor calibration,
        unless the cover's "open tilt" is no longer 100% (Overkiz, HA 2026.12).
        """
        if target == 0:
            _LOGGER.debug("Command: close cover tilt (0%%)")
            await self.hass.services.async_call(
                "cover", "close_cover_tilt",
                target={"entity_id": cover_id},
            )
        elif target == 100 and self._open_tilt_is_full(cover_id):
            _LOGGER.debug("Command: open cover tilt (100%%)")
            await self.hass.services.async_call(
                "cover", "open_cover_tilt",
                target={"entity_id": cover_id},
            )
        else:
            _LOGGER.debug("Command: set tilt to %d%%", target)
            await self.hass.services.async_call(
                "cover", "set_cover_tilt_position",
                service_data={"tilt_position": target},
                target={"entity_id": cover_id},
            )
        await asyncio.sleep(wait)
        actual = self._get_cover_tilt()
        ok = abs(actual - target) <= tolerance
        if ok:
            self._consecutive_failures = 0
            self._last_known_position = float(target)
            _LOGGER.debug(
                "Verify OK: target=%d%%, actual=%.0f%%", target, actual
            )
        elif (origin := self._lock_origin()):
            # The controller refused the command because it's locked — that's
            # not a mechanical fault, so leave the failure counter and
            # last_known_position alone. Don't reset the counter either: the
            # move genuinely didn't happen.
            _LOGGER.info(
                "Move refused: target=%d%%, actual=%.0f%% — pergola reports "
                "%s lock", target, actual, origin,
            )
        else:
            self._consecutive_failures += 1
            _LOGGER.warning(
                "Verify FAILED: target=%d%%, actual=%.0f%% (failure #%d)",
                target, actual, self._consecutive_failures,
            )
        self.async_set_updated_data(self._build_data())
        return ok

    async def _async_close_and_verify(
        self, cover_id: str, wait: int = 45,
    ) -> bool:
        """Send close command, wait, verify position < 5%."""
        _LOGGER.debug("Command: close cover tilt")
        await self.hass.services.async_call(
            "cover", "close_cover_tilt",
            target={"entity_id": cover_id},
        )
        await asyncio.sleep(wait)
        pos = self._get_cover_tilt()
        ok = pos < 5
        if ok:
            self._consecutive_failures = 0
            self._last_known_position = 0.0
            _LOGGER.debug("Close verify OK: position=%.0f%%", pos)
        elif (origin := self._lock_origin()):
            _LOGGER.info(
                "Close refused: position=%.0f%% — pergola reports %s lock",
                pos, origin,
            )
        else:
            self._consecutive_failures += 1
            _LOGGER.warning(
                "Close verify FAILED: position=%.0f%% (failure #%d)",
                pos, self._consecutive_failures,
            )
        self.async_set_updated_data(self._build_data())
        return ok

    # --- Button actions ---

    async def async_force_recalibrate(self) -> None:
        """Force a recalibration, then move to current target."""
        cover_id = self._entity(CONF_COVER_ENTITY)
        if not cover_id:
            return

        _LOGGER.info("Pergola: forced recalibration requested")
        success = await self._async_close_and_verify(cover_id)
        if success:
            self._descent_calibrated = True
            self._last_calibration = date.today()
            self._pergola_ready = True
            _LOGGER.info("Pergola: forced recalibration successful")
            await self._save_state()
            # Recalculate and move to target
            await self.async_request_refresh()
        else:
            _LOGGER.warning("Pergola: forced recalibration failed")

    async def async_force_refresh(self) -> None:
        """Force a target recalculation without calibration."""
        _LOGGER.info("Pergola: forced target recalculation requested")
        await self.async_request_refresh()

    # --- Descent recalibration ---

    async def _async_recalibrate_descent(self, cover_id: str) -> bool:
        """Recalibrate before a descent. Returns True if successful."""
        ok = await self._async_close_and_verify(cover_id)
        if ok:
            self._descent_calibrated = True
        return ok

    # --- Main control loop (called every N minutes by DataUpdateCoordinator) ---

    async def _async_update_data(self) -> dict[str, Any]:
        """Main control loop — replaces the v3 bioclimat automation."""
        self._blocked_by = ""

        if self._first_run:
            self._first_run = False
            _LOGGER.debug("First refresh: read-only, skipping movements")
            self._claim_block("startup")
            return self._build_data()

        # Presence bookkeeping runs BEFORE every guard below, deliberately.
        # It commands nothing — it only advances the resume clock and clears
        # the absence latch — so weather, darkness and Manual mode have no
        # business gating it. Sitting below the humidity guard is exactly
        # what once left the pergola parked "for an empty house" for a day
        # and a half after everyone got home: humidity never dropped under
        # 80%, so the cycle never reached this line and the resume clock
        # never even started. Do not move a guard above it.
        #
        # It stays *below* `_first_run` on purpose, though: at boot the
        # presence entity often hasn't loaded, and an unreadable source
        # counts as present — which would stamp a false arrival and now
        # persist it. One cycle later the entity is there.
        parked = await self._note_presence()

        if self._mode == MODE_MANUAL:
            _LOGGER.debug("Skip: mode is Manual")
            self._claim_block("manual")
            return self._build_data()

        azim = self._get_float(self._entity(CONF_SUN_AZIMUTH_ENTITY))
        elev = self._get_float(self._entity(CONF_SUN_ELEVATION_ENTITY))
        current_pos = self._get_cover_tilt()

        _LOGGER.debug(
            "Cycle start: mode=%s, azim=%.1f°, elev=%.1f°, current_pos=%.0f%%, "
            "ready=%s, descent_cal=%s, sunny=%s",
            self._mode, azim, elev, current_pos,
            self._pergola_ready, self._descent_calibrated, self._is_sunny,
        )

        min_elev = self._cfg(CONF_MIN_ELEVATION, DEFAULT_MIN_ELEVATION)
        if elev <= min_elev:
            _LOGGER.debug("Skip: elevation %.1f° ≤ min %.1f°", elev, min_elev)
            self._claim_block("low_sun")
            return self._build_data()

        # No standalone humidity guard: humidity blocking ALL movement is
        # what once froze the pergola for a day on muggy-but-dry air, and
        # closing wet blades was never the hazard anyway. `humidity_max` now
        # feeds `blades_wet` instead, which only ever keeps a *closed*
        # pergola closed — see the wet gate further down.

        # Rain hold — issue nothing at all. The control unit already closed
        # the pergola on its own rain signal and would refuse our commands.
        if self._note_rain_state():
            _LOGGER.debug("Skip: rain hold active")
            self._claim_block("rain")
            # Persist the refreshed timestamp: this path returns before the
            # cycle's normal save, so a long shower would otherwise leave
            # `rain_last_on` stuck at the moment it started raining.
            await self._save_state()
            return self._build_data()

        # Safety lock. Only temperature/security act here: they're hardware
        # protection events the rain sensor can't see. A `rain` origin is
        # ignored on purpose — CONF_RAIN_ENTITY above is the authority, and
        # this sensor lags it badly (seen reporting `rain` after a shower had
        # already ended, and holding it ~16 min past the rain sensor drying).
        lock_origin = self._lock_origin()
        if lock_origin in LOCK_CLOSING_ORIGINS:
            # Claimed before the close, not after: close-and-verify pushes
            # `_build_data()` through `async_set_updated_data` while it waits,
            # so a later claim would publish an empty reason for the whole
            # 45 s verify window.
            self._claim_block("safety_lock")
            cover_id = self._entity(CONF_COVER_ENTITY)
            # Idempotent: the loop runs every few minutes, so only command a
            # close if we aren't already closed.
            if cover_id and current_pos >= 5:
                _LOGGER.warning(
                    "Safety lock (%s): closing pergola", lock_origin
                )
                await self._async_close_and_verify(cover_id)
            else:
                _LOGGER.debug(
                    "Safety lock (%s): already closed, holding", lock_origin
                )
            return self._build_data()
        if lock_origin:
            _LOGGER.debug(
                "Ignoring %s lock — rain sensor is the authority", lock_origin
            )

        # `parked` was resolved at the top of the cycle. An empty house
        # doesn't stop the pergola immediately — it keeps tracking until the
        # algorithm's next close-through-0%, then parks there (see the latch
        # further down).
        #
        # Nothing blocks us any more — pick up a calibration that rain, a
        # safety lock or an empty house deferred. Without this the elevation
        # listener would never fire again today and the pergola would stay
        # not-ready until tomorrow.
        if (
            self._calibration_deferred
            and not self._pergola_ready
            and not self._calibrating
            and not parked
        ):
            self._calibration_deferred = False
            _LOGGER.info("Pergola: retrying deferred morning calibration")
            self.hass.async_create_task(self._async_calibrate())
            self._claim_block("calibrating")
            return self._build_data()

        # Solar geometry
        face_azimuth = self._cfg(CONF_FACE_AZIMUTH, DEFAULT_FACE_AZIMUTH)
        max_angle = self._cfg(CONF_MAX_OPENING_ANGLE, DEFAULT_MAX_OPENING_ANGLE)
        offset = self._cfg(CONF_CALIBRATION_OFFSET, DEFAULT_CALIBRATION_OFFSET)
        step = self._cfg(CONF_STEP_SIZE, DEFAULT_STEP_SIZE)
        cloudy_target = self._cfg(CONF_CLOUDY_TARGET, DEFAULT_CLOUDY_TARGET)
        min_useful = self._cfg(
            CONF_MIN_USEFUL_PERCENT, DEFAULT_MIN_USEFUL_PERCENT
        )

        self._profile_angle = solar.compute_profile_angle(elev, azim, face_azimuth)

        # Cloud detection first — needed to decide whether to reset winter hold
        self._update_cloud_detection(azim, elev)

        # Compute target based on mode
        # Reset hold after mode switch or cloudy→sunny transition so the
        # winter hold doesn't lock in the cloudy_target position.
        reset_hold = self._mode_just_changed or (
            self._sunny_just_changed and self._is_sunny
        )
        hold_pos = (
            0.0 if reset_hold or self._winter_day_start else current_pos
        )
        if self._mode == MODE_WINTER:
            solar_percent = solar.compute_winter_target(
                self._profile_angle, offset, hold_pos, max_angle, step
            )
        else:
            pitch_ratio = self._cfg(
                CONF_BLADE_PITCH_RATIO, DEFAULT_BLADE_PITCH_RATIO
            )
            flip_threshold = self._cfg(
                CONF_FLIP_PROFILE_THRESHOLD, DEFAULT_FLIP_PROFILE_THRESHOLD
            )
            sun_az_min = self._cfg(
                CONF_SUN_AZ_MIN, face_azimuth - DEFAULT_SUN_AZ_HALF_WIDTH
            )
            sun_az_max = self._cfg(
                CONF_SUN_AZ_MAX, face_azimuth + DEFAULT_SUN_AZ_HALF_WIDTH
            )
            if not solar.azimuth_in_window(azim, sun_az_min, sun_az_max):
                # Sun outside the pergola's exposure window — the building
                # itself is shadowing the protected zone, no direct rays
                # to block. Fall back to diffuse-light position.
                solar_percent = cloudy_target
                summer_branch = "outside-window"
            else:
                summer_offset = self._cfg(
                    CONF_SUMMER_BLADE_OFFSET, DEFAULT_SUMMER_BLADE_OFFSET
                )
                phase_a_intercept = self._cfg(
                    CONF_PHASE_A_INTERCEPT, DEFAULT_PHASE_A_INTERCEPT
                )
                solar_percent = solar.compute_summer_target(
                    self._profile_angle, offset, max_angle, step,
                    pitch_ratio, flip_threshold,
                    summer_offset, phase_a_intercept,
                    cloudy_target,
                )
                summer_branch = (
                    "phase B (cutoff)"
                    if self._profile_angle >= flip_threshold
                    else "phase A (linear)"
                )

        self._solar_target = solar_percent

        if self._mode == MODE_WINTER:
            _LOGGER.debug(
                "Solar: profile_angle=%.1f°, solar_target=%.0f%%, "
                "sunny=%s, cloudy_target=%d%%, min_useful=%d%%",
                self._profile_angle, solar_percent,
                self._is_sunny, int(cloudy_target), int(min_useful),
            )
        else:
            _LOGGER.debug(
                "Solar: profile=%.1f° az=%.1f° window=[%d°,%d°] "
                "branch=%s flip_threshold=%d° → solar_target=%.0f%% "
                "(sunny=%s, cloudy=%d%%, min_useful=%d%%)",
                self._profile_angle, azim,
                int(sun_az_min), int(sun_az_max),
                summer_branch, int(flip_threshold),
                solar_percent, self._is_sunny,
                int(cloudy_target), int(min_useful),
            )

        # Final target decision.
        # Priority: trust the geometry when the sun is actually shining,
        # even if solar_percent is small (blades flat is a legitimate output
        # for an overhead sun). The min_useful standby is only meant for
        # twilight situations where the geometry alone would point too low.
        if self._is_sunny:
            final = solar_percent
            reason = "sunny → follow solar (%.0f%%)" % solar_percent
        elif solar_percent < min_useful:
            final = cloudy_target
            reason = (
                "standby (no sun & solar %.0f%% < min %.0f%%) → cloudy %d%%"
                % (solar_percent, min_useful, int(cloudy_target))
            )
        elif self._mode == MODE_WINTER:
            final = max(cloudy_target, hold_pos)
            reason = "winter cloudy → hold max(cloudy %d%%, pos %d%%)" % (
                int(cloudy_target), int(hold_pos)
            )
        else:
            final = cloudy_target
            reason = "summer cloudy → standby %d%%" % int(cloudy_target)

        if parked:
            final = 0.0
            reason = "nobody home → parked closed"
            self._claim_block("parked_away")

        final = solar.quantize(final, step)
        self._final_target = final
        self._mode_just_changed = False
        self._sunny_just_changed = False

        _LOGGER.debug(
            "Decision: %s → final_target=%.0f%%", reason, final
        )

        # Persist pv_smooth every cycle so restarts don't load a stale value
        await self._save_state()

        # Movement gating
        deadband = self._cfg(CONF_DEADBAND, DEFAULT_DEADBAND)

        # Wet gate: never open a *closed* pergola while the channels still
        # hold water — the blades tip it onto whoever is underneath.
        # Deliberately scoped to the closed state: 0% is what rain leaves
        # behind, so any position above it means something already opened
        # the pergola and already drained the channels. That scoping is also
        # what lets a manual remote command resume tracking instead of the
        # integration fighting it back shut.
        #
        # Placed above the descent block on purpose: a blocked open must not
        # clear `_descent_calibrated`, or the next real descent would skip
        # its recalibration through 0%. Nothing is commanded, so
        # `_last_known_position` stays valid for tomorrow's drift check.
        if (
            current_pos < CLOSED_THRESHOLD
            and final > current_pos
            and self.blades_wet
        ):
            _LOGGER.info(
                "Wet blades: staying closed instead of opening to %d%%",
                int(final),
            )
            self._claim_block("wet_blades")
            return self._build_data()

        delta = abs(final - current_pos)
        if delta <= deadband:
            # Deliberately claims nothing: already being where we want to be
            # is the normal resting state, and reporting it would drown the
            # signal in an attribute that reads "blocked" nearly always.
            _LOGGER.debug(
                "No move: delta %.0f%% ≤ deadband %d%%", delta, deadband
            )
            self._winter_day_start = False
            return self._build_data()

        if not self._pergola_ready:
            _LOGGER.debug("No move: pergola not ready (awaiting calibration)")
            self._claim_block("not_ready")
            return self._build_data()

        # Descent calibration logic
        cover_id = self._entity(CONF_COVER_ENTITY)
        if not cover_id:
            _LOGGER.debug("No move: no cover entity configured")
            self._claim_block("no_cover")
            return self._build_data()

        if final > current_pos + step:
            self._descent_calibrated = False
            _LOGGER.debug("Opening: reset descent calibration flag")

        if final < current_pos - step and not self._descent_calibrated:
            _LOGGER.info(
                "Descent %d%% → %d%% requires recalibration",
                int(current_pos), int(final),
            )
            # Same reason as the safety-lock claim above: the recalibration
            # publishes mid-cycle. Cleared again below if it succeeds.
            self._claim_block("recalibration_failed")
            success = await self._async_recalibrate_descent(cover_id)
            if not success:
                _LOGGER.warning(
                    "Descent recalibration failed — movement blocked"
                )
                return self._build_data()
            _LOGGER.info("Descent recalibration OK")
            if self._blocked_by == "recalibration_failed":
                self._blocked_by = ""

            # We are at 0% right now, which is exactly the state the wet
            # gate above protects — it just couldn't see it, because it read
            # the pre-descent position. Re-check here rather than reopening
            # a pergola that has water in the channels. Same shape as the
            # absence latch a few lines down.
            if self.blades_wet:
                _LOGGER.info(
                    "Wet blades at the descent through 0%% — staying closed "
                    "instead of moving to %d%%", int(final),
                )
                self._final_target = 0.0
                self._claim_block("wet_blades")
                await self._save_state()
                return self._build_data()

            # This close IS the parking moment when nobody's home. In summer
            # the big descent is the midday phase A→B flip; we've just passed
            # through 0%, so stop here instead of opening back up to the
            # computed target. Latched until presence returns for the resume
            # delay — including across days.
            if self._mode == MODE_SUMMER and self.presence_away:
                self._presence_parked = True
                self._final_target = 0.0
                _LOGGER.info(
                    "Pergola: nobody home at the descent through 0%% — "
                    "parking closed instead of moving to %d%%", int(final),
                )
                self._claim_block("parked_away")
                await self._save_state()
                return self._build_data()

        # Move pergola
        _LOGGER.info(
            "Moving: %d%% → %d%% (%s)", int(current_pos), int(final), reason
        )
        if await self._async_move_and_verify(cover_id, int(final)):
            self._winter_day_start = False
        return self._build_data()

    def _update_cloud_detection(self, azim: float, elev: float) -> None:
        """Update smoothed sensors and sunny state with observability gates.

        Each sensor (PV, lux) is only counted when the sun is geometrically
        able to reach it. When neither sensor is observable, the prior
        is_sunny is preserved so a brief blind-spot doesn't flip state.
        """
        pv_entity = self._entity(CONF_PV_POWER_ENTITY)
        light_entity = self._entity(CONF_LIGHT_SENSOR_ENTITY)

        if not pv_entity and not light_entity:
            self._is_sunny = True
            return

        hysteresis = self._cfg(
            CONF_HYSTERESIS_DURATION, DEFAULT_HYSTERESIS_DURATION
        )
        readings: list[solar.CloudReading] = []
        if pv_entity:
            readings.append(self._read_pv(pv_entity, azim, elev))
        if light_entity:
            readings.append(self._read_lux(light_entity, azim, elev))

        # Stale flag is cleared after the first reseeding cycle. Also wipe
        # the carried-over is_sunny so the first decision on a new day is
        # not inherited from yesterday evening — unless the save is fresh
        # (same-day, recent: entry reload / quick restart), in which case
        # the restored is_sunny is still the correct current state.
        if self._pv_smooth_stale and not self._sunny_restore_fresh:
            self._is_sunny = False
            self._sunny_changed_at = datetime.min
        self._pv_smooth_stale = False

        sunny_now = solar.decide_sunny(readings, self._is_sunny)
        _LOGGER.debug(
            "Cloud decision: %s", "sunny" if sunny_now else "cloudy"
        )

        # Hysteresis: only change state if enough time has passed
        elapsed = (datetime.now() - self._sunny_changed_at).total_seconds()
        if elapsed > hysteresis:
            if sunny_now != self._is_sunny:
                _LOGGER.info(
                    "Sun state changed: %s → %s (after %.0fs hysteresis)",
                    "sunny" if self._is_sunny else "cloudy",
                    "sunny" if sunny_now else "cloudy",
                    elapsed,
                )
                self._is_sunny = sunny_now
                self._sunny_just_changed = True
                self._sunny_changed_at = datetime.now()
        elif sunny_now != self._is_sunny:
            _LOGGER.debug(
                "Cloud: would switch to %s but hysteresis locked (%.0fs / %ds)",
                "sunny" if sunny_now else "cloudy",
                elapsed, hysteresis,
            )

    def _smoothed(self, raw: float, previous: float) -> float:
        """Exponentially smooth a cloud-sensor reading.

        The persisted value carries over from yesterday: the first cycle
        after a restart reseeds from the live sensor instead.
        """
        if self._pv_smooth_stale:
            return raw
        alpha = self._cfg(CONF_PV_SMOOTH_ALPHA, DEFAULT_PV_SMOOTH_ALPHA)
        return solar.smooth_pv(raw, previous, alpha)

    def _read_pv(
        self, entity_id: str, azim: float, elev: float
    ) -> solar.CloudReading:
        """Smooth the PV power and judge it for this sun position."""
        self._pv_smooth = self._smoothed(
            self._get_float(entity_id), self._pv_smooth
        )
        panel_azimuth = self._cfg(
            CONF_PV_PANEL_AZIMUTH, DEFAULT_PV_PANEL_AZIMUTH
        )
        panel_tilt = self._cfg(CONF_PV_PANEL_TILT, DEFAULT_PV_PANEL_TILT)
        fixed_threshold = solar.compute_pv_threshold(
            elev, azim, panel_azimuth, panel_tilt,
            self._cfg(CONF_PV_MAX_WATTS, DEFAULT_PV_MAX_WATTS),
            self._cfg(CONF_PV_SUNNY_RATIO, DEFAULT_PV_SUNNY_RATIO),
        )
        cos_aoi = solar.panel_cos_aoi(elev, azim, panel_azimuth, panel_tilt)
        observable = cos_aoi > self._cfg(
            CONF_PV_OBSERVABLE_COS, DEFAULT_PV_OBSERVABLE_COS
        )
        return self._cloud_reading(
            SENSOR_PV, self._pv_smooth, fixed_threshold, observable,
            azim, elev,
        )

    def _read_lux(
        self, entity_id: str, azim: float, elev: float
    ) -> solar.CloudReading:
        """Smooth the illuminance and judge it for this sun position."""
        self._lux_smooth = self._smoothed(
            self._get_float(entity_id), self._lux_smooth
        )
        fixed_threshold = self._cfg(
            CONF_LUX_SUNNY_RATIO, DEFAULT_LUX_SUNNY_RATIO
        ) * math.sin(math.radians(max(0.0, elev)))
        observable = solar.azimuth_in_window(
            azim,
            self._cfg(CONF_LUX_AZ_MIN, DEFAULT_LUX_AZ_MIN),
            self._cfg(CONF_LUX_AZ_MAX, DEFAULT_LUX_AZ_MAX),
        )
        return self._cloud_reading(
            SENSOR_LUX, self._lux_smooth, fixed_threshold, observable,
            azim, elev,
        )

    def _cloud_reading(
        self, sensor: str, value: float, fixed_threshold: float,
        observable: bool, azim: float, elev: float,
    ) -> solar.CloudReading:
        """Judge a smoothed reading against its clear-sky reference.

        The reference is read *before* this reading is taught to it, so a
        reading never sets the bar it is judged by.
        """
        expected = self._clear_sky.expected(sensor, azim, elev)
        self._clear_sky.observe(sensor, azim, elev, value)
        sunny_above, cloudy_below = clear_sky.sunny_thresholds(
            fixed_threshold, expected,
            self._cfg(CONF_CLEAR_SKY_RATIO, DEFAULT_CLEAR_SKY_RATIO),
        )
        _LOGGER.debug(
            "Cloud %s: smooth=%.0f, fixed thr=%.0f, clear sky=%s, "
            "sunny>%.0f, cloudy<=%.0f, observable=%s",
            sensor, value, fixed_threshold, expected,
            sunny_above, cloudy_below, observable,
        )
        self._cloud_diagnostics.update({
            f"{sensor}_smooth": round(value),
            f"{sensor}_clear_sky": None if expected is None else round(expected),
            f"{sensor}_clearness": clear_sky.clearness(value, expected),
            f"{sensor}_sunny_above": round(sunny_above),
            f"{sensor}_observable": observable,
        })
        return solar.CloudReading(value, sunny_above, cloudy_below, observable)

    # --- Morning calibration ---

    @callback
    def _on_elevation_change(self, event: Event) -> None:
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        try:
            elev = float(new_state.state)
        except (ValueError, TypeError):
            return

        threshold = self._cfg(CONF_MIN_ELEVATION, DEFAULT_MIN_ELEVATION)
        if elev > threshold and not self._pergola_ready and not self._calibrating:
            self.hass.async_create_task(self._async_calibrate())

    @callback
    def _on_moisture_change(self, event: Event) -> None:
        """Push the wet sensor and re-evaluate as soon as the pad dries.

        No stamping: the pad fires on dew as well as rain, and dew must not
        start a drying floor (that clock belongs to the rain sensor). The
        refresh is what matters — the pad going dry is the moment a pergola
        held closed for wet blades may open, and waiting up to a full
        update_interval for that would cost shade for no reason.
        """
        if event.data.get("new_state") is None:
            return
        self.async_update_listeners()
        # Entity being added at startup, not a transition — see _on_rain_change.
        if event.data.get("old_state") is None:
            return
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _on_rain_change(self, event: Event) -> None:
        """Push the rain_hold sensor and resume promptly once it's dry.

        The hold itself can also expire on a timer (``rain_clear_delay``
        minutes after the sensor goes off) with no state change to observe
        — the regular tick picks that up.
        """
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        old_state = event.data.get("old_state")
        # Stamp on the way in AND on the way out: the moment it goes off,
        # "now" is the last instant it was wet, so the clear delay must run
        # from here — not from whenever the shower started.
        if new_state.state == STATE_ON or (
            old_state is not None and old_state.state == STATE_ON
        ):
            self._rain_last_on = dt_util.utcnow()
            self.hass.async_create_task(self._save_state())
        # async_update_listeners, not async_set_updated_data: the latter
        # reschedules the periodic refresh, so a flickering rain contact
        # would keep pushing the control tick further out. The rain_hold
        # sensor reads the property directly and only needs a state write.
        self.async_update_listeners()
        # old_state None means the entity is only now being added (startup),
        # not a real transition — don't run the control loop then. Doing so
        # commanded a movement ~1s after boot, before the cover integration
        # was ready to accept it and before the lock sensor had reported.
        if old_state is None:
            return
        if not self.rain_hold:
            self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _on_presence_change(self, event: Event) -> None:
        """Push the parked sensor; kick a refresh on a real transition.

        Arrival doesn't resume immediately — ``presence_resume_delay`` has to
        elapse first — but refreshing here starts the clock on the very next
        cycle rather than up to one ``update_interval`` later.
        """
        if event.data.get("new_state") is None:
            return
        self.async_update_listeners()
        # Entity being added at startup, not a transition — see _on_rain_change.
        if event.data.get("old_state") is None:
            return
        self.hass.async_create_task(self.async_request_refresh())

    async def _async_calibrate(self) -> None:
        """Morning calibration: unlock the day without moving anything.

        Up to v1.23.1 this closed the pergola whenever the dawn position
        differed from `_last_known_position`. In practice that difference
        was always a hand move (remote, Somfy "my") or the controller's own
        rain close the evening before, and the day's first target was
        above the position anyway — so the close bought nothing. The zero
        the mechanism actually needs is guaranteed elsewhere:
        `_midnight_reset` clears `_descent_calibrated`, so the first
        descent of the day recalibrates through 0% before moving. Openings
        never needed one (the phase A ramp opens all morning without one).

        So: mark today as calibrated, unlock, and let the loop track. The
        position mismatch is still logged for the record.

        Winter is the exception that does close: its hold (`max(target,
        position)`) would otherwise carry yesterday's evening position into
        today. `_winter_day_start` releases the hold until the first move,
        so the low dawn target becomes a descent and goes through 0%.
        """
        if self.rain_hold:
            _LOGGER.info("Pergola: calibration deferred — rain hold active")
            self._calibration_deferred = True
            return

        # Already parked for an empty house: don't calibrate at all. `ready`
        # stays off, so nothing moves today either. (A pergola left open by
        # an empty house is unlocked normally and parks at the day's first
        # descent instead.)
        if self.presence_parked:
            _LOGGER.info(
                "Pergola: calibration skipped — parked closed, nobody home"
            )
            self._calibration_deferred = True
            return

        # Only a closing lock defers calibration. A stale `rain` origin must
        # not, or a stuck value would block calibration all day.
        lock_origin = self._lock_origin()
        if lock_origin in LOCK_CLOSING_ORIGINS:
            _LOGGER.info(
                "Pergola: calibration deferred — safety lock (%s)",
                lock_origin,
            )
            self._calibration_deferred = True
            return

        if not self._entity(CONF_COVER_ENTITY):
            return

        self._calibrating = True
        try:
            today = date.today()
            if self._last_calibration != today:
                current_pos = self._get_cover_tilt()
                last_known = self._last_known_position
                deadband = self._cfg(CONF_DEADBAND, DEFAULT_DEADBAND)

                if (
                    last_known is not None
                    and abs(current_pos - last_known) <= deadband
                ):
                    _LOGGER.info(
                        "Pergola: morning calibration — position %d%% "
                        "matches last known %d%% (no drift)",
                        int(current_pos), int(last_known),
                    )
                else:
                    # Someone (or the controller's rain close) moved the
                    # pergola since our last command. Not closing here is
                    # deliberate — see the docstring. `_last_known_position`
                    # is left alone: it still means "last position *we* set".
                    _LOGGER.info(
                        "Pergola: morning calibration — position %d%% "
                        "differs from last known %s; no dawn close, the "
                        "first descent recalibrates through 0%%",
                        int(current_pos),
                        f"{int(last_known)}%" if last_known is not None
                        else "unknown",
                    )
                self._last_calibration = today
                self._winter_day_start = True

            self._pergola_ready = True
            self._descent_calibrated = False
            await self._save_state()
            await self.async_request_refresh()
        finally:
            self._calibrating = False

    # --- Midnight reset ---

    @callback
    def _midnight_reset(self, _now: datetime) -> None:
        """Reset locks at midnight for next morning calibration."""
        self._pergola_ready = False
        self._descent_calibrated = False
        self._calibration_deferred = False
        _LOGGER.info("Pergola: midnight reset — locked until morning calibration")
        self.hass.async_create_task(self._save_state())

    # --- Safety lock ---

    @callback
    def _on_lock_change(self, event: Event) -> None:
        """Kick a refresh so a safety lock is acted on within seconds.

        Replaces the old ``_async_watchdog`` loop (removed in v1.21.0). That
        derived its period from ``priority_lock_timer``, which proved
        unreliable, and it had three further problems: the task was never
        cancelled on entry unload, it could overlap an in-flight
        ``_async_move_and_verify``, and its ``initial_origin`` argument was
        never read. The control loop already re-evaluates everything, so it
        only needs to be told to run.
        """
        if event.data.get("new_state") is None:
            return
        self.async_update_listeners()
        # old_state None means the entity is only now being added (startup),
        # not a real transition — don't run the control loop then. Doing so
        # commanded a movement ~1s after boot, before the cover integration
        # was ready to accept it.
        if event.data.get("old_state") is None:
            return
        self.hass.async_create_task(self.async_request_refresh())

    # --- Data for entities ---

    def _build_data(self) -> dict[str, Any]:
        return {
            "profile_angle": round(self._profile_angle, 1),
            "solar_target": round(self._solar_target, 1),
            "final_target": round(self._final_target, 1),
            "pv_smooth": round(self._pv_smooth, 1),
            "is_sunny": self._is_sunny,
            "pergola_ready": self._pergola_ready,
            "calibrated_today": self.calibrated_today,
            "mode": self._mode,
            "movement_ok": self.movement_ok,
            "rain_hold": self.rain_hold,
            "blades_wet": self.blades_wet,
            "lock_origin": self._lock_origin(),
            "presence_parked": self.presence_parked,
            "presence_resume_remaining": self.presence_resume_remaining,
            "blocked_by": self._blocked_by,
        }
