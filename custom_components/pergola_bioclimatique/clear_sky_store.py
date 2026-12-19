"""Persistence and recorder seeding for the learned clear-sky reference."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

from astral import Observer
from astral.sun import azimuth, elevation
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .clear_sky import (
    ClearSkyEnvelope,
    SunPosition,
    epoch_day,
    seed_from_hourly_means,
)
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.clear_sky"

# How far back the first-run seeding reads the recorder's hourly statistics.
# A year covers every sun position the site ever sees.
SEED_DAYS = 365

SENSOR_PV = "pv"
SENSOR_LUX = "lux"


class _Reference:
    """One sensor's envelope, tied to the entity it was learned from."""

    def __init__(self, entity_id: str | None, ceiling: float | None) -> None:
        self.entity_id = entity_id
        self.ceiling = ceiling
        self.envelope = ClearSkyEnvelope(ceiling)
        self.seeded = False

    def restore(self, data: dict[str, Any] | None) -> None:
        """Load the stored envelope — unless it belongs to another entity."""
        if not data or data.get("entity") != self.entity_id:
            return
        self.envelope.load(data.get("bins"))
        self.seeded = bool(data.get("seeded"))

    def as_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity_id,
            "seeded": self.seeded,
            "bins": self.envelope.to_dict(),
        }


def _sun_position(hass: HomeAssistant) -> SunPosition:
    """Sun position at the HA location, cached (both sensors ask the same)."""
    observer = Observer(
        hass.config.latitude, hass.config.longitude, hass.config.elevation
    )

    @lru_cache(maxsize=None)
    def position(timestamp: float) -> tuple[float, float]:
        when = datetime.fromtimestamp(timestamp, UTC)
        return azimuth(observer, when), elevation(observer, when)

    return position


def _rows(stats: list[dict[str, Any]]) -> list[tuple[float, float | None]]:
    """(hour start in epoch seconds, mean) from recorder statistics rows."""
    rows = []
    for row in stats:
        start = row["start"]
        if isinstance(start, datetime):
            start = start.timestamp()
        rows.append((float(start), row.get("mean")))
    return rows


class ClearSkyStore:
    """The clear-sky envelopes of the PV and lux sensors, persisted."""

    def __init__(
        self,
        hass: HomeAssistant,
        pv_entity: str | None,
        lux_entity: str | None,
        pv_ceiling: float,
    ) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY
        )
        self._refs = {
            SENSOR_PV: _Reference(pv_entity, pv_ceiling),
            SENSOR_LUX: _Reference(lux_entity, None),
        }

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        for sensor, ref in self._refs.items():
            ref.restore(data.get(sensor))

    async def async_save_if_dirty(self) -> None:
        """Write the envelopes when a reading changed them."""
        if not any(ref.envelope.dirty for ref in self._refs.values()):
            return
        for ref in self._refs.values():
            ref.envelope.dirty = False
        await self._store.async_save(
            {sensor: ref.as_dict() for sensor, ref in self._refs.items()}
        )

    def observe(
        self, sensor: str, azimuth_deg: float, elevation_deg: float,
        value: float,
    ) -> None:
        """Teach one live reading to a sensor's envelope."""
        self._refs[sensor].envelope.observe(
            azimuth_deg, elevation_deg, value,
            epoch_day(dt_util.utcnow().timestamp()),
        )

    def expected(
        self, sensor: str, azimuth_deg: float, elevation_deg: float
    ) -> float | None:
        """Clear-sky reading expected from a sensor at this sun position."""
        return self._refs[sensor].envelope.expected(
            azimuth_deg, elevation_deg
        )

    async def async_seed(self) -> None:
        """Teach never-seeded envelopes from the recorder's hourly means.

        Best effort, once per sensor entity: without a recorder the
        envelopes simply start empty and learn from live readings.
        """
        pending = {
            sensor: ref
            for sensor, ref in self._refs.items()
            if ref.entity_id and not ref.seeded
        }
        if not pending or "recorder" not in self._hass.config.components:
            return
        try:
            seeds = await self._async_seed_envelopes(pending)
        except Exception:  # noqa: BLE001 — seeding must never break setup
            _LOGGER.warning(
                "Clear-sky seeding from the recorder failed; "
                "learning from live readings only",
                exc_info=True,
            )
            return
        for sensor, seed in seeds.items():
            ref = pending[sensor]
            ref.envelope.merge(seed)
            ref.seeded = True
            ref.envelope.dirty = True
            _LOGGER.info(
                "Clear-sky reference for %s seeded: %d sun positions",
                ref.entity_id, len(seed),
            )
        await self.async_save_if_dirty()

    async def _async_seed_envelopes(
        self, pending: dict[str, _Reference]
    ) -> dict[str, ClearSkyEnvelope]:
        # Imported here: the recorder is an optional dependency.
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        stats = await get_instance(self._hass).async_add_executor_job(
            statistics_during_period,
            self._hass,
            dt_util.utcnow() - timedelta(days=SEED_DAYS),
            None,
            {ref.entity_id for ref in pending.values()},
            "hour",
            None,
            {"mean"},
        )
        return await self._hass.async_add_executor_job(
            self._seed_envelopes, pending, stats, _sun_position(self._hass)
        )

    @staticmethod
    def _seed_envelopes(
        pending: dict[str, _Reference],
        stats: dict[str, list[dict[str, Any]]],
        sun_position: SunPosition,
    ) -> dict[str, ClearSkyEnvelope]:
        """Build fresh envelopes off the event loop; the caller merges them."""
        seeds = {}
        for sensor, ref in pending.items():
            seed = ClearSkyEnvelope(ref.ceiling)
            seed_from_hourly_means(
                seed, _rows(stats.get(ref.entity_id, [])), sun_position
            )
            seeds[sensor] = seed
        return seeds
