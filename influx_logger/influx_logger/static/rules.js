// Rules: valid from now on, as a default and with an own value per entity

import { $ } from "./state.js";
import { choice, german, row, run, textInput } from "./ui.js";
import { el, parseNumber } from "./util.js";

const minutes = (n) => (n >= 1440 && n % 1440 === 0 ? (n === 1440 ? "1 Tag" : `${german(n / 1440)} Tagen`) : n >= 60 && n % 60 === 0 ? `${german(n / 60)} h` : `${german(n)} min`);
const isNumber = (d) => d.kind === "number" || (d.kind === null && Boolean(d.unit || d.state_class));
const changesOnly = (d, get) => get("mode") === "changes";

export const STORE = {
  number: { auto: "Zahl", text: "Nur Text" },
  pair: { auto: "Zahl und Text", number: "Nur Zahl (1/0)", text: "Nur Text", bool: "Boolean (true/false)" },
  text: { auto: "Text und Zahl", number: "Nur Zahl", text: "Nur Text", time: "Text und Unix-Zeit (ms)" },
};

// none: value without any setting. unit: any other number can be entered.
export const RULES = [
  { group: "Schreiben", key: "mode", name: "Wann", none: "changes", options: [["changes", "Bei Änderung"], ["all", "Jeder Empfang"]], help: "Nur wenn sich etwas ändert, oder auch gleiche Werte" },
  { group: "Schreiben", key: "repeat_min", name: "Gleichen Wert wiederholen", none: 0, options: [[0, "nie"], [1], [5], [10], [60], [360], [1440]], text: (n) => `nach ${minutes(n)}`, unit: "Minuten", help: "Damit Grafana auch bei Ruhe einen Punkt findet" },
  { group: "Schreiben", key: "min_delta", name: "Kleinste Änderung", none: 0, options: [[0, "jede"], [0.1], [0.5], [1], [5]], unit: "", when: (d, get) => (d === null || isNumber(d)) && changesOnly(d, get), help: "Kleinere Änderungen werden nicht geschrieben" },
  { group: "Schreiben", key: "block_s", name: "Höchstens ein Wert", none: 0, options: [[0, "ohne Grenze"], [5], [10], [30], [60]], text: (n) => (n >= 60 && n % 60 === 0 ? `alle ${german(n / 60)} min` : `alle ${german(n)} s`), unit: "Sekunden", help: "Bremst Entitäten, die sehr oft senden" },
  { group: "Schreiben", key: "hold_min", name: "Stufe statt Schräge", none: 10, options: [[0, "aus"], [1], [10], [60]], text: (n) => `nach ${minutes(n)}`, unit: "Minuten", when: (d) => d === null || isNumber(d), help: "Nach so langer Ruhe wird der alte Wert direkt vor der Änderung noch einmal geschrieben. Sonst zeichnet Grafana eine schräge Linie. Bei Schaltern und Texten mit Zahl immer." },
  { group: "Schreiben", key: "hold_min", name: "Stufe statt Schräge", none: 10, options: [[0, "aus"], [10, "bei jeder Änderung"]], text: () => "bei jeder Änderung", when: (d) => d !== null && !isNumber(d), help: "Der alte Wert wird direkt vor der Änderung noch einmal geschrieben. Sonst zeichnet Grafana eine schräge Linie." },
  { group: "Speichern", key: "store_switch", name: "Ein/Aus speichern als", none: "auto", options: Object.entries(STORE.pair), when: (d) => d === null, help: "Schalter, Kontakte und andere mit zwei Zuständen" },
  { group: "Speichern", key: "attributes", name: "Attribute", none: "none", options: [["none", "Keine"], ["all", "Alle"]], when: (d) => d === null, help: "Für neue Entitäten. Einzelne wählst du bei der Entität." },
  { group: "Speichern", key: "decimals", name: "Runden", options: [[0, "ganze Zahl"], [1], [2], [3]], text: (n) => `${n} Nachkommastelle${n === 1 ? "" : "n"}`, empty: "nicht runden", when: (d) => d !== null && isNumber(d), help: "Nachkommastellen in InfluxDB" },
  { group: "Prüfen", key: "check", name: "Zählersprünge zurückhalten", none: "counter", options: [["off", "aus"], ["counter", "bei Zählern"], ["on", "immer"]], when: (d) => d === null || isNumber(d), help: "Fällt ein Zähler plötzlich, wartet die App 2 Minuten. Bleibt der Wert, wird er mit seiner Zeit geschrieben, sonst zurückgehalten. Zähler sind Entitäten mit state_class total_increasing." },
  { group: "Prüfen", key: "zero", name: "Plötzliche 0 zurückhalten", none: false, options: [[false, "aus"], [true, "an"]], when: (d) => d !== null && isNumber(d), help: "Nur wo eine 0 unmöglich ist, nicht bei Leistung oder Spannung" },
  { group: "Prüfen", key: "max_jump", name: "Größter Sprung", none: 0, options: [[0, "ohne Grenze"]], text: (n) => german(n), unit: "", when: (d) => d !== null && isNumber(d), help: "Größere Sprünge werden wie Zählersprünge geprüft" },
  { group: "Prüfen", key: "min_value", name: "Kleinster gültiger Wert", options: [], text: (n) => german(n), unit: "", empty: "ohne Grenze", when: (d) => d !== null && isNumber(d), help: "Kleinere Werte werden verworfen" },
  { group: "Prüfen", key: "max_value", name: "Größter gültiger Wert", options: [], text: (n) => german(n), unit: "", empty: "ohne Grenze", when: (d) => d !== null && isNumber(d), help: "Größere Werte werden verworfen" },
  { group: "Prüfen", key: "silent_h", name: "Melden, wenn nichts kommt", none: 0, options: [[0, "aus"], [1], [6], [24], [72]], text: (n) => `nach ${german(n)} h`, unit: "Stunden", help: "Steht dann unter Status und in binary_sensor.influx_logger_problem" },
];

const textOf = (rule, value) => {
  if (value === undefined || value === null) return rule.empty;
  return rule.options.find(([v]) => v === value)?.[1] ?? (rule.text ? rule.text(value) : german(value));
};

export const effective = (rule, own, defaults) => own?.[rule.key] ?? defaults?.[rule.key] ?? rule.none;
const get = (own, defaults) => (key) => effective(RULES.find((r) => r.key === key), own, defaults);

// Rules that leave something out or change it, useless if somebody else writes the same
export const bypassed = (d) => ["min_delta", "block_s", "decimals", "min_value", "max_value", "zero", "max_jump"]
  .map((key) => RULES.find((rule) => rule.key === key))
  .filter((rule) => (!rule.when || rule.when(d, get(d.rules, d.defaults))) && ![undefined, null, rule.none].includes(effective(rule, d.rules, d.defaults)))
  .map((rule) => rule.name);

// d: the entity, null on the page of the defaults. save gets {key: value}, null removes it.
export function ruleRows(d, own, defaults, save) {
  return RULES.filter((rule) => !rule.when || rule.when(d, get(own, defaults))).map((rule) => [rule.group, ruleRow(rule, own[rule.key], d ? effective(rule, null, defaults) : undefined, d !== null, save)]);
}

function ruleRow(rule, own, inherited, hasDefault, save) {
  const id = `rule-${rule.key}`;
  const present = hasDefault ? own : own ?? rule.none;
  const options = rule.options.map(([value]) => [JSON.stringify(value), textOf(rule, value)]);
  if (hasDefault) options.unshift(["", `${textOf(rule, inherited)} (Vorgabe)`]);
  if (present !== undefined && !options.some(([key]) => key === JSON.stringify(present))) options.push([JSON.stringify(present), textOf(rule, present)]);
  if (rule.unit !== undefined) options.push(["other", "Anderer Wert …"]);
  const current = present === undefined ? "" : JSON.stringify(present);
  const select = choice(options, current, async (key) => {
    if (key !== "other") return save({ [rule.key]: key === "" ? null : JSON.parse(key) });
    const input = textInput(german(typeof present === "number" ? present : ""), rule.unit || "Zahl", { id, inputmode: "decimal", "aria-label": `${rule.name}${rule.unit ? ` in ${rule.unit}` : ""}` });
    const back = () => { if (input.isConnected) { select.value = current; input.replaceWith(select); } };
    input.addEventListener("change", run(async () => {
      const number = parseNumber(input.value);
      if (number === null) return back();
      await save({ [rule.key]: number });
    }));
    input.addEventListener("keydown", (event) => { if (event.key === "Escape") back(); });
    input.addEventListener("blur", () => setTimeout(() => { if (input.value.trim() === german(typeof present === "number" ? present : "")) back(); }, 200));
    select.replaceWith(input);
    $(id)?.focus();
  }, { id });
  return row(rule.name, rule.help, select, { cls: `rule ${hasDefault && own !== undefined ? "own" : ""}`, label: id });
}

// Rows with a small headline for each group
export function groupedRows(rows) {
  let before = "";
  return rows.flatMap(([group, node]) => {
    const head = group === before ? [] : [el("h3", {}, group)];
    before = group;
    return [...head, node];
  });
}

// The rules of an entity as a sentence
export function summary(d) {
  if (!d.on) return "Wird nicht aufgezeichnet.";
  const value = get(d.rules, d.defaults);
  const parts = [value("mode") === "all" ? "Schreibt jeden Empfang" : value("min_delta") && isNumber(d) ? `Schreibt Änderungen ab ${german(value("min_delta"))}${d.unit ? ` ${d.unit}` : ""}` : "Schreibt jede Änderung"];
  if (value("repeat_min")) parts.push(`wiederholt gleiche Werte nach ${minutes(value("repeat_min"))}`);
  if (value("block_s")) parts.push(`höchstens ${textOf(RULES.find((r) => r.key === "block_s"), value("block_s"))}`);
  if (d.counter || value("zero") || value("max_jump")) parts.push("hält unmögliche Sprünge zurück");
  return `${parts.join(", ")}.`;
}
