import { api, el, formatAgo, formatNumber, formatState, formatTime, formatValue, nsToMs, parseNumber, RANGES, range, svg, timeTicks, toInput, valueTicks, word } from "./util.js";

const LIST_LIMIT = 500;
const $ = (id) => document.getElementById(id);

const state = {
  tab: "list",
  entities: [],
  query: "",
  filter: "all",
  view: { group: "", columns: ["device", "area", "floor"] },
  selected: null,
  // Phone: the details cover the list
  open: false,
  sub: "values",
  detail: null,
  range: "day",
  from: 0,
  to: 0,
  values: null,
  loadedAt: 0,
  picked: new Set(),
  editing: null,
  confirm: null,
  // Values of the HA history that can be taken over: {id, count, start}
  offer: null,
  declined: new Set(),
  status: null,
  settings: null,
};

// The view belongs to the device, not to the app
try {
  Object.assign(state.view, JSON.parse(localStorage.getItem("influx_logger_view") ?? "{}"));
} catch {
  // Storage can be blocked, the defaults remain
}
function saveView(change) {
  Object.assign(state.view, change);
  try {
    localStorage.setItem("influx_logger_view", JSON.stringify(state.view));
  } catch {
    // Only valid until the page is loaded again
  }
  renderList();
}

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

function segments(items, current, go) {
  return items.map(([key, text]) => el("button", { type: "button", "aria-current": String(key === current), onclick: () => go(key) }, text));
}

// A line of a form: text on the left, input on the right
function line(id, text, input) {
  input.id = id;
  return [el("label", { for: id }, text), input];
}

const textInput = (value, placeholder, extra = {}) => el("input", { type: "text", value: value ?? "", placeholder, ...extra });

function choice(options, value, onchange) {
  const select = el("select", { onchange }, options.map(([key, text]) => el("option", { value: key }, text)));
  select.value = value;
  return select;
}

const encoded = (id) => encodeURIComponent(id);
const german = (number) => (number === undefined || number === null ? "" : String(number).replace(".", ","));
const amount = (n) => (n === 1 ? "1 Wert" : `${formatNumber(n)} Werte`);

// New content without losing scroll position, focus and what is being typed
function refill(box, ...children) {
  const scrolled = [box, ...box.querySelectorAll(".scroll")].map((node) => node.scrollTop);
  const active = box.contains(document.activeElement) ? document.activeElement : null;
  const typed = active?.matches("input:not([type=checkbox]), textarea") ? active.value : null;
  box.replaceChildren(...children.flat(Infinity).filter(Boolean));
  [box, ...box.querySelectorAll(".scroll")].forEach((node, i) => (node.scrollTop = scrolled[i] ?? 0));
  const again = active?.id ? $(active.id) : null;
  if (!again) return;
  if (typed !== null) again.value = typed;
  again.focus({ preventScroll: true });
}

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

async function select(id, frame = false) {
  if (state.selected !== id) Object.assign(state, { detail: null, values: null, picked: new Set(), editing: null, confirm: null, offer: null });
  state.selected = id;
  state.open = true;
  if (frame) renderMain();
  else {
    $("main").classList.add("open");
    renderList();
    renderDetail();
  }
  await loadDetail();
  await Promise.all([state.sub === "values" ? loadValues() : null, loadOffer()]);
}

async function loadDetail() {
  const id = state.selected;
  const detail = await api(`entities/${encoded(id)}`);
  if (state.selected !== id) return;
  const changed = JSON.stringify(detail) !== JSON.stringify(state.detail);
  state.detail = detail;
  if (changed) renderDetail();
}

let valuesRequest = 0;
async function loadValues() {
  const id = state.selected, request = ++valuesRequest;
  if (state.range !== "custom") [state.from, state.to] = range(state.range);
  Object.assign(state, { picked: new Set(), editing: null, confirm: null, loadedAt: Date.now() });
  let values;
  try {
    values = await api(`entities/${encoded(id)}/values?from=${Math.floor(state.from)}&to=${Math.floor(state.to)}`);
  } catch (error) {
    values = { error: error.message };
  }
  // Something may have been picked while the answer was on its way
  if (request !== valuesRequest || state.picked.size || state.editing) return;
  state.values = values;
  renderDetail();
}

// After switching on: does Home Assistant know earlier values?
async function loadOffer(force = false) {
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
  renderDetail();
  return found;
}

// --- frame ----------------------------------------------------------------

function renderLamp() {
  const s = state.status, lamp = $("lamp");
  const [text, ok] = !s ? ["", true]
    : s.failed ? ["App nicht erreichbar", false]
    : !s.configured ? ["Datenbank eintragen", false]
    : !s.ha.connected ? ["Home Assistant nicht verbunden", false]
    : s.influx.connected === false ? ["InfluxDB nicht erreichbar", false]
    : s.label_lost ? [`Label „${s.label_lost}“ fehlt`, false]
    : s.influx.connected ? ["InfluxDB verbunden", true]
    : ["InfluxDB wird verbunden", true];
  lamp.replaceChildren(el("span", {}, text));
  lamp.setAttribute("aria-label", text);
  lamp.classList.toggle("bad", !ok);
}

async function go(tab) {
  if (tab === "settings") state.settings = await api("settings");
  state.tab = tab;
  renderMain();
}

function renderMain() {
  $("tabs").replaceChildren(...segments([["list", "Entitäten"], ["settings", "Vorgaben"], ["status", "Status"]], state.tab, (key) => run(() => go(key))()));
  $("main").classList.toggle("open", state.tab !== "list" || state.open);
  if (state.tab !== "list") {
    const content = el("div", { class: "scroll" }, state.tab === "settings" ? settingsPage() : statusPage());
    refill($("main"), el("section", { class: "pane detail" }, content));
    return;
  }
  const search = el("input", {
    type: "search", class: "grow", placeholder: "Name, Gerät, Raum oder ID suchen", "aria-label": "Entität suchen", value: state.query,
    oninput: (event) => { state.query = event.target.value; renderList(); },
  });
  const group = choice([["", "keine"], ["area", "Raum"], ["floor", "Etage"], ["device", "Gerät"]], state.view.group, (event) => saveView({ group: event.target.value }));
  rowCache.clear();
  $("main").replaceChildren(
    el("section", { class: "pane list" },
      el("div", { class: "bar" }, search, el("label", {}, "Gruppieren", group)),
      el("div", { id: "filters", class: "bar", style: "padding-top:0" }),
      el("div", { id: "rows", class: "scroll lined" })),
    el("section", { id: "detail", class: "pane detail" }));
  renderList();
  renderDetail();
}

// --- list -----------------------------------------------------------------

const COLUMNS = [["device", "Gerät", "minmax(0,1fr)"], ["area", "Raum", "minmax(0,.8fr)"], ["floor", "Etage", "minmax(0,.5fr)"], ["id", "ID", "minmax(0,1.5fr)"]];
const rowCache = new Map();
const compare = new Intl.Collator("de", { numeric: true }).compare;

const place = (e) => [e.device, e.area, e.floor].filter(Boolean).join(" · ");
const byPlace = (a, b) => (a.level ?? 99) - (b.level ?? 99) || compare(a.floor || "\uffff", b.floor || "\uffff") || compare(a.area || "\uffff", b.area || "\uffff") || compare(a.device || "\uffff", b.device || "\uffff");

function grouped(entities) {
  const key = state.view.group;
  if (!key) return [["", [...entities].sort((a, b) => b.recent - a.recent || compare(a.name, b.name) || byPlace(a, b) || compare(a.id, b.id))]];
  const title = {
    area: (e) => (e.area ? [e.floor, e.area].filter(Boolean).join(" · ") : "Ohne Raum"),
    floor: (e) => e.floor || "Ohne Etage",
    device: (e) => (e.device ? [e.device, e.area].filter(Boolean).join(" · ") : "Ohne Gerät"),
  }[key];
  const order = key === "device" ? (a, b) => compare(a.device || "\uffff", b.device || "\uffff") || byPlace(a, b) : (a, b) => !a[key] - !b[key] || byPlace(a, b);
  const groups = new Map();
  for (const e of [...entities].sort((a, b) => order(a, b) || compare(a.name, b.name))) {
    const name = title(e);
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(e);
  }
  return [...groups];
}

function renderList() {
  const rows = $("rows");
  if (!rows) return;
  const shown = COLUMNS.filter(([key]) => state.view.columns.includes(key));
  const on = state.entities.filter((e) => e.on).length;
  const chip = (text, pressed, click, cls = "") => el("button", { class: `chip ${cls}`, type: "button", "aria-pressed": String(pressed), onclick: click }, text);
  $("filters").replaceChildren(
    ...[["all", `Alle ${state.entities.length}`], ["on", `An ${on}`], ["off", `Aus ${state.entities.length - on}`]]
      .map(([key, text]) => chip(text, state.filter === key, () => { state.filter = key; renderList(); })),
    el("span", { class: "column mut push" }, "Spalten"),
    ...COLUMNS.map(([key, text]) => chip(text, state.view.columns.includes(key), () => {
      const old = state.view.columns;
      saveView({ columns: old.includes(key) ? old.filter((x) => x !== key) : [...old, key] });
    }, "column")));

  const words = state.query.toLowerCase().split(/\s+/).filter(Boolean);
  const found = state.entities.filter((e) => (state.filter === "all" || (state.filter === "on") === e.on)
    && words.every((w) => `${e.name} ${place(e)} ${e.id}`.toLowerCase().includes(w)));
  rows.style.setProperty("--columns", `minmax(0,1.6fr) ${shown.map(([, , width]) => width).join(" ")} 96px 40px`);
  const nodes = [cached("head", state.view.columns, () => el("div", { class: "item head" },
    el("span", {}, "Name"), shown.map(([, text]) => el("span", { class: "column" }, text)), el("span", { class: "val" }, "Wert"), el("span", {}, "An")))];
  let left = LIST_LIMIT;
  for (const [title, entities] of grouped(found)) {
    if (left <= 0) break;
    if (title) nodes.push(cached(`group ${title}`, entities.length, () => el("div", { class: "group" }, title, " ", el("span", {}, entities.length))));
    nodes.push(...entities.slice(0, left).map((entity) => entityRow(entity, shown)));
    left -= entities.length;
  }
  if (found.length > LIST_LIMIT) nodes.push(el("div", { class: "empty" }, `${found.length - LIST_LIMIT} weitere, bitte Suche eingrenzen.`));
  if (!found.length) nodes.push(el("div", { class: "empty" }, "Keine Entität gefunden."));
  // Rows that did not change stay in place, so nothing jumps and the focus remains
  nodes.forEach((node, i) => { if (rows.children[i] !== node) rows.insertBefore(node, rows.children[i] ?? null); });
  while (rows.children.length > nodes.length) rows.lastChild.remove();
}

// The same node as long as its content is the same
function cached(key, content, make) {
  const signature = JSON.stringify(content);
  const old = rowCache.get(key);
  if (old?.signature === signature) return old.node;
  const node = make();
  rowCache.set(key, { signature, node });
  if (old?.node.isConnected) {
    const focused = [...old.node.children].indexOf(document.activeElement);
    old.node.replaceWith(node);
    if (focused >= 0) node.children[focused]?.focus({ preventScroll: true });
  }
  return node;
}

function entityRow(entity, shown) {
  const selected = entity.id === state.selected;
  const open = run(() => select(entity.id));
  const cell = (content, props) => el("button", { type: "button", tabindex: "-1", onclick: open, ...props }, content);
  return cached(entity.id, [entity, selected, state.view.columns], () => el("div", { class: `item ${selected ? "sel" : ""}` },
    el("button", { type: "button", class: "cut", title: entity.id, onclick: open },
      el("b", { class: "cut" }, entity.name, entity.renamed ? el("span", { class: "tag" }, " umbenannt") : null),
      el("span", { class: "place cut" }, place(entity) || entity.id)),
    shown.map(([key]) => cell(entity[key], { class: "column cut mut", title: entity[key] })),
    cell(formatState(entity), { class: "val cut", title: entity.state }),
    el("button", { class: "switch", type: "button", role: "switch", "aria-checked": String(entity.on), "aria-label": `${entity.name} ${place(entity)} aufzeichnen`, onclick: run(() => toggle(entity)) }, el("span"))));
}

async function toggle(entity) {
  const on = !entity.on;
  await api(`entities/${encoded(entity.id)}/enabled`, "POST", { on });
  toast(on ? `${entity.name} wird aufgezeichnet.` : `${entity.name} wird nicht mehr aufgezeichnet.`);
  await loadEntities();
  if (state.selected !== entity.id) return;
  await loadDetail();
  // The first value needs a moment until it is in the database
  setTimeout(run(async () => {
    if (state.selected !== entity.id) return;
    if (state.sub === "values" && idle()) await loadValues();
    if (on) await loadOffer();
  }), 2500);
}

// --- details --------------------------------------------------------------

function renderDetail() {
  const box = $("detail");
  if (!box) return;
  const d = state.detail;
  if (!d) {
    box.replaceChildren(
      el("div", { class: "bar" }, el("button", { class: "btn back", type: "button", onclick: close }, "Zurück"), el("span", { class: "mut" }, state.selected ? "Wird geladen." : "Links eine Entität wählen.")));
    return;
  }
  const subs = segments([["values", "Verlauf"], ["set", "Einstellungen"]], state.sub, (key) => run(async () => {
    state.sub = key;
    renderDetail();
    if (key === "values") await loadValues();
  })());
  refill(box,
    el("div", { class: "bar" },
      el("button", { class: "btn back", type: "button", onclick: close }, "Zurück"),
      el("div", { class: "grow" },
        el("div", { class: "title cut" }, d.name, " ", el("span", {}, formatState(d))),
        el("div", { class: "mut cut", title: d.id }, [place(d), d.id].filter(Boolean).join(", "))),
      el("div", { class: "segs" }, subs)),
    d.on ? null : el("div", { class: "bar note" }, el("span", { class: "grow" }, "Wird nicht aufgezeichnet."), button("Aufzeichnen", () => toggle(d), "main")),
    d.renamed_from ? renameBar(d) : null,
    offerBar(d),
    ...(state.sub === "set" ? [settingsPane(d)] : valuesPane(d)));
}

function close() {
  state.open = false;
  $("main").classList.remove("open");
}

function renameBar(d) {
  return el("div", { class: "bar note" },
    el("span", { class: "grow wrap" }, `In Home Assistant umbenannt, bisher ${d.renamed_from}. Es geht unter dem alten Namen weiter, bis du etwas anderes wählst.`),
    button("Alten Namen behalten", () => rename(d.id, true)),
    button("Unter neuem Namen neu beginnen", () => rename(d.id, false)));
}

async function rename(id, keep) {
  await api(`entities/${encoded(id)}/rename`, "POST", { keep });
  await Promise.all([loadEntities(), loadDetail()]);
  if (state.sub === "values") await loadValues();
}

function offerBar(d) {
  const offer = state.offer;
  if (offer?.id !== d.id) return null;
  const done = () => { state.offer = null; state.declined.add(d.id); };
  return el("div", { class: "bar note" },
    el("span", { class: "grow" }, `Home Assistant kennt noch ${amount(offer.count)} von davor, ab ${formatTime(nsToMs(offer.start))}.`),
    button("Übernehmen", async () => {
      const result = await api(`entities/${encoded(d.id)}/history`, "POST");
      done();
      toast(`${amount(result.count)} übernommen.`);
      // Show what was added
      if (nsToMs(offer.start) < state.from) {
        state.range = "custom";
        state.from = nsToMs(offer.start);
        state.to = Date.now();
      }
      state.sub = "values";
      await loadValues();
    }, "main"),
    button("Nein", () => { done(); renderDetail(); }));
}

const STORE_TEXTS = {
  number: { auto: "Automatisch (Zahl)", text: "Nur Text" },
  pair: { auto: "Automatisch (Zahl und Text)", number: "Nur Zahl (1/0)", text: "Nur Text", bool: "Boolean (true/false)" },
  text: { auto: "Automatisch (Text und Zahl dazu)", number: "Nur Zahl", text: "Nur Text" },
};

function settingsPane(d) {
  const { rules, defaults } = d;
  const put = async (body) => {
    const detail = await api(`entities/${encoded(d.id)}`, "PUT", { rules, measurement: d.measurement, ...body });
    toast("Gespeichert.");
    if (state.selected === d.id) {
      state.detail = detail;
      renderDetail();
    }
    await loadEntities();
  };
  const save = (change) => {
    const next = { ...rules, ...change };
    for (const key of Object.keys(next)) if (next[key] === null) delete next[key];
    return put({ rules: next });
  };
  const number = (key, text, none) => {
    const input = textInput(german(rules[key]), defaults[key] ? `Vorgabe: ${german(defaults[key])}` : none, { inputmode: "decimal" });
    input.addEventListener("change", run(() => save({ [key]: parseNumber(input.value) })));
    return line(`rule-${key}`, text, input);
  };
  const MODES = { changes: "Nur Änderungen", all: "Jeder empfangene Wert" };
  const mode = rules.mode ?? defaults.mode ?? "changes";
  const modes = choice([["", `Vorgabe: ${MODES[defaults.mode ?? "changes"]}`], ...Object.entries(MODES)], rules.mode ?? "", run((event) => save({ mode: event.target.value || null })));

  const kind = d.kind ?? "pair";
  const texts = STORE_TEXTS[kind];
  const store = rules.store ?? (kind === "pair" ? defaults.store_switch : null) ?? "auto";
  const options = Object.entries(texts);
  if (kind === "pair") options.unshift(["", `Vorgabe: ${texts[defaults.store_switch ?? "auto"]}`]);
  const stores = choice(options, kind === "pair" ? rules.store ?? "" : texts[store] ? store : "auto", run((event) => save({ store: event.target.value || null })));
  const written = Object.entries(d.written).map(([key, value]) => `${key}=${typeof value === "string" ? `"${value}"` : value}`).join(", ");

  const alias = textInput(d.measurement, d.id, { autocapitalize: "off", spellcheck: "false" });
  alias.addEventListener("change", run(() => put({ measurement: alias.value })));

  const warning = kind === "pair" && store === "bool"
    ? "Neue Werte kommen in das eigene Feld value_bool, bisherige bleiben als Zahl in value. Grafana-Abfragen auf value sehen die neuen Werte dann nicht, und Mittelwerte gehen mit true/false nicht."
    : store === "text" ? "Grafana-Abfragen auf value sehen neue Werte dann nicht mehr." : null;

  return el("div", { class: "scroll lined" }, el("div", { class: "sets" },
    el("div", {}, el("h2", {}, "Wann aufzeichnen"),
      el("div", { class: "form" },
        line("rule-mode", "Aufzeichnen", modes),
        mode === "changes" ? number("repeat_min", "Sonst wiederholen (min)", "nie") : null,
        mode === "changes" ? number("min_delta", "Mindestdifferenz", "jede Änderung") : null,
        number("block_s", "Höchstens ein Wert alle (s)", "ohne Grenze")),
      el("p", {}, "Leer bedeutet Vorgabe. 0 schaltet eine Vorgabe für diese Entität ab.")),
    el("div", {}, el("h2", {}, "Wie speichern"),
      el("div", { class: "form" },
        line("rule-store", "Speichern als", stores),
        el("span", {}, "Geschrieben wird"), el("code", {}, written || "nichts, zurzeit kein Wert"),
        line("rule-alias", "Name in InfluxDB", alias),
        kind === "number" ? [
          number("min_value", "Gültig von", "ohne Grenze"),
          number("max_value", "Gültig bis", "ohne Grenze"),
          number("decimals", "Nachkommastellen", "nicht runden")] : null),
      warning ? el("div", { class: "hint" }, warning) : null,
      d.rejected ? el("p", {}, `${amount(d.rejected)} seit dem Start außerhalb der Grenzen verworfen.`) : null),
    kind === "text" && store !== "text" ? numbersEditor(d, (numbers) => put({ numbers })) : null,
    attributesTable(d, save),
    el("div", { class: "wide" },
      el("div", { class: "row" },
        d.on ? button("Werte aus dem HA-Verlauf übernehmen", async () => {
          const found = await loadOffer(true);
          if (!found?.count) toast("Home Assistant kennt keine weiteren Werte aus der Zeit vor dem Einschalten.");
        }) : null,
        button("Verlauf in Home Assistant", () => navigate(`/history?entity_id=${encoded(d.id)}`)),
        Object.keys(rules).length ? button("Alles auf Vorgabe zurücksetzen", () => put({ rules: {} })) : null),
      state.status?.slug ? el("p", { class: "wrap" }, `Direktlink für Dashboards: /app/${state.status.slug}/${d.id}`) : null)));
}

// Which number belongs to which text
function numbersEditor(d, save) {
  const rows = Object.entries(d.numbers).map(([text, value], i) => {
    const input = textInput(german(value), "nur Text", { inputmode: "decimal" });
    input.addEventListener("change", run(() => save({ ...d.numbers, [text]: parseNumber(input.value) })));
    return line(`number-${i}`, word(d, text) === text ? text : `${word(d, text)} (${text})`, input);
  });
  const name = textInput("", "weiterer Text", { id: "number-name", "aria-label": "Weiterer Text", autocapitalize: "off", spellcheck: "false" });
  const value = textInput("", "Zahl", { id: "number-value", "aria-label": "Zahl für den weiteren Text", inputmode: "decimal" });
  return el("div", {}, el("h2", {}, "Zahl zu jedem Text"),
    el("div", { class: "form" }, rows, name, el("div", { class: "row", style: "margin:0;flex-wrap:nowrap" }, value, button("Hinzufügen", () => {
      if (!name.value.trim()) throw new Error("Bitte den Text eingeben.");
      const numbers = { ...d.numbers, [name.value.trim()]: parseNumber(value.value) };
      name.value = value.value = "";
      return save(numbers);
    }))),
    el("p", {}, d.free_text
      ? "Diese Entität hat zu viele verschiedene Texte, deshalb vergibt die App hier keine Zahlen von selbst."
      : "Neue Texte bekommen automatisch die nächste freie Zahl. Vergebene Zahlen ändert die App nie. Eine Änderung gilt für neue Werte."));
}

function attributesTable(d, save) {
  const names = d.attributes.map((a) => a.name);
  const all = (d.rules.attributes ?? d.defaults.attributes) === "all";
  const chosen = all ? names : Array.isArray(d.rules.attributes) ? d.rules.attributes : [];
  return el("div", { class: "wide" }, el("h2", {}, "Attribute mit aufzeichnen"),
    d.attributes.map(({ name, value }, i) => el("label", { class: "attr" },
      el("input", {
        id: `attribute-${i}`, type: "checkbox", checked: chosen.includes(name),
        onchange: run((event) => save({ attributes: event.target.checked ? [...chosen, name] : chosen.filter((x) => x !== name) })),
      }),
      el("span", { class: "cut", title: name }, name),
      el("b", { class: "cut", title: value === null ? "" : String(value) }, value === null ? "–" : typeof value === "number" ? formatNumber(value) : String(value)))),
    names.length ? null : el("span", { class: "mut" }, "Diese Entität hat keine Attribute."));
}

// --- values ---------------------------------------------------------------

const pointKey = (p) => `${p.time}|${JSON.stringify(p.tags)}`;
const FIXED = new Set(["custom", "lweek", "lweek2"]);
const idle = () => !state.picked.size && !state.editing && !state.confirm;

function valuesPane(d) {
  const from = (key, text, seconds) => {
    const input = el("input", { type: "datetime-local", class: `date ${state.range === "custom" ? "custom" : ""}`, "aria-label": text, value: toInput(new Date(state[key])) });
    input.addEventListener("change", run(async () => {
      const time = new Date(input.value).getTime();
      if (Number.isNaN(time)) return;
      state.range = "custom";
      // The chosen minute belongs to the range as a whole
      state[key] = time + seconds;
      if (state.from > state.to) return toast("„Von“ liegt nach „Bis“.");
      await loadValues();
    }));
    input.id = `range-${key}`;
    return input;
  };
  const ranges = choice(RANGES, state.range, run(async (event) => {
    state.range = event.target.value;
    if (state.range === "custom") renderDetail();
    else await loadValues();
  }));
  ranges.id = "range";
  ranges.setAttribute("aria-label", "Zeitraum");
  const live = !FIXED.has(state.range) && idle();
  const controls = el("div", { class: "bar" }, ranges, from("from", "Von", 0), from("to", "Bis", 59999),
    el("span", { class: `live ${live ? "" : "off"}`, id: "live" }, liveText()));
  const v = state.values;
  if (!v) return [controls, el("div", { class: "empty" }, "Werte werden geladen.")];
  if (v.error) return [controls, el("div", { class: "bar" }, el("span", { class: "bad grow" }, v.error), button("Neu laden", loadValues))];
  const s = v.summary;
  const long = state.to - state.from > 86400000;
  const when = (ns) => (long ? formatTime(nsToMs(ns)) : formatTime(nsToMs(ns)).slice(11));
  const end = (text, p) => el("span", {}, `${text} `, el("b", {}, p ? formatValue(d, p.v, p.s) : "–"), p ? ` (${when(p.t)})` : "");
  const plain = (text, value) => el("span", {}, `${text} `, el("b", {}, value));
  const measured = d.kind === "number" || (d.kind === null && s.last?.s === null);
  return [
    controls,
    v.chart.length ? chart(d, v, measured) : s.count ? el("div", { class: "empty" }, "Zu diesen Texten gibt es keine Zahlen, deshalb keine Kurve.") : null,
    el("div", { class: "ends" },
      end("Erster", s.first), end("Letzter", s.last),
      measured && s.min !== null ? [plain("Min", formatValue(d, s.min)), plain("Max", formatValue(d, s.max))] : null,
      plain("Anzahl", formatNumber(s.count)),
      d.last_change ? el("span", { title: "Wiederholungen zählen nicht als Änderung" }, "Zuletzt geändert ", el("b", {}, formatTime(nsToMs(d.last_change)))) : null),
    el("div", { id: "actions", class: "bar actions" }, actions()),
    el("div", { class: "scroll lined" },
      v.points.map((point) => valueRow(d, point)),
      s.count > v.points.length ? el("div", { class: "empty" }, `Angezeigt werden die neuesten ${v.points.length} Werte. Für ältere bitte den Zeitraum eingrenzen.`) : null,
      v.points.length ? null : el("div", { class: "empty" }, "In diesem Zeitraum gibt es keine Werte."),
      v.journal.length ? journal(v.journal) : null),
  ].filter(Boolean);
}

const liveText = () => (FIXED.has(state.range) ? "Fester Zeitraum" : idle() ? "Aktualisiert sich" : "Angehalten");

function chart(d, v, measured) {
  const values = v.chart.map(([, value]) => value);
  let low = values.reduce((a, b) => Math.min(a, b)), high = values.reduce((a, b) => Math.max(a, b));
  let ticks;
  if (measured) {
    ticks = valueTicks(low, high);
    [low, high] = [ticks[0], ticks[ticks.length - 1]];
  } else {
    // States: one line per state that has a number
    const known = d.kind === "text" ? Object.values(d.numbers).filter((n) => n !== null) : [0, 1];
    ticks = [...new Set([...values, ...known])].sort((a, b) => a - b);
    [low, high] = [ticks[0], ticks[ticks.length - 1]];
    const room = (high - low || 1) * 0.08;
    [low, high] = [low - room, high + room];
    if (ticks.length > 12) ticks = ticks.filter((_, i) => i % Math.ceil(ticks.length / 12) === 0);
  }
  const from = state.from, to = Math.max(state.to, from + 1);
  const x = (t) => ((t - from) / (to - from)) * 100;
  const y = (value) => 100 - ((value - low) / (high - low)) * 100;
  const path = "M" + v.chart.map(([t, value], i) => {
    const [px, py] = [(x(t) * 10).toFixed(2), y(value).toFixed(2)];
    return i && !measured ? `H${px}V${py}` : `${i ? "L" : ""}${px} ${py}`;
  }).join("");
  const dot = (t, value, cls = "") => el("span", { class: `dot ${cls}`, style: `left:${x(t)}%;top:${y(value)}%` });
  const label = (value) => (measured ? formatNumber(value) : formatValue({ ...d, unit: null }, value));
  const top = ticks[ticks.length - 1];
  const marks = el("div", { id: "marks" });
  const hover = el("div");
  const plot = el("div", { class: "plot", role: "img", "aria-label": `Verlauf von ${d.name}` },
    ticks.map((value) => el("div", { class: "tick", style: `top:${y(value)}%` }, el("span", { class: "cut" }, measured && value === top && d.unit ? `${label(value)} ${d.unit}` : label(value)))),
    svg("svg", { viewBox: "0 0 1000 100", preserveAspectRatio: "none", "aria-hidden": "true" }, svg("path", { d: path })),
    marks, hover);
  state.drawMarks = () => marks.replaceChildren(...v.points
    .filter((p) => state.picked.has(pointKey(p)) && typeof p.value === "number").map((p) => dot(nsToMs(p.time), p.value)));
  state.drawMarks();
  plot.addEventListener("pointermove", (event) => {
    const box = plot.getBoundingClientRect();
    const at = from + ((event.clientX - box.left) / box.width) * (to - from);
    const [t, value] = v.chart.reduce((best, p) => (Math.abs(p[0] - at) < Math.abs(best[0] - at) ? p : best));
    const side = x(t) > 55 ? `right:${100 - x(t)}%;margin-right:10px` : `left:${x(t)}%;margin-left:10px`;
    hover.replaceChildren(el("span", { class: "cross", style: `left:${x(t)}%` }), dot(t, value, "at"),
      el("div", { class: "tip", style: side }, el("b", {}, formatValue(d, value)), " ", el("span", { class: "mut" }, formatTime(t))));
  });
  plot.addEventListener("pointerleave", () => hover.replaceChildren());
  const longest = Math.max(...ticks.map((value) => label(value).length + (measured && value === top && d.unit ? d.unit.length + 1 : 0)));
  return el("div", { class: "chart", style: `--axis:${Math.min(130, Math.max(44, 22 + longest * 7))}px` }, plot,
    el("div", { class: "times" }, timeTicks(from, to).map(([t, text]) => {
      const at = x(t);
      return el("span", { style: `left:${at}%;transform:translateX(${at > 97 ? "-100%" : at < 3 ? "0" : "-50%"})` }, text);
    })));
}

function refreshPicked() {
  $("actions")?.replaceChildren(...actions());
  state.drawMarks?.();
  const live = $("live");
  live.textContent = liveText();
  live.classList.toggle("off", FIXED.has(state.range) || !idle());
}

function actions() {
  const n = state.picked.size, count = state.values.summary.count;
  const show = (what) => () => { state.confirm = what; refreshPicked(); };
  const remove = (body) => async () => {
    const result = await api(`entities/${encoded(state.selected)}/delete`, "POST", body);
    toast(`${amount(result.count)} gelöscht.`);
    await loadValues();
  };
  const cancel = el("button", { class: "btn", type: "button", onclick: show(null) }, "Abbrechen");
  if (state.confirm === "picked" && n) {
    const points = state.values.points.filter((p) => state.picked.has(pointKey(p))).map(({ time, tags }) => ({ time, tags }));
    return [el("span", {}, `${amount(n)} aus InfluxDB löschen?`), button("Löschen", remove({ points }), "redfull"), cancel];
  }
  if (state.confirm === "range") {
    const text = `Alle ${amount(count)} vom ${formatTime(state.from)} bis ${formatTime(state.to)} löschen?`;
    return [el("span", {}, text), button("Alle löschen", remove({ from: Math.floor(state.from), to: Math.floor(state.to) }), "redfull"), cancel];
  }
  if (n) return [el("button", { class: "btn red", type: "button", onclick: show("picked") }, `${amount(n)} löschen`)];
  return [
    el("span", { class: "mut" }, "Werte ankreuzen zum Löschen."),
    count ? el("button", { class: "btn text push", type: "button", onclick: show("range") }, "Alle im Zeitraum löschen") : "",
  ];
}

function valueRow(d, point) {
  const key = pointKey(point), text = formatValue(d, point.value, point.state);
  const extra = Object.entries(point.extra).map(([k, v]) => `${k}: ${typeof v === "number" ? formatNumber(v) : v}`).join(", ");
  const box = el("input", { type: "checkbox", checked: state.picked.has(key), "aria-label": `Wert ${text} auswählen` });
  const time = formatTime(nsToMs(point.time));
  const pick = [el("label", {}, box), el("span", { class: "time mut cut", title: time }, time)];
  let row;
  if (state.editing === key) {
    const input = textInput(point.value !== null && (point.state === null || d.kind === "number") ? german(point.value) : point.state, "", { id: "correct", "aria-label": "Neuer Wert" });
    const save = async () => {
      await api(`entities/${encoded(state.selected)}/correct`, "POST", { time: point.time, tags: point.tags, value: input.value });
      toast("Wert korrigiert.");
      await loadValues();
    };
    input.addEventListener("keydown", (event) => { if (event.key === "Enter") run(save)(); });
    row = el("div", { class: "value edit" }, pick, input, button("Speichern", save, "text main"), button("Abbrechen", () => { state.editing = null; renderDetail(); }, "text"));
    requestAnimationFrame(() => input.focus({ preventScroll: true }));
  } else {
    const info = [point.kind, extra].filter(Boolean).join(", ");
    row = el("div", { class: `value ${state.picked.has(key) ? "sel" : ""}` }, pick,
      el("b", { class: "cut", title: text }, text), el("span", { class: "kind mut cut", title: info }, info),
      button("Korrigieren", () => { state.editing = key; renderDetail(); }, "text"));
  }
  box.addEventListener("change", () => {
    if (box.checked) state.picked.add(key); else state.picked.delete(key);
    state.confirm = null;
    row.classList.toggle("sel", box.checked);
    refreshPicked();
  });
  return row;
}

function journal(entries) {
  return [
    el("div", { class: "group" }, "Letzte Eingriffe ", el("span", {}, "30 Tage lang rückgängig zu machen")),
    entries.map((entry) => {
      const from = formatTime(nsToMs(entry.start)), to = formatTime(nsToMs(entry.end));
      const what = `${amount(entry.count)} ${entry.action === "delete" ? "gelöscht" : "korrigiert"}`;
      return el("div", { class: "undo" },
        el("span", { class: "grow" }, what, el("span", { class: "mut" }, from === to ? `, vom ${from}` : `, vom ${from} bis ${to}`)),
        button("Rückgängig", async () => {
          await api(`entities/${encoded(state.selected)}/undo`, "POST", { entry: entry.id });
          toast("Rückgängig gemacht.");
          await loadValues();
        }, "text"));
    })];
}

// --- defaults and database --------------------------------------------------

function settingsPage() {
  const { defaults, connection, label } = state.settings;
  const decimal = { inputmode: "decimal" }, raw = { autocapitalize: "off", spellcheck: "false" };
  const mode = choice([["changes", "Nur Änderungen"], ["all", "Jeder empfangene Wert"]], defaults.mode ?? "changes");
  const store = choice(Object.entries(STORE_TEXTS.pair), defaults.store_switch ?? "auto");
  const attributes = choice([["none", "Keine, nur den Wert"], ["all", "Alle"]], defaults.attributes === "all" ? "all" : "none");
  const repeat = textInput(german(defaults.repeat_min), "nie", decimal);
  const block = textInput(german(defaults.block_s), "ohne Grenze", decimal);
  const hold = textInput(german(defaults.hold_min), "10", decimal);
  const saveDefaults = async () => {
    await api("settings/defaults", "PUT", {
      ...defaults, mode: mode.value, store_switch: store.value, attributes: attributes.value === "all" ? "all" : [],
      repeat_min: parseNumber(repeat.value), block_s: parseNumber(block.value), hold_min: parseNumber(hold.value),
    });
    state.settings = await api("settings");
    toast("Vorgaben gespeichert.");
  };

  const labelInput = textInput(label, "Influx");
  const saveLabel = async () => {
    await api("settings/label", "PUT", { label: labelInput.value });
    toast("Label gespeichert.");
    await loadEntities();
  };

  const url = textInput(connection.url, "http://influxdb.local:8086", { ...raw, inputmode: "url" });
  const database = textInput(connection.database, "homeassistant_test", raw);
  const user = textInput(connection.username, "ohne Anmeldung", { ...raw, autocomplete: "off" });
  const password = textInput("", connection.has_password ? "gespeichert" : "", { type: "password", autocomplete: "new-password" });
  const access = () => ({ url: url.value, database: database.value, username: user.value, password: password.value });
  const result = el("div", { class: "row", role: "status" });
  const store_access = async () => {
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
        result.replaceChildren(el("span", { class: "grow" }, `Zugriff funktioniert${answer.version ? `, InfluxDB ${answer.version}` : ""}.`), button("Speichern", store_access, "main"));
      } else {
        result.replaceChildren(el("span", { class: "grow" }, "Diese Datenbank gibt es noch nicht oder der Benutzer hat keine Rechte darauf."), button("Anlegen", () => test(true)));
      }
    } catch (error) {
      result.replaceChildren(el("span", { class: "bad grow" }, error.message));
    }
  };

  const list = el("textarea", { placeholder: "sensor.beispiel\nswitch.beispiel", "aria-label": "Liste der Entitäten", ...raw });
  const listResult = el("p", { class: "wrap", role: "status" });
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

  return el("div", { class: "sets" },
    el("div", {}, el("h2", {}, "Gilt für alle ohne eigene Einstellung"),
      el("div", { class: "form" },
        line("default-mode", "Aufzeichnen", mode),
        line("default-repeat", "Sonst wiederholen (min)", repeat),
        line("default-block", "Höchstens ein Wert alle (s)", block),
        line("default-store", "Ein/Aus speichern als", store),
        line("default-attributes", "Attribute", attributes),
        line("default-hold", "Stufe statt Schräge nach (min)", hold)),
      el("p", {}, "Stufe statt Schräge: Ändert sich ein Wert nach längerer Ruhe, wird der alte Wert direkt davor noch einmal geschrieben. Sonst zeichnet Grafana eine schräge Linie. 0 schaltet das ab."),
      el("div", { class: "row" }, button("Speichern", saveDefaults, "main"))),
    el("div", {}, el("h2", {}, "Datenbank (InfluxDB 1.x)"),
      el("div", { class: "form" }, line("db-url", "Adresse", url), line("db-name", "Datenbank", database), line("db-user", "Benutzer", user), line("db-password", "Passwort", password)),
      el("div", { class: "row" }, button("Zugriff prüfen", () => test(false))), result),
    el("div", {}, el("h2", {}, "Label"),
      el("div", { class: "form" }, line("label-name", "Label in Home Assistant", labelInput)),
      el("p", {}, "Aufgezeichnet wird, was dieses Label trägt. Der Schalter in der App setzt und entfernt es. Ein neuer Name benennt das Label auch in Home Assistant um."),
      el("div", { class: "row" }, button("Speichern", saveLabel))),
    el("div", {}, el("h2", {}, "Viele Entitäten auf einmal einschalten"),
      list, el("p", {}, "Liste oder YAML einfügen. Alle darin gefundenen Entitäten werden eingeschaltet."),
      el("div", { class: "row" }, button("Einschalten", enable)), listResult));
}

// --- status -----------------------------------------------------------------

function statusPage() {
  const s = state.status;
  if (!s || s.failed) return el("div", { class: "empty bad" }, s?.failed ?? "Wird geladen.");
  const card = (title, value, text, bad) => el("div", {}, el("span", { class: "mut" }, title), el("b", { class: bad ? "bad" : "" }, value), el("span", { class: "mut wrap" }, text));
  const db = s.influx, waiting = s.buffer.memory + s.buffer.disk;
  const down = db.connected === false;
  const wait = Math.max(0, Math.round(db.next_try - Date.now() / 1000));
  const messages = [
    down ? `InfluxDB: ${db.error} (${formatAgo(db.down_since)})${s.configured ? ". Neue Werte liegen im Puffer." : ""}` : null,
    s.ha.connected ? null : `Home Assistant: ${s.ha.error}`,
    s.label_lost ? `Das Label „${s.label_lost}“ gibt es in Home Assistant nicht mehr. Ohne Label wird nichts aufgezeichnet. Der Schalter einer Entität legt es neu an, viele auf einmal gehen unter „Vorgaben“.` : null,
    s.buffer.dropped ? `${formatNumber(s.buffer.dropped)} Werte gingen verloren, weil der Puffer voll war.` : null,
    ...s.rejections.map((r) => `${r.measurement ? `${r.measurement}: ` : ""}${r.text} (${formatAgo(r.at)})`),
  ].filter(Boolean);
  return el("div", { style: "padding:12px 14px" },
    el("div", { class: "stats" },
      card("InfluxDB", !s.configured ? "Nicht eingetragen" : down ? "Nicht erreichbar" : db.connected ? "Verbunden" : "Wird verbunden", !s.configured ? "Zugang unter „Vorgaben“ eintragen" : down ? `Nächster Versuch in ${wait} s` : db.version ? `Version ${db.version}` : "", down || !s.configured),
      card("Home Assistant", s.ha.connected ? "Verbunden" : "Nicht verbunden", s.ha.connected ? `${s.recording} Entitäten werden aufgezeichnet` : "Wird neu verbunden", !s.ha.connected),
      card("Puffer im Arbeitsspeicher", `${formatNumber(s.buffer.memory)} von ${formatNumber(s.buffer.limit)}`, s.buffer.disk ? `Dazu ${formatNumber(s.buffer.disk)} auf der Platte` : down && waiting ? "Werden später nachgetragen" : "Nichts auf der Platte", down && waiting > 0),
      card("Zuletzt geschrieben", db.last_write ? formatAgo(db.last_write) : "noch nichts", "Auch als Sensor in Home Assistant")),
    el("div", { style: "padding:16px 0" }, messages.length ? messages.map((text) => el("div", { class: "wrap" }, text)) : "Keine offenen Fehler."),
    el("div", { class: "mut" }, `Influx Logger ${s.version}`));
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
    run(() => select(path, true))();
  }
});
$("menu").addEventListener("click", () => window.parent.postMessage({ type: "home-assistant/toggle-menu" }, window.location.origin));
$("lamp").addEventListener("click", run(() => go(state.status?.configured === false ? "settings" : "status")));

renderMain();
await Promise.all([loadStatus(), run(loadEntities)()]);
if (state.status?.configured === false) await run(() => go("settings"))();
if (embedded) window.parent.postMessage({ type: "home-assistant/subscribe-properties" }, window.location.origin);

// The page keeps itself up to date, but never while something is picked or typed
const typing = () => $("detail")?.contains(document.activeElement) && document.activeElement.matches("input:not([type=checkbox]), select");
let round = 0;
setInterval(async () => {
  if (document.hidden) return;
  round += 1;
  await loadStatus();
  if (state.tab !== "list" || state.status.failed) return;
  try {
    if (round % 2 === 0) await loadEntities();
    if (!state.detail || typing()) return;
    await loadDetail();
    // Long ranges are more work for the database
    const pause = state.to - state.from > 2 * 86400000 ? 60000 : 9000;
    if (state.sub === "values" && !FIXED.has(state.range) && idle() && Date.now() - state.loadedAt > pause) await loadValues();
  } catch {
    // The lamp shows the problem, the next round tries again
  }
}, 5000);
