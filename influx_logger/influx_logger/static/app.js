import { api, el, formatAgo, formatNumber, formatState, formatTime, formatValue, nsToMs, parseNumber, RANGES, range, shifted, svg, timeTicks, toInput, valueTicks, word } from "./util.js";

const LIST_LIMIT = 500;
const $ = (id) => document.getElementById(id);

const state = {
  tab: "list",
  entities: [],
  query: "",
  filter: "all",
  view: { group: "", columns: ["floor", "area", "device"], attributes: false, collapsed: [], split: 44 },
  // Entities whose attributes are shown differently from the switch above the list
  opened: new Set(),
  selected: null,
  // Phone: the details cover the list
  open: false,
  sub: "values",
  detail: null,
  range: "day",
  from: 0,
  to: 0,
  // Attribute in the chart, empty for the value itself
  field: "",
  // Part of the range marked in the chart
  mark: null,
  dragging: false,
  limit: 100,
  values: null,
  loadedAt: 0,
  picked: new Set(),
  editing: null,
  confirm: null,
  // Values of the HA history that can be taken over: {id, count, start}
  offer: null,
  declined: new Set(),
  // Numbers for texts that are not saved yet: {text: input}
  draft: {},
  // Stored values with another number than now: {id, count}
  stored: null,
  status: null,
  facts: null,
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
  const open = state.view.attributes ? "all" : [...state.opened].join(",");
  state.entities = await api(`entities?open=${open}`);
  if (state.tab === "list") renderList();
}

async function select(id, frame = false) {
  if (state.selected !== id) Object.assign(state, { detail: null, values: null, field: "", mark: null, limit: 100, picked: new Set(), editing: null, confirm: null, offer: null, draft: {}, stored: null });
  state.selected = id;
  state.open = true;
  if (frame) renderMain();
  else {
    $("main").classList.add("open");
    renderList();
    renderDetail();
  }
  await loadDetail();
  await Promise.all([state.sub === "values" ? loadValues() : loadStored(), loadOffer()]);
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
  renderDetail();
}

const loadRange = (change) => {
  Object.assign(state, { mark: null, limit: 100 }, change);
  return loadValues();
};

// Do stored values still have another number for their text?
async function loadStored() {
  const id = state.selected;
  if (!state.detail?.mappable) return;
  const { count } = await api(`entities/${encoded(id)}/numbers`);
  if (state.selected !== id) return;
  state.stored = { id, count };
  renderDetail();
}

async function loadFacts() {
  try {
    state.facts = await api("database");
  } catch (error) {
    state.facts = { error: error.message };
  }
  if (state.tab === "status") renderMain();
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
  if (tab === "settings") [state.settings, state.proposals] = await Promise.all([api("settings"), api("numbers")]);
  state.tab = tab;
  renderMain();
  if (tab === "status" && state.status?.configured) await loadFacts();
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
    divider(),
    el("section", { id: "detail", class: "pane detail" }));
  $("main").style.setProperty("--split", `${state.view.split}%`);
  widthWatch.disconnect();
  widthWatch.observe($("rows"));
  renderList();
  renderDetail();
}

// --- list -----------------------------------------------------------------

// Smallest width in pixels, and who gives way first when space is short
const COLUMNS = [["floor", "Etage", 46, 4], ["area", "Raum", 60, 3], ["name", "Name", 130, 5], ["device", "Gerät", 60, 2], ["id", "ID", 90, 1]];
const COMPACT = 520;
const rowCache = new Map();
const compare = new Intl.Collator("de", { numeric: true }).compare;
const chip = (text, pressed, click, extra = {}) => el("button", { class: "chip", type: "button", "aria-pressed": pressed === null ? null : String(pressed), onclick: click, ...extra }, text);

const place = (e) => [e.floor, e.area, e.device].filter(Boolean).join(" · ");
const last = "\uffff";
const byPlace = (a, b) => (a.level ?? 99) - (b.level ?? 99) || compare(a.floor || last, b.floor || last) || compare(a.area || last, b.area || last);
const byName = (a, b) => compare(a.name, b.name) || compare(a.device || last, b.device || last) || compare(a.id, b.id);

let rowsWidth = 0;
const widthWatch = new ResizeObserver(([entry]) => {
  if (Math.abs(entry.contentRect.width - rowsWidth) > 1) renderList();
});

// Moves the border between list and details
function divider() {
  const set = (percent) => {
    state.view.split = Math.min(75, Math.max(20, percent));
    $("main").style.setProperty("--split", `${state.view.split}%`);
  };
  const node = el("div", { class: "divider", role: "separator", tabindex: "0", "aria-orientation": "vertical", "aria-label": "Breite der Liste" });
  node.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    node.setPointerCapture(event.pointerId);
    const box = $("main").getBoundingClientRect();
    node.onpointermove = (move) => set(((move.clientX - box.left) / box.width) * 100);
    node.onpointerup = node.onpointercancel = () => { node.onpointermove = null; saveView({}); };
  });
  node.addEventListener("keydown", (event) => {
    const step = { ArrowLeft: -2, ArrowRight: 2 }[event.key];
    if (step) { set(state.view.split + step); saveView({}); }
  });
  return node;
}

const canvas = document.createElement("canvas").getContext("2d");
const measured = new Map();
function textWidth(text, bold = false) {
  const key = `${bold}${text}`;
  if (!measured.has(key)) {
    if (measured.size > 20000) measured.clear();
    canvas.font = `${bold ? "600 " : ""}14px ${getComputedStyle(document.body).fontFamily}`;
    measured.set(key, Math.ceil(canvas.measureText(text).width) + 2);
  }
  return measured.get(key);
}

// As wide as the content needs. If that is too much, the id is cut first.
function columnWidths(columns, entities, width) {
  let value = Math.min(150, entities.reduce((most, e) => Math.max(most, textWidth(formatState(e))), 40));
  const sizes = columns.map(([key, title, least]) => Math.max(least, textWidth(title), entities.reduce(
    (most, e) => Math.max(most, textWidth(e[key], key === "name") + (key === "name" ? (e.extra ? 34 : 0) + (e.renamed ? 80 : 0) : 0)), 0)));
  let over = sizes.reduce((a, b) => a + b, 0) + value + 40 + (columns.length + 1) * 10 + 18 - width;
  for (const column of [...columns].sort((a, b) => a[3] - b[3])) {
    if (over <= 0) break;
    if (column[0] === "name") {
      // Long values give way before the name
      const less = Math.min(over, Math.max(0, value - 90));
      value -= less;
      over -= less;
    }
    const i = columns.indexOf(column), less = Math.min(over, sizes[i] - column[2]);
    sizes[i] -= less;
    over -= less;
  }
  return [...sizes.map((size, i) => (columns[i][0] === "name" ? `minmax(${size}px,1fr)` : `${size}px`)), `${value}px`, "40px"].join(" ");
}

function grouped(entities, columns) {
  const key = state.view.group;
  const placed = columns.some(([name]) => name === "floor" || name === "area");
  if (!key) return [["", [...entities].sort((a, b) => (placed ? byPlace(a, b) : 0) || byName(a, b))]];
  const title = {
    area: (e) => (e.area ? [e.floor, e.area].filter(Boolean).join(" · ") : "Ohne Raum"),
    floor: (e) => e.floor || "Ohne Etage",
    device: (e) => (e.device ? [e.device, e.area].filter(Boolean).join(" · ") : "Ohne Gerät"),
  }[key];
  const order = key === "device" ? (a, b) => compare(a.device || last, b.device || last) || byPlace(a, b) : (a, b) => !a[key] - !b[key] || byPlace(a, b);
  const groups = new Map();
  for (const e of [...entities].sort((a, b) => order(a, b) || byName(a, b))) {
    const name = title(e);
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(e);
  }
  return [...groups];
}

function renderList() {
  const rows = $("rows");
  if (!rows) return;
  const { view } = state;
  rowsWidth = rows.clientWidth;
  const compact = rowsWidth < COMPACT;
  // What the headline of a group says is not repeated in each row
  const hidden = { area: ["floor", "area"], floor: ["floor"], device: ["device"] }[view.group] ?? [];
  const columns = COLUMNS.filter(([key]) => key === "name" || (!compact && view.columns.includes(key) && !hidden.includes(key)));

  const words = state.query.toLowerCase().split(/\s+/).filter(Boolean);
  const passes = { all: () => true, on: (e) => e.on, off: (e) => !e.on, recent: (e) => e.recent };
  const count = (key) => state.entities.filter(passes[key]).length;
  const found = state.entities.filter((e) => passes[state.filter](e) && words.every((w) => `${e.name} ${place(e)} ${e.id}`.toLowerCase().includes(w)));
  const groups = grouped(found, columns);
  const titles = groups.map(([title]) => `${view.group} ${title}`);
  const closed = new Set(words.length ? [] : view.collapsed);
  const allClosed = titles.every((title) => closed.has(title));

  $("filters").replaceChildren(
    ...[["all", "Alle"], ["on", "An"], ["off", "Aus"], ["recent", "Neu"]].filter(([key]) => key !== "recent" || state.filter === key || count(key))
      .map(([key, text]) => chip(`${text} ${count(key)}`, state.filter === key, () => { state.filter = key; renderList(); }, key === "recent" ? { title: "In den letzten 24 Stunden eingeschaltet" } : {})),
    el("span", { class: "push" }),
    ...(compact ? [] : [el("span", { class: "mut" }, "Spalten"), ...COLUMNS.filter(([key]) => key !== "name").map(([key, text]) => chip(text, view.columns.includes(key), () =>
      saveView({ columns: view.columns.includes(key) ? view.columns.filter((x) => x !== key) : [...view.columns, key] }), { disabled: hidden.includes(key) }))]),
    chip("Attribute", view.attributes, run(async () => { state.opened.clear(); saveView({ attributes: !view.attributes }); await loadEntities(); }), { title: "Zusätzliche Attribute unter jeder Entität zeigen" }),
    ...(view.group ? [chip(allClosed ? "Alle ausklappen" : "Alle einklappen", null, () => saveView({ collapsed: allClosed ? [] : titles }))] : []));

  rows.classList.toggle("compact", compact);
  rows.style.setProperty("--columns", compact ? "minmax(0,1fr) auto 44px" : columnWidths(columns, found, rowsWidth));
  const nodes = compact ? [] : [cached("head", columns, () => el("div", { class: "item head" },
    columns.map(([, text]) => el("span", {}, text)), el("span", { class: "val" }, "Wert"), el("span", {}, "An")))];
  let left = LIST_LIMIT, more = 0;
  for (const [i, [title, entities]] of groups.entries()) {
    const key = titles[i], isClosed = closed.has(key);
    if (title) {
      nodes.push(cached(`group ${key}`, [entities.length, isClosed], () => el("button", {
        class: "group", type: "button", "aria-expanded": String(!isClosed),
        onclick: () => saveView({ collapsed: isClosed ? view.collapsed.filter((x) => x !== key) : [...view.collapsed, key] }),
      }, el("span", { class: "arrow" }), title, " ", el("span", { class: "mut" }, entities.length))));
      if (isClosed) continue;
    }
    for (const entity of entities.slice(0, Math.max(0, left))) {
      const open = view.attributes !== state.opened.has(entity.id);
      nodes.push(entityRow(entity, columns, compact, open));
      if (open) nodes.push(...entity.attributes.map((attribute) => attributeRow(entity, attribute)));
    }
    more += Math.max(0, entities.length - Math.max(0, left));
    left -= entities.length;
  }
  if (more) nodes.push(el("div", { class: "empty" }, `${more} weitere, bitte Suche eingrenzen.`));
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
    const inside = (x) => [x, ...x.querySelectorAll("button, input")];
    const focused = inside(old.node).indexOf(document.activeElement);
    old.node.replaceWith(node);
    if (focused >= 0) inside(node)[focused]?.focus({ preventScroll: true });
  }
  return node;
}

function entityRow(entity, columns, compact, opened) {
  const selected = entity.id === state.selected;
  const open = run(() => select(entity.id));
  const cell = (content, props) => el("button", { type: "button", tabindex: "-1", onclick: open, ...props }, content);
  const unfold = async () => {
    if (state.opened.has(entity.id)) state.opened.delete(entity.id);
    else state.opened.add(entity.id);
    if (entity.attributes.length) renderList();
    else await loadEntities();
  };
  const name = () => el("div", { class: "name" },
    el("button", { type: "button", class: "cell cut", title: entity.id, onclick: open },
      el("b", { class: "cut" }, entity.name, entity.renamed ? el("span", { class: "tag" }, " umbenannt") : null),
      compact ? el("span", { class: "place cut" }, place(entity) || entity.id) : null),
    entity.extra ? el("button", { type: "button", class: "more", "aria-expanded": String(opened), "aria-label": `${entity.extra} Attribute von ${entity.name}`, title: "Zusätzliche Attribute", onclick: run(unfold) }, `${opened ? "−" : "+"}${entity.extra}`) : null);
  return cached(entity.id, [entity, selected, columns, compact, opened], () => el("div", { class: `item ${selected ? "sel" : ""}` },
    columns.map(([key]) => (key === "name" ? name() : cell(entity[key], { class: "cell cut mut", title: entity[key] }))),
    cell(formatState(entity), { class: "cell val cut", title: entity.state }),
    el("button", { class: "switch", type: "button", role: "switch", "aria-checked": String(entity.on), "aria-label": `${entity.name} ${place(entity)} aufzeichnen`, onclick: run(() => toggle(entity)) }, el("span"))));
}

const attributeText = (value) => (value === null || value === undefined ? "–" : typeof value === "number" ? formatNumber(value) : String(value));

async function setAttribute(id, name, on) {
  await api(`entities/${encoded(id)}/attribute`, "POST", { name, on });
  await Promise.all([loadEntities(), state.selected === id ? loadDetail() : null]);
}

function attributeRow(entity, { name, value, on }) {
  return cached(`${entity.id} ${name}`, [value, on], () => el("div", { class: "extra" },
    el("label", { title: "Mit aufzeichnen" }, el("input", {
      type: "checkbox", checked: on, "aria-label": `${name} von ${entity.name} mit aufzeichnen`,
      onchange: run((event) => setAttribute(entity.id, name, event.target.checked)),
    })),
    el("button", {
      type: "button", class: "cell cut", title: "Im Verlauf zeigen",
      onclick: run(async () => {
        if (state.selected !== entity.id) await select(entity.id);
        state.sub = "values";
        await loadRange({ field: name });
      }),
    }, name),
    el("span", { class: "cut val", title: attributeText(value) }, attributeText(value))));
}

async function toggle(entity) {
  const on = !entity.on;
  await api(`entities/${encoded(entity.id)}/enabled`, "POST", { on });
  toast(on ? `${entity.name} wird aufgezeichnet.` : `${entity.name} wird nicht mehr aufgezeichnet.`);
  await loadEntities();
  if (on) {
    // The moment to choose attributes and to see what will be written
    state.sub = "set";
    await select(entity.id);
  }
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
    await (key === "values" ? loadValues() : loadStored());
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
      await loadRange();
    }, "main"),
    button("Nein", () => { done(); renderDetail(); }));
}

const STORE_TEXTS = {
  number: { auto: "Zahl", text: "Nur Text" },
  pair: { auto: "Zahl und Text", number: "Nur Zahl (1/0)", text: "Nur Text", bool: "Boolean (true/false)" },
  text: { auto: "Text und Zahl", number: "Nur Zahl", text: "Nur Text" },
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
  const MODES = { changes: "Änderungen", all: "Jeder Empfang" };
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
    d.mappable && store !== "text" ? numbersEditor(d, (numbers) => put({ numbers })) : null,
    attributesTable(d),
    el("div", { class: "wide" },
      el("div", { class: "row" },
        d.on && state.offer?.id !== d.id ? button("Werte aus dem HA-Verlauf übernehmen", async () => {
          const found = await loadOffer(true);
          if (!found?.count) toast("Home Assistant kennt keine weiteren Werte aus der Zeit vor dem Einschalten.");
        }) : null,
        button("Verlauf in Home Assistant", () => navigate(`/history?entity_id=${encoded(d.id)}`)),
        Object.keys(rules).length ? button("Alles auf Vorgabe zurücksetzen", () => put({ rules: {} })) : null),
      state.status?.slug ? el("p", { class: "wrap" }, `Direktlink für Dashboards: /app/${state.status.slug}/${d.id}`) : null)));
}

// Which number belongs to which text. All changes are saved together, otherwise
// the steps in between would be written as well.
function numbersEditor(d, save) {
  const { draft } = state;
  const buttons = el("div", { class: "row" });
  const store = async () => {
    const numbers = { ...d.numbers };
    for (const [text, input] of Object.entries(draft)) numbers[text] = parseNumber(input);
    await save(numbers);
    state.draft = {};
    renderDetail();
    // The last value with the old number has to be stored first
    setTimeout(run(loadStored), 2000);
  };
  const refresh = () => buttons.replaceChildren(...(Object.keys(draft).length
    ? [button("Zahlen speichern", store, "main"), button("Verwerfen", () => { state.draft = {}; renderDetail(); })] : []));
  const rows = [...new Set([...Object.keys(d.numbers), ...Object.keys(draft)])].map((text, i) => {
    const input = textInput(draft[text] ?? german(d.numbers[text]), "nur Text", { inputmode: "decimal" });
    input.addEventListener("input", () => { draft[text] = input.value; refresh(); });
    return line(`number-${i}`, word(d, text) === text ? text : `${word(d, text)} (${text})`, input);
  });
  const name = textInput("", "weiterer Text", { id: "number-name", "aria-label": "Weiterer Text", autocapitalize: "off", spellcheck: "false" });
  const value = textInput("", "Zahl", { id: "number-value", "aria-label": "Zahl für den weiteren Text", inputmode: "decimal" });
  refresh();
  const different = state.stored?.id === d.id ? state.stored.count : 0;
  return el("div", {}, el("h2", {}, "Zahl zu jedem Text"),
    el("div", { class: "form" }, rows, name, el("div", { class: "row", style: "margin:0;flex-wrap:nowrap" }, value, button("Hinzufügen", () => {
      if (!name.value.trim()) throw new Error("Bitte den Text eingeben.");
      parseNumber(value.value);
      draft[name.value.trim()] = value.value;
      name.value = value.value = "";
      renderDetail();
    }))),
    buttons,
    different ? el("div", { class: "hint row" },
      el("span", { class: "grow" }, `${amount(different)} in InfluxDB ${different === 1 ? "hat" : "haben"} noch eine andere oder keine Zahl.`),
      button("Anpassen", async () => {
        const { count } = await api(`entities/${encoded(d.id)}/numbers`, "POST");
        toast(`${amount(count)} angepasst. Rückgängig geht unten im Verlauf.`);
        await loadStored();
      }, "main")) : null,
    el("p", {}, "Von selbst vergibt die App nur Zahlen für bekannte Wörter wie An und Aus und für Entitäten mit fester Liste. Alles andere bleibt Text, bis du eine Zahl einträgst."));
}

function attributesTable(d) {
  const table = (attributes) => attributes.map(({ name, value, on }) => el("label", { class: "attr" },
    el("input", { id: `attribute-${name}`, type: "checkbox", checked: on, onchange: run((event) => setAttribute(d.id, name, event.target.checked)) }),
    el("span", { class: "cut", title: name }, name),
    el("b", { class: "cut", title: attributeText(value) }, attributeText(value))));
  const real = d.attributes.filter((a) => a.on || !a.common), common = d.attributes.filter((a) => !a.on && a.common);
  return el("div", { class: "wide" }, el("h2", {}, "Attribute mit aufzeichnen"),
    real.length ? table(real) : el("span", { class: "mut" }, "Diese Entität hat keine zusätzlichen Attribute."),
    common.length ? el("details", { open: state.common, ontoggle: (event) => { state.common = event.target.open; } }, el("summary", {}, `Übliche HA-Attribute (${common.length})`), table(common)) : null);
}

// --- values ---------------------------------------------------------------

const pointKey = (p) => `${p.time}|${JSON.stringify(p.tags)}`;
// Texts are stored with a suffix, like HA does
const plainName = (name, value) => (typeof value === "string" ? name.replace(/_str$/, "") : name);
const FIXED = new Set(["custom", "yesterday", "all"]);
const idle = () => !state.picked.size && !state.editing && !state.confirm && !state.mark && !state.dragging;

// Text of a stored value, of the attribute if one is chosen
const shownText = (d, value) => (state.field ? attributeText(value) : typeof value === "string" ? word(d, value) : formatValue(d, value));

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
      await loadRange();
    }));
    input.id = `range-${key}`;
    return input;
  };
  const ranges = choice(RANGES, state.range, run(async (event) => {
    state.range = event.target.value;
    if (state.range === "custom") renderDetail();
    else await loadRange();
  }));
  ranges.id = "range";
  ranges.setAttribute("aria-label", "Zeitraum");
  const page = (direction, text, title, disabled) => el("button", {
    class: "btn page", type: "button", "aria-label": title, title, disabled,
    onclick: run(async () => {
      const [start, end] = shifted(state.from, state.range === "day" ? range("yesterday")[1] + 86400000 : state.to, direction);
      const today = range("day")[0];
      await loadRange({ from: start, to: end, range: start === today && end - start < 90000000 && end > Date.now() ? "day" : "custom" });
    }),
  }, text);
  const v = state.values;
  const fields = v?.fields?.length ? choice([["", d.unit ? `Wert (${d.unit})` : "Wert"], ...v.fields.map((name) => [name, name])], state.field, run((event) => loadRange({ field: event.target.value }))) : null;
  if (fields) {
    fields.id = "field";
    fields.setAttribute("aria-label", "Wert oder Attribut");
  }
  const live = !FIXED.has(state.range) && idle();
  const controls = el("div", { class: "bar" }, fields, ranges,
    page(-1, "‹", "Eine Zeitspanne zurück", state.range === "all"),
    page(1, "›", "Eine Zeitspanne vor", state.range === "all" || state.to >= Date.now() - 60000 || !FIXED.has(state.range)),
    from("from", "Von", 0), from("to", "Bis", 59999),
    el("span", { class: `live ${live ? "" : "off"}`, id: "live" }, liveText()));
  if (!v) return [controls, el("div", { class: "empty" }, "Werte werden geladen.")];
  if (v.error) return [controls, el("div", { class: "bar" }, el("span", { class: "bad grow" }, v.error), button("Neu laden", loadValues))];
  const s = v.summary;
  const long = state.to - state.from > 86400000;
  const when = (ns) => (long ? formatTime(nsToMs(ns)) : formatTime(nsToMs(ns)).slice(11));
  const end = (text, p) => el("span", {}, `${text} `, el("b", {}, p ? (state.field ? attributeText(p.v ?? p.s) : formatValue(d, p.v, p.s)) : "–"), p ? ` (${when(p.t)})` : "");
  const plain = (text, value) => el("span", {}, `${text} `, el("b", {}, value));
  const number = (value) => (state.field ? formatNumber(value) : formatValue(d, value));
  const numeric = state.field ? s.last?.s === null : d.kind === "number" || (d.kind === null && s.last?.s === null);
  const more = Math.min(200, v.listed - v.points.length);
  return [
    controls,
    v.chart.length ? chart(d, v, numeric) : null,
    el("div", { class: "ends" },
      end("Erster", s.first), end("Letzter", s.last),
      numeric && s.min !== null ? [plain("Min", number(s.min)), plain("Max", number(s.max))] : null,
      plain("Anzahl", formatNumber(s.count)),
      d.last_change && !state.field ? el("span", { title: "Wiederholungen zählen nicht als Änderung" }, "Zuletzt geändert ", el("b", {}, formatTime(nsToMs(d.last_change)))) : null),
    el("div", { id: "actions", class: "bar actions" }, actions()),
    el("div", { class: "scroll lined" },
      v.points.map((point) => valueRow(d, point)),
      v.listed > v.points.length ? el("div", { class: "empty row" }, `Angezeigt sind die neuesten ${formatNumber(v.points.length)} von ${formatNumber(v.listed)}.`,
        state.limit < 2000 ? button(`${more} weitere`, async () => { state.limit += 200; await loadValues(); }) : null) : null,
      v.points.length ? null : el("div", { class: "empty" }, state.mark ? "Im markierten Bereich gibt es keine Werte." : "In diesem Zeitraum gibt es keine Werte."),
      v.journal.length ? journal(v.journal) : null),
  ].filter(Boolean);
}

const liveText = () => (!idle() ? "Angehalten" : FIXED.has(state.range) ? "Fester Zeitraum" : "Aktualisiert sich");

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
  values.forEach((value) => add(shownText(d, value), typeof value === "number" ? value : null));
  return [...labels].sort(([a, m], [b, n]) => (m ?? Infinity) - (n ?? Infinity) || compare(a, b)).map(([label]) => label);
}

function chart(d, v, numeric) {
  let points = v.chart, ticks, low, high, label, number;
  if (numeric) {
    points = points.map(([t, value]) => [t, Number(value)]).filter(([, value]) => Number.isFinite(value));
    if (!points.length) return null;
    number = (value) => value;
    const values = points.map(([, value]) => value);
    ticks = valueTicks(values.reduce((a, b) => Math.min(a, b)), values.reduce((a, b) => Math.max(a, b)));
    [low, high] = [ticks[0], ticks[ticks.length - 1]];
    label = formatNumber;
  } else {
    const states = chartStates(d, [...new Set(points.map(([, value]) => value))]);
    const index = new Map(states.map((text, i) => [text, i]));
    number = (value) => index.get(shownText(d, value));
    ticks = states.map((_, i) => i).filter((i) => i % Math.ceil(states.length / 12) === 0);
    const room = (states.length - 1 || 1) * 0.08;
    [low, high] = [-room, states.length - 1 + room];
    label = (value) => states[value];
  }
  const from = state.from, to = Math.max(state.to, from + 1);
  const x = (t) => ((t - from) / (to - from)) * 100;
  const y = (value) => 100 - ((value - low) / (high - low)) * 100;
  const path = "M" + points.map(([t, value], i) => {
    const [px, py] = [(x(t) * 10).toFixed(2), y(number(value)).toFixed(2)];
    return i && !numeric ? `H${px}V${py}` : `${i ? "L" : ""}${px} ${py}`;
  }).join("");
  const dot = (t, value, cls = "") => el("span", { class: `dot ${cls}`, style: `left:${x(t)}%;top:${y(value)}%` });
  const top = ticks[ticks.length - 1], unit = numeric && !state.field ? d.unit : null;
  const marks = el("div", { id: "marks" }), hover = el("div"), band = el("div", { class: "band", hidden: true });
  const drawBand = (mark) => {
    band.hidden = !mark;
    if (mark) band.style.cssText = `left:${Math.max(0, x(mark[0]))}%;right:${Math.max(0, 100 - x(mark[1]))}%`;
  };
  drawBand(state.mark);
  const plot = el("div", { class: "plot", role: "img", "aria-label": `Verlauf von ${d.name}` }, band,
    ticks.map((value) => el("div", { class: "tick", style: `top:${y(value)}%` }, el("span", { class: "cut" }, value === top && unit ? `${label(value)} ${unit}` : label(value)))),
    svg("svg", { viewBox: "0 0 1000 100", preserveAspectRatio: "none", "aria-hidden": "true" }, svg("path", { d: path })),
    marks, hover);
  state.drawMarks = () => marks.replaceChildren(...v.points
    .filter((p) => state.picked.has(pointKey(p)) && p.shown !== null && p.shown !== undefined)
    .map((p) => dot(nsToMs(p.time), number(p.shown))).filter((node) => !node.style.top.includes("NaN")));
  state.drawMarks();

  const timeAt = (event) => {
    const box = plot.getBoundingClientRect();
    return from + Math.min(1, Math.max(0, (event.clientX - box.left) / box.width)) * (to - from);
  };
  const nearest = (at) => points.reduce((best, p) => (Math.abs(p[0] - at) < Math.abs(best[0] - at) ? p : best));
  let start = null;
  plot.addEventListener("pointerdown", (event) => {
    if (event.button) return;
    start = { at: timeAt(event), x: event.clientX };
    if (event.pointerType === "mouse") event.preventDefault();
  });
  plot.addEventListener("pointermove", (event) => {
    if (start && (state.dragging || Math.abs(event.clientX - start.x) > 6)) {
      if (!state.dragging) plot.setPointerCapture(event.pointerId);
      state.dragging = true;
      const at = timeAt(event);
      start.end = at;
      hover.replaceChildren();
      drawBand([Math.min(start.at, at), Math.max(start.at, at)]);
      return;
    }
    const [t, value] = nearest(timeAt(event));
    const side = x(t) > 55 ? `right:${100 - x(t)}%;margin-right:10px` : `left:${x(t)}%;margin-left:10px`;
    hover.replaceChildren(el("span", { class: "cross", style: `left:${x(t)}%` }), dot(t, number(value), "at"),
      el("div", { class: "tip", style: side }, el("b", {}, numeric && !state.field ? formatValue(d, value) : shownText(d, value)), " ", el("span", { class: "mut" }, formatTime(t))));
  });
  // Marking a part: the list shows exactly its values. A click marks the nearest one.
  plot.addEventListener("pointerup", run(async (event) => {
    if (!start) return;
    const { at, end } = start;
    start = null;
    state.dragging = false;
    if (end !== undefined) state.mark = [Math.min(at, end), Math.max(at, end)];
    else {
      const [t] = nearest(timeAt(event)), some = Math.max(500, (to - from) / 500);
      state.mark = [t - some, t + some];
    }
    state.limit = 100;
    drawBand(state.mark);
    await loadValues();
  }));
  plot.addEventListener("pointercancel", () => { start = null; state.dragging = false; drawBand(state.mark); });
  plot.addEventListener("pointerleave", () => hover.replaceChildren());
  const longest = Math.max(...ticks.map((value) => textWidth(String(label(value))) + (value === top && unit ? textWidth(` ${unit}`) : 0)));
  return el("div", { class: "chart", style: `--axis:${Math.min(150, Math.max(44, 24 + longest * 0.9))}px` }, plot,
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
  const n = state.picked.size, { mark } = state, count = state.values.listed;
  const [start, end] = mark ?? [state.from, state.to];
  const what = state.field ? ` von ${state.field}` : "";
  const show = (confirm) => () => { state.confirm = confirm; refreshPicked(); };
  const remove = (body) => async () => {
    const result = await api(`entities/${encoded(state.selected)}/delete`, "POST", { ...body, field: state.field });
    toast(`${amount(result.count)}${what} gelöscht.`);
    await loadValues();
  };
  const cancel = el("button", { class: "btn", type: "button", onclick: show(null) }, "Abbrechen");
  if (state.confirm === "picked" && n) {
    const points = state.values.points.filter((p) => state.picked.has(pointKey(p))).map(({ time, tags }) => ({ time, tags }));
    return [el("span", {}, `${amount(n)}${what} aus InfluxDB löschen?`), button("Löschen", remove({ points }), "redfull"), cancel];
  }
  if (state.confirm === "range") {
    const text = `Alle ${amount(count)}${what} vom ${formatTime(start)} bis ${formatTime(end)} löschen?`;
    return [el("span", {}, text), button("Alle löschen", remove({ from: Math.floor(start), to: Math.floor(end) }), "redfull"), cancel];
  }
  if (n) return [el("button", { class: "btn red", type: "button", onclick: show("picked") }, `${amount(n)} löschen`)];
  const all = (text) => (count ? el("button", { class: "btn text", type: "button", onclick: show("range") }, text) : "");
  if (mark) {
    return [
      el("span", { class: "grow" }, `Markiert: ${amount(count)}`),
      button("Hineinzoomen", () => loadRange({ range: "custom", from: start, to: end })),
      all("Alle löschen"),
      button("Aufheben", () => loadRange(), "text"),
    ];
  }
  return [el("span", { class: "mut grow" }, "Im Graph ziehen oder klicken, um Werte zu finden."), all("Alle im Zeitraum löschen")];
}

function valueRow(d, point) {
  const key = pointKey(point), text = state.field ? attributeText(point.shown) : formatValue(d, point.value, point.state);
  const box = el("input", { type: "checkbox", checked: state.picked.has(key), "aria-label": `Wert ${text} auswählen` });
  const time = formatTime(nsToMs(point.time));
  const pick = [el("label", {}, box), el("span", { class: "time mut cut", title: time }, time)];
  let row;
  if (state.editing === key) {
    const main = point.value !== null && (point.state === null || d.kind === "number") ? german(point.value) : point.state;
    const old = Object.fromEntries([["", main], ...Object.entries(point.extra).map(([name, value]) => [name, typeof value === "number" ? german(value) : value])].filter(([, value]) => value !== null));
    const inputs = Object.entries(old).map(([name, value], i) => [name, textInput(value, "", { id: `correct-${i}`, "aria-label": name || "Neuer Wert" })]);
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
    row = el("div", { class: "value edit" }, pick,
      el("div", { class: "inputs" }, inputs.map(([name, input]) => (inputs.length > 1 ? el("label", {}, el("span", { class: "mut cut" }, name ? plainName(name, old[name]) : "Wert"), input) : input))),
      button("Speichern", save, "text main"), button("Abbrechen", () => { state.editing = null; renderDetail(); }, "text"));
    const first = (inputs.find(([name]) => name === state.field || name === `${state.field}_str`) ?? inputs[0])?.[1];
    // Only once, not at every refresh
    if (!state.focused) requestAnimationFrame(() => first?.focus({ preventScroll: true }));
    state.focused = true;
  } else {
    const extra = Object.entries(point.extra).filter(([name, value]) => plainName(name, value) !== state.field).map(([name, value]) => `${plainName(name, value)}: ${attributeText(value)}`);
    if (state.field && (point.state !== null || point.value !== null)) extra.unshift(`Wert: ${formatValue(d, point.value, point.state)}`);
    const info = [point.kind, ...extra].filter(Boolean).join(", ");
    row = el("div", { class: `value ${state.picked.has(key) ? "sel" : ""}` }, pick,
      el("b", { class: "cut", title: text }, text), el("span", { class: "kind mut cut", title: info }, info),
      button("Korrigieren", () => { state.editing = key; state.focused = false; renderDetail(); }, "text"));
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
      const what = `${amount(entry.count)} ${{ delete: "gelöscht", numbers: "mit neuer Zahl" }[entry.action] ?? "korrigiert"}`;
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
  const mode = choice([["changes", "Nur Änderungen"], ["all", "Jeder Empfang"]], defaults.mode ?? "changes");
  const store = choice(Object.entries(STORE_TEXTS.pair), defaults.store_switch ?? "auto");
  const attributes = choice([["none", "Keine"], ["all", "Alle"]], defaults.attributes === "all" ? "all" : "none");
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
  const labelResult = el("div", { class: "row", role: "status" });
  labelInput.addEventListener("change", () => {
    const name = labelInput.value.trim();
    if (!name || name === label) return labelResult.replaceChildren();
    labelResult.replaceChildren(el("span", { class: "grow" }, `Label „${label}“ in „${name}“ ändern, auch in Home Assistant?`),
      button("Ändern", async () => {
        await api("settings/label", "PUT", { label: name });
        toast("Label gespeichert.");
        await go("settings");
        await loadEntities();
      }, "main"),
      button("Abbrechen", () => { labelInput.value = label; labelResult.replaceChildren(); }));
  });

  const url = textInput(connection.url, "http://influxdb.local:8086", { ...raw, inputmode: "url" });
  const database = textInput(connection.database, "homeassistant_test", raw);
  const user = textInput(connection.username, "ohne Anmeldung", { ...raw, autocomplete: "off" });
  const password = textInput("", connection.has_password ? "gespeichert" : "", { type: "password", autocomplete: "new-password" });
  const access = () => ({ url: url.value, database: database.value, username: user.value, password: password.value });
  const result = el("div", { class: "row", role: "status" });
  // Only an access that works is stored
  const connect = async (create) => {
    result.replaceChildren("Wird geprüft.");
    try {
      const answer = await api("settings/connection/test", "POST", { ...access(), create });
      if (!answer.exists) {
        result.replaceChildren(el("span", { class: "grow" }, "Nicht gespeichert. Diese Datenbank gibt es noch nicht, oder der Benutzer hat keine Rechte darauf."), button("Datenbank anlegen", () => connect(true)));
        return;
      }
      await api("settings/connection", "PUT", access());
      password.value = "";
      password.placeholder = user.value ? "gespeichert" : "";
      result.replaceChildren(el("span", { class: "grow" }, `Gespeichert, der Zugriff funktioniert${answer.version ? ` (InfluxDB ${answer.version})` : ""}.`));
      setTimeout(loadStatus, 1500);
    } catch (error) {
      result.replaceChildren(el("span", { class: "bad grow" }, `Nicht gespeichert. ${error.message}`));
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
      el("div", { class: "row" }, button("Vorgaben speichern", saveDefaults, "main"))),
    el("div", {}, el("h2", {}, "Datenbank (InfluxDB 1.x)"),
      el("div", { class: "form" }, line("db-url", "Adresse", url), line("db-name", "Datenbank", database), line("db-user", "Benutzer", user), line("db-password", "Passwort", password)),
      el("div", { class: "row" }, button("Prüfen und speichern", () => connect(false), "main")), result),
    el("div", {}, el("h2", {}, "Label"),
      el("div", { class: "form" }, line("label-name", "Label in Home Assistant", labelInput)),
      el("p", {}, "Aufgezeichnet wird, was dieses Label trägt. Der Schalter in der App setzt und entfernt es. Ein neuer Name benennt das Label auch in Home Assistant um."),
      labelResult),
    proposalsPart(),
    el("div", {}, el("h2", {}, "Viele Entitäten auf einmal einschalten"),
      list, el("p", {}, "Liste oder YAML einfügen. Alle darin gefundenen Entitäten werden eingeschaltet."),
      el("div", { class: "row" }, button("Einschalten", enable)), listResult));
}

// Numbers that version 0.2.0 assigned without knowing the words
function proposalsPart() {
  if (!state.proposals.length) return null;
  const chosen = new Set(state.proposals.map((p) => p.id));
  const stored = el("input", { type: "checkbox", checked: true, id: "proposals-stored" });
  const show = (n) => (n === null || n === undefined ? "ohne" : german(n));
  return el("div", {}, el("h2", {}, "Zahlen zu Texten neu bestimmen"),
    el("p", { style: "margin:0 0 8px" }, "Für diese Entitäten würde die App heute andere Zahlen wählen."),
    state.proposals.map((p) => el("label", { class: "attr" },
      el("input", { type: "checkbox", checked: true, onchange: (event) => (event.target.checked ? chosen.add(p.id) : chosen.delete(p.id)) }),
      el("span", { class: "cut", title: p.id }, p.name),
      el("span", { class: "wrap" }, Object.entries(p.new).filter(([text, n]) => p.old[text] !== n).map(([text, n]) => `${text}: ${show(p.old[text])} → ${show(n)}`).join(", ")))),
    el("div", { class: "row" }, el("label", { class: "row", style: "margin:0" }, stored, "Vorhandene Werte mit anpassen")),
    el("div", { class: "row" }, button("Übernehmen", async () => {
      const result = await api("numbers", "POST", { ids: [...chosen], stored: stored.checked });
      toast(`${result.entities} Entitäten geändert, ${amount(result.count)} angepasst.`);
      await go("settings");
    }, "main")),
    el("p", {}, "Rückgängig machen geht je Entität unten im Verlauf."));
}

// --- status -----------------------------------------------------------------

const card = (title, value, text, bad) => el("div", {}, el("span", { class: "mut" }, title), el("b", { class: bad ? "bad" : "" }, value), el("span", { class: "mut wrap" }, text));

function formatSize(bytes) {
  const [size, unit] = Math.abs(bytes) >= 1e9 ? [bytes / 1e9, "GB"] : Math.abs(bytes) >= 1e6 ? [bytes / 1e6, "MB"] : [bytes / 1e3, "kB"];
  return `${new Intl.NumberFormat("de-DE", { maximumFractionDigits: size < 10 ? 1 : 0 }).format(size)} ${unit}`;
}

function databasePart() {
  const f = state.facts;
  if (!state.status.configured) return null;
  if (!f) return el("p", {}, "Daten zur Datenbank werden geladen.");
  if (f.error) return el("p", {}, `Zur Datenbank gibt es gerade keine Angaben. ${f.error}`);
  const hours = Number(/^(\d+)h/.exec(f.retention ?? "")?.[1] ?? 0);
  const growth = f.growth > 0 ? `Zuletzt etwa ${formatSize(f.growth)} am Tag, das wären ${formatSize(f.growth * 365)} im Jahr` : f.growth === null ? "Der Zuwachs ist nach einem Tag bekannt" : "Zuletzt kein Zuwachs";
  return el("div", {}, el("h2", { style: "margin-top:20px" }, `Datenbank ${f.database}`),
    el("div", { class: "stats" },
      card("Aufbewahrung", hours ? `${formatNumber(hours / 24)} Tage` : "Unbegrenzt", hours ? "Ältere Werte löscht InfluxDB von selbst!" : `Regel ${f.policy}`, hours > 0),
      f.size !== null && f.size !== undefined ? card("Größe", formatSize(f.size), growth)
        : card("Größe", "Nicht lesbar", f.size_error ? "Dem Benutzer fehlt ein Leserecht, siehe unten" : "InfluxDB zeichnet sie nicht auf"),
      card("Measurements", formatNumber(f.measurements), `${formatNumber(f.series)} Serien`),
      card("Ältester Wert", f.first ? formatTime(f.first) : "–", f.last ? `Neuester ${formatTime(f.last)}` : "")),
    f.size_error && f.username ? el("p", { class: "wrap" }, "Für die Größe auf dem Datenbankserver einmal als Admin ausführen: ", el("code", {}, `GRANT READ ON "_internal" TO "${f.username}"`)) : null);
}

function statusPage() {
  const s = state.status;
  if (!s || s.failed) return el("div", { class: "empty bad" }, s?.failed ?? "Wird geladen.");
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
      card("Zuletzt geschrieben", db.last_write ? formatAgo(db.last_write) : "noch nichts", "Auch als Sensor in Home Assistant"),
      card("Geschriebene Werte", `${formatNumber(s.written.today)} heute`, s.written.average === null ? "Der Schnitt folgt nach zwei vollen Tagen" : `${formatNumber(Math.round(s.written.average))} am Tag im Schnitt`)),
    databasePart(),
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
  if (state.tab === "status" && round % 12 === 0 && state.status.configured) await loadFacts();
  if (state.tab !== "list" || state.status.failed) return;
  try {
    if (round % 2 === 0) await loadEntities();
    if (!state.detail || typing()) return;
    await loadDetail();
    // Long ranges are more work for the database
    const pause = state.to - state.from > 2 * 86400000 ? 60000 : 9000;
    if (state.dragging) return;
    if (state.sub === "values" && !FIXED.has(state.range) && idle() && Date.now() - state.loadedAt > pause) await loadValues();
  } catch {
    // The lamp shows the problem, the next round tries again
  }
}, 5000);
