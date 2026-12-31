"""Zone target temperature and deadband."""
from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import (
    CONF_SHOULDER_MODE,
    CONF_SHOULDER_MONTHS,
    CONF_SUMMER_MODE,
    CONF_SUMMER_MONTHS,
    CONF_WINTER_MODE,
    CONF_WINTER_MONTHS,
    DEFAULT_SHOULDER_MONTHS,
    DEFAULT_SUMMER_MONTHS,
    DEFAULT_WINTER_MONTHS,
    DOMAIN,
)
from .controllers import ZoneController
from .entity import AirconEntity
from .logic import months_from_options


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    ctrl = hass.data[DOMAIN][entry.entry_id]
    if isinstance(ctrl, ZoneController):
        async_add_entities([TargetNumber(ctrl), DeadbandNumber(ctrl), SummerTargetNumber(ctrl), WinterTargetNumber(ctrl), ShoulderTargetNumber(ctrl)])


class _ZoneNumber(AirconEntity, NumberEntity, RestoreEntity):
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    attr_name = ""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last and last.state not in ("unknown", "unavailable"):
            try:
                setattr(self.ctrl, self.attr_name, float(last.state))
            except ValueError:
                pass

    @property
    def native_value(self) -> float:
        return getattr(self.ctrl, self.attr_name)


class TargetNumber(_ZoneNumber):
    _attr_native_min_value = 10
    _attr_native_max_value = 32
    _attr_native_step = 1
    attr_name = "target"

    def __init__(self, ctrl: ZoneController) -> None:
        super().__init__(ctrl, "number", "target")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Whole degrees only: round any older saved half-degree value.
        self.ctrl.target = float(round(self.ctrl.target))

    async def async_set_native_value(self, value: float) -> None:
        await self.ctrl.async_set_target(float(round(value)))


class DeadbandNumber(_ZoneNumber):
    _attr_native_min_value = 1
    _attr_native_max_value = 4
    _attr_native_step = 1
    _attr_entity_category = EntityCategory.CONFIG
    attr_name = "deadband"

    def __init__(self, ctrl: ZoneController) -> None:
        super().__init__(ctrl, "number", "deadband")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Whole degrees only: round any older fractional saved value.
        self.ctrl.deadband = float(max(1, round(self.ctrl.deadband)))

    async def async_set_native_value(self, value: float) -> None:
        await self.ctrl.async_set_deadband(float(max(1, round(value))))


class SummerTargetNumber(_ZoneNumber):
    _attr_native_min_value = 10
    _attr_native_max_value = 32
    _attr_native_step = 1
    attr_name = "summer_target"

    def __init__(self, ctrl: ZoneController) -> None:
        super().__init__(ctrl, "number", "summer_target")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.ctrl.summer_target = float(round(self.ctrl.summer_target))

    async def async_set_native_value(self, value: float) -> None:
        await self.ctrl.async_set_summer_target(value)

    @property
    def extra_state_attributes(self) -> dict:
        # lets the card say what this target means (mode + months of the season)
        cfg = self.ctrl.cfg
        return {
            "mode": cfg.get(CONF_SUMMER_MODE) or "cool",
            "months": months_from_options(cfg.get(CONF_SUMMER_MONTHS, DEFAULT_SUMMER_MONTHS)),
        }


class WinterTargetNumber(_ZoneNumber):
    _attr_native_min_value = 10
    _attr_native_max_value = 32
    _attr_native_step = 1
    attr_name = "winter_target"

    def __init__(self, ctrl: ZoneController) -> None:
        super().__init__(ctrl, "number", "winter_target")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.ctrl.winter_target = float(round(self.ctrl.winter_target))

    async def async_set_native_value(self, value: float) -> None:
        await self.ctrl.async_set_winter_target(value)

    @property
    def extra_state_attributes(self) -> dict:
        # lets the card say what this target means (mode + months of the season)
        cfg = self.ctrl.cfg
        return {
            "mode": cfg.get(CONF_WINTER_MODE) or "heat",
            "months": months_from_options(cfg.get(CONF_WINTER_MONTHS, DEFAULT_WINTER_MONTHS)),
        }


class ShoulderTargetNumber(_ZoneNumber):
    _attr_native_min_value = 10
    _attr_native_max_value = 32
    _attr_native_step = 1
    attr_name = "shoulder_target"

    def __init__(self, ctrl: ZoneController) -> None:
        super().__init__(ctrl, "number", "shoulder_target")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.ctrl.shoulder_target = float(round(self.ctrl.shoulder_target))

    async def async_set_native_value(self, value: float) -> None:
        await self.ctrl.async_set_shoulder_target(value)

    @property
    def extra_state_attributes(self) -> dict:
        # lets the card say what this target means (mode + months of the season)
        cfg = self.ctrl.cfg
        return {
            "mode": cfg.get(CONF_SHOULDER_MODE) or "auto",
            "months": months_from_options(cfg.get(CONF_SHOULDER_MONTHS, DEFAULT_SHOULDER_MONTHS)),
        }
