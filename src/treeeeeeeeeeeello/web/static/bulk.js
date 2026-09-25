// Selecting cards in a list and acting on all of them at once (archive, unarchive,
// add a note, move to a list), with Undo. Works on any table whose rows carry
// data-card; call Bulk.attach(table) once and Bulk.refresh(table) after re-rendering
// rows. Every step is one op per card on the server: lease-checked, live-broadcast,
// revertible. Click a checkbox, shift-click for a range, or tick the header box for
// every visible row. x toggles the current row (.current) from the keyboard.
(function () {
  "use strict";

  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function rows(table) { return Array.from(table.querySelectorAll("tbody tr[data-card]")).filter(function (r) { return !r.hidden; }); }

  function post(url, form) {
    var body = new URLSearchParams();
    Object.keys(form).forEach(function (k) {
      [].concat(form[k]).forEach(function (v) { body.append(k, v); });
    });
    var headers = { "Content-Type": "application/x-www-form-urlencoded" };
    if (window.live) { headers["X-Live-Client"] = window.live.client; headers["X-Live-Name"] = encodeURIComponent(window.live.name); }
    return fetch(url, { method: "POST", body: body, headers: headers }).then(function (r) {
      return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || r.statusText); return j; });
    });
  }

  function attach(table) {
    if (!table || table._bulk) return;
    (window.shortcutSections = window.shortcutSections || []).push(["Selecting cards", [
      ["x", "select or unselect the current card"], ["shift-click", "select a range of checkboxes"],
      ["header checkbox", "select every visible card"]]]);
    var state = table._bulk = { selected: new Set(), last: null };
    var bar = el("div", "bulk-bar");
    bar.hidden = true;
    var anchor = table.closest(".table-wrap") || table;  // outside a horizontal scroller, so it can stick
    anchor.parentNode.insertBefore(bar, anchor);

    var head = table.querySelector("thead tr") || table.querySelector("tr");
    var all = el("input");
    all.type = "checkbox";
    all.title = "Select every visible card";
    var th = el("th", "bulk-col");
    th.appendChild(all);
    head.insertBefore(th, head.firstChild);
    all.addEventListener("change", function () {
      rows(table).forEach(function (r) { if (all.checked) state.selected.add(r.dataset.card); else state.selected.delete(r.dataset.card); });
      render();
    });

    table.addEventListener("click", function (e) {
      var box = e.target.closest("input.bulk-pick");
      if (!box) return;
      e.stopPropagation();
      var row = box.closest("tr"), list = rows(table);
      if (e.shiftKey && state.last) {  // a range from the last clicked row
        var a = list.indexOf(state.last), b = list.indexOf(row);
        if (a >= 0 && b >= 0) list.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(function (r) {
          if (box.checked) state.selected.add(r.dataset.card); else state.selected.delete(r.dataset.card);
        });
      } else if (box.checked) state.selected.add(row.dataset.card); else state.selected.delete(row.dataset.card);
      state.last = row;
      render();
    }, true);

    document.addEventListener("keydown", function (e) {
      if (e.key !== "x" || e.metaKey || e.ctrlKey || e.altKey) return;
      var t = e.target;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      var row = table.querySelector("tbody tr.current[data-card]");
      if (!row) return;
      e.preventDefault();
      if (state.selected.has(row.dataset.card)) state.selected.delete(row.dataset.card); else state.selected.add(row.dataset.card);
      state.last = row;
      render();
    });

    function render() {
      rows(table).forEach(function (r) {
        var cell = r.querySelector("td.bulk-col");
        if (!cell) {
          cell = el("td", "bulk-col");
          var box = el("input", "bulk-pick");
          box.type = "checkbox";
          box.setAttribute("aria-label", "Select this card");
          cell.appendChild(box);
          r.insertBefore(cell, r.firstChild);
        }
        cell.firstChild.checked = state.selected.has(r.dataset.card);
        r.classList.toggle("bulk-selected", state.selected.has(r.dataset.card));
      });
      var visible = rows(table);
      all.checked = visible.length > 0 && visible.every(function (r) { return state.selected.has(r.dataset.card); });
      drawBar();
    }
    state.render = render;

    function drawBar(message, undo) {
      var n = state.selected.size;
      bar.hidden = !n && !message;
      bar.innerHTML = "";
      if (n) {
        bar.appendChild(el("b", null, n + " selected"));
        [["Archive", "archive"], ["Unarchive", "unarchive"]].forEach(function (a) {
          var b = el("button", null, a[0]);
          b.type = "button";
          b.onclick = function () { run({ op: a[1] }); };
          bar.appendChild(b);
        });
        var note = el("button", null, "Add note…");
        note.type = "button";
        note.onclick = function () {
          var text = prompt("Note to add to each of the " + n + " cards:");
          if (text && text.trim()) run({ op: "note", text: text.trim() });
        };
        bar.appendChild(note);
        var move = el("select");
        move.appendChild(el("option", null, "Move to list…"));
        move.onfocus = function () { loadLists(move); };
        move.onchange = function () { if (move.value) run({ op: "move", list_id: move.value }); };
        bar.appendChild(move);
        var clear = el("button", "link", "Clear");
        clear.type = "button";
        clear.onclick = function () { state.selected.clear(); render(); };
        bar.appendChild(clear);
      }
      if (message) {
        var m = el("span", "bulk-message", message);
        bar.appendChild(m);
        if (undo && undo.length) {
          var u = el("button", null, "Undo");
          u.type = "button";
          u.onclick = function () {
            post("/cards/bulk/undo", { ops: undo }).then(function (r) {
              drawBar("Undone: " + r.reverted.length + " change(s) reverted.");
              table.dispatchEvent(new CustomEvent("bulk:done", { bubbles: true }));
            }, function (err) { drawBar("Undo failed: " + err.message); });
          };
          bar.appendChild(u);
        }
      }
    }

    function loadLists(select) {
      if (select._loaded === Array.from(state.selected).join()) return;
      select._loaded = Array.from(state.selected).join();
      var q = new URLSearchParams();
      state.selected.forEach(function (c) { q.append("cards", c); });
      fetch("/cards/lists.json?" + q).then(function (r) { return r.json(); }).then(function (r) {
        while (select.options.length > 1) select.remove(1);
        if (!r.board) { select.options[0].textContent = "Move: " + r.reason; select.disabled = true; return; }
        select.disabled = false;
        r.lists.forEach(function (l) { var o = el("option", null, l.name); o.value = l.id; select.appendChild(o); });
      });
    }

    function run(form) {
      form.cards = Array.from(state.selected);
      post("/cards/bulk", form).then(function (r) {
        var skipped = r.skipped.length ? " · skipped " + r.skipped.length + ": " +
          r.skipped.slice(0, 3).map(function (s) { return s.reason; }).join("; ") : "";
        state.selected.clear();
        render();
        drawBar({ archive: "Archived", unarchive: "Unarchived", note: "Noted", move: "Moved" }[r.op] + " " +
                 r.done.length + " card(s)" + skipped, r.ops);
        table.dispatchEvent(new CustomEvent("bulk:done", { bubbles: true, detail: r }));
      }, function (err) { drawBar("Nothing changed: " + err.message); });
    }

    render();
  }

  window.Bulk = {
    attach: attach,
    refresh: function (table) { if (table && table._bulk) table._bulk.render(); },
  };
})();
