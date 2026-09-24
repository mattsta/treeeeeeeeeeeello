// Client glue: drag-and-drop (SortableJS → htmx POST), the card side panel,
// and keeping board scroll position across column refreshes. All state lives
// on the server; this file only translates gestures into requests.

(function () {
  "use strict";

  function initSortables(root) {
    root.querySelectorAll(".cards").forEach(function (el) {
      if (el._sortable) return;
      el._sortable = Sortable.create(el, {
        group: "cards",
        animation: 150,
        ghostClass: "tile-ghost",
        dragClass: "tile-drag",
        delay: 80,
        delayOnTouchOnly: true,
        onEnd: function (evt) {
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

  document.addEventListener("htmx:load", function (evt) { initSortables(evt.detail.elt); });

  document.addEventListener("htmx:afterSwap", function (evt) {
    var target = evt.detail.target;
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

  // Scripts load with `defer`, so <body> exists. Servers send HX-Trigger: closePanel.
  document.body.addEventListener("closePanel", window.closePanel);

  document.addEventListener("keydown", function (evt) {
    if (evt.key === "Escape") window.closePanel();
    if (evt.key === "Enter" && evt.target.classList && evt.target.classList.contains("tile")) evt.target.click();
  });
})();
