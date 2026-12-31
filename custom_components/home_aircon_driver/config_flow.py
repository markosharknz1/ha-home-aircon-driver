"""Config flow: one entry per Zone or Tank Guard, all via entity pickers.

Hardware picks live in entry.options (via the OptionsFlow) layered over
entry.data, so a sensor can be swapped later without recreating the entry.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.util import slugify

from .const import (
    CONF_CLIMATES,
    CONF_BLIND_RUN,
    CONF_FOLLOW_MANUAL,
    CONF_HAND_OFF_MIN,
    DEFAULT_HAND_OFF_MIN,
    CONF_MIN_REST,
    CONF_MIN_RUN,
    DEFAULT_MIN_REST,
    DEFAULT_MIN_RUN,
    CONF_SHOULDER_MODE,
    CONF_SHOULDER_MONTHS,
    CONF_SUMMER_MODE,
    CONF_SUMMER_MONTHS,
    CONF_WINTER_MODE,
    CONF_WINTER_MONTHS,
    DEFAULT_SHOULDER_MONTHS,
    DEFAULT_SUMMER_MONTHS,
    DEFAULT_WINTER_MONTHS,
    CONF_COOLERS,
    CONF_DAMPERS,
    CONF_CRITICAL,
    CONF_CRITICAL_SETPOINT,
    CONF_HEATERS,
    CONF_HYSTERESIS,
    CONF_KIND,
    CONF_NAME,
    CONF_NOTIFY,
    CONF_REFRESH,
    CONF_SENSOR_MAX_AGE,
    CONF_SENSOR_TIMEOUTS,
    CONF_SLUG,
    CONF_STALE_MIN,
    CONF_TANK_SENSORS,
    CONF_TEMP_SENSORS,
    CONF_WARN,
    CONF_WARN_SETPOINT,
    CONF_ZONES,
    DEFAULT_CRITICAL,
    DEFAULT_CRITICAL_SETPOINT,
    DEFAULT_HYSTERESIS,
    DEFAULT_SENSOR_MAX_AGE,
    DEFAULT_STALE_MIN,
    DEFAULT_WARN,
    DEFAULT_WARN_SETPOINT,
    DOMAIN,
    KIND_GUARD,
    KIND_ZONE,
)
from .logic import PROGRAM_SLOTS

TEMP_SENSORS = selector.EntitySelector(
    selector.EntitySelectorConfig(domain="sensor", device_class="temperature", multiple=True)
)
CLIMATES = selector.EntitySelector(selector.EntitySelectorConfig(domain="climate", multiple=True))
FANS = selector.EntitySelector(selector.EntitySelectorConfig(domain="fan", multiple=True))
SWITCHES = selector.EntitySelector(selector.EntitySelectorConfig(domain="switch", multiple=True))


def _num(lo: float, hi: float, step: float, unit: str) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=lo, max=hi, step=step, unit_of_measurement=unit, mode=selector.NumberSelectorMode.BOX
        )
    )


def _opt(key: str, d: dict, default: Any = None) -> vol.Optional:
    """Optional field that pre-fills from the current value when present."""
    val = d.get(key, default)
    return vol.Optional(key, description={"suggested_value": val}) if val is not None else vol.Optional(key)


def _zone_schema(d: dict) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_TEMP_SENSORS, default=d.get(CONF_TEMP_SENSORS, [])): TEMP_SENSORS,
            _opt(CONF_CLIMATES, d): CLIMATES,
            _opt(CONF_HEATERS, d): SWITCHES,
            _opt(CONF_COOLERS, d): SWITCHES,
            _opt(CONF_DAMPERS, d): FANS,
            _opt(CONF_NOTIFY, d): selector.TextSelector(),
            vol.Required(
                CONF_SENSOR_MAX_AGE, default=d.get(CONF_SENSOR_MAX_AGE, DEFAULT_SENSOR_MAX_AGE)
            ): _num(5, 1440, 5, "min"),
            vol.Required(CONF_REFRESH, default=d.get(CONF_REFRESH, False)): selector.BooleanSelector(),
            vol.Required(CONF_BLIND_RUN, default=d.get(CONF_BLIND_RUN, True)): selector.BooleanSelector(),
            vol.Required(CONF_FOLLOW_MANUAL, default=d.get(CONF_FOLLOW_MANUAL, False)): selector.BooleanSelector(),
            vol.Required(CONF_HAND_OFF_MIN, default=d.get(CONF_HAND_OFF_MIN, DEFAULT_HAND_OFF_MIN)): _num(0, 720, 5, "min"),
            vol.Required(CONF_MIN_RUN, default=d.get(CONF_MIN_RUN, DEFAULT_MIN_RUN)): _num(0, 30, 1, "min"),
            vol.Required(CONF_MIN_REST, default=d.get(CONF_MIN_REST, DEFAULT_MIN_REST)): _num(0, 30, 1, "min"),
        }
    )


def _guard_schema(hass, d: dict) -> vol.Schema:
    zone_opts = [
        selector.SelectOptionDict(value=e.entry_id, label=e.title)
        for e in hass.config_entries.async_entries(DOMAIN)
        if {**e.data, **e.options}.get(CONF_KIND) == KIND_ZONE
    ]
    return vol.Schema(
        {
            vol.Required(CONF_TANK_SENSORS, default=d.get(CONF_TANK_SENSORS, [])): TEMP_SENSORS,
            vol.Required(CONF_ZONES, default=d.get(CONF_ZONES, [])): selector.SelectSelector(
                selector.SelectSelectorConfig(options=zone_opts, multiple=True)
            ),
            vol.Required(CONF_WARN, default=d.get(CONF_WARN, DEFAULT_WARN)): _num(15, 35, 1, "°C"),
            vol.Required(CONF_CRITICAL, default=d.get(CONF_CRITICAL, DEFAULT_CRITICAL)): _num(15, 35, 1, "°C"),
            vol.Required(CONF_WARN_SETPOINT, default=d.get(CONF_WARN_SETPOINT, DEFAULT_WARN_SETPOINT)): _num(
                10, 30, 1, "°C"
            ),
            vol.Required(
                CONF_CRITICAL_SETPOINT, default=d.get(CONF_CRITICAL_SETPOINT, DEFAULT_CRITICAL_SETPOINT)
            ): _num(10, 30, 1, "°C"),
            vol.Required(CONF_HYSTERESIS, default=d.get(CONF_HYSTERESIS, DEFAULT_HYSTERESIS)): _num(
                1, 3, 1, "°C"
            ),
            vol.Required(CONF_STALE_MIN, default=d.get(CONF_STALE_MIN, DEFAULT_STALE_MIN)): _num(
                5, 1440, 5, "min"
            ),
            vol.Required(CONF_REFRESH, default=d.get(CONF_REFRESH, False)): selector.BooleanSelector(),
            _opt(CONF_NOTIFY, d): selector.TextSelector(),
        }
    )


MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
HW_KEYS = {
    CONF_TEMP_SENSORS, CONF_CLIMATES, CONF_HEATERS, CONF_COOLERS, CONF_DAMPERS, CONF_SENSOR_MAX_AGE, CONF_REFRESH, CONF_BLIND_RUN, CONF_FOLLOW_MANUAL, CONF_HAND_OFF_MIN, CONF_MIN_RUN, CONF_MIN_REST,
    CONF_TANK_SENSORS, CONF_ZONES, CONF_WARN, CONF_CRITICAL, CONF_WARN_SETPOINT,
    CONF_CRITICAL_SETPOINT, CONF_HYSTERESIS, CONF_STALE_MIN, CONF_NOTIFY,
}
PROGRAM_KEYS = {
    f"program{i}_{f}" for i in range(1, PROGRAM_SLOTS + 1) for f in ("schedule", "mode", "target", "months")
}


def _programs_schema(d: dict) -> vol.Schema:
    fields: dict = {}
    for i in range(1, PROGRAM_SLOTS + 1):
        fields[_opt(f"program{i}_schedule", d)] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain="schedule")
        )
        fields[vol.Optional(f"program{i}_mode", default=d.get(f"program{i}_mode", "heat"))] = (
            selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["heat", "cool", "auto"], mode=selector.SelectSelectorMode.DROPDOWN
                )
            )
        )
        fields[vol.Optional(f"program{i}_target", default=d.get(f"program{i}_target", 21.0))] = _num(
            10, 32, 1, "°C"
        )
        fields[_opt(f"program{i}_months", d)] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[selector.SelectOptionDict(value=str(n + 1), label=m) for n, m in enumerate(MONTH_NAMES)],
                multiple=True,
            )
        )
    return vol.Schema(fields)


SEASON_KEYS = {
    CONF_SUMMER_MONTHS, CONF_WINTER_MONTHS, CONF_SHOULDER_MONTHS,
    CONF_SUMMER_MODE, CONF_WINTER_MODE, CONF_SHOULDER_MODE,
}


def _seasons_schema(d: dict) -> vol.Schema:
    months = [selector.SelectOptionDict(value=str(n + 1), label=m) for n, m in enumerate(MONTH_NAMES)]
    month_sel = selector.SelectSelector(selector.SelectSelectorConfig(options=months, multiple=True))
    mode_sel = selector.SelectSelector(
        selector.SelectSelectorConfig(options=["cool", "heat", "auto"], mode=selector.SelectSelectorMode.DROPDOWN)
    )
    return vol.Schema(
        {
            vol.Required(CONF_SUMMER_MONTHS, default=d.get(CONF_SUMMER_MONTHS, DEFAULT_SUMMER_MONTHS)): month_sel,
            vol.Required(CONF_SUMMER_MODE, default=d.get(CONF_SUMMER_MODE, "cool")): mode_sel,
            vol.Required(CONF_WINTER_MONTHS, default=d.get(CONF_WINTER_MONTHS, DEFAULT_WINTER_MONTHS)): month_sel,
            vol.Required(CONF_WINTER_MODE, default=d.get(CONF_WINTER_MODE, "heat")): mode_sel,
            vol.Required(CONF_SHOULDER_MONTHS, default=d.get(CONF_SHOULDER_MONTHS, DEFAULT_SHOULDER_MONTHS)): month_sel,
            vol.Required(CONF_SHOULDER_MODE, default=d.get(CONF_SHOULDER_MODE, "auto")): mode_sel,
        }
    )


def _own_climates(hass, entity_ids) -> list[str]:
    """Picked climate entities that are Home Aircon Driver thermostats; using
    one as an output would make a zone command itself."""
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    bad = []
    for eid in entity_ids or []:
        ent = reg.async_get(eid)
        if ent is not None and ent.platform == DOMAIN:
            bad.append(eid)
    return bad


def _guard_errors(user_input: dict) -> dict[str, str]:
    errors: dict[str, str] = {}
    if float(user_input[CONF_CRITICAL]) <= float(user_input[CONF_WARN]):
        errors[CONF_CRITICAL] = "critical_below_warn"
    if not user_input.get(CONF_TANK_SENSORS):
        errors[CONF_TANK_SENSORS] = "need_sensor"
    return errors


class HomeAirconDriverConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._name = ""
        self._slug = ""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["zone", "guard"])

    async def _name_step(self, step_id: str, kind: str, user_input: dict[str, Any] | None):
        errors: dict[str, str] = {}
        if user_input is not None:
            slug = slugify(user_input[CONF_NAME])
            existing = {
                {**e.data, **e.options}.get(CONF_SLUG) for e in self._async_current_entries()
            }
            if not slug:
                errors[CONF_NAME] = "bad_name"
            elif slug in existing:
                errors[CONF_NAME] = "name_exists"
            else:
                self._name, self._slug = user_input[CONF_NAME], slug
                return await (self.async_step_zone_hw() if kind == KIND_ZONE else self.async_step_guard_hw())
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Required(CONF_NAME): str}),
            errors=errors,
        )

    async def async_step_zone(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._name_step("zone", KIND_ZONE, user_input)

    async def async_step_guard(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._name_step("guard", KIND_GUARD, user_input)

    async def async_step_zone_hw(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(CONF_TEMP_SENSORS):
                errors[CONF_TEMP_SENSORS] = "need_sensor"
            elif _own_climates(self.hass, user_input.get(CONF_CLIMATES)):
                errors[CONF_CLIMATES] = "own_thermostat"
            elif not any(user_input.get(k) for k in (CONF_CLIMATES, CONF_HEATERS, CONF_COOLERS)):
                errors["base"] = "need_output"
            else:
                return self.async_create_entry(
                    title=self._name,
                    data={CONF_KIND: KIND_ZONE, CONF_NAME: self._name, CONF_SLUG: self._slug},
                    options=user_input,
                )
        return self.async_show_form(
            step_id="zone_hw", data_schema=_zone_schema(user_input or {}), errors=errors
        )

    async def async_step_guard_hw(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _guard_errors(user_input)
            if not errors:
                return self.async_create_entry(
                    title=self._name,
                    data={CONF_KIND: KIND_GUARD, CONF_NAME: self._name, CONF_SLUG: self._slug},
                    options=user_input,
                )
        return self.async_show_form(
            step_id="guard_hw", data_schema=_guard_schema(self.hass, user_input or {}), errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HomeAirconDriverOptionsFlow()


class HomeAirconDriverOptionsFlow(OptionsFlow):
    """Rewire sensors/outputs/thresholds later; zones also get a Programs step.

    Options are merged per step so editing hardware never wipes programs
    (and vice versa)."""

    def _current(self) -> dict:
        return {**self.config_entry.data, **self.config_entry.options}

    def _save(self, user_input: dict, owned: set[str]) -> ConfigFlowResult:
        kept = {k: v for k, v in self.config_entry.options.items() if k not in owned}
        return self.async_create_entry(data={**kept, **user_input})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._current().get(CONF_KIND) == KIND_GUARD:
            return self.async_show_menu(step_id="init", menu_options=["hardware", "timeouts"])
        return self.async_show_menu(step_id="init", menu_options=["hardware", "programs", "seasons", "timeouts"])

    async def async_step_hardware(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = self._current()
        is_guard = current.get(CONF_KIND) == KIND_GUARD
        errors: dict[str, str] = {}
        if user_input is not None:
            if is_guard:
                errors = _guard_errors(user_input)
            elif not user_input.get(CONF_TEMP_SENSORS):
                errors[CONF_TEMP_SENSORS] = "need_sensor"
            elif _own_climates(self.hass, user_input.get(CONF_CLIMATES)):
                errors[CONF_CLIMATES] = "own_thermostat"
            elif not any(user_input.get(k) for k in (CONF_CLIMATES, CONF_HEATERS, CONF_COOLERS)):
                errors["base"] = "need_output"
            if not errors:
                return self._save(user_input, HW_KEYS)
        schema = _guard_schema(self.hass, current) if is_guard else _zone_schema(current)
        return self.async_show_form(step_id="hardware", data_schema=schema, errors=errors)

    async def async_step_seasons(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._save(user_input, SEASON_KEYS)
        return self.async_show_form(step_id="seasons", data_schema=_seasons_schema(self._current()))

    async def async_step_programs(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._save(user_input, PROGRAM_KEYS)
        return self.async_show_form(step_id="programs", data_schema=_programs_schema(self._current()))

    async def async_step_timeouts(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Per-sensor 'treat as silent after' limits. A Zigbee sensor may report
        every few minutes, a cloud or polled one only every few hours."""
        cur = self._current()
        ids = list(cur.get(CONF_TANK_SENSORS if cur.get(CONF_KIND) == KIND_GUARD else CONF_TEMP_SENSORS, []))
        default = (
            cur.get(CONF_STALE_MIN, DEFAULT_STALE_MIN)
            if cur.get(CONF_KIND) == KIND_GUARD
            else cur.get(CONF_SENSOR_MAX_AGE, DEFAULT_SENSOR_MAX_AGE)
        )
        own = cur.get(CONF_SENSOR_TIMEOUTS) or {}
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **self.config_entry.options,
                    CONF_SENSOR_TIMEOUTS: {k: float(v) for k, v in user_input.items()},
                }
            )
        schema = vol.Schema(
            {vol.Required(e, default=own.get(e, default)): _num(1, 1440, 1, "min") for e in ids}
        )
        return self.async_show_form(
            step_id="timeouts",
            data_schema=schema,
            description_placeholders={"default": str(int(default))},
        )
