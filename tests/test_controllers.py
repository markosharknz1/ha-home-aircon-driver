"""Zone/Guard controller behaviour against a minimal fake hass."""
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from custom_components.home_aircon_driver.controllers import GuardController, ZoneController
from custom_components.home_aircon_driver.logic import LEVEL_CRITICAL, LEVEL_OK


class FakeStates:
    def __init__(self):
        self.d = {}

    def set(self, eid, state, attrs=None, age_s=0):
        ts = datetime.fromtimestamp(time.time() - age_s, tz=timezone.utc)
        self.d[eid] = SimpleNamespace(state=str(state), attributes=attrs or {}, last_updated=ts)

    def get(self, eid):
        return self.d.get(eid)


class FakeServices:
    def __init__(self):
        self.calls = []

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, data))


def make_hass():
    h = SimpleNamespace(states=FakeStates(), services=FakeServices(), data={})
    h.async_create_task = lambda coro: asyncio.ensure_future(coro)
    return h


def entry(**opts):
    return SimpleNamespace(
        entry_id="e1", title="Lounge", data={"kind": "zone", "slug": "lounge"}, options=opts
    )


AC = {
    "hvac_modes": ["off", "heat", "cool"],
    "fan_modes": ["low", "high"],
    "current_temperature": 23.0,
    "temperature": 24.0,
    "min_temp": 16,
    "max_temp": 30,
    "target_temp_step": 1,
}


def zone(hass, **opts):
    opts.setdefault("temperature_sensors", ["sensor.room"])
    opts.setdefault("climates", ["climate.ac"])
    z = ZoneController(hass, entry(**opts))
    return z


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_cool_uses_sensor_with_offset_correction():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "cool", 22.0
    run(z.async_evaluate())
    assert z.status == "cooling"
    calls = h.services.calls
    assert ("climate", "set_hvac_mode", {"entity_id": "climate.ac", "hvac_mode": "cool"}) in calls
    # unit reads 23, sensor 25 -> aim 2 lower: 20
    assert ("climate", "set_temperature", {"entity_id": "climate.ac", "temperature": 20.0}) in calls


def test_guard_critical_overrides_off_mode_and_sets_fan():
    h = make_hass()
    h.states.set("sensor.room", 21.0)  # room already cold; tank is the problem
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode = "off"
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 18.0))
    assert z.status == "guard_critical"
    calls = h.services.calls
    assert any(c[1] == "set_hvac_mode" and c[2]["hvac_mode"] == "cool" for c in calls)
    assert any(c[1] == "set_temperature" and c[2]["temperature"] <= 18.0 + 3 for c in calls)
    assert ("climate", "set_fan_mode", {"entity_id": "climate.ac", "fan_mode": "high"}) in calls


def test_guard_release_returns_to_normal():
    h = make_hass()
    h.states.set("sensor.room", 22.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode = "off"
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 18.0))
    run(z.async_set_guard("g1", LEVEL_OK, 22.0, 18.0))
    assert z.guard_level == LEVEL_OK
    assert z.status == "off"


def test_sensor_lost_idles_unless_guarded():
    h = make_hass()
    h.states.set("sensor.room", 25.0, age_s=99999)  # stale
    h.states.set("climate.ac", "cool", {**AC, "current_temperature": None})
    z = zone(h, run_when_blind=False)            # opted out of blind running
    z.mode = "cool"
    run(z.async_evaluate())
    assert z.status == "sensor_lost"
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 18.0))
    assert z.status == "guard_critical"  # guard cools even when blind


def test_unit_fallback_when_sensors_silent():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", {**AC, "current_temperature": 26.0})
    z = zone(h)
    z.mode, z.target = "cool", 22.0
    run(z.async_evaluate())                       # establishes a good baseline (25.0)
    assert z.temp_source == "sensors"
    h.states.set("sensor.room", 25.0, age_s=99999)  # sensor goes quiet
    run(z.async_evaluate())
    assert z.temp_source == "unit_fallback" and z.status == "cooling"
    assert z.temperature == 25.0                  # the unit's 26 corrected by the learned -1
    assert "aircon's own reading" in z.reason


def test_unit_fallback_is_corrected_so_a_cold_unit_does_not_start_heating():
    """Kitchen 24, unit reads 3 colder. Auto, target 23, deadband 3 heats at 20."""
    h = make_hass()
    h.states.set("sensor.room", 24.0)
    h.states.set("climate.ac", "off", {**AC, "current_temperature": 21.0})
    z = zone(h)
    z.mode, z.target, z.deadband = "auto", 23.0, 3.0
    run(z.async_evaluate())
    h.states.set("sensor.room", 24.0, age_s=99999)   # sensor goes quiet
    h.states.set("climate.ac", "off", {**AC, "current_temperature": 19.5})
    run(z.async_evaluate())
    assert z.temp_source == "unit_fallback" and z.temperature == 22.5
    assert z.action == "idle"                        # uncorrected 19.5 would have started heating


def test_unit_fallback_rejects_an_implausible_reading():
    """A ducted return sensor can read the hot roof space: 38 in a 28 degree house."""
    h = make_hass()
    h.states.set("sensor.room", 28.0)
    h.states.set("climate.ac", "off", {**AC, "current_temperature": 38.0})
    z = zone(h)
    z.mode, z.target = "cool", 24.0
    run(z.async_evaluate())
    h.states.set("sensor.room", 28.0, age_s=99999)
    run(z.async_evaluate())
    assert z.temperature is None                  # the 38 degree reading is not used as the room temperature
    assert z.status == "lost_cool"                # ...but the unit is still asked to cool on its own thermostat


def test_unit_fallback_needs_a_baseline():
    h = make_hass()
    h.states.set("sensor.room", 25.0, age_s=99999)   # never had a good reading
    h.states.set("climate.ac", "off", {**AC, "current_temperature": 26.0})
    z = zone(h)
    z.mode = "cool"
    run(z.async_evaluate())
    assert z.temperature is None and z.status == "lost_cool"


def test_guard_controller_pushes_level_and_goes_critical_on_silence():
    h = make_hass()
    h.states.set("sensor.room", 22.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    h.data["home_aircon_driver"] = {"e1": z}
    g = GuardController(
        h,
        SimpleNamespace(
            entry_id="g1",
            title="Reef",
            data={"kind": "guard", "slug": "reef"},
            options={"tank_sensors": ["sensor.tank"], "zones": ["e1"]},
        ),
    )
    h.states.set("sensor.tank", 24.0)
    run(g.async_evaluate())
    assert g.result.name == "ok" and z.guard_level == LEVEL_OK
    h.states.set("sensor.tank", 27.4)
    run(g.async_evaluate())
    assert g.result.name == "critical" and z.guard_level == LEVEL_CRITICAL
    # sensor falls silent -> still critical
    h.states.set("sensor.tank", 24.0, age_s=99999)
    run(g.async_evaluate())
    assert g.result.reason == "no_data" and z.guard_level == LEVEL_CRITICAL


def test_override_cools_to_target_then_reverts():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "off", 22.0
    run(z.async_set_override("cool", 21.0, 60))
    assert z.status == "override_cool" and z.override is not None
    # room reaches the boost target -> override clears, zone returns to mode off
    h.states.set("sensor.room", 20.9)
    run(z.async_evaluate())
    assert z.override is None and z.status == "off"


def test_override_times_out_and_guard_beats_it():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    run(z.async_set_override("heat", 28.0, 60))
    assert z.status == "override_heat"
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 18.0))
    assert z.status == "guard_critical"  # tank protection wins over a heat boost
    z.override["until"] = time.time() - 1
    run(z.async_set_guard("g1", LEVEL_OK, 22.0, 18.0))
    assert z.override is None


def _ducted(h, **extra):
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    for n in ("lounge", "bed1"):
        h.states.set(f"fan.{n}", "off")
    return zone(h, dampers=["fan.lounge", "fan.bed1"], **extra)


def _fan_calls(h):
    return [(c[1], c[2]["entity_id"]) for c in h.services.calls if c[0] == "fan"]


def test_dampers_follow_enabled_zones_when_running():
    h = make_hass()
    z = _ducted(h)
    z.mode, z.target = "cool", 22.0
    z.damper_enabled["fan.bed1"] = False
    run(z.async_evaluate())
    calls = _fan_calls(h)
    assert ("turn_on", "fan.lounge") in calls
    assert ("turn_on", "fan.bed1") not in calls


def test_at_least_one_damper_stays_open():
    h = make_hass()
    z = _ducted(h)
    z.mode, z.target = "cool", 22.0
    z.damper_enabled.update({"fan.lounge": False, "fan.bed1": False})
    run(z.async_evaluate())
    assert ("turn_on", "fan.lounge") in _fan_calls(h)


def test_guard_opens_every_damper():
    h = make_hass()
    z = _ducted(h)
    z.mode = "off"
    z.damper_enabled["fan.bed1"] = False
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 18.0))
    calls = _fan_calls(h)
    assert ("turn_on", "fan.lounge") in calls and ("turn_on", "fan.bed1") in calls


def test_idle_leaves_dampers_alone():
    h = make_hass()
    z = _ducted(h)
    z.mode = "off"
    run(z.async_evaluate())
    assert _fan_calls(h) == []


def test_program_replaces_mode_and_target_while_schedule_on():
    from datetime import datetime
    h = make_hass()
    h.states.set("sensor.room", 18.0)
    h.states.set("climate.ac", "off", dict(AC))
    h.states.set("schedule.morning", "on", {"next_event": "2026-06-01T08:00:00+10:00"})
    from homeassistant.util import dt as dt_util
    m = dt_util.now().month   # the month the controller sees (HA's clock, not the PC's)
    z = zone(h, program1_schedule="schedule.morning", program1_mode="heat",
             program1_target=21, program1_months=[str(m)])
    z.mode = "off"  # manual mode off; program should still heat
    run(z.async_evaluate())
    assert z.status == "heating" and z.active_program["target"] == 21.0
    # programs switched off -> back to manual (off)
    run(z.async_set_programs_enabled(False))
    assert z.status == "off" and z.active_program is None
    # schedule off -> manual as well
    run(z.async_set_programs_enabled(True))
    h.states.set("schedule.morning", "off")
    run(z.async_evaluate())
    assert z.active_program is None and z.status == "off"


def test_steady_sensor_that_keeps_reporting_is_not_stale():
    """last_updated stops moving when the value is unchanged; last_reported
    keeps moving. The driver must trust last_reported."""
    h = make_hass()
    h.states.set("sensor.room", 24.1, age_s=99999)  # value unchanged for ages
    h.states.d["sensor.room"].last_reported = datetime.fromtimestamp(time.time() - 60, tz=timezone.utc)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "cool", 22.0
    run(z.async_evaluate())
    assert z.temp_source == "sensors"


def test_per_sensor_limit_keeps_slow_sensor_alive():
    h = make_hass()
    h.states.set("sensor.zigbee", 22.0, age_s=60)
    h.states.set("sensor.cloud", 26.0, age_s=3 * 3600)  # polled every few hours
    h.states.set("climate.ac", "off", dict(AC))
    base = dict(temperature_sensors=["sensor.zigbee", "sensor.cloud"], sensor_max_age_min=30)
    z = zone(h, **base)
    run(z.async_evaluate())
    assert z.temperature == 22.0  # cloud sensor is past the 30 min default -> ignored
    z2 = zone(h, **base, sensor_timeouts={"sensor.cloud": 240})
    run(z2.async_evaluate())
    assert z2.temperature == 24.0  # now averaged in: (22 + 26) / 2


def test_quiet_sensor_gets_one_refresh_request_per_window():
    h = make_hass()
    h.states.set("sensor.room", 22.0, age_s=20 * 60)  # past half of 30 min
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h, poll_quiet_sensors=True)
    run(z.async_evaluate())
    run(z.async_evaluate())
    upd = [c for c in h.services.calls if c[1] == "update_entity"]
    assert len(upd) == 1 and upd[0][2]["entity_id"] == "sensor.room"


def test_polling_is_off_by_default():
    """update_entity re-writes a cached value on non-polling sensors (Zigbee),
    which would hide a dead sensor. It must be opt-in."""
    h = make_hass()
    h.states.set("sensor.room", 22.0, age_s=20 * 60)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    run(z.async_evaluate())
    assert not [c for c in h.services.calls if c[1] == "update_entity"]


def test_command_failure_never_freezes_the_reading():
    h = make_hass()
    h.states.set("sensor.room", 22.5)
    h.states.set("climate.ac", "cool", dict(AC))

    async def boom(domain, service, data, blocking=False):
        raise RuntimeError("AirTouch rejected the command")

    h.services.async_call = boom
    z = zone(h)
    z.mode, z.target = "cool", 22.0
    seen = []
    z.async_add_listener(lambda: seen.append(z.temperature))
    run(z.async_evaluate())
    assert seen == [22.5]                      # entities were still refreshed
    assert "AirTouch rejected" in z.last_error  # and the failure is visible
    h.states.set("sensor.room", 21.0)
    run(z.async_evaluate())
    assert z.temperature == 21.0               # next pass reads the new value


def test_triggers_are_loop_safe_handlers_not_lambdas(monkeypatch):
    """HA runs a plain function in a worker thread, where async_create_task
    is refused. Triggers must be coroutine functions (or @callback)."""
    import inspect
    from custom_components.home_aircon_driver import controllers as C

    captured = []
    monkeypatch.setattr(C, "async_track_state_change_event", lambda hass, ids, action: captured.append(action) or (lambda: None))
    monkeypatch.setattr(C, "async_track_time_interval", lambda hass, action, every: captured.append(action) or (lambda: None))

    h = make_hass()
    z = zone(h)
    z.async_setup()
    g = GuardController(h, SimpleNamespace(entry_id="g1", title="Reef", data={"kind": "guard", "slug": "reef"},
                                           options={"tank_sensors": ["sensor.tank"], "zones": []}))
    g.async_setup()
    assert len(captured) == 4
    for action in captured:
        assert inspect.iscoroutinefunction(action) or getattr(action, "_hass_callback", False)


def test_override_target_is_whole_degrees():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    run(z.async_set_override("cool", 21.5, 60))
    assert z.override["target"] == 22.0


def _notifs(h):
    return [c for c in h.services.calls if c[0] == "notify"]


def _age_problem(z, eid, kind, secs):
    z._first_seen[(eid, kind)] -= secs


def test_unavailable_sensor_is_a_dropout_after_grace_and_notifies_once():
    h = make_hass()
    h.states.set("sensor.room", "unavailable")
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h, notify_service="notify.phone")
    run(z.async_evaluate())
    assert z.problems == []                      # inside the grace period (restart flicker)
    _age_problem(z, "sensor.room", "unavailable", 200)
    run(z.async_evaluate())
    assert [p["kind"] for p in z.problems] == ["unavailable"]
    assert len(_notifs(h)) == 1 and "is unavailable" in _notifs(h)[0][2]["message"]
    run(z.async_evaluate())
    assert len(_notifs(h)) == 1                  # no spam while it stays down
    h.states.set("sensor.room", 22.0)
    run(z.async_evaluate())
    assert z.problems == []
    assert len(_notifs(h)) == 2 and "is back" in _notifs(h)[1][2]["message"]


def test_brief_flicker_is_not_reported():
    h = make_hass()
    h.states.set("sensor.room", "unavailable")
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h, notify_service="notify.phone")
    run(z.async_evaluate())
    h.states.set("sensor.room", 22.0)            # back before the grace period ends
    run(z.async_evaluate())
    assert z.problems == [] and _notifs(h) == []


def test_silent_sensor_is_a_dropout_immediately():
    h = make_hass()
    h.states.set("sensor.room", 22.0, age_s=99999)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h, notify_service="notify.phone")
    run(z.async_evaluate())
    assert [p["kind"] for p in z.problems] == ["silent"]


def test_unavailable_aircon_unit_is_a_dropout():
    h = make_hass()
    h.states.set("sensor.room", 22.0)
    h.states.set("climate.ac", "unavailable", {})
    z = zone(h)
    run(z.async_evaluate())
    _age_problem(z, "climate.ac", "unavailable", 200)
    run(z.async_evaluate())
    p = z.problems[0]
    assert p["entity"] == "climate.ac" and p["role"] == "output"


def test_unit_that_ignores_a_command_is_flagged():
    h = make_hass()
    h.states.set("sensor.room", 27.0)
    h.states.set("climate.ac", "off", dict(AC))   # fake never changes state
    z = zone(h)
    z.mode, z.target = "cool", 22.0
    run(z.async_evaluate())
    assert "climate.ac" in z._expect
    assert z.problems == []                      # not yet: give it time
    want, since = z._expect["climate.ac"]
    z._expect["climate.ac"] = (want, since - 400)
    run(z.async_evaluate())
    assert [p["kind"] for p in z.problems] == ["no_response"]
    h.states.set("climate.ac", "cool", {**AC, "temperature": 19.0})
    run(z.async_evaluate())
    assert z.problems == [] and "climate.ac" not in z._expect


def test_guard_flags_a_dropped_tank_sensor():
    h = make_hass()
    g = GuardController(
        h,
        SimpleNamespace(
            entry_id="g1",
            title="Reef",
            data={"kind": "guard", "slug": "reef"},
            options={"tank_sensors": ["sensor.tank"], "zones": [], "notify_service": "notify.phone"},
        ),
    )
    h.states.set("sensor.tank", "unavailable")
    run(g.async_evaluate())
    _age_problem(g, "sensor.tank", "unavailable", 200)
    run(g.async_evaluate())
    assert g.problems and g.problems[0]["entity"] == "sensor.tank"
    assert any("Dropout" in c[2]["title"] for c in _notifs(h))


def test_zone_does_not_claim_to_cool_when_its_unit_is_unavailable():
    h = make_hass()
    h.states.set("sensor.room", 26.1)
    h.states.set("climate.ac", "unavailable", {})
    z = zone(h)
    z.mode, z.target = "cool", 23.0
    run(z.async_evaluate())
    assert z.outputs_lost is True
    assert z.status == "outputs_lost"
    h.states.set("climate.ac", "off", dict(AC))
    run(z.async_evaluate())
    assert z.outputs_lost is False and z.status == "cooling"


def test_guard_raises_cannot_cool_when_protected_zone_has_no_working_unit():
    h = make_hass()
    h.states.set("sensor.room", 24.0)
    h.states.set("climate.ac", "unavailable", {})
    z = zone(h)
    h.data["home_aircon_driver"] = {"e1": z}
    g = GuardController(
        h,
        SimpleNamespace(
            entry_id="g1",
            title="Reef",
            data={"kind": "guard", "slug": "reef"},
            options={"tank_sensors": ["sensor.tank"], "zones": ["e1"], "notify_service": "notify.phone"},
        ),
    )
    h.states.set("sensor.tank", 27.5)
    run(g.async_evaluate())
    assert g.result.name == "critical"
    kinds = [p["kind"] for p in g.problems]
    assert "cannot_cool" in kinds            # immediate, no grace period
    assert any("no working aircon" in c[2]["message"] for c in h.services.calls if c[0] == "notify")


def _thermostat(z):
    from custom_components.home_aircon_driver.climate import ZoneThermostat
    return ZoneThermostat(z)


def test_thermostat_shows_zone_temperature_and_driver_target():
    from homeassistant.components.climate import HVACAction, HVACMode
    h = make_hass()
    h.states.set("sensor.room", 25.9)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "cool", 22.0
    run(z.async_evaluate())
    t = _thermostat(z)
    assert t.current_temperature == 25.9          # the zone sensor, not the unit
    assert t.target_temperature == 22.0           # the driver target, not the unit setpoint
    assert t.hvac_mode == HVACMode.COOL
    assert t.hvac_action == HVACAction.COOLING
    assert t.entity_id == "climate.lounge_thermostat"


def test_thermostat_controls_the_zone():
    from homeassistant.components.climate import HVACMode
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    t = _thermostat(z)
    run(t.async_set_hvac_mode(HVACMode.HEAT_COOL))
    assert z.mode == "auto"
    run(t.async_set_temperature(temperature=21.4))
    assert z.target == 21.0                       # whole degrees
    run(t.async_turn_off())
    assert z.mode == "off"
    run(t.async_turn_on())
    assert z.mode == "auto"


def test_thermostat_reflects_boost_and_tank_guard():
    from homeassistant.components.climate import HVACMode
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "off", 23.0
    t = _thermostat(z)
    run(z.async_set_override("cool", 21.0, 60))
    assert t.hvac_mode == HVACMode.COOL and t.target_temperature == 21.0
    run(z.async_clear_override())
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 18.0))
    assert t.hvac_mode == HVACMode.COOL and t.target_temperature == 18.0
    assert t.extra_state_attributes["manual_target"] == 23.0   # your own setting is kept


def _blind_zone(h, **extra):
    h.states.set("sensor.room", 28.0, age_s=99999)   # sensor silent
    h.states.set("climate.ac", "off", {**AC, "current_temperature": None})
    return zone(h, **extra)


def test_blind_zone_in_cool_mode_keeps_cooling_on_the_unit():
    h = make_hass()
    z = _blind_zone(h)
    z.mode, z.target = "cool", 22.0
    run(z.async_evaluate())
    assert z.status == "lost_cool" and z.blind is True
    calls = h.services.calls
    assert ("climate", "set_hvac_mode", {"entity_id": "climate.ac", "hvac_mode": "cool"}) in calls
    # the unit gets the plain target (no offset correction without a sensor)
    assert ("climate", "set_temperature", {"entity_id": "climate.ac", "temperature": 22.0}) in calls


def test_blind_zone_never_runs_dumb_switches():
    h = make_hass()
    h.states.set("switch.cooler", "off")
    z = _blind_zone(h, coolers=["switch.cooler"])
    z.mode = "cool"
    run(z.async_evaluate())
    assert z.status == "lost_cool"
    assert not [c for c in h.services.calls if c[0] == "homeassistant" and c[1] == "turn_on"]


def test_blind_zone_off_mode_and_option_off_stay_idle():
    h = make_hass()
    z = _blind_zone(h)
    z.mode = "off"
    run(z.async_evaluate())
    assert z.status == "off" and z.blind is False
    h2 = make_hass()
    z2 = _blind_zone(h2, run_when_blind=False)
    z2.mode = "cool"
    run(z2.async_evaluate())
    assert z2.status == "sensor_lost" and z2.action == "idle"


def test_blind_auto_uses_last_good_reading_and_stays_idle_without_one():
    h = make_hass()
    h.states.set("sensor.room", 28.0)
    h.states.set("climate.ac", "off", {**AC, "current_temperature": None})
    z = zone(h)
    z.mode, z.target = "auto", 22.0
    run(z.async_evaluate())                          # real reading 28 -> cools
    h.states.set("sensor.room", 28.0, age_s=99999)   # then the sensor drops out
    run(z.async_evaluate())
    assert z.status == "lost_cool"                   # last good 28 > target 22
    h2 = make_hass()
    z2 = _blind_zone(h2)
    z2.mode, z2.target = "auto", 22.0
    run(z2.async_evaluate())
    assert z2.status == "sensor_lost"                # never had a reading: no direction


def _this_month():
    from homeassistant.util import dt as dt_util
    return dt_util.now().month


def _season_zone(h, month_kind="summer", **extra):
    m = str(_this_month())
    opts = {"summer_months": [m] if month_kind == "summer" else [],
            "winter_months": [m] if month_kind == "winter" else [],
            "summer_mode": "cool", "winter_mode": "heat"}
    opts.update(extra)
    return zone(h, **opts)


def test_summer_season_cools_to_the_summer_target():
    h = make_hass()
    h.states.set("sensor.room", 28.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = _season_zone(h, "summer")
    z.mode, z.target = "off", 18.0                 # manual settings say off
    z.seasons_enabled, z.summer_target = True, 24.0
    run(z.async_evaluate())
    assert z.active_season["name"] == "summer"
    assert z.eff_mode == "cool" and z.eff_target == 24.0
    assert z.status == "cooling"


def test_winter_season_heats_to_the_winter_target():
    h = make_hass()
    h.states.set("sensor.room", 15.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = _season_zone(h, "winter")
    z.mode = "off"
    z.seasons_enabled, z.winter_target = True, 20.0
    run(z.async_evaluate())
    assert z.active_season["name"] == "winter" and z.status == "heating" and z.eff_target == 20.0


def test_seasons_are_off_by_default_and_shoulder_months_use_manual_settings():
    h = make_hass()
    h.states.set("sensor.room", 28.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = _season_zone(h, "summer")
    z.mode = "off"
    run(z.async_evaluate())                        # seasons_enabled defaults to False
    assert z.active_season is None and z.status == "off"
    z.seasons_enabled = True
    z2 = zone(h, summer_months=[], winter_months=[])   # neither season this month
    z2.mode, z2.seasons_enabled = "off", True
    run(z2.async_evaluate())
    assert z2.active_season is None and z2.status == "off"


def test_boost_guard_and_program_beat_the_season():
    h = make_hass()
    h.states.set("sensor.room", 28.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = _season_zone(h, "summer")
    z.seasons_enabled, z.summer_target = True, 24.0
    run(z.async_evaluate())
    assert z.eff_target == 24.0
    run(z.async_set_override("cool", 21.0, 60))     # boost wins
    assert z.eff_target == 21.0
    run(z.async_clear_override())
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 18.0))   # guard wins
    assert z.eff_target == 18.0 and z.status == "guard_critical"


def test_setting_season_targets_rounds_to_whole_degrees():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = _season_zone(h, "summer")
    run(z.async_set_summer_target(24.6))
    run(z.async_set_winter_target(19.4))
    assert z.summer_target == 25.0 and z.winter_target == 19.0


def test_shoulder_season_defaults_to_auto_and_uses_its_own_target():
    h = make_hass()
    h.states.set("sensor.room", 21.0)            # inside the band: 22 target, deadband 2 -> no heating yet
    h.states.set("climate.ac", "off", dict(AC))
    m = str(_this_month())
    z = zone(h, summer_months=[], winter_months=[], shoulder_months=[m])
    z.mode = "off"
    z.seasons_enabled, z.shoulder_target, z.deadband = True, 22.0, 2.0
    run(z.async_evaluate())
    assert z.active_season["name"] == "shoulder" and z.active_season["mode"] == "auto"
    assert z.eff_target == 22.0
    assert z.status == "idle"                    # mild drop (1 degree) does not run the unit
    h.states.set("sensor.room", 19.5)            # now a full deadband below target -> heats
    run(z.async_evaluate())
    assert z.status == "heating"


def test_shoulder_target_rounds_and_summer_beats_shoulder():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    m = str(_this_month())
    z = zone(h, summer_months=[m], winter_months=[], shoulder_months=[m])
    z.seasons_enabled = True
    run(z.async_set_shoulder_target(21.6))
    assert z.shoulder_target == 22.0
    run(z.async_evaluate())
    assert z.active_season["name"] == "summer"


def _repair_hass(monkeypatch, *entries):
    from custom_components.home_aircon_driver import repair

    h = make_hass()
    updated = []

    def update(entry, options):
        entry.options = options
        updated.append(entry.entry_id)

    h.config_entries = SimpleNamespace(async_entries=lambda domain: list(entries), async_update_entry=update)
    reg = SimpleNamespace(
        async_get=lambda eid: SimpleNamespace(platform="home_aircon_driver") if eid == "climate.mine" else None,
        async_get_entity_id=lambda *a: None,
    )
    monkeypatch.setattr(repair, "_registry", lambda hass: reg)
    return h, updated, repair


def _entry_with(entry_id, **options):
    return SimpleNamespace(entry_id=entry_id, options=options, data={})


def test_replace_entity_updates_every_zone_that_uses_it(monkeypatch):
    a = _entry_with("a", climates=["climate.ac_me"])
    b = _entry_with("b", climates=["climate.ac_me"])
    c = _entry_with("c", climates=["climate.else"])
    h, updated, repair = _repair_hass(monkeypatch, a, b, c)
    h.states.set("climate.new", "off")
    assert repair.async_replace_entity(h, "climate.ac_me", "climate.new") == 2
    assert updated == ["a", "b"] and a.options["climates"] == ["climate.new"]


def test_replace_entity_rejects_bad_choices(monkeypatch):
    import pytest
    from homeassistant.exceptions import HomeAssistantError

    a = _entry_with("a", climates=["climate.ac_me"])
    h, updated, repair = _repair_hass(monkeypatch, a)
    h.states.set("sensor.x", 1)
    h.states.set("climate.mine", "off")
    h.states.set("climate.new", "off")
    for old, new in (
        ("climate.ac_me", "sensor.x"),        # wrong kind
        ("climate.ac_me", "climate.mine"),    # our own thermostat
        ("climate.ac_me", "climate.ghost"),   # does not exist
        ("climate.unused", "climate.new"),    # nothing uses it
    ):
        with pytest.raises(HomeAssistantError):
            repair.async_replace_entity(h, old, new)
    assert updated == []


def test_rename_is_followed(monkeypatch):
    a = _entry_with("a", temperature_sensors=["sensor.kitchen"])
    h, updated, repair = _repair_hass(monkeypatch, a)
    repair.async_handle_registry_update(
        h, SimpleNamespace(data={"action": "update", "old_entity_id": "sensor.kitchen", "entity_id": "sensor.kitchen_temp"})
    )
    assert a.options["temperature_sensors"] == ["sensor.kitchen_temp"]
    repair.async_handle_registry_update(h, SimpleNamespace(data={"action": "update", "entity_id": "sensor.kitchen_temp"}))
    assert updated == ["a"]                   # other registry edits are ignored


def _running_zone(h):
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "cool", 22.0
    run(z.async_evaluate())
    assert z.status == "cooling"
    return z


def test_minimum_run_time_then_minimum_rest():
    h = make_hass()
    z = _running_zone(h)
    h.states.set("sensor.room", 21.9)            # target reached seconds after starting
    run(z.async_evaluate())
    assert z.status == "cooling" and z.hold == "run"
    assert "minimum run time" in z.reason
    z._started_at -= 600                         # ...now it has run long enough
    run(z.async_evaluate())
    assert z.status == "idle" and z.action == "idle"
    h.states.set("sensor.room", 26.0)            # hot again straight away
    run(z.async_evaluate())
    assert z.status == "waiting" and z.action == "idle"
    assert "compressor rest" in z.reason
    z._stopped_at -= 600
    run(z.async_evaluate())
    assert z.status == "cooling"


def test_off_stops_at_once_and_says_since_when():
    h = make_hass()
    z = _running_zone(h)
    run(z.async_set_mode("off"))
    assert z.action == "idle" and z.status == "off"
    assert z.reason.startswith("Mode is Off (since ")


def test_reason_for_idle_and_cooling():
    h = make_hass()
    z = _running_zone(h)
    assert z.reason == "Cooling: 25.0° now, runs until 22°."
    h2 = make_hass()
    h2.states.set("sensor.room", 22.5)
    h2.states.set("climate.ac", "off", dict(AC))
    z2 = zone(h2)
    z2.mode, z2.target, z2.deadband = "cool", 22.0, 2.0
    run(z2.async_evaluate())
    assert z2.reason == "Idle: 22.5° now. Cooling starts at 24°."


def test_protection_can_be_switched_off():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h, min_run_min=0, min_rest_min=0)
    z.mode, z.target = "cool", 22.0
    run(z.async_evaluate())
    h.states.set("sensor.room", 21.9)
    run(z.async_evaluate())
    assert z.status == "idle"
    h.states.set("sensor.room", 26.0)
    run(z.async_evaluate())
    assert z.status == "cooling"


# ---- follow a unit switched on / off by hand ----
def _manual_zone(h, room=25.0, mode="off", **extra):
    h.states.set("sensor.room", room)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h, follow_manual=True, **extra)
    z.mode, z.target, z.deadband = mode, 23.0, 2.0
    run(z.async_evaluate())
    assert z.action == "idle"
    return z


def test_unit_switched_on_by_hand_runs_to_target_then_stops():
    h = make_hass()
    z = _manual_zone(h)
    h.states.set("climate.ac", "cool", dict(AC))          # someone presses the wall panel
    h.services.calls.clear()
    run(z.async_evaluate())
    assert z.status == "override_cool" and z.override["target"] == 23.0 and z.override["manual"]
    assert z.reason.startswith("Switched on by hand: cooling to 23")
    assert not any(c[1] == "set_hvac_mode" for c in h.services.calls)   # not switched back off
    h.states.set("sensor.room", 23.0)                       # target reached
    h.services.calls.clear()
    run(z.async_evaluate())
    assert z.override is None and z.action == "idle"
    assert ("climate", "set_hvac_mode", {"entity_id": "climate.ac", "hvac_mode": "off"}) in h.services.calls


def test_hand_switch_on_is_ignored_unless_the_option_is_on():
    h = make_hass()
    h.states.set("sensor.room", 25.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "off", 23.0
    run(z.async_evaluate())
    h.states.set("climate.ac", "cool", dict(AC))
    run(z.async_evaluate())
    assert z.override is None and z.action == "idle" and z.status == "off"


def test_unit_switched_off_by_hand_cancels_the_run_and_stays_off():
    h = make_hass()
    z = _manual_zone(h)
    h.states.set("climate.ac", "cool", dict(AC))
    run(z.async_evaluate())
    assert z.override is not None
    h.states.set("climate.ac", "off", dict(AC))            # ...and off again by hand
    h.services.calls.clear()
    run(z.async_evaluate())
    assert z.override is None and z.action == "idle" and z.status == "held_off"
    assert not any(c[1] == "set_hvac_mode" for c in h.services.calls)


def _cooling_then_switched_off(h, **opts):
    h.states.set("sensor.room", 26.0)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h, min_rest_min=0, min_run_min=0, **opts)
    z.mode, z.target, z.deadband = "cool", 23.0, 2.0
    run(z.async_evaluate())
    assert z.status == "cooling"
    h.states.set("climate.ac", "cool", dict(AC))           # the unit obeys the driver
    run(z.async_evaluate())
    assert z.status == "cooling" and z.held_off_at is None  # the driver's own start is not "by hand"
    h.states.set("climate.ac", "off", dict(AC))            # switched off outside the driver
    h.services.calls.clear()
    run(z.async_evaluate())
    return z


def test_unit_switched_off_by_hand_is_left_alone_for_the_pause():
    """No option needed: off by hand is an instruction, not a fault to correct."""
    h = make_hass()
    z = _cooling_then_switched_off(h)
    assert z.status == "held_off" and z.action == "idle"
    assert z.reason.startswith("Switched off by hand at ")
    h.states.set("sensor.room", 29.0)                       # hotter still: stays off during the pause
    z._last_cmd.clear()                                     # (even once the resend window has passed)
    run(z.async_evaluate())
    assert z.status == "held_off" and "min more" in z.reason and "25° or warmer" in z.reason
    assert not any(c[1] == "set_hvac_mode" and c[2]["hvac_mode"] == "cool" for c in h.services.calls)


def test_after_the_pause_cooling_restarts_only_past_the_deadband():
    h = make_hass()
    z = _cooling_then_switched_off(h)                       # target 23, deadband 2
    h.states.set("sensor.room", 24.0)
    z.held_off_at -= 31 * 60                                # the 30 minute pause is over
    run(z.async_evaluate())
    assert z.held_off_at is None and z.status == "idle"     # 24 < 25: stays off
    h2 = make_hass()
    z2 = _cooling_then_switched_off(h2)
    z2.held_off_at -= 29 * 60                               # not yet
    run(z2.async_evaluate())
    assert z2.status == "held_off"
    z2.held_off_at -= 2 * 60                                # room is still 26 >= 25
    run(z2.async_evaluate())
    assert z2.status == "cooling"
    h3 = make_hass()
    z3 = _cooling_then_switched_off(h3, hand_off_min=120)   # the pause is adjustable
    z3.held_off_at -= 60 * 60
    run(z3.async_evaluate())
    assert z3.status == "held_off"


def test_picking_a_mode_or_a_boost_or_switching_on_ends_the_hold():
    h = make_hass()
    z = _cooling_then_switched_off(h)
    run(z.async_set_mode("cool"))                           # same mode tapped again
    assert z.held_off_at is None and z.status == "cooling"
    h2 = make_hass()
    z2 = _cooling_then_switched_off(h2)
    run(z2.async_set_override("cool", 22.0, 60))
    assert z2.status == "override_cool"
    h3 = make_hass()
    z3 = _cooling_then_switched_off(h3)
    run(z3.async_evaluate())                                # driver now asks the unit for off
    h3.states.set("climate.ac", "cool", dict(AC))           # switched back on by hand
    run(z3.async_evaluate())
    assert z3.held_off_at is None and z3.status == "cooling"


def test_tank_guard_overrides_a_hand_switch_off():
    h = make_hass()
    z = _cooling_then_switched_off(h)
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 20.0))
    assert z.status == "guard_critical" and z.action == "cool"


def test_tank_guard_beats_a_hand_switch_and_manual_flag_survives_restore():
    h = make_hass()
    z = _manual_zone(h)
    h.states.set("climate.ac", "cool", dict(AC))
    run(z.async_evaluate())
    until = z.override["until"]
    run(z.async_set_guard("g1", LEVEL_CRITICAL, 22.0, 20.0))
    assert z.status == "guard_critical"
    z2 = zone(make_hass())
    z2.restore_override({"kind": "cool", "target": 23.0, "until": until, "manual": True})
    assert z2.override["manual"] is True


# ---- a sensor that has only just gone quiet ----
def _quiet_zone(h, last, mode="cool", target=25.0, deadband=2.0):
    h.states.set("sensor.room", last)
    h.states.set("climate.ac", "off", {**AC, "current_temperature": None})
    z = zone(h, min_run_min=0, min_rest_min=0)
    z.mode, z.target, z.deadband = mode, target, deadband
    run(z.async_evaluate())
    h.states.set("sensor.room", last, age_s=99999)      # sensor goes quiet
    h.services.calls.clear()
    run(z.async_evaluate())
    return z


def test_quiet_sensor_below_target_keeps_the_unit_off():
    h = make_hass()
    z = _quiet_zone(h, 23.3)                             # 23.3 in a room set to cool at 27
    assert z.status == "sensor_lost" and z.action == "idle" and z.blind is False
    assert not any(c[1] == "set_hvac_mode" and c[2]["hvac_mode"] == "cool" for c in h.services.calls)
    assert "The last one was 23.3" in z.reason and "stays off" in z.reason


def test_quiet_sensor_hands_over_to_the_unit_after_three_hours():
    h = make_hass()
    z = _quiet_zone(h, 23.3)
    z._last_good = (23.3, z._last_good[1] - 3 * 3600)
    run(z.async_evaluate())
    assert z.status == "lost_cool" and z.blind is True


def test_quiet_sensor_that_was_calling_for_cooling_keeps_cooling():
    h = make_hass()
    z = _quiet_zone(h, 28.0)                             # was already cooling (28 >= 27)
    assert z.status == "lost_cool" and z.blind is True
    h2 = make_hass()
    z2 = _quiet_zone(h2, 19.0, mode="auto", target=23.0, deadband=3.0)
    assert z2.status == "lost_heat"                      # auto: 19 <= 20 calls for heat


# ---- a steady reading is not a dead sensor ----
def _one_device(monkeypatch):
    from custom_components.home_aircon_driver import controllers
    monkeypatch.setattr(
        controllers, "device_siblings",
        lambda hass, eid: ["sensor.room_humidity", "sensor.room_battery"] if eid == "sensor.room" else [],
    )


def test_steady_temperature_is_alive_while_the_device_still_reports(monkeypatch):
    _one_device(monkeypatch)
    h = make_hass()
    h.states.set("sensor.room", 23.3, age_s=3 * 3600)        # temperature flat for 3 hours
    h.states.set("sensor.room_humidity", 46.2, age_s=120)    # humidity moved 2 minutes ago
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "cool", 25.0
    run(z.async_evaluate())
    assert z.temp_source == "sensors" and z.temperature == 23.3
    assert z.problems == [] and z.status == "idle"


def test_whole_device_silent_is_still_a_dropout(monkeypatch):
    _one_device(monkeypatch)
    h = make_hass()
    h.states.set("sensor.room", 23.3, age_s=3 * 3600)
    h.states.set("sensor.room_humidity", 46.2, age_s=3 * 3600)
    h.states.set("sensor.room_battery", "unavailable")       # an unavailable sibling proves nothing
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode = "cool"
    run(z.async_evaluate())
    assert z.temp_source != "sensors"
    assert [p["kind"] for p in z.problems if p["entity"] == "sensor.room"] == ["silent"]


def test_zha_radio_last_seen_keeps_a_flat_sensor_alive(monkeypatch):
    """Temperature and humidity both flat for hours, but the radio heard the device 2 minutes ago."""
    from custom_components.home_aircon_driver import controllers
    _one_device(monkeypatch)
    heard = {"at": time.time() - 120}
    monkeypatch.setattr(controllers, "radio_last_seen", lambda hass, eid: heard["at"] if eid == "sensor.room" else None)
    h = make_hass()
    h.states.set("sensor.room", 22.7, age_s=3 * 3600)
    h.states.set("sensor.room_humidity", 50.2, age_s=3 * 3600)
    h.states.set("climate.ac", "off", dict(AC))
    z = zone(h)
    z.mode, z.target = "auto", 23.0
    run(z.async_evaluate())
    assert z.temp_source == "sensors" and z.temperature == 22.7 and z.problems == []
    heard["at"] = time.time() - 3 * 3600                     # the radio has not heard it either
    run(z.async_evaluate())
    assert [p["kind"] for p in z.problems] == ["silent"]
    h.states.set("sensor.room", "unavailable")               # an old radio time never revives a dead entity
    heard["at"] = time.time()
    run(z.async_evaluate())
    assert z.temp_source != "sensors"


def test_radio_last_seen_is_none_without_zha():
    from custom_components.home_aircon_driver.controllers import radio_last_seen
    assert radio_last_seen(make_hass(), "sensor.room") is None
