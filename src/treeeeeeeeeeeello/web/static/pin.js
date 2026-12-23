// Pinning on a rule-defined synthetic board: dropping a card on another column pins
// it there (dropping it back on the column the rules chose unpins it). The columns
// are then fetched again, so what you see is what is stored.
(function () {
  "use strict";
  var cols = document.getElementById("columns");
  if (!cols || !cols.classList.contains("pinning")) return;
  var url = "/s/" + encodeURIComponent(cols.dataset.board);
  var suppressClickUntil = 0;

  function reload() {
    return htmx.ajax("GET", url, { target: "#columns", select: "#columns", swap: "outerHTML" });
  }

  function post(values) {
    return htmx.ajax("POST", url + "/pin", { values: values, swap: "none" }).then(reload);
  }

  function init() {
    document.querySelectorAll("#columns.pinning .cards.pinnable").forEach(function (list) {
      if (list._pin) return;
      list._pin = Sortable.create(list, {
        group: "pin",
        sort: false,  // order within a column belongs to the rules
        animation: 150,
        ghostClass: "tile-ghost",
        forceFallback: true,
        fallbackOnBody: true,
        fallbackTolerance: 6,
        touchStartThreshold: 6,
        delay: 150,
        delayOnTouchOnly: true,
        onEnd: function (evt) {
          suppressClickUntil = Date.now() + 250;
          if (evt.from !== evt.to) post({ card: evt.item.dataset.id, to: evt.to.dataset.group });
        },
      });
    });
  }

  // Capture phase: before the tile's own click handler opens the card.
  document.addEventListener("click", function (e) {
    var unpin = e.target.closest && e.target.closest("[data-unpin]");
    var dropped = Date.now() < suppressClickUntil && e.target.closest && e.target.closest(".tile");
    if (!unpin && !dropped) return;
    e.stopPropagation();
    e.preventDefault();
    if (unpin) post({ card: unpin.dataset.unpin });
  }, true);

  document.addEventListener("htmx:afterSettle", init);
  if (window.Sortable) init(); else document.addEventListener("DOMContentLoaded", init);
})();
