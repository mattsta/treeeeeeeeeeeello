// Cluster explorer: canvas scatter of card embeddings (projected server-side).
// Colour rule (dataviz method): points are neutral by default; only up to three
// selected clusters take categorical slots 1–3, the only slots that stay
// distinguishable across all pairs (validated for light and dark surfaces).
// Identity never relies on colour alone: the cluster table is the legend/index.

(function () {
  "use strict";
  var form = document.getElementById("explore-controls");
  var canvas = document.getElementById("explore-map");
  var tip = document.getElementById("explore-tip");
  var statusEl = document.getElementById("explore-status");
  var tbody = document.getElementById("explore-clusters");
  var legend = document.getElementById("explore-legend");
  var membersEl = document.getElementById("explore-members");
  var membersTitle = document.getElementById("explore-members-title");
  var wrap = document.querySelector(".explore-map-wrap");
  var bar = document.getElementById("explore-job");
  var ctx = canvas.getContext("2d");
  var data = null, selected = [], hover = null, request = 0;
  var R = 4;          // marker radius → 8px markers
  var HIT = 9;        // hover hit radius, larger than the mark

  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function slots() { return [css("--viz-1"), css("--viz-2"), css("--viz-3")]; }

  function params() {
    var fd = new FormData(form), p = new URLSearchParams();
    fd.forEach(function (v, k) { if (v !== "") p.append(k, v); });
    return p;
  }

  function busy(on, job, ahead) {
    wrap.classList.toggle("busy", on);
    bar.hidden = !on;
    if (!on) return;
    bar.firstElementChild.style.width = (job && job.percent != null ? job.percent : 100) + "%";
    bar.firstElementChild.classList.toggle("indeterminate", !job || job.percent == null);
    statusEl.classList.remove("error-text");
    statusEl.innerHTML = "";
    if (!job) { statusEl.textContent = "asking the server…"; return; }
    var a = document.createElement("a");
    a.href = "/jobs/" + job.id; a.textContent = jobLine(job, ahead);
    statusEl.appendChild(a);
    if (job.status === "queued") statusEl.appendChild(document.createTextNode(" (jobs run one at a time)"));
  }

  // The map job this page is waiting for. Changing a control cancels it (a queued
  // job is dropped, a running one stops at its next step), so jobs never pile up.
  var pending = null;
  function cancelPending(why) {
    if (pending && pending.status !== "done" && pending.status !== "failed" && pending.status !== "cancelled") {
      fetch("/jobs/" + pending.id + "/cancel?why=" + encodeURIComponent(why), { method: "POST" });
    }
    pending = null;
  }

  function load() {
    var mine = ++request;
    var p = params();
    cancelPending("superseded: the explorer's settings changed");
    busy(true, null);
    jobFetch("/explore/data.json?" + p.toString(), function (job, ahead) {
      if (mine !== request) return;
      pending = job;
      busy(true, job, ahead);
    }, function () { return mine === request; }).then(function (d) {
      if (mine !== request) return;
      pending = null;
      busy(false);
      data = d; selected = []; hover = null;
      var clustered = d.points.filter(function (pt) { return pt.cluster !== "(unclustered)"; }).length;
      statusEl.textContent = (d.subdocs ? d.points.length + " sub-documents from " + (d.cards - d.missing) + " cards mapped · " : d.points.length + " cards mapped · ") + (d.clusters.filter(function (c) { return !c.outliers; }).length) +
        " clusters · " + (d.points.length - clustered) + " unclustered" + (d.missing ? " · " + d.missing + (d.can_embed ? " cards not embeddable (longer than the model context; never truncated)" : " cards not embedded yet (read-only server: run `treeeeeeeeeeeello embed cards --purpose clustering --template " + d.params.template + " --profile " + d.params.profile + "` first)") : "");
      renderTable(); draw(); renderMembers();
    }).catch(function (e) {
      if (mine !== request || e.message === "superseded") return;
      busy(false);
      statusEl.classList.add("error-text");
      statusEl.textContent = "Could not load the map: " + e.message;
      data = null; selected = []; tbody.innerHTML = ""; membersEl.innerHTML = "";
      document.getElementById("explore-explain").innerHTML = ""; paintLegendEmpty(); draw();
    });
  }

  function paintLegendEmpty() { legend.textContent = "No map: the request above failed."; }

  function renderTable() {
    tbody.innerHTML = "";
    data.clusters.forEach(function (c) {
      var tr = document.createElement("tr");
      tr.className = "explore-row" + (c.outliers ? " outliers" : "");
      tr.innerHTML = '<td><span class="swatch"></span></td><td></td><td></td><td class="muted"></td>';
      tr.children[1].textContent = c.name;
      tr.children[2].textContent = c.size;
      if (c.boards && c.boards[0]) {
        tr.children[3].textContent = Math.round(c.boards[0].share * 100) + "% " + c.boards[0].name;
        tr.children[3].title = c.boards.map(function (b) { return Math.round(b.share * 100) + "% " + b.name; }).join("\n");
      }
      tr.tabIndex = 0;
      tr.addEventListener("click", function () { toggle(c.name); });
      tr.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(c.name); } });
      tr.dataset.name = c.name;
      tbody.appendChild(tr);
    });
    document.getElementById("explore-count").textContent = data.clusters.length;
    paintTable();
  }

  function toggle(name) {
    var i = selected.indexOf(name);
    if (i >= 0) selected.splice(i, 1);
    else if (selected.length < 3) selected.push(name);
    else { statusEl.textContent = "Up to three clusters can be highlighted at once (the palette's colour-safe limit). Deselect one first."; return; }
    paintTable(); draw(); renderMembers();
  }

  function paintTable() {
    var colours = slots();
    tbody.querySelectorAll("tr").forEach(function (tr) {
      var i = selected.indexOf(tr.dataset.name);
      tr.classList.toggle("on", i >= 0);
      tr.querySelector(".swatch").style.background = i >= 0 ? colours[i] : "transparent";
    });
    legend.innerHTML = selected.map(function (name, i) {
      return '<span class="legend-item"><span class="swatch" style="background:' + colours[i] + '"></span>' + escapeHtml(name) + "</span>";
    }).join("") || '<span class="muted">No cluster highlighted: select up to three in the list.</span>';
  }

  // Why each selected cluster is what it is: the evidence behind its name.
  function renderExplain() {
    var box = document.getElementById("explore-explain"), colours = slots();
    box.innerHTML = "";
    data.clusters.filter(function (c) { return selected.indexOf(c.name) >= 0; }).forEach(function (c) {
      var sec = document.createElement("section");
      sec.className = "cluster-explain";
      sec.style.borderLeftColor = colours[selected.indexOf(c.name)];
      function line(label, node) {
        var p = document.createElement("div"), b = document.createElement("b");
        b.textContent = label + " "; p.appendChild(b); p.appendChild(node); sec.appendChild(p);
      }
      var h = document.createElement("div"); h.className = "explain-head";
      h.textContent = c.name + " · " + c.size + (c.cohesion != null ? " · cohesion " + c.cohesion : "");
      h.title = "cohesion: mean cosine similarity of members to the cluster centre, in the model's own space";
      sec.appendChild(h);
      var terms = document.createElement("span");
      terms.textContent = (c.terms || []).map(function (t) { return t[0] + " " + Math.round(t[1] * 100) + "%"; }).join(" · ") || "—";
      terms.title = "Most distinctive words, with the share of this cluster's cards that contain each (the name uses the first three)";
      line("terms", terms);
      var where = document.createElement("span");
      (c.lists || []).forEach(function (l, i) {
        if (i) where.appendChild(document.createTextNode(" · "));
        var bid = (data.points.find(function (p) { return p.list_id === l.id; }) || {}).board_id;
        var a = document.createElement(bid ? "a" : "span");
        if (bid) a.href = "/b/" + bid + "#list=" + l.id;
        a.textContent = Math.round(l.share * 100) + "% " + l.name;
        where.appendChild(a);
      });
      where.appendChild(document.createTextNode(" (" + c.distinct_lists + " lists; boards: " +
        (c.boards || []).map(function (b) { return Math.round(b.share * 100) + "% " + b.name; }).join(", ") + ")"));
      line("from", where);
      if (c.exemplars) {
        var ex = document.createElement("span");
        c.exemplars.forEach(function (e, i) {
          if (i) ex.appendChild(document.createTextNode(" · "));
          var a = document.createElement("a"); a.href = "/b/" + e.board_id + "#card=" + e.id;
          a.textContent = e.name; a.title = "cosine " + e.similarity + " to the cluster centre";
          ex.appendChild(a);
        });
        line("typical", ex);
      }
      box.appendChild(sec);
    });
  }

  function renderMembers() {
    renderExplain();
    membersEl.innerHTML = "";
    membersTitle.hidden = !selected.length;
    data.points.filter(function (p) { return selected.indexOf(p.cluster) >= 0; }).slice(0, 300).forEach(function (p) {
      var li = document.createElement("li");
      var a = document.createElement("a");
      a.href = "/b/" + p.board_id + "#card=" + p.id; a.textContent = p.name + (p.unit ? " — " + p.kind + (p.chunk !== "1/1" ? " " + p.chunk : "") : "");
      li.appendChild(a);
      li.appendChild(document.createTextNode(" · "));
      li.appendChild(crumbs(p, false));
      membersEl.appendChild(li);
    });
  }

  function escapeHtml(s) { var d = document.createElement("div"); d.textContent = s; return d.innerHTML; }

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
             sy: function (y) { return pad + (maxY - y) * s + (h - (maxY - minY) * s) / 2; }, w: rect.width, h: rect.height };
  }

  function draw() {
    layout();
    var rect = canvas.getBoundingClientRect();
    ctx.clearRect(0, 0, rect.width, rect.height);
    if (!view) return;
    var colours = slots(), surface = css("--surface"), muted = css("--viz-muted"), faint = css("--viz-faint");
    var anySelected = selected.length > 0;
    // unselected first (recessive), selected on top with a 2px surface ring
    data.points.forEach(function (p) {
      if (selected.indexOf(p.cluster) >= 0) return;
      ctx.beginPath(); ctx.arc(view.sx(p.x), view.sy(p.y), R, 0, 2 * Math.PI);
      ctx.fillStyle = p.cluster === "(unclustered)" ? faint : (anySelected ? faint : muted);
      ctx.fill();
    });
    data.points.forEach(function (p) {
      var i = selected.indexOf(p.cluster);
      if (i < 0) return;
      ctx.beginPath(); ctx.arc(view.sx(p.x), view.sy(p.y), R, 0, 2 * Math.PI);
      ctx.fillStyle = colours[i]; ctx.lineWidth = 2; ctx.strokeStyle = surface;
      ctx.stroke(); ctx.fill();
    });
    if (hover) {
      ctx.beginPath(); ctx.arc(view.sx(hover.x), view.sy(hover.y), R + 3, 0, 2 * Math.PI);
      ctx.lineWidth = 2; ctx.strokeStyle = css("--text"); ctx.stroke();
    }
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
    tip.innerHTML = "<b></b><div class='muted'></div><div></div><div class='tip-excerpt'></div>";
    tip.children[0].textContent = p.name;
    tip.children[1].textContent = p.board + " › " + p.list;
    tip.children[2].textContent = "cluster: " + p.cluster + (p.unit ? " · " + p.kind + " chunk " + p.chunk : "");
    tip.children[3].textContent = p.excerpt || "";
    var rect = canvas.getBoundingClientRect();
    tip.style.left = Math.min(evt.clientX - rect.left + 14, rect.width - 280) + "px";
    tip.style.top = (evt.clientY - rect.top + 14) + "px";
    tip.hidden = false;
  });
  canvas.addEventListener("mouseleave", function () { hover = null; tip.hidden = true; draw(); });
  canvas.addEventListener("click", function (evt) {
    var p = nearest(evt);
    if (p) htmx.ajax("GET", "/c/" + p.id, { target: "#panel", swap: "innerHTML" });
    else if (window.closePanel) window.closePanel();
  });

  form.addEventListener("change", load);
  window.addEventListener("resize", draw);
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () { paintTable(); draw(); });

  document.getElementById("explore-compare-run").addEventListener("click", function () {
    var out = document.getElementById("explore-compare"), p = params();
    p.delete("profile"); p.delete("projection");
    out.classList.remove("error-text");
    out.textContent = "asking the server…";
    jobFetch("/explore/compare.json?" + p.toString(), function (job, ahead) {
      out.innerHTML = "";
      var a = document.createElement("a"); a.href = "/jobs/" + job.id; a.textContent = jobLine(job, ahead);
      out.appendChild(a);
    }).then(function (d) {
      if (!d.profiles) { out.textContent = "error: " + (d.detail || "no result"); return; }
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
