"""Zone and Guard controllers.

A ZoneController owns one area's thermostat loop: it reads the chosen
(accurate) temperature sensors, decides heat/cool/idle with hysteresis and
drives climate entities and/or switches. A GuardController watches tank
water temperature and pushes its level into the zones it protects; a zone
under guard overrides its mode and target and cools hard.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta  # noqa: F401
from typing import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)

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
    DEFAULT_SHOULDER_TARGET,
    DEFAULT_SUMMER_MONTHS,
    DEFAULT_SUMMER_TARGET,
    DEFAULT_WINTER_MONTHS,
    DEFAULT_WINTER_TARGET,
    CONF_COOLERS,
    CONF_CRITICAL,
    CONF_CRITICAL_SETPOINT,
    CONF_DAMPERS,
    CONF_HEATERS,
    CONF_HYSTERESIS,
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
    DEFAULT_DEADBAND,
    DEFAULT_HYSTERESIS,
    DEFAULT_SENSOR_MAX_AGE,
    DEFAULT_STALE_MIN,
    DEFAULT_TARGET,
    DEFAULT_WARN,
    DEFAULT_WARN_SETPOINT,
    DOMAIN,
    TICK_SECONDS,
)
from .logic import (
    ACT_COOL,
    ACT_HEAT,
    ACT_IDLE,
    LEVEL_CRITICAL,
    LEVEL_OK,
    LEVEL_WARN,
    GuardEvaluator,
    GuardResult,
    average_fresh,
    corrected_setpoint,
    decide,
    override_reached,
    explain,
    months_from_options,
    protect_compressor,
    pick_program,
    pick_season,
    programs_from_options,
    PROBLEM_NO_RESPONSE,
    classify_input,
)

_LOGGER = logging.getLogger(__name__)
RESEND_AFTER_S = 300
REFRESH_EVERY_S = 600
FALLBACK_MAX_DEVIATION = 4.0   # a unit reading further than this from the last good sensor reading is not trusted
BLIND_HOLD_S = 3 * 3600        # a silent sensor's last reading keeps deciding until it is this old
FALLBACK_MAX_AGE_S = 6 * 3600  # ...and only for this long after the last good reading
HEALTH_GRACE_S = 120      # unavailable this long before it counts as a dropout (restarts flicker)
NO_RESPONSE_S = 180       # a unit that has not obeyed a command after this long
RENOTIFY_S = 6 * 3600     # remind about a dropout that is still ongoing
SimpleState = type("SimpleState", (), {"state": "off"})()
DEFAULT_OVERRIDE_MINUTES = 180


def cfg_of(entry: ConfigEntry) -> dict:
    """Entry data with options layered on top (options rewire hardware)."""
    return {**entry.data, **entry.options}


def device_siblings(hass: HomeAssistant, entity_id: str) -> list[str]:
    """Other entities on the same device (a Zigbee sensor's humidity, battery...)."""
    try:
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(hass)
        ent = reg.async_get(entity_id)
        if ent is None or not ent.device_id:
            return []
        return [e.entity_id for e in er.async_entries_for_device(reg, ent.device_id) if e.entity_id != entity_id]
    except Exception:  # noqa: BLE001 - no registry (tests) or an odd entry: just use the entity itself
        return []


def radio_last_seen(hass: HomeAssistant, entity_id: str) -> float | None:
    """When the Zigbee radio last heard the sensor's device (ZHA only), or None.

    A battery sensor checks in with the coordinator every few minutes even when
    none of its values change, and ZHA records that time. It is the only real
    proof of life for a sensor in a steady room.
    """
    try:
        from homeassistant.helpers import entity_registry as er

        ent = er.async_get(hass).async_get(entity_id)
        if ent is None or ent.platform != "zha" or not ent.device_id:
            return None
        from homeassistant.components.zha.helpers import async_get_zha_device_proxy

        seen = async_get_zha_device_proxy(hass, ent.device_id).device.last_seen
        return float(seen) if seen else None
    except Exception:  # noqa: BLE001 - not ZHA, ZHA not loaded, or its internals changed
        return None


def last_heard(hass: HomeAssistant, entity_id: str) -> float | None:
    """When the sensor's DEVICE was last heard from (epoch seconds).

    Home Assistant does not refresh an entity whose value has not changed (ZHA
    in particular), so a steady room makes the temperature entity look silent
    while the device is checking in fine. Any other entity on the same device
    updating (humidity, battery, signal) proves the device is alive.
    """
    st = hass.states.get(entity_id)
    if st is None:
        return None
    best = (getattr(st, "last_reported", None) or st.last_updated).timestamp()
    if st.state in ("unavailable", "unknown"):
        return best
    radio = radio_last_seen(hass, entity_id)
    if radio is not None:
        best = max(best, radio)
    for other in device_siblings(hass, entity_id):
        o = hass.states.get(other)
        if o is None or o.state in ("unavailable", "unknown"):
            continue
        best = max(best, (getattr(o, "last_reported", None) or o.last_updated).timestamp())
    return best


def read_sensors(
    hass: HomeAssistant,
    entity_ids: list[str],
    limits_s: dict[str, float] | None = None,
) -> list[tuple]:
    """(value, last_seen, own_limit_seconds) per sensor."""
    out: list[tuple] = []
    for eid in entity_ids:
        limit = (limits_s or {}).get(eid)
        st = hass.states.get(eid)
        if st is None:
            out.append((None, 0.0, limit))
            continue
        try:
            val: float | None = float(st.state)
        except (TypeError, ValueError):
            val = None
        out.append((val, last_heard(hass, eid) or 0.0, limit))
    return out


class _Base:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.cfg = cfg_of(entry)
        self.slug: str = self.cfg[CONF_SLUG]
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        self._last_refresh: dict[str, float] = {}
        # dropout detection
        self.problems: list[dict] = []
        self._first_seen: dict[tuple, float] = {}
        self._notified: dict[tuple, tuple[float, dict]] = {}

    def _limits_s(self, ids: list[str], default_min: float) -> dict[str, float]:
        """Per-sensor 'treat as silent after' (seconds): the sensor's own
        override if set, else the entry default."""
        own = self.cfg.get(CONF_SENSOR_TIMEOUTS) or {}
        return {e: float(own.get(e) or default_min) * 60 for e in ids}

    async def _readings(self, ids: list[str], default_min: float) -> list[tuple]:
        """Readings with per-sensor limits. A sensor that is past half its
        limit is asked to refresh (rate-limited), which helps integrations
        that poll or need a nudge; sleepy Zigbee devices simply ignore it."""
        limits = self._limits_s(ids, default_min)
        readings = read_sensors(self.hass, ids, limits)
        if self.cfg.get(CONF_REFRESH, False):
            now = time.time()
            for eid, (val, seen, limit) in zip(ids, readings):
                st = self.hass.states.get(eid)
                if st is None or st.state == "unavailable":
                    continue
                if now - seen > 0.5 * limit and now - self._last_refresh.get(eid, 0) > REFRESH_EVERY_S:
                    self._last_refresh[eid] = now
                    await self.hass.services.async_call(
                        "homeassistant", "update_entity", {"entity_id": eid}, blocking=False
                    )
        return readings

    # Handlers MUST be coroutine functions (or @callback): HA runs a plain
    # lambda in a worker thread, where hass.async_create_task is refused and
    # the trigger silently never fires.
    async def _on_change(self, _event) -> None:
        await self.async_evaluate()

    async def _on_tick(self, _now) -> None:
        await self.async_evaluate()

    # ---- dropout detection -------------------------------------------------
    def _friendly(self, eid: str) -> str:
        st = self.hass.states.get(eid)
        return (st.attributes.get("friendly_name") if st else None) or eid

    def _input_problems(self, ids: list[str], default_min: float, now: float) -> list[dict]:
        """Sensors that are unavailable, missing, or silent past their limit."""
        out = []
        limits = self._limits_s(ids, default_min)
        for eid in ids:
            st = self.hass.states.get(eid)
            seen = last_heard(self.hass, eid)
            kind = classify_input(None if st is None else st.state, seen, now, limits[eid])
            if kind:
                out.append({"entity": eid, "name": self._friendly(eid), "role": "sensor", "kind": kind,
                            "detail": None if seen is None else int((now - seen) // 60)})
        return out

    def _output_problems(self, ids: list[str], now: float) -> list[dict]:
        out = []
        for eid in ids:
            st = self.hass.states.get(eid)
            kind = classify_input(None if st is None else st.state, None, now, None)
            if kind:
                out.append({"entity": eid, "name": self._friendly(eid), "role": "output",
                            "kind": kind, "detail": None})
        return out

    def _health_candidates(self, now: float) -> list[dict]:
        return []

    async def _safe_health(self) -> None:
        try:
            now = time.time()
            await self._update_health(self._health_candidates(now), now)
        except Exception:  # noqa: BLE001 - monitoring must never break control
            _LOGGER.exception("%s: dropout check failed", self.slug)

    async def _update_health(self, candidates: list[dict], now: float) -> None:
        """Debounce (restarts make entities flicker), publish `problems`, and
        notify once when a dropout is confirmed, on a 6 h reminder, and on recovery."""
        seen_keys = set()
        confirmed: list[dict] = []
        for p in candidates:
            key = (p["entity"], p["kind"])
            seen_keys.add(key)
            first = self._first_seen.setdefault(key, now)
            grace = 0 if p["kind"] in ("silent", "no_response", "cannot_cool") else HEALTH_GRACE_S
            if now - first >= grace:
                p["since"] = first
                confirmed.append(p)
        for key in [k for k in self._first_seen if k not in seen_keys]:
            del self._first_seen[key]
        self.problems = confirmed

        title = self.entry.title
        for p in confirmed:
            key = (p["entity"], p["kind"])
            last = self._notified.get(key)
            if last is None or now - last[0] >= RENOTIFY_S:
                self._notified[key] = (now, p)
                await self._send(f"Dropout: {title}", f"{p['name']} {self._describe(p)}")
        for key in [k for k in self._notified if k not in seen_keys]:
            _, p = self._notified.pop(key)
            await self._send(f"Recovered: {title}", f"{p['name']} is back")

    @staticmethod
    def _describe(p: dict) -> str:
        silent = (
            f"has not reported for {p['detail']} min" if p.get("detail") is not None else "has stopped reporting"
        )
        return {
            "unavailable": "is unavailable",
            "missing": "no longer exists in Home Assistant",
            "silent": silent,
            "no_response": f"did not respond ({p.get('detail')})",
            "cannot_cool": "has no working aircon while the tank water is hot",
        }.get(p["kind"], p["kind"])

    async def _send(self, title: str, message: str) -> None:
        svc = (self.cfg.get(CONF_NOTIFY) or "").strip()
        if not svc or "." not in svc:
            return
        domain, name = svc.split(".", 1)
        try:
            await self.hass.services.async_call(domain, name, {"title": title, "message": message}, blocking=False)
        except Exception:  # noqa: BLE001 - a bad notify target must never break control
            _LOGGER.exception("%s: notification via %s failed", self.slug, svc)

    @callback
    def async_add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    @callback
    def async_shutdown(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()


class ZoneController(_Base):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry)
        self.mode = "off"
        self.programs_enabled = True
        # compressor protection + the plain-English reason shown on the card
        self._started_at: float | None = None
        self._stopped_at: float | None = None
        self.hold: str | None = None
        self.hold_left = 0.0
        self.reason: str | None = None
        self.mode_changed_at: float | None = None
        self.blind = False  # True while running on the unit's own thermostat with no usable sensor
        self.blind_hold = False  # True while a silent sensor's last reading keeps the unit off
        self._last_good: tuple[float, float] | None = None  # (temp, when) from the real sensors
        self._unit_offset: float | None = None  # room sensors minus the unit's own reading, learned while both work
        self.eff_mode = "off"      # mode actually in force (boost > program > manual)
        self.eff_target = DEFAULT_TARGET  # target actually in force
        self.last_error: str | None = None
        self.active_program: dict | None = None
        # Seasons: a summer and a winter target (+ their months/modes in options)
        self.seasons_enabled = False   # off until the user switches it on
        self.summer_target = DEFAULT_SUMMER_TARGET
        self.winter_target = DEFAULT_WINTER_TARGET
        self.shoulder_target = DEFAULT_SHOULDER_TARGET
        self.active_season: dict | None = None
        self.target = DEFAULT_TARGET
        self.deadband = DEFAULT_DEADBAND
        self.action = ACT_IDLE
        self.status = "off"
        self.temperature: float | None = None
        self.temp_source = "none"
        # guard entry_id -> (level, warn_setpoint, critical_setpoint)
        self._guards: dict[str, tuple[int, float, float]] = {}
        self._last_cmd: dict[str, tuple[str, float, float]] = {}
        self._expect: dict[str, tuple[str, float]] = {}  # eid -> (mode asked for, first asked at)
        self.held_off_at: float | None = None  # set when the unit was switched off by hand; left alone for the pause
        self._seen: dict[str, str | None] = {}  # eid -> unit state at the last pass (spots a hand switch)
        # Active one-shot "cool to X" / "heat to X": kind, target, until (epoch s)
        self.override: dict | None = None
        # Ducted systems (e.g. AirTouch): zone-damper fans + their on/off
        # switches. fan entity_id -> enabled by the user (default open).
        self.damper_enabled: dict[str, bool] = {}
        self.damper_switches: dict[str, str] = {}

    @property
    def programs(self) -> list[dict]:
        return programs_from_options(self.cfg)

    async def async_set_programs_enabled(self, on: bool) -> None:
        self.programs_enabled = on
        await self.async_evaluate()

    def _current_program(self) -> dict | None:
        if not self.programs_enabled:
            return None
        on = {p["schedule"]: (self.hass.states.get(p["schedule"]) or SimpleState).state == "on" for p in self.programs}
        return pick_program(self.programs, on, dt_util.now().month)

    def _current_season(self) -> dict | None:
        """The summer/winter setting in force this month, if Seasons is on."""
        if not self.seasons_enabled:
            return None
        summer = months_from_options(self.cfg.get(CONF_SUMMER_MONTHS, DEFAULT_SUMMER_MONTHS))
        winter = months_from_options(self.cfg.get(CONF_WINTER_MONTHS, DEFAULT_WINTER_MONTHS))
        shoulder = months_from_options(self.cfg.get(CONF_SHOULDER_MONTHS, DEFAULT_SHOULDER_MONTHS))
        which = pick_season(summer, winter, dt_util.now().month, shoulder)
        if which == "summer":
            return {"name": "summer", "mode": self.cfg.get(CONF_SUMMER_MODE) or "cool", "target": self.summer_target}
        if which == "winter":
            return {"name": "winter", "mode": self.cfg.get(CONF_WINTER_MODE) or "heat", "target": self.winter_target}
        if which == "shoulder":
            # Auto by default: heats/cools only when the room strays a full deadband
            # from the target, so a mild overnight drop does not trigger the heater.
            return {"name": "shoulder", "mode": self.cfg.get(CONF_SHOULDER_MODE) or "auto", "target": self.shoulder_target}
        return None

    async def async_set_seasons_enabled(self, on: bool) -> None:
        self.seasons_enabled = on
        await self.async_evaluate()

    async def async_set_summer_target(self, value: float) -> None:
        self.summer_target = float(round(value))
        await self.async_evaluate()

    async def async_set_winter_target(self, value: float) -> None:
        self.winter_target = float(round(value))
        await self.async_evaluate()

    async def async_set_shoulder_target(self, value: float) -> None:
        self.shoulder_target = float(round(value))
        await self.async_evaluate()

    @property
    def dampers(self) -> list[str]:
        return list(self.cfg.get(CONF_DAMPERS, []))

    @property
    def outputs_lost(self) -> bool:
        """True when this zone has outputs and every one is unavailable or gone,
        so nothing can actually heat or cool."""
        outs = self.climates + self.heaters + self.coolers
        if not outs:
            return False
        for eid in outs:
            st = self.hass.states.get(eid)
            if st is not None and st.state not in ("unavailable", "unknown"):
                return False
        return True

    def _blind_action(self, mode: str, target: float, now: float | None = None) -> str:
        """What to do when no sensor reading is usable.

        Keep trying rather than sitting idle: hand the job to the aircon unit's
        own thermostat (we only send mode + the target setpoint; the unit stops
        itself). Needs a climate unit: a plain on/off switch has no thermostat
        and would run unchecked, so switches stay off.
        """
        self.blind_hold = False
        if not self.cfg.get(CONF_BLIND_RUN, True) or not self.climates:
            return ACT_IDLE
        # A sensor that has only just gone quiet still tells us something: if
        # the room was not calling for heating/cooling at its last reading, stay
        # off. Once that reading is 3 hours old, stop trusting it.
        good = self._last_good
        if good is not None and now is not None:
            limit = float(self.cfg.get(CONF_SENSOR_MAX_AGE, DEFAULT_SENSOR_MAX_AGE)) * 60
            if now - good[1] <= max(BLIND_HOLD_S - limit, 1800):
                act = decide(good[0], target, self.deadband, mode, self.action)
                self.blind_hold = act == ACT_IDLE
                return act
        if mode == "cool":
            return ACT_COOL
        if mode == "heat":
            return ACT_HEAT
        if mode == "auto" and self._last_good is not None:
            last = self._last_good[0]
            if last > target:
                return ACT_COOL
            if last < target:
                return ACT_HEAT
        return ACT_IDLE

    @property
    def sensors(self) -> list[str]:
        return list(self.cfg.get(CONF_TEMP_SENSORS, []))

    @property
    def climates(self) -> list[str]:
        return list(self.cfg.get(CONF_CLIMATES, []))

    @property
    def heaters(self) -> list[str]:
        return list(self.cfg.get(CONF_HEATERS, []))

    @property
    def coolers(self) -> list[str]:
        return list(self.cfg.get(CONF_COOLERS, []))

    @property
    def guard_level(self) -> int:
        return max((g[0] for g in self._guards.values()), default=LEVEL_OK)

    @callback
    def async_setup(self) -> None:
        watch = self.sensors + self.climates + self.dampers + [p["schedule"] for p in self.programs]
        if watch:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, watch, self._on_change
                )
            )
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._on_tick,
                timedelta(seconds=TICK_SECONDS),
            )
        )
        self.hass.async_create_task(self.async_evaluate())

    # ---- user settings (called by select/number entities) ----
    async def async_set_mode(self, mode: str) -> None:
        if mode != self.mode:
            self.mode_changed_at = time.time()
        self.mode = mode
        self.held_off_at = None  # picking a mode (even the same one) hands control back
        await self.async_evaluate()

    async def async_set_target(self, value: float) -> None:
        self.target = value
        await self.async_evaluate()

    async def async_set_deadband(self, value: float) -> None:
        self.deadband = value
        await self.async_evaluate()

    async def async_set_damper(self, fan_id: str, enabled: bool) -> None:
        self.damper_enabled[fan_id] = enabled
        await self.async_evaluate()

    # ---- one-shot override ("cool to X" / "heat to X") ----
    async def async_set_override(self, kind: str, target: float, minutes: float | None = None) -> None:
        """Run until the zone reaches `target`, then drop back to normal.
        `minutes` caps the run so a stuck sensor can never run it forever."""
        if kind not in (ACT_COOL, ACT_HEAT):
            raise ValueError("override kind must be 'cool' or 'heat'")
        cap = DEFAULT_OVERRIDE_MINUTES if not minutes else float(minutes)
        self.held_off_at = None
        self.override = {"kind": kind, "target": float(round(target)), "until": time.time() + cap * 60}
        self._last_cmd.clear()
        await self.async_evaluate()

    async def async_clear_override(self) -> None:
        if self.override is not None:
            self.override = None
            self._last_cmd.clear()
            await self.async_evaluate()

    def restore_override(self, data: dict | None) -> None:
        """Called on startup with the saved override attributes."""
        if data and data.get("until", 0) > time.time():
            self.override = {"kind": data["kind"], "target": float(data["target"]), "until": float(data["until"])}
            if data.get("manual"):
                self.override["manual"] = True

    def _manual_change(self, temp: float | None, target: float, level: int, now: float) -> None:
        """Spot an aircon unit switched on or off by hand (wall panel, app).

        Off by hand -> respected: the zone is left off for the pause (30 min by
        default), then normal control resumes from idle, so it restarts only if
        the room is a full deadband from the target. Picking a mode, a boost or
        switching the unit on ends the pause early; the tank guard overrides it.
        On by hand -> ends a hold; with the follow option it then runs like a
        boost to the target in force and stops.
        A change is "by hand" only when it goes against what the driver last
        asked that unit for; the driver's own commands never count.
        """
        follow = bool(self.cfg.get(CONF_FOLLOW_MANUAL, False))
        for eid in self.climates:
            st = self.hass.states.get(eid)
            cur = st.state if st is not None else None
            before = self._seen.get(eid)
            self._seen[eid] = cur
            last = self._last_cmd.get(eid)
            if before is None or cur == before or last is None:
                continue
            asked = last[0]
            if before == "off" and asked == "off" and cur in ("cool", "heat", "heat_cool", "auto"):
                self.held_off_at = None
            if before == "off" and asked == "off" and follow and level < LEVEL_WARN and self.override is None:
                kind = cur if cur in (ACT_COOL, ACT_HEAT) else None
                if cur in ("heat_cool", "auto") and temp is not None and temp != target:
                    kind = ACT_COOL if temp > target else ACT_HEAT
                if kind is None:
                    continue
                self.override = {
                    "kind": kind,
                    "target": float(round(target)),
                    "until": now + DEFAULT_OVERRIDE_MINUTES * 60,
                    "manual": True,
                }
                self._last_cmd.clear()
                self.action = kind       # the unit is already running
                self._started_at = now
            elif cur == "off" and before in ("cool", "heat") and asked in ("cool", "heat") and level < LEVEL_WARN:
                self.override = None
                self._last_cmd.clear()
                self.action = ACT_IDLE
                self._stopped_at = now
                self.held_off_at = now   # off by hand means off

    # ---- guard hooks ----
    async def async_set_guard(self, guard_id: str, level: int, warn_sp: float, crit_sp: float) -> None:
        prev = self.guard_level
        if level == LEVEL_OK:
            self._guards.pop(guard_id, None)
        else:
            self._guards[guard_id] = (level, warn_sp, crit_sp)
        if self.guard_level != prev or level != LEVEL_OK:
            await self.async_evaluate()

    async def async_clear_guard(self, guard_id: str) -> None:
        if self._guards.pop(guard_id, None) is not None:
            await self.async_evaluate()

    def _health_candidates(self, now: float) -> list[dict]:
        default_min = float(self.cfg.get(CONF_SENSOR_MAX_AGE, DEFAULT_SENSOR_MAX_AGE))
        out = self._input_problems(self.sensors, default_min, now)
        out += self._output_problems(self.climates + self.heaters + self.coolers + self.dampers, now)
        # A unit that was told to change mode but has not, after NO_RESPONSE_S.
        for eid, (want, since) in list(self._expect.items()):
            st = self.hass.states.get(eid)
            if st is not None and st.state == want:
                self._expect.pop(eid, None)
                continue
            if st is None or st.state in ("unavailable", "unknown"):
                continue  # already reported as unavailable
            if now - since >= NO_RESPONSE_S:
                out.append({"entity": eid, "name": self._friendly(eid), "role": "output",
                            "kind": PROBLEM_NO_RESPONSE, "detail": f"asked for {want}, still {st.state}"})
        return out

    # ---- the loop ----
    async def _zone_temperature(self, now: float) -> tuple[float | None, str]:
        default_min = float(self.cfg.get(CONF_SENSOR_MAX_AGE, DEFAULT_SENSOR_MAX_AGE))
        max_age = default_min * 60
        t = average_fresh(await self._readings(self.sensors, default_min), now, max_age)
        unit = self._unit_reading(now, max_age)
        if t is not None:
            self._last_good = (t, now)
            # Learn how far the unit's own reading sits from the room sensors
            # (a ducted return can read a few degrees off), smoothed so one odd
            # sample while the unit is running does not swing it.
            if unit is not None:
                gap = t - unit
                self._unit_offset = gap if self._unit_offset is None else self._unit_offset * 0.8 + gap * 0.2
            return t, "sensors"
        # Fallback: the units' own readings. A ducted return sensor can read the
        # hot roof space (38 C in a 28 C house), so only trust the unit while it
        # agrees with the last good sensor reading; otherwise report "lost".
        # The unit is corrected by the gap learned while the sensors worked, so
        # a unit that reads 3 C cold does not make the zone think it is 3 C colder.
        good, off = self._last_good, self._unit_offset
        if unit is None or good is None or off is None:
            return None, "none"  # no trustworthy baseline: better blind than wrong
        if abs(off) > FALLBACK_MAX_DEVIATION or now - good[1] > FALLBACK_MAX_AGE_S:
            return None, "none"
        t = round(unit + off, 1)
        if abs(t - good[0]) > FALLBACK_MAX_DEVIATION:
            return None, "none"
        return t, "unit_fallback"

    def _unit_reading(self, now: float, max_age: float) -> float | None:
        """Average of the aircon units' own temperature readings."""
        units = []
        for eid in self.climates:
            st = self.hass.states.get(eid)
            try:
                units.append((float(st.attributes.get("current_temperature")), now))  # type: ignore[union-attr, arg-type]
            except (TypeError, ValueError, AttributeError):
                pass
        return average_fresh(units, now, max_age)

    async def async_evaluate(self) -> None:
        """One decision pass. Never raises: an error is logged and kept in
        `last_error` (shown on the Status sensor), and the entities are
        always refreshed so the reading can never freeze behind a failure."""
        try:
            await self._evaluate()
        except Exception as err:  # noqa: BLE001
            self.last_error = f"{type(err).__name__}: {err}"
            _LOGGER.exception("Zone %s: evaluation failed", self.slug)
        await self._safe_health()
        self._notify()

    async def _evaluate(self) -> None:
        now = time.time()
        temp, source = await self._zone_temperature(now)
        self.temperature, self.temp_source = temp, source

        self.blind = False
        prev = self.action   # what the unit has been doing until now
        normal = False       # True when the ordinary thermostat made the decision
        level = self.guard_level
        # A scheduled program (schedule helper "on" + season match) replaces
        # the manual mode/target while it is active.
        self.active_program = self._current_program()
        # Precedence: program > season (summer/winter) > your own mode/target.
        self.active_season = None if self.active_program else self._current_season()
        src = self.active_program or self.active_season
        mode = src["mode"] if src else self.mode
        target = src["target"] if src else self.target
        self.eff_mode = mode
        self._manual_change(temp, target, level, now)
        pause_s = float(self.cfg.get(CONF_HAND_OFF_MIN, DEFAULT_HAND_OFF_MIN)) * 60
        if self.held_off_at is not None and now - self.held_off_at >= pause_s:
            self.held_off_at = None  # pause over: decide afresh from idle
        prev = self.action
        if level >= LEVEL_WARN:
            sp = min((g[2] if g[0] == LEVEL_CRITICAL else g[1]) for g in self._guards.values())
            target = min(target, sp)
            self.action = ACT_COOL  # guard forces cooling regardless of mode/temp
            self.eff_mode = "cool"
            self.status = "guard_critical" if level == LEVEL_CRITICAL else "guard_warn"
        elif self.held_off_at is not None:
            self.action = ACT_IDLE
            self.status = "held_off"
        elif self._override_active(temp):
            ov = self.override
            target = ov["target"]  # type: ignore[index]
            self.action = ov["kind"]  # type: ignore[index]
            self.eff_mode = ov["kind"]  # type: ignore[index]
            self.status = "override_cool" if self.action == ACT_COOL else "override_heat"
        elif temp is None:
            self.blind_hold = False
            blind = self._blind_action(mode, target, now) if mode != "off" else ACT_IDLE
            if blind != ACT_IDLE:
                self.action = blind
                self.blind = True
                self.status = "lost_cool" if blind == ACT_COOL else "lost_heat"
            else:
                self.action = ACT_IDLE
                self.status = "sensor_lost" if mode != "off" else "off"
        else:
            normal = True
            self.action = decide(temp, target, self.deadband, mode, self.action)
            self.status = {ACT_HEAT: "heating", ACT_COOL: "cooling"}.get(
                self.action, "off" if mode == "off" else "idle"
            )

        # Compressor protection: a minimum run time and a minimum rest.
        desired = self.action
        self.action, self.hold, self.hold_left = protect_compressor(
            prev,
            desired,
            normal and mode in (prev, "auto"),
            now,
            self._started_at,
            self._stopped_at,
            float(self.cfg.get(CONF_MIN_RUN, DEFAULT_MIN_RUN)) * 60,
            float(self.cfg.get(CONF_MIN_REST, DEFAULT_MIN_REST)) * 60,
        )
        if self.hold == "run":
            self.status = "heating" if self.action == ACT_HEAT else "cooling"
        elif self.hold == "rest" and normal:
            self.status = "waiting"
        if self.action != prev:
            if self.action == ACT_IDLE:
                self._stopped_at = now
            else:
                self._started_at = now

        if self.action != ACT_IDLE and self.outputs_lost:
            # Do not report "Cooling" when the unit is not there to do it.
            self.status = "outputs_lost"
        self.eff_target = target
        self.last_error = None
        await self._apply(target, temp, level)
        try:
            source = "program" if self.active_program else (self.active_season or {}).get("name")
            self.reason = explain(
                self.status, self.action if self.hold != "rest" else desired, self.eff_mode, temp, target,
                self.deadband, self.hold, self.hold_left, source, self._mode_since(),
                bool(self.override and self.override.get("manual")),
            )
            if self.status == "held_off":
                left = max(0.0, pause_s - (now - (self.held_off_at or now)))
                edge = {
                    "cool": f"cooling restarts only if it is {round(target + self.deadband)}° or warmer",
                    "heat": f"heating restarts only if it is {round(target - self.deadband)}° or cooler",
                    "auto": f"it restarts only at {round(target + self.deadband)}° or warmer, or {round(target - self.deadband)}° or cooler",
                }.get(mode, "the zone stays off (mode is Off)")
                self.reason = (
                    f"Switched off by hand at {self._clock(self.held_off_at)}. Left alone for about "
                    f"{max(1, round(left / 60))} min more; then {edge}."
                )
            if self.status == "sensor_lost" and self.blind_hold and self._last_good:
                self.reason = (
                    f"No sensor reading. The last one was {self._last_good[0]:.1f}°, which did not call for "
                    f"{'heating' if mode == 'heat' else 'heating or cooling' if mode == 'auto' else 'cooling'}, "
                    "so the unit stays off. It takes over on its own thermostat if the sensor stays silent."
                )
            if self.temp_source == "unit_fallback" and self.reason:
                self.reason += " Room sensor is silent, so this is the aircon's own reading, corrected."
        except Exception:  # noqa: BLE001 - an explanation must never break control
            _LOGGER.exception("Zone %s: could not build the reason text", self.slug)
            self.reason = None

    def _mode_since(self) -> str | None:
        return self._clock(self.mode_changed_at)

    @staticmethod
    def _clock(ts: float | None) -> str | None:
        if ts is None:
            return None
        local = dt_util.as_local(dt_util.utc_from_timestamp(ts))
        clock = local.strftime("%I:%M %p").lstrip("0").lower()
        if local.date() == dt_util.now().date():
            return clock
        return f"{local.day} {local.strftime('%b')}, {clock}"

    def _override_active(self, temp: float | None) -> bool:
        """True while an override should keep running; clears it when it is
        done (target reached) or timed out."""
        ov = self.override
        if ov is None:
            return False
        if time.time() >= ov["until"] or override_reached(ov["kind"], temp, ov["target"]):
            self.override = None
            self._last_cmd.clear()
            return False
        return True

    async def _apply(self, target: float, temp: float | None, level: int) -> None:
        # Each output is isolated: one failing command must not stop the
        # others (or the entity refresh) and is reported in last_error.
        jobs = (
            [(eid, self._set_switch(eid, self.action == ACT_HEAT and not self.blind)) for eid in self.heaters]
            + [(eid, self._set_switch(eid, self.action == ACT_COOL and not self.blind)) for eid in self.coolers]
            + [(eid, self._set_climate(eid, target, temp, level)) for eid in self.climates]
            + [("dampers", self._apply_dampers(level))]
        )
        for name, job in jobs:
            try:
                await job
            except Exception as err:  # noqa: BLE001
                self.last_error = f"{name}: {type(err).__name__}: {err}"
                _LOGGER.exception("Zone %s: command to %s failed", self.slug, name)

    async def _apply_dampers(self, level: int) -> None:
        """Open the dampers of enabled zones while the system is running.

        Tank guard (warn/critical) opens every damper. At least one damper
        is always kept open while running: a ducted unit must never push
        air into fully closed ducts. When the zone is idle/off the dampers
        are left alone.
        """
        if not self.dampers or (self.action == ACT_IDLE and level < LEVEL_WARN):
            return
        if level >= LEVEL_WARN:
            want = set(self.dampers)
        else:
            want = {d for d in self.dampers if self.damper_enabled.get(d, True)}
            if not want:
                want = {self.dampers[0]}
        for eid in self.dampers:
            st = self.hass.states.get(eid)
            if st is None or st.state in ("unavailable", "unknown"):
                continue
            is_on = st.state == "on"
            if eid in want and not is_on:
                await self.hass.services.async_call("fan", "turn_on", {"entity_id": eid}, blocking=False)
            elif eid not in want and is_on:
                await self.hass.services.async_call("fan", "turn_off", {"entity_id": eid}, blocking=False)

    async def _set_switch(self, eid: str, on: bool) -> None:
        st = self.hass.states.get(eid)
        if st is None or st.state in ("unavailable", "unknown"):
            return
        if (st.state == "on") == on:
            return
        await self.hass.services.async_call(
            "homeassistant", "turn_on" if on else "turn_off", {"entity_id": eid}, blocking=False
        )

    async def _set_climate(self, eid: str, target: float, temp: float | None, level: int) -> None:
        st = self.hass.states.get(eid)
        if st is None or st.state in ("unavailable", "unknown"):
            return
        want = {ACT_HEAT: "heat", ACT_COOL: "cool"}.get(self.action, "off")
        modes = st.attributes.get("hvac_modes") or []
        if want != "off" and want not in modes:
            _LOGGER.warning("%s does not support hvac mode %s", eid, want)
            return
        if want == "off" and "off" not in modes:
            return

        setpoint = corrected_setpoint(target, temp, st.attributes.get("current_temperature"))
        step = float(st.attributes.get("target_temp_step") or 0.5)
        setpoint = round(setpoint / step) * step
        lo, hi = st.attributes.get("min_temp"), st.attributes.get("max_temp")
        if lo is not None:
            setpoint = max(float(lo), setpoint)
        if hi is not None:
            setpoint = min(float(hi), setpoint)

        cur_sp = st.attributes.get("temperature")
        in_sync = st.state == want and (
            want == "off" or (cur_sp is not None and abs(float(cur_sp) - setpoint) < 0.1)
        )
        last = self._last_cmd.get(eid)
        now = time.time()
        if in_sync:
            self._last_cmd[eid] = (want, setpoint, now)
            self._expect.pop(eid, None)
            return
        if last and last[0] == want and abs(last[1] - setpoint) < 0.1 and now - last[2] < RESEND_AFTER_S:
            return  # already asked recently; give the unit time to respond
        self._last_cmd[eid] = (want, setpoint, now)
        if st.state != want and self._expect.get(eid, (None,))[0] != want:
            self._expect[eid] = (want, now)  # start the response clock

        if st.state != want:
            await self.hass.services.async_call(
                "climate", "set_hvac_mode", {"entity_id": eid, "hvac_mode": want}, blocking=False
            )
        if want != "off":
            await self.hass.services.async_call(
                "climate", "set_temperature", {"entity_id": eid, "temperature": setpoint}, blocking=False
            )
            if level == LEVEL_CRITICAL:
                for fan in ("high", "turbo", "max", "strong"):
                    if fan in (st.attributes.get("fan_modes") or []):
                        await self.hass.services.async_call(
                            "climate", "set_fan_mode", {"entity_id": eid, "fan_mode": fan}, blocking=False
                        )
                        break


class GuardController(_Base):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry)
        c = self.cfg
        self.warn = float(c.get(CONF_WARN, DEFAULT_WARN))
        self.critical = float(c.get(CONF_CRITICAL, DEFAULT_CRITICAL))
        self.warn_sp = float(c.get(CONF_WARN_SETPOINT, DEFAULT_WARN_SETPOINT))
        self.crit_sp = float(c.get(CONF_CRITICAL_SETPOINT, DEFAULT_CRITICAL_SETPOINT))
        self.evaluator = GuardEvaluator(
            warn=self.warn,
            critical=self.critical,
            hysteresis=float(c.get(CONF_HYSTERESIS, DEFAULT_HYSTERESIS)),
            stale_after_s=float(c.get(CONF_STALE_MIN, DEFAULT_STALE_MIN)) * 60,
        )
        self.result = GuardResult(LEVEL_OK, None, None, "ok")
        self._notified_level = LEVEL_OK
        self.last_error: str | None = None

    @property
    def tank_sensors(self) -> list[str]:
        return list(self.cfg.get(CONF_TANK_SENSORS, []))

    @property
    def zone_ids(self) -> list[str]:
        return list(self.cfg.get(CONF_ZONES, []))

    @callback
    def async_setup(self) -> None:
        if self.tank_sensors:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, self.tank_sensors, self._on_change
                )
            )
        # The periodic tick is what notices a sensor going silent.
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._on_tick,
                timedelta(seconds=TICK_SECONDS),
            )
        )
        self.hass.async_create_task(self.async_evaluate())

    def _health_candidates(self, now: float) -> list[dict]:
        default_min = float(self.cfg.get(CONF_STALE_MIN, DEFAULT_STALE_MIN))
        out = self._input_problems(self.tank_sensors, default_min, now)
        # Tanks are hot but a protected zone has no working aircon to cool with.
        if self.result.level >= LEVEL_WARN:
            for z in self._zones():
                if z.outputs_lost:
                    out.append({"entity": "zone:" + z.slug, "name": z.entry.title, "role": "output",
                                "kind": "cannot_cool", "detail": None})
        return out

    def _zones(self) -> list[ZoneController]:
        found = []
        for zid in self.zone_ids:
            z = self.hass.data.get(DOMAIN, {}).get(zid)
            if isinstance(z, ZoneController):
                found.append(z)
        return found

    async def async_evaluate(self) -> None:
        try:
            await self._evaluate()
        except Exception as err:  # noqa: BLE001
            self.last_error = f"{type(err).__name__}: {err}"
            _LOGGER.exception("Guard %s: evaluation failed", self.slug)
        await self._safe_health()
        self._notify()

    async def _evaluate(self) -> None:
        default_min = float(self.cfg.get(CONF_STALE_MIN, DEFAULT_STALE_MIN))
        self.result = self.evaluator.update(time.time(), await self._readings(self.tank_sensors, default_min))
        self.last_error = None
        # Re-pushed every tick (idempotent) so zones that load later or
        # reload still pick the level up. One zone failing never blocks the rest.
        for z in self._zones():
            try:
                await z.async_set_guard(self.entry.entry_id, self.result.level, self.warn_sp, self.crit_sp)
            except Exception as err:  # noqa: BLE001
                self.last_error = f"zone {z.slug}: {type(err).__name__}: {err}"
                _LOGGER.exception("Guard %s: pushing level to %s failed", self.slug, z.slug)
        await self._maybe_notify()

    async def _maybe_notify(self) -> None:
        level = self.result.level
        if level == self._notified_level:
            return
        prev, self._notified_level = self._notified_level, level
        svc = (self.cfg.get(CONF_NOTIFY) or "").strip()
        if not svc or "." not in svc:
            return
        domain, name = svc.split(".", 1)
        r = self.result
        if level > prev:
            msg = (
                f"No fresh tank temperature data - treating as CRITICAL."
                if r.reason == "no_data"
                else f"Tank water {r.hottest:.1f}C ({r.reason}); cooling the house."
            )
            title = "TANK TEMPERATURE CRITICAL" if level == LEVEL_CRITICAL else "Tank temperature warning"
        else:
            msg = f"Tank water back to {r.hottest:.1f}C; level now {r.name}." if r.hottest is not None else "Recovered."
            title = "Tank temperature recovering"
        try:
            await self.hass.services.async_call(domain, name, {"title": title, "message": msg}, blocking=False)
        except Exception:  # noqa: BLE001 - a bad notify target must never break protection
            _LOGGER.exception("Guard notification via %s failed", svc)

    @callback
    def async_shutdown(self) -> None:
        super().async_shutdown()
        for z in self._zones():
            self.hass.async_create_task(z.async_clear_guard(self.entry.entry_id))
