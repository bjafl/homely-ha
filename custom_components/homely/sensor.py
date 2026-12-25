"""Support for Homely sensors."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal, cast

from homeassistant.components.alarm_control_panel.const import AlarmControlPanelState
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from custom_components.homely.homely_api import HomelyHomeState

from .alarm_control_panel import _ALARM_STATE_MAP as _PANEL_ALARM_STATE_MAP
from .coordinator import GatewayExtrasCoordinator, HomelyDataUpdateCoordinator
from .base_sensor import HomelyGatewayEntity, HomelySensorBase, HomelySensorBaseAny
from .const import DOMAIN, HomelyEntityIcons
from .models import (
    AlarmState,
    Device,
    Gateway,
    MeteringStateName,
    SensorState,
)

_LOGGER = logging.getLogger(__name__)


def _known_option(sensor: SensorEntity, value: str | None) -> str | None:
    """Return the value if the enum sensor lists it, otherwise None.

    Homely does not document its values, and Home Assistant refuses to add or
    update an enum sensor whose value is not in the options.
    """
    if value is None or value in (sensor.options or []):
        return value
    _LOGGER.debug("Unknown value for %s: %r", sensor.translation_key, value)
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Homely sensors based on a config entry."""
    coordinator: HomelyDataUpdateCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    if not coordinator.selected_location_ids:
        _LOGGER.warning("No locations selected, no sensors will be created")
        return
    selected_locations_data = {
        k: v
        for k, v in coordinator.data.items()
        if k in coordinator.selected_location_ids
    }
    if not selected_locations_data:
        _LOGGER.warning("No data for selected locations, no sensors will be created")
        return

    entities: list[HomelySensorBaseAny] = []

    for location_id, home_state in selected_locations_data.items():
        entities.append(
            cast(
                HomelySensorBaseAny,
                HomelyAlarmStateSensor(coordinator, location_id, home_state),
            )
        )
        if getattr(home_state, "remaining_pin_attempts", None) is not None:
            entities.append(
                cast(
                    HomelySensorBaseAny,
                    HomelyRemainingPinAttemptsSensor(
                        coordinator, location_id, home_state
                    ),
                )
            )

        for device in home_state.devices:
            dev_entities = create_entities_from_device(coordinator, location_id, device)
            entities.extend(dev_entities)

        entities.extend(
            cast(
                list[HomelySensorBaseAny],
                create_gateway_sensors(
                    coordinator, location_id, getattr(home_state, "gateway", None)
                ),
            )
        )

        extras = coordinator.gateway_extras_coordinators.get(location_id)
        gateway = getattr(home_state, "gateway", None)
        if extras is not None and gateway is not None:
            entities.extend(
                cast(
                    list[HomelySensorBaseAny],
                    [
                        HomelyGatewayGsmSignalSensor(
                            extras, coordinator, location_id, gateway
                        ),
                        HomelyGatewayUnreadLogSensor(
                            extras, coordinator, location_id, gateway
                        ),
                    ],
                )
            )

    async_add_entities(entities)


def create_gateway_sensors(
    coordinator: HomelyDataUpdateCoordinator,
    location_id: str,
    gateway: Gateway | None,
) -> list[HomelyGatewaySensorBase]:
    """Create numeric/enum sensors for the gateway (hjemmesentral) device."""
    if gateway is None:
        return []
    entities: list[HomelyGatewaySensorBase] = []
    power = gateway.features.power if gateway.features else None
    if power is not None:
        if power.states.battery_percent is not None:
            entities.append(
                HomelyGatewayBatterySensor(coordinator, location_id, gateway)
            )
        if power.states.battery_voltage is not None:
            entities.append(
                HomelyGatewayBatteryVoltageSensor(coordinator, location_id, gateway)
            )
        if power.states.power_source_voltage is not None:
            entities.append(
                HomelyGatewayPowerSourceVoltageSensor(coordinator, location_id, gateway)
            )
    connection = gateway.features.connection if gateway.features else None
    if connection is not None and connection.states.source is not None:
        entities.append(
            HomelyGatewayConnectionSensor(coordinator, location_id, gateway)
        )
    return entities


def create_entities_from_device(
    coordinator: HomelyDataUpdateCoordinator,
    location_id: str,
    device: Device,
) -> list[HomelySensorBaseAny]:
    """Create sensor entities based on device capabilities."""
    entities: list[HomelySensorBaseAny] = []
    if device.features.temperature is not None:
        entities.append(HomelyTemperatureSensor(coordinator, location_id, device))
    if (diagnostic := device.features.diagnostic) is not None:
        if (
            diagnostic.states.network_link_strength is not None
            or diagnostic.states.signal_strength is not None
        ):
            entities.append(
                HomelySignalStrengthSensor(
                    coordinator,
                    location_id,
                    device,
                )
            )
    if (metering := device.features.metering) is not None:
        if metering.states.summation_delivered is not None:
            entities.append(
                HomelyEnergySensor(
                    coordinator,
                    location_id,
                    device,
                    MeteringStateName.SUMMATION_DELIVERED,
                )
            )
        if metering.states.summation_received is not None:
            entities.append(
                HomelyEnergySensor(
                    coordinator,
                    location_id,
                    device,
                    MeteringStateName.SUMMATION_RECEIVED,
                )
            )
        if metering.states.demand is not None:
            entities.append(
                HomelyEnergyDemandSensor(
                    coordinator,
                    location_id,
                    device,
                )
            )
    if device.features.thermostat is not None:
        entities.append(
            HomelyThermostatSensor(
                coordinator,
                location_id,
                device,
            )
        )
    return entities


class HomelyTemperatureSensor(HomelySensorBase[float], SensorEntity):
    """Temperature sensor for Homely devices."""

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        device: Device,
    ) -> None:
        """Initialize the temperature sensor."""
        super().__init__(
            coordinator,
            location_id,
            device,
        )
        self._attr_unique_id = f"{self.device_id}_temperature"
        self.has_entity_name = True
        self._attr_translation_key = "temperature"
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the temperature value."""
        temperature_state = self._get_current_sensor_state()
        if not temperature_state:
            return None
        return temperature_state.value

    def _get_current_sensor_state(self) -> SensorState[float] | None:
        """Get current sensor state from coordinator."""
        device = self._get_current_device_state()
        if not device or not device.features.temperature:
            return None
        if (state := device.features.temperature.states.temperature) is not None:
            self.last_updated = state.last_updated
        return state


class HomelyAlarmStateSensor(
    CoordinatorEntity[HomelyDataUpdateCoordinator], SensorEntity
):
    """Alarm state sensor for Homely gateway."""

    # Canonical mapping lives in alarm_control_panel.py; imported here so the
    # alarm-state sensor and the alarm panel can never drift apart.
    _ALARM_STATE_MAP = _PANEL_ALARM_STATE_MAP

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        home_state: HomelyHomeState,
    ) -> None:
        """Initialize the alarm state sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{location_id}_alarm_state"
        self.has_entity_name = True
        self._attr_translation_key = "alarm_state"
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = [
            AlarmControlPanelState.DISARMED,
            AlarmControlPanelState.ARMED_HOME,
            AlarmControlPanelState.ARMED_AWAY,
            AlarmControlPanelState.ARMED_NIGHT,
            AlarmControlPanelState.ARMING,
            AlarmControlPanelState.PENDING,
            AlarmControlPanelState.TRIGGERED,
        ]
        self.device_manufacturer = "Homely"
        self.device_model = "Homely Alarm Gateway"
        self.device_serial = home_state.gateway_serial
        self.device_name = home_state.name
        self.user_role = home_state.user_role
        self.location_id = location_id
        self.last_updated: datetime | None = None
        self._homely_alarm_state: AlarmState | None = None

    @property
    def device_info(self) -> dr.DeviceInfo:
        """Return device info."""
        return dr.DeviceInfo(
            identifiers={(DOMAIN, self.location_id)},
            name=self.device_name,
            model=self.device_model,
            serial_number=self.device_serial,
            manufacturer=self.device_manufacturer,
        )

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return additional state attributes."""
        existing_attrs = super().extra_state_attributes or {}
        attrs = dict(existing_attrs)
        attrs["user_role"] = self.user_role
        attrs["homely_alarm_state"] = (
            self._homely_alarm_state.value if self._homely_alarm_state else None
        )
        return attrs

    @property
    def native_value(self) -> AlarmControlPanelState | None:
        """Return the alarm state value."""
        alarm_state = self._get_current_sensor_state()
        if not alarm_state:
            return None
        if alarm_state.value not in self._ALARM_STATE_MAP:
            _LOGGER.error(f"Unknown alarm state: {alarm_state}")
            return None
        return self._ALARM_STATE_MAP.get(AlarmState(alarm_state.value))

    @property
    def icon(self) -> str:
        """Return dynamic icon based on alarm state."""
        state = self.native_value

        match state:
            case AlarmControlPanelState.DISARMED:
                return HomelyEntityIcons.ALARM_DISARMED
            case AlarmControlPanelState.ARMED_HOME:
                return HomelyEntityIcons.ALARM_ARMED_HOME
            case AlarmControlPanelState.ARMED_AWAY:
                return HomelyEntityIcons.ALARM_ARMED_AWAY
            case AlarmControlPanelState.ARMED_NIGHT:
                return HomelyEntityIcons.ALARM_ARMED_NIGHT
            case AlarmControlPanelState.ARMING:
                return HomelyEntityIcons.ALARM_ARMING
            case AlarmControlPanelState.PENDING:
                return HomelyEntityIcons.ALARM_PENDING
            case AlarmControlPanelState.TRIGGERED:
                return HomelyEntityIcons.ALARM_TRIGGERED
            case _:
                return HomelyEntityIcons.ALARM_UNKNOWN

    def _get_current_sensor_state(self) -> AlarmState | None:
        """Get current sensor state from coordinator."""
        home_state = self.coordinator.get_home_state(self.location_id)
        _LOGGER.debug(f"Home state for location {self.location_id}: {home_state}")
        if not home_state or not home_state.alarm_state:
            self._homely_alarm_state = None
            return None
        self._homely_alarm_state = home_state.alarm_state
        return self._homely_alarm_state


class HomelySignalStrengthSensor(HomelySensorBase[int], SensorEntity):
    """Diagnostic sensor for Homely devices."""

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        device: Device,
    ) -> None:
        """Initialize the diagnostic sensor."""
        super().__init__(
            coordinator,
            location_id,
            device,
        )
        self._attr_unique_id = f"{self.device_id}_signal_strength"
        self.has_entity_name = True
        self._attr_translation_key = "signal_strength"
        self._attr_native_unit_of_measurement = "%"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self.network_link_address: str | None = None

    @property
    def icon(self) -> str:
        """Return dynamic icon based on signal strength."""
        if self.native_value is None:
            return HomelyEntityIcons.SIGNAL_NONE

        strength = self.native_value

        if strength >= 80:
            return HomelyEntityIcons.SIGNAL_HIGH
        elif strength >= 60:
            return HomelyEntityIcons.SIGNAL_MEDIUM
        elif strength >= 40:
            return HomelyEntityIcons.SIGNAL_LOW
        else:
            return HomelyEntityIcons.SIGNAL_VERY_LOW

    @property
    def native_value(self) -> int | None:
        """Return the network link strength value."""
        diagnostic_state = self._get_current_sensor_state()
        if not diagnostic_state:
            return None
        return diagnostic_state.value

    def _get_current_sensor_state(self) -> SensorState[int] | None:
        """Get current sensor state from coordinator."""
        device = self._get_current_device_state()
        if not device or not device.features.diagnostic:
            return None
        diag = device.features.diagnostic.states
        # App API uses signalStrength; SDK API uses networklinkstrength
        state = diag.signal_strength or diag.network_link_strength
        if state is not None:
            self.last_updated = state.last_updated
        if (network_link_address := diag.network_link_address) is not None:
            self.network_link_address = network_link_address.value
        return state

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return additional state attributes."""
        existing_attrs = super().extra_state_attributes or {}
        attrs = dict(existing_attrs)
        if self.network_link_address:
            attrs["network_link_address"] = self.network_link_address
        return attrs


class HomelyEnergySensor(HomelySensorBase[int], SensorEntity):
    """Energy sensor for Homely devices."""

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        device: Device,
        metering_type: Literal[
            MeteringStateName.SUMMATION_DELIVERED,
            MeteringStateName.SUMMATION_RECEIVED,
        ],
    ) -> None:
        """Initialize the metering sensor."""
        super().__init__(coordinator, location_id, device)
        self._metering_type = metering_type
        self._meter_type_short = (
            "delivered"
            if metering_type == MeteringStateName.SUMMATION_DELIVERED
            else "received"
        )
        self._attr_unique_id = f"{self.device_id}_energy_{self._meter_type_short}"
        self.has_entity_name = True
        self._attr_translation_key = f"energy_{self._meter_type_short}"
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_native_unit_of_measurement = (
            UnitOfEnergy.KILO_WATT_HOUR
        )  # TODO: verify

    @property
    def native_value(self) -> int | None:
        """Return the metering delivered value."""
        metering_state = self._get_current_sensor_state()
        if not metering_state:
            return None
        return metering_state.value

    def _get_current_sensor_state(self) -> SensorState[int] | None:
        """Get current sensor state from coordinator."""
        device = self._get_current_device_state()
        if not device or not device.features.metering:
            return None
        match self._metering_type:
            case MeteringStateName.SUMMATION_RECEIVED:
                state = device.features.metering.states.summation_received
            case MeteringStateName.SUMMATION_DELIVERED:
                state = device.features.metering.states.summation_delivered
        if state is not None:
            self.last_updated = state.last_updated
        return state


class HomelyEnergyDemandSensor(HomelySensorBase[int], SensorEntity):
    """Energy demand sensor for Homely devices."""

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        device: Device,
    ) -> None:
        """Initialize the energy demand sensor."""
        super().__init__(coordinator, location_id, device)
        self._attr_unique_id = f"{self.device_id}_energy_demand"
        self.has_entity_name = True
        self._attr_name = "Energy Demand"
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        """Return the energy demand value."""
        metering_state = self._get_current_sensor_state()
        if not metering_state:
            return None
        return metering_state.value

    def _get_current_sensor_state(self) -> SensorState[int] | None:
        """Get current sensor state from coordinator."""
        device = self._get_current_device_state()
        if not device or not device.features.metering:
            return None
        if (state := device.features.metering.states.demand) is not None:
            self.last_updated = state.last_updated
        return state


class HomelyThermostatSensor(HomelySensorBase[float], SensorEntity):
    """Thermostat sensor for Homely devices.

    Api is read only, so implemented as temperature sensor, not climate control.
    """

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        device: Device,
    ) -> None:
        """Initialize the thermostat sensor."""
        super().__init__(coordinator, location_id, device)
        self._attr_unique_id = f"{self.device_id}_thermostat"
        self.has_entity_name = True
        self._attr_translation_key = "thermostat"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the temperature value."""
        temperature_state = self._get_current_sensor_state()
        if not temperature_state:
            return None
        return temperature_state.value

    def _get_current_sensor_state(self) -> SensorState[float] | None:
        """Get current sensor state from coordinator."""
        device = self._get_current_device_state()
        if not device or not device.features.thermostat:
            return None
        temperature_state = device.features.thermostat.states.local_temperature
        if not temperature_state:
            temperature_state = getattr(
                device.features.thermostat.states, "temperature", None
            )
        if temperature_state is not None:
            self.last_updated = temperature_state.last_updated
        return temperature_state

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return additional state attributes."""
        existing_attrs = super().extra_state_attributes or {}
        attrs = dict(existing_attrs)
        device = self._get_current_device_state()
        if not device or not device.features.thermostat:
            return attrs
        thermostat_states = device.features.thermostat.states.model_dump()
        for key, value in thermostat_states.items():
            if key not in ["local_temperature", "temperature"] and value is not None:
                attrs[key] = value.value
        return attrs


class HomelyGatewaySensorBase(HomelyGatewayEntity, SensorEntity):
    """Base for numeric/enum sensors on the Homely gateway device."""


class HomelyGatewayBatterySensor(HomelyGatewaySensorBase):
    """Gateway backup battery level."""

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        gateway: Gateway,
    ) -> None:
        """Initialize the gateway battery sensor."""
        super().__init__(coordinator, location_id, gateway)
        self._attr_unique_id = f"{location_id}_gateway_battery"
        self._attr_translation_key = "gateway_battery"
        self._attr_device_class = SensorDeviceClass.BATTERY
        self._attr_native_unit_of_measurement = "%"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> int | None:
        """Return the battery percentage."""
        gw = self._gateway()
        if not gw or not gw.features or not gw.features.power:
            return None
        state = gw.features.power.states.battery_percent
        return state.value if state else None


class HomelyGatewayBatteryVoltageSensor(HomelyGatewaySensorBase):
    """Gateway backup battery voltage."""

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        gateway: Gateway,
    ) -> None:
        """Initialize the gateway battery voltage sensor."""
        super().__init__(coordinator, location_id, gateway)
        self._attr_unique_id = f"{location_id}_gateway_battery_voltage"
        self._attr_translation_key = "gateway_battery_voltage"
        self._attr_device_class = SensorDeviceClass.VOLTAGE
        self._attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> float | None:
        """Return the battery voltage."""
        gw = self._gateway()
        if not gw or not gw.features or not gw.features.power:
            return None
        state = gw.features.power.states.battery_voltage
        return state.value if state else None


class HomelyGatewayPowerSourceVoltageSensor(HomelyGatewaySensorBase):
    """Gateway mains power source voltage."""

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        gateway: Gateway,
    ) -> None:
        """Initialize the gateway power source voltage sensor."""
        super().__init__(coordinator, location_id, gateway)
        self._attr_unique_id = f"{location_id}_gateway_power_source_voltage"
        self._attr_translation_key = "gateway_power_source_voltage"
        self._attr_device_class = SensorDeviceClass.VOLTAGE
        self._attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> float | None:
        """Return the power source voltage."""
        gw = self._gateway()
        if not gw or not gw.features or not gw.features.power:
            return None
        state = gw.features.power.states.power_source_voltage
        return state.value if state else None


class HomelyGatewayConnectionSensor(HomelyGatewaySensorBase):
    """Gateway uplink connection source."""

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        gateway: Gateway,
    ) -> None:
        """Initialize the gateway connection source sensor."""
        super().__init__(coordinator, location_id, gateway)
        self._attr_unique_id = f"{location_id}_gateway_connection"
        self._attr_translation_key = "gateway_connection"
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = ["ethernet", "wifi", "gsm"]
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        """Return the connection source."""
        gw = self._gateway()
        if not gw or not gw.features or not gw.features.connection:
            return None
        state = gw.features.connection.states.source
        return _known_option(self, state.value if state else None)


class HomelyRemainingPinAttemptsSensor(
    CoordinatorEntity[HomelyDataUpdateCoordinator], SensorEntity
):
    """Remaining alarm PIN attempts before the system locks out disarming."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        home_state: HomelyHomeState,
    ) -> None:
        """Initialize the remaining PIN attempts sensor."""
        super().__init__(coordinator)
        self._location_id = location_id
        self._device_serial = home_state.gateway_serial
        self._device_name = home_state.name
        self._attr_unique_id = f"{location_id}_remaining_pin_attempts"
        self._attr_translation_key = "remaining_pin_attempts"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:lock-alert"

    @property
    def device_info(self) -> dr.DeviceInfo:
        """Attach to the gateway/alarm device."""
        return dr.DeviceInfo(
            identifiers={(DOMAIN, self._location_id)},
            name=self._device_name,
            model="Homely Alarm Gateway",
            serial_number=self._device_serial,
            manufacturer="Homely",
        )

    @property
    def native_value(self) -> int | None:
        """Return the number of remaining PIN attempts."""
        home = self.coordinator.get_home_state(self._location_id)
        return home.remaining_pin_attempts if home else None


class HomelyGatewayExtrasEntity(
    CoordinatorEntity["GatewayExtrasCoordinator"], SensorEntity
):
    """Base for sensors driven by the slow-poll GatewayExtrasCoordinator."""

    _attr_has_entity_name = True

    def __init__(
        self,
        extras_coordinator: GatewayExtrasCoordinator,
        main_coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        gateway: Gateway,
    ) -> None:
        """Initialize the entity."""
        super().__init__(extras_coordinator)
        self._main_coordinator = main_coordinator
        self._location_id = location_id
        self._gateway_serial = gateway.serial_number

    @property
    def device_info(self) -> dr.DeviceInfo:
        """Attach to the gateway device."""
        firmware: str | None = None
        home = self._main_coordinator.get_home_state(self._location_id)
        gw = home.gateway if home else None
        if gw and gw.features and gw.features.status:
            state = gw.features.status.states.firmware_version
            firmware = state.value if state else None
        return dr.DeviceInfo(
            identifiers={(DOMAIN, self._location_id)},
            manufacturer="Homely",
            model="Homely Alarm Gateway",
            serial_number=self._gateway_serial,
            sw_version=firmware,
        )


class HomelyGatewayGsmSignalSensor(HomelyGatewayExtrasEntity):
    """GSM signal strength reported by the gateway."""

    def __init__(
        self,
        extras_coordinator: GatewayExtrasCoordinator,
        main_coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        gateway: Gateway,
    ) -> None:
        """Initialize the entity."""
        super().__init__(extras_coordinator, main_coordinator, location_id, gateway)
        self._attr_unique_id = f"{location_id}_gateway_gsm_signal"
        self._attr_translation_key = "gateway_gsm_signal"
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = [
            "NO_CONNECTION",
            "VERY_LOW",
            "LOW",
            "FINE",
            "MEDIUM",
            "HIGH",
            "VERY_HIGH",
        ]
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        """Return the current value."""
        data = self.coordinator.data
        networks = data["networks"] if data else None
        gsm = networks.gsm if networks else None
        return _known_option(self, gsm.signal_strength if gsm else None)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return additional state attributes."""
        data = self.coordinator.data
        networks = data["networks"] if data else None
        gsm = networks.gsm if networks else None
        if not gsm:
            return None
        return {"network_operator": gsm.network_operator_name}


class HomelyGatewayUnreadLogSensor(HomelyGatewayExtrasEntity):
    """Number of unread history-log entries on the gateway."""

    def __init__(
        self,
        extras_coordinator: GatewayExtrasCoordinator,
        main_coordinator: HomelyDataUpdateCoordinator,
        location_id: str,
        gateway: Gateway,
    ) -> None:
        """Initialize the entity."""
        super().__init__(extras_coordinator, main_coordinator, location_id, gateway)
        self._attr_unique_id = f"{location_id}_gateway_unread_log"
        self._attr_translation_key = "gateway_unread_log"
        self._attr_icon = "mdi:bell-badge"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> int | None:
        """Return the current value."""
        data = self.coordinator.data
        return data["unread_count"] if data else None
