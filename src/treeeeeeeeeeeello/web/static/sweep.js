// Recorded clustering sweeps on /explore: a sortable table and a noise-vs-stability
// chart of every setting tried on the same vectors. Clicking a setting writes it
// into the explorer's form and fires "change", so explore.js loads it on the map.
// Colour = method (three validated slots, with a legend); the table is the index.

(function () {
  "use strict";
  var form = document.getElementById("explore-controls");
  var table = document.getElementById("sweep-table");
  var canvas = document.getElementById("sweep-chart");
  var tip = document.getElementById("sweep-tip");
  var statusEl = document.getElementById("sweep-status");
  var ctx = canvas.getContext("2d");
  var current = null, hover = null, sortKey = "stability", sortDesc = true, layoutCache = [];
  var COLS = [
    ["setting", "setting"], ["clusters", "clusters"], ["noise_pct", "noise %"], ["largest_pct", "largest %"],
    ["median_size", "median size"], ["silhouette", "silhouette"], ["list_nmi", "list NMI"], ["stability", "stability"],
  ];
  var PAD = { l: 44, r: 12, t: 12, b: 34 };

  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function field(name) { return form.elements[name]; }

  function label(r) {
    if (r.method === "kmeans") return "k-means · k " + r.k;
    return r.selection + " · min " + r.min_cluster_size + " · samples " + (r.min_samples == null ? "= min" : r.min_samples) +
      " · " + (r.dims ? (r.reducer || "pca").toUpperCase() + " " + r.dims : "full space") + (r.epsilon ? " · ε " + r.epsilon : "");
  }
  function slot(r) { return r.method === "kmeans" ? "--viz-3" : r.selection === "eom" ? "--viz-2" : "--viz-1"; }

  function active(r) {
    if (field("method").value !== r.method) return false;
    if (r.method === "kmeans") return +field("k").value === r.k;
    var ms = field("min_samples").value;
    return +field("min_cluster_size").value === r.min_cluster_size && field("selection").value === r.selection &&
      +field("dims").value === r.dims && (!r.dims || field("reducer").value === (r.reducer || "pca")) &&
      (ms === "" ? r.min_samples == null : +ms === r.min_samples) &&
      +(field("epsilon").value || 0) === (r.epsilon || 0);
  }

  function apply(r) {
    field("method").value = r.method;
    if (r.method === "kmeans") field("k").value = r.k;
    else {
      field("min_cluster_size").value = r.min_cluster_size;
      field("min_samples").value = r.min_samples == null ? "" : String(r.min_samples);
      field("selection").value = r.selection;
      field("dims").value = String(r.dims);
      field("reducer").value = r.reducer || "pca";
      field("epsilon").value = r.epsilon || 0;
    }
    form.dispatchEvent(new Event("change"));
    render();
    document.getElementById("explore-map").scrollIntoView({ behavior: "smooth", block: "center" });
  }

  function load() {
    var profile = field("profile").value, template = field("template").value;
    statusEl.classList.remove("error-text");
    jobFetch("/explore/sweeps.json?template=" + encodeURIComponent(template)).then(function (all) {
      current = all.filter(function (s) { return s.profile === profile && s.scope.length === 0; })[0] || null;
      var others = all.filter(function (s) { return s.scope.length === 0; }).map(function (s) { return s.profile; });
      if (!current) {
        statusEl.textContent = "No sweep recorded for " + profile + " · " + template +
          (others.length ? " (recorded for: " + others.join(", ") + ")" : "") +
          ". Use “Run sweep” (a background job, about 3–4 minutes per model) or `treeeeeeeeeeeello cluster sweep " +
          profile + " --template " + template + "`.";
      } else {
        statusEl.textContent = "Sweep #" + current.id + " · " + current.cards + " cards in " + current.lists + " lists · " +
          current.rows.length + " settings · " + current.subsamples + " subsamples each · " + current.seconds + " s · recorded " +
          current.created_at + (field("board").value ? " · recorded over all boards, not the board chosen above" : "");
      }
      render();
    }).catch(function (e) {
      statusEl.classList.add("error-text");
      statusEl.textContent = "Could not load recorded sweeps: " + e.message;
    });
  }

  // Run a sweep for the chosen model and card text as a background job.
  var runButton = document.getElementById("sweep-run"), runLine = document.getElementById("sweep-job");
  if (runButton) runButton.addEventListener("click", function () {
    var body = new URLSearchParams({ profile: field("profile").value, template: field("template").value });
    runButton.disabled = true;
    runLine.classList.remove("error-text");
    runLine.textContent = "starting…";
    jobFetch("/explore/sweep", function (job, ahead) {
      runLine.innerHTML = "";
      var a = document.createElement("a"); a.href = "/jobs/" + job.id; a.textContent = jobLine(job, ahead);
      runLine.appendChild(a);
    }, null, { method: "POST", body: body }).then(function (job) {
      runLine.textContent = "Sweep finished in " + job.seconds + " s.";
      load();
    }).catch(function (e) {
      runLine.classList.add("error-text");
      runLine.textContent = "Sweep failed: " + e.message;
    }).finally(function () { runButton.disabled = false; });
  });

  function sorted() {
    var hide = document.getElementById("sweep-hide-blobs").checked;
    var rows = current ? current.rows.filter(function (r) { return !hide || r.largest_pct <= 30; }) : [];
    rows.sort(function (a, b) {
      var x = sortKey === "setting" ? label(a) : a[sortKey], y = sortKey === "setting" ? label(b) : b[sortKey];
      if (x == null) return 1; if (y == null) return -1;
      return (x < y ? -1 : x > y ? 1 : 0) * (sortDesc ? -1 : 1);
    });
    return rows;
  }

  function render() { renderTable(); draw(); }

  function renderTable() {
    table.innerHTML = "";
    if (!current) return;
    var head = table.createTHead().insertRow();
    head.insertCell().outerHTML = "<th></th>";
    COLS.forEach(function (c) {
      var th = document.createElement("th");
      th.textContent = c[1] + (sortKey === c[0] ? (sortDesc ? " ▾" : " ▴") : "");
      th.className = "sortable";
      th.addEventListener("click", function () {
        if (sortKey === c[0]) sortDesc = !sortDesc; else { sortKey = c[0]; sortDesc = c[0] !== "noise_pct" && c[0] !== "largest_pct" && c[0] !== "setting"; }
        render();
      });
      head.appendChild(th);
    });
    var body = table.createTBody();
    sorted().forEach(function (r) {
      var tr = body.insertRow();
      tr.className = "sweep-row" + (active(r) ? " on" : "");
      tr.tabIndex = 0;
      var mark = tr.insertCell();
      mark.innerHTML = '<span class="swatch" style="background:var(' + slot(r) + ')"></span>' + (active(r) ? " ●" : "");
      COLS.forEach(function (c) {
        var v = c[0] === "setting" ? label(r) : r[c[0]];
        tr.insertCell().textContent = v == null ? "—" : v;
      });
      tr.addEventListener("click", function () { apply(r); });
      tr.addEventListener("keydown", function (e) { if (e.key === "Enter") apply(r); });
    });
  }

  function draw() {
    var rect = canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(rect.width * dpr); canvas.height = Math.round(rect.height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, rect.width, rect.height);
    layoutCache = [];
    if (!current) return;
    var w = rect.width - PAD.l - PAD.r, h = rect.height - PAD.t - PAD.b;
    var ymin = Math.min(0, Math.min.apply(null, current.rows.map(function (r) { return r.stability || 0; })));
    function sx(v) { return PAD.l + (v / 100) * w; }
    function sy(v) { return PAD.t + (1 - (v - ymin) / (1 - ymin)) * h; }
    ctx.strokeStyle = css("--border"); ctx.fillStyle = css("--muted"); ctx.lineWidth = 1;
    ctx.font = "11px system-ui, sans-serif";
    [0, 25, 50, 75, 100].forEach(function (v) {
      ctx.beginPath(); ctx.moveTo(sx(v), PAD.t); ctx.lineTo(sx(v), PAD.t + h); ctx.stroke();
      ctx.textAlign = "center"; ctx.fillText(v + "%", sx(v), PAD.t + h + 14);
    });
    [0, 0.25, 0.5, 0.75, 1].filter(function (v) { return v >= ymin; }).forEach(function (v) {
      ctx.beginPath(); ctx.moveTo(PAD.l, sy(v)); ctx.lineTo(PAD.l + w, sy(v)); ctx.stroke();
      ctx.textAlign = "right"; ctx.fillText(v.toFixed(2), PAD.l - 6, sy(v) + 4);
    });
    ctx.textAlign = "center"; ctx.fillText("noise (cards left unclustered)", PAD.l + w / 2, rect.height - 4);
    ctx.save(); ctx.translate(11, PAD.t + h / 2); ctx.rotate(-Math.PI / 2); ctx.fillText("stability", 0, 0); ctx.restore();
    var surface = css("--surface"), on = null, hide = document.getElementById("sweep-hide-blobs").checked;
    current.rows.forEach(function (r) {
      if (r.stability == null) return;
      var p = { r: r, x: sx(r.noise_pct), y: sy(r.stability) };
      layoutCache.push(p);
      if (active(r)) on = p;
      ctx.beginPath(); ctx.arc(p.x, p.y, 4, 0, 2 * Math.PI);
      if (hide && r.largest_pct > 30) {  // one-blob setting: hollow ring, still hoverable
        ctx.lineWidth = 1.5; ctx.strokeStyle = css(slot(r)); ctx.stroke();
        return;
      }
      ctx.fillStyle = css(slot(r)); ctx.lineWidth = 2; ctx.strokeStyle = surface; ctx.stroke(); ctx.fill();
    });
    [on, hover].forEach(function (p) {
      if (!p) return;
      ctx.beginPath(); ctx.arc(p.x, p.y, 8, 0, 2 * Math.PI); ctx.lineWidth = 2; ctx.strokeStyle = css("--text"); ctx.stroke();
    });
  }

  function nearest(evt) {
    var rect = canvas.getBoundingClientRect(), mx = evt.clientX - rect.left, my = evt.clientY - rect.top, best = null, bd = 81;
    layoutCache.forEach(function (p) { var d = (p.x - mx) * (p.x - mx) + (p.y - my) * (p.y - my); if (d < bd) { bd = d; best = p; } });
    return best;
  }

  canvas.addEventListener("mousemove", function (evt) {
    var p = nearest(evt);
    if (p !== hover) { hover = p; draw(); }
    if (!p) { tip.hidden = true; canvas.style.cursor = "default"; return; }
    canvas.style.cursor = "pointer";
    var r = p.r;
    tip.textContent = "";
    var b = document.createElement("b"); b.textContent = label(r); tip.appendChild(b);
    var d = document.createElement("div");
    d.textContent = r.clusters + " clusters · noise " + r.noise_pct + "% · largest " + r.largest_pct + "% · silhouette " +
      (r.silhouette == null ? "—" : r.silhouette) + " · list NMI " + (r.list_nmi == null ? "—" : r.list_nmi) + " · stability " + r.stability;
    tip.appendChild(d);
    var rect = canvas.getBoundingClientRect();
    tip.style.left = Math.min(evt.clientX - rect.left + 14, rect.width - 280) + "px";
    tip.style.top = (evt.clientY - rect.top + 14) + "px";
    tip.hidden = false;
  });
  canvas.addEventListener("mouseleave", function () { hover = null; tip.hidden = true; draw(); });
  canvas.addEventListener("click", function (evt) { var p = nearest(evt); if (p) apply(p.r); });

  form.addEventListener("change", function (evt) {
    var name = evt.target && evt.target.name;
    if (name === "profile" || name === "template") load(); else render();
  });
  window.addEventListener("resize", draw);
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", draw);
  document.getElementById("sweep-hide-blobs").addEventListener("change", render);
  load();
})();
