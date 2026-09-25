// Report pages: the activity chart (hover for the breakdown, click a column for its
// cards) and card lists you can read like the explorer workbench: click a row or
// step with ↑/↓ or j/k and the card panel follows; filter, sort, copy refs.
(function () {
  var SVG = "http://www.w3.org/2000/svg";
  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function svg(tag, attrs) {
    var e = document.createElementNS(SVG, tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    return e;
  }
  function openCard(id) { htmx.ajax("GET", "/c/" + id, { target: "#panel", swap: "innerHTML" }); }
  if (document.getElementById("rc-table")) {
    (window.shortcutSections = window.shortcutSections || []).push(["Card list", [
      ["j / k", "next / previous card (the panel follows)"], ["↓ / ↑", "the same"],
      ["click a column header", "sort by it (again: reverse)"]]]);
  }

  // Clicking a card name opens the panel here instead of leaving the report.
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("a.open-card");
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    var row = a.closest("tr[data-card]");
    if (row && list) list.select(row); else openCard(a.dataset.card);
  });

  // ------------------------------------------------------------ activity chart
  var box = document.getElementById("activity-chart");
  var dataEl = document.getElementById("activity-data");
  if (box && dataEl) {
    var d = JSON.parse(dataEl.textContent);
    var tip = document.createElement("div");
    tip.className = "chart-tip";
    tip.hidden = true;
    box.appendChild(tip);
    var scopeQuery = new URLSearchParams(d.scope).toString();

    var niceMax = function (v) {
      // Round up to a whole step of the leading digit (517 → 600, 289 → 300), with an even
      // count of steps so the midline lands on a round number too.
      if (v <= 4) return 4;
      var p = Math.pow(10, Math.floor(Math.log10(v)));
      var steps = Math.ceil(v / p);
      if (steps % 2) { if (steps === 1 && p >= 10) { p /= 10; steps = Math.ceil(v / p); steps += steps % 2; } else steps += 1; }
      return steps * p;
    };

    var draw = function () {
      box.querySelectorAll("svg").forEach(function (s) { s.remove(); });
      var periods = d.periods;
      if (!periods.length) { box.textContent = "No activity recorded."; return; }
      var W = box.clientWidth || 800, H = 220, L = 40, R = 8, T = 10, B = 26;
      var max = niceMax(Math.max.apply(null, periods.map(function (p) { return p.cards_active; })));
      var step = (W - L - R) / periods.length;
      var gap = step > 6 ? 2 : step > 3 ? 1 : 0;  // 2px surface gap between columns when there is room
      var y = function (v) { return T + (H - T - B) * (1 - v / max); };
      var s = svg("svg", { width: W, height: H, viewBox: "0 0 " + W + " " + H });
      [0, max / 2, max].forEach(function (v) {
        s.appendChild(svg("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: css("--viz-faint"), "stroke-width": 1 }));
        var t = svg("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end", class: "axis" });
        t.textContent = Math.round(v);
        s.appendChild(t);
      });
      var lastLabel = -Infinity;
      periods.forEach(function (p, i) {
        var x = L + i * step;
        var h = y(0) - y(p.cards_active);
        if (p.cards_active) {
          var w = Math.max(1, step - gap), r = Math.min(4, w / 2, h);
          // Rounded data-end, square at the baseline.
          s.appendChild(svg("path", {
            d: "M" + x + "," + y(0) + "V" + (y(0) - h + r) + "q0,-" + r + " " + r + ",-" + r + "H" + (x + w - r) +
               "q" + r + ",0 " + r + "," + r + "V" + y(0) + "Z",
            fill: css("--viz-1"), class: "col", "data-i": i }));
        }
        // Labels: every year (January for months), spaced so they never collide.
        var isYear = d.grain === "year" || p.period.endsWith("-01");
        if (isYear && x - lastLabel > 34) {
          var t = svg("text", { x: x + step / 2, y: H - 8, "text-anchor": "middle", class: "axis" });
          t.textContent = p.period.slice(0, 4);
          s.appendChild(t);
          lastLabel = x;
        }
        // Hit target: the whole column height, wider than the mark.
        s.appendChild(svg("rect", { x: x, y: T, width: Math.max(step, 1), height: H - T - B, fill: "transparent",
                                     class: "hit", "data-i": i }));
      });
      s.appendChild(svg("line", { x1: L, x2: W - R, y1: y(0), y2: y(0), stroke: css("--viz-muted"), "stroke-width": 1 }));
      box.insertBefore(s, tip);
    };

    var show = function (i, evt) {
      var p = d.periods[i];
      var kinds = Object.keys(p.kinds).filter(function (k) { return p.kinds[k]; })
        .map(function (k) { return p.kinds[k] + " " + k; }).join(", ");
      tip.innerHTML = "";
      var b = document.createElement("b"); b.textContent = p.period; tip.appendChild(b);
      [p.cards_active + " cards active", p.created + " created", kinds ? "actions: " + kinds : "no actions",
       p.cards_active ? "click to list them" : ""].forEach(function (line) {
        if (!line) return;
        var div = document.createElement("div"); div.textContent = line; tip.appendChild(div);
      });
      tip.hidden = false;
      var rect = box.getBoundingClientRect();
      var x = evt.clientX - rect.left, maxX = rect.width - tip.offsetWidth - 4;
      tip.style.left = Math.max(0, Math.min(x + 12, maxX)) + "px";
      tip.style.top = "8px";
      box.querySelectorAll("path.col").forEach(function (c) { c.style.opacity = c.dataset.i == i ? 1 : 0.55; });
    };
    var hide = function () {
      tip.hidden = true;
      box.querySelectorAll("path.col").forEach(function (c) { c.style.opacity = 1; });
    };

    box.addEventListener("mousemove", function (e) {
      var hit = e.target.closest && e.target.closest("rect.hit");
      if (hit) show(+hit.dataset.i, e); else hide();
    });
    box.addEventListener("mouseleave", hide);
    box.addEventListener("click", function (e) {
      var hit = e.target.closest && e.target.closest("rect.hit");
      if (!hit) return;
      var p = d.periods[+hit.dataset.i];
      if (!p.cards_active) return;
      location.href = "/report/cards?metric=" + encodeURIComponent("activity:" + p.period) + (scopeQuery ? "&" + scopeQuery : "");
    });
    var pending;
    window.addEventListener("resize", function () { clearTimeout(pending); pending = setTimeout(draw, 100); });
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", draw);
    draw();
  }

  // ------------------------------------------------------------ card lists
  var table = document.getElementById("rc-table");
  var list = null;
  if (table) {
    var body = table.tBodies[0];
    var cursor = null;
    var visible = function () { return Array.from(body.rows).filter(function (r) { return !r.hidden; }); };
    list = {
      select: function (row) {
        if (cursor) cursor.classList.remove("current");
        cursor = row;
        row.classList.add("current");
        row.scrollIntoView({ block: "nearest" });
        openCard(row.dataset.card);
      },
    };
    body.addEventListener("click", function (e) {
      if (e.target.closest("a:not(.open-card)")) return;  // crumbs links navigate
      var row = e.target.closest("tr[data-card]");
      if (row && !e.target.closest("a")) list.select(row);
    });
    document.addEventListener("keydown", function (e) {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      var t = e.target;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      if (t && t.closest && t.closest("#panel")) return;
      var rows = visible(), i = cursor ? rows.indexOf(cursor) : -1;
      if (e.key === "ArrowDown" || e.key === "j") { e.preventDefault(); if (rows.length) list.select(rows[Math.min(i + 1, rows.length - 1)]); }
      else if (e.key === "ArrowUp" || e.key === "k") { e.preventDefault(); if (rows.length) list.select(rows[Math.max(i - 1, 0)]); }
    });

    var status = document.getElementById("rc-status");
    document.getElementById("rc-filter").addEventListener("input", function (e) {
      var needle = e.target.value.trim().toLowerCase();
      var shown = 0;
      Array.from(body.rows).forEach(function (r) {
        r.hidden = !!needle && (r.dataset.name + " " + r.dataset.where).toLowerCase().indexOf(needle) < 0;
        if (!r.hidden) shown++;
      });
      status.textContent = needle ? shown + " of " + body.rows.length + " shown" : "";
    });

    var sortKey = null, asc = true;
    table.tHead.addEventListener("click", function (e) {
      var th = e.target.closest("th[data-sort]");
      if (!th) return;
      var key = th.dataset.sort;
      asc = key === sortKey ? !asc : key === "name" || key === "where";
      sortKey = key;
      var rows = Array.from(body.rows);
      rows.sort(function (a, b) {
        var x = a.dataset[key] || "", y = b.dataset[key] || "";
        var c = key === "items" ? (+x) - (+y) : x.localeCompare(y);
        return asc ? c : -c;
      });
      rows.forEach(function (r) { body.appendChild(r); });
      table.tHead.querySelectorAll("th").forEach(function (h) { h.removeAttribute("aria-sort"); });
      th.setAttribute("aria-sort", asc ? "ascending" : "descending");
    });

    document.getElementById("rc-copy").addEventListener("click", function () {
      var refs = visible().map(function (r) { return r.dataset.ref; });
      navigator.clipboard.writeText(refs.join("\n")).then(
        function () { status.textContent = "Copied " + refs.length + " refs."; },
        function () { status.textContent = "The browser blocked clipboard access."; });
    });
  }
})();
