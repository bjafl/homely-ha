"""DataUpdateCoordinator for our integration."""

import asyncio
import logging
from datetime import timedelta
from typing import TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    FALLBACK_SCAN_INTERVAL,
    GATEWAY_EXTRAS_RETRY_INTERVAL,
    GATEWAY_EXTRAS_SCAN_INTERVAL,
    GATEWAY_EXTRAS_STALE_TIMEOUT,
    RATE_LIMIT_BACKOFF_FACTOR,
    RATE_LIMIT_MIN_BACKOFF,
    STALE_DATA_TIMEOUT,
    WS_ACTIVE_SCAN_INTERVAL,
)
from .exceptions import (
    HomelyAuthInvalidError,
    HomelyError,
    HomelyRateLimitError,
    HomelyWebSocketError,
)
from .homely_api import (
    HomelyApi,
    HomelyHomeState,
    HomelyWebSocketClient,
)
from .models import (
    Device,
    GatewayLogEntry,
    GatewayNetworks,
    Location,
    WsAlarmChangeEvent,
    WsDeviceChangeEvent,
    WsEvent,
    WsEventType,
    WsEventUnknown,
    count_unread_log_entries,
)

_LOGGER = logging.getLogger(__name__)


class GatewayExtrasData(TypedDict):
    """Data returned by GatewayExtrasCoordinator."""

    networks: GatewayNetworks | None
    log_entries: list[GatewayLogEntry] | None
    unread_count: int | None


class GatewayExtrasCoordinator(DataUpdateCoordinator[GatewayExtrasData]):
    """Slow-poll coordinator that fetches gateway networks + history-log once per hour."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: HomelyApi,
        gateway_id: str,
        location_id: str,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator. `gateway_id` is the gateway UUID."""
        self.api = api
        self.gateway_id = gateway_id
        self.location_id = location_id
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} gateway extras ({location_id})",
            update_interval=timedelta(seconds=GATEWAY_EXTRAS_SCAN_INTERVAL),
        )
        # When the details were last fetched (event loop time)
        self._last_fetched: float | None = None

    @staticmethod
    def _now() -> float:
        return asyncio.get_event_loop().time()

    async def _async_update_data(self) -> GatewayExtrasData:
        try:
            networks = await self.api.get_gateway_networks(self.gateway_id)
            log_entries = await self.api.get_gateway_log(self.gateway_id)
        except HomelyRateLimitError as err:
            # Retrying soon would only prolong the rate limit
            return self._cached_or_fail(
                f"Could not fetch gateway details: {err}",
                GATEWAY_EXTRAS_SCAN_INTERVAL,
                err,
            )
        except HomelyError as err:
            return self._cached_or_fail(
                f"Could not fetch gateway details: {err}",
                GATEWAY_EXTRAS_RETRY_INTERVAL,
                err,
            )
        if networks is None and log_entries is None:
            return self._cached_or_fail(
                "Homely returned no gateway details", GATEWAY_EXTRAS_RETRY_INTERVAL
            )
        self._last_fetched = self._now()
        self.update_interval = timedelta(seconds=GATEWAY_EXTRAS_SCAN_INTERVAL)
        return GatewayExtrasData(
            networks=networks,
            log_entries=log_entries,
            unread_count=(
                count_unread_log_entries(log_entries)
                if log_entries is not None
                else None
            ),
        )

    def _cached_or_fail(
        self, message: str, retry_after: float, err: Exception | None = None
    ) -> GatewayExtrasData:
        """Return the last known details, unless they are too old."""
        self.update_interval = timedelta(seconds=retry_after)
        if (
            self.data
            and self._last_fetched is not None
            and self._now() - self._last_fetched < GATEWAY_EXTRAS_STALE_TIMEOUT
        ):
            _LOGGER.debug("%s, keeping the last known details", message)
            return self.data
        raise UpdateFailed(message) from err


class HomelyDataUpdateCoordinator(DataUpdateCoordinator[dict[str, HomelyHomeState]]):
    """Class to manage fetching data from the Homely API."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: HomelyApi | None = None,
        selected_location_ids: list[str] | None = None,
    ) -> None:
        """Initialize coordinator."""
        self.user: str = entry.data[CONF_USERNAME]
        self.pwd: str = entry.data[CONF_PASSWORD]
        self.selected_location_ids: list[str] = (
            selected_location_ids or []  # or entry.data[CONF_LOCATION] or []
        )
        self._config_entry = entry  # Store reference to config entry

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} ({entry.unique_id})",
            update_interval=timedelta(seconds=FALLBACK_SCAN_INTERVAL),
        )

        # API and WebSocket clients
        if api:
            self.api = api
        else:
            session = async_create_clientsession(hass)
            self.api = HomelyApi(session)
        self._ws_clients: dict[str, HomelyWebSocketClient] = {}
        self._ws_tasks: dict[str, asyncio.Task[None]] = {}
        self._reconnect_tasks: dict[str, asyncio.Task[None]] = {}
        self.gateway_extras_coordinators: dict[str, GatewayExtrasCoordinator] = {}
        self._ws_active: dict[str, bool] = {}
        self._shutting_down: bool = False
        self._last_error_refresh: float = 0
        self._rate_limited_until: float = 0
        # Locations whose full state was fetched over the current WebSocket
        # connection. Only then can pushed events alone keep the state correct.
        self._ws_synced: set[str] = set()
        # When the data was last known to be correct (event loop time)
        self._last_confirmed: float | None = None
        self._alarm_confirmed: dict[str, float] = {}
        # True while REST is failing or incomplete, so we retry at the short interval
        self._rest_degraded: bool = False
        # Events received while a REST fetch is in progress, None when idle
        self._inflight_events: list[tuple[str, WsEvent]] | None = None

    @property
    def available_locations(self) -> list[Location] | None:
        """Return list of available locations."""
        return self.api.locations

    @property
    def rate_limited_until(self) -> float:
        """Return the event loop time until which we are rate limited (0 if not)."""
        return self._rate_limited_until

    def _wanted_interval(self) -> timedelta:
        """Return the polling interval that fits the current connection state."""
        active = sum(
            1 for loc in self.selected_location_ids if self._ws_active.get(loc)
        )
        if self._rest_degraded or not active:
            return timedelta(seconds=FALLBACK_SCAN_INTERVAL)
        if active < len(self.selected_location_ids):
            return timedelta(seconds=FALLBACK_SCAN_INTERVAL * 2)
        return timedelta(seconds=WS_ACTIVE_SCAN_INTERVAL)

    @callback
    def _update_polling(self) -> None:
        """Apply the wanted polling interval, and reschedule if it changed."""
        interval = self._wanted_interval()
        if interval == self.update_interval:
            return
        self.update_interval = interval
        if self._listeners and not self._shutting_down:
            self._schedule_refresh()

    @staticmethod
    def _now() -> float:
        return asyncio.get_event_loop().time()

    def _all_synced(self) -> bool:
        """Return True if live WebSockets keep every location up to date."""
        return bool(self.selected_location_ids) and all(
            loc in self._ws_synced for loc in self.selected_location_ids
        )

    def _recent(self, confirmed_at: float | None) -> bool:
        return (
            confirmed_at is not None and self._now() - confirmed_at < STALE_DATA_TIMEOUT
        )

    @callback
    def get_device_state(
        self, device_id: str, location_id: str | None = None
    ) -> Device | None:
        """Get the state of a device by its ID."""
        if not self.data:
            return None
        if location_id and location_id not in self.data:
            return None
        locations_to_check = [location_id] if location_id else self.data.keys()
        for loc_id in locations_to_check:
            home_state = self.data.get(loc_id)
            if home_state:
                for device in home_state.devices:
                    if str(device.id) == device_id:
                        return device
        return None

    @callback
    def get_home_state(self, location_id: str) -> HomelyHomeState | None:
        """Get the home state for a location."""
        if not self.data:
            return None
        if location_id and location_id not in self.data:
            return None
        return self.data.get(location_id)

    async def ensure_api_initialized(self) -> None:
        """Check if API is initialized, if not, do so."""
        if not self.api.is_authenticated:
            if self.api.is_reauth_token_valid:
                await self.api.get_access_token()
            else:
                await self.api.login(self.user, self.pwd)
        if not self.api.locations:
            await self.api.get_locations()

            # Update config entry with latest available locations
            # if self.api.locations:
            #     location_id_names = await self.api.get_location_id_names()
            #     self.available_locations = location_id_names

    async def _async_update_data(self) -> dict[str, HomelyHomeState]:
        """Update home state via HTTP REST API.

        This fetches the full state for all selected locations, and needs to be
        called before attempting to apply websocket updates.

        It may also need to be called
        when new devices are added or removed, and can be used as a fallback if websockets
        are not working. For now, we call it occasionally to ensure state is valid.
        """
        now = self._now()
        if now < self._rate_limited_until:
            remaining = self._rate_limited_until - now
            return self._cached_or_fail(
                f"Rate limited by Homely API, retry in {remaining:.0f}s"
            )

        new_data: dict[str, HomelyHomeState] = {}
        self._inflight_events = []
        # Remember which connections were up before the fetch started
        ws_clients = dict(self._ws_clients)
        try:
            await self.ensure_api_initialized()

            # Validate that selected locations still exist
            if self.api.locations:
                available_ids = {str(loc.location_id) for loc in self.api.locations}
                valid_selected_ids = [
                    loc_id
                    for loc_id in self.selected_location_ids
                    if loc_id in available_ids
                ]

                if len(valid_selected_ids) != len(self.selected_location_ids):
                    _LOGGER.warning(
                        "Some selected locations no longer exist. "
                        "Valid: %s, Selected: %s",
                        valid_selected_ids,
                        self.selected_location_ids,
                    )
                    self.selected_location_ids = valid_selected_ids

            for loc_id in self.selected_location_ids:
                _LOGGER.debug("Fetching state for location %s", loc_id)
                response = await self.api.get_home(loc_id)
                new_data[loc_id] = HomelyHomeState.from_response(response)

            alarm_states_complete = True
            for loc_id, state in new_data.items():
                if state.alarm_state is None:
                    alarm_states_complete = False
                else:
                    self._alarm_confirmed[loc_id] = self._now()
                    ws_client = ws_clients.get(loc_id)
                    if ws_client and self._ws_clients.get(loc_id) is ws_client:
                        self._ws_synced.add(loc_id)
                self._merge_with_current(loc_id, state)
        except HomelyRateLimitError as err:
            # Homely's actual rate limit window appears to be longer than the
            # reported retry_after, so back off for a multiple of it.
            self._rate_limited_until = self._now() + max(
                RATE_LIMIT_MIN_BACKOFF, err.retry_after * RATE_LIMIT_BACKOFF_FACTOR
            )
            return self._cached_or_fail(f"Rate limited by Homely API: {err}", err)
        except HomelyAuthInvalidError as err:
            # Retrying with a rejected password could lock the account
            raise ConfigEntryAuthFailed("Homely rejected the credentials") from err
        except HomelyError as err:
            return self._cached_or_fail(f"API error during refresh: {err}", err)
        except Exception as err:
            _LOGGER.exception("Unexpected error during refresh")
            return self._cached_or_fail(
                f"Unexpected error communicating with API: {err}", err
            )
        finally:
            self._inflight_events = None

        self._last_confirmed = self._now()
        self._rest_degraded = not alarm_states_complete
        self.update_interval = self._wanted_interval()
        return new_data

    def _cached_or_fail(
        self, message: str, err: Exception | None = None
    ) -> dict[str, HomelyHomeState]:
        """Return cached data while it can be trusted, otherwise fail the update.

        Short outages must not make the entities flicker, but an alarm must not
        show an old state as if it were current either.
        """
        _LOGGER.log(
            logging.DEBUG if self._rest_degraded else logging.WARNING, "%s", message
        )
        self._rest_degraded = True
        self.update_interval = self._wanted_interval()
        if self.data and (self._all_synced() or self._recent(self._last_confirmed)):
            return self.data
        raise UpdateFailed(message) from err

    def _merge_with_current(self, location_id: str, state: HomelyHomeState) -> None:
        """Carry over what a REST response lacks from the current state."""
        previous = self.data.get(location_id) if self.data else None
        if previous is None:
            return
        state.copy_events_from(previous)
        if state.alarm_state is None and (
            location_id in self._ws_synced
            or self._recent(self._alarm_confirmed.get(location_id))
        ):
            # Only the alarm state call failed
            state.alarm_state = previous.alarm_state

        # The response may be older than events that arrived while it was on its
        # way, so apply those again. Device alarms came with copy_events_from().
        for event_location_id, event in self._inflight_events or []:
            if event_location_id != location_id or not isinstance(
                event, WsAlarmChangeEvent | WsDeviceChangeEvent
            ):
                continue
            try:
                state.update_state(event, ignore_missing_states=True)
            except HomelyError as err:
                _LOGGER.debug("Could not reapply WebSocket event: %s", err)

    async def async_reload_selected_locations(
        self, new_location_ids: list[str] | None = None
    ) -> None:
        """Reload the selected locations."""
        _LOGGER.info(
            "Reloading locations from %s to %s",
            self.selected_location_ids,
            new_location_ids,
        )
        if new_location_ids:
            self.selected_location_ids = new_location_ids
        await self._stop_websockets()
        self._shutting_down = False

        for loc_id in self.selected_location_ids:
            try:
                await self.start_websocket(loc_id)
            except HomelyError as err:
                _LOGGER.warning("Failed to start websocket for %s: %s", loc_id, err)
                self._start_reconnect(loc_id)

        # Fetch after connecting, so nothing that happens in between is missed
        await self.async_refresh()

    async def start_websocket(
        self, location_id: str, reconnect_if_exists: bool = True
    ) -> None:
        """Start websocket connection."""
        if self._shutting_down:
            _LOGGER.debug(
                "Skipping WebSocket start for %s — coordinator shutting down",
                location_id,
            )
            return
        await self.ensure_api_initialized()
        old_ws = self._ws_clients.get(location_id)
        if old_ws and old_ws.connected and not reconnect_if_exists:
            _LOGGER.debug("WebSocket for location %s already connected", location_id)
            return
        if old_ws:
            await old_ws.disconnect()

        # Create new WebSocket client
        ws = HomelyWebSocketClient(
            api=self.api,
            location_id=location_id,
            name=f"Homely WS {location_id}",
        )

        try:
            # Register event handlers
            ws.register_event_callback(
                callback=lambda ws_event: self._handle_ws_update(location_id, ws_event),
                event_type="event",
            )
            ws.register_event_callback(
                callback=lambda _: self._handle_ws_disconnect(location_id, ws),
                event_type="disconnect",
            )

            await ws.connect()

            # Store the connected client before launching wait() so the
            # disconnect callback can find it if the connection drops immediately
            self._ws_clients[location_id] = ws
            self._ws_active[location_id] = True
            self._ws_synced.discard(location_id)
            self._update_polling()

            # Start the background message loop, replacing any stale task.
            # Must be a *background* task: wait() never returns, so registering
            # it via async_create_task would make HA's startup phase block on
            # it until the bootstrap timeout ("Setup timed out for bootstrap
            # waiting on HomelyWebSocketClient.wait()"). Background tasks are
            # excluded from that gate; we cancel+await them ourselves in
            # async_shutdown, so nothing leaks at teardown.
            old_task = self._ws_tasks.pop(location_id, None)
            if old_task and not old_task.done():
                old_task.cancel()
            self._ws_tasks[location_id] = self.hass.async_create_background_task(
                ws.wait(), name=f"homely_ws_{location_id}"
            )

            _LOGGER.info("WebSocket connected for location %s", location_id)

        except HomelyWebSocketError as err:
            self._ws_active[location_id] = False
            _LOGGER.debug("WebSocket connection failed: %s", err)
            raise

    @callback
    def _handle_ws_disconnect(
        self, location_id: str, ws: HomelyWebSocketClient | None = None
    ) -> None:
        """Handle websocket disconnection."""
        if self._shutting_down:
            return
        if ws is not None and self._ws_clients.get(location_id) is not ws:
            _LOGGER.debug("Ignoring disconnect from replaced WebSocket")
            return
        _LOGGER.warning("WebSocket disconnected for location %s", location_id)

        # Until now the pushed events kept the data correct
        now = self._now()
        if self._all_synced():
            self._last_confirmed = now
        if location_id in self._ws_synced:
            self._alarm_confirmed[location_id] = now
        self._ws_synced.discard(location_id)

        self._ws_clients.pop(location_id, None)
        self._ws_active[location_id] = False
        self._update_polling()
        self._start_reconnect(location_id)

    @callback
    def _start_reconnect(self, location_id: str) -> None:
        """Start the reconnect loop for a location, replacing any running one."""
        old = self._reconnect_tasks.pop(location_id, None)
        if old and not old.done():
            old.cancel()
        # Background task: it sleeps through the backoff delay (up to 5 min),
        # so it must not block HA startup/shutdown gates - see start_websocket.
        self._reconnect_tasks[location_id] = self.hass.async_create_background_task(
            self._schedule_reconnect(location_id),
            name=f"homely_ws_reconnect_{location_id}",
        )

    @callback
    def _handle_ws_update(self, location_id: str, ws_event: WsEvent | None) -> None:
        """Handle updates from the websocket."""
        _LOGGER.debug("WebSocket update for location %s", location_id)

        if not ws_event:
            _LOGGER.warning("WebSocket update for %s but no event data", location_id)
            return

        if not self.data or location_id not in self.data:
            _LOGGER.warning(
                "WebSocket update for %s but no existing data, triggering refresh",
                location_id,
            )
            self.hass.async_create_task(self.async_request_refresh())
            return
        if isinstance(ws_event, WsEventUnknown):
            self._handle_unparsed_event(ws_event)
            return
        try:
            prev_state = self.data[location_id]
            new_state = HomelyHomeState.from_ws_event(
                prev_state,
                ws_event,
                ignore_unhandled_event_types=True,
                ignore_missing_states=True,
            )
            updated_data = self.data.copy()
            updated_data[location_id] = new_state
            if self._inflight_events is not None:
                self._inflight_events.append((location_id, ws_event))
            if isinstance(ws_event, WsAlarmChangeEvent):
                self._alarm_confirmed[location_id] = self._now()
            # Not async_set_updated_data(): it restarts the polling timer, so
            # frequent events would keep the periodic REST check from ever running.
            self.data = updated_data
            self.async_update_listeners()
        except HomelyError as err:
            _LOGGER.error("Failed to process WebSocket update: %s", err)
            self._request_error_refresh()
        except Exception as err:
            _LOGGER.error(
                "Unexpected error in WebSocket update: %s", err, exc_info=True
            )

    @callback
    def _handle_unparsed_event(self, ws_event: WsEventUnknown) -> None:
        """Fetch the state over REST when a known event type has unknown contents."""
        if ws_event.type == WsEventType.ALARM_STATE_CHANGED:
            # Could be a breach, so never skip this one
            self.hass.async_create_task(self.async_request_refresh())
        elif ws_event.type in set(WsEventType):
            self._request_error_refresh()

    @callback
    def _request_error_refresh(self) -> None:
        """Request a refresh after a bad event, at most once per minute."""
        now = self._now()
        if self._last_error_refresh and now - self._last_error_refresh <= 60:
            _LOGGER.debug("Skipping refresh request - too recent (rate limited)")
            return
        self._last_error_refresh = now
        _LOGGER.info("Triggering data refresh due to WebSocket error")
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def async_set_remaining_pin_attempts(self, location_id: str, attempts: int) -> None:
        """Store the number of PIN attempts reported by a rejected disarm."""
        if (state := self.get_home_state(location_id)) is not None:
            state.remaining_pin_attempts = attempts
            self.async_update_listeners()

    async def async_refresh_after_command(self, location_id: str) -> None:
        """Fetch the new alarm state, unless the WebSocket will push it."""
        if not self._ws_active.get(location_id):
            await self.async_request_refresh()

    async def _schedule_reconnect(self, location_id: str, attempt: int = 1) -> None:
        """Reconnect the WebSocket with exponential backoff, until it succeeds."""
        while True:
            # Exponential backoff: 30s, 60s, 120s, 240s, then every 5 minutes
            delay = min(30 * 2 ** min(attempt - 1, 4), 300)
            _LOGGER.debug(
                "Reconnecting WebSocket for %s in %d seconds (attempt %d)",
                location_id,
                delay,
                attempt,
            )
            await asyncio.sleep(delay)
            if self._shutting_down:
                return

            try:
                await self.start_websocket(location_id, reconnect_if_exists=False)
            except HomelyAuthInvalidError as err:
                _LOGGER.error("Homely rejected the credentials: %s", err)
                self._forget_reconnect_task(location_id)
                self._config_entry.async_start_reauth(self.hass)
                return
            except Exception as err:
                # Anything else must not end the loop, or updates stop for good
                _LOGGER.log(
                    logging.WARNING if attempt == 1 else logging.DEBUG,
                    "WebSocket reconnection failed for %s: %s",
                    location_id,
                    err,
                    exc_info=not isinstance(err, HomelyError),
                )
                attempt += 1
                continue

            self._forget_reconnect_task(location_id)
            _LOGGER.info("WebSocket reconnection successful for %s", location_id)
            # Events were missed while disconnected
            await self.async_request_refresh()
            return

    @callback
    def _forget_reconnect_task(self, location_id: str) -> None:
        """Drop the current task from the registry, unless already replaced."""
        if self._reconnect_tasks.get(location_id) is asyncio.current_task():
            self._reconnect_tasks.pop(location_id, None)

    async def async_shutdown(self) -> None:
        """Clean up resources when coordinator shuts down."""
        await super().async_shutdown()
        await self._stop_websockets()

    async def _stop_websockets(self) -> None:
        """Disconnect all WebSockets and stop their background tasks."""
        self._shutting_down = True
        # Disconnect clients first so wait() finally sees _should_disconnect=True
        for location_id, ws_client in list(self._ws_clients.items()):
            try:
                await ws_client.disconnect()
            except Exception as err:
                _LOGGER.warning(
                    "Error disconnecting WebSocket for %s: %s", location_id, err
                )
        tasks = list(self._ws_tasks.values()) + list(self._reconnect_tasks.values())
        for task in tasks:
            task.cancel()
        # cancel() only *requests* cancellation - without awaiting the tasks here,
        # they keep running until HA's own global shutdown-stage timeout catches
        # them, well after this method (and async_unload_entry, which awaits it)
        # has already returned.
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._ws_tasks.clear()
        self._reconnect_tasks.clear()
        self._ws_clients.clear()
        self._ws_active.clear()
        self._ws_synced.clear()
