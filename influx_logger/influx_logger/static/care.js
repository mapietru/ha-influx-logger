// Care of stored values. Every job: choose, preview, one bar that says what
// will happen, undo in the log.

import { bars, chart } from "./chart.js";
import { go, renderPage } from "./app.js";
import { journalRow } from "./entity.js";
import { active, cancelButton, follow, loadJobs, openEntity, progress, queuePage, queueRow, submit, titleOf, undo, working } from "./jobs.js";
import { loadEntities } from "./list.js";
import { $, state } from "./state.js";
import { amount, amountOf, block, button, duration, encoded, german, headline, icon, iconButton, note, picker, refill, row, run, segments, textInput, toast, toggleSwitch, value } from "./ui.js";
import { api, el, formatNumber, formatTime, formatValue, nsToMs, parseNumber, toInput } from "./util.js";

const DAY = 86400000;
const isNumber = (e) => Boolean(e.unit) || (e.state !== "" && Number.isFinite(Number(e.state)));
const nameOf = (id) => state.entities.find((e) => e.id === id)?.name ?? id;
const isCopy = (id) => Boolean(state.entities.find((e) => e.id === id)?.copy);
const byMeasurement = (name) => state.measurements?.find((m) => m.name === name)?.entity ?? state.entities.find((e) => e.id === name)?.id;

export function ageText(days) {
  if (days % 365 === 0) return days === 365 ? "ab 1 Jahr" : `ab ${days / 365} Jahren`;
  return days === 1 ? "ab 1 Tag" : `ab ${days} Tagen`;
}

// What a rule for old values does
export const condenseText = (r) => `${ageText(r.days)}, ${r.method === "equal" ? `gleiche Werte nur alle ${duration(r.seconds)}` : `auf ${duration(r.seconds)}`}`;

// --- fields of the forms ------------------------------------------------------

const entityOptions = (filter = () => true) => state.entities.filter((e) => (e.on || e.copy) && filter(e)).map((e) => [e.id, e.area ? `${e.name}, ${e.area}` : e.name, e.id]);

function pickEntity(f, title, options, extra = "") {
  // An entity that is not recorded can be opened from its page as well
  const known = !f.entity || options.some(([id]) => id === f.entity) ? options : [[f.entity, nameOf(f.entity), f.entity], ...options];
  return row(title, f.entity || extra, picker(known, f.entity, (entity) => change({ entity, field: "", points: null }), { id: "job-entity" }), { label: "job-entity" });
}

function numberRow(f, key, title, sub, placeholder = "") {
  const id = `job-${key}`;
  const input = textInput(german(f[key]), placeholder, { id, inputmode: "decimal" });
  input.addEventListener("change", run(() => change({ [key]: parseNumber(input.value), points: null })));
  return row(title, sub, input, { label: id });
}

// A long list of names, a name that is not in it can be typed
function nameRow(f, key, title, sub, names, empty = "Name wählen oder tippen") {
  const id = `job-${key}`;
  const pick = (name) => change({ [key]: name, ...(key === "measurement" && { sourceField: "", fields: null }) });
  return row(title, sub, picker((names ?? []).map((name) => [name, name]), f[key] ?? "", pick, { id, free: true, cls: "long", empty: names ? empty : "wird geladen" }), { label: id, cls: "wide" });
}

const FORMULA = "neu = alt × Faktor + Offset";
const formulaRows = (f) => [numberRow(f, "factor", "Faktor", "Zum Beispiel 0,001 von Wh nach kWh"), numberRow(f, "offset", "Offset", FORMULA)];

// Only missing attributes, no values
const filling = (f) => f.mode === "fields";

const switchRow = (f, key, title, sub) => row(title, sub, toggleSwitch(Boolean(f[key]), title, () => change({ [key]: !f[key] })));

const legendChart = (p, extra = {}) => p.charts?.length && chart({
  series: p.charts.map((c) => ({ step: true, ...c })), from: p.from, to: p.to, name: "Vorschau", ...extra,
});
const checkRow = (c) => row(c.text, c.detail, icon(c.ok ? "check-circle-outline" : "alert-circle-outline"), { cls: c.ok === false ? "bad" : c.ok ? "good" : "" });
const noChart = () => el("p", { class: "none" }, "Für diese Auswahl gibt es keine Kurve.");

// --- part of the chart when condensing ------------------------------------------

const VIEWS = [[600, "10 min"], [3600, "1 h"], [21600, "6 h"], [86400, "24 h"], [604800, "7 T"]];

let lookTimer;
function look(from, to) {
  const { job } = state, p = job.preview;
  Object.assign(job, { view: { of: p.example, from: Math.round(from), to: Math.round(to) }, moving: true });
  renderPage();
  clearTimeout(lookTimer);
  const { view, body } = job;
  lookTimer = setTimeout(run(async () => {
    const found = await api("job/preview", "POST", { kind: job.kind, ...body, ...view, example: view.of });
    if (job.view !== view || job.body !== body) return;
    Object.assign(job, { moving: false, preview: { ...job.preview, ...found } });
    if (state.job === job && state.page === "care") renderPage();
  }), 200);
}

function viewer(p, extra = {}) {
  const { view, moving } = state.job;
  const [from, to] = moving ? [view.from, view.to] : [p.from, p.to];
  const span = to - from, middle = (from + to) / 2;
  const inside = (rows) => (moving ? rows.filter(([t]) => t >= from && t <= to) : rows);
  const length = VIEWS.find(([s]) => Math.abs((view?.of === p.example ? view.to - view.from : span) / 1000 / s - 1) < 0.05)?.[0];
  const start = el("input", { id: "view-from", type: "datetime-local", "aria-label": "Ausschnitt ab", value: toInput(new Date(from)) });
  start.addEventListener("change", run(() => { const time = new Date(start.value).getTime(); if (!Number.isNaN(time)) look(time, time + span); }));
  const curve = legendChart({ from, to, charts: p.charts.map((c) => ({ ...c, points: inside(c.points), ...(c.band && { band: inside(c.band) }) })) }, {
    brush: { start: () => {}, zoom: look, change: (mark) => (mark && mark[1] - mark[0] > span / 50 ? look(...mark) : renderPage()) }, ...extra,
  });
  return [
    el("div", { class: "controls view" },
      segments(VIEWS.map(([s, text]) => [String(s), text]), String(length ?? ""), (s) => look(middle - s * 500, middle + s * 500), "Länge des Ausschnitts"),
      el("div", { class: "pager" },
        iconButton("chevron-left", "Ausschnitt früher", () => look(from - span, to - span), { id: "view-back", disabled: from <= p.first }),
        start,
        iconButton("chevron-right", "Ausschnitt später", () => look(from + span, to + span), { id: "view-next", disabled: to > p.last }))),
    curve || el("p", { class: "none" }, moving ? "Wird geladen." : p.shown?.[0] ? "Texte ohne Zahl haben keine Kurve." : "In diesem Ausschnitt gibt es keine Werte."),
    el("p", { class: "hint" }, `${p.shown ? `Im Ausschnitt: aus ${formatNumber(p.shown[0])} ${p.shown[0] === 1 ? "Wert" : "Werten"} ${p.shown[1] === 1 ? "wird" : "werden"} ${formatNumber(p.shown[1])}. ` : ""}${matchMedia("(pointer: coarse)").matches ? "Zwei Finger zoomen." : "Ziehen vergrößert einen Teil, Strg und Mausrad zoomt."}`),
  ];
}

// --- the jobs -------------------------------------------------------------------

const AGES = [1, 7, 30, 90, 180, 365, 730, 1095];

export const JOBS = {
  import: {
    icon: "database-import-outline", title: "Daten übernehmen", text: "Aus einer anderen Messreihe, Datenbank, CSV-Datei oder Home Assistant", go: "Übernehmen",
    start: () => ({ entity: "", source: "own", mode: "before", factor: 1, offset: 0, database: "", measurement: "", sourceField: "", server: false, url: "", username: "", password: "" }),
    form(f) {
      const other = f.source === "db";
      const connection = () => ({ database: f.database, ...(f.server && { url: f.url, username: f.username, password: f.password }) });
      if (f.source === "own" || (other && f.database)) loadNames(f, other ? connection() : { database: state.settings.connection.database });
      const text = (key, title, extra = {}) => {
        const input = textInput(f[key], "", { id: `job-${key}`, ...extra });
        // Only read when connecting, a password stays in this page
        input.addEventListener("input", () => { f[key] = input.value; });
        return row(title, "", input, { label: `job-${key}`, cls: "wide" });
      };
      return [
        el("div", { class: "row wide" }, segments([["own", "Messreihe", "Eine andere Messreihe in dieser Datenbank, zum Beispiel nach einer Umbenennung"], ["db", "Datenbank"], ["csv", "CSV"], ["history", "HA-Verlauf", "Fehlende Attribute, etwa aus den letzten 10 Tagen"], ["statistics", "HA-Statistik"]], f.source, (source) => change({ source, database: "", measurement: "", names: null, fields: null, databases: null, mode: source === "history" ? "fields" : f.source === "history" || !["own", "db"].includes(source) && filling(f) ? "before" : f.mode }), "Quelle")),
        other ? [
          switchRow(f, "server", "Anderer Server", "Sonst der gleiche wie unter Vorgaben"),
          f.server ? [text("url", "Adresse", { placeholder: "http://192.168.1.10:8086", inputmode: "url" }), text("username", "Benutzer"), text("password", "Passwort", { type: "password", autocomplete: "new-password" })] : null,
          f.databases ? row("Datenbank", "", picker([["", "Bitte wählen"], ...f.databases.map((x) => [x, x])], f.database, (database) => change({ database, measurement: "", names: null, fields: null }), { id: "job-database" }), { label: "job-database" })
            : row("Datenbank", "", button("Datenbanken lesen", async () => {
              const { databases } = await api("explore", "POST", { connection: f.server ? { url: f.url, username: f.username, password: f.password } : {} });
              if (!databases.length) throw new Error("Der Benutzer sieht dort keine Datenbank.");
              await change({ databases });
            }, "main")),
        ] : null,
        f.source === "own" || (other && f.database) ? [
          nameRow(f, "measurement", "Quelle", "Name in InfluxDB", f.names),
          f.fields?.length > 1 && !filling(f) ? row("Feld", "Aus welchem Feld der Wert kommt", picker([["", "automatisch"], ...f.fields.map((x) => [x, x])], f.sourceField, (sourceField) => change({ sourceField }), { id: "job-field" }), { label: "job-field" }) : null,
        ] : null,
        f.source === "csv" ? csvRows(f) : null,
        f.source === "statistics" ? statisticRows(f) : null,
        pickEntity(f, "Ziel", [["", "Bitte wählen"], ...entityOptions()], "Entität, deren Verlauf ergänzt wird"),
        f.source === "history" ? null : row("Was gilt, wo beide Werte haben", "", picker([["before", "Nur die Zeit davor"], ["gaps", "Davor, danach und Lücken ab 3 h"], ["replace", "Quelle ersetzt Ziel"], ...(f.source === "own" || other ? [["fields", "Nur fehlende Attribute ergänzen"]] : [])], f.mode, (mode) => change({ mode }), { id: "job-mode" }), { label: "job-mode" }),
        filling(f) ? el("p", { class: "hint" }, `Gespeicherte Werte bekommen die Attribute, die ihnen fehlen, mit dem Stand von damals. Vorhandenes wird nie überschrieben, neue Werte kommen nicht dazu. Ergänzt wird, was auf der Seite der Entität eingeschaltet ist.${f.source === "history" ? " Werte von vor dem Einschalten holt dort „HA-Verlauf übernehmen“." : ""}`) : formulaRows(f),
        !filling(f) && (f.source === "own" || other) ? switchRow(f, "attributes", "Attribute mitnehmen", "Auch die anderen Felder der Quelle") : null,
      ];
    },
    body(f) {
      if (!f.entity) return "Bitte das Ziel wählen.";
      const base = { entity: f.entity, mode: f.mode, factor: f.factor ?? 1, offset: f.offset ?? 0 };
      if (f.source === "csv") {
        if (!f.upload) return "Bitte eine Datei wählen.";
        return { ...base, source: "csv", upload: f.upload, zone: Intl.DateTimeFormat().resolvedOptions().timeZone, time: f.time, value: f.value, only: f.only };
      }
      if (f.source === "history") return { entity: f.entity, source: "history", mode: "fields" };
      if (f.source === "statistics") return { ...base, source: "statistics", statistic: f.statistic || f.entity };
      if (f.source === "db" && !f.database) return "Bitte die Datenbank der Quelle wählen.";
      if (!f.measurement) return "Bitte die Quelle wählen.";
      return {
        ...base, source: "influx", measurement: f.measurement, field: f.sourceField, attributes: Boolean(f.attributes),
        connection: f.source === "db" ? { database: f.database, ...(f.server && { url: f.url, username: f.username, password: f.password }) } : {},
      };
    },
    preview: (f, p) => filling(f) ? [
      p.field ? el("h3", {}, p.field) : null,
      legendChart(p) || (p.count ? el("p", { class: "hint" }, "Texte haben keine Kurve.") : noChart()),
      p.fields?.map((x) => row(x.name, `zum Beispiel ${formatValue({}, typeof x.example === "number" ? x.example : null, String(x.example))}`, value(`${p.estimated ? "etwa " : ""}${amount(x.count)}`))),
    ] : [
      legendChart(p) || noChart(),
      p.checks?.map(checkRow),
      p.factor_hint ? note(p.factor_hint === 1 ? "Mit dem Faktor 1 passen beide zusammen." : `Mit dem Faktor ${german(p.factor_hint)} passen beide zusammen.`, button("Einsetzen", () => change({ factor: p.factor_hint }), "main")) : null,
    ],
    effect(f, p) {
      if (filling(f)) return p.count ? { ok: true, go: "Ergänzen", text: [el("b", {}, `${p.estimated ? "Etwa " : ""}${amount(p.count)} ${p.count === 1 ? "wird" : "werden"} ergänzt. `), "Vorhandenes bleibt, wie es ist. Eine Sicherung bleibt 30 Tage."] } : { text: "Hier fehlt nichts, was die Quelle kennt." };
      if (f.source === "csv" && p.names?.length > 1 && !f.only) return { text: "In der Datei stehen mehrere Reihen. Bitte links eine wählen." };
      if (!p.count) return { text: f.mode === "before" ? "Die Quelle hat keine Werte aus der Zeit vor dem Ziel." : "Es gibt nichts zu übernehmen." };
      return { ok: true, text: [el("b", {}, `${amount(p.count)} ${p.count === 1 ? "kommt" : "kommen"} dazu. `), p.replaced ? `${amount(p.replaced)} im Ziel werden ersetzt.` : "Vorhandene Werte bleiben, wie sie sind."] };
    },
  },
  condense: {
    icon: "arrow-collapse-vertical", title: "Alte Werte verdichten", text: "Mittelwerte bilden oder gleiche Werte entfernen", go: "Verdichten",
    start: () => ({ entity: "", days: 365, method: "mean", seconds: 300, rule: false }),
    form(f) {
      const equal = f.method === "equal";
      return [
        el("div", { class: "row wide" }, segments([["mean", "Mittelwert", "Für Messwerte und Zähler"], ["equal", "Gleiche Werte entfernen", "Für alles, auch Schalter und Texte"]], f.method, (method) => change({ method, seconds: method === "equal" ? 600 : 300, entity: method === "mean" && !entityOptions(isNumber).some(([id]) => id === f.entity) ? "" : f.entity }), "Verfahren")),
        equal ? el("p", { class: "hint" }, "Von gleichen Werten hintereinander bleiben der erste und der letzte: aus 000000111111 wird 0011. Kein Wert wird verändert.") : null,
        pickEntity(f, "Entität", [["", equal ? "Alle aufgezeichneten" : "Alle aufgezeichneten Zahlen"], ...entityOptions(equal ? undefined : isNumber)]),
        row("Werte", "Neuere bleiben unverändert", picker([...new Set([...AGES, f.days])].sort((a, b) => a - b).map((days) => [String(days), ageText(days)]), String(f.days), (days) => change({ days: Number(days) }), { id: "job-days" }), { label: "job-days" }),
        equal
          ? row("Mindestens ein Wert alle", "Damit in Grafana keine Lücken entstehen. Größere Pausen bleiben, wie sie sind.", picker([5, 10, 30, 60, 300, 600, 1800, 3600, 21600, 86400].map((n) => [String(n), duration(n)]), String(f.seconds), (seconds) => change({ seconds: Number(seconds) }), { id: "job-seconds" }), { label: "job-seconds" })
          : row("Zusammenfassen auf", "Mittelwert nach Zeit, dazu logger_min und logger_max. Zähler behalten ihren Stand.", picker([5, 10, 15, 30, 60, 300, 900, 3600].map((n) => [String(n), duration(n)]), String(f.seconds), (seconds) => change({ seconds: Number(seconds) }), { id: "job-seconds" }), { label: "job-seconds" }),
        isCopy(f.entity) ? null : switchRow(f, "rule", "Künftig automatisch", "Jede Nacht für Werte, die so alt geworden sind"),
        state.condensed.length ? [el("h3", {}, "Läuft schon automatisch"), state.condensed.map((r) => row(nameOf(r.id), condenseText(r), button("Beenden", async () => {
          await api("condense/stop", "POST", { id: r.id });
          state.condensed = await api("condense");
          renderPage();
        })))] : null,
      ];
    },
    body: (f) => ({ entity: f.entity, days: f.days, method: f.method, seconds: f.seconds, rule: f.rule && !isCopy(f.entity) }),
    preview: (f, p) => [
      p.charts.length ? [el("h3", {}, `Beispiel: ${nameOf(p.example)}`), viewer(p)] : el("p", { class: "none" }, !p.before ? "So alte Werte gibt es noch nicht." : f.method === "equal" ? "Hier gibt es keine überflüssigen gleichen Werte." : "Diese Werte sind schon so dicht oder dünner."),
      p.before ? bars([{ name: "vorher", count: p.before }, { name: p.estimated ? "danach, etwa" : "danach", count: p.after }]) : null,
      p.estimated ? el("p", { class: "hint" }, "Geschätzt aus Stichproben, bei so vielen Werten dauert das Zählen zu lange.") : null,
      p.affected.length > 1 ? [el("h3", {}, "Am meisten"), p.affected.slice(0, 8).map((x) => row(nameOf(x.id), "", value(`${formatNumber(x.before)} → ${formatNumber(x.after)}`)))] : null,
    ],
    effect(f, p) {
      const less = p.before > p.after;
      const rule = f.rule && !isCopy(f.entity);
      if (!less && !rule) return { text: "Es gibt nichts zu verdichten." };
      return { ok: true, go: less ? "Verdichten" : "Einrichten", text: [less ? el("b", {}, `Aus ${formatNumber(p.before)} Werten werden ${p.estimated ? "etwa " : ""}${formatNumber(p.after)}. `) : "Jetzt gibt es nichts zu verdichten. ", less ? "Eine Sicherung bleibt 30 Tage. " : "", rule ? "Danach läuft es nachts von selbst." : ""] };
    },
  },
  map: {
    icon: "tune", title: "Zahlen zu Texten", text: "Allen gespeicherten Texten einer Reihe eine Zahl geben", go: "Zahlen eintragen",
    start: () => ({ entity: "", numbers: {} }),
    form(f) {
      const p = state.job.preview;
      if (f.numbersOf !== f.entity) Object.assign(f, { numbersOf: f.entity, numbers: {} });
      const line = ({ text, number, count }, i) => {
        const input = textInput(german(text in f.numbers ? f.numbers[text] : number), "nur Text", { id: `job-text-${i}`, inputmode: "decimal" });
        input.addEventListener("change", run(() => change({ numbers: { ...f.numbers, [text]: parseNumber(input.value) } })));
        return row(text, amount(count), input, { label: `job-text-${i}` });
      };
      return [
        pickEntity(f, "Entität", [["", "Bitte wählen"], ...entityOptions((e) => !isNumber(e))]),
        f.entity && p?.texts?.length ? [el("h3", {}, "Texte in der Datenbank"), p.texts.map(line)] : null,
        p?.more ? el("p", { class: "hint" }, "Gezeigt sind die ersten 100 Texte.") : null,
        p?.dates ? el("p", { class: "hint" }, "Jedes Datum bekommt seine Unix-Zeit in Millisekunden, der Text bleibt.") : null,
      ];
    },
    body(f) {
      if (!f.entity) return "Bitte eine Entität wählen.";
      return { entity: f.entity, numbers: f.numbersOf === f.entity ? f.numbers : {} };
    },
    preview: (f, p) => (p.dates ? el("p", { class: "none" }, p.count ? `${amountOf(p.count)} fehlt die Unix-Zeit.` : "Alle haben schon ihre Unix-Zeit.") : [
      bars(p.texts.slice(0, 12).map((x) => ({ name: x.text, count: x.count }))),
      p.texts.filter((x) => x.wrong).map((x) => row(x.text, `bekommt die Zahl ${german(x.number)}`, value(amount(x.wrong)))),
      el("p", { class: "hint" }, "Texte ohne Zahl bleiben, wie sie sind. Die Zahlen gelten ab dann auch für neue Werte."),
    ]),
    effect: (f, p) => (p.count ? { ok: true, text: [el("b", {}, `${amount(p.count)} ${p.count === 1 ? "bekommt" : "bekommen"} eine neue Zahl. `), "Der Text bleibt, eine Sicherung bleibt 30 Tage."] } : { text: "Trage Zahlen ein. Zurzeit gibt es nichts zu ändern." }),
  },
  steps: {
    icon: "stairs", title: "Stufen ergänzen", text: "Alte Zustände ohne schräge Linien zeichnen", go: "Ergänzen",
    start: () => ({ entity: "", seconds: 0 }),
    form: (f) => [
      pickEntity(f, "Entität", [["", "Alle mit festen Zuständen"], ...entityOptions((e) => !e.unit)]),
      row("Gleichen Wert wiederholen", "Nur nötig, wenn Grafana auch bei Ruhe einen Punkt braucht", picker([[0, "nie"], ...[300, 600, 1800, 3600].map((n) => [n, `alle ${duration(n)}`])].map(([n, text]) => [String(n), text]), String(f.seconds), (seconds) => change({ seconds: Number(seconds) }), { id: "job-seconds" }), { label: "job-seconds" }),
      el("p", { class: "hint" }, "Direkt vor jeder Änderung kommt der alte Zustand noch einmal dazu, wie beim Aufzeichnen mit „Stufe statt Schräge“. Messwerte und Zähler sind ausgenommen."),
    ],
    body: (f) => ({ entity: f.entity, seconds: f.seconds }),
    preview(f, p) {
      const texts = new Map(p.texts), about = p.estimated ? "etwa " : "";
      return [
        p.charts.length ? [
          el("h3", {}, `Beispiel: ${nameOf(p.example)}`),
          viewer({ ...p, charts: p.charts.map((c) => ({ ...c, step: false })) }, texts.size ? { tip: (x) => texts.get(x) ?? formatNumber(x) } : {}),
          texts.size ? el("p", { class: "hint" }, [...texts].sort(([a], [b]) => a - b).slice(0, 12).map(([x, text]) => `${formatNumber(x)} = ${text}`).join(", ")) : null,
        ] : el("p", { class: "none" }, p.entities ? "Hier fehlt nichts." : "Keine aufgezeichnete Entität hat feste Zustände."),
        p.numberless ? note(`${amount(p.numberless)} ${p.numberless === 1 ? "hat" : "haben"} noch keine Zahl. Ohne Zahl zeichnet Grafana keine Kurve.`, button("Zahlen zu Texten", () => openJob("map", { entity: f.entity }), "main")) : null,
        row("Stufen", "Einmal der alte Zustand vor jeder Änderung", value(`${about}${formatNumber(p.steps)}`)),
        f.seconds ? row("Wiederholte Werte", "", value(`${about}${formatNumber(p.repeated)}`)) : null,
        row("Ausfälle von Home Assistant", p.outages === null ? "Nicht zu erkennen, weil keine Entität regelmäßig schreibt. Der alte Zustand gilt dann bis zur nächsten Änderung." : "Über 30 min ohne einen einzigen Wert. Dort wird nichts ergänzt.", value(p.outages === null ? "unbekannt" : formatNumber(p.outages))),
        p.affected.length > 1 ? [el("h3", {}, "Am meisten"), p.affected.slice(0, 8).map((x) => row(nameOf(x.id), "", value(formatNumber(x.count))))] : null,
      ];
    },
    effect(f, p) {
      if (!p.count) return { text: "Es gibt nichts zu ergänzen." };
      const n = p.affected.length;
      return { ok: true, text: [el("b", {}, `${p.estimated ? "Etwa " : ""}${amount(p.count)} ${p.count === 1 ? "kommt" : "kommen"}${n > 1 ? ` in ${n} Messreihen` : ""} dazu. `), "Vorhandene Werte bleiben, wie sie sind. Eine Sicherung bleibt 30 Tage."] };
    },
  },
  export: {
    icon: "chart-timeline-variant", title: "In HA-Statistik schreiben", text: "Ältere Stundenwerte für Dashboards in Home Assistant", go: "Schreiben",
    start: () => ({ entity: "", days: 0, limit: null, backup: false }),
    form(f) {
      loadStatistics(f);
      const p = state.job.preview, known = new Set(f.statistics);
      return [
        pickEntity(f, "Entität", [["", "Bitte wählen"], ...entityOptions((e) => !e.copy && known.has(e.id))], f.statistics?.length ? "Nur Zahlen mit Statistik in Home Assistant" : ""),
        row("Zeitraum", "Eine Zeile je Stunde, sie bleibt für immer in der HA-Datenbank", picker([["0", "Alles vor Home Assistant"], ["365", "Letzte 12 Monate"], ["730", "Letzte 2 Jahre"], ["1095", "Letzte 3 Jahre"], ["1825", "Letzte 5 Jahre"]], String(f.days), (days) => change({ days: Number(days) }), { id: "job-days" }), { label: "job-days" }),
        p?.counter ? numberRow(f, "limit", "Größter Zuwachs je Stunde", "Alles darüber gilt als Zählertausch und zählt nicht", "ohne Grenze") : null,
        p?.backup.fresh ? row("Backup von Home Assistant", `${formatTime(p.backup.at * 1000).slice(0, 16)}, mit Datenbank`, icon("check-circle-outline"), { cls: "good" })
          : switchRow(f, "backup", "Ich habe ein Backup von Home Assistant", p?.backup.at ? `Das letzte mit Datenbank ist vom ${formatTime(p.backup.at * 1000).slice(0, 16)}` : "Mit Datenbank. Ohne Backup geht es nicht weiter."),
        el("p", { class: "hint" }, "Gefüllt werden nur die Stunden vor der ersten Statistik von Home Assistant. Was dort schon steht, bleibt. InfluxDB ändert sich nicht."),
      ];
    },
    body: (f) => (f.entity ? { entity: f.entity, days: f.days, limit: f.limit } : "Bitte eine Entität wählen."),
    order: (f) => ({ entity: f.entity, days: f.days, limit: f.limit, backup: f.backup }),
    preview: (f, p) => [
      p.count ? [
        el("h3", {}, p.counter ? "Summe des Verbrauchs" : "Mittelwerte"),
        legendChart({ ...p, charts: p.charts.map((c) => ({ ...c, step: false })) }, { unit: p.unit }) || noChart(),
      ] : null,
      p.checks.map(checkRow),
      p.limit_hint ? note(`Ab etwa ${german(p.limit_hint)} ${p.unit ?? ""} je Stunde ist es vermutlich kein Verbrauch mehr.`, button("Als Grenze einsetzen", () => change({ limit: p.limit_hint }), "main")) : null,
      p.sums.length ? [el("h3", {}, `Zum Vergleich mit eigenen Zahlen${p.unit ? `, in ${p.unit}` : ""}`), bars(p.sums)] : null,
    ],
    effect(f, p) {
      if (!p.fits) return { text: "Die Werte passen nicht zu Home Assistant. Bitte zuerst in InfluxDB angleichen, etwa mit „Zeitraum ändern“." };
      if (!p.count) return { text: "InfluxDB hat keine Werte aus der Zeit vor der Statistik." };
      const text = [el("b", {}, `${p.estimated ? "Etwa " : ""}${formatNumber(p.count)} ${p.count === 1 ? "Stunde kommt" : "Stunden kommen"} dazu. `), "30 Tage lang rückgängig zu machen."];
      if (!p.backup.fresh && !f.backup) return { text: [...text, " Bitte links das Backup bestätigen."] };
      return { ok: true, text };
    },
  },
  outliers: {
    icon: "chart-scatter-plot", title: "Ausreißer suchen", text: "Unmögliche Werte finden und entfernen", go: "Entfernen",
    start: () => ({ entity: "", days: 30, low: null, high: null, jump: null }),
    form: (f) => [
      pickEntity(f, "Entität", [["", "Bitte wählen"], ...entityOptions(isNumber)]),
      row("Zeitraum", "", picker([["1", "Letzter Tag"], ["30", "Letzte 30 Tage"], ["365", "Letzte 12 Monate"], ["0", "Alles"]], String(f.days), (days) => change({ days: Number(days), points: null }), { id: "job-days" }), { label: "job-days" }),
      numberRow(f, "low", "Kleinster möglicher Wert", "Alles darunter ist ein Ausreißer", "ohne Grenze"),
      numberRow(f, "high", "Größter möglicher Wert", "Alles darüber ist ein Ausreißer", "ohne Grenze"),
      numberRow(f, "jump", "Größter möglicher Sprung", "Findet Spitzen, die innerhalb von 10 min zurückkommen", "nicht prüfen"),
    ],
    body: (f) => (f.entity ? { entity: f.entity, from: f.days ? Date.now() - f.days * DAY : 0, low: f.low, high: f.high, jump: f.jump } : "Bitte eine Entität wählen."),
    // What was found and not unticked
    chosen: (f, p) => p.points.filter((x) => !f.spared?.has(x.time)),
    preview(f, p) {
      const entity = state.entities.find((e) => e.id === f.entity) ?? {}, chosen = this.chosen(f, p);
      const show = (x) => (x === null ? "–" : formatValue({ unit: entity.unit, kind: "number" }, x));
      return [
        legendChart(p, { marks: chosen.slice(0, 300).map((x) => [nsToMs(x.time), x.value]), unit: entity.unit }) || noChart(),
        el("p", { class: "hint" }, `${amount(p.total)}, von ${show(p.min)} bis ${show(p.max)}.${p.more ? " Mehr als 1.000 Treffer, gezeigt sind die ersten." : ""}`),
        p.points.slice(0, 200).map((x) => el("label", { class: "row" },
          el("input", { type: "checkbox", checked: !f.spared?.has(x.time), onchange: (event) => { f.spared ??= new Set(); if (event.target.checked) f.spared.delete(x.time); else f.spared.add(x.time); renderPage(); } }),
          el("span", { class: "tx" }, el("b", {}, show(x.value)), el("span", {}, formatTime(nsToMs(x.time)))), el("span", { class: "r" }, x.before === null ? "" : `davor ${show(x.before)}`))),
      ];
    },
    effect(f, p) {
      const n = this.chosen(f, p).length;
      if (f.low === null && f.high === null && f.jump === null) return { text: "Trage mindestens eine Grenze ein." };
      return n ? { ok: true, text: [el("b", {}, `${amount(n)} ${n === 1 ? "wird" : "werden"} gelöscht. `), "Alle anderen bleiben."] } : { text: "Keine Ausreißer mit diesen Grenzen." };
    },
    order: (f, p) => ({ entity: f.entity, points: JOBS.outliers.chosen(f, p).map(({ time, tags }) => ({ time, tags })) }),
  },
  change: {
    icon: "pencil-outline", title: "Zeitraum ändern", text: "Alle Werte einer Zeit löschen, setzen oder umrechnen", go: "Ändern",
    start: () => ({ entity: "", from: Date.now() - 3600000, to: Date.now(), action: "delete", value: "", factor: 1, offset: 0, field: "" }),
    form(f) {
      if (f.entity && !f.fields) loadFields(f);
      const time = (key, title) => {
        const input = el("input", { id: `job-${key}`, type: "datetime-local", step: "1", value: toInput(new Date(f[key])) + `:${String(new Date(f[key]).getSeconds()).padStart(2, "0")}` });
        input.addEventListener("change", run(() => {
          const at = new Date(input.value).getTime();
          return Number.isNaN(at) ? null : change({ [key]: key === "to" ? at + 999 : at });
        }));
        return row(title, "", input, { label: `job-${key}` });
      };
      const text = textInput(f.value, "neuer Wert", { id: "job-value" });
      text.addEventListener("change", run(() => change({ value: text.value })));
      return [
        pickEntity({ ...f, fields: null }, "Entität", [["", "Bitte wählen"], ...entityOptions()]),
        f.fields?.length ? row("Wert oder Attribut", "", picker([["", "Wert"], ...f.fields.map((x) => [x, x])], f.field, (field) => change({ field }), { id: "job-field" }), { label: "job-field" }) : null,
        time("from", "Von"), time("to", "Bis"),
        el("div", { class: "row wide" }, segments([["delete", "Löschen"], ["set", "Setzen auf"], ["scale", "Umrechnen"]], f.action, (action) => change({ action }), "Was tun")),
        f.action === "set" ? row("Neuer Wert", "Für alle Werte dieser Zeit", text, { label: "job-value" }) : null,
        f.action === "scale" ? formulaRows(f) : null,
      ];
    },
    body(f) {
      if (!f.entity) return "Bitte eine Entität wählen.";
      if (f.from > f.to) return "„Von“ liegt nach „Bis“.";
      if (f.action === "set" && !f.value.trim()) return "Bitte den neuen Wert eingeben.";
      return { entity: f.entity, field: f.field, from: Math.floor(f.from), to: Math.floor(f.to), action: f.action, value: f.value, factor: f.factor ?? 1, offset: f.offset ?? 0 };
    },
    preview: (f, p) => legendChart(p, { brush: { mark: [f.from, f.to], start: () => {}, change: (mark) => (mark ? change({ from: Math.floor(mark[0]), to: Math.ceil(mark[1]) }) : renderPage()) } }) || noChart(),
    effect(f, p) {
      if (!p.count) return { text: "In dieser Zeit gibt es keine Werte." };
      if (f.action === "scale" && (f.factor ?? 1) === 1 && !f.offset) return { text: "Trage Faktor oder Offset ein." };
      return { ok: true, danger: f.action === "delete", go: f.action === "delete" ? "Löschen" : "Ändern", text: el("b", {}, `${amount(p.count)} ${p.count === 1 ? "wird" : "werden"} ${f.action === "delete" ? "gelöscht" : "geändert"}.`) };
    },
  },
  copy: {
    icon: "content-copy", title: "Messreihe kopieren", text: "Zum gefahrlosen Ausprobieren, das Original bleibt", go: "Kopieren",
    start: () => ({ measurement: "", name: "", days: 0 }),
    form(f) {
      const all = state.measurements, name = textInput(f.name, state.job.preview?.name ?? "Vorschlag der App", { id: "job-name" });
      name.addEventListener("change", run(() => change({ name: name.value.trim() })));
      const options = (all ?? []).map((m) => [m.name, m.entity || m.copy ? nameOf(m.entity ?? m.name) : m.name, m.name]);
      const known = !f.measurement || options.some(([key]) => key === f.measurement) ? options : [[f.measurement, f.measurement], ...options];
      return [
        row("Messreihe", "", picker(known, f.measurement, (measurement) => change({ measurement, name: "" }), { id: "job-measurement", cls: "long", empty: all ? "Bitte wählen" : "wird geladen" }), { label: "job-measurement", cls: "wide" }),
        row("Name der Kopie", "So heißt sie in InfluxDB und in der Liste", name, { label: "job-name", cls: "wide" }),
        row("Werte", "", picker([["0", "Alle"], ["7", "Letzte 7 Tage"], ["30", "Letzte 30 Tage"], ["365", "Letzte 12 Monate"]], String(f.days), (days) => change({ days: Number(days) }), { id: "job-days" }), { label: "job-days" }),
        el("p", { class: "hint" }, "In die Kopie wird nichts Neues geschrieben. Alle Aufträge gehen auch mit ihr, sie steht unter „Entitäten“ in der Gruppe „Kopien“. Nach dem Test einfach löschen."),
      ];
    },
    body: (f) => (f.measurement ? { measurement: f.measurement, name: f.name, from: f.days ? Date.now() - f.days * DAY : 0 } : "Bitte eine Messreihe wählen."),
    preview: (f, p) => [legendChart(p) || noChart(), row("Neue Messreihe", p.name, value(`${amount(p.count)}, ${p.fields === 1 ? "1 Feld" : `${p.fields} Felder`}`))],
    effect: (f, p) => ({ ok: true, text: [el("b", {}, `${amount(p.count)} ${p.count === 1 ? "wird" : "werden"} kopiert. `), "Das Original bleibt, wie es ist."] }),
    order: (f, p) => ({ measurement: f.measurement, name: p.name, from: f.days ? Date.now() - f.days * DAY : 0 }),
  },
  drop: {
    icon: "delete-outline", title: "Messreihen löschen", text: "Komplett aus der Datenbank, samt Name", go: "Löschen",
    start: () => ({ names: [], backup: true, query: "" }),
    form(f) {
      const chosen = new Set(f.names), words = f.query.toLowerCase();
      const all = state.measurements;
      const line = (m) => el("label", { class: "row" },
        el("input", { type: "checkbox", checked: chosen.has(m.name), onchange: run((event) => change({ names: event.target.checked ? [...f.names, m.name] : f.names.filter((x) => x !== m.name) })) }),
        el("span", { class: "tx" }, el("b", {}, m.name), el("span", {}, `${m.entity ? "wird aufgezeichnet, " : m.copy ? "Kopie, " : m.foreign ? "bekommt noch Werte, " : ""}letzter Wert ${formatTime(nsToMs(m.last)).slice(0, 16)}`)),
        m.entity || m.copy || chosen.has(m.name) ? null : button("Behalten", async () => {
          await api("measurements/keep", "POST", { name: m.name, on: true });
          state.measurements = await api("measurements");
          renderPage();
        }, "text", { title: "Schreibt jemand anderes, nie zum Löschen anbieten" }));
      const search = el("input", { id: "job-query", type: "search", value: f.query, placeholder: "Suchen, auch nach aufgezeichneten", "aria-label": "Messreihe suchen", oninput: (event) => { f.query = event.target.value; renderPage(); } });
      if (!all) return el("p", { class: "none" }, "Messreihen werden gelesen.");
      const found = all.filter((m) => !chosen.has(m.name) && !m.keep && m.name.toLowerCase().includes(words) && (words || !(m.entity || m.foreign)));
      const busy = words ? 0 : all.filter((m) => m.foreign && !m.keep && !chosen.has(m.name)).length;
      const kept = all.filter((m) => m.keep);
      return [
        switchRow(f, "backup", "Sicherung behalten", "30 Tage lang rückgängig zu machen. Ohne Sicherung geht es schneller und endgültig."),
        f.names.length ? [el("h3", {}, "Ausgewählt"), f.names.map((name) => line(all.find((m) => m.name === name) ?? { name, last: "0" }))] : null,
        el("h3", {}, words ? "Gefunden" : "Werden nicht mehr aufgezeichnet"),
        el("div", { class: "row wide" }, search),
        found.slice(0, 100).map(line), found.length > 100 ? el("p", { class: "hint" }, `${found.length - 100} weitere, bitte suchen.`) : null,
        found.length ? null : el("p", { class: "hint" }, words ? "Nichts gefunden." : "Alle Messreihen gehören zu aufgezeichneten Entitäten."),
        busy ? el("p", { class: "hint" }, `${busy === 1 ? "1 Messreihe zeichnet" : `${busy} Messreihen zeichnet`} die App nicht auf, ${busy === 1 ? "sie bekommt" : "sie bekommen"} aber noch Werte, etwa von Home Assistant. Sie ${busy === 1 ? "steht" : "stehen"} deshalb nur in der Suche.`) : null,
        kept.length ? [el("h3", {}, "Behalten, vor dem Löschen geschützt"), kept.map((m) => row(m.name, `letzter Wert ${formatTime(nsToMs(m.last)).slice(0, 16)}`, button("Freigeben", async () => {
          await api("measurements/keep", "POST", { name: m.name, on: false });
          state.measurements = await api("measurements");
          renderPage();
        }, "text")))] : null,
      ];
    },
    body: (f) => (f.names.length ? { names: f.names, backup: f.backup, stop: true } : "Wähle Messreihen aus, die weg können."),
    preview: (f, p) => p.names.map((x) => row(x.name, byMeasurement(x.name) && state.entities.find((e) => e.id === byMeasurement(x.name))?.on ? "Die Aufzeichnung wird dabei ausgeschaltet." : x.foreign ? "Bekommt noch Werte und entsteht sofort wieder neu, solange dort jemand schreibt." : "", value(amount(x.count)))),
    effect(f, p) {
      if (f.backup && !p.space) return { text: "Für die Sicherung ist zu wenig Platz. Ohne Sicherung ginge es." };
      const n = p.names.length;
      return { ok: true, danger: true, text: [el("b", {}, `${n === 1 ? "1 Messreihe" : `${n} Messreihen`} mit ${amountOf(p.count)} ${n === 1 ? "verschwindet" : "verschwinden"}. `), f.backup ? "Eine Sicherung bleibt 30 Tage." : "Das lässt sich nicht rückgängig machen."] };
    },
  },
};

function csvRows(f) {
  const p = state.job.preview;
  const file = el("input", { id: "job-file", type: "file", accept: ".csv,.txt,.tsv,text/*", "aria-label": "CSV-Datei", onchange: run((event) => (event.target.files[0] ? upload(f, event.target.files[0]) : null)) });
  const columns = p?.columns?.map((c, i) => [String(i), c.example ? `${c.name}, z. B. ${c.example}` : c.name]);
  return [
    row("Datei", f.fileName ?? "Trennzeichen und Datum erkennt die App", el("label", { class: "btn main file" }, f.fileName ? "Andere wählen" : "Datei wählen", file)),
    columns ? [
      row("Zeit steht in", "", picker(columns, String(f.time ?? p.time), (x) => change({ time: Number(x) }), { id: "job-time" }), { label: "job-time" }),
      row("Wert steht in", "", picker(columns, String(f.value ?? p.value), (x) => change({ value: Number(x) }), { id: "job-valuecolumn" }), { label: "job-valuecolumn" }),
    ] : null,
    p?.names?.length > 1 ? row("Reihe in der Datei", "", picker([["", "Bitte wählen"], ...p.names.map((x) => [x, x])], f.only ?? "", (only) => change({ only }), { id: "job-only" }), { label: "job-only" }) : null,
  ];
}

function loadStatistics(f) {
  if (f.statistics) return;
  f.statistics = [];
  run(async () => { f.statistics = (await api("statistics")).map((x) => x.id); renderPage(); })();
}

function statisticRows(f) {
  loadStatistics(f);
  return nameRow(f, "statistic", "Quelle", "Stundenwerte aus Home Assistant", f.statistics, "die des Ziels");
}

async function upload(f, file) {
  const id = `${Date.now()}`, part = 1500000;
  for (let at = 0; at === 0 || at < file.size; at += part) {
    const bytes = new Uint8Array(await file.slice(at, at + part).arrayBuffer());
    let text = "";
    for (let i = 0; i < bytes.length; i += 30000) text += String.fromCharCode(...bytes.subarray(i, i + 30000));
    await api("upload", "POST", { id, data: btoa(text), first: at === 0 });
    toast(`${Math.min(100, Math.round(((at + part) / Math.max(1, file.size)) * 100))} % übertragen.`);
  }
  await change({ upload: id, fileName: file.name, time: undefined, value: undefined, only: "" });
}

// Names in the source, only once for each database
function loadNames(f, connection) {
  const key = JSON.stringify(connection);
  if (f.namesOf !== key) {
    Object.assign(f, { namesOf: key, names: null, fieldsOf: "" });
    run(async () => {
      const { measurements } = await api("explore", "POST", { connection });
      if (f.namesOf !== key) return;
      f.names = measurements;
      renderPage();
    })();
  }
  if (f.measurement && f.fieldsOf !== f.measurement) {
    f.fieldsOf = f.measurement;
    run(async () => { f.fields = (await api("explore", "POST", { connection, measurement: f.measurement })).fields; renderPage(); })();
  }
}

function loadFields(f) {
  f.fields = [];
  const now = Date.now(), { entity } = f;
  run(async () => {
    const found = await api(`entities/${encoded(entity)}/values?${new URLSearchParams({ from: now - 1000, to: now, limit: 1 })}`);
    if (f.entity === entity) f.fields = found.fields;
    renderPage();
  })();
}

// --- frame ----------------------------------------------------------------------

export function openJob(kind, form = {}) {
  const old = state.job;
  if (kind === "held" || kind === "queue") state.job = { kind };
  // A job that was not started keeps its form
  else if (old?.kind === kind && !Object.keys(form).length) {
    // On a phone it was closed, so it has to open again
    old.shown = false;
    return go("care");
  }
  else state.job = { kind, form: { ...JOBS[kind].start(), ...form }, preview: null, error: "", request: 0, from: state.page === "list" ? state.selected : null };
  run(() => go("care"))();
  if (kind !== "held" && kind !== "queue") plan(0);
}

async function change(update) {
  const { job } = state;
  Object.assign(job.form, update);
  if ("entity" in update) job.form.fields = job.kind === "change" ? null : job.form.fields;
  if ("entity" in update) job.view = null;
  if (job.kind === "outliers" && "points" in update) job.form.spared = null;
  Object.assign(job, { done: null, id: null });
  document.activeElement?.blur();
  plan();
}

// The preview follows every change of the form
let timer;
function plan(delay = 250) {
  const { job } = state;
  const body = JOBS[job.kind].body(job.form);
  const request = ++job.request;
  clearTimeout(timer);
  const ready = typeof body === "object";
  Object.assign(job, { error: "", loading: ready, preview: ready || job.form.source === "csv" ? job.preview : null, hint: ready ? "" : body, body: ready ? body : null });
  renderPage();
  if (!ready) return;
  timer = setTimeout(async () => {
    let preview = null, error = "";
    try {
      preview = await api("job/preview", "POST", { kind: job.kind, ...body, ...job.view });
    } catch (problem) {
      error = problem.message;
    }
    if (request !== job.request) return;
    Object.assign(job, { moving: false, preview: preview ?? (job.form.source === "csv" && job.preview ? { ...job.preview, count: 0, checks: [], charts: [] } : null), error, loading: false });
    if (state.job === job) renderPage();
  }, delay);
}

async function start() {
  const { job } = state, spec = JOBS[job.kind];
  const body = spec.order ? spec.order(job.form, job.preview) : job.body;
  await submit({ kind: job.kind, ...body }, ({ id }) => { job.id = id; });
}

// Another job has changed the values this preview shows
export function refreshPreview() {
  const { job } = state;
  if (job?.form && !job.id && state.page === "care") plan(0);
}

export async function loadCare() {
  [state.journal, state.held, state.condensed] = await Promise.all([api("journal"), api("held"), api("condense"), loadEntities(), loadJobs()]);
  if (active().length) follow();
  if (state.page === "care") renderPage();
  try {
    state.measurements = await api("measurements");
  } catch {
    // Without database there is a message on the page of the state
  }
  if (state.page === "care") renderPage();
}

export function carePane() {
  const current = state.job?.kind;
  const groups = new Set();
  const entries = state.journal.filter((e) => !e.group || (!groups.has(e.group) && groups.add(e.group)));
  return [
    block("Aufgaben", queueRow(() => openJob("queue"), current === "queue")),
    block("Zu entscheiden", row("Zurückgehaltene Werte", state.held.length ? `${amount(state.held.length)} mit unmöglichem Sprung` : "Nichts offen", null, { icon: "alert-circle-outline", go: () => openJob("held"), cls: current === "held" ? "cur" : "" })),
    block("Aufträge", Object.entries(JOBS).map(([kind, job]) => row(job.title, job.text, null, { icon: job.icon, go: () => openJob(kind), cls: current === kind ? "cur" : "" }))),
    block("Protokoll",
      el("p", { class: "hint" }, entries.length ? "30 Tage lang rückgängig zu machen." : "Noch keine Eingriffe. Hier lassen sie sich 30 Tage lang rückgängig machen."),
      entries.slice(0, 100).map((entry) => {
        const same = entry.group ? state.journal.filter((e) => e.group === entry.group) : [entry];
        const shown = same.length > 1 ? { ...entry, count: same.reduce((sum, e) => sum + e.count, 0) } : entry;
        return journalRow(shown, { name: same.length > 1 ? `${same.length} Messreihen` : nameOf(byMeasurement(entry.measurement) ?? entry.measurement) });
      })),
  ];
}

export const closeJob = () => $("split").classList.remove("open");

export function carePage() {
  const { job } = state;
  if (!job) return [headline("Datenpflege", "Links einen Auftrag wählen. Nichts ändert sich, bevor du die Vorschau bestätigst.")];
  if (job.kind === "held") return heldPage();
  if (job.kind === "queue") return queuePage();
  const spec = JOBS[job.kind], p = job.preview;
  return [
    headline(spec.title, spec.text, { back: closeJob }),
    el("div", { class: "jobcols" },
      block("Auswahl", spec.form(job.form)),
      block("Vorschau", job.error ? note(job.error) : job.hint ? el("p", { class: "none" }, job.hint) : !p ? el("p", { class: "none" }, "Wird berechnet.") : el("div", { class: job.loading ? "stale" : "" }, spec.preview(job.form, p)))),
    el("div", { id: "jobbar", class: "jobbar", role: "status" }, bar()),
  ];
}

const again = () => { Object.assign(state.job, { done: null, id: null }); plan(0); };

function bar() {
  const { job } = state, spec = JOBS[job.kind], now = working();
  const own = job.id && !job.done ? state.jobs.find((x) => x.id === job.id) : null;
  if (own?.state === "running") return [el("span", { class: "grow" }, el("b", {}, `${own.title}: `), progress(own)), cancelButton(own), button("Weiterer Auftrag", again)];
  if (own?.state === "waiting") {
    const before = active().findIndex((x) => x.id === own.id);
    return [
      el("span", { class: "grow" }, el("b", {}, "Wartet. "), before === 1 ? `Vorher läuft noch „${titleOf(now ?? active()[0])}“.` : `${before} andere sind vorher dran.`),
      cancelButton(own), button("Weiterer Auftrag", again, "main"),
    ];
  }
  if (job.done) {
    const ok = job.done.state === "done", entry = ok && job.done.entry && state.journal.some((e) => e.id === job.done.entry) ? job.done.entry : null;
    const made = ok && job.done.made;
    return [
      el("span", { class: `grow done ${ok ? "good" : "bad"}` }, icon(ok ? "check-circle-outline" : "alert-circle-outline"), el("span", {}, el("b", {}, ok ? "Erledigt. " : "Nicht erledigt. "), job.done.text || job.done.error)),
      entry ? button("Rückgängig", async () => { await undo(entry); if (state.job === job) again(); }) : null,
      made ? button("Kopie ansehen", () => openEntity(made)) : job.from && ok ? button("Verlauf ansehen", async () => { await go("list"); }) : null,
      button("Neuer Auftrag", again, "main"),
    ];
  }
  const effect = job.preview && !job.error && !job.hint ? spec.effect(job.form, job.preview) : { text: "Nichts ändert sich, bevor du hier bestätigst." };
  return [
    el("span", { class: "grow" }, effect.text, now ? el("span", { class: "mut" }, ` Gerade läuft „${titleOf(now)}“, dieser Auftrag kommt danach.`) : null),
    button(effect.go ?? spec.go, start, effect.danger ? "danger" : "main", { id: "job-go", disabled: !effect.ok || job.loading }),
  ];
}

const REASONS = { drop: "Zähler fällt plötzlich", zero: "plötzliche 0", jump: "zu großer Sprung" };

function heldPage() {
  const decide = (ids, write) => async () => {
    const { count } = await api("held", "POST", { ids, write });
    toast(`${amount(count)} ${write ? "geschrieben" : "verworfen"}.`);
    await loadCare();
  };
  const all = state.held.map((h) => h.id);
  return [
    headline("Zurückgehaltene Werte", "Diese Werte stehen nicht in der Datenbank. Ohne Entscheidung verfallen sie nach 60 Tagen.", { back: closeJob }),
    block("", [...state.held].reverse().map((h) => {
      const unit = h.unit ? ` ${h.unit}` : "";
      const show = (x) => (x === "" || !Number.isFinite(Number(x)) ? x : formatNumber(Number(x))) + unit;
      return row(`${h.name}: ${show(h.state)}`, `${formatTime(nsToMs(h.time))}, ${REASONS[h.reason] ?? h.reason}, davor ${show(h.before)}${h.after === null ? "" : `, danach ${show(h.after)}`}`,
        [button("Doch schreiben", decide([h.id], true)), button("Verwerfen", decide([h.id], false), "main")], { cls: "wide" });
    }),
    all.length > 1 ? el("div", { class: "foot" }, button("Alle verwerfen", decide(all, false))) : null,
    all.length ? null : el("p", { class: "none" }, "Nichts zu entscheiden. Geprüft werden Zähler, und bei jeder Entität, was du unter „Prüfen“ einschaltest.")),
  ];
}
