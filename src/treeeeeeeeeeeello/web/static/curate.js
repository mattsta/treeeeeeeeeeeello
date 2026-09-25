// Curating a snapshot board: drag cards between topics (or onto "+ New topic"),
// rename and merge topics. Each step is POSTed as one curation step; a move keeps
// the page as it is, the rest reload it (the server stores a new version).
(function () {
  "use strict";
  var cols = document.getElementById("columns");
  if (!cols || !cols.classList.contains("curating")) return;
  var board = cols.dataset.board;
  var url = "/s/" + encodeURIComponent(board) + "/curate";

  function post(values) {
    return htmx.ajax("POST", url, { values: values, swap: "none" });
  }

  function init() {
    cols.querySelectorAll(".cards.curate").forEach(function (list) {
      if (list._curate) return;
      list._curate = Sortable.create(list, {
        group: "curate",
        animation: 150,
        ghostClass: "tile-ghost",
        forceFallback: true,
        fallbackOnBody: true,
        fallbackTolerance: 6,
        onEnd: function (evt) {
          if (evt.from === evt.to && evt.oldIndex === evt.newIndex) return;
          var to = evt.to.dataset.group;
          if (!to) {  // dropped on "+ New topic": name it
            to = (prompt("Name the new topic:") || "").trim();
            if (!to) { location.reload(); return; }
            post({ op: "split", cards: evt.item.dataset.id, name: to });  // reloads: a new column
            return;
          }
          post({ op: "move", card: evt.item.dataset.id, to: to, index: evt.newIndex });
          window.updateCounts && window.updateCounts();
        },
      });
    });
  }

  cols.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-rename]");
    if (!btn) return;
    e.stopPropagation();
    var old = btn.dataset.rename;
    var name = (prompt("Rename topic “" + old + "” to:", old) || "").trim();
    if (name && name !== old) post({ op: "rename", group: old, name: name });
  });
  cols.addEventListener("change", function (e) {
    var sel = e.target.closest("select[data-merge]");
    if (!sel || !sel.value) return;
    if (confirm("Merge “" + sel.dataset.merge + "” into “" + sel.value + "”?")) {
      post({ op: "merge", group: sel.dataset.merge, into: sel.value });
    } else sel.value = "";
  });
  // A refused step (e.g. a name already taken): show the board as stored again.
  document.addEventListener("htmx:responseError", function (evt) {
    if ((evt.detail.pathInfo && evt.detail.pathInfo.requestPath || "").indexOf(url) === 0) {
      setTimeout(function () { location.reload(); }, 1500);
    }
  });

  if (window.Sortable) init(); else document.addEventListener("DOMContentLoaded", init);
})();
