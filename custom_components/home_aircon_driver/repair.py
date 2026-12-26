"""Keeping entity references working.

The config entries store entity_id strings. Home Assistant does not rewrite
those when an entity is renamed, so we follow renames ourselves, and offer a
`replace_entity` service (used by the card's Replace button) for a unit or
sensor that has been removed and re-added under a new id.
"""
from __future__ import annotations

import logging

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from .const import DOMAIN
from .logic import replace_in_options

_LOGGER = logging.getLogger(__name__)


def _registry(hass: HomeAssistant):
    return er.async_get(hass)


@callback
def async_swap_references(hass: HomeAssistant, old: str, new: str) -> int:
    """Swap `old` for `new` in every zone and guard. Returns entries changed.
    Each changed entry reloads through its update listener."""
    changed = 0
    for entry in hass.config_entries.async_entries(DOMAIN):
        options = replace_in_options(dict(entry.options), old, new)
        if options is None:
            continue
        if old in entry.options.get("dampers", []):
            _remove_damper_switch(hass, entry.entry_id, old)
        hass.config_entries.async_update_entry(entry, options=options)
        changed += 1
    return changed


@callback
def _remove_damper_switch(hass: HomeAssistant, entry_id: str, fan_id: str) -> None:
    """The damper switch is named after the fan; drop the old one so it does
    not linger as unavailable."""
    reg = _registry(hass)
    unique = f"{entry_id}_damper_{slugify(fan_id.split('.', 1)[1])}"
    eid = reg.async_get_entity_id("switch", DOMAIN, unique)
    if eid:
        reg.async_remove(eid)


@callback
def async_replace_entity(hass: HomeAssistant, old: str, new: str) -> int:
    """Validated replacement for the service and the card."""
    if old.split(".", 1)[0] != new.split(".", 1)[0]:
        raise HomeAssistantError(f"{new} is not the same kind of entity as {old}")
    ent = _registry(hass).async_get(new)
    if ent is not None and ent.platform == DOMAIN:
        raise HomeAssistantError(f"{new} belongs to Home Aircon Driver; pick the real device")
    if ent is None and hass.states.get(new) is None:
        raise HomeAssistantError(f"{new} does not exist")
    changed = async_swap_references(hass, old, new)
    if not changed:
        raise HomeAssistantError(f"No zone or guard uses {old}")
    return changed


@callback
def async_handle_registry_update(hass: HomeAssistant, event: Event) -> None:
    """Follow an entity_id rename."""
    data = event.data
    old = data.get("old_entity_id")
    if data.get("action") != "update" or not old:
        return
    changed = async_swap_references(hass, old, data["entity_id"])
    if changed:
        _LOGGER.info("Followed rename %s -> %s in %d entries", old, data["entity_id"], changed)


@callback
def async_listen_renames(hass: HomeAssistant) -> None:
    """Register once for the lifetime of Home Assistant."""
    if hass.data.get("home_aircon_driver_rename_listener"):
        return

    @callback
    def _on_update(event: Event) -> None:
        async_handle_registry_update(hass, event)

    hass.data["home_aircon_driver_rename_listener"] = hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED, _on_update
    )
