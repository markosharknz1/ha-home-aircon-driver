import importlib.util
import pathlib
import sys

_p = pathlib.Path(__file__).parent.parent / "custom_components/home_aircon_driver/logic.py"
_s = importlib.util.spec_from_file_location("aircon_logic", _p)
logic = importlib.util.module_from_spec(_s)
sys.modules["aircon_logic"] = logic
_s.loader.exec_module(logic)

G = logic.GuardEvaluator
OK, WARN, CRIT = logic.LEVEL_OK, logic.LEVEL_WARN, logic.LEVEL_CRITICAL


def test_average_ignores_stale_and_unavailable():
    r = [(20.0, 1000), (24.0, 1000), (99.0, 0), (None, 1000)]
    assert logic.average_fresh(r, now=1100, max_age_s=300) == 22.0
    assert logic.average_fresh([(None, 1000)], 1100, 300) is None


def test_guard_levels_and_hysteresis():
    g = G(warn=26, critical=27, hysteresis=0.5)
    assert g.update(0, [(25.0, 0)]).level == OK
    assert g.update(60, [(26.2, 60)]).level == WARN
    assert g.update(120, [(27.1, 120)]).level == CRIT
    # still above 27-0.5 -> hold critical
    r = g.update(180, [(26.8, 180)])
    assert r.level == CRIT and r.reason == "holding"
    # below 26.5 -> drops to warn (still >= 26)
    assert g.update(240, [(26.3, 240)]).level == WARN
    # warn holds until below 25.5
    assert g.update(300, [(25.8, 300)]).level == WARN
    assert g.update(360, [(25.4, 360)]).level == OK


def test_guard_uses_hottest_sensor():
    g = G()
    assert g.update(0, [(24.0, 0), (27.5, 0)]).level == CRIT


def test_guard_silence_is_critical():
    g = G(stale_after_s=900)
    assert g.update(0, [(None, 0)]).reason == "no_data"
    assert g.update(2000, [(24.0, 0)]).level == CRIT  # reading too old
    # recovery once data is back and cool
    assert g.update(2100, [(24.0, 2100)]).level == OK


def test_guard_rising_rate_warns_early():
    g = G(warn=26, critical=27, rise_warn_per_hour=0.5)
    g.update(0, [(25.0, 0)])
    r = g.update(1200, [(25.5, 1200)])  # +0.5 in 20 min = 1.5 C/h, 25.5 >= 25
    assert r.level == WARN and r.reason == "rising"


def test_decide_hysteresis():
    """Deadband is the FULL distance from the target."""
    d = logic.decide
    assert d(18.9, 20, 1.0, "heat") == "heat"            # starts below target - deadband
    assert d(19.5, 20, 1.0, "heat") == "idle"            # inside the band: stays idle
    assert d(19.5, 20, 1.0, "heat", "heat") == "heat"    # but keeps heating to the target
    assert d(20.0, 20, 1.0, "heat", "heat") == "idle"
    assert d(25.1, 24, 1.0, "cool") == "cool"            # starts above target + deadband
    assert d(24.5, 24, 1.0, "cool") == "idle"
    assert d(24.5, 24, 1.0, "cool", "cool") == "cool"
    assert d(24.0, 24, 1.0, "cool", "cool") == "idle"
    assert d(10, 24, 1.0, "off") == "idle"
    assert d(30, 24, 1.0, "heat") == "idle"
    assert d(30, 24, 1.0, "auto") == "cool"
    assert d(10, 24, 1.0, "auto") == "heat"


def test_decide_example_target_23_deadband_3():
    d = logic.decide
    assert d(25.9, 23, 3, "cool") == "idle"
    assert d(26.0, 23, 3, "cool") == "cool"              # starts at 26
    assert d(24.0, 23, 3, "cool", "cool") == "cool"      # keeps going down to 23
    assert d(23.0, 23, 3, "cool", "cool") == "idle"      # stops at the target
    assert d(20.0, 23, 3, "heat") == "heat"              # heating mirrors it: 20 -> 23


def test_corrected_setpoint():
    f = logic.corrected_setpoint
    assert f(22, 25.0, 23.0) == 20.0   # unit reads cold -> aim lower
    assert f(22, 21.0, 23.0) == 24.0
    assert f(22, 30.0, 20.0) == 19.0   # clamped to -3
    assert f(22, None, 23.0) == 22


def test_programs_from_options_and_pick():
    cfg = {
        "program1_schedule": "schedule.winter_am", "program1_mode": "heat", "program1_target": 21,
        "program1_months": ["6", "7", "8"],
        "program2_schedule": "schedule.always", "program2_mode": "cool", "program2_target": 24,
    }
    progs = logic.programs_from_options(cfg)
    assert [p["slot"] for p in progs] == [1, 2] and progs[0]["months"] == [6, 7, 8]
    on = {"schedule.winter_am": True, "schedule.always": True}
    assert logic.pick_program(progs, on, 7)["mode"] == "heat"      # winter: slot 1 wins
    assert logic.pick_program(progs, on, 1)["mode"] == "cool"      # summer: slot 1 out of season
    assert logic.pick_program(progs, {"schedule.winter_am": False}, 7) is None


def test_classify_input():
    c = logic.classify_input
    assert c(None, None, 100) == "missing"
    assert c("unavailable", 90, 100) == "unavailable"
    assert c("unknown", 90, 100) == "unavailable"
    assert c("23.4", 90, 100, limit_s=60) is None
    assert c("23.4", 10, 100, limit_s=60) == "silent"
    assert c("on", None, 100) is None            # outputs: availability only


def test_months_and_pick_season():
    assert logic.months_from_options(["12", "1", "2", "x", "13"]) == [1, 2, 12]
    s, w = [12, 1, 2], [6, 7, 8]
    assert logic.pick_season(s, w, 1) == "summer"
    assert logic.pick_season(s, w, 7) == "winter"
    assert logic.pick_season(s, w, 4) is None            # shoulder month
    assert logic.pick_season([4], [4], 4) == "summer"    # overlap: summer wins


def test_pick_season_with_shoulder():
    s, w, sh = [12, 1, 2], [6, 7, 8], [3, 4, 5, 9, 10, 11]
    assert logic.pick_season(s, w, 4, sh) == "shoulder"
    assert logic.pick_season(s, w, 7, sh) == "winter"
    assert logic.pick_season(s, w, 1, sh) == "summer"
    assert logic.pick_season([4], [4], 4, [4]) == "summer"      # summer > winter > shoulder
    assert logic.pick_season([], [4], 4, [4]) == "winter"
    assert logic.pick_season(s, w, 4) is None                   # no shoulder list given


def test_replace_in_options_swaps_every_reference():
    opts = {
        "climates": ["climate.ac_me", "climate.other"],
        "temperature_sensors": ["sensor.k"],
        "program1_schedule": "schedule.old",
        "sensor_timeouts": {"sensor.k": 90},
        "notify_service": "notify.phone",
    }
    new = logic.replace_in_options(opts, "climate.ac_me", "climate.new")
    assert new["climates"] == ["climate.new", "climate.other"] and opts["climates"][0] == "climate.ac_me"
    new = logic.replace_in_options(opts, "sensor.k", "sensor.k2")
    assert new["temperature_sensors"] == ["sensor.k2"] and new["sensor_timeouts"] == {"sensor.k2": 90}
    assert logic.replace_in_options(opts, "schedule.old", "schedule.new")["program1_schedule"] == "schedule.new"
    assert logic.replace_in_options(opts, "climate.unused", "climate.new") is None
    # replacing with an entity already listed must not duplicate it
    assert logic.replace_in_options(opts, "climate.ac_me", "climate.other")["climates"] == ["climate.other"]


def test_protect_compressor():
    p = logic.protect_compressor
    # thermostat wants to stop after 60 s of a 180 s minimum run -> keeps running
    assert p("cool", "idle", True, 1060, 1000, None, 180, 180) == ("cool", "run", 120)
    assert p("cool", "idle", True, 1200, 1000, None, 180, 180) == ("idle", None, 0.0)
    # Off / guard / boost (may_hold_run False) stop at once
    assert p("cool", "idle", False, 1060, 1000, None, 180, 180) == ("idle", None, 0.0)
    # restart too soon after stopping -> rests
    assert p("idle", "cool", True, 1060, None, 1000, 180, 180) == ("idle", "rest", 120)
    assert p("idle", "cool", True, 1200, None, 1000, 180, 180) == ("cool", None, 0.0)
    assert p("idle", "cool", True, 1060, None, None, 180, 180) == ("cool", None, 0.0)   # never ran
    # heat -> cool reversal stops first
    assert p("heat", "cool", False, 1060, 1000, None, 180, 180) == ("idle", "rest", 180)
    # protection switched off
    assert p("cool", "idle", True, 1001, 1000, None, 0, 0) == ("idle", None, 0.0)
    assert p("heat", "cool", False, 1001, 1000, None, 0, 0) == ("cool", None, 0.0)


def test_explain():
    e = logic.explain
    assert e("idle", "idle", "cool", 23.4, 22, 2) == "Idle: 23.4° now. Cooling starts at 24°."
    assert e("idle", "idle", "auto", 22.0, 22, 2) == "Idle: 22.0° now. Cools at 24°, heats at 20°."
    assert e("cooling", "cool", "cool", 25.9, 22, 2) == "Cooling: 25.9° now, runs until 22°."
    assert e("cooling", "cool", "cool", 21.9, 22, 2, "run", 100) == "Reached 22°. Running about 2 min more (minimum run time)."
    assert e("waiting", "cool", "cool", 24.5, 22, 2, "rest", 61) == "24.5° now. Wants to cool, starting in about 2 min (compressor rest)."
    assert e("off", "idle", "off", 28.0, 22, 2, mode_since="3:12 pm") == "Mode is Off (since 3:12 pm)."
    assert e("off", "idle", "off", 28.0, 22, 2) == "Mode is Off."
    assert "unavailable" in e("outputs_lost", "cool", "cool", 28.0, 22, 2)
    assert e("lost_cool", "cool", "cool", None, 22, 2).startswith("No sensor reading. The unit is cooling to 22°")
    assert e("guard_critical", "cool", "cool", 25.0, 18, 2).startswith("Tank water is critical")
    assert e("idle", "idle", "cool", 23.0, 24, 1, source="summer").endswith("Using the summer setting.")
