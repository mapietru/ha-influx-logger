// The queue: what works, what waits, what is over

import { go, renderNav, renderPage } from "./app.js";
import { closeJob, JOBS, loadCare, refreshPreview } from "./care.js";
import { loadValues, select } from "./entity.js";
import { loadStatusPage } from "./pages.js";
import { $, state } from "./state.js";
import { block, button, headline, refill, row, run, toast } from "./ui.js";
import { api, el, formatNumber, formatTime } from "./util.js";

const isActive = (job) => job.state === "running" || job.state === "waiting";
export const active = () => state.jobs.filter(isActive);
export const working = () => state.jobs.find((job) => job.state === "running");
export const titleOf = (job) => [job.title, job.target].filter(Boolean).join(": ");

const lasting = (seconds) => (seconds < 120 ? `${Math.round(seconds)} s` : `${formatNumber(Math.round(seconds / 60))} min`);

function share(job) {
  const since = job.took >= 5 ? ` seit ${lasting(job.took)}` : "";
  const step = el("span", { class: "step" }, job.waits ? el("em", {}, `Wartet auf ${job.waits}, macht dann weiter`) : job.step || "\u00a0");
  if (!job.total) return [`läuft${since}`, el("progress", {}), step];
  return [`${formatNumber(Math.min(job.done, job.total))} von ${formatNumber(job.total)} ${job.unit === "Stunden" ? "Stunden" : "Werten"}${since && `,${since}`}`, el("progress", { max: 100, value: Math.min(100, Math.round((job.done / job.total) * 100)) }), step];
}
// Filled again on its own, so that buttons beside it stay in place
export const progress = (job) => el("span", { class: "progress", "data-progress": job.id }, share(job));

// Who waits for the end of a job: {id: function}
const waiting = new Map();

const picture = () => JSON.stringify([state.jobs.map((job) => [job.id, job.state]), state.background.length, state.planned]);

export async function loadJobs() {
  const before = picture(), busy = new Set(active().map((job) => job.id));
  const { jobs, background, planned } = await api("job");
  Object.assign(state, { jobs, background, planned });
  const finished = jobs.filter((job) => busy.has(job.id) && !isActive(job));
  if (before !== picture()) {
    renderNav();
    for (const job of finished) if (state.job?.id === job.id) state.job.done = job;
    if (state.page === "care") renderPage();
  } else {
    for (const job of active()) for (const node of document.querySelectorAll(`[data-progress="${job.id}"]`)) refill(node, share(job));
    state.background.forEach((text, i) => { const node = $(`background-${i}`); if (node) node.textContent = text; });
  }
  for (const job of finished) {
    if (state.job?.id !== job.id && job.state !== "cancelled") toast(`${titleOf(job)}. ${job.error || job.text}`);
    waiting.get(job.id)?.();
    waiting.delete(job.id);
  }
  if (finished.length) await run(refresh)();
}

let following = false;
export async function follow() {
  if (following) return;
  following = true;
  try {
    while (active().length) {
      await new Promise((resolve) => setTimeout(resolve, 700));
      try {
        await loadJobs();
      } catch {
        // The app is away for a moment, the page of the state shows it
      }
    }
  } finally {
    following = false;
  }
}

// Hands over a job. The answer is there at once, a short job may be over just as fast.
export async function submit(body, known = () => {}) {
  const { job } = await api("job", "POST", body);
  known(job);
  state.jobs = [...state.jobs, job];
  const done = new Promise((resolve) => { waiting.set(job.id, resolve); });
  await loadJobs();
  if (state.page === "care") renderPage();
  follow();
  return { done };
}

// Stored values have changed
async function refresh() {
  await loadCare();
  refreshPreview();
  if (state.page === "status") await loadStatusPage();
  if (state.selected && state.detail) await loadValues();
}

export async function cancel(job) {
  await api("job/cancel", "POST", { id: job.id });
  toast(job.state === "waiting" ? "Gestrichen." : "Wird abgebrochen, alles kommt zurück.");
  await loadJobs();
  if (state.page === "care") renderPage();
}

const stoppable = (job) => job.kind !== "undo";
export const cancelButton = (job) => (job.state === "waiting" ? button("Streichen", () => cancel(job)) : stoppable(job) ? button("Abbrechen", () => cancel(job)) : null);

const nightly = (planned) => {
  const at = new Date(planned.at * 1000), today = new Date().toDateString() === at.toDateString();
  return `${today ? "Heute" : "Kommende"} Nacht ab ${at.getHours()} Uhr, ${planned.count === 1 ? "1 Regel" : `${planned.count} Regeln`}`;
};

// Row on the left that leads to the list
export function queueRow(open, current) {
  const now = working(), rest = active().length - (now ? 1 : 0);
  const last = state.jobs.filter((job) => !isActive(job)).sort((a, b) => a.ended - b.ended).at(-1);
  const counts = [now ? "1 läuft" : null, rest ? `${rest} ${rest === 1 ? "wartet" : "warten"}` : null].filter(Boolean).join(", ");
  const text = now ? titleOf(now) : state.background[0] ?? (last ? `Zuletzt ${titleOf(last)}, ${formatTime(last.ended * 1000).slice(0, 16)}` : "Aufträge und ihr Ergebnis");
  return row(counts || "Nichts zu tun", text, null, { icon: "playlist-check", go: open, cls: `queue ${current ? "cur" : ""}` });
}

const STATES = { done: ["check-circle-outline", "good"], failed: ["alert-circle-outline", "bad"], cancelled: ["alert-circle-outline", ""] };

function overRow(job) {
  const [name, cls] = STATES[job.state] ?? STATES.failed;
  const took = Math.round(job.ended - job.started);
  const when = `${formatTime(job.ended * 1000).slice(0, 16)}${job.started && took > 0 ? `, ${lasting(took)}` : ""}`;
  const made = job.made && state.entities.some((e) => e.id === job.made);
  return row(titleOf(job), [job.error || job.text, el("br"), when], [
    made ? button("Ansehen", () => openEntity(job.made)) : null,
    job.entry && job.state === "done" && state.journal.some((entry) => entry.id === job.entry) ? button("Rückgängig", () => undo(job.entry)) : null,
  ], { icon: name, cls: `wide over ${cls}` });
}

export async function openEntity(id) {
  await go("list");
  await select(id);
}

export async function undo(id) {
  const { done } = await submit({ kind: "undo", id });
  await done;
}

export function queuePage() {
  const now = working(), next = state.jobs.filter((job) => job.state === "waiting");
  const done = state.jobs.filter((job) => !isActive(job)).sort((a, b) => b.ended - a.ended);
  return [
    headline("Aufgaben", "Aufträge laufen nacheinander. Jeder schaut beim Start noch einmal nach, was dann in der Datenbank steht.", { back: closeJob }),
    block("Läuft",
      now ? row(titleOf(now), progress(now), cancelButton(now), { icon: JOBS[now.kind]?.icon ?? "history", cls: "wide" }) : null,
      state.background.map((text, i) => row(el("span", { id: `background-${i}` }, text), "Im Hintergrund, ändert keine Werte", null, { icon: "history" })),
      now || state.background.length ? null : el("p", { class: "hint" }, "Gerade nichts.")),
    block("Wartet",
      next.map((job) => row(titleOf(job), "", cancelButton(job), { icon: JOBS[job.kind]?.icon ?? "history" })),
      state.planned ? row(state.planned.title, nightly(state.planned), null, { icon: "history" }) : null,
      next.length || state.planned ? null : el("p", { class: "hint" }, "Nichts. Ein neuer Auftrag stellt sich hier an, wenn schon einer läuft.")),
    block("Erledigt", done.map(overRow), done.length ? el("p", { class: "hint" }, "Gezeigt werden die letzten 30. Unter „Protokoll“ steht alles, was sich rückgängig machen lässt.") : el("p", { class: "hint" }, "Noch nichts.")),
  ];
}

