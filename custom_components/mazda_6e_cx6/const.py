"""Constants for the Mazda 6e & CX-6e Home Assistant integration."""

try:  # Home Assistant 2026.4 and later expose the density unit enum.
    from homeassistant.const import UnitOfDensity

    DENSITY_MICROGRAMS_PER_CUBIC_METER = (
        UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
    )
except ImportError:  # Home Assistant 2026.3 only ships the legacy constant.
    from homeassistant.const import (
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER as DENSITY_MICROGRAMS_PER_CUBIC_METER,
    )

DOMAIN = "mazda_6e_cx6"

CONF_EMAIL = "email"
CONF_LOGIN_METHOD = "login_method"
CONF_COUNTRY = "country"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_CAC_TOKEN = "cac_token"
CONF_USER_ID = "user_id"
CONF_VEHICLE_ID = "vehicle_id"
CONF_VEHICLE_IDS = "vehicle_ids"
CONF_PRIVATE_KEY = "private_key"
CONF_PUBLIC_KEY = "public_key"
CONF_CONTROL_PIN = "control_pin"
CONF_STORE_PIN = "store_pin"
CONF_DEVICE_ID = "device_id"
CONF_OS_VERSION = "os_version"
CONF_ENVIRONMENT = "environment"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_ENABLE_API_LOGGING = "enable_api_logging"
CONF_ENABLE_MQTT_CONTROLS = "enable_mqtt_controls"
CONF_LIVE_TELEMETRY = "live_telemetry"
CONF_CLIENT_PROFILE = "client_profile"

CLIENT_PROFILE_REFERENCE = "reference"
CLIENT_PROFILE_APK = "apk"
CLIENT_PROFILES = (CLIENT_PROFILE_REFERENCE, CLIENT_PROFILE_APK)

CONFIG_ENTRY_VERSION = 2

DEFAULT_COUNTRY = "ES"
DEFAULT_NAME = "Mazda 6e & CX-6e"
DEFAULT_SCAN_INTERVAL = 5  # minutes
DEFAULT_SCAN_INTERVAL_SECONDS = DEFAULT_SCAN_INTERVAL * 60
MIN_SCAN_INTERVAL = 1  # minutes
MAX_SCAN_INTERVAL = 60  # minutes
DEFAULT_OS_VERSION = "9"
DEFAULT_ENVIRONMENT = "prod_eu"

# Device Info
MANUFACTURER = "Mazda"
DEFAULT_MODEL = "Mazda 6e / CX-6e"

# Config subentry type of a departure plan and the keys of its data.
SUBENTRY_PLAN = "departure_plan"
PLAN_VEHICLE = "vehicle_id"
PLAN_TIME = "time"
PLAN_WEEKDAYS = "weekdays"
PLAN_TEMPERATURE = "temperature"
PLAN_ENABLED = "enabled"
PLAN_FROST = "frost"
PLAN_FROST_BELOW = "frost_below"
FROST_BELOW_DEFAULT = 3.0
FROST_BELOW_MIN, FROST_BELOW_MAX = -20.0, 15.0
