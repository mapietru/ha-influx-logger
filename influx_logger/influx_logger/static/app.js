// Frame of the page: areas, refresh and the way into Home Assistant

import { carePage, carePane, loadCare } from "./care.js";
import { idle, isFixed, keys, loadDetail, loadValues, renderEntity, select } from "./entity.js";
import { active, follow, loadJobs } from "./jobs.js";
import { listPane, loadEntities, loadSparks, renderList, selectFirst } from "./list.js";
import { loadSizes, loadStatusPage, settingsPage, statusPage } from "./pages.js";
import { $, keepView, state } from "./state.js";
import { closeMenu, icon, refill, run, toast } from "./ui.js";
import { api, el } from "./util.js";

const PAGES = [["list", "format-list-bulleted", "Entitäten"], ["care", "database-edit", "Datenpflege"], ["status", "pulse", "Status"], ["settings", "tune", "Vorgaben"]];

export async function loadStatus() {
  try {
    state.status = await api("status");
    // Started by another page or by rule
    if (state.status.active && !active().length) {
      await loadJobs();
      follow();
    }
  } catch (error) {
    state.status = { failed: error.message };
  }
  renderNav();
  if (state.page === "status") renderPage();
}

export function renderNav() {
  const s = state.status;
  const problem = s && (s.failed || !s.configured || s.messages.some((m) => m.problem));
  const held = s?.held ?? 0, jobs = active().length;
  $("tabs").replaceChildren(...PAGES.map(([key, name, text]) => {
    const badge = key === "status" && problem ? ["!", "Es gibt ein Problem"] : key !== "care" ? null : held ? [held, `${held} zurückgehalten`] : jobs ? [jobs, `${jobs === 1 ? "1 Auftrag läuft" : `${jobs} Aufträge laufen oder warten`}`, "busy"] : null;
    return el("button", { type: "button", "data-page": key, "aria-current": state.page === key ? "page" : null, onclick: run(() => go(key)) }, icon(name), el("span", {}, text), badge ? el("em", { title: badge[1], class: badge[2] }, badge[0]) : null);
  }));
}

export async function go(page) {
  const same = state.page === page;
  closeMenu();
  state.page = page;
  if (page === "settings") [state.settings, state.proposals] = await Promise.all([api("settings"), api("numbers")]);
  if (state.page !== page) return;
  // Phone: the list first, unless something was opened on purpose
  $("split").classList.toggle("open", !["list", "care"].includes(page) || (page === "list" ? !same && state.selected !== null && state.job?.from === state.selected : !same && state.job !== null && !state.job.seen));
  if (page === "care" && state.job) state.job.seen = true;
  if (!same) $("main").scrollTop = 0;
  renderNav();
  $("side").hidden = !["list", "care"].includes(page);
  $("divider").hidden = $("side").hidden;
  if (page === "list") {
    $("side").replaceChildren(...listPane());
    renderList();
    renderEntity();
    if (state.selected && !state.values) await loadValues();
  } else {
    renderPage();
    if (page === "care") await loadCare();
    if (page === "status") await loadStatusPage();
  }
}

// Areas without a list of entities are drawn as a whole
export function renderPage() {
  if (state.page === "care") {
    if (state.job && !$("split").classList.contains("open") && !state.job.shown) $("split").classList.add("open");
    if (state.job) state.job.shown = true;
    refill($("side"), carePane());
    refill($("main"), carePage());
  } else if (state.page === "status") refill($("main"), statusPage());
  else if (state.page === "settings") refill($("main"), settingsPage());
}

// Moves the border between list and details
function divider() {
  const node = $("divider");
  const set = (width) => {
    state.view.width = Math.min(620, Math.max(260, Math.round(width)));
    $("split").style.setProperty("--side", `${state.view.width}px`);
  };
  set(state.view.width);
  node.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    node.setPointerCapture(event.pointerId);
    const { left } = $("split").getBoundingClientRect();
    node.onpointermove = (move) => set(move.clientX - left);
    node.onpointerup = node.onpointercancel = () => { node.onpointermove = null; keepView({}); };
  });
  node.addEventListener("keydown", (event) => {
    const step = { ArrowLeft: -16, ArrowRight: 16 }[event.key];
    if (step) { set(state.view.width + step); keepView({}); }
  });
}

// --- Home Assistant frame ----------------------------------------------------

const embedded = window.parent !== window;

export function navigate(path) {
  if (embedded) window.parent.postMessage({ type: "home-assistant/navigate", path }, window.location.origin);
  else toast("Das geht nur innerhalb von Home Assistant.");
}

// The dialog of Home Assistant with all details of an entity
export function moreInfo(entityId) {
  let home = null;
  try {
    home = embedded ? window.parent.document.querySelector("home-assistant") : null;
  } catch {
    // Another origin, for example without ingress
  }
  if (home) home.dispatchEvent(new window.parent.CustomEvent("hass-more-info", { detail: { entityId }, bubbles: true, composed: true }));
  else toast("Das geht nur innerhalb von Home Assistant.");
}

document.addEventListener("keydown", (event) => {
  if (state.page === "list") keys(event);
});

// Nothing chosen yet: a wide page would be half empty
function preselect() {
  if (state.page === "list" && !state.selected && matchMedia("(min-width: 821px)").matches) selectFirst();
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
  if (/^[a-z0-9_]+\.[a-z0-9_]+$/.test(path)) run(async () => { await go("list"); await select(path); })();
  else preselect();
});
$("menu").addEventListener("click", () => window.parent.postMessage({ type: "home-assistant/toggle-menu" }, window.location.origin));

divider();
run(() => go("list"))();
await Promise.all([loadStatus(), run(loadEntities)(), run(async () => { state.settings = await api("settings"); })()]);
if (state.status?.configured === false) await run(() => go("settings"))();
else run(loadSparks)();
if (embedded) window.parent.postMessage({ type: "home-assistant/subscribe-properties" }, window.location.origin);
else preselect();

// The page keeps itself up to date, but never while something is picked or typed
const typing = () => $("main").contains(document.activeElement) && document.activeElement.matches("input:not([type=checkbox]), select, textarea");
let round = 0;
setInterval(async () => {
  if (document.hidden) return;
  round += 1;
  await loadStatus();
  if (state.status.failed) return;
  try {
    if (state.page === "status" && round % 12 === 0) await loadStatusPage();
    if (state.page === "status" && state.sizes?.running) await loadSizes();
    if (state.page === "care" && !active().length) await loadJobs();
    if (state.page !== "list") return;
    if (round % 2 === 0) await loadEntities();
    if (round % 24 === 0) await loadSparks();
    if (!state.detail || typing() || state.dragging) return;
    await loadDetail();
    // Long ranges are more work for the database
    const pause = state.to - state.from > 2 * 86400000 ? 60000 : 9000;
    if (!isFixed() && idle() && Date.now() - state.loadedAt > pause) await loadValues();
  } catch {
    // The page of the state shows the problem, the next round tries again
  }
}, 5000);
