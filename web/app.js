"use strict";
/* Results frontend. Everything election-specific (title, seats, colours, labels) comes from
   /api/config, which is config.json on the server. State lives in the URL hash:
   #/<election>/<race>/<regionId>[/<page>]  so every view is linkable. */

const $ = (s, el = document) => el.querySelector(s);
const fmt = n => (n == null ? "–" : Number(n).toLocaleString("en-KE"));
const pct = x => (x == null ? "–" : x.toFixed(1) + "%");

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") for (const [p, val] of Object.entries(v)) el.style.setProperty(p, val);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(kid));
  return el;
}

let CFG, ELECTIONS = [], SUMMARY = [], seq = 0;

async function api(path, params) {
  const qs = new URLSearchParams(params || {}).toString();
  let tok = ""; try { tok = sessionStorage.getItem("kt_view") || ""; } catch (e) { /* storage blocked: ask each visit */ }
  const res = await fetch("/api/" + path + (qs ? "?" + qs : ""), tok ? { headers: { "Authorization": "Bearer " + tok } } : undefined);
  const body = await res.json();
  if (!res.ok) { const err = new Error(body.error || "Request failed"); err.status = res.status; throw err; }
  return body;
}

/* ---------- routing ---------- */
function parseHash() {
  const [, election, race, region, page] = location.hash.split("/");
  return { election, race, region: region && /^\d+$/.test(region) ? region : "", page: page && /^\d+$/.test(page) ? page : "1" };
}
const link = (election, race, region, page) =>
  "#/" + [election, race, region || "0", page && page !== "1" ? page : ""].join("/").replace(/\/$/, "");

/* ---------- theme / branding ---------- */
function applyBranding() {
  document.title = CFG.app.title;
  $("#title").textContent = CFG.app.title;
  $("#subtitle").textContent = CFG.app.subtitle || "";
  if (!CFG.app.logo_image) $("#logo").textContent = CFG.app.logo_text || "";   // brand.js draws a logo image if one is set
  $("#footer").textContent = CFG.app.footer || "";
  const root = document.documentElement.style;
  if (CFG.theme.accent) root.setProperty("--accent", CFG.theme.accent);
  if (CFG.theme.radius) root.setProperty("--radius", CFG.theme.radius);
  if (CFG.theme.font) root.setProperty("--font", CFG.theme.font);
  let dark = null;
  try { dark = localStorage.getItem("theme"); } catch (e) { /* storage may be blocked */ }
  if (!dark) dark = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  setTheme(dark);
  if (!CFG.features.show_search) $("#searchbox").hidden = true;
}
function setTheme(t) {
  document.documentElement.dataset.theme = t;
  if (t === "dark" && CFG.theme.accent_dark) document.documentElement.style.setProperty("--accent", CFG.theme.accent_dark);
  else if (CFG.theme.accent) document.documentElement.style.setProperty("--accent", CFG.theme.accent);
  try { localStorage.setItem("theme", t); } catch (e) { /* ignore */ }
}

/* ---------- pieces ---------- */
const levelName = l => (CFG.labels.levels[l] || l);
const levelPlural = l => (CFG.labels.levels_plural[l] || l);

function partyChip(party, colour) {
  return party ? h("span", { class: "chip", style: colour ? { background: colour } : {} }, party) : null;
}

function renderTabs(st) {
  const tabs = $("#tabs");
  tabs.replaceChildren(...CFG.races.map(r => {
    const s = SUMMARY.find(x => x.code === r.code);
    return h("a", { href: link(st.election, r.code, ""), "aria-current": r.code === st.race ? "true" : null },
      h("span", { class: "dot" + (s && s.with_results ? " on" : ""), title: s && s.with_results ? "Results loaded" : "No results loaded" }),
      r.short || r.name);
  }));
}

function renderCrumbs(st, v) {
  const out = [];
  v.ancestors.forEach((a, i) => {
    if (i) out.push(h("span", { class: "sep" }));
    const last = i === v.ancestors.length - 1;
    out.push(last ? h("strong", {}, a.name) : h("a", { href: link(st.election, st.race, i === 0 ? "" : a.id) }, a.name));
  });
  $("#crumbs").replaceChildren(...out);
}

function renderBanners(el, v) {
  const b = [];
  if (el.kind === "simulation") b.push(h("div", { class: "banner sim" }, "SIMULATED DATA: ", el.note || "These are not election results."));
  else if (el.note) b.push(h("div", { class: "banner" }, el.note));
  if (v.mode === "contest") {
    if (v.coverage === "winner_only") b.push(h("div", { class: "banner" }, "Only declared winners are loaded for this seat. Other candidates and their votes are not in this dataset, so shares are not shown."));
    if (v.coverage === "partial") b.push(h("div", { class: "banner" }, "Partial results: not every candidate or area is loaded for this seat."));
    if (v.coverage === "unverified") b.push(h("div", { class: "banner" }, "Turnout details were not supplied for this seat, so totals could not be cross-checked."));
  }
  $("#banners").replaceChildren(...b);
}

function candidateList(v, el) {
  const max = Math.max(1, ...v.candidates.map(c => c.votes));
  const decided = el.status === "archived" || el.status === "declared";
  const winnerOnly = v.coverage === "winner_only";
  return v.candidates.map((c, i) => h("div", { class: "cand" },
    h("div", { class: "name" }, c.name, partyChip(c.party, c.party_colour),
      i === 0 && c.votes > 0 ? h("span", { class: "lead" }, decided ? (winnerOnly ? "DECLARED" : "WON") : "LEADING") : null,
      c.running_mate ? h("small", {}, " · running mate " + c.running_mate) : null),
    h("div", { class: "num" }, c.votes || !winnerOnly ? fmt(c.votes) : "Votes not loaded", h("small", {}, winnerOnly ? "" : pct(c.share))),
    c.votes ? h("div", { class: "bar", "aria-hidden": "true" }, h("i", { style: { width: (100 * c.votes / max) + "%", background: c.party_colour || "var(--accent)" } })) : null));
}

function statsBlock(t) {
  const items = [["Valid votes", fmt(t.valid)], ["Registered voters", fmt(t.registered)],
                 ["Turnout", pct(t.turnout)], ["Rejected", fmt(t.rejected)]];
  return h("div", { class: "stats" }, items.map(([k, val]) => h("div", { class: "stat" }, h("b", {}, val), h("span", {}, k))));
}

function renderContest(st, v, el) {
  const c = v.contest, same = c.id === v.region.id;
  const card = h("section", { class: "card" },
    h("h2", {}, v.race.name + " · " + c.name),
    h("p", { class: "sub" }, same ? levelName(c.level) + " contest"
      : "Showing " + v.region.name + " (" + levelName(v.region.level).toLowerCase() + ") within the " + c.name + " contest"));
  if (!v.has_data) {
    card.append(h("div", { class: "empty" }, "No results loaded for this seat" + (same ? "" : " at this level") + " yet.",
      h("br"), h("small", {}, "Import them with manage.py load; see the README.")));
    return card;
  }
  card.append(v.totals.valid != null ? statsBlock(v.totals) : "", ...candidateList(v, el));
  if (v.flags.length) card.append(h("ul", { class: "flags" }, v.flags.slice(0, 8).map(f => h("li", {}, f)),
    v.flags.length > 8 ? h("li", {}, "…and " + (v.flags.length - 8) + " more") : null));
  if (CFG.features.show_reference_check && v.reference) {
    const bad = v.reference.some(r => r.diff);
    card.append(h("details", { open: bad || null }, h("summary", {}, "Published national totals vs sum of loaded rows"),
      h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Candidate"), h("th", { class: "n" }, "Published"), h("th", { class: "n" }, "Summed"), h("th", { class: "n" }, "Difference"))),
        h("tbody", {}, v.reference.map(r => h("tr", {}, h("td", {}, r.candidate), h("td", { class: "n" }, fmt(r.published)), h("td", { class: "n" }, fmt(r.summed)), h("td", { class: "n" }, (r.diff > 0 ? "+" : "") + fmt(r.diff))))))));
  }
  const frag = h("div", {}, card);
  const kids = v.children.filter(k => k.leader);
  if (kids.length) {
    frag.append(h("section", { class: "card" }, h("h3", {}, "By " + levelName(v.children[0].level).toLowerCase()),
      h("div", { class: "rows" }, v.children.map(k => h("a", { href: link(st.election, st.race, k.id) },
        h("div", {}, h("b", {}, k.name), h("div", { class: "meta" }, k.leader ? k.leader.name : "No results", k.leader ? partyChip(k.leader.party, k.leader.party_colour) : null)),
        h("div", { class: "r" }, k.leader ? pct(k.leader.share) : "–", h("div", { class: "meta" }, k.total ? fmt(k.total) + " votes" : "")))))));
  } else if (v.children.length && v.region.level !== "ward") {
    frag.append(h("section", { class: "card" }, h("h3", {}, "Browse " + levelPlural(v.children[0].level).toLowerCase()),
      h("div", { class: "rows" }, v.children.map(k => h("a", { href: link(st.election, st.race, k.id) }, h("div", {}, h("b", {}, k.name)), h("div", { class: "r meta" }, fmt(k.registered) + " registered"))))));
  }
  return frag;
}

function renderContests(st, v) {
  const card = h("section", { class: "card" },
    h("h2", {}, v.race.name + " · " + v.region.name),
    h("p", { class: "sub" }, fmt(v.total_contests) + " " + levelPlural(v.race.level).toLowerCase() + " in this area"));
  if (!v.contests.some(c => c.has_data)) card.append(h("div", { class: "empty" }, "No results loaded for this seat yet.", h("br"), h("small", {}, "Import them with manage.py load; see the README.")));
  card.append(h("div", { class: "rows" }, v.contests.map(c => h("a", { href: link(st.election, st.race, c.id) },
    h("div", {}, h("b", {}, c.name), h("div", { class: "meta" }, c.leader ? [c.leader.name, partyChip(c.leader.party, c.leader.party_colour)] : "No results yet")),
    h("div", { class: "r" }, c.leader ? (c.coverage === "winner_only" ? (c.leader.votes ? fmt(c.leader.votes) : "Winner") : pct(c.leader.share)) : "–",
      h("div", { class: "meta" }, c.margin != null ? "margin " + fmt(c.margin) : (c.coverage === "winner_only" ? (c.leader.votes ? "winner only" : "votes not loaded") : "")))))));
  const pages = Math.ceil(v.total_contests / v.per);
  if (pages > 1) card.append(h("div", { class: "pager" },
    v.page > 1 ? h("a", { href: link(st.election, st.race, v.region.id, String(v.page - 1)) }, "← Previous") : h("span"),
    h("span", {}, "Page " + v.page + " of " + pages),
    v.page < pages ? h("a", { href: link(st.election, st.race, v.region.id, String(v.page + 1)) }, "Next →") : h("span")));
  return card;
}

function renderSources(v) {
  if (!CFG.features.show_sources || !v.sources.length) return null;
  return h("section", { class: "card" }, h("h3", {}, "Sources"),
    h("ul", {}, v.sources.map(s => h("li", {}, s.url ? h("a", { href: s.url, rel: "noopener noreferrer", target: "_blank" }, s.label) : s.label,
      s.note ? h("div", { class: "meta sub" }, s.note) : null))));
}

/* ---------- main render ---------- */
async function render() {
  const my = ++seq;
  const st = parseHash();
  if (!st.election || !ELECTIONS.find(e => e.id === st.election)) {
    const def = ELECTIONS.find(e => e.id === CFG.default_election) || ELECTIONS[0];
    location.hash = link(def.id, CFG.races[0].code, "");
    return;
  }
  if (!CFG.races.find(r => r.code === st.race)) { location.hash = link(st.election, CFG.races[0].code, ""); return; }
  const el = ELECTIONS.find(e => e.id === st.election);
  $("#election").value = st.election;
  try {
    if (!SUMMARY.length || SUMMARY.election !== st.election) { SUMMARY = await api("summary", { election: st.election }); SUMMARY.election = st.election; }
    const v = await api("view", { election: st.election, race: st.race, region: st.region === "0" ? "" : st.region, page: st.page });
    if (my !== seq) return;                                    // a newer navigation won
    renderTabs(st); renderCrumbs(st, v); renderBanners(el, v);
    const body = v.mode === "contest" ? renderContest(st, v, el) : renderContests(st, v);
    $("#content").replaceChildren(body, renderSources(v) || "");
    document.title = v.race.name + " · " + v.region.name + " · " + CFG.app.title;
  } catch (e) {
    if (my !== seq) return;
    $("#content").replaceChildren(h("div", { class: "card empty" }, "Could not load this view: " + e.message));
  }
}

/* ---------- search ---------- */
function setupSearch() {
  const q = $("#q"), hits = $("#hits");
  let t;
  q.addEventListener("input", () => {
    clearTimeout(t);
    t = setTimeout(async () => {
      const st = parseHash();
      if (q.value.trim().length < 2 || !st.election) { hits.hidden = true; return; }
      const res = await api("search", { election: st.election, q: q.value });
      hits.replaceChildren(...res.map(r => h("li", {}, h("a", { href: link(st.election, st.race || CFG.races[0].code, r.id) }, r.name + " ", h("small", {}, levelName(r.level))))));
      hits.hidden = !res.length;
    }, 200);
  });
  document.addEventListener("click", e => { if (!$("#searchbox").contains(e.target)) hits.hidden = true; });
  hits.addEventListener("click", () => { hits.hidden = true; q.value = ""; });
}

/* ---------- live transmission progress ----------
   Shown only for an election that has polling stations. Polls a cheap endpoint every few seconds and
   re-draws the current page when the server says something changed. */
let LIVE_VERSION = null, LIVE_ELECTION = null;
async function pollLive() {
  const st = parseHash();
  const box = $("#live");
  try {
    if (!st.election) return;
    const l = await api("live", { election: st.election });
    if (!l.stations_total) { box.hidden = true; return; }
    const head = (l.seats || [])[0];                       // seats are sent in order, President first: the bar follows the first seat
    const got = head ? head.reporting : l.reporting;
    const pct = l.stations_total ? Math.round(1000 * got / l.stations_total) / 10 : 0, bucket = Math.min(100, Math.round(pct / 5) * 5);
    const rest = (l.seats || []).slice(1).filter(x => x.reporting);
    box.replaceChildren(h("span", { class: "pulse", "aria-hidden": "true" }), h("b", {}, "Live"),
      h("span", {}, `${got.toLocaleString()} of ${l.stations_total.toLocaleString()} polling stations reporting${head ? " " + head.name : ""} (${pct}%)`),
      h("span", { class: "meter", role: "img", "aria-label": pct + " percent of stations reporting" }, h("i", { class: "w" + bucket })),
      rest.length ? h("small", { class: "seatsline" }, rest.map(x => `${x.name} ${x.reporting.toLocaleString()}`).join(" · ")) : "",
      l.held ? h("small", {}, `${l.held.toLocaleString()} held for review`) : "");
    box.hidden = false;
    const changed = LIVE_ELECTION === st.election && LIVE_VERSION !== null && LIVE_VERSION !== l.version;
    LIVE_ELECTION = st.election; LIVE_VERSION = l.version;
    if (changed && $("#hits").hidden) { SUMMARY = []; render(); }
  } catch (e) { /* offline or the election has no stations: leave the page as it is */ }
}

/* ---------- private (party) tally: ask for the access code ---------- */
function askAccess(problem) {
  const inp = h("input", { id: "access", type: "password", autocomplete: "off", autocapitalize: "none", autocorrect: "off", spellcheck: "false", class: "w-lg" });
  const go = h("button", { type: "button" }, "Open");
  const go2 = () => { try { sessionStorage.setItem("kt_view", inp.value.trim()); } catch (e) { /* ignore */ } boot(); };
  go.addEventListener("click", go2);
  inp.addEventListener("keydown", ev => { if (ev.key === "Enter") go2(); });
  $("#content").replaceChildren(h("section", { class: "card" }, h("h2", {}, "Private tally"),
    h("p", { class: "sub" }, "This tally is for the party's own people. Enter your access code."),
    problem ? h("p", { class: "errmsg" }, problem) : null, h("label", { for: "access" }, "Access code"), h("br"), inp, h("p", {}, go)));
  try { if (sessionStorage.getItem("kt_view")) { sessionStorage.removeItem("kt_view"); if (!problem) $("#content").prepend(h("p", { class: "errmsg" }, "That code was not accepted.")); } } catch (e) { /* ignore */ }
}

/* ---------- boot ---------- */
async function boot() {
  try {
    CFG = await api("config");
    ELECTIONS = await api("elections");
  } catch (e) {
    if (e.status === 401 || e.status === 403) return askAccess(e.status === 403 ? e.message : "");
    $("#content").replaceChildren(h("div", { class: "card empty" }, "The results server is not reachable: " + e.message));
    return;
  }
  applyBranding();
  $("#election").replaceChildren(...ELECTIONS.map(e => h("option", { value: e.id }, e.name)));
  $("#election").addEventListener("change", ev => {
    const st = parseHash(); SUMMARY = [];
    location.hash = link(ev.target.value, st.race || CFG.races[0].code, "");
  });
  $("#theme").addEventListener("click", () => setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark"));
  setupSearch();
  window.addEventListener("hashchange", () => { LIVE_VERSION = null; render(); pollLive(); });
  render();
  pollLive();
  setInterval(() => { if (!document.hidden) pollLive(); }, 8000);
}
boot();
