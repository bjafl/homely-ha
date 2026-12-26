"""Constants for the Homely integration."""

DOMAIN = "homely"

# All values in seconds.
# Polling interval without a WebSocket. Each poll makes two calls per location.
FALLBACK_SCAN_INTERVAL = 120
# Polling interval while WebSockets push the changes
WS_ACTIVE_SCAN_INTERVAL = 30 * 60
# How long the last known state is shown when it can no longer be confirmed
STALE_DATA_TIMEOUT = 10 * 60
# Gateway details (mobile signal and log), and how soon to retry after a failure
GATEWAY_EXTRAS_SCAN_INTERVAL = 60 * 60
GATEWAY_EXTRAS_RETRY_INTERVAL = 5 * 60
# How long the last known gateway details are shown while fetching them fails
GATEWAY_EXTRAS_STALE_TIMEOUT = 3 * 60 * 60
# Back off for retry_after * factor when rate limited, but at least the minimum
RATE_LIMIT_BACKOFF_FACTOR = 10
RATE_LIMIT_MIN_BACKOFF = 120

CONF_AVAILABLE_LOCATIONS = "available_locations"

STEP_LOCATIONS = "locations"
STEP_PICK_LOCATIONS = "pick_locations"
STEP_USER = "user"


APP_API_CLIENT_ID = "account"
# Extracted from the official Homely app — required for the OAuth2 password-grant flow
APP_API_CLIENT_SECRET = "71fb00d6-ad04-43ca-96f4-fb797259da65"


class HomelyUrls:
    """Homely API URLs."""

    ORIGIN = "api.homely.no"
    BASE = f"https://{ORIGIN}"
    AUTH_LOGIN = f"{BASE}/oauth/v2/token"
    AUTH_REFRESH = f"{BASE}/oauth/v2/refresh-token"
    LOCATIONS = f"{BASE}/locations"
    HOME = f"{BASE}/home"
    ALARM_STATE = f"{BASE}/alarm/state"
    ALARM_ARM = f"{BASE}/alarm/arm"
    ALARM_DISARM = f"{BASE}/alarm/disarm"
    GATEWAYS = f"{BASE}/gateways"
    WEBSOCKET = f"https://{ORIGIN}"


RE_MOTION_SENSOR = r".*\b(motion|pir|PIR|presence)\b.*"
RE_ENTRY_SENSOR = r".*\b(magnet|door|window|entry)\b.*"


class HomelyEntityIcons:
    """Icons for Homely entities."""

    BATTERY_LOW = "mdi:battery-10"
    BATTERY_NOT_LOW = "mdi:battery-90"
    BATTERY_DEFECT = "mdi:battery-remove"
    BATTERY_NOT_DEFECT = "mdi:battery-check"

    ALARM_DISARMED = "mdi:shield-off-outline"
    ALARM_ARMED_HOME = "mdi:shield-home"
    ALARM_ARMED_AWAY = "mdi:shield-lock"
    ALARM_ARMED_NIGHT = "mdi:shield-moon"
    ALARM_TRIGGERED = "mdi:shield-alert"
    ALARM_ARMING = "mdi:shield-sync"
    ALARM_PENDING = "mdi:shield-alert-outline"
    ALARM_UNKNOWN = "mdi:shield-question"

    SIGNAL_HIGH = "mdi:wifi-strength-4"
    SIGNAL_MEDIUM = "mdi:wifi-strength-3"
    SIGNAL_LOW = "mdi:wifi-strength-2"
    SIGNAL_VERY_LOW = "mdi:wifi-strength-1"
    SIGNAL_NONE = "mdi:wifi-strength-off"


class HomelyEntityIdSuffix:
    """Suffixes for Homely entity IDs."""

    BATTERY_LOW = "battery_low"
    BATTERY_DEFECT = "battery_defect"
    ENTRY = "entry"
    FLOOD = "flood"
    MOTION = "motion"
    ALARM = "alarm"
    TEMPERATURE = "temperature"
    ENERGY_CHECK = "energy_check"
