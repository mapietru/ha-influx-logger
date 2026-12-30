// One entity: history, rules, attributes and the jobs for its values

import { chart } from "./chart.js";
import { ageText, openJob, undo } from "./care.js";
import { attributeText, loadEntities, place, renderList, setAttribute, toggle } from "./list.js";
import { groupedRows, ruleRows, STORE, summary } from "./rules.js";
import { $, state } from "./state.js";
import { amount, block, button, choice, encoded, german, headline, iconButton, note, refill, row, run, segments, textInput, toast, toggleSwitch, value } from "./ui.js";
import { api, el, formatNumber, formatState, formatTime, formatValue, nsToMs, parseNumber, RANGES, range, shifted, toInput, word } from "./util.js";
import { navigate } from "./app.js";

// On a narrow page the rules follow below the values
const firstLimit = () => (!state.mark && matchMedia("(max-width: 1180px)").matches ? 10 : 100);
const compare = new Intl.Collator("de", { numeric: true }).compare;

export async function select(id) {
  if (state.selected !== id) Object.assign(state, { detail: null, values: null, field: "", mark: null, limit: firstLimit(), picked: new Set(), editing: null, confirm: null, offer: null, draft: {}, stored: null });
  state.selected = id;
  $("split").classList.add("open");
  $("main").scrollTop = 0;
  renderList();
  renderEntity();
  await loadDetail();
  await Promise.all([loadValues(), loadStored(), loadOffer()]);
}

export function close() {
  $("split").classList.remove("open");
}

export async function loadDetail() {
  const id = state.selected;
  const detail = await api(`entities/${encoded(id)}`);
  if (state.selected !== id) return;
  const changed = JSON.stringify(detail) !== JSON.stringify(state.detail);
  state.detail = detail;
  if (changed) renderEntity();
}

let valuesRequest = 0;
export async function loadValues() {
  const id = state.selected, request = ++valuesRequest;
  // A marked part belongs to the chart as it is
  if (!state.mark && !["custom", "all"].includes(state.range)) [state.from, state.to] = range(state.range);
  Object.assign(state, { picked: new Set(), editing: null, confirm: null, loadedAt: Date.now() });
  let values;
  try {
    const query = { from: Math.floor(state.from), to: Math.floor(state.to), field: state.field, limit: state.limit };
    if (state.mark) [query.mark_from, query.mark_to] = state.mark.map(Math.floor);
    else if (state.range === "all") query.all = 1;
    values = await api(`entities/${encoded(id)}/values?${new URLSearchParams(query)}`);
  } catch (error) {
    values = { error: error.message };
  }
  // Something may have been picked while the answer was on its way
  if (request !== valuesRequest || state.picked.size || state.editing || state.dragging) return;
  state.values = values;
  if (!values.error) {
    state.field = values.field;
    if (state.range === "all" && !state.mark) [state.from, state.to] = [values.from, values.to];
  }
  renderEntity();
}

export const loadRange = (change) => {
  Object.assign(state, { mark: null, limit: firstLimit() }, change);
  return loadValues();
};

// Do stored values still have another number for their text?
async function loadStored() {
  const id = state.selected;
  if (!state.detail?.mappable) return;
  const { count } = await api(`entities/${encoded(id)}/numbers`);
  if (state.selected !== id) return;
  state.stored = { id, count };
  renderEntity();
}

// After switching on: does Home Assistant know earlier values?
export async function loadOffer(force = false) {
  const id = state.selected;
  const recent = state.entities.find((e) => e.id === id)?.recent;
  if (!force && (!recent || state.declined.has(id))) return null;
  let found;
  try {
    found = await api(`entities/${encoded(id)}/history`);
  } catch (error) {
    if (force) throw error;
    return null;
  }
  if (state.selected !== id) return null;
  state.offer = found.count ? { id, ...found } : null;
  renderEntity();
  return found;
}

export function renderEntity() {
  if (state.page !== "list") return;
  const d = state.detail;
  if (!d) {
    refill($("main"), headline(state.selected ? "Wird geladen" : "Entitäten", state.selected ? "" : "Links eine Entität wählen. Unter „Alle“ stehen auch die, die noch nicht aufgezeichnet werden.", { back: close }));
    return;
  }
  const now = el("div", { class: "now" }, el("b", {}, formatState(d)), d.reported ? el("span", {}, formatTime(Date.parse(d.reported)).slice(0, 16)) : null);
  refill($("main"),
    headline(d.name, [place(d), d.id].filter(Boolean).join(", "), { back: close, right: [now, toggleSwitch(d.on, "Aufzeichnen", () => toggle(d))] }),
    d.renamed_from ? note(`In Home Assistant umbenannt, bisher ${d.renamed_from}. Es geht unter dem alten Namen weiter, bis du etwas anderes wählst.`,
      button("Alten Namen behalten", () => rename(d.id, true)), button("Unter neuem Namen neu beginnen", () => rename(d.id, false))) : null,
    offerBar(d),
    el("div", { class: "cols" },
      el("div", {}, historyPart(d)),
      el("div", { class: "inspector" }, rulesPart(d), d.mappable && (d.rules.store ?? "auto") !== "text" ? numbersEditor(d) : null, attributesPart(d), carePart(d))));
  state.drawMarks?.();
}

async function rename(id, keep) {
  await api(`entities/${encoded(id)}/rename`, "POST", { keep });
  await Promise.all([loadEntities(), loadDetail()]);
  await loadValues();
}

function offerBar(d) {
  const { offer } = state;
  if (offer?.id !== d.id) return null;
  const done = () => { state.offer = null; state.declined.add(d.id); };
  return note(`Home Assistant kennt noch ${amount(offer.count)} von davor, ab ${formatTime(nsToMs(offer.start))}.`,
    button("Übernehmen", async () => {
      const result = await api(`entities/${encoded(d.id)}/history`, "POST");
      done();
      toast(`${amount(result.count)} übernommen.`);
      // Show what was added
      if (nsToMs(offer.start) < state.from) Object.assign(state, { range: "custom", from: nsToMs(offer.start), to: Date.now() });
      await loadRange();
    }, "main"),
    button("Nein", () => { done(); renderEntity(); }));
}

// --- rules ------------------------------------------------------------------

async function put(d, body) {
  const detail = await api(`entities/${encoded(d.id)}`, "PUT", { rules: d.rules, measurement: d.measurement, ...body });
  toast("Gespeichert.");
  if (state.selected === d.id) {
    state.detail = detail;
    document.activeElement?.blur();
    renderEntity();
  }
  await loadEntities();
}

function rulesPart(d) {
  const save = (change) => put(d, { rules: Object.fromEntries(Object.entries({ ...d.rules, ...change }).filter(([, x]) => x !== null)) });
  const kind = d.kind ?? "pair", texts = STORE[kind];
  const options = Object.entries(texts);
  if (kind === "pair") options.unshift(["", `${texts[d.defaults.store_switch ?? "auto"]} (Vorgabe)`]);
  const store = d.rules.store ?? "auto";
  const storeSelect = choice(options, kind === "pair" ? d.rules.store ?? "" : texts[store] ? store : "auto", (key) => save({ store: key || null }), { id: "rule-store" });
  const alias = textInput(d.measurement, d.id, { id: "rule-alias" });
  alias.addEventListener("change", run(() => put(d, { measurement: alias.value })));
  const rows = ruleRows(d, d.rules, d.defaults, save);
  const at = rows.findLastIndex(([group]) => group === "Schreiben") + 1;
  rows.splice(at, 0,
    ["Speichern", row("Speichern als", "Feld in InfluxDB", storeSelect, { cls: `rule ${d.rules.store ? "own" : ""}`, label: "rule-store" })],
    ["Speichern", row("Name in InfluxDB", "Ein neuer Name beginnt eine neue Messreihe", alias, { cls: `rule ${d.measurement === d.id ? "" : "own"}`, label: "rule-alias" })]);
  rows.push(["Aufbewahren", row("Alte Werte verdichten", d.condense ? "Läuft nachts von selbst" : "Weniger Punkte für alte Werte", d.condense
    ? [value(`${ageText(d.condense.days)} auf ${d.condense.seconds / 60} min`), button("Beenden", async () => { await api("condense/stop", "POST", { id: d.id }); await loadDetail(); })]
    : d.kind === "number" ? button("Einrichten", () => openJob("condense", { entity: d.id, rule: true })) : value("nur bei Zahlen", "mut"), { cls: d.condense ? "own" : "" })]);
  const effective = kind === "pair" ? d.rules.store ?? d.defaults.store_switch ?? "auto" : store;
  const written = Object.entries(d.written).map(([key, x]) => `${key}=${typeof x === "string" ? `"${x}"` : x}`).join(", ");
  const count = d.count.yesterday ?? d.count.today;
  return block("Regeln",
    el("p", { class: "sum" }, summary(d), d.on && count ? ` ${d.count.yesterday === null ? "Heute" : "Gestern"} ${amount(count)}.` : "", d.rejected ? ` ${amount(d.rejected)} seit dem Start außerhalb der Grenzen verworfen.` : ""),
    groupedRows(rows),
    effective === "bool" ? el("p", { class: "warn" }, "Neue Werte kommen in das eigene Feld value_bool. Grafana-Abfragen auf value sehen sie nicht, und Mittelwerte gehen mit true/false nicht.")
      : effective === "text" ? el("p", { class: "warn" }, "Grafana-Abfragen auf value sehen neue Werte dann nicht mehr.") : null,
    el("p", { class: "hint wrap" }, "Geschrieben wird: ", el("code", {}, written || "nichts, zurzeit kein Wert")),
    Object.keys(d.rules).some((key) => key !== "attributes") ? el("div", { class: "foot" }, button("Alles auf Vorgabe", () => put(d, { rules: d.rules.attributes ? { attributes: d.rules.attributes } : {} }))) : null);
}

// Which number belongs to which text. All changes are saved together, otherwise
// the steps in between would be written as well.
function numbersEditor(d) {
  const { draft } = state;
  const buttons = el("div", { class: "foot" });
  const store = async () => {
    const numbers = { ...d.numbers };
    for (const [text, input] of Object.entries(draft)) numbers[text] = parseNumber(input);
    state.draft = {};
    try {
      await put(d, { numbers });
    } catch (error) {
      state.draft = draft;
      throw error;
    }
    // The last value with the old number has to be stored first
    setTimeout(run(loadStored), 2000);
  };
  const refresh = () => buttons.replaceChildren(...(Object.keys(draft).length
    ? [button("Zahlen speichern", store, "main"), button("Verwerfen", () => { state.draft = {}; renderEntity(); })] : []));
  const rows = [...new Set([...Object.keys(d.numbers), ...Object.keys(draft)])].map((text, i) => {
    const input = textInput(draft[text] ?? german(d.numbers[text]), "nur Text", { id: `number-${i}`, inputmode: "decimal" });
    input.addEventListener("input", () => { draft[text] = input.value; refresh(); });
    return row(word(d, text), word(d, text) === text ? "" : text, input, { label: `number-${i}` });
  });
  const name = textInput("", "weiterer Text", { id: "number-name", "aria-label": "Weiterer Text" });
  const number = textInput("", "Zahl", { id: "number-value", "aria-label": "Zahl für den weiteren Text", inputmode: "decimal" });
  refresh();
  const different = state.stored?.id === d.id ? state.stored.count : 0;
  return block("Zahl zu jedem Text", rows,
    el("div", { class: "row add" }, name, number, button("Hinzufügen", () => {
      if (!name.value.trim()) throw new Error("Bitte den Text eingeben.");
      parseNumber(number.value);
      draft[name.value.trim()] = number.value;
      name.value = number.value = "";
      renderEntity();
    })),
    buttons,
    different ? note(`${amount(different)} in InfluxDB ${different === 1 ? "hat" : "haben"} noch eine andere oder keine Zahl.`,
      button("Anpassen", async () => {
        const { count } = await api(`entities/${encoded(d.id)}/numbers`, "POST");
        toast(`${amount(count)} angepasst. Steht im Protokoll.`);
        await Promise.all([loadStored(), loadValues()]);
      }, "main")) : null,
    el("p", { class: "hint" }, "Von selbst vergibt die App nur Zahlen für bekannte Wörter wie An und Aus und für feste Listen. Alles andere bleibt Text, bis du eine Zahl einträgst."));
}

function attributesPart(d) {
  const table = (attributes) => attributes.map(({ name, value: x, on }) => row(name, "", [value(attributeText(x)), toggleSwitch(on, `${name} mit aufzeichnen`, () => setAttribute(d.id, name, !on))], { cls: "attr" }));
  const real = d.attributes.filter((a) => a.on || !a.common), common = d.attributes.filter((a) => !a.on && a.common);
  if (!real.length && !common.length) return null;
  return block("Attribute mit aufzeichnen",
    real.length ? table(real) : el("p", { class: "hint" }, "Diese Entität hat keine zusätzlichen Attribute."),
    common.length ? el("details", { open: state.common, ontoggle: (event) => { state.common = event.target.open; } }, el("summary", {}, `Technische und übliche Attribute (${common.length})`), table(common)) : null);
}

function carePart(d) {
  const number = d.kind === "number" || (d.kind === null && d.unit);
  return block("Datenpflege",
    d.on ? row("HA-Verlauf übernehmen", "Etwa 10 Tage, was Home Assistant noch kennt", null, {
      icon: "history", go: async () => {
        const found = await loadOffer(true);
        if (!found?.count) toast("Home Assistant kennt keine weiteren Werte aus der Zeit vor dem Einschalten.");
        else $("main").scrollTop = 0;
      },
    }) : null,
    row("Daten übernehmen", "Andere Messreihe, Datenbank, CSV, HA-Statistik", null, { icon: "database-import-outline", go: () => openJob("import", { entity: d.id }) }),
    number ? row("Alte Werte verdichten", "Weniger Punkte, der Verlauf bleibt", null, { icon: "arrow-collapse-vertical", go: () => openJob("condense", { entity: d.id }) }) : null,
    number ? row("Ausreißer suchen", "Unmögliche Werte finden", null, { icon: "chart-scatter-plot", go: () => openJob("outliers", { entity: d.id }) }) : null,
    row("Zeitraum ändern", "Löschen, setzen oder umrechnen", null, { icon: "pencil-outline", go: () => openJob("change", { entity: d.id, from: state.from, to: state.to, field: state.field }) }),
    row("Messreihe löschen", "Alle Werte und den Namen", null, { icon: "delete-outline", go: () => openJob("drop", { names: [d.measurement] }) }),
    state.values?.journal?.length ? [el("h3", {}, "Letzte Eingriffe"), state.values.journal.slice(0, 5).map((entry) => journalRow(entry))] : null,
    el("div", { class: "foot" }, button("Verlauf in Home Assistant", () => navigate(`/history?entity_id=${encoded(d.id)}`))),
    state.status?.slug ? el("p", { class: "hint wrap" }, `Direktlink für Dashboards: /app/${state.status.slug}/${d.id}`) : null);
}

const ACTIONS = { delete: "gelöscht", correct: "korrigiert", numbers: "mit neuer Zahl", import: "übernommen", condense: "verdichtet", outliers: "Ausreißer entfernt", change: "geändert", drop: "gelöscht, ganze Messreihe" };

export function journalRow(entry, { name } = {}) {
  const from = formatTime(nsToMs(entry.start)), to = formatTime(nsToMs(entry.end));
  const what = `${amount(entry.count)} ${ACTIONS[entry.action] ?? "geändert"}`;
  const about = [name, entry.note, from === to ? `Wert vom ${from}` : `${from.slice(0, 10)} bis ${to.slice(0, 10)}`].filter(Boolean).join(", ");
  return row(entry.state === "interrupted" ? `${what}, unterbrochen` : what, [about, el("br"), formatTime(entry.at * 1000).slice(0, 16)],
    button("Rückgängig", () => undo(entry.id)), { cls: "log" });
}

// --- history ----------------------------------------------------------------

const pointKey = (p) => `${p.time}|${JSON.stringify(p.tags)}`;
// Texts are stored with a suffix, like HA does
const plainName = (name, x) => (typeof x === "string" ? name.replace(/_str$/, "") : name);
const FIXED = new Set(["custom", "all"]);
export const isFixed = () => FIXED.has(state.range);
export const idle = () => !state.picked.size && !state.editing && !state.confirm && !state.mark && !state.dragging;

// Text of a stored value, of the attribute if one is chosen
const shownText = (d, x) => (state.field ? attributeText(x) : typeof x === "string" ? word(d, x) : formatValue(d, x));

function historyPart(d) {
  const day = 86400000;
  const input = (key, label, seconds) => {
    const node = el("input", { id: `range-${key}`, type: "datetime-local", "aria-label": label, value: toInput(new Date(state[key])) });
    node.addEventListener("change", run(async () => {
      const time = new Date(node.value).getTime();
      if (Number.isNaN(time)) return;
      state.range = "custom";
      // The chosen minute belongs to the range as a whole
      state[key] = time + seconds;
      if (state.from > state.to) throw new Error("„Von“ liegt nach „Bis“.");
      await loadRange();
    }));
    return node;
  };
  const page = (direction) => async () => {
    const [start, end] = shifted(state.from, state.range === "day" ? range("yesterday")[1] + day : state.to, direction);
    const today = range("day")[0];
    await loadRange({ from: start, to: end, range: start === today && end - start < day * 1.05 && end > Date.now() ? "day" : "custom" });
  };
  const v = state.values;
  const controls = el("div", { class: "controls" },
    v?.fields?.length ? choice([["", d.unit ? `Wert (${d.unit})` : "Wert"], ...v.fields.map((name) => [name, name])], state.field, (field) => loadRange({ field }), { id: "field", "aria-label": "Wert oder Attribut" }) : null,
    segments(RANGES, state.range, (key) => loadRange({ range: key }), "Zeitraum"),
    el("div", { class: "pager" },
      iconButton("chevron-left", "Eine Zeitspanne zurück", page(-1), { id: "page-back", disabled: state.range === "all" }),
      input("from", "Von", 0), el("span", {}, "bis"), input("to", "Bis", 59999),
      iconButton("chevron-right", "Eine Zeitspanne vor", page(1), { id: "page-next", disabled: state.range === "all" || state.to >= Date.now() - 60000 || !isFixed() })));
  if (!v) return block("", controls, el("p", { class: "none" }, "Werte werden geladen."));
  if (v.error) return block("", controls, note(v.error, button("Neu laden", loadValues)));

  const s = v.summary, long = state.to - state.from > day;
  const when = (ns) => (long ? formatTime(nsToMs(ns)).slice(0, 16) : formatTime(nsToMs(ns)).slice(11));
  const end = (text, p) => (p ? el("span", { title: formatTime(nsToMs(p.t)) }, `${text} `, el("b", {}, state.field ? attributeText(p.v ?? p.s) : formatValue(d, p.v, p.s)), ` ${when(p.t)}`) : null);
  const plain = (text, x) => el("span", {}, `${text} `, el("b", {}, x));
  const number = (x) => (state.field ? formatNumber(x) : formatValue(d, x));
  const numeric = state.field ? s.last?.s === null : d.kind === "number" || (d.kind === null && s.last?.s === null);
  const more = Math.min(200, v.listed - v.points.length);
  return block("", controls,
    v.chart.length ? historyChart(d, v, numeric) : null,
    s.count ? el("div", { class: "ends" }, end("Erster", s.first), end("Letzter", s.last),
      numeric && s.min !== null ? [plain("Min", number(s.min)), plain("Max", number(s.max))] : null, plain("Anzahl", formatNumber(s.count)),
      d.last_change && !state.field ? el("span", { title: "Wiederholungen zählen nicht als Änderung" }, "Geändert ", el("b", {}, formatTime(nsToMs(d.last_change)).slice(0, 16))) : null) : null,
    el("div", { id: "actions", class: "actions" }, actions()),
    v.points.map((point) => valueRow(d, point)),
    v.listed > v.points.length ? el("div", { class: "foot" }, el("span", { class: "mut" }, `Die neuesten ${formatNumber(v.points.length)} von ${formatNumber(v.listed)}`),
      state.limit < 2000 ? button(`${more} weitere`, async () => { state.limit += 200; await loadValues(); }) : null) : null,
    v.points.length ? null : el("p", { class: "none" }, state.mark ? "Im markierten Bereich gibt es keine Werte." : d.on ? "In diesem Zeitraum gibt es keine Werte." : "Keine Werte. Aufgezeichnet wird, sobald du die Entität einschaltest."));
}

// Texts in the order of their numbers, the ones without a number at the end
function chartStates(d, values) {
  const labels = new Map();
  const add = (label, number) => { if (!labels.has(label) || labels.get(label) === null) labels.set(label, number); };
  if (!state.field) {
    if (d.kind === "pair") [0, 1].forEach((n) => add(formatValue(d, n), n));
    const known = Object.entries(d.numbers).filter(([, n]) => n !== null);
    if (known.length <= 12) known.forEach(([text, n]) => add(word(d, text), n));
    else known.filter(([text]) => values.includes(text)).forEach(([text, n]) => add(word(d, text), n));
  }
  values.forEach((x) => add(shownText(d, x), typeof x === "number" ? x : null));
  return [...labels].sort(([a, m], [b, n]) => (m ?? Infinity) - (n ?? Infinity) || compare(a, b)).map(([label]) => label);
}

function historyChart(d, v, numeric) {
  let states = null, number = Number, points = v.chart;
  if (numeric) points = points.map(([t, x]) => [t, Number(x)]).filter(([, x]) => Number.isFinite(x));
  else {
    states = chartStates(d, [...new Set(points.map(([, x]) => x))]);
    const index = new Map(states.map((text, i) => [text, i]));
    number = (x) => index.get(shownText(d, x));
    points = points.map(([t, x]) => [t, number(x)]);
  }
  const node = chart({
    series: [{ name: d.name, points }], from: state.from, to: state.to, states, name: `Verlauf von ${d.name}`,
    unit: numeric && !state.field ? d.unit : null,
    tip: numeric && !state.field ? (x) => formatValue(d, x) : null,
    brush: {
      mark: state.mark,
      start: () => { state.dragging = true; },
      change: async (mark) => {
        state.dragging = false;
        if (!mark) return renderEntity();
        Object.assign(state, { mark, limit: 100 });
        await loadValues();
      },
    },
  });
  state.drawMarks = () => node?.pick(v.points.filter((p) => state.picked.has(pointKey(p)) && p.shown !== null && p.shown !== undefined).map((p) => [nsToMs(p.time), number(p.shown)]));
  return node;
}

function refreshPicked() {
  $("actions")?.replaceChildren(...actions());
  state.drawMarks?.();
}

function actions() {
  const n = state.picked.size, { mark } = state, count = state.values.listed;
  const [start, end] = mark ?? [state.from, state.to];
  const what = state.field ? ` von ${state.field}` : "";
  const show = (confirm) => () => { state.confirm = confirm; refreshPicked(); };
  const remove = (body) => async () => {
    const result = await api(`entities/${encoded(state.selected)}/delete`, "POST", { ...body, field: state.field });
    toast(`${amount(result.count)}${what} gelöscht. Steht im Protokoll.`);
    state.mark = null;
    await loadValues();
  };
  const cancel = el("button", { class: "btn", type: "button", onclick: show(null) }, "Abbrechen");
  if (state.confirm === "picked" && n) {
    const points = state.values.points.filter((p) => state.picked.has(pointKey(p))).map(({ time, tags }) => ({ time, tags }));
    return [el("span", { class: "grow" }, `${amount(n)}${what} aus InfluxDB löschen?`), button("Löschen", remove({ points }), "danger"), cancel];
  }
  if (state.confirm === "range") {
    return [el("span", { class: "grow" }, `Alle ${amount(count)}${what} vom ${formatTime(start)} bis ${formatTime(end)} löschen?`), button("Alle löschen", remove({ from: Math.floor(start), to: Math.floor(end) }), "danger"), cancel];
  }
  if (n) return [el("span", { class: "grow" }, el("b", {}, `${amount(n)} ausgewählt`)), el("button", { class: "btn", type: "button", onclick: show("picked") }, "Löschen"), button("Aufheben", () => { state.picked.clear(); renderEntity(); })];
  if (mark) {
    return [
      el("span", { class: "grow" }, el("b", {}, `${amount(count)} markiert`)),
      button("Hineinzoomen", () => loadRange({ range: "custom", from: start, to: end })),
      ...(count ? [button("Umrechnen", () => openJob("change", { entity: state.selected, from: start, to: end, field: state.field, action: "scale" })), el("button", { class: "btn", type: "button", onclick: show("range") }, "Löschen")] : []),
      button("Aufheben", () => loadRange()),
    ];
  }
  const live = isFixed() ? "Fester Zeitraum." : "Aktualisiert sich.";
  return [el("span", { class: "mut grow" }, `${live} Im Diagramm ziehen oder klicken, um Werte zu finden.`)];
}

function valueRow(d, point) {
  const key = pointKey(point), text = state.field ? attributeText(point.shown) : formatValue(d, point.value, point.state);
  const box = el("input", { type: "checkbox", checked: state.picked.has(key), "aria-label": `Wert ${text} auswählen` });
  const time = formatTime(nsToMs(point.time));
  const pick = [el("label", {}, box), el("span", { class: "time mut" }, time)];
  let node;
  if (state.editing === key) {
    const main = point.value !== null && (point.state === null || d.kind === "number") ? german(point.value) : point.state;
    const old = Object.fromEntries([["", main], ...Object.entries(point.extra).map(([name, x]) => [name, typeof x === "number" ? german(x) : x])].filter(([, x]) => x !== null));
    const inputs = Object.entries(old).map(([name, x], i) => [name, textInput(x, "", { id: `correct-${i}`, "aria-label": name || "Neuer Wert" })]);
    const save = async () => {
      const values = Object.fromEntries(inputs.filter(([name, input]) => input.value !== old[name]).map(([name, input]) => [name, input.value]));
      if (Object.keys(values).length) {
        await api(`entities/${encoded(state.selected)}/correct`, "POST", { time: point.time, tags: point.tags, values });
        toast("Wert korrigiert.");
      }
      state.editing = null;
      await loadValues();
    };
    inputs.forEach(([, input]) => input.addEventListener("keydown", (event) => { if (event.key === "Enter") run(save)(); }));
    node = el("div", { class: "value edit" }, pick,
      el("div", { class: "inputs" }, inputs.map(([name, input]) => (inputs.length > 1 ? el("label", {}, el("span", { class: "mut cut" }, name ? plainName(name, old[name]) : "Wert"), input) : input))),
      el("span", { class: "do" }, button("Speichern", save, "main"), button("Abbrechen", () => { state.editing = null; renderEntity(); })));
    const first = (inputs.find(([name]) => name === state.field || name === `${state.field}_str`) ?? inputs[0])?.[1];
    // Only once, not at every refresh
    if (!state.focused) requestAnimationFrame(() => first?.focus({ preventScroll: true }));
    state.focused = true;
  } else {
    const extra = Object.entries(point.extra).filter(([name, x]) => plainName(name, x) !== state.field).map(([name, x]) => `${plainName(name, x)}: ${attributeText(x)}`);
    if (state.field && (point.state !== null || point.value !== null)) extra.unshift(`Wert: ${formatValue(d, point.value, point.state)}`);
    const info = [point.kind, ...extra].filter(Boolean).join(", ");
    node = el("div", { class: `value ${state.picked.has(key) ? "sel" : ""}` }, pick,
      el("b", { class: "cut", title: text }, text), el("span", { class: "kind mut cut", title: info }, info),
      button("Korrigieren", () => { state.editing = key; state.focused = false; renderEntity(); }, "text"));
  }
  box.addEventListener("change", () => {
    if (box.checked) state.picked.add(key); else state.picked.delete(key);
    state.confirm = null;
    node.classList.toggle("sel", box.checked);
    refreshPicked();
  });
  return node;
}
