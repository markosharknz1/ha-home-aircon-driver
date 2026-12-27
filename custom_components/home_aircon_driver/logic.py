"""Pure decision logic — no Home Assistant imports, so it is unit-testable.

Three pieces:
  * average_fresh(): combine room sensors, ignoring stale/unavailable ones.
  * GuardEvaluator: tank-water protection state machine (ok/warn/critical)
    with hysteresis, rate-of-rise detection and "silence is critical".
  * decide() / corrected_setpoint(): per-zone thermostat decision and the
    offset correction that lets an external (accurate) sensor drive a unit
    whose own reading is off.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

# Guard levels (ordered: higher = worse)
LEVEL_OK = 0
LEVEL_WARN = 1
LEVEL_CRITICAL = 2
LEVEL_NAMES = {LEVEL_OK: "ok", LEVEL_WARN: "warn", LEVEL_CRITICAL: "critical"}

# Zone actions
ACT_IDLE = "idle"
ACT_HEAT = "heat"
ACT_COOL = "cool"

# (value, last_seen_epoch_seconds[, own_max_age_seconds]); value None =
# unavailable/unknown. A sensor's own limit overrides the caller's default,
# because a Zigbee sensor and a cloud-polled one go quiet at very different rates.
Reading = tuple


def fresh_values(readings: list[Reading], now: float, max_age_s: float) -> list[float]:
    """Values that are numeric and updated within max_age_s."""
    out = []
    for r in readings:
        value, seen = r[0], r[1]
        limit = r[2] if len(r) > 2 and r[2] is not None else max_age_s
        if value is not None and (now - seen) <= limit:
            out.append(value)
    return out


def average_fresh(
    readings: list[Reading], now: float, max_age_s: float
) -> float | None:
    vals = fresh_values(readings, now, max_age_s)
    return sum(vals) / len(vals) if vals else None


@dataclass
class GuardResult:
    level: int
    hottest: float | None
    rise_per_hour: float | None
    reason: str  # ok | above_warn | rising | above_critical | no_data | holding

    @property
    def name(self) -> str:
        return LEVEL_NAMES[self.level]


class GuardEvaluator:
    """Tank-water temperature guard.

    The hottest fresh tank sensor drives the level. No fresh data at all is
    CRITICAL: a dead sensor on a tank that might be cooking is not "fine".
    Escalation is immediate; de-escalation needs the water to fall
    `hysteresis` below the threshold of the level it is leaving.
    """

    def __init__(
        self,
        warn: float = 26.0,
        critical: float = 27.0,
        hysteresis: float = 0.5,
        rise_warn_per_hour: float = 0.5,
        stale_after_s: float = 900.0,
        rise_window_s: float = 1800.0,
    ) -> None:
        self.warn = warn
        self.critical = critical
        self.hysteresis = hysteresis
        self.rise_warn_per_hour = rise_warn_per_hour
        self.stale_after_s = stale_after_s
        self.rise_window_s = rise_window_s
        self.level = LEVEL_OK
        self._history: deque[tuple[float, float]] = deque()

    def _rise(self, now: float, hottest: float) -> float | None:
        self._history.append((now, hottest))
        while self._history and now - self._history[0][0] > self.rise_window_s:
            self._history.popleft()
        t0, v0 = self._history[0]
        span = now - t0
        if span < 600:  # need >=10 min of history for a meaningful slope
            return None
        return (hottest - v0) / (span / 3600.0)

    def update(self, now: float, readings: list[Reading]) -> GuardResult:
        vals = fresh_values(readings, now, self.stale_after_s)
        if not vals:
            self._history.clear()
            self.level = LEVEL_CRITICAL
            return GuardResult(LEVEL_CRITICAL, None, None, "no_data")

        hottest = max(vals)
        rise = self._rise(now, hottest)

        if hottest >= self.critical:
            raw, reason = LEVEL_CRITICAL, "above_critical"
        elif hottest >= self.warn:
            raw, reason = LEVEL_WARN, "above_warn"
        elif (
            rise is not None
            and rise >= self.rise_warn_per_hour
            and hottest >= self.warn - 1.0
        ):
            raw, reason = LEVEL_WARN, "rising"
        else:
            raw, reason = LEVEL_OK, "ok"

        if raw >= self.level:
            self.level = raw
        else:
            leaving = self.critical if self.level == LEVEL_CRITICAL else self.warn
            if hottest < leaving - self.hysteresis:
                self.level = raw
            else:
                reason = "holding"  # still above the release margin
        return GuardResult(self.level, hottest, rise, reason)


def decide(
    temp: float,
    target: float,
    deadband: float,
    mode: str,
    current: str = ACT_IDLE,
) -> str:
    """Thermostat decision with hysteresis.

    The deadband is the full distance from the target: cooling starts at
    target + deadband and heating at target - deadband (target 23, deadband 3
    -> cools from 26, heats from 20). Once running, it continues until the
    target itself is reached, so it does not flap at the edge.
    mode: "off" | "heat" | "cool" | "auto".
    """
    half = deadband
    if mode in ("heat", "auto"):
        if temp <= target - half:
            return ACT_HEAT
        if current == ACT_HEAT and temp < target:
            return ACT_HEAT
    if mode in ("cool", "auto"):
        if temp >= target + half:
            return ACT_COOL
        if current == ACT_COOL and temp > target:
            return ACT_COOL
    return ACT_IDLE


def corrected_setpoint(
    target: float,
    sensor_temp: float | None,
    unit_temp: float | None,
    max_adjust: float = 3.0,
) -> float:
    """Setpoint to send to a unit so the room (per the accurate sensor)
    reaches `target`. If the unit reads 23 while the sensor says 25, the
    unit's 22 is the sensor's 24: send target + (unit - sensor).
    """
    if sensor_temp is None or unit_temp is None:
        return target
    adj = max(-max_adjust, min(max_adjust, unit_temp - sensor_temp))
    return target + adj


def override_reached(kind: str, temp: float | None, target: float) -> bool:
    """A "cool to X" / "heat to X" override is finished once X is reached.
    With no reading it cannot finish early (the max-minutes timeout does)."""
    if temp is None:
        return False
    return temp <= target if kind == ACT_COOL else temp >= target


PROGRAM_SLOTS = 3


def programs_from_options(cfg: dict) -> list[dict]:
    """Flat options (program1_schedule, program1_mode, program1_target,
    program1_months ...) -> ordered list of program dicts. A slot without a
    schedule is unused."""
    out = []
    for i in range(1, PROGRAM_SLOTS + 1):
        sched = cfg.get(f"program{i}_schedule")
        if not sched:
            continue
        out.append(
            {
                "slot": i,
                "schedule": sched,
                "mode": cfg.get(f"program{i}_mode") or "heat",
                "target": float(cfg.get(f"program{i}_target") or 21.0),
                "months": sorted(int(m) for m in (cfg.get(f"program{i}_months") or [])),
            }
        )
    return out


def pick_program(programs: list[dict], schedule_on: dict[str, bool], month: int) -> dict | None:
    """First program (slot order) whose schedule is on and whose months
    include `month` (empty months = all year)."""
    for p in programs:
        if schedule_on.get(p["schedule"]) and (not p["months"] or month in p["months"]):
            return p
    return None


# ---- dropout detection ------------------------------------------------------
PROBLEM_UNAVAILABLE = "unavailable"  # entity reports unavailable/unknown
PROBLEM_SILENT = "silent"            # numeric sensor alive but not reporting past its limit
PROBLEM_MISSING = "missing"          # entity no longer exists in Home Assistant
PROBLEM_NO_RESPONSE = "no_response"  # unit ignored a command we sent


def classify_input(
    state: str | None,
    last_seen: float | None,
    now: float,
    limit_s: float | None = None,
) -> str | None:
    """Why an input/output counts as dropped out, or None if it is healthy.

    state is the raw HA state string (None if the entity does not exist).
    limit_s only applies to sensors that should report regularly; outputs
    (climates, switches, dampers) pass None and are judged on availability.
    """
    if state is None:
        return PROBLEM_MISSING
    if state in ("unavailable", "unknown"):
        return PROBLEM_UNAVAILABLE
    if limit_s is not None and last_seen is not None and (now - last_seen) > limit_s:
        return PROBLEM_SILENT
    return None


def months_from_options(raw) -> list[int]:
    """Month selections are stored as strings ("12", "1"); return sorted ints."""
    out = []
    for m in raw or []:
        try:
            n = int(m)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= 12:
            out.append(n)
    return sorted(set(out))


def pick_season(
    summer_months: list[int],
    winter_months: list[int],
    month: int,
    shoulder_months: list[int] | None = None,
) -> str | None:
    """"summer", "winter", "shoulder", or None (the zone uses its own settings).
    If a month is in several lists: summer, then winter, then shoulder."""
    if month in summer_months:
        return "summer"
    if month in winter_months:
        return "winter"
    if month in (shoulder_months or []):
        return "shoulder"
    return None


# ---- repairing entity references --------------------------------------------
ENTITY_LIST_KEYS = ("temperature_sensors", "climates", "heaters", "coolers", "dampers", "tank_sensors")


def replace_in_options(options: dict, old: str, new: str) -> dict | None:
    """Return a copy of an entry's options with entity `old` swapped for `new`
    everywhere it is used, or None if the entry does not use `old`."""
    out = dict(options)
    changed = False
    for key in ENTITY_LIST_KEYS:
        ids = out.get(key)
        if ids and old in ids:
            out[key] = list(dict.fromkeys(new if e == old else e for e in ids))
            changed = True
    for i in range(1, PROGRAM_SLOTS + 1):
        key = f"program{i}_schedule"
        if out.get(key) == old:
            out[key] = new
            changed = True
    limits = out.get("sensor_timeouts")
    if limits and old in limits:
        limits = dict(limits)
        limits[new] = limits.pop(old)
        out["sensor_timeouts"] = limits
        changed = True
    return out if changed else None


# ---- compressor protection ---------------------------------------------------
def protect_compressor(
    prev: str,
    desired: str,
    may_hold_run: bool,
    now: float,
    started_at: float | None,
    stopped_at: float | None,
    min_run_s: float,
    min_rest_s: float,
) -> tuple[str, str | None, float]:
    """Stop short-cycling. Returns (action, hold, seconds_left).

    hold "run":  the thermostat wants to stop but the unit has not run for the
                 minimum time yet, so it keeps running. Only when may_hold_run:
                 Off, a mode change, a boost or the tank guard stop it at once.
    hold "rest": the unit stopped too recently to start again (this also covers
                 a heat<->cool reversal, which stops first and then rests).
    """
    if prev != ACT_IDLE and desired == ACT_IDLE and may_hold_run and started_at is not None:
        ran = now - started_at
        if ran < min_run_s:
            return prev, "run", min_run_s - ran
    if prev != ACT_IDLE and desired != ACT_IDLE and desired != prev and min_rest_s > 0:
        return ACT_IDLE, "rest", min_rest_s
    if prev == ACT_IDLE and desired != ACT_IDLE and stopped_at is not None:
        rested = now - stopped_at
        if rested < min_rest_s:
            return ACT_IDLE, "rest", min_rest_s - rested
    return desired, None, 0.0


# ---- "why is it doing that?" ---------------------------------------------------
def _about(seconds: float) -> str:
    return f"about {max(1, -(-int(seconds) // 60))} min"


def explain(
    status: str,
    action: str,
    mode: str,
    temp: float | None,
    target: float,
    deadband: float,
    hold: str | None = None,
    hold_left_s: float = 0,
    source: str | None = None,
    mode_since: str | None = None,
    manual: bool = False,
) -> str:
    """One plain sentence or two saying what the zone is doing and why."""
    tgt = f"{round(target)}°"
    now_t = "no reading" if temp is None else f"{temp:.1f}°"
    verb = "heat" if action == ACT_HEAT or status in ("override_heat", "lost_heat") else "cool"
    ing = "heating" if verb == "heat" else "cooling"
    rest = f" Starting in {_about(hold_left_s)} (compressor rest)." if hold == "rest" else ""
    using = ""
    if source == "program":
        using = " Following a schedule program."
    elif source:
        using = f" Using the {source} setting."

    if status == "guard_critical":
        return f"Tank water is critical, so the zone is cooling to {tgt} to protect the tanks.{rest}"
    if status == "guard_warn":
        return f"Tank water is warm, so the zone is cooling to {tgt} to protect the tanks.{rest}"
    if status in ("override_cool", "override_heat"):
        if manual:
            return f"Switched on by hand: {ing} to {tgt}, then it stops.{rest}"
        return f"Boost: {ing} to {tgt}, then back to normal.{rest}"
    if status == "outputs_lost":
        return f"Wants to {verb}, but the aircon unit is unavailable."
    if status in ("lost_cool", "lost_heat"):
        return f"No sensor reading. The unit is {ing} to {tgt} on its own thermostat.{rest}{using}"
    if status == "sensor_lost":
        return f"No sensor reading, so the zone can't decide what to do.{using}"
    if status == "off":
        return "Mode is Off" + (f" (since {mode_since})." if mode_since else ".")
    if status == "waiting":
        return f"{now_t} now. Wants to {verb}, starting in {_about(hold_left_s)} (compressor rest).{using}"
    if status in ("cooling", "heating"):
        if hold == "run":
            return f"Reached {tgt}. Running {_about(hold_left_s)} more (minimum run time).{using}"
        return f"{ing.capitalize()}: {now_t} now, runs until {tgt}.{using}"
    hi, lo = f"{round(target + deadband)}°", f"{round(target - deadband)}°"
    if mode == "cool":
        return f"Idle: {now_t} now. Cooling starts at {hi}.{using}"
    if mode == "heat":
        return f"Idle: {now_t} now. Heating starts at {lo}.{using}"
    return f"Idle: {now_t} now. Cools at {hi}, heats at {lo}.{using}"
