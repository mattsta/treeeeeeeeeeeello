// Live boards (docs/LIVE.md): everyone on the same board sees each other's
// presence, open cards, field leases, drags, cursors and committed changes.
// Committed changes still go through the normal HTTP routes; this socket only
// carries what the server broadcasts plus short-lived signals.
(function () {
  "use strict";

  var RENEW_MS = 5000, IDLE_MS = 45000, PING_MS = 15000, CURSOR_MS = 50;
  var ADJ = ["Amber", "Brisk", "Calm", "Deft", "Eager", "Fair", "Glad", "Keen", "Lucid", "Merry", "Nimble", "Quiet", "Swift", "Warm"];
  var ANIMAL = ["Otter", "Heron", "Lynx", "Finch", "Marten", "Ibex", "Wren", "Koi", "Hare", "Owl", "Seal", "Fox", "Moth", "Yak"];

  // ------------------------------------------------------------ identity
  function stored(key, make) {
    try {
      var v = localStorage.getItem(key);
      if (!v) { v = make(); localStorage.setItem(key, v); }
      return v;
    } catch (e) { return make(); }
  }
  function rid() { return Math.random().toString(36).slice(2, 10); }
  function pick(a) { return a[Math.floor(Math.random() * a.length)]; }
  var me = {
    user: stored("live.user", function () { return "u-" + rid() + rid(); }),
    name: stored("live.name", function () { return pick(ADJ) + " " + pick(ANIMAL); }),
    client: "t-" + rid() + rid(),
    colour: null,
  };
  window.live = me;  // other scripts' fetch() calls send the same identity headers

  // Every htmx request says which page and person it comes from: the server
  // records the name in the op log and checks this page's leases.
  document.addEventListener("htmx:configRequest", function (evt) {
    evt.detail.headers["X-Live-Client"] = me.client;
    evt.detail.headers["X-Live-Name"] = encodeURIComponent(me.name);
  });

  // ------------------------------------------------------------ state
  var ws = null, backoff = 500, seq = null, connected = false, pingTimer = null, downTimer = null;
  var rooms = new Set();
  var viewing = null;               // card id open in this page's panel
  var peersByRoom = {};             // room → { client → peer }
  var leases = {};                  // key → holder (other people only; mine are in `held`)
  var held = {};                    // key → { lastActive }
  var drags = {};                   // client → { by, card, list, index }
  var cursors = {};                 // client → { by, x, y }

  function boardId() {
    var cols = document.getElementById("columns");
    return cols && cols.dataset.boardId && cols.querySelector(".cards:not(.static)") ? cols.dataset.boardId : null;
  }
  function panelCard() {
    var inner = document.querySelector("#panel .panel-inner[data-card-id]");
    return inner ? inner.dataset.cardId : null;
  }
  // A synthetic board (derived placements): its own room for presence, cursors and
  // curation steps; ops come from the rooms of the real boards its cards live on.
  function syntheticName() {
    var cols = document.getElementById("columns");
    return cols && cols.classList.contains("synthetic") && cols.dataset.board ? cols.dataset.board : null;
  }
  function boardRoom() {
    var b = boardId(), s = syntheticName();
    return b ? "board:" + b : s ? "synthetic:" + s : null;
  }

  function send(message) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
  }

  // ------------------------------------------------------------ connection
  function connect() {
    var url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/live";
    ws = new WebSocket(url);
    ws.onopen = function () {
      backoff = 500;
      send({ type: "hello", client: me.client, user: me.user, name: me.name,
             rooms: Array.from(desiredRooms()), last_seq: seq });
      rooms = desiredRooms();
      viewing = null;
      syncView();
      clearInterval(pingTimer);
      pingTimer = setInterval(function () { send({ type: "ping" }); }, PING_MS);
    };
    ws.onmessage = function (evt) {
      var m;
      try { m = JSON.parse(evt.data); } catch (e) { return; }
      try { handle(m); } catch (e) { console.error("live: could not apply", m, e); }
    };
    ws.onclose = function (evt) {
      connected = false;
      clearInterval(pingTimer);
      // Leases and presence end with the socket; the server has already released them.
      peersByRoom = {}; leases = {}; drags = {}; cursors = {};
      Object.keys(held).forEach(function (k) { delete held[k]; });
      renderAll();
      if (evt.code === 4000) return;  // replaced by a newer connection of this page
      if (!downTimer) {  // from the first disconnect, not each failed retry: a blip is not worth a banner
        downTimer = setTimeout(function () {
          banner("Live updates paused: reconnecting… Your edits still save; others' changes appear when it's back.",
                 null, "connection");
        }, 3000);
      }
      setTimeout(connect, backoff);
      backoff = Math.min(backoff * 2, 10000);
    };
  }

  function desiredRooms() {
    var want = new Set(), b = boardRoom(), c = panelCard();
    if (b) want.add(b);
    if (c) want.add("card:" + c);
    if (syntheticName()) {
      document.querySelectorAll("#columns .tile[data-board]").forEach(function (t) { want.add("board:" + t.dataset.board); });
    }
    return want;
  }

  // Join/leave rooms and announce the open card whenever the page changes.
  function syncRooms() {
    var want = desiredRooms();
    want.forEach(function (r) { if (!rooms.has(r)) send({ type: "join", room: r, last_seq: seq }); });
    rooms.forEach(function (r) { if (!want.has(r)) send({ type: "leave", room: r }); });
    rooms = want;
    syncView();
  }
  function syncView() {
    var c = panelCard();
    if (c !== viewing) {
      viewing = c;
      send({ type: "view", card: c });
      releaseStale();
    }
  }

  // ------------------------------------------------------------ messages
  function handle(m) {
    switch (m.type) {
      case "welcome":
        connected = true;
        clearTimeout(downTimer);
        downTimer = null;
        clearBanner("connection");
        me.colour = m.colour;
        if (seq === null) seq = m.seq;
        renderAll();
        break;
      case "board_changed":  // a curation step on this synthetic board, by someone else
        if (m.by && m.by.client === me.client) return;
        banner(m.by.name + " " + m.what + ".", "Reload to see it", "curation");
        break;
      case "op":
        seq = Math.max(seq || 0, m.seq);
        if (m.by && m.by.client === me.client) return;  // our own change: already applied from the HTTP response
        applyOp(m);
        break;
      case "peers":  // everyone in a room, on joining it
        peersByRoom[m.room] = {};
        m.peers.forEach(function (p) { peersByRoom[m.room][p.client] = p; });
        renderPresence();
        break;
      case "peers_delta":  // who changed or left since the last tick
        var inRoom = peersByRoom[m.room] || (peersByRoom[m.room] = {});
        m.set.forEach(function (p) { inRoom[p.client] = p; });
        m.gone.forEach(function (id) { delete inRoom[id]; });
        renderPresence();
        break;
      case "lease":
        if (m.holder && m.holder.client !== me.client) leases[m.key] = m.holder; else delete leases[m.key];
        renderLeases();
        break;
      case "denied":
        leases[m.key] = m.holder;
        delete held[m.key];
        renderLeases();
        if (window.toast) window.toast(m.key.slice(-9) === ":position"
          ? m.holder.name + " is moving this card; your move will be undone."
          : m.holder.name + " is editing this right now; your text stays in the box.", "info");
        break;
      case "drag":
        if (m.phase === "end") delete drags[m.by.client];
        else drags[m.by.client] = { by: m.by, card: m.card, list: m.list, index: m.index, phase: m.phase };
        renderDrags();
        break;
      case "cursors":  // this room's cursor moves since the last tick
        m.moves.forEach(function (c) {
          if (c.by.client === me.client) return;
          if (c.x === null || c.x === undefined) delete cursors[c.by.client];
          else cursors[c.by.client] = { by: c.by, x: c.x, y: c.y };
        });
        renderCursors();
        break;
      case "resync":
        refetchBoard();
        refreshPanel(null);
        break;
    }
  }

  // ------------------------------------------------------------ applying ops
  function filtersActive() {
    var f = document.querySelector(".board-bar .filters");
    if (!f) return false;
    var get = function (n) { var el = f.querySelector("[name=" + n + "]"); return el ? el.value : ""; };
    return !!(get("q") || get("label") || get("member") || (get("status") && get("status") !== "open"));
  }

  function refetchBoard() {
    if (!boardId()) return;
    if (document.body.classList.contains("dragging")) { pendingRefetch = true; return; }
    htmx.trigger(document.body, "boardChanged");
  }
  var pendingRefetch = false;

  function applyOp(m) {
    if (boardId() === m.board) {
      if (filtersActive()) refetchBoard();  // only the server knows what the filter shows
      else placeTile(m);
    } else if (syntheticName()) {
      // Placements here are derived by rules: flag the card and offer a rebuild, never guess its column.
      var tile = document.getElementById("tile-" + m.card);
      if (tile) {
        flash(tile, m.by);
        banner((m.by && m.by.name || "Someone") + " " + m.what + " a card on this board since it was built.", "Reload");
      }
    }
    if (panelCard() === m.card) refreshPanel(m);
  }

  // One banner under the top bar for things this page can't apply in place.
  function banner(text, action, kind) {
    var box = document.getElementById("live-banner");
    if (!box) {
      box = el("div", "live-banner");
      box.id = "live-banner";
      box.setAttribute("role", "status");
      document.body.appendChild(box);
    }
    box.dataset.kind = kind || "";
    box.innerHTML = "";
    box.appendChild(el("span", null, text));
    if (action) {
      var b = el("button", "small", action);
      b.type = "button";
      b.onclick = function () { location.reload(); };
      box.appendChild(b);
    }
    var close = el("button", "icon small", "✕");
    close.type = "button";
    close.title = "Dismiss";
    close.onclick = function () { box.remove(); };
    box.appendChild(close);
  }
  function clearBanner(kind) {
    var box = document.getElementById("live-banner");
    if (box && (!kind || box.dataset.kind === kind)) box.remove();
  }

  function placeTile(m) {
    var old = document.getElementById("tile-" + m.card);
    if (old && (old.classList.contains("sortable-chosen") || old.classList.contains("sortable-ghost"))) {
      pendingRefetch = true;  // never pull a tile out from under our own drag
      return;
    }
    if (!m.visible || !m.tile) {
      if (old) old.remove();
      window.updateCounts && window.updateCounts();
      return;
    }
    var list = document.querySelector('#columns .cards[data-list-id="' + m.list + '"]');
    if (!list) { refetchBoard(); return; }
    var holder = document.createElement("div");
    holder.innerHTML = m.tile.trim();
    var tile = holder.firstElementChild;
    if (old) {
      tile.classList.toggle("selected", old.classList.contains("selected"));
      old.remove();
    }
    var after = m.after && document.getElementById("tile-" + m.after);
    if (after && after.parentNode === list) after.after(tile);
    else if (m.after) list.appendChild(tile);  // its neighbour is not on this page: best effort, at the end
    else list.insertBefore(tile, list.firstElementChild);
    htmx.process(tile);
    window.updateCounts && window.updateCounts();
    flash(tile, m.by);
    renderLeases();
    renderPresence();
  }

  function flash(el, by) {
    el.style.setProperty("--live-colour", (by && by.colour) || "var(--accent)");
    el.classList.remove("live-flash");
    void el.offsetWidth;
    el.classList.add("live-flash");
    if (by && by.name) {
      var tag = document.createElement("span");
      tag.className = "live-tag fading";
      tag.textContent = by.name;
      el.appendChild(tag);
      setTimeout(function () { tag.remove(); }, 2500);
    }
  }

  // An open panel follows changes, unless this page is in the middle of an edit:
  // then it offers a reload instead of discarding what was typed.
  function refreshPanel(m) {
    var c = panelCard();
    if (!c) return;
    if (editingHere()) {
      var inner = document.querySelector("#panel .panel-inner");
      if (inner && !inner.querySelector(".live-stale")) {
        var note = document.createElement("div");
        note.className = "live-stale";
        note.innerHTML = "";
        note.appendChild(document.createTextNode("Changed by " + ((m && m.by && m.by.name) || "someone") + " while you edit. "));
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "link small";
        btn.textContent = "Reload (discards your unsaved text)";
        btn.onclick = function () { htmx.ajax("GET", "/c/" + c, { target: "#panel", swap: "innerHTML" }); };
        note.appendChild(btn);
        inner.insertBefore(note, inner.firstChild.nextSibling);
      }
      return;
    }
    htmx.ajax("GET", "/c/" + c, { target: "#panel", swap: "innerHTML" });
  }

  // ------------------------------------------------------------ leases (field editing)
  function fieldsOf(card) {
    var form = document.querySelector('#panel .panel-inner[data-card-id="' + card + '"] form.card-edit');
    if (!form) return null;
    return { form: form, name: form.querySelector("input[name=name]"), description: form.querySelector("textarea[name=description]") };
  }
  function dirty(el) { return !!el && el.value !== el.defaultValue; }
  function editingHere() {
    var c = panelCard(), f = c && fieldsOf(c);
    if (!f) return false;
    return dirty(f.name) || dirty(f.description) || f.form.classList.contains("editing") ||
      document.activeElement === f.name || document.activeElement === f.description;
  }

  function touch(key) {
    var h = held[key];
    if (h) { h.lastActive = Date.now(); return; }
    if (leases[key]) { renderLeases(); return; }  // someone else holds it
    held[key] = { lastActive: Date.now() };
    send({ type: "lease", key: key, op: "acquire" });
  }
  function release(key) {
    if (!held[key]) return;
    delete held[key];
    send({ type: "lease", key: key, op: "release" });
  }
  // Leases whose field is no longer being edited here (saved, cancelled, panel closed).
  function releaseStale() {
    Object.keys(held).forEach(function (key) {
      var parts = key.split(":"), f = fieldsOf(parts[1]), el = f && f[parts[2]];
      var active = el && (dirty(el) || document.activeElement === el ||
        (parts[2] === "description" && f.form.classList.contains("editing")));
      if (parts[2] !== "position" && !active) release(key);
    });
  }
  setInterval(function () {
    var now = Date.now();
    Object.keys(held).forEach(function (key) {
      if (key.slice(-9) === ":position") return;  // drags renew with every slot change
      if (now - held[key].lastActive > IDLE_MS) release(key);  // idle: let others edit
      else send({ type: "lease", key: key, op: "renew" });
    });
    releaseStale();
  }, RENEW_MS);

  function leaseKey(el) {
    var inner = el.closest && el.closest("#panel .panel-inner[data-card-id]");
    if (!inner || !el.name || (el.name !== "name" && el.name !== "description")) return null;
    return "card:" + inner.dataset.cardId + ":" + el.name;
  }
  ["focusin", "input"].forEach(function (type) {
    document.addEventListener(type, function (evt) {
      var key = leaseKey(evt.target);
      if (key) touch(key);
    });
  });
  document.addEventListener("focusout", function () { setTimeout(releaseStale, 1500); });

  // ------------------------------------------------------------ drags
  document.addEventListener("live:drag", function (evt) {
    var d = evt.detail, room = boardRoom();
    if (!room) return;
    if (d.phase === "start") held["card:" + d.card + ":position"] = { lastActive: Date.now() };
    if (d.phase === "end") {
      delete held["card:" + d.card + ":position"];
      if (pendingRefetch) { pendingRefetch = false; setTimeout(refetchBoard, 300); }
    }
    send({ type: "drag", card: d.card, phase: d.phase, list: d.list, index: d.index, room: room });
  });

  // An edit the server refused (someone else holds the field or card): show the truth again.
  document.addEventListener("htmx:responseError", function (evt) {
    if (evt.detail.xhr && evt.detail.xhr.status === 409) { refetchBoard(); }
  });

  // ------------------------------------------------------------ cursors
  var lastCursor = 0, cursorOut = null;
  document.addEventListener("mousemove", function (evt) {
    var cols = document.getElementById("columns"), room = boardRoom();
    if (!cols || !room) return;
    var r = cols.getBoundingClientRect();
    var inside = evt.clientX >= r.left && evt.clientX <= r.right && evt.clientY >= r.top && evt.clientY <= r.bottom;
    var now = Date.now();
    if (!inside) {
      if (cursorOut !== null) { cursorOut = null; send({ type: "cursor", room: room, x: null, y: null }); }
      return;
    }
    if (now - lastCursor < CURSOR_MS) return;
    lastCursor = now;
    var x = (evt.clientX - r.left + cols.scrollLeft) / cols.scrollWidth;
    var y = (evt.clientY - r.top + cols.scrollTop) / Math.max(cols.scrollHeight, 1);
    var key = x.toFixed(3) + "," + y.toFixed(3);
    if (key === cursorOut) return;
    cursorOut = key;
    send({ type: "cursor", room: room, x: +x.toFixed(4), y: +y.toFixed(4) });
  });

  // ------------------------------------------------------------ rendering
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function initials(name) { return (name || "?").split(/\s+/).map(function (w) { return w[0]; }).join("").slice(0, 2).toUpperCase(); }
  // Initials in whichever of near-black or white contrasts more with the person's colour.
  function inkFor(hex) {
    var m = /^#([0-9a-f]{6})$/i.exec(hex || "");
    if (!m) return "#fff";
    var lin = [0, 2, 4].map(function (i) {
      var c = parseInt(m[1].slice(i, i + 2), 16) / 255;
      return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
    });
    var lum = 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
    return (1.05 / (lum + 0.05)) >= ((lum + 0.05) / 0.0556) ? "#fff" : "#111";  // vs white; vs #111 (L 0.0056 + 0.05)
  }
  function avatar(p, extra) {
    var a = el("span", "live-avatar" + (extra ? " " + extra : ""), initials(p.name));
    a.style.background = p.colour;
    a.style.color = inkFor(p.colour);
    a.title = p.name + (p.card ? " · has a card open" : "");
    return a;
  }

  function renderAll() { renderPresence(); renderLeases(); renderDrags(); renderCursors(); }

  function renderPresence() {
    var bar = document.getElementById("live");
    if (!bar) return;
    bar.hidden = false;
    bar.innerHTML = "";
    var dot = el("span", "live-dot " + (connected ? "on" : "off"));
    dot.title = connected ? "Live: changes by others appear as they happen" : "Reconnecting…";
    bar.appendChild(dot);
    var room = boardRoom() || (panelCard() ? "card:" + panelCard() : null);
    var seen = {};
    Object.values(peersByRoom[room] || {}).forEach(function (p) {
      if (p.client === me.client || seen[p.user] || p.user === me.user) return;
      seen[p.user] = true;
      bar.appendChild(avatar(p));
    });
    var mine = avatar({ name: me.name, colour: me.colour || "var(--muted)" }, "me");
    mine.title = "You are “" + me.name + "” to others. Click to change.";
    mine.setAttribute("role", "button");
    mine.tabIndex = 0;
    mine.onclick = rename;
    bar.appendChild(mine);

    // Who has which card open, on the board's tiles.
    document.querySelectorAll(".tile .live-viewers").forEach(function (v) { v.remove(); });
    Object.values(peersByRoom[boardRoom()] || {}).forEach(function (p) {
      if (!p.card || p.client === me.client) return;
      var tile = document.getElementById("tile-" + p.card);
      if (!tile) return;
      var box = tile.querySelector(".live-viewers") || tile.appendChild(el("span", "live-viewers"));
      box.appendChild(avatar(p, "small"));
    });
  }

  function rename() {
    var name = prompt("Your name as others see it:", me.name);
    if (!name || !name.trim()) return;
    me.name = name.trim().slice(0, 40);
    try { localStorage.setItem("live.name", me.name); } catch (e) { /* private mode: this page only */ }
    send({ type: "rename", name: me.name });
    renderPresence();
  }

  function renderLeases() {
    // Tiles: who is moving or editing them.
    document.querySelectorAll(".tile.live-locked, .tile.live-editing").forEach(function (t) {
      t.classList.remove("live-locked", "live-editing");
      t.style.removeProperty("--live-colour");
      var tag = t.querySelector(".live-tag:not(.fading)");
      if (tag) tag.remove();
    });
    Object.keys(leases).forEach(function (key) {
      var parts = key.split(":"), holder = leases[key], tile = document.getElementById("tile-" + parts[1]);
      if (!tile || !holder) return;
      tile.style.setProperty("--live-colour", holder.colour);
      tile.classList.add(parts[2] === "position" ? "live-locked" : "live-editing");
      if (!tile.querySelector(".live-tag:not(.fading)")) {
        tile.appendChild(el("span", "live-tag", holder.name + (parts[2] === "position" ? " is moving this" : " is editing")));
      }
    });
    // The open panel: fields someone else holds are read-only, with their name.
    var c = panelCard(), f = c && fieldsOf(c);
    if (!f) return;
    ["name", "description"].forEach(function (field) {
      var input = f[field], holder = leases["card:" + c + ":" + field];
      if (!input) return;
      input.readOnly = !!holder;
      var note = f.form.querySelector('.live-held[data-field="' + field + '"]');
      if (field === "description") {  // the Edit toggle opens the editor: not while someone else holds it
        f.form.querySelectorAll(".row.between button, .description-view").forEach(function (b) {
          if (b.tagName === "BUTTON") b.disabled = !!holder; else b.classList.toggle("live-readonly", !!holder);
        });
      }
      if (holder) {
        if (!note) {
          note = el("div", "live-held");
          note.dataset.field = field;
          var anchor = field === "name" ? input : f.form.querySelector(".description-view") || input;
          anchor.insertAdjacentElement(field === "name" ? "afterend" : "beforebegin", note);
        }
        note.style.setProperty("--live-colour", holder.colour);
        note.textContent = "✎ " + holder.name + " is editing the " + (field === "name" ? "title" : "description");
      } else if (note) note.remove();
    });
    var save = f.form.querySelector("button[type=submit]");
    if (save) save.disabled = !!(leases["card:" + c + ":name"] && dirty(f.name)) ||
      !!(leases["card:" + c + ":description"] && dirty(f.description));
  }

  function renderDrags() {
    document.querySelectorAll(".live-ghost").forEach(function (g) { g.remove(); });
    document.querySelectorAll(".tile.live-dragged").forEach(function (t) { t.classList.remove("live-dragged"); });
    Object.keys(drags).forEach(function (cid) {
      var d = drags[cid], tile = document.getElementById("tile-" + d.card);
      if (tile) { tile.classList.add("live-dragged"); tile.style.setProperty("--live-colour", d.by.colour); }
      if (d.phase !== "over" || !d.list) return;
      var list = document.querySelector('#columns .cards[data-list-id="' + d.list + '"]');
      if (!list) return;
      var ghost = el("div", "live-ghost", d.by.name);
      ghost.style.setProperty("--live-colour", d.by.colour);
      var tiles = Array.from(list.children).filter(function (t) { return t.classList.contains("tile") && t !== tile; });
      var before = tiles[d.index];
      list.insertBefore(ghost, before || null);
    });
  }

  function renderCursors() {
    var cols = document.getElementById("columns");
    document.querySelectorAll(".live-cursor").forEach(function (c) {
      if (!cursors[c.dataset.client] || !cols || !cols.contains(c)) c.remove();
    });
    if (!cols) return;
    Object.keys(cursors).forEach(function (cid) {
      var c = cursors[cid], mark = cols.querySelector('.live-cursor[data-client="' + cid + '"]');
      if (!mark) {
        mark = el("div", "live-cursor");
        mark.dataset.client = cid;
        mark.appendChild(el("span", "live-cursor-name", c.by.name));
        cols.appendChild(mark);
      }
      mark.style.setProperty("--live-colour", c.by.colour);
      mark.style.transform = "translate(" + Math.round(c.x * cols.scrollWidth) + "px," + Math.round(c.y * cols.scrollHeight) + "px)";
    });
  }

  // ------------------------------------------------------------ page changes
  // Columns re-rendered (filter, refetch) or panel opened/closed: re-join rooms and redraw overlays.
  document.addEventListener("htmx:afterSettle", function () { syncRooms(); renderAll(); });
  document.addEventListener("DOMContentLoaded", function () {
    var panel = document.getElementById("panel");
    if (panel) new MutationObserver(function () { syncRooms(); renderLeases(); }).observe(panel, { childList: true });
    connect();
  });
})();
