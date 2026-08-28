"""Sensor platform for Pergola Bioclimatique."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import DEGREE, PERCENTAGE, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_PV_POWER_ENTITY,
    CONF_LIGHT_SENSOR_ENTITY,
    DOMAIN,
    entry_value,
)
from .coordinator import PergolaCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: PergolaCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[SensorEntity] = [
        PergolaProfileAngleSensor(coordinator, entry),
        PergolaSolarTargetSensor(coordinator, entry),
        PergolaFinalTargetSensor(coordinator, entry),
    ]

    has_cloud_sensor = entry_value(entry, CONF_PV_POWER_ENTITY) or entry_value(
        entry, CONF_LIGHT_SENSOR_ENTITY
    )
    if has_cloud_sensor:
        entities.append(PergolaPvSmoothSensor(coordinator, entry))

    async_add_entities(entities)


class PergolaBaseSensor(CoordinatorEntity[PergolaCoordinator], SensorEntity):
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: PergolaCoordinator,
        entry: ConfigEntry,
        key: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Pergola Bioclimatique",
            model="Custom Integration",
        )


class PergolaProfileAngleSensor(PergolaBaseSensor):
    _attr_native_unit_of_measurement = DEGREE
    _attr_icon = "mdi:angle-acute"

    def __init__(self, coordinator: PergolaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "profile_angle")

    @property
    def native_value(self) -> float:
        return self.coordinator.profile_angle


class PergolaSolarTargetSensor(PergolaBaseSensor):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:sun-compass"

    def __init__(self, coordinator: PergolaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "solar_target")

    @property
    def native_value(self) -> float:
        return self.coordinator.solar_target


class PergolaFinalTargetSensor(PergolaBaseSensor):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:target"

    def __init__(self, coordinator: PergolaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "final_target")

    @property
    def native_value(self) -> float:
        return self.coordinator.final_target

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Name the guard holding the pergola, so "it won't move" is legible.

        A stable slug, not a translated string: `low_sun`, `rain`,
        `safety_lock`, `wet_blades`, `parked_away`, `not_ready`, `no_cover`,
        `manual`, `startup`, `calibrating`, `recalibration_failed`.
        None when nothing is blocking — including when the pergola is simply
        already within `deadband` of its target, which is the resting state.
        """
        return {"blocked_by": self.coordinator.blocked_by or None}


class PergolaPvSmoothSensor(PergolaBaseSensor):
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:solar-power"

    def __init__(self, coordinator: PergolaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "pv_smooth")

    @property
    def native_value(self) -> float:
        return self.coordinator.pv_smooth
