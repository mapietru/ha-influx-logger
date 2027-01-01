// Status and defaults

import { bars, chart, hourBars } from "./chart.js";
import { go, loadStatus, renderPage } from "./app.js";
import { openJob } from "./care.js";
import { openEntity, undo } from "./jobs.js";
import { loadEntities } from "./list.js";
import { groupedRows, ruleRows, RULES } from "./rules.js";
import { state } from "./state.js";
import { amount, block, button, formatSize, german, headline, inOrder, row, run, textInput, toast, value } from "./ui.js";
import { api, el, formatAgo, formatNumber, formatTime, nsToMs } from "./util.js";

// Where the button of a message leads
const TARGETS = {
  setup: ["Eintragen", () => go("settings")], influx: ["Zugang prüfen", () => go("settings")], label: ["Ansehen", () => go("settings")],
  held: ["Entscheiden", () => openJob("held")], interrupted: ["Rückgängig", (id) => undo(id).then(loadStatus)],
  silent: ["Öffnen", openEntity], unavailable: ["Öffnen", openEntity], refused: ["Öffnen", openEntity],
};

export async function loadSizes() {
  state.sizes = await api("sizes");
  if (state.page === "status") renderPage();
}

export async function loadStatusPage() {
  if (state.status?.configured) {
    const [activity, facts, measurements] = await Promise.allSettled([api("activity"), api("database"), api("measurements"), loadSizes()]);
    if (activity.value) state.activity = activity.value;
    state.facts = facts.value ?? { error: facts.reason.message };
    if (measurements.value) state.measurements = measurements.value;
  }
  if (state.page === "status") renderPage();
}

export function statusPage() {
  const s = state.status;
  if (!s || s.failed) return [headline(s?.failed ?? "Wird geladen", "")];
  const problems = s.messages.filter((m) => m.problem || m.kind === "setup" || m.kind === "influx");
  const waiting = s.buffer.memory + s.buffer.disk, down = s.influx.connected === false;
  const line = [
    s.influx.version ? `InfluxDB ${s.influx.version}` : null,
    s.influx.last_write ? `letzter Wert ${formatAgo(s.influx.last_write)}` : "noch nichts geschrieben",
    down ? `nächster Versuch in ${Math.max(0, Math.round(s.influx.next_try - Date.now() / 1000))} s` : null,
    waiting ? `${amount(waiting)} im Puffer${s.buffer.disk ? `, davon ${formatNumber(s.buffer.disk)} auf der Platte` : ""}` : "Puffer leer",
  ].filter(Boolean).join(", ");
  const a = state.activity;
  return [
    headline(problems.length ? problems[0].text : s.influx.connected ? "Alles wird geschrieben" : "Verbindung wird aufgebaut", line),
    el("div", { class: "statcols" },
      el("div", {},
        block("Meldungen", s.messages.length ? s.messages.map((m) => {
          const [text, act] = TARGETS[m.kind] ?? [];
          return row(m.text, m.detail, text && (m.target || !["silent", "unavailable", "refused"].includes(m.kind)) ? button(text, () => act(m.target)) : null, { icon: "alert-circle-outline", cls: m.problem ? "bad" : "" });
        }) : el("p", { class: "hint" }, "Nichts zu melden.")),
        block("Geschriebene Werte", el("p", { class: "big" }, el("b", {}, formatNumber(s.written.today)), " heute", s.written.average === null ? "" : `, im Schnitt ${formatNumber(Math.round(s.written.average))} am Tag`),
          a ? [hourBars(a.hours), el("p", { class: "hint" }, "Je Stunde, letzte 24 Stunden")] : null),
        a?.writers.length ? block("Wer am meisten schreibt", bars(a.writers.map((w) => ({ name: w.name, count: w.count, go: () => openEntity(w.id) }))), el("p", { class: "hint" }, `Werte ${a.yesterday ? "gestern" : "heute"}. Antippen führt zu den Regeln.`)) : null,
        sizesBlock()),
      el("div", {}, databaseBlock(a),
        block("App",
          row("Aufgezeichnet", "", value(`${formatNumber(s.recording)} Entitäten`)),
          row("Home Assistant", "", value(s.ha.connected ? "verbunden" : "nicht verbunden")),
          row("Für eigene Meldungen", "binary_sensor.influx_logger_problem und sensor.influx_logger_last_write", null),
          row("Influx Logger", "", value(s.version))))),
  ];
}

const MOST = 10, MORE = 200;
// What takes the most space. An estimate, InfluxDB only knows the size of everything.
function sizesBlock() {
  const s = state.sizes;
  if (!s || !state.status.configured) return null;
  const counting = s.running ? `Werte werden gezählt, ${s.done} von ${s.total} Messreihen.` : "";
  const line = (x) => {
    const act = x.keep ? null : x.entity ? button("Verdichten", () => openJob("condense", { entity: x.entity, ...(x.number ? {} : { method: "equal", seconds: 600 }) }))
      : button("Löschen", () => openJob("drop", { names: [x.name] }));
    const what = `${amount(x.points)}${x.fields > 1 ? `, ${x.fields} Felder` : ""}${x.copy ? ", Kopie" : x.keep ? ", geschützt" : x.entity ? "" : ", nicht aufgezeichnet"}`;
    const percent = `${new Intl.NumberFormat("de-DE", { maximumFractionDigits: x.share < 0.1 ? 1 : 0 }).format(x.share * 100)} %`;
    return row(x.title, [what, el("i", { class: "share", style: `width:${Math.max(1, (x.share / s.items[0].share) * 100)}%` })], [value(x.size === null ? percent : formatSize(x.size), "size"), act], { cls: "sized" });
  };
  return block("Größte Messreihen",
    (state.allSizes ? s.items.slice(0, MORE) : s.items.filter((x) => x.share >= 0.001).slice(0, MOST)).map(line),
    s.error ? el("p", { class: "hint wrap" }, `Zählen nicht möglich. ${s.error}`) : null,
    el("p", { class: "hint" }, counting || (s.items.length ? `Geschätzt aus der Zahl der Werte, InfluxDB nennt nur die Größe der ganzen Datenbank. Gezählt ${formatAgo(s.at)}.` : "Noch nicht gezählt.")),
    s.running ? null : el("div", { class: "foot" },
      s.items.length > MOST ? button(state.allSizes ? "Weniger zeigen" : `Alle ${Math.min(MORE, s.items.length)} zeigen`, () => { state.allSizes = !state.allSizes; renderPage(); }) : null,
      button("Neu zählen", async () => { state.sizes = await api("sizes", "POST"); renderPage(); })));
}

function databaseBlock(a) {
  const f = state.facts;
  if (!state.status.configured) return block("Datenbank", el("p", { class: "hint" }, "Noch nicht eingetragen."), el("div", { class: "foot" }, button("Eintragen", () => go("settings"), "main")));
  if (!f) return block("Datenbank", el("p", { class: "hint" }, "Wird gelesen."));
  if (f.error) return block("Datenbank", el("p", { class: "hint wrap" }, `Gerade keine Angaben. ${f.error}`));
  const hours = Number(/^(\d+)h/.exec(f.retention ?? "")?.[1] ?? 0);
  const sizes = (a?.sizes ?? []).map(([day, size]) => [new Date(`${day}T12:00:00`).getTime(), size / 1e6]);
  const orphans = state.measurements?.filter((m) => !m.entity && !m.keep && !m.copy) ?? [];
  const growth = a?.growth;
  return block(`Datenbank ${f.database}`,
    f.size === null || f.size === undefined ? null : el("p", { class: "big" }, el("b", {}, formatSize(f.size)), growth > 0 ? ` plus etwa ${formatSize(growth)} am Tag, ${formatSize(growth * 365)} im Jahr` : growth === null || growth === undefined ? " Der Zuwachs ist nach einem Tag bekannt" : " zuletzt ohne Zuwachs"),
    sizes.length > 2 ? chart({ series: [{ name: "Größe", points: sizes }], from: sizes[0][0], to: sizes.at(-1)[0], unit: "MB", name: "Größe der Datenbank", cls: "low" }) : null,
    row("Aufbewahrung", hours ? "Ältere Werte löscht InfluxDB von selbst!" : "", value(hours ? `${formatNumber(hours / 24)} Tage` : "unbegrenzt"), { cls: hours ? "bad" : "" }),
    row("Messreihen", "", value(`${formatNumber(f.measurements)} mit ${formatNumber(f.series)} Serien`)),
    row("Ältester Wert", "", value(f.first ? formatTime(f.first).slice(0, 16) : "–")),
    row("Neuester Wert", "", value(f.last ? formatTime(f.last) : "–")),
    orphans.length ? row(`${orphans.length === 1 ? "1 Messreihe" : `${orphans.length} Messreihen`} ohne Aufzeichnung`, `Zum Beispiel ${orphans[0].name}, zuletzt ${formatTime(nsToMs(orphans[0].last)).slice(0, 10)}`, button("Aufräumen", () => openJob("drop"))) : null);
}

// --- defaults ---------------------------------------------------------------------

export function settingsPage() {
  if (!state.settings) return [headline("Wird geladen", "")];
  const { defaults } = state.settings;
  const save = async (change) => {
    await inOrder(async () => {
      const next = { ...state.settings.defaults, ...change };
      if (change.attributes) next.attributes = change.attributes === "all" ? "all" : [];
      await api("settings/defaults", "PUT", next);
      state.settings = await api("settings");
    });
    toast("Gespeichert.");
    document.activeElement?.blur();
    renderPage();
  };
  const own = state.entities.filter((e) => e.on && e.own.length);
  const names = (keys) => keys.map((key) => (key === "store" ? "Speichern als" : RULES.find((r) => r.key === key)?.name ?? key)).join(", ");
  return [
    headline("Vorgaben", "Gelten für alle Entitäten ohne eigenen Wert."),
    el("div", { class: "statcols" },
      el("div", {},
        block("Regeln", groupedRows(ruleRows(null, { ...defaults, attributes: defaults.attributes === "all" ? "all" : "none" }, {}, save))),
        proposalsBlock(),
        own.length ? block("Eigene Werte", own.slice(0, 60).map((e) => row(e.name, names(e.own), null, { go: () => openEntity(e.id) }))) : null),
      el("div", {}, connectionBlock(), labelBlock(), listBlock())),
  ];
}

// Stays when a rule is saved meanwhile
const checked = el("div", { class: "result", role: "status" });

function connectionBlock() {
  const { connection } = state.settings;
  const url = textInput(connection.url, "http://influxdb.local:8086", { id: "db-url", inputmode: "url" });
  const database = textInput(connection.database, "homeassistant_test", { id: "db-name" });
  const user = textInput(connection.username, "ohne Anmeldung", { id: "db-user", autocomplete: "off" });
  const password = textInput("", connection.has_password ? "gespeichert" : "", { id: "db-password", type: "password", autocomplete: "new-password" });
  const access = () => ({ url: url.value, database: database.value, username: user.value, password: password.value });
  const result = checked;
  if (!result.isConnected) result.replaceChildren();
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
      state.settings = await api("settings");
      password.value = "";
      password.placeholder = user.value ? "gespeichert" : "";
      result.replaceChildren(el("span", { class: "grow" }, `Gespeichert, der Zugriff funktioniert${answer.version ? ` (InfluxDB ${answer.version})` : ""}.`));
      setTimeout(loadStatus, 1500);
    } catch (error) {
      result.replaceChildren(el("span", { class: "bad grow" }, `Nicht gespeichert. ${error.message}`));
    }
  };
  const line = (title, input) => row(title, "", input, { label: input.id, cls: "wide" });
  return block("Datenbank (InfluxDB 1.x)", line("Adresse", url), line("Datenbank", database), line("Benutzer", user), line("Passwort", password),
    el("div", { class: "foot" }, button("Prüfen und speichern", () => connect(false), "main")), result);
}

function labelBlock() {
  const { label } = state.settings;
  const input = textInput(label, "Influx", { id: "label-name" });
  const result = el("div", { class: "result", role: "status" });
  input.addEventListener("change", () => {
    const name = input.value.trim();
    if (!name || name === label) return result.replaceChildren();
    result.replaceChildren(el("span", { class: "grow" }, `Label „${label}“ in „${name}“ ändern, auch in Home Assistant?`),
      button("Ändern", async () => {
        await api("settings/label", "PUT", { label: name });
        toast("Label gespeichert.");
        await go("settings");
        await loadEntities();
      }, "main"),
      button("Abbrechen", () => { input.value = label; result.replaceChildren(); }));
  });
  return block("Label", row("Label in Home Assistant", "Aufgezeichnet wird, was dieses Label trägt. Der Schalter in der App setzt und entfernt es.", input, { label: "label-name" }), result);
}

function listBlock() {
  const list = el("textarea", { id: "enable-list", placeholder: "sensor.beispiel\nswitch.beispiel", "aria-label": "Liste der Entitäten", autocapitalize: "off", spellcheck: "false" });
  const result = el("div", { class: "result wrap", role: "status" });
  const enable = async () => {
    result.textContent = "Wird eingeschaltet.";
    try {
      const r = await api("enable-list", "POST", { text: list.value });
      result.textContent = `${r.enabled} eingeschaltet, ${r.found - r.enabled - r.unknown.length} waren es schon.${r.unknown.length ? ` In Home Assistant nicht gefunden: ${r.unknown.join(", ")}` : ""}`;
    } catch (error) {
      result.textContent = "";
      throw error;
    }
    await loadEntities();
  };
  return block("Viele Entitäten einschalten", el("p", { class: "hint" }, "Liste oder YAML einfügen. Alle darin gefundenen Entitäten werden eingeschaltet."),
    el("div", { class: "row wide" }, list), el("div", { class: "foot" }, button("Einschalten", enable)), result);
}

// Numbers that version 0.2.0 assigned without knowing the words
function proposalsBlock() {
  if (!state.proposals.length) return null;
  const chosen = new Set(state.proposals.map((p) => p.id));
  const stored = el("input", { type: "checkbox", checked: true, id: "proposals-stored" });
  const show = (n) => (n === null || n === undefined ? "ohne" : german(n));
  return block("Zahlen zu Texten neu bestimmen", el("p", { class: "hint" }, "Für diese Entitäten würde die App heute andere Zahlen wählen."),
    state.proposals.map((p) => el("label", { class: "row" },
      el("input", { type: "checkbox", checked: true, onchange: (event) => (event.target.checked ? chosen.add(p.id) : chosen.delete(p.id)) }),
      el("span", { class: "tx" }, el("b", {}, p.name), el("span", {}, Object.entries(p.new).filter(([text, n]) => p.old[text] !== n).map(([text, n]) => `${text}: ${show(p.old[text])} → ${show(n)}`).join(", "))))),
    el("label", { class: "row" }, stored, el("span", { class: "tx" }, "Vorhandene Werte mit anpassen")),
    el("div", { class: "foot" }, button("Übernehmen", async () => {
      const result = await api("numbers", "POST", { ids: [...chosen], stored: stored.checked });
      toast(`${result.entities} Entitäten geändert, ${amount(result.count)} angepasst.`);
      await go("settings");
    }, "main")));
}
