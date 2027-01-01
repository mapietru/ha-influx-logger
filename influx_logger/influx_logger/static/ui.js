// Building blocks. Every page consists of blocks with rows, a chart or a job bar.

import { ICONS } from "./icons.js";
import { $ } from "./state.js";
import { el, formatNumber, svg } from "./util.js";

export const icon = (name) => svg("svg", { viewBox: "0 0 24 24", class: "ic", "aria-hidden": "true" }, svg("path", { d: ICONS[name] }));

let toastTimer;
export function toast(text) {
  $("toast").textContent = text;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("toast").textContent = ""), 6000);
}

// Runs an action of a button, blocks it meanwhile and shows errors
export function run(action) {
  return async (event) => {
    const button = event?.currentTarget;
    const blocks = button instanceof HTMLButtonElement;
    if (blocks) button.disabled = true;
    try {
      await action(event);
    } catch (error) {
      toast(error.message);
    } finally {
      if (blocks) button.disabled = false;
    }
  };
}

// Changes are saved one after the other, each on top of the one before
let saving = Promise.resolve();
export function inOrder(action) {
  const done = saving.then(action);
  saving = done.catch(() => {});
  return done;
}

export const button = (text, action, cls = "", extra = {}) => el("button", { class: `btn ${cls}`, type: "button", onclick: run(action), ...extra }, text);
export const iconButton = (name, label, action, extra = {}) => el("button", { class: "ib", type: "button", "aria-label": label, title: label, onclick: run(action), ...extra }, icon(name));

export const block = (title, ...children) => el("section", { class: "block" }, title ? el("h2", {}, title) : null, ...children);

// A line with text on the left and a value, a control or an arrow on the right
export function row(title, sub, right, { go, icon: name, cls = "", label } = {}) {
  const content = [
    name ? icon(name) : null,
    el("span", { class: "tx" }, label ? el("label", { for: label }, title) : el("b", {}, title), sub ? el("span", {}, sub) : null),
    el("span", { class: "r" }, right ?? (go ? icon("chevron-right") : null)),
  ];
  return go ? el("button", { class: `row ${cls}`, type: "button", onclick: run(go) }, content) : el("div", { class: `row ${cls}` }, content);
}

export const value = (text, cls = "") => el("span", { class: `av ${cls}` }, text);

export const segments = (items, current, pick, label) => el("div", { class: `seg ${items.length > 4 ? "many" : ""}`, role: "group", "aria-label": label },
  items.map(([key, text, title]) => el("button", { type: "button", title, "aria-pressed": String(key === current), onclick: run(() => pick(key)) }, text)));

export const toggleSwitch = (on, label, change) => el("button", { class: "switch", type: "button", role: "switch", "aria-checked": String(on), "aria-label": label, onclick: run(change) }, el("span"));

export function choice(options, chosen, change, extra = {}) {
  const select = el("select", { onchange: run((event) => change(event.target.value)), ...extra }, options.map(([key, text]) => el("option", { value: key }, text)));
  select.value = chosen;
  return select;
}

// A menu with search in the look of a select, for every choice in the jobs.
// options: [[key, text, second line]], free: a typed name counts as well.
export function picker(options, chosen, change, { id, free, label, empty = "Bitte wählen", cls = "" } = {}) {
  const text = options.find(([key]) => key === chosen)?.[1] ?? (chosen || empty);
  const node = el("button", {
    id, type: "button", class: `pick ${cls} ${chosen ? "" : "empty"}`, role: "combobox", "aria-haspopup": "listbox", "aria-expanded": "false", "aria-label": label, "data-value": chosen,
    onclick: (event) => openMenu(event.currentTarget, options, chosen, change, free),
  }, el("span", { class: "cut" }, text), icon("chevron-down"));
  // Drawn again below its open menu
  if (id && menu?.anchor.id === id) {
    menu.anchor = node;
    node.setAttribute("aria-expanded", "true");
  }
  return node;
}

let menu = null;
export function closeMenu(back = false) {
  if (!menu) return;
  const { box, anchor, outside } = menu;
  menu = null;
  box.remove();
  document.removeEventListener("pointerdown", outside, true);
  // The page may have been drawn again meanwhile
  const button = anchor.isConnected ? anchor : $(anchor.id);
  button?.setAttribute("aria-expanded", "false");
  if (back) button?.focus({ preventScroll: true });
}

const MOST_SHOWN = 200;
function openMenu(anchor, options, chosen, change, free) {
  if (menu?.anchor === anchor) return closeMenu(true);
  closeMenu();
  const search = options.length > 8 || free ? el("input", { type: "search", class: "menu-search", placeholder: free ? "Suchen oder Namen eingeben" : "Suchen", "aria-label": "Suchen", autocapitalize: "off", spellcheck: "false" }) : null;
  const list = el("div", { class: "options", role: "listbox", id: "menu-list" });
  const box = el("div", { class: "menu", tabindex: "-1" }, search, list);
  let shown = [], at = 0;
  const pick = (key) => {
    closeMenu(true);
    if (key !== chosen) run(() => change(key))();
  };
  const mark = (index) => {
    at = Math.max(0, Math.min(shown.length - 1, index));
    [...list.children].forEach((node, i) => node.classList.toggle("at", i === at));
    const node = list.children[at];
    node?.scrollIntoView({ block: "nearest" });
    (search ?? box).setAttribute("aria-activedescendant", node?.id ?? "");
  };
  const draw = () => {
    const query = search?.value.trim() ?? "", words = query.toLowerCase().split(/\s+/).filter(Boolean);
    const found = options.filter(([key, text, sub]) => words.every((word) => `${text} ${sub ?? ""} ${key}`.toLowerCase().includes(word)));
    shown = found.slice(0, MOST_SHOWN);
    if (free && query && !options.some(([key]) => key === query)) shown.push([query, `„${query}“ verwenden`]);
    list.replaceChildren(...shown.map(([key, text, sub], i) => el("button", {
      type: "button", id: `menu-${i}`, role: "option", tabindex: "-1", class: "option", "data-key": key, "aria-selected": String(key === chosen), onclick: () => pick(key),
    }, el("span", {}, text), sub ? el("span", { class: "mut" }, sub) : null)));
    if (found.length > MOST_SHOWN) list.append(el("p", { class: "hint" }, `${formatNumber(found.length - MOST_SHOWN)} weitere, bitte suchen.`));
    if (!shown.length) list.append(el("p", { class: "hint" }, options.length ? "Nichts gefunden." : "Wird geladen, oder es gibt nichts."));
    mark(words.length ? 0 : Math.max(0, shown.findIndex(([key]) => key === chosen)));
  };
  search?.addEventListener("input", draw);
  box.addEventListener("keydown", (event) => {
    event.stopPropagation();
    if (event.key === "Escape") closeMenu(true);
    else if (event.key === "Tab") closeMenu(true);
    else if (event.key === "ArrowDown") mark(at + 1);
    else if (event.key === "ArrowUp") mark(at - 1);
    else if (event.key === "Enter") { if (shown[at]) pick(shown[at][0]); } else return;
    event.preventDefault();
  });
  document.body.append(box);
  if (matchMedia("(min-width: 821px)").matches) {
    const place = anchor.getBoundingClientRect(), width = Math.max(place.width, 320), below = innerHeight - place.bottom - 8;
    box.style.width = `${width}px`;
    box.style.left = `${Math.max(8, Math.min(place.left, innerWidth - width - 8))}px`;
    if (below >= 260 || below >= place.top) Object.assign(box.style, { top: `${place.bottom + 2}px`, maxHeight: `${Math.min(420, below)}px` });
    else Object.assign(box.style, { bottom: `${innerHeight - place.top + 2}px`, maxHeight: `${Math.min(420, place.top - 8)}px` });
  }
  const outside = (event) => { if (!box.contains(event.target) && !menu?.anchor.contains(event.target)) closeMenu(); };
  document.addEventListener("pointerdown", outside, true);
  menu = { box, anchor, outside };
  anchor.setAttribute("aria-expanded", "true");
  draw();
  // On a phone the keyboard would cover the list, it opens on demand
  (search && matchMedia("(pointer: fine)").matches ? search : box).focus({ preventScroll: true });
}

export const textInput = (content, placeholder, extra = {}) => el("input", { type: "text", value: content ?? "", placeholder, autocapitalize: "off", spellcheck: "false", ...extra });

// Length of time in words
export function duration(seconds) {
  for (const [size, unit] of [[86400, "Tag"], [3600, "h"], [60, "min"]]) if (seconds % size === 0) return `${german(seconds / size)} ${unit}`;
  return `${german(seconds)} s`;
}
export const amount = (n) => (n === 1 ? "1 Wert" : `${formatNumber(n)} Werte`);
export const amountOf = (n) => (n === 1 ? "1 Wert" : `${formatNumber(n)} Werten`);
export const german = (number) => (number === undefined || number === null ? "" : String(number).replace(".", ","));
export const encoded = (id) => encodeURIComponent(id);

export const headline = (title, sub, { back, right } = {}) => el("header", { class: "eh" },
  back ? iconButton("arrow-left", "Zurück", back, { class: "ib back" }) : null,
  el("div", { class: "grow" }, el("h1", {}, title), sub ? el("p", {}, sub) : null), right);

export const note = (text, ...buttons) => el("div", { class: "note" }, el("span", { class: "grow wrap" }, text), buttons);

// New content without losing scroll position, focus and what is being typed
export function refill(box, ...children) {
  const top = box.scrollTop;
  const active = box.contains(document.activeElement) ? document.activeElement : null;
  const typed = active?.matches("input:not([type=checkbox]):not([type=file]), textarea") ? active.value : null;
  box.replaceChildren(...children.flat(Infinity).filter(Boolean));
  box.scrollTop = top;
  const again = active?.id ? $(active.id) : null;
  if (!again) return;
  if (typed !== null && again.matches("input, textarea")) again.value = typed;
  again.focus({ preventScroll: true });
}

export function formatSize(bytes) {
  const [size, unit] = Math.abs(bytes) >= 1e9 ? [bytes / 1e9, "GB"] : Math.abs(bytes) >= 1e6 ? [bytes / 1e6, "MB"] : [bytes / 1e3, "kB"];
  return `${new Intl.NumberFormat("de-DE", { maximumFractionDigits: size < 10 ? 1 : 0 }).format(size)} ${unit}`;
}
