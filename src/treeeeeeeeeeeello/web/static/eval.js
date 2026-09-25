// Grading a query's pooled cards by keyboard: j/k move, 2/1/0 grade and move on
// to the next ungraded card, o reads the whole card in the side panel.
(function () {
  "use strict";
  var page = document.querySelector(".eval-judge");
  if (!page) return;
  (window.shortcutSections = window.shortcutSections || []).push(["Grading", [
    ["j / k", "next / previous card"], ["2", "relevant, then the next ungraded"], ["1", "partly relevant"],
    ["0", "not relevant"], ["o", "read the whole card in the panel"], ["n", "next query with ungraded cards"]]]);
  var items = Array.from(page.querySelectorAll(".pool-item"));
  var queryId = location.pathname.split("/").pop();
  var cursor = null;

  function graded(li) { return li.dataset.graded !== ""; }
  function progress() {
    var done = items.filter(graded).length;
    document.getElementById("eval-progress").textContent = done + " / " + items.length + " graded";
    document.getElementById("eval-done").hidden = done < items.length;
  }
  function select(li) {
    if (!li) return;
    if (cursor) cursor.classList.remove("current");
    cursor = li;
    li.classList.add("current");
    li.scrollIntoView({ block: "center", behavior: "smooth" });
  }
  function nextUngraded(from) {
    var start = from ? items.indexOf(from) + 1 : 0;
    for (var i = 0; i < items.length; i++) {
      var li = items[(start + i) % items.length];
      if (!graded(li)) return li;
    }
    return null;
  }
  function grade(li, value) {
    htmx.ajax("POST", "/eval/" + queryId + "/judge", {
      values: { card_id: li.dataset.card, grade: value },
      target: "#grade-" + li.dataset.card, swap: "innerHTML",
    }).then(function () {
      li.dataset.graded = String(value);
      progress();
      var next = nextUngraded(li);
      if (next) select(next);
      else document.getElementById("eval-done").scrollIntoView({ block: "center", behavior: "smooth" });
    });
  }

  // Clicking a grade button also records it locally (progress, next ungraded).
  page.addEventListener("click", function (e) {
    var li = e.target.closest(".pool-item");
    if (!li) return;
    var open = e.target.closest("a[data-open]");
    if (open && !(e.metaKey || e.ctrlKey || e.shiftKey)) {
      e.preventDefault();
      select(li);
      htmx.ajax("GET", "/c/" + open.dataset.open, { target: "#panel", swap: "innerHTML" });
      return;
    }
    var button = e.target.closest(".grade button");
    if (button) {
      select(li);
      var value = { "Relevant": 2, "Partly": 1, "Not relevant": 0 }[button.textContent.trim()];
      li.dataset.graded = String(value);
      progress();
    } else if (!e.target.closest("a")) select(li);
  });

  document.addEventListener("keydown", function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    if (t && t.closest && t.closest("#panel")) return;
    var i = cursor ? items.indexOf(cursor) : -1;
    if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); select(items[Math.min(i + 1, items.length - 1)]); }
    else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); select(items[Math.max(i - 1, 0)]); }
    else if (/^[012]$/.test(e.key) && cursor && !document.body.hasAttribute("data-read-only")) { e.preventDefault(); grade(cursor, +e.key); }
    else if ((e.key === "o" || e.key === "Enter") && cursor) {
      e.preventDefault();
      htmx.ajax("GET", "/c/" + cursor.dataset.card, { target: "#panel", swap: "innerHTML" });
    } else if (e.key === "n" && page.dataset.next) location.href = "/eval/" + page.dataset.next;
  });

  progress();
  select(nextUngraded(null) || items[0]);
})();
