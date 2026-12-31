"""Constants for Home Aircon Driver."""
DOMAIN = "home_aircon_driver"

CONF_KIND = "kind"
KIND_ZONE = "zone"
KIND_GUARD = "guard"

CONF_NAME = "name"
CONF_SLUG = "slug"

# Zone
CONF_TEMP_SENSORS = "temperature_sensors"
CONF_CLIMATES = "climates"
CONF_HEATERS = "heaters"
CONF_COOLERS = "coolers"
CONF_DAMPERS = "dampers"
CONF_SENSOR_MAX_AGE = "sensor_max_age_min"
CONF_SENSOR_TIMEOUTS = "sensor_timeouts"  # {entity_id: minutes}, per-sensor override
CONF_SUMMER_MONTHS = "summer_months"
CONF_WINTER_MONTHS = "winter_months"
CONF_SHOULDER_MONTHS = "shoulder_months"
CONF_SHOULDER_MODE = "shoulder_mode"
DEFAULT_SHOULDER_MONTHS = ["3", "4", "5", "9", "10", "11"]   # spring + autumn
DEFAULT_SHOULDER_TARGET = 22.0
CONF_SUMMER_MODE = "summer_mode"
CONF_WINTER_MODE = "winter_mode"
DEFAULT_SUMMER_MONTHS = ["12", "1", "2"]   # southern hemisphere
DEFAULT_WINTER_MONTHS = ["6", "7", "8"]
DEFAULT_SUMMER_TARGET = 24.0
DEFAULT_WINTER_TARGET = 20.0
CONF_MIN_RUN = "min_run_min"    # compressor protection: shortest run
CONF_MIN_REST = "min_rest_min"  # ...and shortest rest before restarting
DEFAULT_MIN_RUN = 3
DEFAULT_MIN_REST = 3
CONF_HAND_OFF_MIN = "hand_off_min"  # how long a unit switched off by hand is left alone
DEFAULT_HAND_OFF_MIN = 30
CONF_FOLLOW_MANUAL = "follow_manual"  # a unit switched on by hand runs to the target, then stops
CONF_BLIND_RUN = "run_when_blind"  # keep cooling/heating on the unit when sensors are lost
CONF_REFRESH = "poll_quiet_sensors"  # opt-in; see README (can mask a dead sensor)

# Guard
CONF_TANK_SENSORS = "tank_sensors"
CONF_ZONES = "zones"
CONF_WARN = "warn_temp"
CONF_CRITICAL = "critical_temp"
CONF_HYSTERESIS = "hysteresis"
CONF_WARN_SETPOINT = "warn_setpoint"
CONF_CRITICAL_SETPOINT = "critical_setpoint"
CONF_STALE_MIN = "stale_min"
CONF_NOTIFY = "notify_service"

DEFAULT_TARGET = 22.0
DEFAULT_DEADBAND = 1.0
DEFAULT_SENSOR_MAX_AGE = 30
DEFAULT_WARN = 26.0
DEFAULT_CRITICAL = 27.0
DEFAULT_HYSTERESIS = 1.0
DEFAULT_WARN_SETPOINT = 22.0
DEFAULT_CRITICAL_SETPOINT = 18.0
DEFAULT_STALE_MIN = 15

MODES = ["off", "heat", "cool", "auto"]
TICK_SECONDS = 60
