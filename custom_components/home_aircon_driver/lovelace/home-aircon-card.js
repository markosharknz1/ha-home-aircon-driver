/*
 * Home Aircon Driver card
 * -----------------------
 * Native Lovelace card for the home_aircon_driver integration. Discovers
 * zones and tank guards from HA's entity registry (platform ===
 * "home_aircon_driver"), so the common case needs zero configuration:
 *
 *   type: custom:home-aircon-card          # every zone, one compact row each
 *
 * Optional config:
 *   zones: [lounge, bedroom]   # limit to specific zone slugs
 *   title: House climate       # optional heading
 *
 * Each zone is ONE compact block: temperature, status chip, a mode switch
 * (Off/Heat/Cool/Auto), the target, and two one-shot buttons:
 *   "Cool to..." / "Heat to..."  -> run until the zone reaches X, then
 *   drop back to normal automatically (home_aircon_driver.set_override).
 * A tank guard shows as a banner: green when fine, amber on warn, pulsing
 * red on critical (zones are being force-cooled).
 */

const ZONE_SUFFIXES = {
  sensor: ["temperature", "status", "override"],
  binary_sensor: ["dropout"],
  select: ["mode"],
  number: ["target", "deadband"],
};
const GUARD_SUFFIXES = { sensor: ["level", "hottest"], binary_sensor: ["dropout"] };
const MODES = [
  ["off", "Off"],
  ["heat", "Heat"],
  ["cool", "Cool"],
  ["auto", "Auto"],
];
const DURATIONS = [
  [60, "1 h"],
  [120, "2 h"],
  [180, "3 h"],
];
const STATUS_TEXT = {
  off: "Off",
  idle: "Idle",
  heating: "Heating",
  cooling: "Cooling",
  guard_warn: "Tank warning - cooling",
  guard_critical: "TANK CRITICAL - cooling",
  sensor_lost: "Sensors lost",
  override_cool: "Cooling (boost)",
  override_heat: "Heating (boost)",
  outputs_lost: "Unit unavailable",
  lost_cool: "Sensors lost - unit cooling",
  lost_heat: "Sensors lost - unit heating",
  waiting: "Waiting",
  held_off: "Paused - switched off by hand",
};
const STATUS_KIND = {
  heating: "heat",
  override_heat: "heat",
  cooling: "cool",
  override_cool: "cool",
  guard_warn: "warn",
  guard_critical: "crit",
  sensor_lost: "warn",
  outputs_lost: "crit",
  lost_cool: "cool",
  lost_heat: "heat",
};

const esc = (s) =>
  String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const num = (st) => {
  if (!st) return null;
  const v = parseFloat(st.state);
  return Number.isNaN(v) ? null : v;
};
const fmt = (v) => (v === null ? "--" : v.toFixed(1));
const fmt0 = (v) => (v === null || Number.isNaN(v) ? "--" : String(Math.round(v)));  // settings: whole degrees

const fmtLeft = (ts) => {
  const ms = ts * 1000 - Date.now();
  if (!(ms > 0)) return "ending";
  const m = Math.round(ms / 60000);
  return m >= 60 ? `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m` : `${m}m`;
};

// Shared by the card and its editor.
function discover(hass, slugFilter) {
  if (!hass || !hass.entities) return { zones: [], guards: [] };
  const want = slugFilter && slugFilter.length ? new Set(slugFilter.map(String)) : null;
  const items = new Map(); // slug -> {slug, name, kind, e: {suffix: entity_id}}
  for (const [entityId, entry] of Object.entries(hass.entities)) {
    if (entry.platform !== "home_aircon_driver") continue;
    const dot = entityId.indexOf(".");
    const domain = entityId.slice(0, dot);
    const objectId = entityId.slice(dot + 1);
    const table = { ...ZONE_SUFFIXES };
    for (const [d, sufs] of Object.entries(GUARD_SUFFIXES)) table[d] = [...(table[d] || []), ...sufs];
    for (const suffix of table[domain] || []) {
      if (!objectId.endsWith("_" + suffix)) continue;
      const slug = objectId.slice(0, objectId.length - suffix.length - 1);
      if (!slug) break;
      if (!items.has(slug)) {
        const device = entry.device_id && hass.devices ? hass.devices[entry.device_id] : null;
        items.set(slug, { slug, name: device ? device.name_by_user || device.name : slug, e: {} });
      }
      items.get(slug).e[suffix] = entityId;
      break;
    }
  }
  const all = [...items.values()];
  const byName = (a, b) => a.name.localeCompare(b.name);
  const zones = all.filter((i) => i.e.status).sort(byName);
  const guards = all.filter((i) => i.e.level).sort(byName);
  return { zones: want ? zones.filter((z) => want.has(z.slug)) : zones, guards };
}

const MONTH_NAMES = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
// [12, 1, 2] -> "Dec–Feb"; months that are not one run are listed.
function monthsLabel(ms) {
  if (!Array.isArray(ms) || !ms.length) return "";
  const set = new Set(ms);
  if (set.size === 12) return "All year";
  const starts = [...set].filter((m) => !set.has(m === 1 ? 12 : m - 1));
  if (starts.length === 1) {
    const s0 = starts[0];
    let e = s0;
    while (set.has(e === 12 ? 1 : e + 1)) e = e === 12 ? 1 : e + 1;
    return s0 === e ? MONTH_NAMES[s0] : MONTH_NAMES[s0] + "–" + MONTH_NAMES[e];
  }
  return [...set].sort((a, b) => a - b).map((m) => MONTH_NAMES[m]).join(", ");
}

// ---- program times (Home Assistant schedule helpers) ------------------
const DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
const DAY_SHORT = { monday: "Mon", tuesday: "Tue", wednesday: "Wed", thursday: "Thu", friday: "Fri", saturday: "Sat", sunday: "Sun" };
const hm = (s) => String(s || "").slice(0, 5); // "06:00:00" -> "06:00"
const toMin = (s) => {
  const [h, m] = hm(s).split(":").map(Number);
  return h * 60 + m;
};
const fromMin = (n) => String(Math.floor(n / 60)).padStart(2, "0") + ":" + String(n % 60).padStart(2, "0");
// An end time of 00:00 in the editor means the end of the day (stored as 24:00).
const endMin = (s) => (toMin(s) === 0 ? 1440 : toMin(s));
function clock(s) {
  const t = hm(s);
  if (t === "24:00") return "midnight";
  const [h, m] = t.split(":").map(Number);
  return new Date(2000, 0, 1, h, m).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}
const blocksText = (blocks) => blocks.map((b) => `${clock(b.from)}–${clock(b.to)}`).join(" · ");
// {monday:[{from,to}],...} -> [["Mon–Fri", "6:00 am–8:00 am"], ["Sat–Sun", "no times"]]
function weekSummary(days) {
  const key = (d) => JSON.stringify((days[d] || []).map((b) => [hm(b.from), hm(b.to)]));
  const out = [];
  let i = 0;
  while (i < 7) {
    let j = i;
    while (j + 1 < 7 && key(DAYS[j + 1]) === key(DAYS[i])) j++;
    const label = i === 0 && j === 6 ? "Every day" : i === j ? DAY_SHORT[DAYS[i]] : DAY_SHORT[DAYS[i]] + "–" + DAY_SHORT[DAYS[j]];
    const blocks = days[DAYS[i]] || [];
    out.push([label, blocks.length ? blocksText(blocks) : "no times"]);
    i = j + 1;
  }
  return out;
}
// Stored schedule -> editor copy ("HH:MM", end of day shown as 00:00).
function toEditDays(item) {
  const out = {};
  for (const d of DAYS) {
    out[d] = ((item && item[d]) || []).map((b) => {
      const e = { from: hm(b.from), to: hm(b.to) === "24:00" ? "00:00" : hm(b.to) };
      if (b.data) e.data = b.data;
      return e;
    });
  }
  return out;
}
// Returns a message for the first problem, or null when the week is valid.
function validateDays(days) {
  for (const d of DAYS) {
    const blocks = [...(days[d] || [])];
    for (const b of blocks) {
      if (!/^\d\d:\d\d$/.test(b.from || "") || !/^\d\d:\d\d$/.test(b.to || "")) return `${DAY_SHORT[d]}: fill in both times.`;
      if (toMin(b.from) >= endMin(b.to)) return `${DAY_SHORT[d]}: the end time must be after the start time.`;
    }
    blocks.sort((a, b) => toMin(a.from) - toMin(b.from));
    for (let i = 1; i < blocks.length; i++) {
      if (toMin(blocks[i].from) < endMin(blocks[i - 1].to)) return `${DAY_SHORT[d]}: two time blocks overlap.`;
    }
  }
  return null;
}
// Editor copy -> what schedule/update expects.
function toStorageDays(days) {
  const out = {};
  for (const d of DAYS) {
    out[d] = [...(days[d] || [])]
      .sort((a, b) => toMin(a.from) - toMin(b.from))
      .map((b) => {
        const e = { from: b.from + ":00", to: endMin(b.to) === 1440 ? "24:00:00" : b.to + ":00" };
        if (b.data) e.data = b.data;
        return e;
      });
  }
  return out;
}

class HomeAirconCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._ui = {}; // slug -> {panel: 'cool'|'heat'|'settings'|'graph'|null, x, mins}
    this._hist = {}; // slug -> {at, temp: [[ms, v]], status: [[ms, state]], loading}
    this._sig = "";
    this._timer = null;
    this.shadowRoot.addEventListener("click", (ev) => this._onClick(ev));
    this.shadowRoot.addEventListener("change", (ev) => {
      if (this._repair && ev.target.matches && ev.target.matches("select.pick")) this._repair.choice = ev.target.value;
      if (ev.target.matches && ev.target.matches("input.tm")) this._onTime(ev.target);
    });
    this._sched = null; // {loading, error, byEntity: {schedule entity -> stored schedule | null}}
    this._repair = null; // {old, choice, error} while picking a replacement
  }

  static getConfigElement() {
    return document.createElement("home-aircon-card-editor");
  }
  static getStubConfig() {
    return {};
  }

  setConfig(config) {
    this._config = config || {};
    this._sig = "";
    this._render();
  }

  getCardSize() {
    return 3;
  }

  set hass(hass) {
    this._hass = hass;
    const { zones, guards } = discover(hass, this._config && this._config.zones);
    this._found = { zones, guards };
    let sig = [...zones, ...guards]
      .flatMap((i) => Object.values(i.e))
      .map((id) => {
        const s = hass.states[id];
        return s ? s.state + (s.attributes.reason || "") + JSON.stringify(s.attributes.until_ts || "") + (s.attributes.problems ? JSON.stringify(s.attributes.problems.map((p) => p.entity + p.kind)) : "") : "-";
      })
      .join("|");
    const dsig = zones
      .flatMap((z) => this._dampers(z))
      .map((id) => (hass.states[id] ? hass.states[id].state : "-"))
      .join("");
    sig += "#" + dsig + zones.map((z) => { const p = hass.states["switch." + z.slug + "_programs"]; const st = hass.states[z.e.status]; return (p ? p.state + JSON.stringify(p.attributes.programs || "") : "") + JSON.stringify((st && st.attributes.program) || "") + JSON.stringify((st && st.attributes.season) || "") + ((hass.states["switch." + z.slug + "_seasons"] || {}).state || "") + ((hass.states["number." + z.slug + "_summer_target"] || {}).state || "") + ((hass.states["number." + z.slug + "_winter_target"] || {}).state || "") + ((hass.states["number." + z.slug + "_shoulder_target"] || {}).state || ""); }).join("");
    if (sig !== this._sig && !this._busy()) {
      this._sig = sig;
      this._render();
    }
  }

  connectedCallback() {
    // Remaining-time labels tick locally; no polling of HA.
    this._timer = setInterval(() => {
      if (this._hasOverride && !this._busy()) this._render();
    }, 30000);
  }
  disconnectedCallback() {
    clearInterval(this._timer);
  }

  // True while a picker or the times editor is open: a redraw would wipe what is being typed.
  _busy() {
    return !!this._repair || Object.values(this._ui).some((u) => u.edit);
  }

  // ---- program times -------------------------------------------------
  _programs(z) {
    const sw = this._state("switch." + z.slug + "_programs");
    return (sw && sw.attributes.programs) || [];
  }

  // Load the weekly times of every schedule helper the zones' programs use.
  async _fetchSched() {
    const s = (this._sched = this._sched || { byEntity: {} });
    if (s.loading) return;
    s.loading = true;
    s.error = null;
    try {
      const items = await this._hass.callWS({ type: "schedule/list" });
      const wanted = new Set((this._found.zones || []).flatMap((z) => this._programs(z).map((p) => p.schedule)));
      for (const eid of wanted) {
        let item = null;
        try {
          const reg = await this._hass.callWS({ type: "config/entity_registry/get", entity_id: eid });
          item = items.find((it) => it.id === reg.unique_id) || null;
        } catch (err) {
          item = null; // not in the registry: a YAML schedule, which cannot be edited from here
        }
        if (!item) {
          const st = this._state(eid);
          const name = st && st.attributes.friendly_name;
          const same = items.filter((it) => it.name === name);
          if (name && same.length === 1) item = same[0];
        }
        s.byEntity[eid] = item;
      }
      s.at = Date.now();
    } catch (err) {
      s.error = String((err && err.message) || err);
    }
    s.loading = false;
    this._render();
  }

  _onTime(el) {
    const u = this._ui[el.dataset.slug];
    const b = u && u.edit && (u.edit.days[el.dataset.day] || [])[parseInt(el.dataset.i, 10)];
    if (b) b[el.dataset.k] = el.value;
  }

  // Copy whatever is in the time boxes into the edit state before a redraw.
  _syncTimes() {
    this.shadowRoot.querySelectorAll("input.tm").forEach((el) => this._onTime(el));
  }

  async _saveSched(u) {
    const e = u.edit;
    this._syncTimes();
    e.error = validateDays(e.days);
    const item = this._sched && this._sched.byEntity[e.eid];
    if (!e.error && !item) e.error = "This schedule can't be edited from here.";
    if (e.error) {
      this._render();
      return;
    }
    e.saving = true;
    this._render();
    try {
      const msg = { type: "schedule/update", schedule_id: item.id, name: item.name, ...toStorageDays(e.days) };
      if (item.icon) msg.icon = item.icon;
      const res = await this._hass.callWS(msg);
      this._sched.byEntity[e.eid] = { ...item, ...toStorageDays(e.days), ...(res || {}) };
      u.edit = null;
      this._sig = "";
    } catch (err) {
      e.saving = false;
      e.error = "Home Assistant did not save it: " + String((err && err.message) || err);
    }
    this._render();
  }

  _programsHtml(z) {
    const u = this._u(z.slug);
    const progs = this._programs(z);
    const sw = this._state("switch." + z.slug + "_programs");
    if (!progs.length) {
      return `<div class="panel progs"><span class="hint">No programs yet. Add one under Settings → Devices &amp; services → Home Aircon Driver → ⚙ Configure → Scheduled programs. A program needs a Schedule helper for its times.</span></div>`;
    }
    const s = this._sched;
    if (!s || (s.loading && !s.at)) return `<div class="panel progs"><span class="hint">Loading program times…</span></div>`;
    if (s.error) return `<div class="panel progs"><span class="hint">Program times unavailable: ${esc(s.error)}</span></div>`;
    const admin = this._hass.user && this._hass.user.is_admin;
    const off = sw && sw.state !== "on" ? `<div class="hint">Programs are switched off, so none of these are in use.</div>` : "";
    const body = progs
      .map((p) => {
        const st = this._state(p.schedule);
        const item = s.byEntity[p.schedule];
        const sname = (item && item.name) || (st && st.attributes.friendly_name) || p.schedule;
        const modeL = { heat: "Heat to", cool: "Cool to", auto: "Auto at", off: "Off" }[p.mode] || p.mode;
        const head = `<b>${esc(modeL)}${p.mode === "off" ? "" : " " + fmt0(parseFloat(p.target)) + "°"}</b>
          <span class="hint">${esc(monthsLabel(p.months) || "All year")} · ${esc(sname)}${st && st.state === "on" ? " · on now" : ""}</span>`;
        const editing = u.edit && u.edit.slot === p.slot;
        if (editing) return `<div class="pg">${`<div class="ph">${head}</div>`}${this._editHtml(z, u.edit)}</div>`;
        if (!st) return `<div class="pg"><div class="ph">${head}</div><div class="hint">${esc(p.schedule)} no longer exists.</div></div>`;
        if (!item) return `<div class="pg"><div class="ph">${head}</div><div class="hint">This schedule is defined in YAML, so its times can't be shown or edited here.</div></div>`;
        const rows = weekSummary(item)
          .map(([d, t]) => `<div class="pr"><span class="dn">${esc(d)}</span><span class="${t === "no times" ? "hint" : ""}">${esc(t)}</span></div>`)
          .join("");
        const btn = admin && !u.edit ? `<button class="chip sm" data-act="p_edit" data-slug="${z.slug}" data-slot="${p.slot}">Edit times</button>` : "";
        return `<div class="pg"><div class="ph">${head}${btn}</div>${rows}</div>`;
      })
      .join("");
    return `<div class="panel progs">${off}${body}</div>`;
  }

  _editHtml(z, e) {
    const a = (act, day, i) => `data-act="${act}" data-slug="${z.slug}" data-day="${day}"${i === undefined ? "" : ` data-i="${i}"`}`;
    const rows = DAYS.map((d) => {
      const blocks = (e.days[d] || [])
        .map(
          (b, i) => `<span class="blk">
            <input class="tm" type="time" value="${esc(b.from)}" data-slug="${z.slug}" data-day="${d}" data-i="${i}" data-k="from" aria-label="${DAY_SHORT[d]} start">
            –
            <input class="tm" type="time" value="${esc(b.to)}" data-slug="${z.slug}" data-day="${d}" data-i="${i}" data-k="to" aria-label="${DAY_SHORT[d]} end">
            <button class="x" ${a("p_del", d, i)} title="Remove this time block">✕</button></span>`
        )
        .join("");
      return `<div class="pd"><span class="dn">${DAY_SHORT[d]}</span><div class="blks">${blocks || `<span class="hint">no times</span>`}
        <span class="lnks"><button class="lnk" ${a("p_add", d)}>＋ Add time</button>
        <button class="lnk" ${a("p_copy", d)} title="Use ${DAY_SHORT[d]}'s times for every day">Copy to all days</button></span></div></div>`;
    }).join("");
    return `${rows}
      <div class="hint">An end time of 12:00 am (00:00) means the end of the day.</div>
      ${e.error ? `<div class="err">${esc(e.error)}</div>` : ""}
      <div class="pact"><button class="chip" data-act="p_cancel" data-slug="${z.slug}">Cancel</button>
      <button class="go save" data-act="p_save" data-slug="${z.slug}" ${e.saving ? "disabled" : ""}>${e.saving ? "Saving…" : "Save times"}</button></div>`;
  }

  _dampers(z) {
    const st = this._hass && z.e.status ? this._hass.states[z.e.status] : null;
    return (st && st.attributes.damper_switches) || [];
  }

  // ---- 24 h graph ----------------------------------------------------
  _parseHist(rows) {
    // history/history_during_period (minimal_response): [{s, lu|last_updated}, ...]
    return (rows || [])
      .map((r) => {
        const t = r.lu !== undefined ? r.lu * 1000 : new Date(r.last_updated).getTime();
        return [t, r.s !== undefined ? r.s : r.state];
      })
      .filter((x) => !Number.isNaN(x[0]));
  }

  async _fetchHist(z) {
    const h = (this._hist[z.slug] = this._hist[z.slug] || {});
    if (h.loading) return;
    h.loading = true;
    try {
      const end = new Date();
      const start = new Date(end.getTime() - 24 * 3600 * 1000);
      const res = await this._hass.callWS({
        type: "history/history_during_period",
        start_time: start.toISOString(),
        end_time: end.toISOString(),
        entity_ids: [z.e.temperature, z.e.status],
        minimal_response: true,
        no_attributes: true,
        significant_changes_only: false,
      });
      h.temp = this._parseHist(res[z.e.temperature])
        .map(([t, v]) => [t, parseFloat(v)])
        .filter((x) => !Number.isNaN(x[1]));
      h.status = this._parseHist(res[z.e.status]);
      h.at = Date.now();
      h.error = null;
    } catch (err) {
      h.error = String((err && err.message) || err);
    }
    h.loading = false;
    this._render();
  }

  _graphHtml(z) {
    const h = this._hist[z.slug];
    if (!h || (h.loading && !h.temp)) return `<div class="panel"><span class="hint">Loading 24 h history…</span></div>`;
    if (h.error) return `<div class="panel"><span class="hint">History unavailable: ${esc(h.error)}</span></div>`;
    const now = Date.now();
    const t0 = now - 24 * 3600 * 1000;
    const pts = (h.temp || []).filter((p) => p[0] >= t0 - 3600 * 1000);
    if (pts.length < 2) return `<div class="panel"><span class="hint">Not enough history yet.</span></div>`;
    const target = num(this._state(z.e.target));
    const vals = pts.map((p) => p[1]).concat(target === null ? [] : [target]);
    let lo = Math.floor(Math.min(...vals) - 0.5);
    let hi = Math.ceil(Math.max(...vals) + 0.5);
    if (hi - lo < 3) hi = lo + 3;
    const W = 320, H = 110, L = 26, R = 6, T = 6, B = 16;
    const X = (t) => L + ((Math.max(t, t0) - t0) / (now - t0)) * (W - L - R);
    const Y = (v) => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);

    // shaded runs: when the zone was heating / cooling
    const st = h.status || [];
    let bands = "";
    for (let i = 0; i < st.length; i++) {
      const [ta, sa] = st[i];
      const tb = i + 1 < st.length ? st[i + 1][0] : now;
      const kind = STATUS_KIND[sa];
      if (!kind || tb <= t0) continue;
      const cls = kind === "heat" ? "bh" : "bc";
      bands += `<rect class="${cls}" x="${X(ta).toFixed(1)}" y="${T}" width="${Math.max(1, X(tb) - X(ta)).toFixed(1)}" height="${H - T - B}"/>`;
    }
    let grid = "";
    for (let v = Math.ceil(lo); v <= hi; v += Math.ceil((hi - lo) / 5)) {
      grid += `<line class="gl" x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}"/><text class="gt2" x="${L - 3}" y="${(Y(v) + 2.5).toFixed(1)}" text-anchor="end">${v}°</text>`;
    }
    let xl = "";
    for (const hrs of [24, 18, 12, 6, 0]) {
      const t = now - hrs * 3600 * 1000;
      const lab = hrs === 0 ? "now" : new Date(t).toLocaleTimeString([], { hour: "numeric" });
      xl += `<text class="gt2" x="${X(t).toFixed(1)}" y="${H - 3}" text-anchor="${hrs === 0 ? "end" : hrs === 24 ? "start" : "middle"}">${lab}</text>`;
    }
    let d = "";
    pts.forEach(([t, v], i) => {
      d += (i ? "L" : "M") + X(t).toFixed(1) + " " + Y(v).toFixed(1);
    });
    d += `L${X(now).toFixed(1)} ${Y(pts[pts.length - 1][1]).toFixed(1)}`;
    const tl = target === null ? "" : `<line class="tl" x1="${L}" x2="${W - R}" y1="${Y(target).toFixed(1)}" y2="${Y(target).toFixed(1)}"/>`;
    const mn = Math.min(...pts.map((p) => p[1])), mx = Math.max(...pts.map((p) => p[1]));
    return `<div class="panel graph"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      ${bands}${grid}${tl}<path class="ln" d="${d}"/>${xl}</svg>
      <div class="legend"><span>24 h: low ${fmt(mn)}° · high ${fmt(mx)}°</span>
      <span><i class="k bc"></i>cooling <i class="k bh"></i>heating <i class="k tk"></i>target</span></div></div>`;
  }

  _state(id) {
    return id && this._hass ? this._hass.states[id] : undefined;
  }
  _u(slug) {
    return (this._ui[slug] = this._ui[slug] || { panel: null, x: null, mins: 120 });
  }

  _call(domain, service, data) {
    return this._hass.callService(domain, service, data);
  }

  _onClick(ev) {
    const el = ev.target.closest("[data-act]");
    if (!el || !this._hass) return;
    const { act, slug } = el.dataset;
    if (act === "repair" || act === "repair_cancel" || act === "repair_go") {
      this._onRepair(act, el.dataset.ent);
      return;
    }
    const zone = (this._found.zones || []).find((z) => z.slug === slug);
    if (!zone) return;
    const u = this._u(slug);
    const val = el.dataset.val;
    const target = num(this._state(zone.e.target)) ?? 22;
    switch (act) {
      case "mode":
        this._call("select", "select_option", { entity_id: zone.e.mode, option: val });
        break;
      case "target":
        this._call("number", "set_value", {
          entity_id: zone.e.target,
          value: Math.min(32, Math.max(10, target + parseFloat(val))),
        });
        break;
      case "deadband": {
        const db = num(this._state(zone.e.deadband)) ?? 1;
        this._call("number", "set_value", {
          entity_id: zone.e.deadband,
          value: Math.min(4, Math.max(1, Math.round(db + parseFloat(val)))),
        });
        break;
      }
      case "season_target": {
        const cur = num(this._state(el.dataset.ent)) ?? 22;
        this._call("number", "set_value", {
          entity_id: el.dataset.ent,
          value: Math.min(32, Math.max(10, Math.round(cur + parseFloat(val)))),
        });
        break;
      }
      case "seasons":
      case "programs":
      case "damper":
        this._call("homeassistant", "toggle", { entity_id: el.dataset.ent });
        break;
      case "p_edit": {
        const p = this._programs(zone).find((x) => String(x.slot) === el.dataset.slot);
        const item = p && this._sched && this._sched.byEntity[p.schedule];
        if (!item) break;
        u.edit = { slot: p.slot, eid: p.schedule, days: toEditDays(item), error: null };
        this._render();
        break;
      }
      case "p_cancel":
        u.edit = null;
        this._sig = "";
        this._render();
        break;
      case "p_save":
        if (u.edit && !u.edit.saving) this._saveSched(u);
        break;
      case "p_add":
      case "p_del":
      case "p_copy": {
        if (!u.edit) break;
        this._syncTimes();
        const day = el.dataset.day;
        const list = (u.edit.days[day] = u.edit.days[day] || []);
        u.edit.error = null;
        if (act === "p_del") list.splice(parseInt(el.dataset.i, 10), 1);
        else if (act === "p_copy") {
          for (const d of DAYS) if (d !== day) u.edit.days[d] = list.map((b) => ({ ...b }));
        } else {
          // start where the last block ends; two hours long, capped at the end of the day
          const last = [...list].sort((x, y) => toMin(x.from) - toMin(y.from)).pop();
          const start = last ? endMin(last.to) : 360;
          if (start >= 1440) u.edit.error = `${DAY_SHORT[day]}: the day is already covered to midnight.`;
          else list.push({ from: fromMin(start), to: fromMin(Math.min(start + 120, 1440) % 1440) });
        }
        this._render();
        break;
      }
      case "panel":
        if (u.edit) break; // finish or cancel the times editor first
        u.panel = u.panel === val ? null : val;
        if (u.panel === "programs" && (!this._sched || !this._sched.at || Date.now() - this._sched.at > 60000)) this._fetchSched();
        if (u.panel === "graph") {
          const hh = this._hist[slug];
          if (!hh || !hh.at || Date.now() - hh.at > 300000) this._fetchHist(zone);
        }
        if (val === "cool" || val === "heat") {
          const cur = num(this._state(zone.e.temperature));
          u.x = u.x !== null && u.panelKind === val ? u.x : Math.round(val === "cool" ? Math.min(target, cur ?? target, 22) : Math.max(target, cur ?? target, 24));
          u.panelKind = val;
        }
        this._render();
        break;
      case "x":
        u.x = Math.min(32, Math.max(10, (u.x ?? 22) + parseFloat(val)));
        this._render();
        break;
      case "mins":
        u.mins = parseInt(val, 10);
        this._render();
        break;
      case "go":
        this._call("home_aircon_driver", "set_override", {
          zone: slug,
          mode: u.panel,
          target: u.x,
          max_minutes: u.mins,
        });
        u.panel = null;
        this._render();
        break;
      case "cancel":
        this._call("home_aircon_driver", "clear_override", { zone: slug });
        break;
    }
  }

  _dropHtml(item) {
    const st = this._state(item.e.dropout);
    const probs = (st && st.state === "on" && st.attributes.problems) || [];
    if (!probs.length) return "";
    const phrase = (p) =>
      ({
        unavailable: "is unavailable",
        missing: "no longer exists",
        silent: p.detail !== null && p.detail !== undefined ? `has not reported for ${p.detail} min` : "has stopped reporting",
        no_response: `is not responding (${p.detail || "command ignored"})`,
        cannot_cool: "has no working aircon while the tank water is hot",
      })[p.kind] || p.kind;
    return `<div class="drop">${probs
      .map((p) => `<div class="dl"><span>⚠️ <b>${esc(p.name)}</b> ${esc(phrase(p))}</span>${this._repairHtml(p)}</div>`)
      .join("")}</div>`;
  }

  // ---- repair: swap a broken entity for another, from the card ----------
  _repairHtml(p) {
    const admin = this._hass && this._hass.user && this._hass.user.is_admin;
    if (!admin || !["missing", "unavailable", "silent", "no_response"].includes(p.kind)) return "";
    const r = this._repair;
    if (!r || r.old !== p.entity) return `<button class="chip fix" data-act="repair" data-ent="${esc(p.entity)}">Replace…</button>`;
    const opts = this._candidates(p.entity)
      .map(([id, name]) => `<option value="${esc(id)}" ${r.choice === id ? "selected" : ""}>${esc(name)} (${esc(id)})</option>`)
      .join("");
    return `<div class="pickrow"><select class="pick"><option value="">Pick the replacement…</option>${opts}</select>
      <button class="chip on" data-act="repair_go" data-ent="${esc(p.entity)}">Use this</button>
      <button class="chip" data-act="repair_cancel">Cancel</button>
      ${r.error ? `<div class="hint">${esc(r.error)}</div>` : ""}</div>`;
  }

  // Same kind of entity; temperature sensors only for sensors; never our own.
  _candidates(old) {
    const domain = old.split(".")[0];
    const registry = this._hass.entities || {};
    return Object.entries(this._hass.states)
      .filter(([id, s]) => id !== old && id.split(".")[0] === domain)
      .filter(([, s]) => domain !== "sensor" || s.attributes.device_class === "temperature")
      .filter(([id]) => !(registry[id] && registry[id].platform === "home_aircon_driver"))
      .map(([id, s]) => [id, s.attributes.friendly_name || id])
      .sort((a, b) => a[1].localeCompare(b[1]));
  }

  async _onRepair(act, ent) {
    if (act === "repair") this._repair = { old: ent, choice: "" };
    else if (act === "repair_cancel") {
      this._repair = null;
      this._sig = "";
    } else if (this._repair && this._repair.choice) {
      try {
        await this._hass.callService("home_aircon_driver", "replace_entity", {
          old_entity: this._repair.old,
          new_entity: this._repair.choice,
        });
        this._repair = null;
        this._sig = "";
      } catch (err) {
        this._repair.error = String((err && err.message) || err);
      }
    }
    this._render();
  }

  _guardHtml(g) {
    const lvl = this._state(g.e.level);
    const hot = num(this._state(g.e.hottest));
    const level = lvl ? lvl.state : "unknown";
    const reason = lvl && lvl.attributes.reason;
    const text =
      level === "critical"
        ? reason === "no_data"
          ? "No tank sensor data"
          : `Tank critical - ${fmt(hot)}°`
        : level === "warn"
          ? `Tank warning - ${fmt(hot)}°`
          : `Tanks OK - ${fmt(hot)}°`;
    return `<div class="guard ${esc(level)}"><span class="gi">${level === "ok" ? "🐟" : "⚠️"}</span>
      <b>${esc(g.name)}</b><span class="gt">${esc(text)}</span></div>${this._dropHtml(g)}`;
  }

  _zoneHtml(z) {
    const u = this._u(z.slug);
    const temp = num(this._state(z.e.temperature));
    const target = num(this._state(z.e.target)) ?? 22;
    const db = num(this._state(z.e.deadband)) ?? 1;
    const status = (this._state(z.e.status) || {}).state || "unknown";
    const mode = (this._state(z.e.mode) || {}).state || "off";
    const ov = this._state(z.e.override);
    const ovOn = ov && (ov.state === "cool" || ov.state === "heat");
    const kind = STATUS_KIND[status] || "";
    if (ovOn) this._hasOverride = true;

    const modes = MODES.map(
      ([v, l]) =>
        `<button class="seg ${mode === v ? "on " + v : ""}" data-act="mode" data-slug="${z.slug}" data-val="${v}">${l}</button>`
    ).join("");

    const banner = ovOn
      ? `<div class="ov ${ov.state}"><span>${ov.state === "cool" ? "❄️ Cooling" : "🔥 Heating"} to ${fmt0(
          parseFloat(ov.attributes.target)
        )}° · ${fmtLeft(ov.attributes.until_ts)} left</span>
         <button class="chip" data-act="cancel" data-slug="${z.slug}">Cancel</button></div>`
      : "";

    let panel = "";
    if (u.panel === "cool" || u.panel === "heat") {
      panel = `<div class="panel">
        <span class="lbl">${u.panel === "cool" ? "Cool" : "Heat"} to</span>
        <button class="step" data-act="x" data-slug="${z.slug}" data-val="-1">−</button>
        <b class="val">${fmt0(u.x)}°</b>
        <button class="step" data-act="x" data-slug="${z.slug}" data-val="1">+</button>
        <span class="lbl gap">for up to</span>
        ${DURATIONS.map(
          ([m, l]) =>
            `<button class="chip ${u.mins === m ? "on" : ""}" data-act="mins" data-slug="${z.slug}" data-val="${m}">${l}</button>`
        ).join("")}
        <button class="go ${u.panel}" data-act="go" data-slug="${z.slug}">Start</button>
      </div>`;
    } else if (u.panel === "graph") {
      panel = this._graphHtml(z);
    } else if (u.panel === "programs") {
      panel = this._programsHtml(z);
    } else if (u.panel === "settings") {
      panel = `<div class="panel"><span class="lbl">Deadband</span>
        <button class="step" data-act="deadband" data-slug="${z.slug}" data-val="-1">−</button>
        <b class="val">${db.toFixed(0)}°</b>
        <button class="step" data-act="deadband" data-slug="${z.slug}" data-val="1">+</button>
        <span class="hint">Cool above ${fmt0(target + db)}° · Heat below ${fmt0(target - db)}° · runs until ${fmt0(target)}°</span></div>`;
      const sumE = "number." + z.slug + "_summer_target";
      const winE = "number." + z.slug + "_winter_target";
      if (this._state(sumE) && this._state(winE)) {
        const seasonsOn = (this._state("switch." + z.slug + "_seasons") || {}).state === "on";
        const row = (label, ent, dfltMode) => {
          const st = this._state(ent);
          const t = num(st);
          const a = (st && st.attributes) || {};
          const m = a.mode || dfltMode;
          // Same rule as the deadband note above, for this season's own target and mode.
          const parts = [];
          const when = monthsLabel(a.months);
          if (when) parts.push(when);
          if (m === "off") parts.push("Off: no heating or cooling");
          else {
            if (m === "cool" || m === "auto") parts.push(`Cool above ${fmt0(t + db)}°`);
            if (m === "heat" || m === "auto") parts.push(`Heat below ${fmt0(t - db)}°`);
            parts.push(`runs until ${fmt0(t)}°`);
          }
          if (!seasonsOn) parts.push("not in use (Seasons is off)");
          return `<div class="panel"><span class="lbl">${label}</span>
          <button class="step" data-act="season_target" data-slug="${z.slug}" data-ent="${ent}" data-val="-1">−</button>
          <b class="val">${fmt0(t)}°</b>
          <button class="step" data-act="season_target" data-slug="${z.slug}" data-ent="${ent}" data-val="1">+</button>
          <span class="hint">${parts.join(" · ")}</span></div>`;
        };
        panel += row("☀️ Summer target", sumE, "cool") + row("❄️ Winter target", winE, "heat");
        const shoE = "number." + z.slug + "_shoulder_target";
        if (this._state(shoE)) panel += row("🍂 Shoulder target", shoE, "auto");
      }
    }

    const stSt = this._state(z.e.status);
    const prog = stSt && stSt.attributes.program;
    const pSw = this._state("switch." + z.slug + "_programs");
    const until = prog && prog.next_event ? new Date(prog.next_event).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : null;
    const progLine = prog
      ? `<div class="prog">📅 Program: ${esc(prog.mode)} ${fmt0(parseFloat(prog.target))}°${until ? " until " + until : ""}</div>`
      : "";
    const seasonInfo = stSt && stSt.attributes.season;
    const seasonLine = seasonInfo
      ? `<div class="prog">${({ summer: "☀️", winter: "❄️", shoulder: "🍂" })[seasonInfo.name] || ""} ${seasonInfo.name.charAt(0).toUpperCase() + seasonInfo.name.slice(1)}: ${esc(seasonInfo.mode)} ${fmt0(parseFloat(seasonInfo.target))}°</div>`
      : "";
    const sSw = this._state("switch." + z.slug + "_seasons");
    const seasonBtn = sSw
      ? `<button class="chip ${sSw.state === "on" ? "on" : ""}" data-act="seasons" data-slug="${z.slug}" data-ent="switch.${z.slug}_seasons">☀️ Seasons ${sSw.state === "on" ? "on" : "off"}</button>`
      : "";
    const progBtn = pSw
      ? `<button class="chip ${pSw.state === "on" ? "on" : ""}" data-act="programs" data-slug="${z.slug}" data-ent="switch.${z.slug}_programs">📅 Programs ${pSw.state === "on" ? "on" : "off"}</button>`
      : "";
    const dIds = this._dampers(z);
    const dampers = dIds.length
      ? `<div class="acts"><span class="lbl">Rooms</span>${dIds
          .map((id) => {
            const st = this._state(id);
            const nm = ((st && st.attributes.friendly_name) || id).replace(new RegExp("^" + z.name + "\s+", "i"), "").replace(/ damper$/i, "");
            return `<button class="chip ${st && st.state === "on" ? "on" : ""}" data-act="damper" data-slug="${z.slug}" data-ent="${esc(id)}">${esc(nm)}</button>`;
          })
          .join("")}</div>`
      : "";
    return `<div class="zone ${kind}">
      <div class="top">
        <span class="name">${esc(z.name)}</span>
        <span class="temp">${fmt(temp)}°</span>
        <span class="status ${kind}">${esc(STATUS_TEXT[status] || status)}</span>
      </div>
      ${stSt && stSt.attributes.reason ? `<div class="why">${esc(stSt.attributes.reason)}</div>` : ""}
      ${this._dropHtml(z)}
      ${banner}
      ${progLine}
      ${seasonLine}
      <div class="ctl">
        <div class="segs">${modes}</div>
        <div class="tgt">
          <button class="step" data-act="target" data-slug="${z.slug}" data-val="-1">−</button>
          <b class="val" title="Target">${fmt0(target)}°</b>
          <button class="step" data-act="target" data-slug="${z.slug}" data-val="1">+</button>
        </div>
      </div>
      <div class="acts">
        <button class="chip cool ${u.panel === "cool" ? "on" : ""}" data-act="panel" data-slug="${z.slug}" data-val="cool">❄️ Cool to…</button>
        <button class="chip heat ${u.panel === "heat" ? "on" : ""}" data-act="panel" data-slug="${z.slug}" data-val="heat">🔥 Heat to…</button>
        ${progBtn}
        ${pSw ? `<button class="chip ${u.panel === "programs" ? "on" : ""}" data-act="panel" data-slug="${z.slug}" data-val="programs">🕒 Times</button>` : ""}
        ${seasonBtn}
        <button class="chip ${u.panel === "graph" ? "on" : ""}" data-act="panel" data-slug="${z.slug}" data-val="graph">📈 24h</button>
        <button class="chip ${u.panel === "settings" ? "on" : ""}" data-act="panel" data-slug="${z.slug}" data-val="settings">⚙</button>
      </div>
      ${dampers}
      ${panel}
    </div>`;
  }

  _render() {
    if (!this._hass || !this._found) {
      this.shadowRoot.innerHTML = "";
      return;
    }
    this._hasOverride = false;
    const { zones, guards } = this._found;
    const title = this._config.title ? `<div class="title">${esc(this._config.title)}</div>` : "";
    const body =
      zones.length || guards.length
        ? guards.map((g) => this._guardHtml(g)).join("") + zones.map((z) => this._zoneHtml(z)).join("")
        : `<div class="empty">No Home Aircon Driver zones found. Add one under Settings → Devices &amp; services.</div>`;
    for (const z of zones) {
      const hh = this._hist[z.slug];
      if (this._u(z.slug).panel === "graph" && hh && hh.at && !hh.loading && Date.now() - hh.at > 300000) this._fetchHist(z);
    }
    this.shadowRoot.innerHTML = `<style>${CSS}</style><ha-card>${title}<div class="wrap">${body}</div></ha-card>`;
  }
}

const CSS = `
  :host { display:block; }
  ha-card { height:100%; padding:12px; box-sizing:border-box; }
  .title { font-size:1.1em; font-weight:500; padding:0 4px 8px; }
  .wrap { display:flex; flex-direction:column; gap:10px; }
  .empty { color:var(--secondary-text-color); padding:8px; }
  button { font:inherit; cursor:pointer; color:var(--primary-text-color); border:none; }
  .guard { display:flex; align-items:center; gap:8px; padding:8px 12px; border-radius:10px;
    background:rgba(76,175,80,.15); }
  .guard.warn { background:rgba(255,152,0,.22); }
  .guard.critical { background:rgba(244,67,54,.28); animation:pulse 1.4s infinite; }
  .guard .gt { margin-left:auto; }
  @keyframes pulse { 50% { background:rgba(244,67,54,.5); } }
  .zone { border-radius:12px; padding:10px 12px; background:var(--secondary-background-color);
    border-left:4px solid transparent; }
  .zone.heat { border-left-color:#ff7043; } .zone.cool { border-left-color:#42a5f5; }
  .zone.warn { border-left-color:#ffa726; } .zone.crit { border-left-color:#ef5350; }
  .top { display:flex; align-items:baseline; gap:10px; }
  .name { font-weight:500; flex:1; }
  .temp { font-size:1.6em; font-weight:300; }
  .status { font-size:.8em; padding:2px 8px; border-radius:10px; background:var(--divider-color); }
  .status.heat { background:#ff7043; color:#fff; } .status.cool { background:#42a5f5; color:#fff; }
  .status.warn { background:#ffa726; color:#000; } .status.crit { background:#ef5350; color:#fff; }
  .ov { display:flex; align-items:center; justify-content:space-between; margin-top:8px;
    padding:6px 10px; border-radius:8px; background:rgba(66,165,245,.2); }
  .drop { margin-top:8px; padding:6px 10px; border-radius:8px; background:rgba(244,67,54,.18);
    color:var(--primary-text-color); font-size:.9em; }
  .dl { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; }
  .fix { background:var(--card-background-color); }
  .pickrow { display:flex; gap:8px; flex-wrap:wrap; width:100%; margin:4px 0; }
  .pick { flex:1; min-width:180px; font:inherit; padding:5px; border-radius:8px;
    background:var(--card-background-color); color:var(--primary-text-color); }
  .why { margin-top:4px; color:var(--secondary-text-color); font-size:.9em; }
  .prog { margin-top:6px; color:var(--secondary-text-color); font-size:.9em; }
  .ov.heat { background:rgba(255,112,67,.22); }
  .ctl { display:flex; align-items:center; gap:10px; margin-top:8px; flex-wrap:wrap; }
  .segs { display:flex; border-radius:8px; overflow:hidden; background:var(--divider-color); }
  .seg { padding:6px 12px; background:transparent; }
  .seg.on { background:var(--primary-color); color:#fff; }
  .seg.on.heat { background:#ff7043; } .seg.on.cool { background:#42a5f5; }
  .tgt { display:flex; align-items:center; gap:6px; margin-left:auto; }
  .val { min-width:3.2em; text-align:center; }
  .step { width:30px; height:30px; border-radius:50%; background:var(--divider-color); font-size:1.1em; }
  .acts { display:flex; gap:8px; margin-top:8px; flex-wrap:wrap; }
  .chip { padding:5px 12px; border-radius:16px; background:var(--divider-color); }
  .chip.on { outline:2px solid var(--primary-color); }
  .chip.cool { background:rgba(66,165,245,.25); } .chip.heat { background:rgba(255,112,67,.25); }
  .panel { display:flex; align-items:center; gap:8px; margin-top:8px; padding:8px 10px; flex-wrap:wrap;
    border-radius:8px; background:var(--card-background-color); }
  .lbl { color:var(--secondary-text-color); } .gap { margin-left:6px; }
  .hint { color:var(--secondary-text-color); font-size:.8em; }
  .panel.graph { display:block; }
  .graph svg { width:100%; height:130px; display:block; }
  .graph .ln { fill:none; stroke:var(--primary-text-color); stroke-width:1.4; vector-effect:non-scaling-stroke; }
  .graph .gl { stroke:var(--divider-color); stroke-width:.5; vector-effect:non-scaling-stroke; }
  .graph .tl { stroke:var(--secondary-text-color); stroke-width:1; stroke-dasharray:4 3; vector-effect:non-scaling-stroke; }
  .graph .gt2 { fill:var(--secondary-text-color); font-size:8px; }
  .graph .bc { fill:rgba(66,165,245,.28); } .graph .bh { fill:rgba(255,112,67,.30); }
  .legend { display:flex; justify-content:space-between; flex-wrap:wrap; gap:6px; margin-top:4px;
    color:var(--secondary-text-color); font-size:.8em; }
  .k { display:inline-block; width:10px; height:10px; margin:0 3px 0 8px; border-radius:2px; vertical-align:-1px; }
  .k.bc { background:rgba(66,165,245,.6); } .k.bh { background:rgba(255,112,67,.6); }
  .k.tk { background:none; border-top:2px dashed var(--secondary-text-color); height:0; border-radius:0; }
  .go { margin-left:auto; padding:7px 18px; border-radius:16px; color:#fff; font-weight:500; }
  .go.cool { background:#42a5f5; } .go.heat { background:#ff7043; }
  .go.save { background:var(--primary-color); } .go[disabled] { opacity:.6; cursor:default; }
  .panel.progs { display:block; }
  .pg + .pg { margin-top:10px; padding-top:10px; border-top:1px solid var(--divider-color); }
  .ph { display:flex; align-items:baseline; gap:8px; flex-wrap:wrap; margin-bottom:4px; }
  .ph .chip { margin-left:auto; }
  .pr, .pd { display:flex; gap:10px; padding:2px 0; }
  .pd { align-items:flex-start; padding:3px 0; border-top:1px solid var(--divider-color); }
  .dn { flex:0 0 4.6em; color:var(--secondary-text-color); }
  .pd .dn { flex-basis:2.6em; padding-top:5px; }
  .blks { display:flex; flex-wrap:wrap; gap:6px; align-items:center; flex:1; min-width:0; }
  .blk { display:inline-flex; align-items:center; gap:4px; white-space:nowrap; }
  .lnks { display:flex; gap:14px; flex-basis:100%; }
  .lnk { background:none; padding:0; color:var(--primary-color); font-size:.85em; }
  .tm { font:inherit; font-size:.92em; padding:2px 4px; border-radius:6px; border:1px solid var(--divider-color);
    background:var(--secondary-background-color); color:var(--primary-text-color); }
  .x { width:24px; height:24px; border-radius:50%; background:var(--divider-color); font-size:.8em; }
  .chip.sm { padding:3px 10px; font-size:.85em; }
  .err { margin-top:6px; color:var(--error-color, #ef5350); font-size:.9em; }
  .pact { display:flex; align-items:center; gap:8px; margin-top:8px; }
`;

class HomeAirconCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
    this._draw();
  }
  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) this._draw();
  }
  _fire(config) {
    this._config = config;
    this.dispatchEvent(new CustomEvent("config-changed", { detail: { config }, bubbles: true, composed: true }));
  }
  _draw() {
    if (!this._hass) return;
    // hass can arrive before setConfig; never read config while undefined.
    this._config = this._config || {};
    const { zones } = discover(this._hass);
    const chosen = new Set(this._config.zones || []);
    this.innerHTML = `<div style="display:flex;flex-direction:column;gap:8px">
      <label>Title <input type="text" id="t" value="${esc(this._config.title || "")}" style="width:100%"></label>
      <div>Zones (none ticked = all)</div>
      ${zones
        .map(
          (z) =>
            `<label><input type="checkbox" data-slug="${esc(z.slug)}" ${chosen.has(z.slug) ? "checked" : ""}> ${esc(z.name)}</label>`
        )
        .join("")}
    </div>`;
    this.querySelector("#t").addEventListener("change", (e) => {
      const c = { ...this._config };
      if (e.target.value) c.title = e.target.value;
      else delete c.title;
      this._fire(c);
    });
    this.querySelectorAll("input[type=checkbox]").forEach((cb) =>
      cb.addEventListener("change", () => {
        const slugs = [...this.querySelectorAll("input[type=checkbox]:checked")].map((x) => x.dataset.slug);
        const c = { ...this._config };
        if (slugs.length) c.zones = slugs;
        else delete c.zones;
        this._fire(c);
      })
    );
  }
}

customElements.define("home-aircon-card", HomeAirconCard);
customElements.define("home-aircon-card-editor", HomeAirconCardEditor);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "home-aircon-card",
  name: "Home Aircon Driver",
  description: "Zones with mode, target, one-tap Cool to / Heat to boosts, and tank guard status.",
});
