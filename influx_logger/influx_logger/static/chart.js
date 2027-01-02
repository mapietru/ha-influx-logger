// Curves and bars. All sizes are relative, so nothing is drawn again when the
// width changes.

import { el, formatNumber, formatTime, svg, timeTicks, valueTicks } from "./util.js";
import { run } from "./ui.js";

const canvas = document.createElement("canvas").getContext("2d");
function textWidth(text) {
  canvas.font = `12px ${getComputedStyle(document.body).fontFamily}`;
  return Math.ceil(canvas.measureText(text).width);
}

// Values that are written only when they change: after a long pause the old
// value was valid until the new one came, so that is a step and no slope.
function pauseOf(points) {
  if (points.length < 10) return 60000;
  const gaps = points.slice(1).map(([t], i) => t - points[i][0]).sort((a, b) => a - b);
  return Math.max(60000, 4 * gaps[gaps.length >> 1]);
}

// series: [{name, points: [[ms, number]], step, hold, band: [[ms, low, high]]}], states: texts instead of numbers.
// marks: [[ms, number]]. brush: {mark, start, change, zoom}, marking a part of the time.
export function chart({ series, from, to, states, unit, tip, marks = [], brush, name, cls = "" }) {
  const shown = series.filter((s) => s.points.length);
  if (!shown.length) return null;
  const numbers = [...shown.flatMap((s) => s.points.map((p) => p[1])), ...marks.map((p) => p[1]), ...shown.flatMap((s) => (s.band ?? []).flatMap((p) => [p[1], p[2]]))];
  let ticks, low, high, label;
  if (states) {
    ticks = states.map((_, i) => i).filter((i) => i % Math.ceil(states.length / 12) === 0);
    const room = (states.length - 1 || 1) * 0.08;
    [low, high] = [-room, states.length - 1 + room];
    label = (number) => states[number];
  } else {
    ticks = valueTicks(numbers.reduce((a, b) => Math.min(a, b)), numbers.reduce((a, b) => Math.max(a, b)));
    [low, high] = [ticks[0], ticks[ticks.length - 1]];
    label = formatNumber;
  }
  const end = Math.max(to, from + 1);
  const x = (t) => ((t - from) / (end - from)) * 100;
  const y = (number) => 100 - ((number - low) / (high - low)) * 100;
  const path = ({ points, step, hold }) => {
    const pause = hold ? pauseOf(points) : Infinity;
    return "M" + points.map(([t, number], i) => {
      const [px, py] = [(x(t) * 10).toFixed(2), y(number).toFixed(2)];
      return i && (step || states || t - points[i - 1][0] > pause) ? `H${px}V${py}` : `${i ? "L" : ""}${px} ${py}`;
    }).join("");
  };
  // Smallest and largest value of each slot, valid until the next one
  const area = (rows) => {
    const at = (t) => (x(t) * 10).toFixed(2), edge = (i) => at(rows[i + 1]?.[0] ?? end);
    const upper = rows.map(([t, , top], i) => `${i ? "L" : "M"}${at(t)} ${y(top).toFixed(2)}H${edge(i)}`);
    const lower = rows.map(([t, bottom], i) => `L${edge(i)} ${y(bottom).toFixed(2)}H${at(t)}`).reverse();
    return `${upper.join("")}${lower.join("")}Z`;
  };
  const dot = (t, number, kind = "") => el("span", { class: `dot ${kind}`, style: `left:${x(t)}%;top:${y(number)}%` });
  const top = ticks[ticks.length - 1];
  const tickText = (number) => (number === top && unit ? `${label(number)} ${unit}` : label(number));
  const picked = el("div"), hover = el("div"), band = el("div", { class: "band", hidden: true });
  const drawBand = (mark) => {
    band.hidden = !mark;
    if (mark) band.style.cssText = `left:${Math.max(0, x(mark[0]))}%;right:${Math.max(0, 100 - x(mark[1]))}%`;
  };
  drawBand(brush?.mark);
  const color = (s) => `c${series.indexOf(s) + 1}`;
  const curves = svg("svg", { viewBox: "0 0 1000 100", preserveAspectRatio: "none", "aria-hidden": "true" }, ...shown.filter((s) => s.band?.length).map((s) => svg("path", { d: area(s.band), class: `area ${color(s)}` })), ...shown.map((s) => svg("path", { d: path(s), class: color(s) })));
  const plot = el("div", { class: "plot", role: "img", "aria-label": name ?? "Verlauf" }, band,
    ticks.map((number) => el("div", { class: "tick", style: `top:${y(number)}%` }, el("span", { class: "cut" }, tickText(number)))),
    curves,
    marks.map(([t, number]) => dot(t, number, "hit")), picked, hover);

  const share = (event) => {
    const box = plot.getBoundingClientRect();
    return Math.min(1, Math.max(0, (event.clientX - box.left) / box.width));
  };
  const timeAt = (event) => from + share(event) * (end - from);
  const nearest = (points, at) => points.reduce((best, p) => (Math.abs(p[0] - at) < Math.abs(best[0] - at) ? p : best));
  const showTip = (event) => {
    const at = timeAt(event);
    const found = shown.map((s) => [s, nearest(s.points, at)]);
    const t = found.reduce((best, [, p]) => (Math.abs(p[0] - at) < Math.abs(best - at) ? p[0] : best), found[0][1][0]);
    const near = found.filter(([, p]) => Math.abs(p[0] - t) <= (end - from) / 60);
    const side = x(t) > 55 ? `right:${100 - x(t)}%;margin-right:10px` : `left:${x(t)}%;margin-left:10px`;
    hover.replaceChildren(el("span", { class: "cross", style: `left:${x(t)}%` }), ...near.map(([s, p]) => dot(p[0], p[1], color(s))),
      el("div", { class: "tip", style: side },
        near.map(([s, p]) => el("div", {}, series.length > 1 ? el("i", { class: color(s) }) : null, el("b", {}, tip ? tip(p[1]) : states ? label(p[1]) : `${formatNumber(p[1])}${unit ? ` ${unit}` : ""}`), series.length > 1 ? ` ${s.name}` : "")),
        el("span", { class: "mut" }, formatTime(t))));
  };
  let start = null, dragging = false;
  // Two fingers: the times under them stay under them
  const fingers = new Map();
  let pinch = null;
  const pinched = () => {
    const [a, b] = [...fingers.values()];
    if (Math.abs(a - b) < 0.02) return null;
    const span = (pinch[0] - pinch[1]) / (a - b);
    return [pinch[0] - a * span, pinch[0] + (1 - a) * span];
  };
  plot.addEventListener("pointermove", (event) => {
    if (pinch) {
      if (!fingers.has(event.pointerId)) return;
      fingers.set(event.pointerId, share(event));
      const next = pinched();
      if (!next || next[1] <= next[0]) return;
      pinch.next = next;
      const scale = (end - from) / (next[1] - next[0]);
      curves.style.transform = `translateX(${((from - next[0]) / (next[1] - next[0])) * 100}%) scaleX(${scale})`;
      return;
    }
    if (start && (dragging || Math.abs(event.clientX - start.x) > 6)) {
      if (!dragging) {
        plot.setPointerCapture(event.pointerId);
        brush.start();
      }
      dragging = true;
      start.end = timeAt(event);
      hover.replaceChildren();
      drawBand([Math.min(start.at, start.end), Math.max(start.at, start.end)]);
    } else showTip(event);
  });
  plot.addEventListener("pointerleave", () => hover.replaceChildren());
  if (brush) {
    plot.classList.add("brush");
    plot.addEventListener("pointerdown", (event) => {
      if (event.button) return;
      if (event.pointerType === "touch" && brush.zoom) {
        fingers.set(event.pointerId, share(event));
        if (fingers.size === 2) {
          pinch = [...fingers.values()].map((at) => from + at * (end - from));
          start = null;
          dragging = false;
          hover.replaceChildren();
          plot.classList.add("pinched");
          brush.start();
          return;
        }
      }
      start = { at: timeAt(event), x: event.clientX };
      if (event.pointerType === "mouse") event.preventDefault();
    });
    const lift = (event) => {
      fingers.delete(event.pointerId);
      if (!pinch) return false;
      const { next } = pinch;
      pinch = null;
      if (next) brush.zoom(...next);
      else brush.change(null);
      return true;
    };
    if (brush.zoom) {
      plot.addEventListener("wheel", (event) => {
        // Without the key the page scrolls as usual
        if (!event.ctrlKey && !event.metaKey) return;
        event.preventDefault();
        const at = timeAt(event), factor = Math.exp(Math.max(-60, Math.min(60, event.deltaY * (event.deltaMode ? 20 : 1))) * 0.006);
        brush.zoom(at - (at - from) * factor, at + (end - at) * factor);
      }, { passive: false });
    }
    // Marking a part: the list shows exactly its values. A click marks the nearest one.
    plot.addEventListener("pointerup", run(async (event) => {
      if (lift(event) || !start) return;
      const { at, end: last } = start;
      start = null;
      dragging = false;
      let mark;
      if (last !== undefined) mark = [Math.min(at, last), Math.max(at, last)];
      else {
        const [t] = nearest(shown[0].points, timeAt(event)), some = Math.max(500, (end - from) / 500);
        mark = [t - some, t + some];
      }
      drawBand(mark);
      await brush.change(mark);
    }));
    plot.addEventListener("pointercancel", (event) => { if (lift(event)) return; start = null; dragging = false; brush.change(null); });
  }
  const axis = Math.min(150, Math.max(40, 20 + Math.max(...ticks.map((number) => textWidth(String(tickText(number)))))));
  const node = el("div", { class: `chart ${cls}`, style: `--axis:${axis}px` }, plot,
    el("div", { class: "times" }, timeTicks(from, end).map(([t, text]) => {
      const at = x(t);
      return el("span", { style: `left:${at}%;transform:translateX(${at > 95 ? "-100%" : at < 3 ? "0" : "-50%"})` }, text);
    })),
    series.length > 1 ? el("p", { class: "legend" }, series.map((s) => el("span", {}, el("i", { class: color(s) }), s.name)), shown.filter((s) => s.band?.length).map((s) => el("span", {}, el("i", { class: `area ${color(s)}` }), "Min bis Max"))) : null);
  // Marks the values that are picked in the table
  node.pick = (points) => picked.replaceChildren(...points.filter(([, number]) => Number.isFinite(number)).map(([t, number]) => dot(t, number, "hit")));
  return node;
}

// Small curve of the last 24 hours
export function spark(points) {
  if (!points || points.length < 2) return null;
  const values = points.map((p) => p[1]);
  const low = Math.min(...values), high = Math.max(...values), end = Date.now(), from = end - 86400000;
  const d = points.map(([t, number], i) => `${i ? "L" : "M"}${(((t - from) / (end - from)) * 84).toFixed(1)} ${(15 - ((number - low) / (high - low || 1)) * 13).toFixed(1)}`).join("");
  return svg("svg", { viewBox: "0 0 84 16", class: "spark", "aria-hidden": "true" }, svg("path", { d }));
}

// Lengths next to names, items: [{name, count, go}]
export function bars(items) {
  const most = Math.max(1, ...items.map((item) => item.count));
  return el("div", { class: "bars" }, items.map(({ name, count, go }) => el(go ? "button" : "div", { class: "hb", type: go ? "button" : null, onclick: go ? run(go) : null },
    el("span", { class: "cut", title: name }, name), el("span", {}, el("i", { style: `width:${Math.max(0, (count / most) * 100)}%` })), el("b", {}, formatNumber(count)))));
}

export function hourBars(hours) {
  const most = Math.max(1, ...hours.map(([, count]) => count));
  return el("div", { class: "hours", role: "img", "aria-label": "Geschriebene Werte je Stunde" }, hours.map(([t, count], i) => {
    const hour = new Date(t).getHours(), text = `${String(hour).padStart(2, "0")}:00`;
    return el("span", { title: `ab ${text}: ${formatNumber(count)} Werte` }, el("i", { style: `height:${(count / most) * 100}%` }), hour % 6 || i > 21 ? null : el("em", {}, text));
  }));
}
