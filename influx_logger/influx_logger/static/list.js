// The list of entities on the left

import { spark } from "./chart.js";
import { $, keepView, state } from "./state.js";
import { button, choice, encoded, icon, inOrder, run, segments, toast, toggleSwitch } from "./ui.js";
import { api, el, formatNumber, formatState } from "./util.js";
import { loadDetail, loadOffer, offerAttribute, loadRange, loadValues, idle, select } from "./entity.js";

const LIMIT = 400;
const rowCache = new Map();
const compare = new Intl.Collator("de", { numeric: true }).compare;
const last = "\uffff";
const byPlace = (a, b) => (a.level ?? 99) - (b.level ?? 99) || compare(a.floor || last, b.floor || last) || compare(a.area || last, b.area || last);
const byName = (a, b) => compare(a.name, b.name) || compare(a.device || last, b.device || last) || compare(a.id, b.id);
export const place = (e) => [e.floor, e.area, e.device].filter(Boolean).join(" · ");
export const attributeText = (value) => (value === null || value === undefined ? "–" : typeof value === "number" ? formatNumber(value) : String(value));

const saveView = (change) => { keepView(change); renderList(); };

export async function loadEntities() {
  state.entities = await api(`entities?open=${state.view.attributes ? "all" : ""}`);
  if (state.page === "list") renderList();
}

export async function loadSparks() {
  state.sparks = await api("sparks");
  if (state.page === "list") renderList();
}

export function listPane() {
  rowCache.clear();
  const search = el("input", {
    id: "search", type: "search", value: state.query, "aria-label": "Entität suchen",
    oninput: (event) => { state.query = event.target.value; renderList(); },
  });
  return [
    el("div", { class: "tools" },
      el("label", { class: "find" }, icon("magnify"), search),
      el("div", { id: "filters" }),
      el("div", { class: "line" },
        el("label", {}, "Nach", choice([["area", "Raum"], ["floor", "Etage"], ["device", "Gerät"], ["", "Name"]], state.view.group, (group) => saveView({ group }), { id: "group" })),
        el("label", { title: "Attribute unter jeder Entität zeigen" }, el("input", {
          id: "attributes", type: "checkbox", checked: state.view.attributes,
          onchange: run(async (event) => { keepView({ attributes: event.target.checked }); await loadEntities(); }),
        }), "Attribute"),
        el("span", { id: "fold" }))),
    el("div", { id: "rows" }),
  ];
}

// Copies are no entities, they have a group of their own in front
function grouped(all) {
  const copies = all.filter((e) => e.copy).sort(byName);
  return [...(copies.length ? [["Kopien", copies]] : []), ...byGroup(all.filter((e) => !e.copy))];
}

function byGroup(entities) {
  const key = state.view.group;
  if (!key) return entities.length ? [["", [...entities].sort(byName)]] : [];
  const title = {
    area: (e) => (e.area ? [e.area, e.floor].filter(Boolean).join(", ") : "Ohne Raum"),
    floor: (e) => e.floor || "Ohne Etage",
    device: (e) => (e.device ? [e.device, e.area].filter(Boolean).join(", ") : "Ohne Gerät"),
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

export function renderList() {
  const rows = $("rows");
  if (!rows) return;
  const { view } = state;
  const words = state.query.toLowerCase().split(/\s+/).filter(Boolean);
  const passes = { all: () => true, on: (e) => e.on || e.copy };
  const count = (key) => state.entities.filter(passes[key]).length;
  const found = state.entities.filter((e) => passes[state.filter](e) && words.every((w) => `${e.name} ${place(e)} ${e.id}`.toLowerCase().includes(w)));
  const groups = grouped(found);
  const titles = groups.map(([title]) => `${view.group} ${title}`);
  const closed = new Set(words.length ? [] : view.collapsed);
  const allClosed = titles.length > 0 && titles.every((title) => closed.has(title));

  $("search").placeholder = `${formatNumber(count(state.filter))} Entitäten durchsuchen`;
  $("filters").replaceChildren(segments(
    [["on", "Aufgezeichnet"], ["all", "Alle"]],
    state.filter, (key) => { state.filter = key; renderList(); }, "Umfang"));
  $("fold").replaceChildren(...(view.group ? [button(allClosed ? "Ausklappen" : "Einklappen", () => saveView({ collapsed: allClosed ? [] : titles }), "text")] : []));

  const nodes = [];
  let left = LIMIT, more = 0;
  for (const [i, [title, entities]] of groups.entries()) {
    const key = titles[i], isClosed = closed.has(key);
    if (title) {
      const on = entities.filter((e) => e.on || e.copy).length;
      nodes.push(cached(`group ${key}`, [entities.length, on, isClosed], () => el("button", {
        class: "group", type: "button", "aria-expanded": String(!isClosed),
        onclick: () => saveView({ collapsed: isClosed ? view.collapsed.filter((x) => x !== key) : [...view.collapsed, key] }),
      }, icon(isClosed ? "chevron-right" : "chevron-down"), el("span", { class: "grow cut" }, title), el("span", { class: "mut" }, on === entities.length ? on : `${on} von ${entities.length}`))));
      if (isClosed) continue;
    }
    for (const entity of entities.slice(0, Math.max(0, left))) {
      nodes.push(entityRow(entity));
      if (view.attributes) nodes.push(...entity.attributes.filter((a) => a.on || state.filter === "all").map((attribute) => attributeRow(entity, attribute)));
    }
    more += Math.max(0, entities.length - Math.max(0, left));
    left -= entities.length;
  }
  if (more) nodes.push(el("p", { class: "none" }, `${formatNumber(more)} weitere, bitte Suche eingrenzen.`));
  if (!found.length && state.entities.length) nodes.push(el("p", { class: "none" }, state.filter === "all" ? "Keine Entität gefunden." : "Nichts gefunden. Unter „Alle“ stehen auch Entitäten, die nicht aufgezeichnet werden."));
  // Rows that did not change stay in place, so nothing jumps and the focus remains
  nodes.forEach((node, i) => { if (rows.children[i] !== node) rows.insertBefore(node, rows.children[i] ?? null); });
  while (rows.children.length > nodes.length) rows.lastChild.remove();
}

export async function selectFirst() {
  const first = $("rows")?.querySelector(".ent .eb");
  if (first) await run(() => select(first.dataset.id))();
}

// The next or the one before, in the order of the list
export async function neighbour(direction) {
  const all = [...($("rows")?.querySelectorAll(".ent:not(.at) .eb") ?? [])];
  const next = all[all.findIndex((node) => node.dataset.id === state.selected) + direction];
  if (!next) return;
  next.scrollIntoView({ block: "nearest" });
  await select(next.dataset.id);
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

// Switched off here, but somebody else goes on
const writerText = { ha: "HA schreibt noch, ", other: "bekommt noch Werte, " };

function entityRow(entity) {
  const selected = entity.id === state.selected, points = entity.on ? state.sparks[entity.id] : null;
  const sub = state.view.group === "area" ? entity.id : [entity.area, entity.id].filter(Boolean).join(" · ");
  return cached(entity.id, [entity, selected, points, sub], () => el("div", { class: `ent ${selected ? "cur" : ""}` },
    entity.copy ? el("span", { class: "nosw" }, icon("content-copy")) : toggleSwitch(entity.on, `${entity.name} aufzeichnen`, () => toggle(entity)),
    el("button", { type: "button", class: "eb", "data-id": entity.id, title: [entity.name, place(entity), entity.id].filter(Boolean).join("\n"), onclick: run(() => select(entity.id)) },
      el("span", { class: "tx" }, el("b", {}, entity.name), el("span", {}, entity.renamed ? el("em", {}, "umbenannt, ") : null, entity.writer ? el("em", {}, writerText[entity.writer]) : null, sub)),
      el("span", { class: "v" }, el("span", { class: "cut" }, entity.copy ? (entity.copy.done ? "" : "unvollständig") : formatState(entity)), spark(points)))));
}

export async function setAttribute(id, name, on) {
  state.missing = null;
  await inOrder(async () => {
    await api(`entities/${encoded(id)}/attribute`, "POST", { name, on });
    if (state.selected === id) await loadDetail();
  });
  await loadEntities();
}

function attributeRow(entity, { name, value, on }) {
  const current = entity.id === state.selected && state.field === name;
  return cached(`${entity.id} ${name}`, [value, on, current], () => el("div", { class: `ent at ${current ? "cur" : ""}` },
    toggleSwitch(on, `${name} von ${entity.name} mit aufzeichnen`, async () => { await setAttribute(entity.id, name, !on); if (!on && state.selected === entity.id) offerAttribute(entity.id); }),
    el("button", {
      type: "button", class: "eb", title: `${name}, im Verlauf zeigen`,
      onclick: run(async () => {
        if (state.selected !== entity.id) await select(entity.id);
        await loadRange({ field: name });
        renderList();
      }),
    }, el("span", { class: "tx" }, el("b", {}, name)), el("span", { class: "v" }, el("span", { class: "cut" }, attributeText(value))))));
}

export async function toggle(entity) {
  const on = !entity.on;
  await api(`entities/${encoded(entity.id)}/enabled`, "POST", { on });
  toast(on ? `${entity.name} wird aufgezeichnet.` : `${entity.name} wird nicht mehr aufgezeichnet. Alle Werte bleiben.${state.status?.twin ? " Steht sie auch in der InfluxDB-Integration, schreibt Home Assistant weiter." : ""}`);
  await loadEntities();
  // The moment to choose attributes and to see what will be written
  if (on) await select(entity.id);
  if (state.selected !== entity.id) return;
  await loadDetail();
  // The first value needs a moment until it is in the database
  setTimeout(run(async () => {
    if (state.selected !== entity.id) return;
    if (idle()) await loadValues();
    if (on) await loadOffer();
  }), 2500);
}
