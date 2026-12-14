"""Sensor platform for Trash Tracking integration."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import TrashTrackingCoordinator
from .trash_tracking_core.core.eta import STATES

_LOGGER = logging.getLogger(__name__)


@dataclass
class TrashTrackingSensorEntityDescription(SensorEntityDescription):
    """Describes Trash Tracking sensor entity."""

    value_fn: Callable[[TrashTrackingCoordinator], Any] | None = None
    attr_fn: Callable[[TrashTrackingCoordinator], dict[str, Any]] | None = None


SENSORS: tuple[TrashTrackingSensorEntityDescription, ...] = (
    TrashTrackingSensorEntityDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=["idle", "nearby"],
        icon="mdi:truck",
        value_fn=lambda coordinator: coordinator.status,
        attr_fn=lambda coordinator: {
            "reason": coordinator.reason,
            "route_name": coordinator.route_name,
            "last_update": coordinator.data.get("timestamp") if coordinator.data else None,
            "enter_point": coordinator.enter_point_name,
            "enter_point_rank": coordinator.enter_point_rank,
            "exit_point": coordinator.exit_point_name,
            "exit_point_rank": coordinator.exit_point_rank,
            "nearest_point": coordinator.nearest_point_name,
            "nearest_point_rank": coordinator.nearest_point_rank,
            "schedule_weekdays": coordinator.schedule_weekdays,
            "schedule_time_start": coordinator.schedule_time_start,
            "schedule_time_end": coordinator.schedule_time_end,
        },
    ),
    TrashTrackingSensorEntityDescription(
        key="truck_info",
        translation_key="truck_info",
        icon="mdi:information",
        value_fn=lambda coordinator: (
            f"{coordinator.truck_info.get('current_location', 'Unknown')} "
            f"({coordinator.truck_info.get('current_rank', 0)}/{coordinator.truck_info.get('total_points', 0)})"
            if coordinator.truck_info
            else "No truck nearby"
        ),
        attr_fn=lambda coordinator: coordinator.truck_info if coordinator.truck_info else {},
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Trash Tracking sensors."""
    coordinator: TrashTrackingCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = [TrashTrackingSensor(coordinator, description, entry) for description in SENSORS]

    async_add_entities([*entities, ArrivalEtaSensor(coordinator, entry)])


class TrashTrackingSensor(CoordinatorEntity[TrashTrackingCoordinator], SensorEntity):
    """Representation of a Trash Tracking sensor."""

    entity_description: TrashTrackingSensorEntityDescription

    def __init__(
        self,
        coordinator: TrashTrackingCoordinator,
        description: TrashTrackingSensorEntityDescription,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._entry = entry

        # Generate unique ID
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_has_entity_name = True

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        if self.entity_description.value_fn:
            return self.entity_description.value_fn(self.coordinator)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        if self.entity_description.attr_fn:
            return self.entity_description.attr_fn(self.coordinator)
        return {}

    @property
    def device_info(self) -> dict[str, Any]:
        """Return device information."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": f"Trash Tracking {self.coordinator.route_name}",
            "manufacturer": "Logan",
            "model": "Garbage Truck Tracker",
            "sw_version": "2026.6.1",
        }


class ArrivalEtaSensor(TrashTrackingSensor):
    """ETA stays available when the legacy coordinator reports a network error."""

    def __init__(self, coordinator, entry):
        super().__init__(
            coordinator,
            TrashTrackingSensorEntityDescription(
                key="arrival_eta",
                translation_key="arrival_eta",
                device_class=SensorDeviceClass.ENUM,
                options=list(STATES),
                icon="mdi:timer-outline",
                value_fn=lambda coordinator: coordinator.arrival.estimator.result.state,
                attr_fn=lambda coordinator: coordinator.arrival.estimator.result.attributes(),
            ),
            entry,
        )

    @property
    def available(self) -> bool:
        """Expose a readable ETA state even during data loss."""
        return True

    async def async_added_to_hass(self) -> None:
        """Subscribe to ETA publications, including timer-only updates."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.arrival.subscribe(self.async_write_ha_state))

    @callback
    def _handle_coordinator_update(self) -> None:
        """The dedicated publisher already handled this poll."""
