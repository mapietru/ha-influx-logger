// What the page knows. Everything else is drawn from here.

export const $ = (id) => document.getElementById(id);

export const state = {
  page: "list",
  entities: [],
  query: "",
  // "on": recorded or "all"
  filter: "on",
  view: { group: "area", attributes: false, collapsed: [], width: 336 },
  sparks: {},
  selected: null,
  detail: null,
  range: "day",
  from: 0,
  to: 0,
  // Attribute in the chart, empty for the value itself
  field: "",
  // Part of the range marked in the chart
  mark: null,
  dragging: false,
  // Earlier views of the chart, Esc goes back
  past: [],
  zoomedAt: 0,
  // Second curve: {source, other, database, measurement, result, error}
  compare: null,
  limit: 100,
  values: null,
  loadedAt: 0,
  picked: new Set(),
  editing: null,
  confirm: null,
  // Values of the HA history that can be taken over: {id, count, start}
  offer: null,
  missing: null,
  declined: new Set(),
  // Numbers for texts that are not saved yet: {text: input}
  draft: {},
  adding: {},
  // Stored values with another number than now: {id, count}
  stored: null,
  // Page of a job: {kind, form, preview, error, ...} {kind: "held"} or {kind: "queue"}
  job: null,
  // All jobs of the app, oldest first, other work in the background and the next
  // condensing by rule
  jobs: [],
  background: [],
  planned: null,
  journal: [],
  held: [],
  condensed: [],
  measurements: null,
  status: null,
  activity: null,
  facts: null,
  // Measurements by size
  sizes: null,
  allSizes: false,
  settings: null,
  proposals: [],
};

// The view belongs to the device, not to the app
try {
  const { group, attributes, collapsed, width } = JSON.parse(localStorage.getItem("influx_logger_view") ?? "{}");
  Object.assign(state.view, group !== undefined && { group }, attributes && { attributes }, collapsed && { collapsed }, width && { width });
} catch {
  // Storage can be blocked, the defaults remain
}

export function keepView(change) {
  Object.assign(state.view, change);
  try {
    localStorage.setItem("influx_logger_view", JSON.stringify(state.view));
  } catch {
    // Only valid until the page is loaded again
  }
}
