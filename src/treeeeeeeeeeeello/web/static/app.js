// Client glue: drag-and-drop (SortableJS → htmx POST), the card side panel,
// and keeping board scroll position across column refreshes. All state lives
// on the server; this file only translates gestures into requests.

(function () {
  "use strict";

  var READ_ONLY = document.body.hasAttribute("data-read-only");
  var DRAG_TOLERANCE_PX = 6;
  var DRAG_TOUCH_HOLD_MS = 180;
  var suppressClickUntil = 0;

  // Capture phase: swallow the click that follows a completed drag before htmx sees it.
  document.addEventListener("click", function (evt) {
    if (Date.now() < suppressClickUntil && evt.target.closest && evt.target.closest(".tile")) {
      evt.stopPropagation();
      evt.preventDefault();
    }
  }, true);

  function initSortables(root) {
    if (READ_ONLY) return; // no dragging in read-only mode
    // .static lists (synthetic workspaces) are derived placements: not draggable.
    root.querySelectorAll(".cards:not(.static)").forEach(function (el) {
      if (el._sortable) return;
      el._sortable = Sortable.create(el, {
        group: "cards",
        animation: 150,
        ghostClass: "tile-ghost",
        dragClass: "tile-drag",
        // Pointer-event dragging instead of native HTML5 DnD: identical on
        // mouse, trackpad and touch, and drivable by browser automation.
        forceFallback: true,
        fallbackClass: "tile-drag",
        fallbackOnBody: true,
        // Drag intent: a drag starts only after the pointer travels DRAG_TOLERANCE_PX
        // with the button held (mouse), or after a DRAG_TOUCH_HOLD_MS hold (touch).
        // Taps, clicks and small jitters never start a drag; they open the card.
        fallbackTolerance: DRAG_TOLERANCE_PX,
        touchStartThreshold: DRAG_TOLERANCE_PX,
        delay: DRAG_TOUCH_HOLD_MS,
        delayOnTouchOnly: true,
        // A card someone else is moving or editing on a live board cannot be picked up.
        filter: ".live-locked",
        preventOnFilter: false,
        onStart: function (evt) {
          document.body.classList.add("dragging");
          liveDrag("start", evt.item);
        },
        // Only when the drop slot changes: a few messages per second at most (live boards).
        onChange: function (evt) { liveDrag("over", evt.item, evt.to.dataset.listId, evt.newIndex); },
        onEnd: function (evt) {
          document.body.classList.remove("dragging");
          liveDrag("end", evt.item);
          suppressClickUntil = Date.now() + 250; // the drop's trailing click must not open the card
          if (evt.from === evt.to && evt.oldIndex === evt.newIndex) return;
          var tile = evt.item;
          var prev = tile.previousElementSibling;
          var next = tile.nextElementSibling;
          htmx.ajax("POST", "/c/" + tile.dataset.id + "/move", {
            values: {
              list_id: evt.to.dataset.listId,
              prev_id: prev ? prev.dataset.id : "",
              next_id: next ? next.dataset.id : "",
            },
            swap: "none",
          });
          tile.classList.add("local");
          updateCounts();
        },
      });
    });
  }

  // Drag phases for live boards (live.js shares them with everyone on this board).
  function liveDrag(phase, tile, listId, index) {
    document.dispatchEvent(new CustomEvent("live:drag", {
      detail: { phase: phase, card: tile.dataset.id, list: listId, index: index },
    }));
  }

  function updateCounts() {
    document.querySelectorAll(".column").forEach(function (col) {
      var count = col.querySelector(".count");
      if (count) count.textContent = col.querySelectorAll(".cards > .tile").length;
    });
  }
  window.updateCounts = updateCounts;

  window.closePanel = function () {
    var panel = document.getElementById("panel");
    if (panel && panel.classList.contains("panel")) {
      panel.classList.remove("open");
      panel.innerHTML = "";
    }
    document.querySelectorAll(".tile.selected").forEach(function (t) { t.classList.remove("selected"); });
    if (location.hash.indexOf("#card=") === 0) history.replaceState(null, "", location.pathname + location.search);
  };

  // Description: rendered markdown by default, textarea on demand.
  window.toggleEdit = function (form, on) {
    var editing = on === undefined ? !form.classList.contains("editing") : on;
    form.classList.toggle("editing", editing);
    if (editing) {
      var ta = form.querySelector("textarea[name=description]");
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    }
  };

  // --- attachment viewer modal ---------------------------------------------
  function modal() { return document.getElementById("modal"); }
  function modalOpen() { var m = modal(); return !!(m && m.classList.contains("open")); }

  window.closeModal = function () {
    var m = modal();
    if (!m) return;
    m.classList.remove("open");
    m.innerHTML = "";
  };

  // Each [data-view] element is one mode; the Run frame loads on first show.
  window.viewerMode = function (button, mode) {
    var dialog = button.closest(".viewer");
    dialog.querySelectorAll(".seg button").forEach(function (b) { b.classList.toggle("on", b === button); });
    dialog.querySelectorAll("[data-view]").forEach(function (el) { el.hidden = el.dataset.view !== mode; });
    var frame = mode === "run" && dialog.querySelector(".run-frame:not([src])");
    if (frame) {
      frame.src = frame.dataset.src;
      dialog.querySelector(".run-status").textContent = "Starting…";
    }
  };

  // The sandboxed runner reports its outcome (it can't touch this page otherwise).
  window.addEventListener("message", function (evt) {
    var data = evt.data;
    if (!data || data.type !== "tsx-runner") return;
    var frame = document.querySelector(".run-frame");
    if (!frame || evt.source !== frame.contentWindow) return;
    var statusEl = document.querySelector(".run-status");
    if (data.ok) {
      statusEl.textContent = "Running";
    } else {
      statusEl.textContent = data.stage + " failed: " + data.message;
      toast("TSX " + data.stage.toLowerCase() + " failed: " + data.message);
    }
  });

  // Click outside the open panel closes it. Tiles and [data-opens-panel]
  // elements (the cluster map) are excluded: clicking one switches the panel
  // to that card instead. Modals (the attachment viewer) handle their own
  // outside clicks.
  document.addEventListener("click", function (evt) {
    var panel = document.getElementById("panel");
    if (!panel || !panel.classList.contains("open")) return;
    var t = evt.target;
    if (!t.isConnected) return; // element was swapped out by the click itself
    if (panel.contains(t) || t.closest(".tile, [data-opens-panel]") || t.closest(".modal")) return;
    window.closePanel();
  });

  // TeX from the markdown renderer: <span class="math inline"> / <div class="math …">.
  // Block elements are display math. Bad TeX renders as red source, never throws.
  function typesetMath(root) {
    if (!window.katex) return;
    root.querySelectorAll(".math:not([data-typeset])").forEach(function (el) {
      el.setAttribute("data-typeset", "");
      katex.render(el.textContent, el, { displayMode: el.tagName === "DIV", throwOnError: false });
    });
  }

  // Durations: "7y 5mo", "3h 12m", "4.2s". Mirrors timespan.breakdown (Python).
  var SPAN_UNITS = [["y", 365 * 86400], ["mo", 30 * 86400], ["d", 86400], ["h", 3600], ["m", 60], ["s", 1]];
  window.span = function (seconds, parts) {
    seconds = Math.abs(seconds);
    if (seconds < 10) return (Math.round(seconds * 10) / 10) + "s";
    var rest = Math.floor(seconds), lead = 0, out = [];
    while (rest < SPAN_UNITS[lead][1]) lead++;
    SPAN_UNITS.slice(lead, lead + (parts || 2)).forEach(function (u) {
      var amount = Math.floor(rest / u[1]);
      rest -= amount * u[1];
      if (amount) out.push(amount + u[0]);
    });
    return out.join(" ");
  };

  // Relative ages next to exact timestamps: "(3d 4h ago)" / "(in 2d)", kept live.
  function relative(ts) {
    var seconds = (Date.now() - Date.parse(ts)) / 1000, future = seconds < 0;
    seconds = Math.abs(seconds);
    if (seconds < 45) return "just now";
    var n = window.span(Math.max(60, Math.floor(seconds / 60) * 60));
    return future ? "in " + n : n + " ago";
  }
  function refreshAges(root) {
    (root || document).querySelectorAll(".ago[data-ts]").forEach(function (el) {
      el.textContent = "(" + relative(el.dataset.ts) + ")";
    });
  }
  setInterval(refreshAges, 30000);

  document.addEventListener("htmx:load", function (evt) {
    initSortables(evt.detail.elt);
    typesetMath(evt.detail.elt);
    refreshAges(evt.detail.elt);
  });

  document.addEventListener("htmx:afterSwap", function (evt) {
    var target = evt.detail.target;
    if (target.id === "modal") {
      target.classList.toggle("open", target.innerHTML.trim() !== "");
      var body = target.querySelector(".viewer-body");
      if (body) body.scrollTop = 0;
      return;
    }
    if (target.id === "panel" && target.classList.contains("panel")) {
      target.classList.toggle("open", target.innerHTML.trim() !== "");
      var inner = target.querySelector(".panel-inner");
      document.querySelectorAll(".tile.selected").forEach(function (t) { t.classList.remove("selected"); });
      if (inner) {
        var tile = document.getElementById("tile-" + inner.dataset.cardId);
        if (tile) {
          tile.classList.add("selected");
          // Bring the card's list into view (lists can sit far to the right of the board).
          tile.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
        }
        history.replaceState(null, "", location.pathname + location.search + "#card=" + inner.dataset.cardId);
      }
    }
  });

  // Deep links: /b/<board>#card=<id> reopens that card's panel;
  // /b/<board>#list=<id> scrolls to that list and highlights it.
  function openFromHash() {
    var m = location.hash.match(/^#card=([\w:.~-]+)$/);
    if (m && document.getElementById("panel") && document.getElementById("panel").classList.contains("panel")) {
      htmx.ajax("GET", "/c/" + m[1], { target: "#panel", swap: "innerHTML" });
    }
    var l = location.hash.match(/^#list=([\w:.~-]+)$/);
    var column = l && document.getElementById("list-" + l[1]);
    if (column) {
      column.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
      column.classList.remove("flash");
      void column.offsetWidth;  // restart the highlight animation
      column.classList.add("flash");
    }
  }
  document.addEventListener("DOMContentLoaded", openFromHash);
  window.addEventListener("hashchange", openFromHash); // same-page link to another card

  // Keep horizontal board scroll when #columns is re-rendered.
  var savedScroll = null;
  document.addEventListener("htmx:beforeSwap", function (evt) {
    if (evt.detail.target.id === "columns") savedScroll = evt.detail.target.scrollLeft;
  });
  document.addEventListener("htmx:afterSettle", function () {
    var cols = document.getElementById("columns");
    if (cols && savedScroll !== null) { cols.scrollLeft = savedScroll; savedScroll = null; }
  });

  // --- request feedback ------------------------------------------------------
  var inFlight = 0;
  document.addEventListener("htmx:beforeRequest", function () {
    inFlight += 1;
    document.body.classList.add("loading");
  });
  document.addEventListener("htmx:afterRequest", function () {
    inFlight = Math.max(0, inFlight - 1);
    if (!inFlight) document.body.classList.remove("loading");
  });

  // Errors stay until dismissed (click); other notices fade after 5 s.
  function toast(message, kind) {
    var box = document.getElementById("toasts");
    var el = document.createElement("div");
    kind = kind || "error";
    el.className = "toast " + kind;
    el.setAttribute("role", "alert");
    el.textContent = message;
    if (kind === "error") {
      var more = document.createElement("div");
      more.className = "toast-more";
      more.innerHTML = 'Details: <a href="/jobs">jobs</a> · server log (data/logs/server.log) · click to dismiss';
      el.appendChild(more);
    }
    el.addEventListener("click", function (evt) { if (evt.target.tagName !== "A") el.remove(); });
    box.appendChild(el);
    if (kind !== "error") {
      setTimeout(function () { el.classList.add("fade"); }, 5000);
      setTimeout(function () { el.remove(); }, 5600);
    }
  }
  window.toast = toast;

  // The server's error text: JSON {"detail"} or the _error.html fragment.
  function errorText(xhr) {
    var text = xhr.responseText || "";
    try { return JSON.parse(text).detail || xhr.statusText; } catch (e) { /* not JSON */ }
    var doc = new DOMParser().parseFromString(text, "text/html");
    var detail = doc.querySelector("[data-error-detail]");
    return detail ? detail.textContent.trim() : (xhr.statusText || "request failed");
  }
  window.errorText = errorText;

  // fetch() for job-backed JSON endpoints. 200 → the result. 202 → {job}: poll
  // /jobs/{id}.json every second, reporting each state to onJob(job, ahead),
  // then fetch the endpoint again for the result. Every failure rejects with a
  // readable message: HTTP errors, failed jobs, or an unreachable server.
  // isCurrent() lets a caller abandon polling when its inputs have changed.
  function jobFetch(url, onJob, isCurrent, opts) {
    isCurrent = isCurrent || function () { return true; };
    function readable(r) {
      return r.text().then(function (text) {
        var detail = text;
        try { detail = JSON.parse(text).detail || text; } catch (e) {
          var doc = new DOMParser().parseFromString(text, "text/html");
          var node = doc.querySelector("[data-error-detail]");
          detail = node ? node.textContent.trim() : (r.statusText || "request failed");
        }
        return new Error(r.status + " · " + detail);
      });
    }
    function request() {
      return fetch(url, opts).catch(function () {
        throw new Error("The server is not responding. Is `treeeeeeeeeeeello serve` still running? Check its terminal.");
      }).then(function (r) {
        if (r.status === 202) return r.json().then(function (body) { return poll(body.job.id, body.ahead); });
        if (!r.ok) return readable(r).then(function (err) { throw err; });
        return r.json();
      });
    }
    function poll(id) {
      return new Promise(function (resolve, reject) {
        function tick() {
          if (!isCurrent()) return reject(new Error("superseded"));
          fetch("/jobs/" + id + ".json").then(function (r) {
            if (!r.ok) return readable(r).then(function (err) { throw err; });
            return r.json();
          }).then(function (job) {
            onJob && onJob(job, job.ahead);
            if (job.status === "done") resolve(opts && opts.method && opts.method !== "GET" ? job : request());
            else if (job.status === "failed") reject(new Error("Job #" + job.id + " failed: " + job.error));
            else if (job.status === "cancelled") reject(new Error(isCurrent() ? "Job #" + job.id + " was " + job.message : "superseded"));
            else setTimeout(tick, 1000);
          }).catch(function (err) {
            reject(err.message && err.message.indexOf("·") > 0 ? err :
              new Error("The server is not responding while job #" + id + " runs. Is it still running? Check its terminal."));
          });
        }
        tick();
      });
    }
    return request();
  }
  window.jobFetch = jobFetch;

  // Where a card lives, every part a link: the same rules as the crumbs macro
  // (templates/_crumbs.html). c: {workspace, workspace_id, board, board_id,
  // list, list_id, id, name}; withCard also links the card itself.
  window.crumbs = function (c, withCard) {
    var nav = document.createElement("nav");
    nav.className = "crumbs inline";
    var parts = [];
    if (c.workspace) parts.push([c.workspace, c.workspace_id ? "/#ws-" + c.workspace_id : null, "Workspace"]);
    if (c.board) parts.push([c.board, c.board_id ? "/b/" + c.board_id : null, "Board"]);
    if (c.list) parts.push([c.list, c.board_id && c.list_id ? "/b/" + c.board_id + "#list=" + c.list_id : null, "List, in its board"]);
    if (withCard && c.name) parts.push([c.name, c.board_id && c.id ? "/b/" + c.board_id + "#card=" + c.id : null, "This card, in its board"]);
    parts.forEach(function (p, i) {
      if (i) { var sep = document.createElement("span"); sep.className = "sep"; sep.textContent = " › "; nav.appendChild(sep); }
      var el = document.createElement(p[1] ? "a" : "span");
      if (p[1]) el.href = p[1];
      el.title = p[2]; el.textContent = p[0];
      nav.appendChild(el);
    });
    return nav;
  };

  // One line describing a job, for status lines.
  window.jobLine = function (job, ahead) {
    if (job.status === "queued") return "Job #" + job.id + " queued (" + ahead + " ahead): " + job.title;
    var pct = job.percent == null ? "" : " · " + job.percent + "%";
    return "Job #" + job.id + " · " + job.message + pct + " · " + window.span(job.elapsed || 0);
  };

  document.addEventListener("htmx:responseError", function (evt) {
    var xhr = evt.detail.xhr;
    toast(xhr.status + " · " + evt.detail.requestConfig.verb.toUpperCase() + " " +
          evt.detail.pathInfo.requestPath + " · " + errorText(xhr));
  });
  // Server error fragments are also shown in place of the content that failed to load.
  document.addEventListener("htmx:beforeSwap", function (evt) {
    var xhr = evt.detail.xhr;
    if (xhr.status >= 500 && (xhr.responseText || "").indexOf("data-error-detail") >= 0 &&
        evt.detail.target && evt.detail.target.id !== "panel") {
      evt.detail.shouldSwap = true;
    }
  });
  document.addEventListener("htmx:sendError", function () {
    toast("Can't reach the treeeeeeeeeeeello server. Is `treeeeeeeeeeeello serve` still running?");
  });

  // "?" lists the keys that work on this page. Page scripts add their own section:
  // (window.shortcutSections = window.shortcutSections || []).push(["Card lists", [["j / k", "next / previous"]]]);
  var GLOBAL_KEYS = ["Everywhere", [["/", "search, or jump to a card by ref"], ["Esc", "close the card panel or viewer"],
    ["?", "show or hide this list"]]];
  var BOARD_KEYS = ["Boards", [["click a card", "open it in the side panel"], ["drag", "move a card (others see it live)"],
    ["Enter", "open the focused card"]]];
  function closeShortcuts() { var o = document.getElementById("shortcuts"); if (o) o.remove(); }
  function toggleShortcuts() {
    if (document.getElementById("shortcuts")) { closeShortcuts(); return; }
    var sections = [GLOBAL_KEYS].concat(document.getElementById("columns") ? [BOARD_KEYS] : [],
                                        window.shortcutSections || []);
    var box = document.createElement("div");
    box.id = "shortcuts";
    box.className = "shortcuts";
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-label", "Keyboard shortcuts");
    var h = document.createElement("h2");
    h.textContent = "Keyboard shortcuts on this page";
    box.appendChild(h);
    sections.forEach(function (s) {
      var h3 = document.createElement("h3");
      h3.textContent = s[0];
      box.appendChild(h3);
      var dl = document.createElement("dl");
      s[1].forEach(function (k) {
        var dt = document.createElement("dt"), dd = document.createElement("dd");
        k[0].split(" / ").forEach(function (key, i) {
          if (i) dt.appendChild(document.createTextNode(" / "));
          var kbd = document.createElement("kbd");
          kbd.textContent = key;
          dt.appendChild(kbd);
        });
        dd.textContent = k[1];
        dl.appendChild(dt);
        dl.appendChild(dd);
      });
      box.appendChild(dl);
    });
    box.addEventListener("click", closeShortcuts);
    document.body.appendChild(box);
  }

  // Scripts load with `defer`, so <body> exists. Servers send HX-Trigger: closePanel.
  document.body.addEventListener("closePanel", window.closePanel);

  document.addEventListener("keydown", function (evt) {
    if (modalOpen()) { // the viewer owns the keyboard while open
      if (evt.key === "Escape") { window.closeModal(); evt.preventDefault(); return; }
      var nav = { ArrowLeft: "prev", ArrowRight: "next" }[evt.key];
      if (nav) {
        var btn = modal().querySelector('[data-nav="' + nav + '"]:not([disabled])');
        if (btn) btn.click();
        evt.preventDefault();
      }
      return;
    }
    if (evt.key === "Escape") { window.closePanel(); closeShortcuts(); }
    var typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName) || document.activeElement.isContentEditable;
    if (evt.key === "?" && !typing) { toggleShortcuts(); evt.preventDefault(); return; }
    if (evt.key === "/" && !typing) { // focus global search
      var search = document.querySelector(".jump input");
      if (search) { search.focus(); search.select(); evt.preventDefault(); }
    }
    if (evt.key === "Enter" && evt.target.classList && evt.target.classList.contains("tile")) evt.target.click();
  });
})();
