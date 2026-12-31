<p align="center"><img src="custom_components/home_aircon_driver/brand/logo.png" width="140" alt="Home Aircon Driver"></p>

# Home Aircon Driver

Home Assistant integration (HACS) that drives house heating and cooling from
**your own temperature sensors** — no YAML — and protects fish tanks from
heat soak by cooling the house when tank water gets hot.

Same approach as [ha-feedandwater-cards](https://github.com/markosharknz1/ha-feedandwater-cards):
config-flow entity pickers, one config entry per thing, rewire later via Options.

## Two kinds of entry

**Zone** — a room or area.
- Pick one or more temperature sensors (e.g. Zigbee). They are averaged; stale or
  unavailable ones are ignored.
- Pick outputs: climate units, heater switches, cooler/fan switches.
- A sensor counts as alive while its device is checking in: for ZHA sensors the driver reads the time the Zigbee radio last heard the device, and for any sensor it also counts other entities on the same device updating (humidity, battery, signal). Home Assistant does not refresh a temperature that has not changed, so a steady room is not mistaken for a dead sensor.
- The unit's own reading is only a fallback if every sensor goes quiet, corrected by the gap the driver measured between the unit and your sensors while both worked (a unit that reads 3 degrees cold is read 3 degrees up), and only while that gap is within 4 degrees; a ducted return sensor can read the hot roof space, so otherwise the zone reports *Sensors lost* instead of a wrong temperature.
- Offset correction: if the unit reads 2° cold versus your sensor, the setpoint
  sent to it is shifted so the *room* reaches the target.
- Entities: Mode (off/heat/cool/auto), Target, Deadband, Temperature, Status.

**Tank guard** — protects the tanks.
- Pick tank water sensors and the zones to cool.
- Warn (default 26 °C) and Critical (27 °C); a rising-fast tank near warn also warns early.
- Warn/critical force the chosen zones to cool at the guard's cooling target
  (defaults 22 / 18 °C), overriding mode and schedule; critical also sets high fan.
- Release needs the water to fall a margin below the threshold (hysteresis).
- **No fresh tank data = critical.** A silent sensor is never treated as fine.
- Optional notify service (e.g. `notify.mobile_app_phone`).

## Card: 24 h graph

Each zone has a **📈 24h** button: the zone temperature over the last day, the current
target as a dashed line, and shaded bands where the zone was cooling (blue) or heating
(orange). It reads Home Assistant's recorder history, so it needs the default
`recorder` (on by default).

## Thermostat entity (Mushroom, Google Home, Alexa)

Each zone also gets a standard **thermostat** (`climate.<name>_thermostat`) showing the
zone's real temperature (your sensors) and the driver's own target, with Off / Heat /
Cool / Auto and the current action. Use it in a Mushroom climate card or the stock
thermostat card, or expose it to a voice assistant. It shows what the zone is actually
doing right now (boost, then tank guard, then schedule program, then your own
mode/target), so while a program is active the target shown is the program's. Changing
the target or mode on it changes the zone's own settings. The aircon unit keeps its own
separate entity, which shows the offset-corrected setpoint the driver sends to it (so
it can differ from the zone target by design).

## When every sensor is lost

A sensor that has only just gone quiet still counts for something: if its last reading was
not calling for heating or cooling, the unit stays off. Only once the sensor has been
silent for about 3 hours does the unit take over on its own thermostat. If the room was
already being heated or cooled when the sensor dropped out, that carries on straight away.

By default a zone keeps trying instead of going idle: in **Cool** (or **Heat**) mode it
tells the aircon unit to cool (or heat) to your target and lets the **unit's own
thermostat** do the stopping. In **Auto** it picks the direction from the last good
sensor reading (and stays idle if it has none). Status shows *Sensors lost - unit
cooling*. This only applies to climate units: plain on/off switch heaters/coolers have
no thermostat to stop them, so they stay off while the driver is blind. Switch it off per
zone with *If every sensor is lost, keep cooling/heating on the unit's own thermostat*.
The unit judges by its own reading, which on a ducted system can be hot (return/roof
air), so expect it to run harder than your sensor would have asked.

## Repairing a broken entity

- **Renamed** an entity in Home Assistant? Zones and guards follow it automatically.
- **Removed and re-added** (new entity ID), or swapping hardware? The card's red warning
  line has a **Replace…** button (admins only): pick the new entity and press *Use this*.
  It updates every zone and guard that used the old one. The same thing is available as the
  `home_aircon_driver.replace_entity` action, or per zone under ⚙ Configure ->
  *Sensors, outputs and thresholds*.

## Dropout detection

Every zone and tank guard watches what it depends on and raises a **Dropout** problem
sensor (`binary_sensor.<name>_dropout`) with the details:

- a **sensor** that is unavailable, missing, or silent past its limit (per-sensor limits apply);
- an **aircon unit, switch or damper** that is unavailable or missing;
- a **unit that ignores a command**: told to change mode but still not there after 3 minutes.

An entity must be gone for 2 minutes before it counts (restarts make entities flicker);
silent sensors and ignored commands are reported straight away. The card shows a red
line per dropout under the zone or guard. Set the **Notify service** (e.g.
`notify.mobile_app_phone`) on the zone or guard to get one message when something drops
out, a reminder every 6 hours while it stays down, and one when it is back.
Home Assistant cannot tell you that Home Assistant itself is down (as happens when the
host stops): use an external check for that.

## Why is it doing that?

Each zone shows one plain line under its name saying what it is doing and why, for
example *Idle: 23.4° now. Cooling starts at 24°.*, *Mode is Off (since 3:12 pm).* or
*Reached 22°. Running about 2 min more (minimum run time).* The same text is the
`reason` attribute of the zone's Status sensor and thermostat.

## Compressor protection

A unit that has just started runs for at least **3 minutes** before the thermostat may
stop it, and a unit that has just stopped rests for at least **3 minutes** before it may
start again (status *Waiting*). Change either under ⚙ Configure -> *Sensors, outputs and
thresholds* (0 turns it off). Pressing Off, changing mode, a boost and the tank guard
still stop the unit straight away; the rest before a restart applies to everything,
including the tank guard.

## Switching the unit off by hand

If the driver is running a unit and you switch that unit off yourself (its wall panel,
its app, or its own card in Home Assistant), the driver leaves it off for **30 minutes**:
status *Paused - switched off by hand*. Then normal control resumes from idle, so with
target 23° and deadband 3° cooling restarts only if the room is 26° or warmer; otherwise
it stays off. Change the time under ⚙ Configure -> *Sensors, outputs and thresholds*
(0 = no pause). Picking a mode on the driver card (tapping the selected one is enough),
a *Cool to / Heat to*, or switching the unit on again ends the pause early. The tank
guard overrides it. To keep a zone off for good, set its mode to Off.

## Switching the unit on by hand

Off by default. Tick *If the unit is switched on by hand...* under ⚙ Configure ->
*Sensors, outputs and thresholds* and a unit switched on at its wall panel or app is no
longer switched straight back off: it runs like a boost to the zone's target (say 23°)
and then stops. This works in any mode, including Off. Only Cool and Heat are followed (and Auto, when the room
temperature is known); Dry and Fan-only are still switched off. The run is capped at
3 hours, and the tank guard overrides it.

## Target and deadband

The **deadband** is the full distance from the target, in whole degrees. Target 23°,
deadband 3° -> cooling starts at 26° and runs down to 23°; heating starts at 20° and
runs up to 23°. Auto mode does both. A smaller deadband holds the room tighter but
cycles the unit more often.

## Summer, winter and shoulder temperatures

Each zone has a **Summer target**, a **Winter target** and a **Shoulder target** (whole
degrees), and a **Seasons** switch. With Seasons on, the zone follows the summer setting in the summer
months and the winter setting in the winter months, with no schedule helper needed:
summer defaults to **Dec-Feb, cool**, winter to **Jun-Aug, heat** (southern hemisphere;
change the months and modes under ⚙ Configure -> *Summer and winter*). **Shoulder** (spring and autumn, defaults
Mar-May and Sep-Nov) defaults to **Auto**, which only heats or cools once the room strays
a full deadband from the target, so a mild overnight drop does not run the unit. Months in
none of the lists use the zone's own mode and target. A month in several lists uses
summer, then winter, then shoulder. Seasons is **off until you switch it on**. Priority: tank
guard > Cool to/Heat to boost > schedule program > season > the zone's own mode/target.
On the card the ⚙ panel has the three targets and the zone shows the active season.

## Scheduled programs (winter heating, summer cooling)

Create weekly time blocks with HA's own **Schedule helper** (Settings → Devices &
services → Helpers → Schedule). Then on a zone: ⚙ Configure → *Scheduled programs*.
Up to 3 programs per zone, each = a schedule + mode (heat/cool/auto) + target +
optional months. While a program's schedule is on (and the month matches) it replaces
the zone's own mode/target; the first matching program wins. Example: *Winter
mornings* schedule 06:00-08:00 → heat 21° in Jun-Aug; *Summer afternoons* → cool 24°
in Dec-Feb. A per-zone **Programs** switch turns them all off. Priority: tank guard >
cool/heat-to boost > program > the zone's own mode/target.

### Seeing and changing program times on the card

Tap **🕒 Times** on a zone to see each program (mode, target, months) with its weekly
times, read from the program's Schedule helper. Administrators get **Edit times**: set
start and end times per day, add or remove time blocks, copy one day to every day, then
**Save times**. The card writes the change to the Schedule helper itself, so it is the
same edit as in Settings → Helpers. An end time of 12:00 am means the end of the day.
Programs themselves (which schedule, mode, target and months) are still set under
⚙ Configure → *Scheduled programs*. A schedule defined in YAML cannot be shown or edited.
These are the driver's own programs: the timers inside the AirTouch app are not visible
to Home Assistant.

## Ducted systems (AirTouch) and room units

A ducted unit with zone dampers (e.g. the AirTouch 2+ integration: one `climate`
for the unit, one `fan` per zone) is **one Zone entry**: the unit as the climate
output, a single sensor (e.g. by the air return) as the thermostat input, and the
zone fans as *Zone dampers*. Each damper gets an on/off switch ("open this room
when the system runs"); at least one damper always stays open while running, and a
tank-guard trip opens every damper. Room split units (e.g. Mitsubishi ECHONET Lite
`climate` entities) are separate Zone entries with their own sensors. The card shows
them all.

## Sensors that report at different rates

Zigbee sensors push every few minutes; cloud or polled ones (e.g. a Red Sea
integration) may update only every few hours. Each zone/guard has a default
"treat a sensor as silent after" limit, and ⚙ Configure -> *How long before a sensor
counts as silent* sets a limit **per sensor**. With polling on, a sensor that goes quiet past half its
limit is asked to refresh (`homeassistant.update_entity`, at most once per 10
minutes per sensor) **only if you switch on *Poll quiet sensors*, which is off by default**: use it for cloud/polled sensors only. On a Zigbee sensor a refresh just re-writes the last cached value, which makes a dead sensor look alive. Freshness is
judged by `last_reported`, so a steady reading is not mistaken for a dead sensor.

## Install

HACS → Custom repositories → this repo (Integration) → install → restart →
Settings → Devices & services → Add integration → *Home Aircon Driver*.
Add your zones first, then the tank guard (it picks from existing zones).

## Roadmap

Weather-forecast pre-cooling (Met.no) and outdoor-temperature
triggers (Weathercloud), pre-heat to reach a schedule start time, solar/tariff awareness, pick-sensors-by-area.

## Status

v0.4.0: core logic and controllers unit-tested with a fake hass;
**not yet verified against a live Home Assistant** — do that before relying on
it for the tanks.
