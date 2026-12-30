import { api, el, formatAgo, formatNumber, formatTime, formatValue, icon, nsToMs, parseNumber, RANGES, range, svg, toInput } from "./util.js";

const LIST_LIMIT = 200;
const $ = (id) => document.getElementById(id);

const state = {
  tab: "list",
  entities: [],
  query: "",
  filter: "all",
  selected: null,
  sub: "set",
  detail: null,
  range: "day",
  from: 0,
  to: 0,
  values: null,
  picked: new Set(),
  editing: null,
  status: null,
  settings: null,
};

// --- shared ---------------------------------------------------------------

let toastTimer;
function toast(text) {
  $("toast").textContent = text;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("toast").textContent = ""), 5000);
}

// Runs an action of a button, blocks it meanwhile and shows errors
function run(action) {
  return async (event) => {
    const button = event?.currentTarget;
    if (button instanceof HTMLButtonElement) button.disabled = true;
    try {
      await action(event);
    } catch (error) {
      toast(error.message);
    } finally {
      if (button instanceof HTMLButtonElement) button.disabled = false;
    }
  };
}

const button = (text, action, cls = "") => el("button", { class: `btn ${cls}`, type: "button", onclick: run(action) }, text);

function field(text, value, placeholder, extra = {}) {
  const input = el("input", { type: "text", value: value ?? "", placeholder, ...extra });
  return { input, label: el("label", {}, text, input) };
}

function pills(items, current, go) {
  return items.map(([key, text]) => el("button", { type: "button", "aria-current": String(key === current), onclick: () => go(key) }, text));
}

const encoded = (id) => encodeURIComponent(id);
const german = (number) => (number === undefined || number === null ? "" : String(number).replace(".", ","));

// --- data -----------------------------------------------------------------

async function loadStatus() {
  try {
    state.status = await api("status");
  } catch (error) {
    state.status = { failed: error.message };
  }
  renderLamp();
  if (state.tab === "status") renderMain();
}

async function loadEntities() {
  state.entities = await api("entities");
  if (state.tab === "list") renderList();
}

async function select(id, sub = state.sub) {
  const changed = state.selected !== id;
  state.selected = id;
  state.sub = sub;
  if (changed) Object.assign(state, { detail: null, values: null, picked: new Set(), editing: null });
  state.detail = await api(`entities/${encoded(id)}`);
  if (state.selected !== id) return;
  renderMain();
  if (state.sub === "values") await loadValues();
}

let valuesRequest = 0;
async function loadValues() {
  const id = state.selected, request = ++valuesRequest;
  if (state.range !== "custom") [state.from, state.to] = range(state.range);
  state.picked = new Set();
  state.editing = null;
  try {
    const values = await api(`entities/${encoded(id)}/values?from=${Math.floor(state.from)}&to=${Math.floor(state.to)}`);
    if (request !== valuesRequest) return;
    state.values = values;
  } catch (error) {
    if (request !== valuesRequest) return;
    state.values = { error: error.message };
  }
  renderDetail();
}

// --- frame ----------------------------------------------------------------

function renderLamp() {
  const s = state.status, lamp = $("lamp");
  const [text, ok] = !s ? ["", true]
    : s.failed ? ["App nicht erreichbar", false]
    : !s.configured ? ["Datenbank eintragen", false]
    : !s.ha.connected ? ["Home Assistant nicht verbunden", false]
    : s.influx.connected ? ["InfluxDB verbunden", true]
    : s.influx.connected === null ? ["InfluxDB wird verbunden", true]
    : ["InfluxDB nicht erreichbar", false];
  lamp.textContent = text;
  lamp.classList.toggle("bad", !ok);
}

async function go(tab) {
  state.tab = tab;
  if (tab === "settings") state.settings = await api("settings");
  renderMain();
}

function renderMain() {
  $("tabs").replaceChildren(...pills([["list", "Entitäten"], ["settings", "Vorgaben"], ["status", "Status"]], state.tab, (key) => run(() => go(key))()));
  if (state.tab === "list") {
    const search = el("input", {
      type: "search", class: "search", placeholder: "Entität suchen", "aria-label": "Entität suchen", value: state.query,
      oninput: (event) => { state.query = event.target.value; renderList(); },
    });
    $("main").replaceChildren(
      el("div", { id: "split", class: `split ${state.selected ? "open" : ""}` },
        el("section", { class: "list col" }, search, el("div", { id: "filters", class: "row" }), el("div", { id: "rows", class: "card rows" })),
        el("section", { id: "detail", class: "detail col" })));
    renderList();
    renderDetail();
  } else {
    $("main").replaceChildren(state.tab === "settings" ? settingsPage() : statusPage());
  }
}

// --- list -----------------------------------------------------------------

function ruleText(entity) {
  if (!entity.on) return "Wird nicht aufgezeichnet";
  if (entity.renamed) return "Umbenannt, bitte prüfen";
  const r = entity.rules, own = Object.keys(r).length > 0;
  if (!own) return "Nach Vorgabe";
  const parts = [];
  if (r.mode === "all") parts.push("Jeder Wert");
  if (r.mode === "changes") parts.push("Nur Änderungen");
  if (r.repeat_min && r.mode !== "all") parts.push(`sonst alle ${german(r.repeat_min)} min`);
  if (r.block_s) parts.push(`höchstens alle ${german(r.block_s)} s`);
  return parts.join(", ") || "Eigene Einstellungen";
}

function renderList() {
  const rows = $("rows");
  if (!rows) return;
  const on = state.entities.filter((e) => e.on).length;
  const filters = [["all", `Alle ${state.entities.length}`], ["on", `Aufgezeichnet ${on}`], ["off", `Aus ${state.entities.length - on}`]];
  $("filters").replaceChildren(...filters.map(([key, text]) =>
    el("button", { class: "chip", type: "button", "aria-pressed": String(state.filter === key), onclick: () => { state.filter = key; renderList(); } }, text)));
  const words = state.query.toLowerCase().split(/\s+/).filter(Boolean);
  const found = state.entities.filter((e) => (state.filter === "all" || (state.filter === "on") === e.on)
    && words.every((w) => `${e.name} ${e.id}`.toLowerCase().includes(w)));
  rows.replaceChildren(
    ...found.slice(0, LIST_LIMIT).map(entityRow),
    found.length > LIST_LIMIT ? el("div", { class: "small", style: "padding:14px" }, `${found.length - LIST_LIMIT} weitere, bitte Suche eingrenzen.`) : "",
    found.length ? "" : el("div", { style: "padding:20px" }, "Keine Entität gefunden."));
}

function entityRow(entity) {
  const value = Number.isFinite(Number(entity.state)) && entity.state !== "" ? formatNumber(Number(entity.state)) : formatValue(null, entity.state);
  return el("div", { class: `item ${entity.on ? "on" : ""} ${entity.id === state.selected ? "sel" : ""}` },
    el("button", { class: "open", type: "button", onclick: run(() => select(entity.id)) },
      icon(entity),
      el("span", { class: "txt" }, el("b", {}, entity.name), el("span", { class: "small wrap" }, ruleText(entity))),
      el("span", { class: "val" }, entity.unit ? `${value} ${entity.unit}` : value)),
    el("button", { class: "switch", type: "button", role: "switch", "aria-checked": String(entity.on), "aria-label": `${entity.name} aufzeichnen`, onclick: run(() => toggle(entity)) }, el("span")));
}

async function toggle(entity) {
  await api(`entities/${encoded(entity.id)}/enabled`, "POST", { on: !entity.on });
  entity.on = !entity.on;
  renderList();
  if (state.selected === entity.id) await select(entity.id);
}

// --- details --------------------------------------------------------------

function renderDetail() {
  const box = $("detail");
  if (!box) return;
  const d = state.detail;
  if (!d) {
    box.replaceChildren(el("div", { class: "card mut" }, state.selected ? "Wird geladen." : "Links eine Entität wählen."));
    return;
  }
  const subs = pills([["set", "Einstellungen"], ["values", "Werte"]], state.sub, (key) => run(async () => {
    state.sub = key;
    renderDetail();
    if (key === "values") await loadValues();
  })());
  const head = el("div", { class: "card stack" },
    el("div", { class: "head" },
      el("div", {}, el("div", { class: "title" }, d.name), el("div", { class: "small wrap" }, d.id)),
      el("div", { class: "pills" }, subs)),
    state.sub === "values" ? valuesHead() : null);
  box.replaceChildren(
    el("button", { class: "btn back", type: "button", onclick: () => { state.selected = null; state.detail = null; renderMain(); } }, "Zurück zur Liste"),
    head,
    ...(state.sub === "set" ? settingsCards(d) : valuesCards()));
}

function settingsCards(d) {
  const rules = structuredClone(d.rules);
  const defaults = d.defaults;
  const hint = (key, none) => (defaults[key] ? `Vorgabe: ${german(defaults[key])}` : none);
  const save = async (change) => {
    const next = { ...rules, ...change };
    for (const key of Object.keys(next)) if (next[key] === null) delete next[key];
    state.detail = await api(`entities/${encoded(d.id)}`, "PUT", { rules: next, measurement: state.detail.measurement });
    toast("Gespeichert.");
    renderDetail();
    await loadEntities();
  };
  const number = (key, text, none) => {
    const f = field(text, german(rules[key]), hint(key, none), { inputmode: "decimal" });
    f.input.addEventListener("change", run(() => save({ [key]: parseNumber(f.input.value) })));
    return f.label;
  };
  const mode = rules.mode ?? defaults.mode ?? "changes";
  const modes = [
    ["changes", "Nur Änderungen", "Auf Wunsch mit Wiederholung, solange sich nichts ändert"],
    ["all", "Jeder empfangene Wert", "Auch wenn er gleich bleibt, mehr Daten"],
  ].map(([key, title, text]) => el("button", { class: "option", type: "button", "aria-pressed": String(mode === key), onclick: run(() => save({ mode: key })) }, el("b", {}, title), el("span", { class: "small" }, text)));

  const all = (rules.attributes ?? defaults.attributes) === "all";
  const chosen = Array.isArray(rules.attributes) ? rules.attributes : [];
  const chips = d.attributes.map((name) => el("button", {
    class: "chip", type: "button", "aria-pressed": String(all || chosen.includes(name)),
    onclick: run(() => {
      const base = all ? d.attributes : chosen;
      return save({ attributes: base.includes(name) ? base.filter((x) => x !== name) : [...base, name] });
    }),
  }, name));

  const alias = field("Name in InfluxDB", d.measurement, d.id, { autocapitalize: "off", spellcheck: "false" });
  alias.input.addEventListener("change", run(async () => {
    state.detail = await api(`entities/${encoded(d.id)}`, "PUT", { rules, measurement: alias.input.value });
    state.values = null;
    toast("Gespeichert.");
    renderDetail();
    await loadEntities();
  }));

  const cards = [];
  if (!d.on) cards.push(el("div", { class: "card row" }, el("span", { style: "flex:1 1 200px" }, "Wird nicht aufgezeichnet."), button("Aufzeichnen", () => toggle(state.entities.find((e) => e.id === d.id) ?? { id: d.id, on: false }), "main")));
  if (d.renamed_from) {
    cards.push(el("div", { class: "card warn stack" },
      el("h2", {}, "In Home Assistant umbenannt"),
      el("div", { class: "wrap" }, `Bisher: ${d.renamed_from}. Es geht unter dem alten Namen weiter, bis du etwas anderes wählst.`),
      el("div", { class: "row" },
        button("Alten Namen behalten", () => rename(d.id, true)),
        button("Unter neuem Namen neu beginnen", () => rename(d.id, false))),
      el("div", { class: "small" }, "Die bisherigen Werte in den neuen Namen zu kopieren, folgt in Stufe 2.")));
  }
  cards.push(
    el("div", { class: "card stack" },
      el("h2", {}, "Wann aufzeichnen"),
      el("div", { class: "grid" }, modes),
      el("div", { class: "grid" },
        mode === "changes" ? number("repeat_min", "Sonst wiederholen nach (min)", "nie") : null,
        mode === "changes" ? number("min_delta", "Mindestdifferenz", "jede Änderung") : null,
        number("block_s", "Höchstens ein Wert alle (s)", "ohne Grenze")),
      el("div", { class: "small" }, "Leer bedeutet: Vorgabe. 0 schaltet eine Vorgabe für diese Entität ab.")),
    el("div", { class: "card stack" },
      el("h2", {}, "Was aufzeichnen"),
      el("div", { class: "mut" }, "Der Wert wird immer aufgezeichnet, Attribute auf Wunsch dazu, alles im selben Measurement. Ist eine Automation, ein Skript oder ein Benutzer der Auslöser, wird das mit gespeichert."),
      chips.length ? el("div", { class: "row" }, chips) : el("div", { class: "small" }, "Diese Entität hat keine Attribute."),
      el("div", { class: "grid" },
        number("min_value", "Kleinster gültiger Wert", "ohne Grenze"),
        number("max_value", "Größter gültiger Wert", "ohne Grenze"),
        number("decimals", "Nachkommastellen", "nicht runden")),
      d.rejected ? el("div", { class: "small" }, `${d.rejected} Werte seit dem Start außerhalb der Grenzen verworfen.`) : null,
      alias.label),
    el("div", { class: "card row" },
      Object.keys(rules).length ? button("Alles auf Vorgabe zurücksetzen", async () => {
        state.detail = await api(`entities/${encoded(d.id)}`, "PUT", { rules: {}, measurement: d.measurement });
        toast("Zurückgesetzt.");
        renderDetail();
        await loadEntities();
      }) : null,
      button("Verlauf in Home Assistant", () => navigate(`/history?entity_id=${encoded(d.id)}`)),
      state.status?.slug ? el("span", { class: "small wrap" }, `Direktlink für Dashboards: /app/${state.status.slug}/${d.id}`) : null));
  return cards;
}

async function rename(id, keep) {
  await api(`entities/${encoded(id)}/rename`, "POST", { keep });
  state.values = null;
  await loadEntities();
  await select(id);
}

// --- values ---------------------------------------------------------------

const pointKey = (p) => `${p.time}|${JSON.stringify(p.tags)}`;

function valuesHead() {
  const v = state.values;
  if (!v) return el("div", { class: "mut" }, "Werte werden geladen.");
  if (v.error) return el("div", { class: "bad" }, v.error);
  const s = v.summary;
  const ends = [["Erster Wert", s.first], ["Letzter Wert", s.last]].map(([text, p]) => el("div", { class: "end" },
    el("div", { class: "small" }, text),
    el("div", { class: "big" }, p ? (s.numeric ? formatNumber(p.v) : formatValue(null, p.v)) : "–"),
    el("div", { class: "small" }, p ? formatTime(nsToMs(p.t)) : "kein Wert")));
  const name = RANGES.find(([key]) => key === state.range)[1];
  const info = !s.count ? "Keine Werte im Zeitraum"
    : `${s.numeric ? `Kleinster Wert ${formatNumber(s.min)}, größter Wert ${formatNumber(s.max)}, ` : ""}${formatNumber(s.count)} ${s.count === 1 ? "Wert" : "Werte"}`;
  const changed = state.detail.last_change ? `Zuletzt wirklich geändert: ${formatTime(nsToMs(state.detail.last_change))}` : null;
  return el("div", { class: "stack" },
    v.chart.length ? chart(v.chart, v.points) : null,
    el("div", { class: "ends" }, ends),
    el("div", { class: "small" }, `${name}: ${info}`, changed ? el("br") : null, changed));
}

function chart(points, listed) {
  const W = 1000, H = 200;
  let low = Infinity, high = -Infinity;
  for (const [, value] of points) { low = Math.min(low, value); high = Math.max(high, value); }
  const t0 = points[0][0], t1 = points[points.length - 1][0];
  const x = (t) => (t1 === t0 ? W / 2 : ((t - t0) / (t1 - t0)) * W);
  const y = (v) => (high === low ? H / 2 : H - 10 - ((v - low) / (high - low)) * (H - 20));
  const line = "M" + points.map(([t, v]) => `${x(t).toFixed(1)} ${y(v).toFixed(1)}`).join("L");
  const marks = listed.filter((p) => state.picked.has(pointKey(p)) && typeof p.value === "number")
    .map((p) => { const at = x(nsToMs(p.time)); return svg("line", { x1: at, x2: at, y1: 0, y2: H }); });
  return svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": "Verlauf der Werte" },
    svg("path", { class: "area", d: `${line}L${x(t1)} ${H}L${x(t0)} ${H}Z` }), svg("path", { class: "line", d: line }), ...marks);
}

function valuesCards() {
  const select = el("select", { onchange: run(async (event) => { state.range = event.target.value; await loadValues(); }) },
    RANGES.map(([key, text]) => el("option", { value: key }, text)));
  select.value = state.range;
  const date = (text, key, seconds) => {
    const input = el("input", { type: "datetime-local", value: toInput(new Date(state[key])) });
    input.addEventListener("change", run(async () => {
      const time = new Date(input.value).getTime();
      if (Number.isNaN(time)) return;
      state.range = "custom";
      // The chosen minute belongs to the range as a whole
      state[key] = time + seconds;
      if (state.from > state.to) return toast("„Von“ liegt nach „Bis“.");
      await loadValues();
    }));
    return el("label", {}, text, input);
  };
  const controls = el("div", { class: "grid" }, el("label", {}, "Zeitraum", select), date("Von", "from", 0), date("Bis", "to", 59999));
  const v = state.values;
  if (!v || v.error) return [el("div", { class: "card stack" }, controls, button("Neu laden", loadValues))];
  return [
    el("div", { class: "card stack" }, controls, el("div", { id: "actions", class: "row", style: "min-height:48px" }, actions()),
      el("div", { class: "values" }, v.points.map(valueRow),
        v.summary.count > v.points.length ? el("div", { class: "mut", style: "padding:16px 8px" }, `Angezeigt werden die neuesten ${v.points.length} Werte. Für ältere bitte den Zeitraum eingrenzen.`) : null,
        v.points.length ? null : el("div", { style: "padding:16px 8px" }, "In diesem Zeitraum gibt es keine Werte."))),
    v.journal.length ? journalCard(v.journal) : null,
  ].filter(Boolean);
}

const amount = (n) => (n === 1 ? "1 Wert" : `${formatNumber(n)} Werte`);

function actions(confirm = null) {
  const n = state.picked.size, count = state.values.summary.count;
  const show = (what) => () => $("actions").replaceChildren(...actions(what));
  const remove = (body) => async () => {
    const result = await api(`entities/${encoded(state.selected)}/delete`, "POST", body);
    toast(`${amount(result.count)} gelöscht.`);
    await loadValues();
  };
  const cancel = el("button", { class: "btn", type: "button", onclick: show(null) }, "Abbrechen");
  if (confirm === "picked") {
    const points = state.values.points.filter((p) => state.picked.has(pointKey(p))).map(({ time, tags }) => ({ time, tags }));
    return [el("span", {}, `${amount(n)} aus InfluxDB löschen?`), button("Löschen", remove({ points }), "redfull"), cancel];
  }
  if (confirm === "range") {
    const text = `Alle ${amount(count)} vom ${formatTime(state.from)} bis ${formatTime(state.to)} löschen?`;
    return [el("span", {}, text), button("Alle löschen", remove({ from: Math.floor(state.from), to: Math.floor(state.to) }), "redfull"), cancel];
  }
  if (n) return [el("button", { class: "btn red", type: "button", onclick: show("picked") }, `${amount(n)} löschen`)];
  return [
    el("span", { class: "mut", style: "flex:1 1 200px" }, "Werte ankreuzen zum Löschen."),
    count ? el("button", { class: "btn", type: "button", onclick: show("range") }, "Alle im Zeitraum löschen") : "",
  ];
}

function valueRow(point) {
  const key = pointKey(point);
  const text = formatValue(point.value, point.state);
  const extra = Object.entries(point.extra).map(([k, v]) => `${k}: ${typeof v === "number" ? formatNumber(v) : v}`).join(", ");
  const box = el("input", { type: "checkbox", checked: state.picked.has(key), "aria-label": `Wert ${text} auswählen` });
  const row = el("div", { class: `value ${state.picked.has(key) ? "sel" : ""}` }, el("label", { class: "pick" }, box));
  box.addEventListener("change", () => {
    if (box.checked) state.picked.add(key); else state.picked.delete(key);
    row.classList.toggle("sel", box.checked);
    $("actions").replaceChildren(...actions());
    const old = document.querySelector(".chart");
    if (old) old.replaceWith(chart(state.values.chart, state.values.points));
  });
  if (state.editing === key) {
    const input = el("input", { type: "text", class: "new", value: point.value !== null ? german(point.value) : point.state, "aria-label": "Neuer Wert" });
    const save = async () => {
      await api(`entities/${encoded(state.selected)}/correct`, "POST", { time: point.time, tags: point.tags, value: input.value });
      toast("Wert korrigiert.");
      await loadValues();
    };
    input.addEventListener("keydown", (event) => { if (event.key === "Enter") run(save)(); });
    row.append(input, button("Speichern", save, "main"), button("Abbrechen", () => { state.editing = null; renderDetail(); }));
    requestAnimationFrame(() => input.focus());
  } else {
    row.append(
      el("div", { class: "txt" }, el("b", {}, text), el("span", { class: "small wrap" }, [formatTime(nsToMs(point.time)), point.kind, extra].filter(Boolean).join(", "))),
      button("Korrigieren", () => { state.editing = key; renderDetail(); }));
  }
  return row;
}

function journalCard(entries) {
  return el("div", { class: "card stack" },
    el("h2", {}, "Letzte Eingriffe"),
    el("div", { class: "small" }, "Lassen sich 30 Tage lang zurücknehmen."),
    entries.map((entry) => {
      const from = formatTime(nsToMs(entry.start)), to = formatTime(nsToMs(entry.end));
      return el("div", { class: "row" },
        el("div", { style: "flex:1 1 220px" },
          `${amount(entry.count)} ${entry.action === "delete" ? "gelöscht" : "korrigiert"}`,
          el("div", { class: "small" }, from === to ? `Wert vom ${from}` : `Werte vom ${from} bis ${to}`),
          el("div", { class: "small" }, `Eingriff ${formatTime(entry.at * 1000)}`)),
        button("Rückgängig", async () => {
          await api(`entities/${encoded(state.selected)}/undo`, "POST", { entry: entry.id });
          toast("Rückgängig gemacht.");
          await loadValues();
        }));
    }));
}

// --- defaults and database --------------------------------------------------

function settingsPage() {
  const { defaults, connection, label } = state.settings;
  const mode = el("select", {}, el("option", { value: "changes" }, "Nur Änderungen"), el("option", { value: "all" }, "Jeder empfangene Wert"));
  mode.value = defaults.mode ?? "changes";
  const attributes = el("select", {}, el("option", { value: "none" }, "Keine, nur den Wert"), el("option", { value: "all" }, "Alle"));
  attributes.value = defaults.attributes === "all" ? "all" : "none";
  const repeat = field("Sonst wiederholen nach (min)", german(defaults.repeat_min), "nie", { inputmode: "decimal" });
  const block = field("Höchstens ein Wert alle (s)", german(defaults.block_s), "ohne Grenze", { inputmode: "decimal" });
  const hold = field("Stufe statt Schräge nach Ruhe von (min)", german(defaults.hold_min), "10", { inputmode: "decimal" });
  const saveDefaults = async () => {
    await api("settings/defaults", "PUT", {
      ...defaults, mode: mode.value, attributes: attributes.value === "all" ? "all" : [],
      repeat_min: parseNumber(repeat.input.value), block_s: parseNumber(block.input.value), hold_min: parseNumber(hold.input.value),
    });
    state.settings = await api("settings");
    toast("Vorgaben gespeichert.");
  };

  const labelField = field("Label in Home Assistant", label, "Influx");
  const saveLabel = async () => {
    await api("settings/label", "PUT", { label: labelField.input.value });
    toast("Label gespeichert.");
    await loadEntities();
  };

  const url = field("Adresse", connection.url, "http://influxdb.local:8086", { inputmode: "url", autocapitalize: "off", spellcheck: "false" });
  const database = field("Datenbank", connection.database, "homeassistant_test", { autocapitalize: "off", spellcheck: "false" });
  const user = field("Benutzer", connection.username, "ohne Anmeldung", { autocapitalize: "off", spellcheck: "false", autocomplete: "off" });
  const password = field("Passwort", "", connection.has_password ? "gespeichert" : "", { type: "password", autocomplete: "new-password" });
  const access = () => ({ url: url.input.value, database: database.input.value, username: user.input.value, password: password.input.value });
  const result = el("div", { class: "row", role: "status" });
  const store = async () => {
    await api("settings/connection", "PUT", access());
    toast("Datenbank gespeichert.");
    await go("settings");
    setTimeout(loadStatus, 1500);
  };
  const test = async (create) => {
    result.replaceChildren("Wird geprüft.");
    try {
      const answer = await api("settings/connection/test", "POST", { ...access(), create });
      if (answer.exists) {
        result.replaceChildren(el("span", { style: "flex:1 1 200px" }, `Zugriff funktioniert${answer.version ? `, InfluxDB ${answer.version}` : ""}.`), button("Speichern", store, "main"));
      } else {
        result.replaceChildren(el("span", { style: "flex:1 1 200px" }, "Diese Datenbank gibt es noch nicht oder der Benutzer hat keine Rechte darauf."), button("Anlegen", () => test(true)));
      }
    } catch (error) {
      result.replaceChildren(el("span", { class: "bad", style: "flex:1 1 200px" }, error.message));
    }
  };

  const list = el("textarea", { placeholder: "sensor.beispiel\nswitch.beispiel", spellcheck: "false", autocapitalize: "off" });
  const listResult = el("div", { class: "wrap", role: "status" });
  const enable = async () => {
    listResult.textContent = "Wird eingeschaltet.";
    try {
      const r = await api("enable-list", "POST", { text: list.value });
      listResult.textContent = `${r.enabled} eingeschaltet, ${r.found - r.enabled - r.unknown.length} waren es schon.${r.unknown.length ? ` In Home Assistant nicht gefunden: ${r.unknown.join(", ")}` : ""}`;
    } catch (error) {
      listResult.textContent = "";
      throw error;
    }
    await loadEntities();
  };

  return el("div", { class: "col", style: "max-width:820px;gap:16px" },
    el("div", { class: "card stack" },
      el("h2", {}, "Datenbank"),
      el("div", { class: "grid" }, el("label", {}, "Version", el("select", {}, el("option", {}, "InfluxDB 1.x"))), url.label, database.label, user.label, password.label),
      el("div", { class: "row" }, button("Zugriff prüfen", () => test(false))), result),
    el("div", { class: "card stack" },
      el("h2", {}, "Gilt für alle Entitäten ohne eigene Einstellung"),
      el("div", { class: "grid" }, el("label", {}, "Aufzeichnen", mode), repeat.label, block.label, el("label", {}, "Attribute", attributes), hold.label),
      el("div", { class: "small" }, "Stufe statt Schräge: Ändert sich ein Wert nach längerer Ruhe, wird der alte Wert direkt davor noch einmal geschrieben. Sonst zeichnet Grafana eine schräge Linie. 0 schaltet das ab."),
      el("div", { class: "row" }, button("Speichern", saveDefaults, "main"))),
    el("div", { class: "card stack" },
      el("h2", {}, "Label"),
      el("div", { class: "mut" }, "Aufgezeichnet wird, was dieses Label trägt. Der Schalter in der App setzt und entfernt es."),
      el("div", { class: "grid" }, labelField.label, el("div", {}, button("Speichern", saveLabel)))),
    el("div", { class: "card stack" },
      el("h2", {}, "Viele Entitäten auf einmal einschalten"),
      el("div", { class: "mut" }, "Liste oder YAML einfügen. Alle darin gefundenen Entitäten werden eingeschaltet."),
      list, el("div", { class: "row" }, button("Einschalten", enable)), listResult));
}

// --- status -----------------------------------------------------------------

function statusPage() {
  const s = state.status;
  if (!s || s.failed) return el("div", { class: "card bad" }, s?.failed ?? "Wird geladen.");
  const card = (title, value, text, bad) => el("div", { class: "card" }, el("div", { class: "small" }, title), el("div", { class: `big ${bad ? "bad" : ""}` }, value), el("div", { class: "small wrap" }, text));
  const db = s.influx, waiting = s.buffer.memory + s.buffer.disk;
  const down = db.connected === false;
  const wait = Math.max(0, Math.round(db.next_try - Date.now() / 1000));
  const messages = [
    down ? `InfluxDB: ${db.error} (${formatAgo(db.down_since)})${s.configured ? ". Neue Werte liegen im Puffer." : ""}` : null,
    s.ha.connected ? null : `Home Assistant: ${s.ha.error}`,
    s.buffer.dropped ? `${formatNumber(s.buffer.dropped)} Werte gingen verloren, weil der Puffer voll war.` : null,
    ...s.rejections.map((r) => `${r.measurement ? `${r.measurement}: ` : ""}${r.text} Betroffene Werte wurden nicht gespeichert (${formatAgo(r.at)}).`),
  ].filter(Boolean);
  return el("div", { class: "col", style: "gap:16px" },
    el("div", { class: "grid", style: "align-items:stretch" },
      card("InfluxDB", !s.configured ? "Nicht eingetragen" : down ? "Nicht erreichbar" : db.connected ? "Verbunden" : "Wird verbunden", !s.configured ? "Zugang unter „Vorgaben“ eintragen" : down ? `Nächster Versuch in ${wait} s` : db.version ? `Version ${db.version}` : "", down || !s.configured),
      card("Home Assistant", s.ha.connected ? "Verbunden" : "Nicht verbunden", s.ha.connected ? `${s.recording} Entitäten werden aufgezeichnet` : "Wird neu verbunden", !s.ha.connected),
      card("Puffer im Arbeitsspeicher", `${formatNumber(s.buffer.memory)} von ${formatNumber(s.buffer.limit)}`, s.buffer.disk ? `Dazu ${formatNumber(s.buffer.disk)} auf der Platte` : down && waiting ? "Werden später nachgetragen" : "Nichts auf der Platte", down && waiting > 0),
      card("Zuletzt geschrieben", db.last_write ? formatAgo(db.last_write) : "noch nichts", "Auch als Sensor in Home Assistant")),
    el("div", { class: "card stack" }, messages.length ? messages.map((text) => el("div", { class: "wrap" }, text)) : "Keine offenen Fehler."),
    el("div", { class: "small" }, `Influx Logger ${s.version}`));
}

// --- Home Assistant frame ----------------------------------------------------

const embedded = window.parent !== window;

function navigate(path) {
  if (embedded) window.parent.postMessage({ type: "home-assistant/navigate", path }, window.location.origin);
  else toast("Das geht nur innerhalb von Home Assistant.");
}

// Direct link to an entity: /app/<slug>/<entity id>
let lastRoute = null;
window.addEventListener("message", (event) => {
  if (event.source !== window.parent || event.origin !== window.location.origin) return;
  if (event.data?.type !== "home-assistant/properties") return;
  $("menu").hidden = !event.data.narrow;
  const path = decodeURIComponent(event.data.route?.path ?? "").replace(/^\/+|\/+$/g, "");
  if (path === lastRoute) return;
  lastRoute = path;
  if (/^[a-z0-9_]+\.[a-z0-9_]+$/.test(path)) {
    state.tab = "list";
    run(() => select(path))();
  }
});
$("menu").addEventListener("click", () => window.parent.postMessage({ type: "home-assistant/toggle-menu" }, window.location.origin));
$("lamp").addEventListener("click", run(() => go(state.status?.configured === false ? "settings" : "status")));

renderMain();
await Promise.all([loadStatus(), run(loadEntities)()]);
if (state.status?.configured === false) await run(() => go("settings"))();
if (embedded) window.parent.postMessage({ type: "home-assistant/subscribe-properties" }, window.location.origin);
setInterval(() => document.hidden || loadStatus(), 5000);
setInterval(() => {
  // Not while something is typed or chosen
  if (!document.hidden && state.tab === "list") run(loadEntities)();
}, 15000);
