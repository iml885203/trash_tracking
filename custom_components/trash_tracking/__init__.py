"""The Trash Tracking integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import DOMAIN, ETA_TARGET
from .coordinator import TrashTrackingCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.DEVICE_TRACKER]


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old entry to new version."""
    _LOGGER.debug("Migrating from version %s", config_entry.version)

    if config_entry.version == 1:
        new_data = {**config_entry.data}
        new_data.setdefault("nearest_point", None)
        new_data.setdefault("nearest_point_rank", None)
        new_data.setdefault("enter_point_rank", None)
        new_data.setdefault("exit_point_rank", None)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=2)

    _LOGGER.info("Migration to version %s successful", config_entry.version)
    return True


async def _reload_eta_target(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload only when the ETA target changes."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        return
    runtime = coordinator.arrival
    if runtime.configured_target != entry.options.get(ETA_TARGET) or (
        runtime.estimator.configured != (ETA_TARGET in entry.options)
    ):
        await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Trash Tracking from a config entry."""
    _LOGGER.debug("Setting up Trash Tracking integration")

    # Create coordinator
    coordinator = TrashTrackingCoordinator(hass, entry)

    # Fetch initial data
    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        coordinator.arrival.stop()
        raise

    # Store coordinator
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # Forward setup to platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload_eta_target))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading Trash Tracking integration")

    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator.arrival.stop()

    # Unload platforms
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    # Remove coordinator
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    else:
        coordinator.arrival.active = True
        coordinator.arrival.reduce(coordinator.arrival.estimator.tick)

    return unload_ok
