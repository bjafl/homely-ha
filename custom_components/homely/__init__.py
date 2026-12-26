"""Homely integration."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_LOCATION, CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceRegistry

from .const import (
    CONF_AVAILABLE_LOCATIONS,
    DOMAIN,
    RATE_LIMIT_BACKOFF_FACTOR,
    RATE_LIMIT_MIN_BACKOFF,
)
from .coordinator import GatewayExtrasCoordinator, HomelyDataUpdateCoordinator
from .exceptions import HomelyAuthInvalidError, HomelyError, HomelyRateLimitError
from .homely_api import HomelyApi
from .models import Device

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
]

# Module-level rate limit tracker — persists across setup retries within the same HA run.
# This prevents rapid setup retries from repeatedly hitting the API and resetting the
# rate-limit sliding window, which would otherwise create a deadlock.
_rate_limited_until: float = 0


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Homely from a config entry."""
    global _rate_limited_until
    _LOGGER.debug("Setting up Homely integration for entry %s", entry.entry_id)

    now = asyncio.get_event_loop().time()
    if now < _rate_limited_until:
        remaining = _rate_limited_until - now
        _LOGGER.warning(
            "Skipping setup attempt — Homely API rate limited for %.0fs more", remaining
        )
        raise ConfigEntryNotReady(f"Homely API rate limited, retry in {remaining:.0f}s")

    session = async_get_clientsession(hass)
    api = HomelyApi(session, logger=_LOGGER)

    try:
        await api.login(entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
        # Ensures the API is working, and updates the available locations
        locations = await api.get_locations()
    except HomelyAuthInvalidError as err:
        raise ConfigEntryAuthFailed("Homely rejected the credentials") from err
    except HomelyRateLimitError as err:
        _rate_limited_until = asyncio.get_event_loop().time() + max(
            RATE_LIMIT_MIN_BACKOFF, err.retry_after * RATE_LIMIT_BACKOFF_FACTOR
        )
        raise ConfigEntryNotReady(
            f"Homely API rate limited, retry after {err.retry_after}s"
        ) from err
    except HomelyError as err:
        # Everything else may be temporary, so let Home Assistant retry
        raise ConfigEntryNotReady(f"Could not reach Homely: {err}") from err

    if not locations:
        raise ConfigEntryNotReady("No locations available")

    # Reuse the already-fetched locations to avoid extra API calls
    location_id_names = {str(loc.location_id): loc.name for loc in locations}
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_AVAILABLE_LOCATIONS: location_id_names},
    )

    selected_locations = entry.data.get(CONF_LOCATION, [])
    _LOGGER.debug("Selected locations: %s", selected_locations)
    # Create coordinator
    coordinator = HomelyDataUpdateCoordinator(hass, entry, api, selected_locations)

    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        if coordinator.rate_limited_until > asyncio.get_event_loop().time():
            _rate_limited_until = coordinator.rate_limited_until
            _LOGGER.warning(
                "Rate limited during first refresh, blocking setup retries for %.0fs",
                _rate_limited_until - asyncio.get_event_loop().time(),
            )
        raise

    # Reuse cached locations to avoid an extra API call
    valid_selected = [
        loc_id for loc_id in selected_locations if str(loc_id) in location_id_names
    ]

    if not valid_selected:
        _LOGGER.error("No valid selected locations found")
        raise ConfigEntryNotReady("No valid locations selected")

    if len(valid_selected) != len(selected_locations):
        _LOGGER.warning("Some selected locations no longer exist, updating config")
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_LOCATION: valid_selected,
            },
        )
    # Create slow-poll gateway extras coordinators (1h interval) for each location
    for loc_id in valid_selected:
        home_state = coordinator.get_home_state(loc_id)
        gateway = home_state.gateway if home_state else None
        if gateway is None:
            continue
        extras = GatewayExtrasCoordinator(hass, api, str(gateway.id), loc_id, entry)
        try:
            await extras.async_config_entry_first_refresh()
        except ConfigEntryNotReady as err:
            _LOGGER.warning("Gateway details not available yet: %s", err.__cause__)
        coordinator.gateway_extras_coordinators[loc_id] = extras

    # Store coordinator in hass data
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # Set up platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _link_devices_to_gateway(hass, entry, coordinator)
    if entry.minor_version < 2:
        _remove_leftover_entities(hass, entry, coordinator)
        hass.config_entries.async_update_entry(entry, minor_version=2)

    # Start WebSocket connections for all locations
    await coordinator.async_reload_selected_locations(valid_selected)

    _LOGGER.info("Homely integration setup complete")
    return True


@callback
def _link_devices_to_gateway(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: HomelyDataUpdateCoordinator
) -> None:
    """Show each device as connected through the gateway of its location.

    Done here because `via_device` in DeviceInfo stops working in HA 2027.8, and
    its replacement does not exist in the oldest versions we support.
    """
    registry = dr.async_get(hass)
    devices = {
        identifier: device.id
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
        for identifier in device.identifiers
    }
    for location_id, home_state in coordinator.data.items():
        if (gateway_id := devices.get((DOMAIN, location_id))) is None:
            continue
        for device in home_state.devices:
            if (device_id := devices.get((DOMAIN, str(device.id)))) is not None:
                registry.async_update_device(device_id, via_device_id=gateway_id)


def _leftover_unique_ids(device: Device) -> set[str]:
    """Return the IDs of entities the previous API had, but this device lacks."""
    features = device.features
    battery = features.battery.states if features.battery else None
    diagnostic = features.diagnostic.states if features.diagnostic else None
    leftover = set()
    if battery is None or battery.defect is None:
        leftover.add(f"{device.id}_battery_defect")
    if diagnostic is None or (
        diagnostic.signal_strength is None and diagnostic.network_link_strength is None
    ):
        leftover.add(f"{device.id}_signal_strength")
    if features.alarm is None:
        leftover.add(f"{device.id}_alarm_trigger")
    return leftover


@callback
def _remove_leftover_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: HomelyDataUpdateCoordinator
) -> None:
    """Remove entities that stay unavailable since the change of API.

    Runs once per config entry, so a value that is missing for a while later on
    never costs the user an entity.
    """
    leftover = {
        unique_id
        for home_state in coordinator.data.values()
        for device in home_state.devices
        for unique_id in _leftover_unique_ids(device)
    }
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id in leftover:
            _LOGGER.info("Removing leftover entity %s", entity.entity_id)
            registry.async_remove(entity.entity_id)


async def async_remove_entry_device(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_entry: DeviceRegistry,
) -> bool:
    """Remove a device."""
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading Homely integration for entry %s", entry.entry_id)

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        coordinator: HomelyDataUpdateCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()
        if not hass.data[DOMAIN]:
            hass.data.pop(DOMAIN)

    _LOGGER.info("Homely integration unloaded")
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry."""
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)
