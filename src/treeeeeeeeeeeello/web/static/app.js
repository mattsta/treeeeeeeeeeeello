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
        onStart: function () { document.body.classList.add("dragging"); },
        onEnd: function (evt) {
          document.body.classList.remove("dragging");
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

  function updateCounts() {
    document.querySelectorAll(".column").forEach(function (col) {
      var count = col.querySelector(".count");
      if (count) count.textContent = col.querySelectorAll(".cards > .tile").length;
    });
  }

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

  // Click outside the open panel closes it. Tiles are excluded: clicking one
  // switches the panel to that card instead. Modals (the attachment viewer)
  // handle their own outside clicks.
  document.addEventListener("click", function (evt) {
    var panel = document.getElementById("panel");
    if (!panel || !panel.classList.contains("open")) return;
    var t = evt.target;
    if (!t.isConnected) return; // element was swapped out by the click itself
    if (panel.contains(t) || t.closest(".tile") || t.closest(".modal")) return;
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

  document.addEventListener("htmx:load", function (evt) {
    initSortables(evt.detail.elt);
    typesetMath(evt.detail.elt);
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
        if (tile) tile.classList.add("selected");
        history.replaceState(null, "", location.pathname + location.search + "#card=" + inner.dataset.cardId);
      }
    }
  });

  // Deep link: /b/<board>#card=<id> reopens that card's panel.
  function openFromHash() {
    var m = location.hash.match(/^#card=([\w-]+)$/);
    if (m && document.getElementById("panel") && document.getElementById("panel").classList.contains("panel")) {
      htmx.ajax("GET", "/c/" + m[1], { target: "#panel", swap: "innerHTML" });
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

  function toast(message, kind) {
    var box = document.getElementById("toasts");
    var el = document.createElement("div");
    el.className = "toast " + (kind || "error");
    el.setAttribute("role", "alert");
    el.textContent = message;
    el.addEventListener("click", function () { el.remove(); });
    box.appendChild(el);
    setTimeout(function () { el.classList.add("fade"); }, 5000);
    setTimeout(function () { el.remove(); }, 5600);
  }
  window.toast = toast;

  document.addEventListener("htmx:responseError", function (evt) {
    var xhr = evt.detail.xhr, message = xhr.statusText || "Request failed";
    try { message = JSON.parse(xhr.responseText).detail || message; } catch (e) { /* not JSON */ }
    toast(xhr.status + " · " + message);
  });
  document.addEventListener("htmx:sendError", function () {
    toast("Can't reach the treeeeeeeeeeeello server. Is `treeeeeeeeeeeello serve` still running?");
  });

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
    if (evt.key === "Escape") window.closePanel();
    var typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
    if (evt.key === "/" && !typing) { // focus global search
      var search = document.querySelector(".jump input");
      if (search) { search.focus(); search.select(); evt.preventDefault(); }
    }
    if (evt.key === "Enter" && evt.target.classList && evt.target.classList.contains("tile")) evt.target.click();
  });
})();
