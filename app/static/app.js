"use strict";
const main = document.getElementById("main");
let timer, page = 0;              // page: goes up on each visit, so late answers are dropped
let last = { q: "", type: "all", data: null };
let shelf = { sort: "new", n: 10 };

// Build elements from text only. Release names come from strangers, so nothing is ever parsed as HTML.
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat().filter((x) => x != null && x !== false));
  return el;
}

async function api(path, method = "GET", body) {
  const raw = body instanceof Blob;
  const r = await fetch("/api/" + path, {
    method,
    headers: { "X-Aniarr": "1", ...(body && !raw ? { "Content-Type": "application/json" } : {}) },
    body: raw ? body : body && JSON.stringify(body),
  }).catch(() => { throw new Error("Aniarr is not answering. Is the container running?"); });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "That did not work (error " + r.status + ").");
  return d;
}

let toastTimer;
function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.textContent = ""; }, 6000);
}

// Run an action from a button: block double clicks and show any error.
const act = (fn) => async (ev) => {
  const b = ev.currentTarget;
  b.disabled = true;
  try { await fn(b); } catch (e) { toast(e.message); }
  b.disabled = false;
};

const size = (n) => n >= 1e9 ? (n / 1e9).toFixed(1) + " GB" : n > 0 ? Math.max(1, Math.round(n / 1e6)) + " MB" : "";
const speed = (n) => n >= 1e6 ? (n / 1e6).toFixed(1) + " MB/s" : Math.round(n / 1e3) + " KB/s";
const time = (s) => s >= 8640000 ? "" : s >= 3600 ? Math.round(s / 3600) + " h left" : s >= 60 ? Math.round(s / 60) + " min left" : s + " s left";
const plural = (n, w) => n + " " + w + (n === 1 ? "" : "s");
const poster = (src, large) => src ? h("img", { class: "poster" + (large ? " large" : ""), src, alt: "" }) : h("div", { class: "poster" + (large ? " large" : "") });

// ---------- search ----------

function searchPage() {
  const mine = page;
  const out = h("div", { class: "stack", "aria-live": "polite" });
  const q = h("input", { id: "q", type: "search", class: "big grow", placeholder: "Show, anime or movie", value: last.q, autocomplete: "off" });
  const types = h("div", { class: "row", role: "group", "aria-label": "Type" });
  const drawTypes = () => types.replaceChildren(...[["all", "All"], ["anime", "Anime"], ["tv", "TV"], ["movies", "Movies"]].map(([k, l]) =>
    h("button", { type: "button", "aria-pressed": String(last.type === k), onclick: () => { last.type = k; drawTypes(); if (q.value.trim()) go(); } }, l)));
  let n = 0;
  async function go() {
    const id = ++n;
    last.q = q.value.trim();
    if (last.about && last.about.title !== last.q) last.about = null;
    if (!last.q) { last.data = null; q.focus(); return browse(out); }
    clearTimeout(timer);
    out.replaceChildren(h("p", { class: "soft" }, "Searching…"));
    try {
      const d = await api("search?" + new URLSearchParams({ q: last.q, type: last.type }));
      if (id !== n || mine !== page) return;
      last.data = d;
      results(out, d);
    } catch (e) { if (id === n) out.replaceChildren(h("p", { class: "bad" }, e.message)); }
  }
  drawTypes();
  main.replaceChildren(
    h("form", { class: "stack", onsubmit: (e) => { e.preventDefault(); go(); } },
      h("h1", {}, h("label", { for: "q" }, "What are you looking for?")),
      h("div", { class: "row" }, q, h("button", { class: "big main" }, "Search")), types),
    out);
  if (last.data) results(out, last.data);
  else if (last.q) go();
  else { q.focus({ preventScroll: true }); browse(out); }
}

// The shelf of titles that are on nekoBT now.
function browse(out) {
  const mine = page;
  let run = 0;
  const grid = h("div", { class: "cards" }), note = h("p", { class: "soft", role: "status" }, "Loading what is on nekoBT…");
  const more = h("button", { hidden: true, onclick: act(async () => { shelf.n += 10; await load(); }) }, "Show more");
  const tabs = h("div", { class: "row", role: "group", "aria-label": "Order" });
  const drawTabs = () => tabs.replaceChildren(...[["new", "Newest"], ["popular", "Most shared"]].map(([k, l]) =>
    h("button", { type: "button", "aria-pressed": String(shelf.sort === k), onclick: () => { shelf = { sort: k, n: 10 }; drawTabs(); grid.replaceChildren(); more.hidden = true; note.textContent = "Loading what is on nekoBT…"; load(); } }, l)));
  const shown = () => mine === page && out.contains(grid);
  const drawn = new Map();
  async function load() {
    const id = ++run;
    clearTimeout(timer);
    let d;
    try { d = await api("browse?" + new URLSearchParams(shelf)); } catch (e) { if (id === run && shown()) note.textContent = e.message; return; }
    if (id !== run || !shown()) return;
    if (d.off) return out.replaceChildren();
    note.textContent = d.items.length ? "" : "Nothing to show right now.";
    d.items.forEach((c, i) => {
      const key = JSON.stringify(c), old = grid.children[i];
      if (old && drawn.get(old) === key) return;          // leave finished cards alone, so they do not flicker
      const el = card(c);
      drawn.set(el, key);
      if (old) { const f = old.contains(document.activeElement); old.replaceWith(el); if (f) el.focus(); } else grid.append(el);
    });
    more.hidden = !d.more;
    if (d.items.some((c) => c.pending)) timer = setTimeout(load, 1500);
  }
  drawTabs();
  out.replaceChildren(h("div", { class: "row" }, h("h2", { class: "grow" }, "On nekoBT now"), tabs), note, grid, h("div", {}, more));
  load();
}

function card(c) {
  const art = h("div", { class: "art" + (c.pending ? " wait" : "") }, h("span", { "aria-hidden": "true" }, c.pending ? "" : c.title));
  if (c.image) art.append(h("img", { src: c.image, alt: "", loading: "lazy", referrerpolicy: "no-referrer", onerror: (e) => e.target.remove() }));
  return h("a", { class: "card", href: "#media/" + c.id }, art, h("strong", {}, c.title), h("span", { class: "soft small" }, c.note || String(c.year)));
}

// A card leads to the show page, or to a search when there is no episode list (movies, for example).
async function mediaPage(id) {
  const mine = page, d = await api("media/" + id);
  if (mine !== page) return;
  if (!d.show) last = { q: d.title, type: "all", data: null, about: d };
  location.replace(d.show ? "#show/" + d.show : "#search");
}

function results(out, d) {
  const of = (k) => d.releases.filter((r) => r.kind === k);
  const kids = d.errors.map((e) => h("p", { class: "bad" }, e));
  if (last.about) kids.unshift(h("div", { class: "box row top" }, poster(last.about.image, true), h("div", { class: "grow stack" },
    h("h2", {}, last.about.title), last.about.year && h("p", { class: "soft" }, String(last.about.year)), description(last.about.text))));
  if (d.shows.length) kids.push(h("h2", {}, d.shows.length > 1 ? "Matching shows" : "Matching show"), ...d.shows.map((s) =>
    h("div", { class: "box row" }, poster(s.image),
      h("div", { class: "grow" }, h("strong", {}, s.name), h("div", { class: "soft" }, s.year || "")),
      h("a", { class: "btn main", href: "#show/" + s.id }, "Choose seasons"))));
  for (const [k, label, open] of [["pack", "Season packs", true], ["movie", "Movies", true], ["other", "Other", true], ["episode", "Single episodes", false]]) {
    const rows = of(k);
    if (!rows.length) continue;
    const t = table(rows);
    if (open || rows.length === d.releases.length) kids.push(h("h2", {}, label), t);
    else {
      t.hidden = true;
      kids.push(h("div", {}, h("button", { type: "button", "aria-expanded": "false", onclick: (e) => {
        t.hidden = !t.hidden; e.currentTarget.setAttribute("aria-expanded", String(!t.hidden));
      } }, label + " (" + rows.length + ")")), t);
    }
  }
  if (!d.releases.length) kids.push(h("p", { class: "soft" }, d.errors.length ? "No releases found on the sites that answered."
    : "No releases found. Try fewer words, or add another torrent site in Settings."));
  if (d.shows.length) kids.push(credit());
  out.replaceChildren(...kids);
}

const credit = (url) => h("p", { class: "soft small" }, url ? "Episode list from " : "Show details from ", h("a", { href: url || "https://www.tvmaze.com", rel: "noopener", target: "_blank" }, "TVmaze"));

function table(rows) {
  return h("div", { class: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Release"), h("th", { scope: "col" }, "Quality"), h("th", { scope: "col" }, "Audio"), h("th", { scope: "col", class: "num" }, "Size"),
      h("th", { scope: "col", class: "num" }, "Seeds"), h("th", { scope: "col" }, h("span", { class: "sr" }, "Action")))),
    h("tbody", {}, rows.map((r) => h("tr", {},
      h("th", { scope: "row" }, r.title, h("div", { class: "soft small" }, r.site)),
      h("td", {}, r.resolution ? r.resolution + "p" : ""), h("td", {}, r.audio), h("td", { class: "num" }, size(r.size)), h("td", { class: "num" }, r.seeds == null ? "?" : String(r.seeds)),
      h("td", {}, h("button", { onclick: act(async (b) => {
        const g = await api("grab", "POST", { id: r.id });
        if (g.warning) toast("Added. " + g.warning);
        b.replaceWith(h("span", { class: "soft" }, "Added"));
      }) }, "Download")))))));
}

// Long descriptions start folded.
function description(text) {
  if (!text) return null;
  const p = h("p", { class: "about" }, text);
  if (text.length < 320) return p;
  p.classList.add("fold");
  const b = h("button", { type: "button", class: "link", "aria-expanded": "false", onclick: () => {
    const open = !p.classList.toggle("fold");
    b.textContent = open ? "Show less" : "Read more"; b.setAttribute("aria-expanded", String(open));
  } }, "Read more");
  return h("div", {}, p, b);
}

// ---------- shows ----------

async function showsPage() {
  const mine = page, list = await api("shows");
  if (mine !== page) return;
  main.replaceChildren(h("h1", {}, "Shows"), list.length ? h("div", { class: "stack" }, list.map((s) =>
    h("div", { class: "box row" }, poster(s.image),
      h("div", { class: "grow" }, h("strong", {}, s.name), h("div", { class: "soft" }, s.have + " of " + plural(s.want, "episode")), h("div", { class: "soft" }, s.status), s.warning && h("div", { class: "bad" }, s.warning)),
      h("a", { class: "btn", href: "#show/" + s.id }, "Open"))))
    : h("p", { class: "soft" }, "Nothing here yet. ", h("a", { href: "#search" }, "Search for a show"), " and choose its seasons."));
}

async function showPage(id) {
  const mine = page;
  let d = await api("shows/" + id);
  if (mine !== page) return;
  const on = new Set(d.seasons.filter((s) => s.on).map((s) => s.n));
  const names = h("input", { id: "names", value: d.aliases.join(", ") });
  const status = h("p", { role: "status", class: "soft" });
  const warning = h("p", { role: "status", class: "warn" });
  const list = h("div", { class: "stack" });
  const getBtn = h("button", { class: "main", onclick: act(async () => {
    if (!on.size) throw new Error("Select at least one season.");
    await api("shows/" + id, "POST", { seasons: [...on], aliases: names.value.split(",") });
    await refresh();
  }) }, "Get selected seasons");
  const stop = h("button", { onclick: act(async () => {
    await api("shows/" + id, "DELETE");
    toast("Stopped tracking. Your files and downloads are untouched.");
    location.hash = "shows";
  }) }, "Stop tracking");
  const label = { done: "downloaded", getting: "downloading", missing: "missing", upcoming: "not aired", removed: "removed" };
  const cover = h("div", {}, poster(d.image, true)), about = h("div", { class: "stack" });
  api("shows/" + id + "/about").then((a) => {
    if (mine !== page) return;
    if (a.image) {
      const img = poster(a.image, true);
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => cover.replaceChildren(poster(d.image, true)), { once: true });
      cover.replaceChildren(img);
    }
    const facts = [a.score ? "Scored " + a.score + " out of 10" : "", a.genres.join(", ")].filter(Boolean).join(". ");
    about.replaceChildren(...[facts && h("p", { class: "soft" }, facts), description(a.text),
      a.source && h("p", { class: "soft small" }, "Details from ", a.url ? h("a", { href: a.url, target: "_blank", rel: "noopener" }, a.source) : a.source)].filter(Boolean));
  }).catch(() => { /* the page works without it */ });
  let drawn = "";
  function draw() {
    status.textContent = d.status || "Finds a pack for each season first, then the missing episodes.";
    warning.textContent = d.warning;
    stop.hidden = !d.tracked;
    if (drawn === JSON.stringify(d.seasons)) return;     // keep keyboard focus while polling
    const focus = document.activeElement?.dataset?.season;
    drawn = JSON.stringify(d.seasons);
    list.replaceChildren(...d.seasons.map((s) => {
      const have = s.episodes.filter((e) => e.state === "done").length, out = s.episodes.filter((e) => e.state !== "upcoming").length;
      return h("section", { class: "box stack" },
        h("div", { class: "row" },
          h("label", { class: "row" }, h("input", { type: "checkbox", checked: on.has(s.n), "data-season": s.n, onchange: (e) => { e.target.checked ? on.add(s.n) : on.delete(s.n); } }), h("strong", {}, "Season " + s.n)),
          h("span", { class: "grow soft small" }, s.packs.length ? "Pack: " + s.packs.join(", ") : ""),
          h("span", {}, have + " of " + out)),
        h("div", { class: "eps" }, s.episodes.map((e) => h("div", { class: "ep " + e.state, title: e.name + " (" + label[e.state] + ")", role: "img", "aria-label": "Episode " + e.e + ", " + label[e.state] }, String(e.e)))));
    }));
    if (focus) list.querySelector(`[data-season="${focus}"]`)?.focus();
  }
  async function refresh() {
    const x = await api("shows/" + id);
    if (mine === page) { d = x; draw(); }
  }
  main.replaceChildren(
    h("div", { class: "row top" }, cover, h("div", { class: "grow stack" }, h("h1", {}, d.name),
      h("p", { class: "soft" }, [d.year, plural(d.seasons.length, "season")].filter(Boolean).join(", ")), about, h("div", { class: "row" }, getBtn, stop), status, warning)),
    list,
    h("div", { class: "row legend soft small" }, Object.entries(label).map(([k, v]) => h("span", { class: "row" }, h("span", { class: "ep " + k }), v[0].toUpperCase() + v.slice(1)))),
    h("div", { class: "field" }, h("label", { for: "names" }, "Other names to search for, separated by commas"), names,
      h("span", { class: "soft small" }, "Useful when a site lists the show under its Japanese name.")),
    credit(d.url));
  draw();
  poll(() => d.tracked && refresh(), 4000);
}

// ---------- downloads ----------

async function downloadsPage() {
  const mine = page;
  const totals = h("span", { class: "soft" }), port = h("p", { class: "soft small" }), list = h("div", {});
  const magnet = h("input", { id: "magnet", class: "grow", placeholder: "Paste a magnet link", autocomplete: "off" });
  const file = h("input", { type: "file", accept: ".torrent", hidden: true, onchange: async () => {
    try { for (const f of file.files) await api("add/file", "POST", f); toast("Added."); refresh(); } catch (e) { toast(e.message); }
    file.value = "";
  } });
  const rows = new Map();
  function line(t) {
    const p = Math.floor(t.progress * 100), stuck = ["stalledDL", "metaDL"].includes(t.state), stopped = /^(stopped|paused)/.test(t.state);
    if (t.state === "error" || t.state === "missingFiles") return ["There is a problem with the files on disk.", true];
    if (stopped) return [(p === 100 ? "Finished" : "Paused at " + p + "%") + ", " + size(t.size), false];
    if (p === 100) return ["Finished, " + size(t.size) + (t.up ? ", sharing at " + speed(t.up) : ""), false];
    if (t.state === "metaDL") return ["Looking for people who have this", false];
    if (stuck && !t.seeds) return ["No one is sharing this right now. At " + p + "% of " + size(t.size) + ".", true];
    if (t.state === "queuedDL") return ["Waiting its turn, " + size(t.size), false];
    return [[p + "% of " + size(t.size), speed(t.down), time(t.eta)].filter(Boolean).join(", "), false];
  }
  function item(t) {
    const kind = { pack: "Season pack. ", episode: "Episode. ", movie: "Movie. " };
    const info = h("div"), fill = h("div"), bar = h("div", { class: "bar", role: "progressbar", "aria-valuemin": 0, "aria-valuemax": 100, "aria-label": t.title }, fill);
    let cur = t;
    const post = (a) => api("downloads/" + t.hash + "/" + a, "POST").then(refresh);
    const pause = h("button", { onclick: act(() => post(/^(stopped|paused)/.test(cur.state) ? "start" : "stop")) });
    const other = h("button", { onclick: act(() => post("another")) }, "Try another release");
    const el = h("article", { class: "item" }, h("div", { class: "row" }, h("div", { class: "grow" }, h("strong", {}, t.title), info), other, pause,
      h("button", { onclick: () => removeDialog(cur, post) }, "Remove")), bar);
    return { el, set(x) {
      cur = x;
      const [text, bad] = line(x);
      info.className = bad ? "bad" : "soft";
      info.textContent = (kind[x.kind] || "") + (x.no_dub ? "Japanese audio, no English dub found. " : "") + text;
      fill.style.width = x.progress * 100 + "%";
      bar.setAttribute("aria-valuenow", Math.floor(x.progress * 100));
      pause.textContent = /^(stopped|paused)/.test(x.state) ? "Resume" : "Pause";
      other.hidden = !x.tracked || x.progress >= 1;
    } };
  }
  async function refresh() {
    let d;
    try { d = await api("downloads"); } catch (e) { totals.textContent = e.message; return; }
    if (mine !== page) return;
    totals.textContent = "Down " + speed(d.down) + ", up " + speed(d.up) + ", " + size(d.free) + " free";
    port.textContent = d.open || !d.items.length ? "" : "Nobody has connected to you on port " + d.port + " yet. If this message stays, forward that port on your router (TCP and UDP) to this machine for the best speeds.";
    const live = new Set(d.items.map((t) => t.hash));
    for (const [k, r] of rows) if (!live.has(k)) { r.el.remove(); rows.delete(k); }
    list.querySelector(".none")?.remove();
    d.items.forEach((t, i) => {
      if (!rows.has(t.hash)) rows.set(t.hash, item(t));
      const r = rows.get(t.hash);
      r.set(t);
      if (list.children[i] !== r.el) list.insertBefore(r.el, list.children[i] || null);
    });
    if (!d.items.length) list.append(h("p", { class: "soft none" }, "Nothing is downloading."));
  }
  main.replaceChildren(
    h("div", { class: "row" }, h("h1", { class: "grow" }, "Downloads"), totals), port,
    h("form", { class: "row", onsubmit: async (e) => {
      e.preventDefault();
      try { await api("add/magnet", "POST", { magnet: magnet.value }); magnet.value = ""; toast("Added."); refresh(); } catch (x) { toast(x.message); }
    } }, h("label", { class: "sr", for: "magnet" }, "Magnet link"), magnet, h("button", {}, "Add"),
      h("button", { type: "button", onclick: () => file.click() }, "Upload .torrent file"), file),
    list);
  await refresh();
  poll(refresh, 2000);
}

function removeDialog(t, post) {
  const done = t.progress >= 1;
  const go = (a) => act(async () => { await post(a); dlg.close(); });
  const dlg = h("dialog", { "aria-labelledby": "dt", onclose: () => dlg.remove() }, h("div", { class: "stack" },
    h("h2", { id: "dt" }, done ? "Remove this download?" : "Cancel this download?"), h("p", {}, t.title),
    h("p", { class: "soft" }, done ? "Removing it stops sharing. Deleting the files cannot be undone." : "The part that has downloaded is deleted."),
    h("div", { class: "row" }, done && h("button", { class: "main", onclick: go("remove") }, "Remove, keep files"),
      h("button", { class: "bad", onclick: go("delete") }, done ? "Delete files too" : "Cancel download"),
      h("button", { onclick: () => dlg.close() }, "Go back"))));
  document.body.append(dlg);
  dlg.showModal();
}

// ---------- space ----------

async function spacePage() {
  const mine = page;
  const now = h("div", { class: "stack" }), list = h("div", {}), done = h("div", { class: "stack" });
  const open = new Set(), picked = new Set();       // nothing is picked until the user does it
  let shown = 20, d, drawn = "";
  async function refresh() {
    const x = await api("space?" + new URLSearchParams([...open].map((p) => ["open", p])));
    if (mine !== page) return;
    d = x;
    draw();
  }
  const send = (path, body) => api("space/" + path, "POST", body || {}).then(refresh);
  const bar = h("div", {}), job = h("p", {}), stop = h("button", { onclick: act(() => send("cancel")) }, "Stop converting");
  const work = h("div", { class: "box stack", hidden: true }, job, h("div", { class: "bar", role: "progressbar", "aria-label": "Converting", "aria-valuemin": 0, "aria-valuemax": 100 }, bar), h("div", {}, stop));
  const sum = h("p", { class: "soft" });
  const chip = h("p", { class: "soft" });
  now.append(sum, chip, work);
  function draw() {
    sum.textContent = [d.saved > 0 ? "Saved " + size(d.saved) + " on " + plural(d.converted, "file") : "", size(d.free) + " free", d.scanning ? "Looking through your files…" : ""].filter(Boolean).join(". ").replace("….", "…");
    chip.textContent = !d.encoder ? "Checking for a graphics chip…" : d.chip ? "Converts with " + d.chip + " (" + (d.encoder === "qsv" ? "Quick Sync" : "VAAPI") + ")."
      : "Converts with the processor" + (d.cpu ? ", " + d.cpu : "") + ". No usable graphics chip was found.";
    work.hidden = !d.current && !d.queued;
    if (d.current) {
      const c = d.current, p = Math.floor(c.part * 100);
      job.textContent = (c.testing ? "Testing how small " + c.name + " can get" : "Converting " + c.name + ": " + p + "%" + (c.left ? ", " + time(c.left) : "") + (c.size ? ", about " + size(c.size) + " when done" : "")) + (d.queued ? ". " + d.queued + " more to go" : "") + ". Using the " + (d.current.with === "cpu" ? "processor" : "graphics chip" + (d.busy == null ? "" : ", " + d.busy + "% busy")) + ".";
      bar.style.width = p + "%";
      bar.parentNode.setAttribute("aria-valuenow", p);
    } else job.textContent = plural(d.queued, "file") + " waiting";
    const key = JSON.stringify([d.folders, d.recent, d.kept, shown, d.scanning]);
    if (key === drawn) return;
    drawn = key;
    const focus = document.activeElement?.dataset?.key;
    list.replaceChildren(...d.folders.slice(0, shown).map(folder),
      h("div", {}, d.folders.length > shown && h("button", { onclick: () => { shown += 20; draw(); } }, "Show more")));
    if (focus) [...list.querySelectorAll("[data-key]")].find((x) => x.dataset.key === focus)?.focus({ preventScroll: true });
    if (!d.folders.length) list.replaceChildren(h("p", { class: "soft" }, d.scanning ? "Looking through your files…" : "No videos found in your downloads folder."));
    done.replaceChildren(...(d.recent.length ? [h("h2", {}, "Converted"),
      d.kept.files ? h("div", { class: "row" }, h("p", { class: "grow soft" }, "The originals still take up " + size(d.kept.size) + ". They are deleted " + (d.keep_days ? plural(d.keep_days, "day") + " after converting." : "soon.")),
        h("button", { class: "bad", onclick: act(async () => { if (confirm("Delete all " + d.kept.files + " originals now? This cannot be undone.")) await send("drop"); }) }, "Delete originals now")) : null,
      ...d.recent.map((r) => h("div", { class: "row" }, h("span", { class: "grow" }, r.name, h("span", { class: "soft" }, " went from " + size(r.before) + " to " + size(r.after))),
        r.kept && h("button", { onclick: act(async () => { await send("restore", { path: r.path }); toast("The original is back."); }) }, "Put original back")))].filter(Boolean) : []));
  }
  function folder(f) {
    const isOpen = open.has(f.path);
    const pickable = f.files.filter((x) => x.state === "can" || x.state === "failed");
    const chosen = pickable.filter((x) => picked.has(x.path));
    const redraw = () => { drawn = ""; draw(); };
    return h("article", { class: "item" }, h("div", { class: "row" },
      h("div", { class: "grow" }, h("strong", {}, f.name),
        h("div", { class: "soft" }, size(f.size) + " in " + plural(f.count, "file") + ", " + size(f.size / f.count) + (f.count > 1 ? " each" : "")),
        h("div", { class: "soft small" }, [f.wait ? f.wait + " waiting or converting" : "", f.can ? plural(f.can, "file") + " could be smaller" : f.wait ? "" : "Already small"].filter(Boolean).join(", "))),
      h("button", { "data-key": "open:" + f.path, "aria-expanded": String(isOpen), onclick: act(async () => { isOpen ? open.delete(f.path) : open.add(f.path); drawn = ""; await refresh(); }) }, isOpen ? "Hide files" : "Choose files")),
    isOpen && h("div", { class: "files" }, f.files.map((x) => {
      const can = x.state === "can" || x.state === "failed";
      const facts = [size(x.size), x.height ? x.height + "p" : "", { h264: "H.264", hevc: "H.265", av1: "AV1", mpeg2video: "MPEG-2", vc1: "VC-1" }[x.codec] || x.codec, x.sound.join(" and ")].filter(Boolean).join(", ");
      return h("label", { class: "file" + (can ? "" : " soft") }, h("input", { type: "checkbox", "data-key": x.path, disabled: !can, checked: can && picked.has(x.path), onchange: (e) => { e.target.checked ? picked.add(x.path) : picked.delete(x.path); redraw(); } }),
        h("span", { class: "grow" }, x.name, h("div", { class: "small " + (x.state === "failed" ? "bad" : "soft") }, facts + (x.note ? ". " + x.note[0].toUpperCase() + x.note.slice(1) : ""))));
    }), pickable.length ? h("div", { class: "row" },
      h("button", { class: "main", disabled: !chosen.length, "data-key": "go:" + f.path, onclick: () => convertDialog(chosen) }, chosen.length ? "Make " + plural(chosen.length, "file") + " smaller (" + size(chosen.reduce((n, x) => n + x.size, 0)) + ")" : "Pick files to make smaller"),
      pickable.length > 1 && h("button", { "data-key": "all:" + f.path, onclick: () => { const all = chosen.length === pickable.length; pickable.forEach((x) => all ? picked.delete(x.path) : picked.add(x.path)); redraw(); } }, chosen.length === pickable.length ? "Clear" : "Select all " + pickable.length)) : null));
  }
  function convertDialog(files) {
    const dlg = h("dialog", { "aria-labelledby": "ct", onclose: () => dlg.remove() }, h("div", { class: "stack" },
      h("h2", { id: "ct" }, "Make " + plural(files.length, "file") + " smaller?"), h("p", {}, files.slice(0, 3).map((x) => x.name).join(", ") + (files.length > 3 ? " and " + (files.length - 3) + " more" : "")),
      h("p", { class: "soft" }, "The picture is converted to H.265. Surround sound, all languages and all subtitles stay."),
      d.keep_days && d.free < files.reduce((n, x) => n + x.size, 0) * 0.4 && h("p", { class: "warn" }, "You have " + size(d.free) + " free, and originals stay for " + plural(d.keep_days, "day") + ", so space may run out partway. In Settings, set Keep originals to Delete right away once you like the result."),
      h("p", { class: "soft" }, "If a file is still being shared, sharing stops for its whole torrent. " + (d.keep_days ? "Originals are kept for " + plural(d.keep_days, "day") + ", so the space comes free after that." : "Originals are deleted as soon as the new file passes its checks.")),
      h("div", { class: "row" }, h("button", { class: "main", onclick: act(async () => { await send("convert", { paths: files.map((x) => x.path) }); files.forEach((x) => picked.delete(x.path)); dlg.close(); }) }, "Convert"),
        h("button", { onclick: () => dlg.close() }, "Go back"))));
    document.body.append(dlg);
    dlg.showModal();
  }
  main.replaceChildren(h("h1", {}, "Space"), now, h("section", { class: "stack" }, h("h2", {}, "Biggest folders"), list), done);
  await refresh();
  poll(refresh, 2500);
}

// ---------- settings ----------

function siteState(i) {
  if (i.error) return h("div", { class: "state bad", role: "status" }, h("span", { class: "dot" }), "Not working. " + i.error);
  if (!i.checked) return h("div", { class: "state soft", role: "status" }, h("span", { class: "dot" }), "Not tested yet");
  const m = Math.floor((Date.now() / 1000 - i.checked) / 60);
  const ago = m < 1 ? "just now" : m < 60 ? plural(m, "minute") + " ago" : m < 1440 ? plural(Math.round(m / 60), "hour") + " ago" : plural(Math.round(m / 1440), "day") + " ago";
  return h("div", { class: "state good", role: "status" }, h("span", { class: "dot" }), "Working, answered in " + i.ping + " ms, tested " + ago);
}

async function settingsPage() {
  const mine = page, d = await api("settings");
  if (mine !== page) return;
  const s = d.settings;
  const text = (id, label, props) => h("div", { class: "field" }, h("label", { for: id }, label), h("input", { id, ...props }));
  const pick = (id, label, opts) => h("div", { class: "field" }, h("label", { for: id }, label),
    h("select", { id }, opts.concat(opts.some((o) => o[0] === s[id]) ? [] : [[s[id], String(s[id])]]).map(([v, l]) => h("option", { value: v, selected: s[id] === v }, l))));
  const val = (id) => document.getElementById(id).value;
  const site = (i) => {
    const key = h("input", { type: "password", class: "grow", "aria-label": "API key for " + i.name, placeholder: i.key ? "API key saved" : "API key, if you have one", autocomplete: "off" });
    return h("div", { class: "box stack" },
      h("div", {}, h("strong", {}, i.name), h("div", { class: "soft small" }, i.url), siteState(i)),
      h("div", { class: "row" }, !i.keyless && key,
        h("button", { onclick: act(async (b) => {
          const line = b.closest(".box").querySelector(".state");
          line.className = "state soft"; line.textContent = "Testing…";
          try { const r = await api("sites/" + i.id, "POST", { apikey: key.value || null }); if (key.value) { key.value = ""; key.placeholder = "API key saved"; }
            line.replaceWith(siteState({ ping: r.ping, checked: Date.now() / 1000 }));
          } catch (e) { line.replaceWith(siteState({ error: e.message })); }
        }) }, i.keyless ? "Test" : "Save and test"),
        h("button", { onclick: act(async () => { if (confirm("Remove " + i.name + "?")) { await api("sites/" + i.id, "DELETE"); route(); } }) }, "Remove")));
  };
  main.replaceChildren(h("div", { class: "cols" },
    h("section", { class: "stack" }, h("h1", {}, "Torrent sites"), d.sites.map(site),
      h("form", { class: "box stack", onsubmit: async (e) => {
        e.preventDefault();
        const b = e.target.querySelector("button");
        b.disabled = true;
        try { await api("sites", "POST", { name: val("sn"), url: val("su"), apikey: val("sk") }); toast("Site added."); route(); } catch (x) { toast(x.message); }
        b.disabled = false;
      } }, h("h2", {}, "Add a site"), text("sn", "Name", { required: true }),
        text("su", "Torznab address", { required: true, placeholder: "From the site, Prowlarr or Jackett" }),
        text("sk", "API key, if the site needs one", { type: "password", autocomplete: "off" }), h("div", {}, h("button", {}, "Test and add")))),
    h("form", { class: "stack", onsubmit: async (e) => {
      e.preventDefault();
      try { await api("settings", "POST", Object.fromEntries(Object.keys(s).map((k) => [k, val(k)]))); toast("Saved."); } catch (x) { toast(x.message); }
    } }, h("h1", {}, "Picking releases"),
      pick("resolution", "Quality", [[0, "Highest available"], [1080, "Up to 1080p"], [720, "Up to 720p"]]),
      h("p", { class: "soft small" }, "It takes the best quality it can find and goes down one step at a time until something turns up."),
      pick("small", "File size", [[1, "Prefer smaller files"], [0, "No preference"]]),
      h("p", { class: "soft small" }, "At the same quality, it picks H.265 and AV1 releases and avoids oversized disc copies."),
      pick("dub", "Anime audio", [[1, "English dub first, then Japanese"], [0, "No preference"]]),
      h("p", { class: "soft small" }, "English comes before quality: a 1080p dub wins over a 2160p Japanese release."),
      text("min_seeds", "Fewest seeds to accept", { type: "number", min: 0, value: s.min_seeds }),
      pick("pack_wait_hours", "Wait for a pack before getting single episodes", [[0, "Don't wait"], [24, "1 day"], [72, "3 days"], [168, "1 week"]]),
      pick("interval_minutes", "Check for missing episodes every", [[30, "30 minutes"], [120, "2 hours"], [720, "12 hours"]]),
      pick("stall_hours", "Swap a download that never starts after", [[6, "6 hours"], [24, "1 day"], [72, "3 days"], [0, "Never"]]),
      text("skip_words", "Skip releases containing", { value: s.skip_words }),
      h("h2", {}, "Making files smaller"),
      pick("convert_quality", "Picture", [[1, "Best looking"], [2, "Balanced"], [3, "Smallest"]]),
      h("p", { class: "soft small" }, "For a 24 minute episode in 1080p, Balanced aims for about 900 MB and Smallest for about 450 MB. Busy scenes can need more."),
      pick("keep_days", "Keep originals", [[0, "Delete right away"], [1, "1 day"], [7, "7 days"], [30, "30 days"]]),
      h("div", {}, h("button", { class: "main" }, "Save"))),
    updateBox()));
}

// ---------- updates ----------

function updateBox() {
  const box = h("div", { class: "stack" });
  const section = h("section", { class: "stack" }, h("h1", {}, "Updates"), box);
  function draw(u) {
    document.getElementById("update").hidden = !u.latest || u.failed;
    const again = h("button", { onclick: act(async () => draw(await api("update?force=true"))) }, "Check again");
    const mine = "You have build " + u.build + ".";
    if (u.source) return box.replaceChildren(h("p", { class: "soft" }, "This copy was built from source, so it does not update itself."));
    if (u.error) return box.replaceChildren(h("p", {}, mine), h("p", { class: "bad" }, u.error), h("div", {}, again));
    if (!u.latest) return box.replaceChildren(h("p", {}, mine + " It is the newest."), h("div", {}, again));
    const news = h("p", {}, "Build " + u.latest + " is available: " + u.notes);
    if (u.failed) return box.replaceChildren(h("p", {}, mine), h("p", { class: "bad" }, "Build " + u.latest + " did not start, so Aniarr went back to this one. Wait for the next build."), h("div", {}, again));
    if (u.image) return box.replaceChildren(news, h("p", {}, mine + " This update changes the container itself, so it cannot be installed from here. In your Docker app, pull the newest image and redeploy."), h("div", {}, again));
    const go = h("button", { class: "main", onclick: act(async () => {
      const r = await api("update", "POST");
      box.replaceChildren(h("p", { role: "status" }, "Installing build " + r.build + ". Aniarr restarts by itself. Your downloads continue afterwards."));
      for (let i = 0; i < 60; i++) {
        await new Promise((ok) => setTimeout(ok, 2000));
        const now = await api("update").catch(() => null);
        if (now && now.build === r.build) return location.reload();
        if (now && now.build !== r.build && i > 4) { const x = await api("update?force=true").catch(() => null); if (x && x.failed) return draw(x); }
      }
      box.replaceChildren(h("p", { class: "bad" }, "This is taking longer than expected. Reload the page in a minute."));
    }) }, "Update now");
    box.replaceChildren(news, h("p", { class: "soft" }, mine), h("div", {}, go));
  }
  box.append(h("p", { class: "soft" }, "Checking for updates…"));
  api("update").then(draw, (e) => box.replaceChildren(h("p", { class: "bad" }, e.message)));
  return section;
}
api("update").then((u) => { document.getElementById("update").hidden = !u.latest || u.failed; }, () => {});

// ---------- pages ----------

function poll(fn, ms) {
  const mine = page;
  const tick = async () => {
    try { if (!document.hidden) await fn(); } catch { /* the next try may work */ }
    if (mine === page) timer = setTimeout(tick, ms);
  };
  timer = setTimeout(tick, ms);
}

async function route() {
  clearTimeout(timer);
  const mine = ++page;
  const [name, arg] = (location.hash.slice(1) || "search").split("/");
  document.querySelectorAll("nav a").forEach((a) => {
    if (a.hash.slice(1) === (name === "show" ? "shows" : name === "media" ? "search" : name)) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  try { await ({ search: searchPage, shows: showsPage, show: showPage, media: mediaPage, downloads: downloadsPage, space: spacePage, settings: settingsPage }[name] || searchPage)(arg); }
  catch (e) { if (mine === page) main.replaceChildren(h("p", { class: "bad" }, e.message), h("div", {}, h("button", { onclick: route }, "Try again"))); }
}
// The name in the corner, or Search when already there, leads back to the cards.
document.querySelectorAll('header a[href="#search"]').forEach((a) => a.addEventListener("click", () => {
  const here = (location.hash || "#search") === "#search";
  if (!here && !a.classList.contains("brand")) return;
  last = { q: "", type: "all", data: null };
  if (here) route();
}));
addEventListener("hashchange", () => { main.replaceChildren(h("p", { class: "soft" }, "Loading…")); route(); });
route();
