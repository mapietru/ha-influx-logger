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

export const segments = (items, current, pick, label) => el("div", { class: "seg", role: "group", "aria-label": label },
  items.map(([key, text, title]) => el("button", { type: "button", title, "aria-pressed": String(key === current), onclick: run(() => pick(key)) }, text)));

export const toggleSwitch = (on, label, change) => el("button", { class: "switch", type: "button", role: "switch", "aria-checked": String(on), "aria-label": label, onclick: run(change) }, el("span"));

export function choice(options, chosen, change, extra = {}) {
  const select = el("select", { onchange: run((event) => change(event.target.value)), ...extra }, options.map(([key, text]) => el("option", { value: key }, text)));
  select.value = chosen;
  return select;
}

export const textInput = (content, placeholder, extra = {}) => el("input", { type: "text", value: content ?? "", placeholder, autocapitalize: "off", spellcheck: "false", ...extra });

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
