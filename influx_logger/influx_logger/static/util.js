// Small helpers without any dependency.

export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "class") node.className = value;
    else if (key === "value" || key === "checked" || key === "disabled") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

const SVG = "http://www.w3.org/2000/svg";

export function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

export async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch(`api/${path}`, {
      method,
      headers: method === "GET" ? {} : { "Content-Type": "application/json" },
      body: method === "GET" ? undefined : JSON.stringify(body ?? {}),
    });
  } catch {
    throw new Error("Die App antwortet nicht.");
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    // Ingress answers with plain text while the app starts
  }
  if (!response.ok || data === null) throw new Error(data?.error ?? `Die App antwortet nicht (HTTP ${response.status}).`);
  return data;
}

const numberFormat = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 6 });
const dateFormat = new Intl.DateTimeFormat("de-DE", {
  day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
});

export const formatNumber = (value) => numberFormat.format(value);
export const formatTime = (ms) => dateFormat.format(new Date(ms)).replace(",", "");
// Nanoseconds arrive as text because JavaScript numbers are too small
export const nsToMs = (ns) => Number(BigInt(ns) / 1000000n);

const WORDS = {
  on: "an", off: "aus", open: "offen", closed: "zu", opening: "öffnet", closing: "schließt",
  home: "zu Hause", not_home: "abwesend", locked: "verriegelt", unlocked: "entriegelt",
  unavailable: "nicht verfügbar", unknown: "unbekannt",
};
const OPENINGS = new Set(["door", "garage_door", "opening", "window"]);
const PAIRS = [["off", "on"], ["closed", "open"], ["not_home", "home"], ["unlocked", "locked"], ["below_horizon", "above_horizon"], ["false", "true"]];

// Readable text of a state, entity gives the device class
export function word(entity, state) {
  if (OPENINGS.has(entity.device_class) && (state === "on" || state === "off")) return state === "on" ? "offen" : "zu";
  return WORDS[state] ?? state;
}

// A stored value: number with unit, or the text that belongs to it
export function formatValue(entity, value, state) {
  if (state !== null && state !== undefined) return word(entity, state);
  if (typeof value !== "number") return "–";
  if (entity.kind === "pair" && (value === 0 || value === 1)) {
    const pair = PAIRS.find((p) => p.includes(String(entity.state).toLowerCase())) ?? PAIRS[0];
    return word(entity, pair[value]);
  }
  if (entity.kind === "text") {
    const text = Object.entries(entity.numbers ?? {}).find(([, n]) => n === value);
    if (text) return word(entity, text[0]);
  }
  return entity.unit ? `${formatNumber(value)} ${entity.unit}` : formatNumber(value);
}

export function formatState(entity) {
  const { state } = entity;
  const number = state === "" ? NaN : Number(state);
  return Number.isFinite(number) ? formatValue({ unit: entity.unit }, number) : word(entity, state);
}

export function formatAgo(seconds) {
  const s = Math.max(0, Math.round(Date.now() / 1000 - seconds));
  if (s < 90) return `vor ${s} s`;
  if (s < 5400) return `vor ${Math.round(s / 60)} min`;
  if (s < 129600) return `vor ${Math.round(s / 3600)} h`;
  return `vor ${Math.round(s / 86400)} Tagen`;
}

// "" means "not set", the comma is allowed
export function parseNumber(text) {
  const clean = text.trim().replace(",", ".");
  if (clean === "") return null;
  const number = Number(clean);
  if (!Number.isFinite(number)) throw new Error(`„${text}“ ist keine Zahl.`);
  return number;
}

const pad = (n) => String(n).padStart(2, "0");

export function toInput(date) {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export const RANGES = [["h1", "1 h", "Letzte Stunde"], ["h24", "24 h", "Letzte 24 Stunden"], ["day", "Heute", "Seit Mitternacht"], ["d7", "7 T", "Letzte 7 Tage"], ["d30", "30 T", "Letzte 30 Tage"], ["m12", "1 J", "Letzte 12 Monate"], ["all", "Alles", "Vom ersten bis zum letzten Wert"]];

export function range(key, now = new Date()) {
  const y = now.getFullYear(), m = now.getMonth(), d = now.getDate();
  const ago = (days) => new Date(y, m, d - days, now.getHours(), now.getMinutes(), now.getSeconds());
  const [from, to] = {
    h1: [new Date(now.getTime() - 3600000)],
    h24: [new Date(now.getTime() - 86400000)],
    day: [new Date(y, m, d)],
    yesterday: [new Date(y, m, d - 1), new Date(new Date(y, m, d).getTime() - 1)],
    d7: [ago(7)], d30: [ago(30)],
    m12: [new Date(y - 1, m, d, now.getHours(), now.getMinutes())],
  }[key];
  return [from.getTime(), (to ?? now).getTime()];
}

// The same span before or after a range. Whole days stay whole days, also when
// the clock changes.
export function shifted(from, to, direction) {
  const start = new Date(from), end = new Date(to + 1);
  const midnight = (date) => !date.getHours() && !date.getMinutes() && !date.getSeconds() && !date.getMilliseconds();
  if (midnight(start) && midnight(end)) {
    const days = Math.round((end - start) / 86400000) * direction;
    const move = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate() + days).getTime();
    return [move(start), move(end) - 1];
  }
  const span = (to - from) * direction;
  return [from + span, to + span];
}

// Round steps for the axis of values
export function valueTicks(low, high) {
  const raw = (high - low || Math.abs(high) * 0.1 || 1) / 4;
  const size = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 5, 10].map((n) => n * size).find((n) => n >= raw * 0.999);
  const from = Math.floor(low / step) * step;
  let to = Math.ceil(high / step) * step;
  if (to <= from) to = from + step;
  return Array.from({ length: Math.round((to - from) / step) + 1 }, (_, i) => Number((from + i * step).toPrecision(12)));
}

const MINUTE = 60000, HOUR = 60 * MINUTE, DAY = 24 * HOUR;

// Times of the axis in local time: [milliseconds, text]
export function timeTicks(from, to) {
  const length = to - from, ticks = [];
  const small = [1, 2, 5, 10, 30, 60, 180, 360].map((n) => n * MINUTE).find((n) => length / n <= 5);
  const date = new Date(from);
  date.setHours(0, 0, 0, 0);
  if (small) {
    for (let t = date.getTime(); t <= to; t += small) if (t >= from) ticks.push([t, `${pad(new Date(t).getHours())}:${pad(new Date(t).getMinutes())}`]);
    return ticks;
  }
  const days = [1, 2, 7, 14, 30, 61, 91, 182].find((n) => length / (n * DAY) <= 5) ?? Math.ceil(length / DAY / 5);
  const year = length > 60 * DAY;
  for (; date.getTime() <= to; date.setDate(date.getDate() + days)) {
    if (date.getTime() >= from) ticks.push([date.getTime(), `${pad(date.getDate())}.${pad(date.getMonth() + 1)}.${year ? String(date.getFullYear()).slice(2) : ""}`]);
  }
  return ticks;
}
