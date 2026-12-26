"""Tests of the whole integration running in Home Assistant with a fake Homely.

These cover what happens around outages, where the parts depend on each other:
polling, WebSocket reconnection, stale data, device alarms and commands.
"""

import asyncio
import json
from collections import Counter
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

import custom_components.homely as homely
from custom_components.homely.const import (
    DOMAIN,
    FALLBACK_SCAN_INTERVAL,
    STALE_DATA_TIMEOUT,
    WS_ACTIVE_SCAN_INTERVAL,
    HomelyUrls,
)
from custom_components.homely.coordinator import HomelyDataUpdateCoordinator
from custom_components.homely.exceptions import (
    HomelyRateLimitError,
    HomelyWebSocketError,
)
from custom_components.homely.homely_api import HomelyWebSocketClient

from .conftest import create_mock_response
from .const import (
    FAKE_LOCATIONS_RESPONSE,
    FAKE_TOKEN_RESPONSE,
    TEST_LOCATION_ID,
)

DEVICE_ID = "10000000-0000-4000-8000-000000000031"
GATEWAY_ID = "10000000-0000-4000-8000-000000000032"
GATEWAY_SERIAL = "0200000000000001"
TIMESTAMP = "2025-01-01T12:00:00.000Z"
PIN = "0000"

ALARM_PANEL = f"{TEST_LOCATION_ID}_alarm_panel"
DEVICE_ALARM = f"{DEVICE_ID}_alarm_trigger"


class FakeHomely:
    """Stands in for both the HTTP session and the WebSocket server."""

    def __init__(self) -> None:
        self.alarm_state = "DISARMED"
        self.smoke = False
        self.offline = False
        self.overrides: dict[str, object] = {}
        self.calls: Counter[str] = Counter()
        self.sockets: list[FakeWebSocket] = []
        self.on_home = None

    @property
    def socket(self) -> "FakeWebSocket":
        return self.sockets[-1]

    def _home(self) -> dict:
        def state(value):
            return {"value": value, "lastUpdated": TIMESTAMP}

        return {
            "location": {"id": TEST_LOCATION_ID, "name": "Test Home"},
            "remainingPinAttempts": 5,
            "gateway": {
                "id": GATEWAY_ID,
                "serialNumber": GATEWAY_SERIAL,
                "online": True,
            },
            "devices": [
                {
                    "id": DEVICE_ID,
                    "name": "Smoke detector",
                    "modelId": "10000000-0000-4000-8000-000000000033",
                    "online": True,
                    "features": {"alarm": {"states": {"fire": state(self.smoke)}}},
                }
            ],
        }

    async def _respond(self, url: str, **_kwargs):
        path = url.removeprefix(HomelyUrls.BASE)
        self.calls[path] += 1
        if self.offline:
            raise TimeoutError
        if (override := self.overrides.get(path)) is not None:
            return override
        if path.startswith("/oauth"):
            return create_mock_response(200, FAKE_TOKEN_RESPONSE)
        if path == "/locations":
            return create_mock_response(200, FAKE_LOCATIONS_RESPONSE)
        if path.startswith("/home/"):
            home = self._home()
            if self.on_home:
                self.on_home()
            return create_mock_response(200, home)
        if path.startswith("/alarm/state/"):
            return create_mock_response(200, {"state": self.alarm_state})
        if path.endswith("/networks"):
            return create_mock_response(200, {"connectionSource": "ethernet"})
        return create_mock_response(200, {})

    get = post = patch = _respond


class FakeWebSocket(HomelyWebSocketClient):
    """Real event parsing and callbacks, without a network connection."""

    server: FakeHomely

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._closed = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self in self.server.sockets and not self._closed.is_set()

    async def connect(self) -> None:
        if self.server.offline:
            raise HomelyWebSocketError("offline")
        self.server.sockets.append(self)

    async def disconnect(self) -> None:
        self._should_disconnect = True
        self._closed.set()

    async def wait(self) -> None:
        await self._closed.wait()
        if not self._should_disconnect:
            self._handle_event("disconnect")

    def drop(self) -> None:
        self._closed.set()

    def push(self, event_type: str, **data) -> None:
        message = json.dumps(["message", {"type": event_type, "eventData": data}])
        _, event = self._parse_sio_packet(f"42{message}")
        self._handle_event("event", event)

    def push_alarm_state(self, state: str, event_id: int = 1) -> None:
        self.push(
            "alarm-state-changed",
            locationId=TEST_LOCATION_ID,
            state=state,
            timestamp=TIMESTAMP,
            eventId=event_id,
        )

    def push_device_alarm(self) -> None:
        self.push(
            "device-alarm-triggered",
            type="BURGLARY",
            deviceId=DEVICE_ID,
            locationId=TEST_LOCATION_ID,
        )


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load the integration."""
    homely._rate_limited_until = 0


@pytest.fixture
def server():
    """Replace all connections to Homely."""
    fake = FakeHomely()
    FakeWebSocket.server = fake
    with (
        patch("custom_components.homely.async_get_clientsession", return_value=fake),
        patch(
            "custom_components.homely.config_flow.async_get_clientsession"
        ) as flow_session,
        patch(
            "custom_components.homely.coordinator.HomelyWebSocketClient", FakeWebSocket
        ),
    ):
        flow_session.return_value = fake
        yield fake


class Clock:
    """Moves both the coordinator's clock and Home Assistant's timers."""

    def __init__(self, hass) -> None:
        self.hass = hass
        self.offset = 0.0

    def now(self) -> float:
        return self.hass.loop.time() + self.offset

    async def advance(self, seconds: float, step: float = 310) -> None:
        """Pass time in steps. Each step runs every timer due within it, once.

        A timer counts from when it was set, not from the previous step, so the
        step must be longer than the delays that should run (at most 5 minutes).
        """
        while seconds > 0:
            current = min(step, seconds)
            seconds -= current
            self.offset += current
            async_fire_time_changed(
                self.hass, dt_util.utcnow() + timedelta(seconds=current)
            )
            await self.hass.async_block_till_done(wait_background_tasks=False)
            for _ in range(5):
                await asyncio.sleep(0)


@pytest.fixture
def clock(hass):
    """Control the time used to decide whether data is stale."""
    clock = Clock(hass)
    with patch.object(HomelyDataUpdateCoordinator, "_now", lambda _self: clock.now()):
        yield clock


async def wait(hass, clock, seconds: float) -> None:
    """Let the time pass in one jump, so each due timer runs once."""
    await clock.advance(seconds, step=seconds)


@pytest.fixture
async def entry(hass, mock_config_entry, server, clock):
    """Set up the integration."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    yield mock_config_entry
    if mock_config_entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(mock_config_entry.entry_id)
        await hass.async_block_till_done()


def entity_id(hass, unique_id: str) -> str:
    from homeassistant.helpers import entity_registry as er

    return next(
        e.entity_id
        for e in er.async_get(hass).entities.values()
        if e.unique_id == unique_id
    )


def state(hass, unique_id: str) -> str:
    return hass.states.get(entity_id(hass, unique_id)).state


def home_calls(server) -> int:
    return server.calls[f"/home/{TEST_LOCATION_ID}"]


async def panel_action(hass, action: str, **data) -> None:
    await hass.services.async_call(
        "alarm_control_panel",
        action,
        {"entity_id": entity_id(hass, ALARM_PANEL), **data},
        blocking=True,
    )


class TestPolling:
    async def test_polls_slowly_while_websocket_is_up(self, hass, entry, server, clock):
        before = home_calls(server)
        await wait(hass, clock, FALLBACK_SCAN_INTERVAL + 5)
        assert home_calls(server) == before
        await wait(hass, clock, WS_ACTIVE_SCAN_INTERVAL + 5)
        assert home_calls(server) == before + 1

    async def test_events_do_not_postpone_the_poll(self, hass, entry, server):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        timer = coordinator._unsub_refresh
        assert timer is not None
        server.socket.push_alarm_state("ARMED_AWAY")
        assert state(hass, ALARM_PANEL) == "armed_away"
        assert coordinator._unsub_refresh is timer

    async def test_polls_often_when_websocket_is_down(self, hass, entry, server, clock):
        with patch.object(
            FakeWebSocket, "connect", side_effect=HomelyWebSocketError("down")
        ):
            server.socket.drop()
            await asyncio.sleep(0)
            before = home_calls(server)
            server.alarm_state = "ARMED_NIGHT"
            await wait(hass, clock, FALLBACK_SCAN_INTERVAL + 5)
            assert home_calls(server) == before + 1
            assert state(hass, ALARM_PANEL) == "armed_night"

    async def test_unload_stops_everything(self, hass, entry, server, clock):
        socket = server.socket
        assert await hass.config_entries.async_unload(entry.entry_id)
        before = server.calls.total()
        await wait(hass, clock, WS_ACTIVE_SCAN_INTERVAL * 2)
        assert server.calls.total() == before
        assert not socket.connected


class TestOutage:
    async def test_reconnects_after_a_long_outage(self, hass, entry, server, clock):
        """The access token expires meanwhile, so the login fails too."""
        coordinator = hass.data[DOMAIN][entry.entry_id]
        server.offline = True
        coordinator.api._auth.expires_at = dt_util.utcnow() - timedelta(minutes=1)
        server.socket.drop()
        await clock.advance(60 * 60)
        assert len(server.sockets) == 1
        assert state(hass, ALARM_PANEL) == STATE_UNAVAILABLE

        # Changed while we could not hear about it
        server.alarm_state = "ARMED_AWAY"
        server.offline = False
        await clock.advance(6 * 60)
        assert len(server.sockets) == 2
        assert server.socket.connected
        assert state(hass, ALARM_PANEL) == "armed_away"

    async def test_short_outage_keeps_the_last_state(self, hass, entry, server, clock):
        server.offline = True
        server.socket.drop()
        await clock.advance(STALE_DATA_TIMEOUT / 2)
        assert state(hass, ALARM_PANEL) == "disarmed"

    async def test_live_websocket_keeps_state_when_rest_is_down(
        self, hass, entry, server, clock
    ):
        server.offline = True
        await clock.advance(WS_ACTIVE_SCAN_INTERVAL + STALE_DATA_TIMEOUT * 2)
        assert state(hass, ALARM_PANEL) == "disarmed"
        server.socket.push_alarm_state("BREACHED")
        assert state(hass, ALARM_PANEL) == "triggered"

    async def test_fetches_state_after_reconnect(self, hass, entry, server, clock):
        server.socket.drop()
        await asyncio.sleep(0)
        server.alarm_state = "ARMED_NIGHT"
        await clock.advance(45)
        assert len(server.sockets) == 2
        assert state(hass, ALARM_PANEL) == "armed_night"

    async def test_event_during_fetch_wins_over_older_response(
        self, hass, entry, server
    ):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        # The event arrives after Homely made the (still disarmed) response
        server.on_home = lambda: server.socket.push_alarm_state("BREACHED")
        await coordinator.async_refresh()
        assert state(hass, ALARM_PANEL) == "triggered"

    async def test_failing_alarm_state_call_keeps_state_for_a_while(
        self, hass, entry, server, clock
    ):
        path = f"/alarm/state/{TEST_LOCATION_ID}"
        server.overrides[path] = create_mock_response(500)
        with patch.object(
            FakeWebSocket, "connect", side_effect=HomelyWebSocketError("down")
        ):
            server.socket.drop()
            await clock.advance(STALE_DATA_TIMEOUT / 2)
            assert state(hass, ALARM_PANEL) == "disarmed"
            await clock.advance(STALE_DATA_TIMEOUT)
            assert state(hass, ALARM_PANEL) == STATE_UNKNOWN

    async def test_rate_limit_pauses_polling(self, hass, entry, server, clock):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        path = f"/home/{TEST_LOCATION_ID}"
        server.overrides[path] = create_mock_response(429, {"retryAfter": 60})
        await coordinator.async_refresh()
        before = home_calls(server)
        await clock.advance(5 * 60)
        assert home_calls(server) == before
        assert state(hass, ALARM_PANEL) == "disarmed"

        server.overrides.clear()
        await clock.advance(10 * 60)
        assert home_calls(server) > before
        assert coordinator.last_update_success

    async def test_disconnect_of_replaced_socket_is_ignored(self, hass, entry, server):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        old = server.socket
        await coordinator.start_websocket(TEST_LOCATION_ID)
        old._handle_event("disconnect")
        assert server.socket is not old
        assert coordinator._ws_active[TEST_LOCATION_ID] is True
        assert not coordinator._reconnect_tasks


class TestDeviceAlarms:
    async def test_repeated_alarm_fires_after_a_fetch(self, hass, entry, server):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        server.socket.push_device_alarm()
        first = state(hass, DEVICE_ALARM)
        assert first != STATE_UNKNOWN

        await coordinator.async_refresh()
        assert state(hass, DEVICE_ALARM) == first

        await asyncio.sleep(0.002)  # the state is a timestamp in milliseconds
        server.socket.push_device_alarm()
        assert state(hass, DEVICE_ALARM) != first

    async def test_alarm_during_fetch_fires_once(self, hass, entry, server):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        server.on_home = server.socket.push_device_alarm
        await coordinator.async_refresh()
        home = coordinator.get_home_state(TEST_LOCATION_ID)
        assert home.last_device_alarm_triggered_seq == 1
        assert state(hass, DEVICE_ALARM) != STATE_UNKNOWN

    async def test_malformed_alarm_event_warns_and_fetches(
        self, hass, entry, server, clock, caplog
    ):
        server.alarm_state = "BREACHED"
        server.socket.push(
            "alarm-state-changed", locationId="secret-value", state="BREACHED"
        )
        await clock.advance(15)
        assert "alarm-state-changed" in caplog.text
        assert "secret-value" not in caplog.text
        assert state(hass, ALARM_PANEL) == "triggered"

    async def test_empty_smoke_value_is_unknown(self, hass, entry, server):
        smoke = f"{DEVICE_ID}_smoke"
        assert state(hass, smoke) == "off"
        server.smoke = None
        await hass.data[DOMAIN][entry.entry_id].async_refresh()
        assert state(hass, smoke) == STATE_UNKNOWN


class TestCommands:
    async def test_wrong_pin_raises_and_shows_attempts(self, hass, entry, server):
        server.overrides["/alarm/disarm"] = create_mock_response(
            400, {"code": 1, "details": {"remainingPinAttempts": 3}, "status": 400}
        )
        with pytest.raises(ServiceValidationError) as err:
            await panel_action(hass, "alarm_disarm", code=PIN)
        assert err.value.translation_key == "wrong_pin"
        assert err.value.translation_placeholders == {"attempts": "3"}
        assert state(hass, f"{TEST_LOCATION_ID}_remaining_pin_attempts") == "3"

    async def test_missing_pin_raises_without_calling_homely(self, hass, entry, server):
        with pytest.raises(ServiceValidationError):
            await panel_action(hass, "alarm_disarm")
        assert server.calls["/alarm/disarm"] == 0

    @pytest.mark.parametrize(
        "action", ["alarm_arm_away", "alarm_arm_home", "alarm_arm_night"]
    )
    async def test_failed_arm_raises(self, hass, entry, server, action):
        server.overrides["/alarm/arm"] = create_mock_response(500)
        with pytest.raises(HomeAssistantError) as err:
            await panel_action(hass, action)
        assert err.value.translation_key == "arm_failed"

    async def test_disarm_without_connection_raises(self, hass, entry, server):
        server.offline = True
        with pytest.raises(HomeAssistantError) as err:
            await panel_action(hass, "alarm_disarm", code=PIN)
        assert err.value.translation_key == "disarm_failed"

    async def test_successful_arm(self, hass, entry, server):
        await panel_action(hass, "alarm_arm_away")
        assert server.calls["/alarm/arm"] == 1

    async def test_arm_fetches_state_when_websocket_is_down(
        self, hass, entry, server, clock
    ):
        server.socket.drop()
        await asyncio.sleep(0)
        server.alarm_state = "ARMED_AWAY"
        await panel_action(hass, "alarm_arm_away")
        await clock.advance(15)
        assert state(hass, ALARM_PANEL) == "armed_away"


def html_response(status: int):
    response = create_mock_response(status)
    response.json.side_effect = ValueError("not JSON")
    return response


class TestSetup:
    @pytest.mark.parametrize(
        "path, response",
        [
            ("/oauth/v2/token", create_mock_response(500, {})),
            ("/oauth/v2/token", html_response(502)),
            ("/oauth/v2/token", html_response(200)),
            ("/oauth/v2/token", create_mock_response(200, {"unexpected": 1})),
            ("/locations", create_mock_response(500, {})),
            ("/locations", html_response(502)),
        ],
    )
    async def test_temporary_errors_are_retried(
        self, hass, mock_config_entry, server, path, response
    ):
        server.overrides[path] = response
        mock_config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
        assert not hass.config_entries.flow.async_progress()

    @pytest.mark.parametrize("status", [400, 401])
    async def test_rejected_password_asks_for_a_new_one(
        self, hass, mock_config_entry, server, status
    ):
        server.overrides["/oauth/v2/token"] = create_mock_response(status, {})
        mock_config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR

        (flow,) = hass.config_entries.flow.async_progress()
        assert flow["context"]["source"] == SOURCE_REAUTH
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"password": "still-wrong"}
        )
        assert result["errors"] == {"base": "invalid_auth"}

        server.overrides.clear()
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"password": "new-password"}
        )
        assert result["reason"] == "reauth_successful"
        await hass.async_block_till_done()
        assert mock_config_entry.data["password"] == "new-password"
        assert mock_config_entry.state is ConfigEntryState.LOADED
        await hass.config_entries.async_unload(mock_config_entry.entry_id)

    async def test_password_rejected_while_running_stops_retrying(
        self, hass, entry, server, clock
    ):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        for path in ("/oauth/v2/token", "/oauth/v2/refresh-token"):
            server.overrides[path] = create_mock_response(401, {})
        coordinator.api._auth.expires_at = dt_util.utcnow() - timedelta(minutes=1)
        server.socket.drop()
        await clock.advance(60 * 60)
        (flow,) = hass.config_entries.flow.async_progress()
        assert flow["context"]["source"] == SOURCE_REAUTH
        # One at setup, then at most one each from the reconnect and the poll
        assert server.calls["/oauth/v2/token"] <= 3

    async def test_starts_when_websocket_is_unavailable(
        self, hass, mock_config_entry, server, clock
    ):
        with patch.object(
            FakeWebSocket, "connect", side_effect=HomelyWebSocketError("down")
        ):
            mock_config_entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        assert state(hass, ALARM_PANEL) == "disarmed"
        await clock.advance(60)
        assert len(server.sockets) == 1
        await hass.config_entries.async_unload(mock_config_entry.entry_id)


class TestTokens:
    async def test_rejected_refresh_token_logs_in_again(self, hass, entry, server):
        coordinator = hass.data[DOMAIN][entry.entry_id]
        server.overrides["/oauth/v2/refresh-token"] = create_mock_response(401, {})
        coordinator.api._auth.expires_at = dt_util.utcnow() - timedelta(minutes=1)
        logins = server.calls["/oauth/v2/token"]
        await coordinator.api.get_locations()
        assert server.calls["/oauth/v2/token"] == logins + 1

    async def test_expired_refresh_token_logs_in_again(self, hass, entry, server):
        api = hass.data[DOMAIN][entry.entry_id].api
        api._auth.expires_at = dt_util.utcnow() - timedelta(minutes=1)
        api._auth.refresh_expires_at = dt_util.utcnow() - timedelta(minutes=1)
        await api.get_locations()
        assert server.calls["/oauth/v2/refresh-token"] == 0
        assert api.is_authenticated

    async def test_parallel_calls_refresh_only_once(self, hass, entry, server):
        api = hass.data[DOMAIN][entry.entry_id].api
        api._auth.expires_at = dt_util.utcnow() - timedelta(minutes=1)
        await asyncio.gather(*(api._get_auth_header() for _ in range(3)))
        assert server.calls["/oauth/v2/refresh-token"] == 1


class TestGatewayDetails:
    async def test_uses_gateway_uuid(self, hass, entry, server):
        assert server.calls[f"/gateways/{GATEWAY_ID}/networks"] == 1
        assert server.calls[f"/gateways/{GATEWAY_ID}/history-log"] == 1
        assert not any(GATEWAY_SERIAL in path for path in server.calls)

    async def test_failed_log_call_is_unknown_not_zero(self, hass, entry, server):
        unread = f"{TEST_LOCATION_ID}_gateway_unread_log"
        assert state(hass, unread) == "0"
        path = f"/gateways/{GATEWAY_ID}/history-log"
        server.overrides[path] = create_mock_response(500)
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.gateway_extras_coordinators[TEST_LOCATION_ID].async_refresh()
        assert state(hass, unread) == STATE_UNKNOWN

    async def test_timeout_keeps_values_and_retries_soon(
        self, hass, entry, server, clock
    ):
        unread = f"{TEST_LOCATION_ID}_gateway_unread_log"
        path = f"/gateways/{GATEWAY_ID}/networks"
        extras = hass.data[DOMAIN][entry.entry_id].gateway_extras_coordinators[
            TEST_LOCATION_ID
        ]
        server.offline = True
        await extras.async_refresh()
        assert state(hass, unread) == "0"
        assert extras.update_interval == timedelta(minutes=5)

        server.offline = False
        calls = server.calls[path]
        await clock.advance(310)
        assert server.calls[path] == calls + 1
        assert extras.update_interval == timedelta(hours=1)

    async def test_old_values_are_not_kept_forever(self, hass, entry, server):
        extras = hass.data[DOMAIN][entry.entry_id].gateway_extras_coordinators[
            TEST_LOCATION_ID
        ]
        server.offline = True
        extras._last_fetched -= 3 * 60 * 60
        await extras.async_refresh()
        assert state(hass, f"{TEST_LOCATION_ID}_gateway_unread_log") == (
            STATE_UNAVAILABLE
        )
        # The button is the way to try again, so it must still work
        refresh = f"{TEST_LOCATION_ID}_gateway_extras_refresh"
        assert state(hass, refresh) != STATE_UNAVAILABLE

    async def test_rate_limit_is_not_retried_early(self, hass, entry):
        extras = hass.data[DOMAIN][entry.entry_id].gateway_extras_coordinators[
            TEST_LOCATION_ID
        ]
        with patch.object(
            extras.api,
            "get_gateway_networks",
            side_effect=HomelyRateLimitError("limited", 10),
        ):
            await extras.async_refresh()
        assert extras.last_update_success
        assert extras.update_interval == timedelta(hours=1)


class TestRegistries:
    async def test_devices_are_linked_to_the_gateway(self, hass, entry, caplog):
        devices = {
            identifier[1]: device
            for device in dr.async_entries_for_config_entry(
                dr.async_get(hass), entry.entry_id
            )
            for identifier in device.identifiers
        }
        assert devices[DEVICE_ID].via_device_id == devices[TEST_LOCATION_ID].id
        assert "via_device" not in caplog.text

    @pytest.mark.parametrize(("minor_version", "removed"), [(1, True), (2, False)])
    async def test_leftover_entities_are_removed_once(
        self, hass, mock_config_entry, server, clock, minor_version, removed
    ):
        mock_config_entry.add_to_hass(hass)
        hass.config_entries.async_update_entry(
            mock_config_entry, minor_version=minor_version
        )
        registry = er.async_get(hass)
        leftover = registry.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            f"{DEVICE_ID}_battery_defect",
            config_entry=mock_config_entry,
        )
        in_use = registry.async_get_or_create(
            "event",
            DOMAIN,
            f"{DEVICE_ID}_alarm_trigger",
            config_entry=mock_config_entry,
        )
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

        assert (registry.async_get(leftover.entity_id) is None) is removed
        assert registry.async_get(in_use.entity_id) is not None
        assert mock_config_entry.minor_version == 2
        await hass.config_entries.async_unload(mock_config_entry.entry_id)
        await hass.async_block_till_done()
