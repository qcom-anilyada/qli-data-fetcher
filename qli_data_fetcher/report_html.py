"""The HTML, CSS and JavaScript for the run report.

Everything lives in this module as string constants rather than as separate
asset files: the package is handed over as a folder and gets copied around, so
a missing asset would be a new way for the run to fail at the very last step.

The template is filled by single-pass token substitution (``__CSS__`` and
friends) rather than ``str.format``, because the CSS and JavaScript are full of
braces.
"""

from __future__ import annotations

import json
import re


_TOKEN_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")


def _fill(template, mapping):
    """Replace every token in one pass, so inserted text is never rescanned."""
    return _TOKEN_RE.sub(lambda match: mapping.get(match.group(0), match.group(0)), template)


def _escape(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _embed(model):
    """Serialise the model for a <script type="application/json"> block.

    No ``default=`` hook: the model is expected to be plain JSON already (see
    report._jsonable), so an exotic value becomes a test failure instead of a
    silently useless string. The three character replacements make it
    impossible for any payload in the data to close the script element.
    """
    text = json.dumps(model, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


CSS = """
:root {
  color-scheme: light dark;
  --bg: #f6f7f9; --panel: #ffffff; --ink: #1b1f24; --muted: #6a737d;
  --line: #d8dee4; --accent: #0969da; --accent-soft: #ddf4ff;
  --ok: #1a7f37; --err: #cf222e; --warn: #9a6700; --blocked: #8250df;
  --skip: #57606a; --chip: #eef1f4;
}
html[data-theme="dark"] {
  --bg: #0d1117; --panel: #161b22; --ink: #e6edf3; --muted: #8b949e;
  --line: #30363d; --accent: #4493f8; --accent-soft: #11243d;
  --ok: #3fb950; --err: #f85149; --warn: #d29922; --blocked: #a371f7;
  --skip: #8b949e; --chip: #21262d;
}
@media (prefers-color-scheme: dark) {
  html[data-theme="auto"] {
    --bg: #0d1117; --panel: #161b22; --ink: #e6edf3; --muted: #8b949e;
    --line: #30363d; --accent: #4493f8; --accent-soft: #11243d;
    --ok: #3fb950; --err: #f85149; --warn: #d29922; --blocked: #a371f7;
    --skip: #8b949e; --chip: #21262d;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font: 14px/1.5 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
code, pre, .mono { font-family: "Cascadia Mono", Consolas, "Courier New", monospace; }
header.top {
  position: sticky; top: 0; z-index: 5; background: var(--panel);
  border-bottom: 1px solid var(--line); padding: 10px 16px;
}
.titlebar { display: flex; flex-wrap: wrap; align-items: baseline; gap: 10px; }
.titlebar h1 { font-size: 16px; margin: 0; }
.titlebar .sub { color: var(--muted); font-size: 12px; }
.titlebar .spacer { flex: 1 1 auto; }
.titlebar button { font-size: 12px; }
nav.tabs { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 10px; }
nav.tabs button {
  background: transparent; border: 1px solid transparent; border-radius: 6px;
  padding: 5px 10px; color: var(--muted); cursor: pointer; font-size: 13px;
}
nav.tabs button:hover { background: var(--chip); color: var(--ink); }
nav.tabs button[aria-selected="true"] {
  background: var(--accent-soft); border-color: var(--accent); color: var(--ink); font-weight: 600;
}
main { padding: 16px; max-width: 1500px; margin: 0 auto; }
section.tab[hidden] { display: none; }
h2 { font-size: 15px; margin: 0 0 8px; }
h3 { font-size: 13px; margin: 18px 0 6px; color: var(--muted);
     text-transform: uppercase; letter-spacing: .04em; }
.card {
  background: var(--panel); border: 1px solid var(--line); border-radius: 8px;
  padding: 12px 14px; margin-bottom: 12px;
}
.grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); }
.kpi { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; }
.kpi .n { font-size: 22px; font-weight: 600; }
.kpi .k { color: var(--muted); font-size: 12px; }
.banner { border-radius: 8px; padding: 10px 12px; margin-bottom: 12px; border: 1px solid; }
.banner.ok { border-color: var(--ok); background: color-mix(in srgb, var(--ok) 10%, transparent); }
.banner.partial, .banner.interrupted { border-color: var(--warn);
  background: color-mix(in srgb, var(--warn) 12%, transparent); }
.banner.error { border-color: var(--err); background: color-mix(in srgb, var(--err) 12%, transparent); }
.banner strong { font-size: 15px; }
.note { color: var(--warn); font-size: 12px; margin: 6px 0; }
.muted { color: var(--muted); }
.pill {
  display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 11px;
  font-weight: 600; white-space: nowrap; border: 1px solid currentColor;
}
.pill.ok { color: var(--ok); }
.pill.error { color: var(--err); }
.pill.failed { color: var(--err); }
.pill.partial, .pill.partial_data { color: var(--warn); }
.pill.blocked { color: var(--blocked); }
.pill.incomplete { color: var(--warn); }
.pill.skipped_already_ingested, .pill.already_ingested, .pill.skipped,
.pill.skipped_in_progress { color: var(--skip); }
.pill.ingested { color: var(--ok); }
.pill.not-reached, .pill.not-taken { color: var(--muted); }
.pill.interrupted { color: var(--warn); }
.chips { display: inline-flex; flex-wrap: wrap; gap: 4px; }
.chip {
  background: var(--chip); border-radius: 5px; padding: 1px 6px;
  font-size: 11px; color: var(--ink); white-space: nowrap;
}
.filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
.filters input[type="text"], .filters input[type="number"], .filters select {
  background: var(--panel); color: var(--ink); border: 1px solid var(--line);
  border-radius: 6px; padding: 5px 8px; font-size: 13px;
}
.filters label { font-size: 12px; color: var(--muted); display: inline-flex; gap: 4px; align-items: center; }
button.act {
  background: var(--panel); color: var(--ink); border: 1px solid var(--line);
  border-radius: 6px; padding: 5px 9px; font-size: 12px; cursor: pointer;
}
button.act:hover { border-color: var(--accent); }

/* progress strip */
.strip { display: flex; flex-wrap: wrap; gap: 6px; }
.strip .s {
  border: 1px solid var(--line); border-left: 4px solid var(--muted);
  border-radius: 6px; padding: 6px 9px; background: var(--panel); min-width: 150px;
}
.strip .s.ok { border-left-color: var(--ok); }
.strip .s.error { border-left-color: var(--err); }
.strip .s.partial { border-left-color: var(--warn); }
.strip .s.blocked { border-left-color: var(--blocked); }
.strip .s.incomplete { border-left-color: var(--warn); }
.strip .s.skipped_already_ingested { border-left-color: var(--skip); }
.strip .s.not-reached { border-left-color: var(--line); opacity: .65; border-style: dashed; }
.strip .s.not-taken { border-left-color: var(--line); opacity: .5; }
.strip .s .n { font-size: 12px; font-weight: 600; word-break: break-all; }
.strip .s .m { font-size: 11px; color: var(--muted); }

/* steps */
.step { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; margin-bottom: 6px; }
.step.error { border-left: 4px solid var(--err); }
.step.ok { border-left: 4px solid var(--ok); }
.step.partial { border-left: 4px solid var(--warn); }
.step.blocked { border-left: 4px solid var(--blocked); }
.step.skipped_already_ingested { border-left: 4px solid var(--skip); }
.step-head {
  width: 100%; display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
  background: transparent; border: 0; color: inherit; cursor: pointer;
  padding: 9px 12px; text-align: left; font: inherit;
}
.step-head:hover { background: var(--chip); }
.step-head .idx { color: var(--muted); font-size: 12px; min-width: 2.5em; }
.step-head .nm { font-weight: 600; font-size: 13px; }
.step-head .rid { color: var(--muted); font-size: 12px; }
.step-head .dur { font-variant-numeric: tabular-nums; min-width: 5.5em; text-align: right; }
.step-head .bar { flex: 0 0 90px; height: 6px; background: var(--chip); border-radius: 3px; overflow: hidden; }
.step-head .bar i { display: block; height: 100%; background: var(--accent); }
.step-head .grow { flex: 1 1 auto; }
.step-head .caret { color: var(--muted); }
.step-body { border-top: 1px solid var(--line); padding: 12px; }
.step-body .purpose { margin: 0 0 10px; }
dl.facts { display: grid; grid-template-columns: max-content 1fr; gap: 2px 14px; margin: 0 0 10px; }
dl.facts dt { color: var(--muted); font-size: 12px; }
dl.facts dd { margin: 0; font-size: 13px; }
ul.decisions { margin: 0 0 10px; padding-left: 18px; }
ul.decisions li { margin-bottom: 3px; }
ul.decisions .d { color: var(--muted); font-size: 12px; }
.mgrid { display: grid; gap: 8px; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); }
.m { border: 1px solid var(--line); border-radius: 6px; padding: 7px 9px; }
.m .k { color: var(--muted); font-size: 11px; }
.m .v { font-size: 15px; font-weight: 600; font-variant-numeric: tabular-nums; }
.m.wide { grid-column: 1 / -1; }
.m ul { margin: 4px 0 0; padding-left: 16px; font-size: 12px; }
pre.err, pre.log {
  background: var(--chip); border-radius: 6px; padding: 8px 10px; overflow: auto;
  font-size: 12px; margin: 8px 0 0; max-height: 320px; white-space: pre-wrap;
}
pre.err { color: var(--err); }

/* tables */
table { border-collapse: collapse; width: 100%; font-size: 12.5px; background: var(--panel); }
table.t { border: 1px solid var(--line); border-radius: 8px; }
th, td { text-align: left; padding: 5px 9px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .03em;
     position: sticky; top: 0; background: var(--panel); cursor: pointer; white-space: nowrap; }
th.nosort { cursor: default; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
tbody tr:hover { background: var(--chip); }
.tablewrap { max-height: 70vh; overflow: auto; border: 1px solid var(--line); border-radius: 8px; }
.tablebar { display: flex; gap: 8px; align-items: center; margin: 0 0 6px; }
a { color: var(--accent); }
.log-DEBUG { color: var(--muted); }
.log-INFO { color: var(--ink); }
.log-WARNING { color: var(--warn); }
.log-ERROR, .log-CRITICAL { color: var(--err); }
.log-META { color: var(--accent); font-style: italic; }
.logline { display: block; white-space: pre-wrap; }

/* charts */
svg.chart { width: 100%; height: auto; display: block; }
svg.chart text { font-size: 11px; fill: var(--muted); }
svg.chart text.lbl { fill: var(--ink); }
svg.chart .axis { stroke: var(--line); stroke-width: 1; }
svg.chart .f-ok { fill: var(--ok); }
svg.chart .f-error, svg.chart .f-failed { fill: var(--err); }
svg.chart .f-partial, svg.chart .f-partial_data, svg.chart .f-incomplete { fill: var(--warn); }
svg.chart .f-blocked { fill: var(--blocked); }
svg.chart .f-skipped_already_ingested, svg.chart .f-already_ingested,
svg.chart .f-skipped_in_progress { fill: var(--skip); }
svg.chart .f-ingested { fill: var(--ok); }
svg.chart .f-default { fill: var(--accent); }
.legend { display: flex; flex-wrap: wrap; gap: 10px; font-size: 12px; margin-top: 6px; }
.legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; }

@media print {
  header.top { position: static; }
  nav.tabs, .filters, .tablebar, button.act, .titlebar button { display: none !important; }
  section.tab[hidden] { display: block !important; }
  section.tab { page-break-before: always; }
  section.tab:first-of-type { page-break-before: avoid; }
  .step-body { display: block !important; }
  .step, .card, table { page-break-inside: avoid; }
  .tablewrap { max-height: none; overflow: visible; }
  pre.err, pre.log { max-height: none; }
  body { background: #fff; color: #000; }
}
"""


JS = """
(function () {
  "use strict";
  var DATA = {};
  try {
    DATA = JSON.parse(document.getElementById("report-data").textContent);
  } catch (e) {
    document.body.appendChild(el("pre", "err", "The embedded report data could not be parsed: " + e));
    return;
  }

  /* ---------- tiny DOM helpers. Data only ever reaches the page as text. ---------- */
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }
  function add(parent, tag, cls, text) { var n = el(tag, cls, text); parent.appendChild(n); return n; }
  function link(href, text) {
    var ok = /^(https?:\\/\\/|[\\w.\\-]+\\.json$|#)/.test(String(href || ""));
    if (!ok) { return el("span", null, text); }
    var a = el("a", null, text);
    a.setAttribute("href", String(href));
    if (String(href).indexOf("http") === 0) { a.setAttribute("rel", "noreferrer noopener"); }
    return a;
  }
  function statusClass(s) { return String(s || "").replace(/[^A-Za-z0-9_]+/g, "-"); }
  function pill(status) { return el("span", "pill " + statusClass(status), status); }
  function num(v) {
    if (v === null || v === undefined || v === "") { return "-"; }
    if (typeof v === "number") { return (Math.round(v * 1000) / 1000).toLocaleString(); }
    return String(v);
  }
  function secs(v) {
    if (typeof v !== "number") { return "-"; }
    if (v >= 3600) { return (v / 3600).toFixed(2) + " h"; }
    if (v >= 60) { return (v / 60).toFixed(2) + " min"; }
    return v.toFixed(3) + " s";
  }
  function pairsText(pairs) {
    return (pairs || []).map(function (p) { return p[0] + " " + num(p[1]); }).join(", ");
  }
  function debounce(fn) {
    var timer = null;
    return function () {
      var args = arguments, self = this;
      if (timer) { clearTimeout(timer); }
      timer = setTimeout(function () { fn.apply(self, args); }, 160);
    };
  }

  /* ---------- generic sortable, searchable table ---------- */
  function table(host, columns, rows, opts) {
    opts = opts || {};
    host.textContent = "";
    if (!rows || !rows.length) {
      host.appendChild(el("p", "muted", opts.empty || "Nothing to show."));
      return;
    }
    var state = { key: opts.sort || null, dir: opts.dir || -1, q: "" };
    var bar = add(host, "div", "tablebar");
    var search = el("input");
    search.type = "text";
    search.placeholder = "filter " + rows.length + " rows";
    search.setAttribute("aria-label", "filter rows");
    bar.appendChild(search);
    var countNode = add(bar, "span", "muted", "");
    var wrap = add(host, "div", "tablewrap");
    var tbl = add(wrap, "table", "t");
    var thead = add(tbl, "thead");
    var headRow = add(thead, "tr");
    columns.forEach(function (col) {
      var th = add(headRow, "th", (col.num ? "num " : "") + (col.sortable === false ? "nosort" : ""),
                   col.label);
      if (col.sortable !== false) {
        th.addEventListener("click", function () {
          state.dir = (state.key === col.key) ? -state.dir : -1;
          state.key = col.key;
          draw();
        });
      }
    });
    var tbody = add(tbl, "tbody");

    function value(row, col) { return col.get ? col.get(row) : row[col.key]; }

    function draw() {
      var q = state.q.toLowerCase();
      var shown = rows.filter(function (row) {
        if (!q) { return true; }
        return columns.some(function (col) {
          var v = value(row, col);
          return v !== null && v !== undefined && String(v).toLowerCase().indexOf(q) >= 0;
        });
      });
      if (state.key) {
        var col = columns.filter(function (c) { return c.key === state.key; })[0];
        if (col) {
          shown = shown.slice().sort(function (a, b) {
            var x = value(a, col), y = value(b, col);
            var xn = typeof x === "number", yn = typeof y === "number";
            if (xn && yn) { return (x - y) * state.dir; }
            if (x === null || x === undefined) { return 1; }
            if (y === null || y === undefined) { return -1; }
            return String(x).localeCompare(String(y)) * state.dir;
          });
        }
      }
      var cap = opts.cap || 2000;
      var capped = shown.slice(0, cap);
      countNode.textContent = capped.length === shown.length
        ? capped.length + " of " + rows.length + " rows"
        : "showing " + capped.length + " of " + shown.length + " matching rows";
      tbody.textContent = "";
      capped.forEach(function (row) {
        var tr = add(tbody, "tr");
        columns.forEach(function (col) {
          var td = add(tr, "td", col.num ? "num" : (col.cls || null));
          var v = value(row, col);
          if (col.render) { col.render(td, row, v); return; }
          if (col.status) { td.appendChild(pill(v)); return; }
          td.textContent = col.num ? num(v) : (v === null || v === undefined ? "-" : String(v));
        });
      });
    }
    search.addEventListener("input", debounce(function () { state.q = search.value; draw(); }));
    draw();
  }

  /* ---------- SVG charts. Colour comes from CSS classes, never inline fills,
       so the theme toggle recolours every chart with no redraw. ---------- */
  var NS = "http://www.w3.org/2000/svg";
  function svgEl(tag, attrs) {
    var node = document.createElementNS(NS, tag);
    for (var key in attrs) {
      if (Object.prototype.hasOwnProperty.call(attrs, key)) {
        node.setAttribute(key, String(attrs[key]));
      }
    }
    return node;
  }
  function svgText(x, y, text, cls, anchor) {
    var node = svgEl("text", { x: x, y: y, "text-anchor": anchor || "start" });
    if (cls) { node.setAttribute("class", cls); }
    node.textContent = String(text);
    return node;
  }
  function niceMax(value) {
    if (!(value > 0)) { return 1; }
    var exp = Math.pow(10, Math.floor(Math.log(value) / Math.LN10));
    var norm = value / exp;
    var step = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10;
    return step * exp;
  }

  function barChart(host, items, unit) {
    host.textContent = "";
    if (!items.length) { host.appendChild(el("p", "muted", "No data.")); return; }
    var rowH = 20, padL = 300, padR = 80, top = 22;
    var height = top + items.length * rowH + 10;
    var max = niceMax(Math.max.apply(null, items.map(function (i) { return i.value || 0; })));
    var svg = svgEl("svg", { viewBox: "0 0 1000 " + height, class: "chart",
                             role: "img", "aria-label": "bar chart" });
    var width = 1000 - padL - padR;
    [0, 0.25, 0.5, 0.75, 1].forEach(function (f) {
      svg.appendChild(svgEl("line", { x1: padL + width * f, y1: top - 6,
                                      x2: padL + width * f, y2: height - 10, class: "axis" }));
      svg.appendChild(svgText(padL + width * f, top - 10, num(max * f), null, "middle"));
    });
    items.forEach(function (item, i) {
      var y = top + i * rowH;
      svg.appendChild(svgText(padL - 8, y + 13, item.label, "lbl", "end"));
      var w = max > 0 ? (item.value || 0) / max * width : 0;
      var rect = svgEl("rect", { x: padL, y: y + 4, width: Math.max(w, 1), height: rowH - 8,
                                 rx: 2, class: "f-" + statusClass(item.status || "default") });
      var title = svgEl("title");
      title.textContent = item.label + ": " + num(item.value) + (unit || "");
      rect.appendChild(title);
      svg.appendChild(rect);
      svg.appendChild(svgText(padL + w + 6, y + 13, num(item.value) + (unit || ""), "lbl"));
    });
    host.appendChild(svg);
  }

  function stackedBar(host, pairs) {
    host.textContent = "";
    var total = pairs.reduce(function (a, p) { return a + p[1]; }, 0);
    if (!total) { host.appendChild(el("p", "muted", "No data.")); return; }
    var svg = svgEl("svg", { viewBox: "0 0 1000 44", class: "chart", role: "img",
                             "aria-label": "status breakdown" });
    var x = 0;
    pairs.forEach(function (p) {
      var w = p[1] / total * 1000;
      var rect = svgEl("rect", { x: x, y: 8, width: w, height: 22,
                                 class: "f-" + statusClass(p[0]) });
      var title = svgEl("title");
      title.textContent = p[0] + ": " + p[1];
      rect.appendChild(title);
      svg.appendChild(rect);
      if (w > 60) { svg.appendChild(svgText(x + w / 2, 24, p[1], "lbl", "middle")); }
      x += w;
    });
    host.appendChild(svg);
    var legend = add(host, "div", "legend");
    pairs.forEach(function (p) {
      var item = add(legend, "span", null, null);
      var swatch = el("i");
      swatch.style.background = "var(--" + swatchVar(p[0]) + ")";
      item.appendChild(swatch);
      item.appendChild(el("span", null, p[0] + " " + p[1]));
    });
  }
  function swatchVar(status) {
    var s = String(status);
    if (s === "ok" || s === "ingested") { return "ok"; }
    if (s === "error" || s === "failed") { return "err"; }
    if (s === "blocked") { return "blocked"; }
    if (s.indexOf("skip") === 0 || s === "already_ingested") { return "skip"; }
    if (s === "partial" || s === "partial_data" || s === "incomplete") { return "warn"; }
    return "accent";
  }

  function ganttChart(host, steps, laneCap) {
    host.textContent = "";
    var timed = steps.filter(function (s) { return typeof s.started_epoch === "number"; });
    var sequential = timed.length === 0;
    var lanes = [], index = {};
    steps.forEach(function (s) {
      var key = s.run_id === null || s.run_id === undefined ? "run-wide" : String(s.run_id);
      if (!(key in index)) { index[key] = lanes.length; lanes.push({ key: key, steps: [] }); }
      lanes[index[key]].steps.push(s);
    });
    var hidden = Math.max(0, lanes.length - laneCap);
    lanes = lanes.slice(0, laneCap);
    if (!lanes.length) { host.appendChild(el("p", "muted", "No steps to plot.")); return; }

    var t0 = Infinity, t1 = -Infinity;
    if (!sequential) {
      timed.forEach(function (s) {
        t0 = Math.min(t0, s.started_epoch);
        t1 = Math.max(t1, (typeof s.finished_epoch === "number" ? s.finished_epoch
                                                                : s.started_epoch) || s.started_epoch);
      });
    }
    var span = sequential ? 0 : Math.max(1e-6, t1 - t0);
    var padL = 170, padR = 20, rowH = 16, top = 24;
    var width = 1000 - padL - padR;
    var height = top + lanes.length * rowH + 14;
    var svg = svgEl("svg", { viewBox: "0 0 1000 " + height, class: "chart", role: "img",
                             "aria-label": "step timeline" });
    if (sequential) {
      svg.appendChild(svgText(padL, 14, "sequential order (absolute timestamps unavailable)"));
    } else {
      [0, 0.25, 0.5, 0.75, 1].forEach(function (f) {
        svg.appendChild(svgEl("line", { x1: padL + width * f, y1: top - 6,
                                        x2: padL + width * f, y2: height - 12, class: "axis" }));
        svg.appendChild(svgText(padL + width * f, top - 10, secs(span * f), null, "middle"));
      });
    }
    var cursor = 0, totalDur = steps.reduce(function (a, s) { return a + (s.duration_seconds || 0); }, 0) || 1;
    lanes.forEach(function (lane, i) {
      var y = top + i * rowH;
      svg.appendChild(svgText(padL - 8, y + 12, lane.key, "lbl", "end"));
      lane.steps.forEach(function (s) {
        var x, w;
        if (sequential) {
          x = padL + cursor / totalDur * width;
          w = Math.max(1, (s.duration_seconds || 0) / totalDur * width);
          cursor += s.duration_seconds || 0;
        } else {
          var start = typeof s.started_epoch === "number" ? s.started_epoch : t0;
          var end = typeof s.finished_epoch === "number" ? s.finished_epoch
                                                         : start + (s.duration_seconds || 0);
          x = padL + (start - t0) / span * width;
          w = Math.max(1, (end - start) / span * width);
        }
        var rect = svgEl("rect", { x: x, y: y + 3, width: w, height: rowH - 6, rx: 1,
                                   class: "f-" + statusClass(s.status) });
        var title = svgEl("title");
        title.textContent = "#" + s.i + " " + s.node + " - " + s.status + " - " + secs(s.duration_seconds);
        rect.appendChild(title);
        svg.appendChild(rect);
      });
    });
    host.appendChild(svg);
    if (hidden) {
      host.appendChild(el("p", "note", hidden + " further lane(s) are not plotted; "
        + "every workflow still appears in the Workflows tab."));
    }
  }

  function dotPlot(host, rows, label) {
    host.textContent = "";
    var usable = rows.filter(function (r) { return typeof r.p95_seconds === "number"; });
    if (!usable.length) { host.appendChild(el("p", "muted", "No timing data.")); return; }
    var rowH = 18, padL = 170, padR = 70, top = 22;
    var height = top + usable.length * rowH + 10;
    var max = niceMax(Math.max.apply(null, usable.map(function (r) {
      return Math.max(r.max_seconds || 0, r.p95_seconds || 0);
    })));
    var width = 1000 - padL - padR;
    var svg = svgEl("svg", { viewBox: "0 0 1000 " + height, class: "chart", role: "img",
                             "aria-label": label || "timing" });
    [0, 0.25, 0.5, 0.75, 1].forEach(function (f) {
      svg.appendChild(svgEl("line", { x1: padL + width * f, y1: top - 6,
                                      x2: padL + width * f, y2: height - 10, class: "axis" }));
      svg.appendChild(svgText(padL + width * f, top - 10, num(max * f) + "s", null, "middle"));
    });
    usable.forEach(function (r, i) {
      var y = top + i * rowH + rowH / 2;
      svg.appendChild(svgText(padL - 8, y + 4, String(r.run_id), "lbl", "end"));
      svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: padL + width, y2: y, class: "axis" }));
      [["median_seconds", 3, "f-ok"], ["p95_seconds", 4, "f-partial"], ["max_seconds", 3, "f-error"]]
        .forEach(function (spec) {
          var v = r[spec[0]];
          if (typeof v !== "number") { return; }
          var dot = svgEl("circle", { cx: padL + v / max * width, cy: y, r: spec[1], class: spec[2] });
          var title = svgEl("title");
          title.textContent = spec[0] + ": " + num(v) + "s";
          dot.appendChild(title);
          svg.appendChild(dot);
        });
    });
    host.appendChild(svg);
    var legend = add(host, "div", "legend");
    [["median", "ok"], ["95th percentile", "warn"], ["slowest", "err"]].forEach(function (p) {
      var item = add(legend, "span");
      var swatch = el("i");
      swatch.style.background = "var(--" + p[1] + ")";
      item.appendChild(swatch);
      item.appendChild(el("span", null, p[0]));
    });
  }

  /* ---------- metric / detail rendering ---------- */
  function metricNode(entry) {
    var box = el("div", "m" + (entry.kind === "table" || entry.kind === "list"
                               || entry.kind === "map" ? " wide" : ""));
    add(box, "div", "k", entry.label);
    if (entry.kind === "scalar") {
      add(box, "div", "v", num(entry.value));
    } else if (entry.kind === "bool") {
      add(box, "div", "v", entry.value ? "yes" : "no");
    } else if (entry.kind === "list") {
      var ul = add(box, "ul");
      entry.value.slice(0, 50).forEach(function (v) { add(ul, "li", null, num(v)); });
      if (entry.value.length > 50) {
        add(box, "div", "muted", (entry.value.length - 50) + " more not shown");
      }
    } else if (entry.kind === "map") {
      var cols = [{ key: "k", label: "name" }, { key: "v", label: "value", num: true }];
      var host = add(box, "div");
      table(host, cols, entry.value.map(function (p) { return { k: p[0], v: p[1] }; }),
            { sort: "v" });
    } else if (entry.kind === "table") {
      var columns = entry.value.columns.map(function (c) {
        return { key: c, label: c, num: c === "seconds" || c === "job_id" };
      });
      var rows = entry.value.rows.map(function (r) {
        var obj = {};
        entry.value.columns.forEach(function (c, i) { obj[c] = r[i]; });
        return obj;
      });
      table(add(box, "div"), columns, rows, {});
    } else {
      add(box, "div", "v", String(entry.value));
    }
    return box;
  }

  /* ---------- tab 1: steps ---------- */
  var stepState = { from: 0, filtered: [] };

  function renderSteps(root) {
    root.textContent = "";
    var steps = DATA.steps || [];

    add(root, "h2", null, "How this run progressed");
    var stripCard = add(root, "div", "card");
    add(stripCard, "div", "muted",
        "Expected steps for mode \\"" + (DATA.mode || "?") + "\\". "
        + "Dashed means the run never reached it.");
    var strip = add(stripCard, "div", "strip");
    (DATA.progress || []).forEach(function (p) {
      var box = add(strip, "div", "s " + statusClass(p.status));
      add(box, "div", "n", p.node);
      add(box, "div", "m", p.count
        ? (p.count + (p.scope === "workflow" ? " workflow run(s)" : " time(s)")
           + " - " + secs(p.seconds))
        : p.status);
      if (p.statuses && p.statuses.length > 1) {
        add(box, "div", "m", pairsText(p.statuses));
      }
      if (p.purpose) { box.title = p.purpose; }
    });

    add(root, "h3", null, "Every step, in the order it ran");
    var bar = add(root, "div", "filters");
    var text = el("input");
    text.type = "text";
    text.placeholder = "search step name, workflow, metric or error";
    text.size = 44;
    bar.appendChild(text);

    var statuses = {};
    steps.forEach(function (s) { statuses[s.status] = true; });
    var statusSel = el("select");
    statusSel.appendChild(el("option", null, "any status")).value = "";
    Object.keys(statuses).sort().forEach(function (s) {
      var option = el("option", null, s);
      option.value = s;
      statusSel.appendChild(option);
    });
    bar.appendChild(wrapLabel("status", statusSel));

    var scopeSel = el("select");
    [["", "any scope"], ["run", "run-wide"], ["workflow", "per workflow"]].forEach(function (p) {
      var option = el("option", null, p[1]);
      option.value = p[0];
      scopeSel.appendChild(option);
    });
    bar.appendChild(wrapLabel("scope", scopeSel));

    var minDur = el("input");
    minDur.type = "number";
    minDur.step = "0.1";
    minDur.min = "0";
    minDur.style.width = "6em";
    bar.appendChild(wrapLabel("min seconds", minDur));

    var onlyIssues = el("input");
    onlyIssues.type = "checkbox";
    bar.appendChild(wrapLabel("only steps with issues", onlyIssues));

    bar.appendChild(button("expand all", function () { toggleAll(true); }));
    bar.appendChild(button("collapse all", function () { toggleAll(false); }));
    var count = add(bar, "span", "muted", "");

    var list = add(root, "div");
    var more = add(root, "div");

    function matches(s) {
      if (statusSel.value && s.status !== statusSel.value) { return false; }
      if (scopeSel.value && s.scope !== scopeSel.value) { return false; }
      var min = parseFloat(minDur.value);
      if (!isNaN(min) && (s.duration_seconds || 0) < min) { return false; }
      if (onlyIssues.checked && !(s.issues || []).length) { return false; }
      var q = text.value.trim().toLowerCase();
      if (!q) { return true; }
      var hay = [s.node, s.run_id, s.status, s.error, s.purpose].join(" ")
        + " " + (s.headline || []).map(function (h) { return h.label + " " + h.value; }).join(" ")
        + " " + (s.metrics || []).map(function (m) { return m.label + " " + JSON.stringify(m.value); }).join(" ");
      return hay.toLowerCase().indexOf(q) >= 0;
    }

    function draw(reset) {
      if (reset) {
        stepState.filtered = steps.filter(matches);
        stepState.from = 0;
        list.textContent = "";
      }
      var slice = stepState.filtered.slice(stepState.from, stepState.from + 200);
      slice.forEach(function (s) { list.appendChild(stepNode(s)); });
      stepState.from += slice.length;
      count.textContent = stepState.filtered.length + " of " + steps.length + " steps";
      more.textContent = "";
      if (stepState.from < stepState.filtered.length) {
        more.appendChild(button("show next " + Math.min(200, stepState.filtered.length - stepState.from)
                                + " of " + (stepState.filtered.length - stepState.from) + " remaining",
                                function () { draw(false); }));
      }
    }
    function toggleAll(open) {
      var heads = list.querySelectorAll(".step-head");
      for (var i = 0; i < heads.length; i++) { setOpen(heads[i], open); }
    }
    [text, statusSel, scopeSel, minDur, onlyIssues].forEach(function (control) {
      control.addEventListener(control === text || control === minDur ? "input" : "change",
                               debounce(function () { draw(true); }));
    });
    draw(true);
  }

  function wrapLabel(labelText, control) {
    var label = el("label", null, null);
    label.appendChild(el("span", null, labelText));
    label.appendChild(control);
    return label;
  }
  function button(labelText, handler) {
    var b = el("button", "act", labelText);
    b.type = "button";
    b.addEventListener("click", handler);
    return b;
  }
  function setOpen(head, open) {
    head.setAttribute("aria-expanded", open ? "true" : "false");
    var body = head.nextSibling;
    if (body) { body.hidden = !open; }
    var caret = head.querySelector(".caret");
    if (caret) { caret.textContent = open ? "\\u25bc" : "\\u25b6"; }
  }

  function stepNode(s) {
    var box = el("div", "step " + statusClass(s.status));
    box.id = "step-" + s.i;
    var head = el("button", "step-head");
    head.type = "button";
    head.setAttribute("aria-expanded", "false");
    add(head, "span", "caret", "\\u25b6");
    add(head, "span", "idx", "#" + s.i);
    add(head, "span", "nm", s.node);
    head.appendChild(pill(s.status));
    add(head, "span", "rid", s.run_id === null || s.run_id === undefined
        ? "run-wide" : "workflow " + s.run_id);
    var chips = add(head, "span", "chips");
    (s.headline || []).forEach(function (h) {
      add(chips, "span", "chip", h.label + ": " + num(h.value));
    });
    if ((s.issues || []).length) {
      add(chips, "span", "chip", s.issues.length + " issue(s)");
    }
    add(head, "span", "grow");
    var barBox = add(head, "span", "bar");
    add(barBox, "i").style.width = Math.max(1, Math.min(100, s.share_pct || 0)) + "%";
    add(head, "span", "dur", secs(s.duration_seconds));
    box.appendChild(head);

    var body = el("div", "step-body");
    body.hidden = true;
    box.appendChild(body);
    var built = false;
    head.addEventListener("click", function () {
      var open = head.getAttribute("aria-expanded") !== "true";
      if (open && !built) { buildStepBody(body, s); built = true; }
      setOpen(head, open);
      if (open) { history.replaceState(null, "", "#step/" + s.i); }
    });
    return box;
  }

  function buildStepBody(body, s) {
    body.textContent = "";
    if (s.purpose) { add(body, "p", "purpose", s.purpose); }

    var facts = add(body, "dl", "facts");
    function fact(key, value) {
      add(facts, "dt", null, key);
      var dd = add(facts, "dd");
      if (value instanceof Node) { dd.appendChild(value); } else { dd.textContent = value; }
    }
    fact("outcome", s.status);
    fact("started", s.started_at_ist || "-");
    fact("finished", s.finished_at_ist || "-");
    fact("took", secs(s.duration_seconds) + " ("
         + num(s.share_pct) + "% of all step time"
         + (s.rank ? ", " + s.rank + " slowest of " + s.rank_of + " runs of this step" : "") + ")");
    fact("scope", s.scope === "run" ? "runs once for the whole run" : "runs once per workflow");
    if (s.run_id !== null && s.run_id !== undefined) {
      var wf = (DATA.workflow_details || []).filter(function (w) { return w.run_id === s.run_id; })[0];
      var dd = el("span");
      dd.appendChild(el("span", null, "workflow run " + s.run_id));
      if (wf) {
        dd.appendChild(el("span", null, wf.pr_number ? "  -  PR #" + wf.pr_number : ""));
        if (wf.pr_title) { dd.appendChild(el("span", null, "  -  " + wf.pr_title)); }
        dd.appendChild(el("span", null, "  "));
        dd.appendChild(link(wf.file, wf.file));
      }
      fact("worked on", dd);
    }

    if ((s.decisions || []).length) {
      add(body, "h3", null, "What it decided");
      var ul = add(body, "ul", "decisions");
      s.decisions.forEach(function (d) {
        var li = add(ul, "li", null, d.text);
        if (d.detail) { add(li, "div", "d", String(d.detail)); }
      });
    }

    if ((s.metrics || []).length) {
      add(body, "h3", null, "What it measured");
      var grid = add(body, "div", "mgrid");
      s.metrics.forEach(function (m) { grid.appendChild(metricNode(m)); });
    } else {
      add(body, "p", "muted", "This step recorded no counters"
          + (s.counts_kind === "absent" ? "." : " (" + s.counts_kind + ")."));
    }

    if ((s.extra || []).length) {
      add(body, "h3", null, "Extra detail recorded by this step");
      var extraGrid = add(body, "div", "mgrid");
      s.extra.forEach(function (m) { extraGrid.appendChild(metricNode(m)); });
    }

    if (s.error) {
      add(body, "h3", null, "Error");
      add(body, "pre", "err", s.error);
    }

    var issues = (s.issues || []).map(function (i) { return issueByIndex(i); })
      .filter(function (i) { return i; });
    if (issues.length) {
      add(body, "h3", null, "Issues recorded during this step");
      var host = add(body, "div");
      table(host, [
        { key: "category", label: "category" },
        { key: "run_id", label: "workflow", num: true },
        { key: "reason", label: "reason" },
        { key: "attached_by", label: "matched",
          render: function (td, row, v) {
            td.textContent = v === "exact" ? "exact step" : "nearest step by time";
          } }
      ], issues, { cap: 200 });
    }

    if ((s.log || []).length) {
      add(body, "h3", null, "Log lines from this step");
      var pre = add(body, "pre", "log");
      var records = DATA.logs && DATA.logs.records ? DATA.logs.records : [];
      var byIndex = logIndex(records);
      s.log.forEach(function (i) {
        var record = byIndex[i];
        if (!record) { return; }
        var line = el("span", "logline log-" + record.level,
                      record.ts + " " + record.level + " " + record.msg);
        pre.appendChild(line);
      });
      if (s.log_total > s.log.length) {
        add(body, "p", "note", "Showing the first " + s.log.length + " of " + s.log_total
            + " lines; execution.log has them all.");
      }
    }
  }

  var _logIndex = null;
  function logIndex(records) {
    if (!_logIndex) {
      _logIndex = {};
      records.forEach(function (r) { if (r.i >= 0) { _logIndex[r.i] = r; } });
    }
    return _logIndex;
  }
  var _issueIndex = null;
  function issueByIndex(index) {
    if (!_issueIndex) {
      _issueIndex = {};
      ((DATA.issues && DATA.issues.groups) || []).forEach(function (g) {
        (g.rows || []).forEach(function (row) {
          _issueIndex[row.index] = { category: g.category, run_id: row.run_id,
                                     reason: row.reason, attached_by: row.attached_by };
        });
      });
    }
    return _issueIndex[index];
  }

  /* ---------- tab 2: overview ---------- */
  function renderOverview(root) {
    root.textContent = "";
    var outcome = DATA.outcome || {};
    var banner = add(root, "div", "banner " + statusClass(outcome.status || "ok"));
    add(banner, "strong", null, outcome.label || "Completed");
    if (outcome.detail) { add(banner, "div", null, outcome.detail); }

    var kpis = DATA.kpis || {};
    var clock = DATA.clock || {};
    var grid = add(root, "div", "grid");
    function kpi(label, value) {
      var box = add(grid, "div", "kpi");
      add(box, "div", "n", value === null || value === undefined ? "-" : num(value));
      add(box, "div", "k", label);
    }
    kpi("workflow runs selected", kpis.selected);
    kpi("workflow runs tracked here", kpis.workflows_tracked);
    kpi("ingested / processed", kpis.processed);
    kpi("failed", kpis.failed);
    kpi("steps recorded", kpis.steps);
    kpi("issues recorded", kpis.issues);
    kpi("JSON snapshots written", kpis.json_files);
    kpi("log lines", kpis.log_lines);

    add(root, "h3", null, "Time");
    var timeCard = add(root, "div", "card");
    var facts = add(timeCard, "dl", "facts");
    function fact(k, v) { add(facts, "dt", null, k); add(facts, "dd", null, v); }
    fact("wall clock", secs(clock.wall_seconds) + " (from " + (clock.wall_source || "-") + ")");
    fact("inside steps", secs(clock.instrumented_seconds));
    fact("outside steps", secs(clock.outside_steps_seconds)
         + "  - startup, waiting and teardown, not attributed to any step");
    fact("first step", clock.first_step_at || "-");
    fact("last step", clock.last_step_at || "-");

    add(root, "h3", null, "Run settings");
    var metaCard = add(root, "div", "card");
    var metaFacts = add(metaCard, "dl", "facts");
    var meta = DATA.meta || {};
    Object.keys(meta).sort().forEach(function (key) {
      add(metaFacts, "dt", null, key);
      var value = meta[key];
      add(metaFacts, "dd", null, typeof value === "object" && value !== null
          ? JSON.stringify(value) : String(value));
    });

    add(root, "h3", null, "Workflow outcomes");
    stackedBar(add(root, "div", "card"), kpis.run_statuses || []);
    add(root, "h3", null, "Step outcomes");
    stackedBar(add(root, "div", "card"), kpis.step_statuses || []);

    add(root, "h3", null, "Where the time went");
    barChart(add(root, "div", "card"), (DATA.step_stats || []).map(function (row) {
      return { label: row.node + " (x" + row.count + ")", value: row.sum_seconds };
    }), " s");

    if ((DATA.warnings || []).length) {
      add(root, "h3", null, "Notes from building this report");
      var warnCard = add(root, "div", "card");
      var ul = add(warnCard, "ul");
      DATA.warnings.forEach(function (w) { add(ul, "li", null, w); });
    }

    add(root, "h3", null, "Display limits");
    var limitCard = add(root, "div", "card");
    add(limitCard, "p", "muted",
        "Counts in this report are always complete. Only the number of rows drawn is capped.");
    table(add(limitCard, "div"), [
      { key: "name", label: "limit" },
      { key: "limit", label: "value", num: true },
      { key: "hit", label: "reached", render: function (td, row, v) {
          td.appendChild(v ? pill("partial") : el("span", "muted", "no"));
          if (v) { td.appendChild(el("span", null, " yes")); } } },
      { key: "note", label: "where the full data is" }
    ], DATA.limits || [], { sort: null });
  }

  /* ---------- tab 3: timeline ---------- */
  function renderTimeline(root) {
    root.textContent = "";
    add(root, "h2", null, "When each step ran");
    add(root, "p", "muted", "One lane per workflow run, plus one for run-wide steps. "
        + "Hover a bar for the step, its outcome and its duration.");
    ganttChart(add(root, "div", "card"), DATA.steps || [], __GANTT_LANE_CAP__);
    add(root, "h3", null, "Step order");
    add(root, "p", "muted", "Ordering source: " + ((DATA.logs || {}).ordering || "-") + ".");
  }

  /* ---------- tab 4: workflows ---------- */
  function renderWorkflows(root) {
    root.textContent = "";
    add(root, "h2", null, "Workflow runs this run touched");
    var details = {};
    (DATA.workflow_details || []).forEach(function (w) { details[w.run_id] = w; });
    table(add(root, "div"), [
      { key: "run_id", label: "run id", num: true },
      { key: "status", label: "outcome", status: true },
      { key: "pr", label: "PR", get: function (r) {
          var w = details[r.run_id];
          return w && w.pr_number ? w.pr_number : (r.pr_number || null);
        }, num: true },
      { key: "title", label: "pull request", get: function (r) {
          var w = details[r.run_id];
          return w ? w.pr_title : r.pr_title;
        } },
      { key: "workflow_file", label: "workflow file" },
      { key: "steps", label: "steps", num: true },
      { key: "duration_seconds", label: "step time", num: true,
        render: function (td, row, v) { td.textContent = secs(v); } },
      { key: "cells", label: "cells", num: true, get: function (r) {
          var w = details[r.run_id];
          return w ? w.cell_count : null;
        } },
      { key: "jobs", label: "LAVA jobs", num: true, get: function (r) {
          var w = details[r.run_id];
          return w ? w.job_count : null;
        } },
      { key: "issue_count", label: "issues", num: true },
      { key: "exported_json", label: "JSON", render: function (td, row) {
          if (row.json_file) { td.appendChild(link(row.json_file, row.json_file)); }
          else { td.textContent = "-"; } } },
      { key: "first_step", label: "first step at" },
      { key: "go", label: "", sortable: false, render: function (td, row) {
          if ((row.step_numbers || []).length) {
            td.appendChild(link("#step/" + row.step_numbers[0], "steps"));
          } } }
    ], DATA.workflows || [], { sort: "first_step", dir: 1,
                               empty: "No workflow runs were tracked." });

    if ((DATA.global_events || []).length) {
      add(root, "h3", null, "Run-wide events");
      table(add(root, "div"), [
        { key: "status", label: "event", status: true },
        { key: "count", label: "times", num: true },
        { key: "first_at_ist", label: "first" },
        { key: "last_at_ist", label: "last" }
      ], DATA.global_events, {});
    }

    add(root, "h3", null, "Per-workflow detail");
    var host = add(root, "div");
    var picker = el("select");
    var none = el("option", null, "choose a workflow run");
    none.value = "";
    picker.appendChild(none);
    (DATA.workflow_details || []).forEach(function (w) {
      var option = el("option", null, String(w.run_id) + (w.pr_number ? "  (PR #" + w.pr_number + ")" : ""));
      option.value = String(w.run_id);
      picker.appendChild(option);
    });
    host.appendChild(wrapLabel("workflow", picker));
    var panel = add(host, "div", "card");
    panel.textContent = (DATA.workflow_details || []).length
      ? "Pick a workflow run above." : "No workflow_<id>.json snapshots were written by this run.";
    picker.addEventListener("change", function () {
      var w = (DATA.workflow_details || []).filter(function (x) {
        return String(x.run_id) === picker.value;
      })[0];
      panel.textContent = "";
      if (!w) { panel.textContent = "Pick a workflow run above."; return; }
      var facts = add(panel, "dl", "facts");
      function fact(k, v) {
        add(facts, "dt", null, k);
        var dd = add(facts, "dd");
        if (v instanceof Node) { dd.appendChild(v); } else { dd.textContent = v; }
      }
      fact("run id", String(w.run_id));
      fact("workflow file", w.workflow_file || "-");
      fact("conclusion", w.conclusion || "-");
      fact("started", w.run_started_at || w.created_at || "-");
      fact("pull request", (w.pr_number ? "#" + w.pr_number + "  " : "") + (w.pr_title || ""));
      if (w.pr_url) { fact("PR link", link(w.pr_url, w.pr_url)); }
      fact("author", w.pr_author || "-");
      fact("category", w.pr_category || "-");
      fact("snapshot", link(w.file, w.file));
      fact("matrix", w.distro_count + " distro(s), " + w.cell_count + " cell(s), "
           + w.unresolved_cells + " unresolved");
      fact("results", pairsText(w.result_counts) || "-");
      fact("LAVA jobs", w.job_count + " (" + (pairsText(w.job_statuses) || "no statuses") + ")");
      fact("job duration", "median " + num(w.job_duration.median_seconds) + "s, p95 "
           + num(w.job_duration.p95_seconds) + "s, max " + num(w.job_duration.max_seconds) + "s");
      add(panel, "h3", null, "Distros");
      table(add(panel, "div"), [
        { key: "distro", label: "distro" },
        { key: "source", label: "source" },
        { key: "devices", label: "devices", num: true },
        { key: "cells", label: "cells", num: true },
        { key: "unresolved_cells", label: "unresolved", num: true },
        { key: "results", label: "results", render: function (td, row, v) {
            td.textContent = pairsText(v); } },
        { key: "artifact_id", label: "artifact", num: true }
      ], w.distros || [], {});
      add(panel, "h3", null, "LAVA jobs");
      table(add(panel, "div"), [
        { key: "job_id", label: "job", num: true },
        { key: "status", label: "status", status: true },
        { key: "device", label: "device" },
        { key: "device_type", label: "device type" },
        { key: "worker", label: "worker" },
        { key: "duration_seconds", label: "seconds", num: true },
        { key: "suites", label: "suites", num: true },
        { key: "candidate_only", label: "candidate only", render: function (td, row, v) {
            td.textContent = v ? "yes" : "no"; } },
        { key: "error", label: "error" }
      ], w.jobs || [], {});
      if (w.jobs_truncated) {
        add(panel, "p", "note", "Only the first " + (w.jobs || []).length
            + " job rows are shown; the full list is in " + w.file + ".");
      }
    });
  }

  /* ---------- tab 5: skipped and filtered ---------- */
  function renderSkipped(root) {
    root.textContent = "";
    add(root, "h2", null, "What this run chose not to do");
    var rows = DATA.skipped || [];
    if (!rows.length) {
      var reason = "Nothing was skipped, filtered or blocked.";
      if (DATA.mode === "json") {
        reason += " In json mode there is no destination to compare against, so the "
          + "already-ingested filter never runs.";
      }
      add(root, "p", "muted", reason);
      return;
    }
    table(add(root, "div"), [
      { key: "kind", label: "decision" },
      { key: "run_id", label: "workflow", num: true },
      { key: "phase", label: "where" },
      { key: "workflow_file", label: "workflow file" },
      { key: "reason", label: "why" },
      { key: "at_ist", label: "when" },
      { key: "step", label: "step", sortable: false, render: function (td, row) {
          if (row.step) { td.appendChild(link("#step/" + row.step, "#" + row.step)); } } }
    ], rows, {});
  }

  /* ---------- tab 6: issues ---------- */
  function renderIssues(root) {
    root.textContent = "";
    var issues = DATA.issues || {};
    add(root, "h2", null, "Issues recorded during this run");
    if (!issues.file_present) {
      add(root, "p", "muted",
          "No failed_corrupted_workflows.jsonl was written, which means no workflow, "
          + "job or cell issue was recorded.");
      return;
    }
    add(root, "p", "muted", issues.total + " issue(s) in "
        + (issues.groups || []).length + " categor(y/ies). "
        + "Every count here is complete; long row lists are capped and say so.");
    (issues.groups || []).forEach(function (group) {
      var card = add(root, "div", "card");
      var head = add(card, "div");
      add(head, "strong", null, group.category);
      add(head, "span", "muted", "  -  " + group.count + " occurrence(s) across "
          + group.affected_runs + " workflow run(s)");
      if (group.truncated) {
        add(card, "p", "note", "Showing " + group.shown + " of " + group.count
            + " rows. The full list is in failed_corrupted_workflows.jsonl.");
      }
      if ((group.patterns || []).length > 1) {
        add(card, "h3", null, "Reason patterns");
        table(add(card, "div"), [
          { key: "count", label: "times", num: true },
          { key: "pattern", label: "pattern (numbers replaced by #)" }
        ], group.patterns, { sort: "count" });
      }
      Object.keys(group.pivots || {}).forEach(function (field) {
        add(card, "h3", null, "By " + field);
        table(add(card, "div"), [
          { key: "k", label: field },
          { key: "v", label: "times", num: true }
        ], group.pivots[field].map(function (p) { return { k: p[0], v: p[1] }; }),
           { sort: "v" });
      });
      add(card, "h3", null, "Occurrences");
      table(add(card, "div"), [
        { key: "run_id", label: "workflow", num: true },
        { key: "node", label: "recorded against" },
        { key: "reason", label: "reason" },
        { key: "at_ist", label: "when" },
        { key: "step", label: "step", sortable: false, render: function (td, row) {
            if (row.step) { td.appendChild(link("#step/" + row.step, "#" + row.step)); } } },
        { key: "details", label: "details", sortable: false, render: function (td, row, v) {
            var keys = Object.keys(v || {});
            td.textContent = keys.length ? JSON.stringify(v) : "-"; } }
      ], group.rows, { cap: 400 });
    });
  }

  /* ---------- tab 7: timing ---------- */
  function renderTiming(root) {
    root.textContent = "";
    var timing = DATA.timing || {};
    add(root, "h2", null, "Where the time went");
    table(add(root, "div"), [
      { key: "node", label: "step" },
      { key: "scope", label: "scope" },
      { key: "count", label: "runs", num: true },
      { key: "sum_seconds", label: "total s", num: true },
      { key: "share_pct", label: "% of step time", num: true },
      { key: "mean_seconds", label: "mean s", num: true },
      { key: "median_seconds", label: "median s", num: true },
      { key: "p95_seconds", label: "p95 s", num: true },
      { key: "max_seconds", label: "max s", num: true },
      { key: "slowest_run_id", label: "slowest workflow", num: true },
      { key: "statuses", label: "outcomes", render: function (td, row, v) {
          td.textContent = pairsText(v); } }
    ], timing.step_share || [], { sort: "sum_seconds" });

    if ((timing.lava || []).length) {
      add(root, "h3", null, "LAVA XML-RPC enrichment, per workflow");
      dotPlot(add(root, "div", "card"), timing.lava, "LAVA fetch timing");
      table(add(root, "div"), [
        { key: "run_id", label: "workflow", num: true },
        { key: "requested_jobs", label: "requested", num: true },
        { key: "successful_jobs", label: "ok", num: true },
        { key: "failed_jobs", label: "failed", num: true },
        { key: "median_seconds", label: "median s", num: true },
        { key: "p95_seconds", label: "p95 s", num: true },
        { key: "max_seconds", label: "max s", num: true },
        { key: "duration_seconds", label: "step s", num: true },
        { key: "step", label: "step", sortable: false, render: function (td, row) {
            td.appendChild(link("#step/" + row.step, "#" + row.step)); } }
      ], timing.lava, { sort: "duration_seconds" });
    }

    if ((timing.qtlog || []).length) {
      add(root, "h3", null, "Qt log fetching, per workflow");
      dotPlot(add(root, "div", "card"), timing.qtlog, "Qt log timing");
      table(add(root, "div"), [
        { key: "run_id", label: "workflow", num: true },
        { key: "jobs", label: "jobs", num: true },
        { key: "errors", label: "errors", num: true },
        { key: "median_seconds", label: "median s", num: true },
        { key: "p95_seconds", label: "p95 s", num: true },
        { key: "max_seconds", label: "max s", num: true },
        { key: "duration_seconds", label: "step s", num: true },
        { key: "step", label: "step", sortable: false, render: function (td, row) {
            td.appendChild(link("#step/" + row.step, "#" + row.step)); } }
      ], timing.qtlog, { sort: "duration_seconds" });
    }

    if ((timing.slowest || []).length) {
      add(root, "h3", null, "Slowest individual jobs");
      add(root, "p", "muted", "Top " + timing.slowest.length + " of "
          + timing.slowest_total + " recorded slow-job entries.");
      table(add(root, "div"), [
        { key: "job_id", label: "job", num: true },
        { key: "seconds", label: "seconds", num: true },
        { key: "run_id", label: "workflow", num: true },
        { key: "node", label: "step" },
        { key: "step", label: "", sortable: false, render: function (td, row) {
            td.appendChild(link("#step/" + row.step, "#" + row.step)); } }
      ], timing.slowest, { sort: "seconds" });
    }

    if ((timing.rpc_totals || []).length) {
      add(root, "h3", null, "LAVA XML-RPC call counters, whole run");
      table(add(root, "div"), [
        { key: "k", label: "counter" }, { key: "v", label: "total", num: true }
      ], (timing.rpc_totals || []).concat(timing.rpc_derived || [])
         .map(function (p) { return { k: p[0], v: p[1] }; }), {});
    }
  }

  /* ---------- tab 8: log ---------- */
  function renderLog(root) {
    root.textContent = "";
    var logs = DATA.logs || {};
    add(root, "h2", null, "execution.log");
    add(root, "p", "muted", (logs.total || 0) + " line(s). This is the raw record; "
        + "the same lines are attached to the step that produced them in the Steps tab.");
    if (logs.capped) {
      add(root, "p", "note", "This view is capped; execution.log in this folder has every line.");
    }
    var bar = add(root, "div", "filters");
    var text = el("input");
    text.type = "text";
    text.placeholder = "filter log text";
    text.size = 40;
    bar.appendChild(text);
    var levelSel = el("select");
    [["", "any level"], ["WARNING", "WARNING and above"], ["ERROR", "ERROR and above"],
     ["INFO", "INFO only"], ["DEBUG", "DEBUG only"]].forEach(function (p) {
      var option = el("option", null, p[1]);
      option.value = p[0];
      levelSel.appendChild(option);
    });
    bar.appendChild(wrapLabel("level", levelSel));
    var count = add(bar, "span", "muted", "");
    var pre = add(root, "pre", "log");
    pre.style.maxHeight = "72vh";

    function draw() {
      var q = text.value.trim().toLowerCase();
      var want = levelSel.value;
      var rank = { DEBUG: 0, INFO: 1, META: 1, WARNING: 2, ERROR: 3, CRITICAL: 4 };
      pre.textContent = "";
      var shown = 0;
      (logs.records || []).forEach(function (record) {
        if (want === "WARNING" && rank[record.level] < 2) { return; }
        if (want === "ERROR" && rank[record.level] < 3) { return; }
        if ((want === "INFO" || want === "DEBUG") && record.level !== want
            && record.level !== "META") { return; }
        if (q && (record.msg || "").toLowerCase().indexOf(q) < 0) { return; }
        pre.appendChild(el("span", "logline log-" + record.level,
                           record.ts + " " + record.level + " " + record.msg));
        shown += 1;
      });
      count.textContent = shown + " line(s) shown";
    }
    text.addEventListener("input", debounce(draw));
    levelSel.addEventListener("change", draw);
    draw();
  }

  /* ---------- tab plumbing ---------- */
  var RENDER = {
    steps: renderSteps, overview: renderOverview, timeline: renderTimeline,
    workflows: renderWorkflows, skipped: renderSkipped, issues: renderIssues,
    timing: renderTiming, log: renderLog
  };
  var done = {};

  function activate(name, focusStep) {
    var buttons = document.querySelectorAll("nav.tabs button");
    for (var i = 0; i < buttons.length; i++) {
      var selected = buttons[i].getAttribute("data-tab") === name;
      buttons[i].setAttribute("aria-selected", selected ? "true" : "false");
    }
    var panels = document.querySelectorAll("section.tab");
    for (var j = 0; j < panels.length; j++) {
      panels[j].hidden = panels[j].getAttribute("data-tab") !== name;
    }
    var root = document.querySelector('section.tab[data-tab="' + name + '"]');
    if (root && !done[name]) {
      try {
        RENDER[name](root);
      } catch (e) {
        root.textContent = "";
        root.appendChild(el("pre", "err", "This tab could not be rendered: " + e));
      }
      done[name] = true;
    }
    if (focusStep) { openStep(focusStep); }
  }

  function openStep(number) {
    var box = document.getElementById("step-" + number);
    if (!box) { return; }
    var head = box.querySelector(".step-head");
    if (head && head.getAttribute("aria-expanded") !== "true") { head.click(); }
    box.scrollIntoView({ block: "center" });
  }

  function fromHash() {
    var hash = (location.hash || "").replace(/^#/, "");
    if (!hash) { return; }
    var parts = hash.split("/");
    if (parts[0] === "step") { activate("steps", parts[1]); return; }
    if (RENDER[parts[0]]) { activate(parts[0]); }
  }

  var tabButtons = document.querySelectorAll("nav.tabs button");
  for (var t = 0; t < tabButtons.length; t++) {
    (function (b) {
      b.addEventListener("click", function () {
        var name = b.getAttribute("data-tab");
        history.replaceState(null, "", "#" + name);
        activate(name);
      });
    })(tabButtons[t]);
  }
  window.addEventListener("hashchange", fromHash);

  var themeButton = document.getElementById("theme");
  var themes = ["auto", "light", "dark"];
  function setTheme(value) {
    document.documentElement.setAttribute("data-theme", value);
    themeButton.textContent = "theme: " + value;
    try { localStorage.setItem("qli-report-theme", value); } catch (e) { /* file:// */ }
  }
  var stored = "auto";
  try { stored = localStorage.getItem("qli-report-theme") || "auto"; } catch (e) { stored = "auto"; }
  setTheme(themes.indexOf(stored) >= 0 ? stored : "auto");
  themeButton.addEventListener("click", function () {
    var current = document.documentElement.getAttribute("data-theme") || "auto";
    setTheme(themes[(themes.indexOf(current) + 1) % themes.length]);
  });
  document.getElementById("printme").addEventListener("click", function () {
    Object.keys(RENDER).forEach(function (name) {
      if (!done[name]) {
        var root = document.querySelector('section.tab[data-tab="' + name + '"]');
        if (root) {
          try { RENDER[name](root); done[name] = true; } catch (e) { /* keep printing */ }
        }
      }
    });
    window.print();
  });

  activate("steps");
  fromHash();
})();
"""


PAGE = """<!DOCTYPE html>
<html lang="en" data-theme="auto">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>__CSS__</style>
</head>
<body>
<header class="top">
  <div class="titlebar">
    <h1>Run report</h1>
    <span class="sub">__SUBTITLE__</span>
    <span class="spacer"></span>
    <button class="act" id="theme" type="button">theme</button>
    <button class="act" id="printme" type="button">print / save as PDF</button>
  </div>
  <nav class="tabs" role="tablist">
    <button type="button" role="tab" data-tab="steps" aria-selected="true">Steps</button>
    <button type="button" role="tab" data-tab="overview" aria-selected="false">Overview</button>
    <button type="button" role="tab" data-tab="timeline" aria-selected="false">Timeline</button>
    <button type="button" role="tab" data-tab="workflows" aria-selected="false">Workflows</button>
    <button type="button" role="tab" data-tab="skipped" aria-selected="false">Skipped &amp; filtered</button>
    <button type="button" role="tab" data-tab="issues" aria-selected="false">Issues</button>
    <button type="button" role="tab" data-tab="timing" aria-selected="false">Timing</button>
    <button type="button" role="tab" data-tab="log" aria-selected="false">Log</button>
  </nav>
</header>
<main>
  <section class="tab" role="tabpanel" data-tab="steps"></section>
  <section class="tab" role="tabpanel" data-tab="overview" hidden></section>
  <section class="tab" role="tabpanel" data-tab="timeline" hidden></section>
  <section class="tab" role="tabpanel" data-tab="workflows" hidden></section>
  <section class="tab" role="tabpanel" data-tab="skipped" hidden></section>
  <section class="tab" role="tabpanel" data-tab="issues" hidden></section>
  <section class="tab" role="tabpanel" data-tab="timing" hidden></section>
  <section class="tab" role="tabpanel" data-tab="log" hidden></section>
</main>
<script type="application/json" id="report-data">__REPORT_DATA__</script>
<script>__JS__</script>
</body>
</html>
"""


def render_html(model):
    """Return the whole report as one self-contained HTML document."""
    meta = model.get("meta") or {}
    subtitle_parts = [str(model.get("run_dir") or "")]
    for key in ("mode", "backend"):
        if meta.get(key):
            subtitle_parts.append("%s=%s" % (key, meta[key]))
    outcome = model.get("outcome") or {}
    if outcome.get("label"):
        subtitle_parts.append(str(outcome["label"]))
    if model.get("generated_at_ist"):
        subtitle_parts.append("generated " + str(model["generated_at_ist"]))

    from . import report as _report

    js = JS.replace("__GANTT_LANE_CAP__", str(_report.GANTT_LANE_CAP))
    return _fill(PAGE, {
        "__TITLE__": _escape("Run report - %s" % (model.get("run_dir") or "")),
        "__SUBTITLE__": _escape("  |  ".join(p for p in subtitle_parts if p)),
        "__CSS__": CSS,
        "__JS__": js,
        "__REPORT_DATA__": _embed(model),
    })
