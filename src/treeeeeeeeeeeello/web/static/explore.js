// Cluster explorer: a working surface for clusters, not just a picture.
//
//   cluster list (left)  →  focus one cluster  →  workbench (under the map):
//   its evidence, every member as a list (most typical first), keyboard
//   stepping through members with the card panel following, and actions
//   (save as a live or snapshot board, CSV, copy refs).
//
// Map colour rule (dataviz method): dots are neutral; only up to three ticked
// clusters take categorical slots 1–3 (validated for light and dark). The
// focused cluster is always ticked. The card being read is ringed.

(function () {
  "use strict";
  (window.shortcutSections = window.shortcutSections || []).push(["Explorer", [
    ["j / k", "next / previous card in the cluster (the panel follows)"], ["↓ / ↑", "the same"],
    ["Enter", "open the current card"], ["click a dot", "open its cluster and card"]]]);
  var form = document.getElementById("explore-controls");
  var canvas = document.getElementById("explore-map");
  var tip = document.getElementById("explore-tip");
  var statusEl = document.getElementById("explore-status");
  var tbody = document.getElementById("explore-clusters");
  var legend = document.getElementById("explore-legend");
  var wrap = document.querySelector(".explore-map-wrap");
  var bar = document.getElementById("explore-job");
  var wb = document.getElementById("workbench");
  var rowsEl = document.getElementById("wb-rows");
  var ctx = canvas.getContext("2d");
  var OUT = "(unclustered)";
  var R = 4, HIT = 9;                       // 8px markers; hover hit radius larger than the mark
  var data = null, request = 0, pending = null;
  var ticked = [];                          // clusters coloured on the map (≤ 3), in slot order
  var focus = null;                         // the cluster shown in the workbench
  var members = [];                         // its visible members, in table order
  var cursor = -1;                          // index in members of the card being read
  var hover = null;                         // point under the mouse or row

  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function slots() { return [css("--viz-1"), css("--viz-2"), css("--viz-3")]; }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function pct(x) { return Math.round(x * 100) + "%"; }

  function params() {
    var fd = new FormData(form), p = new URLSearchParams();
    // An empty "min samples" is a choice (= min size), not a missing value.
    fd.forEach(function (v, k) { if (v !== "" || k === "min_samples") p.append(k, v); });
    return p;
  }

  // ------------------------------------------------------------------ loading
  function busy(on, job, ahead) {
    wrap.classList.toggle("busy", on);
    bar.hidden = !on;
    if (!on) return;
    bar.firstElementChild.style.width = (job && job.percent != null ? job.percent : 100) + "%";
    bar.firstElementChild.classList.toggle("indeterminate", !job || job.percent == null);
    statusEl.classList.remove("error-text");
    statusEl.innerHTML = "";
    if (!job) { statusEl.textContent = "asking the server…"; return; }
    var a = el("a", null, jobLine(job, ahead)); a.href = "/jobs/" + job.id;
    statusEl.appendChild(a);
    if (job.status === "queued") statusEl.appendChild(document.createTextNode(" (jobs run one at a time)"));
  }

  // Changing a control cancels the map job it replaces, so jobs never pile up.
  function cancelPending(why) {
    if (pending && ["done", "failed", "cancelled"].indexOf(pending.status) < 0) {
      fetch("/jobs/" + pending.id + "/cancel?why=" + encodeURIComponent(why), { method: "POST" });
    }
    pending = null;
  }

  function load() {
    var mine = ++request, keepFocus = focus;
    cancelPending("superseded: the explorer's settings changed");
    busy(true, null);
    jobFetch("/explore/data.json?" + params().toString(), function (job, ahead) {
      if (mine !== request) return;
      pending = job; busy(true, job, ahead);
    }, function () { return mine === request; }).then(function (d) {
      if (mine !== request) return;
      pending = null; busy(false);
      data = d; ticked = []; hover = null;
      var clustered = d.points.filter(function (p) { return p.cluster !== OUT; }).length;
      statusEl.textContent = (d.subdocs ? d.points.length + " sub-documents from " + (d.cards - d.missing) + " cards" : d.points.length + " cards") +
        " · " + d.clusters.filter(function (c) { return !c.outliers; }).length + " clusters · " + (d.points.length - clustered) + " unclustered" +
        (d.missing ? " · " + d.missing + (d.can_embed ? " cards not embeddable" : " cards not embedded yet (read-only server)") : "");
      renderClusters();
      var again = keepFocus && d.clusters.some(function (c) { return c.name === keepFocus; });
      focusCluster(again ? keepFocus : (d.clusters[0] || {}).name);
    }).catch(function (e) {
      if (mine !== request || e.message === "superseded") return;
      busy(false);
      statusEl.classList.add("error-text");
      statusEl.textContent = "Could not load the map: " + e.message;
      data = null; ticked = []; focus = null; tbody.innerHTML = ""; wb.hidden = true;
      legend.textContent = "No map: the request above failed."; draw();
    });
  }

  // ------------------------------------------------------------ cluster list
  function renderClusters() {
    tbody.innerHTML = "";
    var filter = document.getElementById("cluster-filter").value.toLowerCase();
    data.clusters.forEach(function (c) {
      if (filter && c.name.toLowerCase().indexOf(filter) < 0) return;
      var tr = el("tr", "explore-row" + (c.outliers ? " outliers" : ""));
      tr.dataset.name = c.name; tr.tabIndex = 0;
      var tick = el("input"); tick.type = "checkbox"; tick.title = "Colour this cluster on the map";
      tick.addEventListener("click", function (e) { e.stopPropagation(); toggleTick(c.name); });
      var tdTick = el("td"); tdTick.appendChild(tick); tdTick.appendChild(el("span", "swatch"));
      tr.appendChild(tdTick);
      tr.appendChild(el("td", "cname", c.name));
      tr.appendChild(el("td", "num", c.size));
      var coh = el("td", "num muted", c.cohesion != null ? c.cohesion.toFixed(2) : "—");
      tr.appendChild(coh);
      var from = el("td", "muted", c.boards && c.boards[0] ? pct(c.boards[0].share) + " " + c.boards[0].name : "");
      if (c.boards) from.title = c.boards.map(function (b) { return pct(b.share) + " " + b.name; }).join("\n");
      tr.appendChild(from);
      tr.addEventListener("click", function () { focusCluster(c.name); });
      tr.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); focusCluster(c.name); }
        if (e.key === "ArrowDown" && tr.nextElementSibling) { e.preventDefault(); tr.nextElementSibling.focus(); }
        if (e.key === "ArrowUp" && tr.previousElementSibling) { e.preventDefault(); tr.previousElementSibling.focus(); }
      });
      tbody.appendChild(tr);
    });
    document.getElementById("explore-count").textContent = data.clusters.length;
    paintClusters();
  }

  function toggleTick(name) {
    var i = ticked.indexOf(name);
    if (i >= 0) { if (name !== focus) ticked.splice(i, 1); }
    else {
      if (ticked.length >= 3) {  // colour-safe limit: drop the oldest that is not focused
        var drop = ticked.findIndex(function (n) { return n !== focus; });
        ticked.splice(drop, 1);
      }
      ticked.push(name);
    }
    paintClusters(); draw();
  }

  function paintClusters() {
    var colours = slots();
    tbody.querySelectorAll("tr").forEach(function (tr) {
      var i = ticked.indexOf(tr.dataset.name);
      tr.classList.toggle("focused", tr.dataset.name === focus);
      tr.querySelector("input").checked = i >= 0;
      tr.querySelector(".swatch").style.background = i >= 0 ? colours[i] : "transparent";
    });
    legend.innerHTML = "";
    ticked.forEach(function (name, i) {
      var item = el("span", "legend-item"), sw = el("span", "swatch");
      sw.style.background = colours[i]; item.appendChild(sw); item.appendChild(document.createTextNode(name + (name === focus ? " (in the workbench)" : "")));
      legend.appendChild(item);
    });
    if (!ticked.length) legend.textContent = "Pick a cluster on the left.";
  }

  // ----------------------------------------------------------------- workbench
  function focusCluster(name) {
    if (!data || name == null) return;
    focus = name;
    if (ticked.indexOf(name) < 0) toggleTick(name); else { paintClusters(); draw(); }
    var c = data.clusters.find(function (x) { return x.name === name; });
    wb.hidden = false;
    document.getElementById("wb-title").textContent = name;
    renderFacts(c);
    var defaultName = ((c.outliers ? "Unclustered" : "Topics") + " · " + form.elements.profile.value + " · " +
                       form.elements.template.value).replace(/\//g, " ");  // board names cannot contain "/"
    var nameInput = document.getElementById("wb-board-name");
    if (nameInput) nameInput.value = defaultName;
    document.getElementById("wb-filter").value = "";
    cursor = -1;
    renderMembers();
  }

  function renderFacts(c) {
    var facts = document.getElementById("wb-facts"), box = document.getElementById("wb-explain");
    facts.textContent = c.size + " " + (data.subdocs ? "sub-documents" : "cards") +
      (c.cohesion != null ? " · cohesion " + c.cohesion.toFixed(2) + " (mean cosine to the centre)" : "") +
      " · spans " + c.distinct_lists + " lists";
    box.innerHTML = "";
    function line(label, node) { var p = el("div"); p.appendChild(el("b", null, label + " ")); p.appendChild(node); box.appendChild(p); }
    var terms = el("span", null, (c.terms || []).map(function (t) { return t[0] + " " + pct(t[1]); }).join(" · ") || "—");
    terms.title = "Distinctive words with the share of this cluster's cards containing each (the name uses the first three)";
    line("terms", terms);
    var where = el("span");
    (c.lists || []).forEach(function (l, i) {
      if (i) where.appendChild(document.createTextNode(" · "));
      var p = data.points.find(function (q) { return q.list_id === l.id; }) || {};
      var a = el(p.board_id ? "a" : "span", null, pct(l.share) + " " + l.name + (p.board ? " (" + p.board + ")" : ""));
      if (p.board_id) a.href = "/b/" + p.board_id + "#list=" + l.id;
      where.appendChild(a);
    });
    line("from", where);
  }

  function visibleMembers() {
    var q = document.getElementById("wb-filter").value.toLowerCase(), sort = document.getElementById("wb-sort").value;
    var list = data.points.filter(function (p) {
      return p.cluster === focus && (!q || (p.name + " " + (p.snippet || "") + " " + p.board + " " + p.list + " " + (p.excerpt || "")).toLowerCase().indexOf(q) >= 0);
    });
    var by = {
      typical: function (a, b) { return (b.similarity || 0) - (a.similarity || 0); },
      title: function (a, b) { return (a.name || "").localeCompare(b.name || ""); },
      board: function (a, b) { return (a.board + a.list).localeCompare(b.board + b.list) || (b.similarity || 0) - (a.similarity || 0); },
      list: function (a, b) { return (a.list || "").localeCompare(b.list || "") || (b.similarity || 0) - (a.similarity || 0); },
    };
    return list.sort(by[sort] || by.typical);
  }

  function renderMembers() {
    members = visibleMembers();
    var total = data.points.filter(function (p) { return p.cluster === focus; }).length;
    document.getElementById("wb-count").textContent = members.length === total ? total + " cards" : members.length + " of " + total;
    rowsEl.innerHTML = "";
    var frag = document.createDocumentFragment();
    members.forEach(function (p, i) {
      var tr = el("tr", "wb-row"); tr.dataset.i = i; tr.dataset.card = p.id;
      tr.appendChild(el("td", "num muted", i + 1));
      var card = el("td", "wb-card");
      card.appendChild(el("div", "wb-name", p.name + (p.unit ? " — " + p.kind + (p.chunk !== "1/1" ? " " + p.chunk : "") : "")));
      var snip = p.excerpt || p.snippet;
      if (snip) card.appendChild(el("div", "muted wb-snippet", snip));
      tr.appendChild(card);
      var where = el("td"); where.appendChild(crumbs(p, false)); tr.appendChild(where);
      var typ = el("td", "num");
      if (p.similarity != null) {
        var b = el("span", "typ-bar"); b.style.width = Math.max(4, Math.round((p.similarity - 0.4) / 0.6 * 60)) + "px";
        typ.appendChild(b); typ.appendChild(document.createTextNode(" " + p.similarity.toFixed(2)));
      } else typ.textContent = "—";
      tr.appendChild(typ);
      tr.appendChild(el("td", "muted nowrap", p.ref || ""));
      tr.addEventListener("click", function (e) { if (e.target.closest("a")) return; openAt(i); });
      tr.addEventListener("mouseenter", function () { hover = p; draw(); });
      tr.addEventListener("mouseleave", function () { hover = null; draw(); });
      frag.appendChild(tr);
    });
    rowsEl.appendChild(frag);
    if (!members.length) rowsEl.appendChild(el("tr", "muted")).appendChild(el("td", null, "No cards match."));
    markCursor();
    if (window.Bulk) { Bulk.attach(rowsEl.closest("table")); Bulk.refresh(rowsEl.closest("table")); }
  }

  // Open member i in the card panel, ring it on the map, keep its row in view.
  function openAt(i) {
    if (i < 0 || i >= members.length) return;
    cursor = i;
    htmx.ajax("GET", "/c/" + members[i].id, { target: "#panel", swap: "innerHTML" });
    markCursor();
    draw();
  }

  function markCursor() {
    rowsEl.querySelectorAll("tr.current").forEach(function (tr) { tr.classList.remove("current"); });
    var tr = rowsEl.querySelector('tr[data-i="' + cursor + '"]');
    if (tr) { tr.classList.add("current"); tr.scrollIntoView({ block: "nearest" }); }
  }

  // Keyboard: ↑/↓ or j/k step through the focused cluster's cards (panel follows).
  document.addEventListener("keydown", function (e) {
    if (!data || wb.hidden || e.metaKey || e.ctrlKey || e.altKey) return;
    var t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    if (t && t.closest && t.closest("#panel")) return;  // typing/reading in the panel
    if (e.key === "ArrowDown" || e.key === "j") { e.preventDefault(); openAt(Math.min(cursor + 1, members.length - 1)); }
    else if (e.key === "ArrowUp" || e.key === "k") { e.preventDefault(); openAt(Math.max(cursor - 1, 0)); }
    else if (e.key === "Enter" && cursor >= 0) { e.preventDefault(); openAt(cursor); }
  });

  document.getElementById("wb-filter").addEventListener("input", function () { cursor = -1; renderMembers(); });
  document.getElementById("wb-sort").addEventListener("change", function () { cursor = -1; renderMembers(); });
  document.getElementById("cluster-filter").addEventListener("input", renderClusters);

  // --------------------------------------------------------------- actions
  function actionStatus(text, error) {
    var s = document.getElementById("wb-action-status");
    s.textContent = text; s.classList.toggle("error-text", !!error);
  }

  document.getElementById("wb-csv").addEventListener("click", function () {
    var head = ["cluster", "typical", "ref", "title", "board", "list", "workspace", "link"];
    var q = function (v) { v = v == null ? "" : String(v); return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; };
    var lines = [head.join(",")].concat(members.map(function (p) {
      return [p.cluster, p.similarity, p.ref, p.name, p.board, p.list, p.workspace,
              location.origin + "/b/" + p.board_id + "#card=" + p.id].map(q).join(",");
    }));
    var blob = new Blob([lines.join("\n") + "\n"], { type: "text/csv" });
    var a = el("a"); a.href = URL.createObjectURL(blob);
    a.download = (focus || "cluster").replace(/[^\w.-]+/g, "_").slice(0, 60) + ".csv";
    document.body.appendChild(a); a.click(); a.remove();
    actionStatus("Downloaded " + members.length + " rows" + (members.length ? "" : " (the filter hides everything)") + ".");
  });

  document.getElementById("wb-copy").addEventListener("click", function () {
    var refs = members.map(function (p) { return p.ref || p.id; }).join("\n");
    navigator.clipboard.writeText(refs).then(function () { actionStatus("Copied " + members.length + " refs."); },
      function () { actionStatus("The browser blocked clipboard access.", true); });
  });

  function saveBoard(mode) {
    var name = document.getElementById("wb-board-name").value.trim();
    if (!name) { actionStatus("Give the board a name.", true); return; }
    var p = params(), body = new URLSearchParams({ mode: mode, name: name });
    actionStatus(mode === "live" ? "saving the live board…" : "saving the snapshot…");
    fetch("/explore/board?" + p.toString(), { method: "POST", body: body }).then(function (r) {
      return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || r.statusText); return j; });
    }).then(function (j) {
      actionStatus("Saved " + j.mode + " board “" + j.name + "”; opening it (it builds in the background)…");
      location.href = j.redirect;
    }).catch(function (e) { actionStatus("Could not save: " + e.message, true); });
  }
  var live = document.getElementById("wb-save-live"), snap = document.getElementById("wb-save-snapshot");
  if (live) live.addEventListener("click", function () { saveBoard("live"); });
  if (snap) snap.addEventListener("click", function () {
    var nameInput = document.getElementById("wb-board-name");
    if (/^Topics · /.test(nameInput.value)) nameInput.value = nameInput.value.replace(/^Topics/, "Snapshot") + " · " + new Date().toISOString().slice(0, 16).replace("T", " ");
    saveBoard("snapshot");
  });

  // ---------------------------------------------------------------------- map
  var view = null;
  function layout() {
    var rect = canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(rect.width * dpr); canvas.height = Math.round(rect.height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (!data || !data.points.length) { view = null; return; }
    var xs = data.points.map(function (p) { return p.x; }), ys = data.points.map(function (p) { return p.y; });
    var minX = Math.min.apply(null, xs), maxX = Math.max.apply(null, xs), minY = Math.min.apply(null, ys), maxY = Math.max.apply(null, ys);
    var pad = 16, w = rect.width - 2 * pad, h = rect.height - 2 * pad;
    var s = Math.min(w / ((maxX - minX) || 1), h / ((maxY - minY) || 1));
    view = { sx: function (x) { return pad + (x - minX) * s + (w - (maxX - minX) * s) / 2; },
             sy: function (y) { return pad + (maxY - y) * s + (h - (maxY - minY) * s) / 2; } };
  }

  function ring(p, r, colour) {
    ctx.beginPath(); ctx.arc(view.sx(p.x), view.sy(p.y), r, 0, 2 * Math.PI);
    ctx.lineWidth = 2; ctx.strokeStyle = colour; ctx.stroke();
  }

  function draw() {
    layout();
    var rect = canvas.getBoundingClientRect();
    ctx.clearRect(0, 0, rect.width, rect.height);
    if (!view) return;
    var colours = slots(), surface = css("--surface"), muted = css("--viz-muted"), faint = css("--viz-faint");
    data.points.forEach(function (p) {  // unticked first, recessive
      if (ticked.indexOf(p.cluster) >= 0) return;
      ctx.beginPath(); ctx.arc(view.sx(p.x), view.sy(p.y), R, 0, 2 * Math.PI);
      ctx.fillStyle = p.cluster === OUT || ticked.length ? faint : muted; ctx.fill();
    });
    data.points.forEach(function (p) {  // ticked on top, with a 2px surface ring
      var i = ticked.indexOf(p.cluster);
      if (i < 0) return;
      ctx.beginPath(); ctx.arc(view.sx(p.x), view.sy(p.y), R, 0, 2 * Math.PI);
      ctx.fillStyle = colours[i]; ctx.lineWidth = 2; ctx.strokeStyle = surface; ctx.stroke(); ctx.fill();
    });
    if (cursor >= 0 && members[cursor]) ring(members[cursor], R + 4, css("--text"));
    if (hover) ring(hover, R + 3, css("--text"));
  }

  function nearest(evt) {
    if (!view) return null;
    var rect = canvas.getBoundingClientRect(), mx = evt.clientX - rect.left, my = evt.clientY - rect.top, best = null, bd = HIT * HIT;
    data.points.forEach(function (p) {
      var dx = view.sx(p.x) - mx, dy = view.sy(p.y) - my, d = dx * dx + dy * dy;
      if (d < bd) { bd = d; best = p; }
    });
    return best;
  }

  canvas.addEventListener("mousemove", function (evt) {
    var p = nearest(evt);
    if (p !== hover) { hover = p; draw(); }
    if (!p) { tip.hidden = true; canvas.style.cursor = "default"; return; }
    canvas.style.cursor = "pointer";
    tip.innerHTML = "";
    tip.appendChild(el("b", null, p.name));
    tip.appendChild(el("div", "muted", p.board + " › " + p.list));
    tip.appendChild(el("div", null, "cluster: " + p.cluster + (p.unit ? " · " + p.kind + " chunk " + p.chunk : "") + " · click to open it in the workbench"));
    if (p.excerpt || p.snippet) tip.appendChild(el("div", "tip-excerpt", p.excerpt || p.snippet));
    var rect = canvas.getBoundingClientRect();
    tip.style.left = Math.min(evt.clientX - rect.left + 14, rect.width - 280) + "px";
    tip.style.top = (evt.clientY - rect.top + 14) + "px";
    tip.hidden = false;
  });
  canvas.addEventListener("mouseleave", function () { hover = null; tip.hidden = true; draw(); });
  // Clicking a dot focuses its cluster in the workbench and opens that card.
  canvas.addEventListener("click", function (evt) {
    var p = nearest(evt);
    if (!p) { if (window.closePanel) window.closePanel(); return; }
    if (focus !== p.cluster) focusCluster(p.cluster);
    var i = members.indexOf(p);
    if (i < 0) { document.getElementById("wb-filter").value = ""; renderMembers(); i = members.indexOf(p); }
    openAt(i);
  });

  // The view lives in the URL: /explore?profile=…&template=…&min_cluster_size=… restores it
  // (boards saved from here link back this way), and every change updates the URL.
  (function applyUrl() {
    var q = new URLSearchParams(location.search);
    q.forEach(function (v, k) {
      var f = form.elements[k];
      if (!f) return;
      if (f.tagName === "SELECT" && !Array.prototype.some.call(f.options, function (o) { return o.value === v; })) {
        f.appendChild(new Option(v, v));  // keep an explicit value even if not in the default list
      }
      f.value = v;
    });
  })();
  form.addEventListener("change", function () {
    history.replaceState(null, "", location.pathname + "?" + params().toString() + location.hash);
    load();
  });
  window.addEventListener("resize", draw);
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () { paintClusters(); draw(); });

  // -------------------------------------------------------- model comparison
  function escapeHtml(s) { var d = el("div"); d.textContent = s; return d.innerHTML; }
  document.getElementById("explore-compare-run").addEventListener("click", function () {
    var out = document.getElementById("explore-compare"), p = params();
    p.delete("profile"); p.delete("projection");
    out.classList.remove("error-text");
    out.textContent = "asking the server…";
    jobFetch("/explore/compare.json?" + p.toString(), function (job, ahead) {
      out.innerHTML = "";
      var a = el("a", null, jobLine(job, ahead)); a.href = "/jobs/" + job.id; out.appendChild(a);
    }).then(function (d) {
      var html = "<p>" + d.common_cards + " cards clustered by every model.</p><table class='grid'><tr><th></th>";
      d.profiles.forEach(function (n) { html += "<th>" + escapeHtml(n) + "</th>"; });
      html += "</tr>";
      d.ari.forEach(function (row, i) {
        html += "<tr><th>" + escapeHtml(d.profiles[i]) + "</th>";
        row.forEach(function (v) { html += "<td>" + (v === null ? "—" : v.toFixed(3)) + "</td>"; });
        html += "</tr>";
      });
      html += "</table><table class='grid'><tr><th>model</th><th>clusters</th><th>unclustered</th><th>cards</th><th>not embeddable</th></tr>";
      d.summary.forEach(function (s) {
        html += "<tr><td>" + escapeHtml(s.profile) + "</td><td>" + s.clusters + "</td><td>" + s.outliers + "</td><td>" + s.cards + "</td><td>" + s.missing + "</td></tr>";
      });
      out.innerHTML = html + "</table>";
    }).catch(function (e) { out.classList.add("error-text"); out.textContent = "Comparison failed: " + e.message; });
  });

  load();
})();
