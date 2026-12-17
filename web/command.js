"use strict";
/* Command centre: who has not reported, odd patterns, comparison with the official forms, where the party stands. */
const $ = s => document.querySelector(s);
function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v != null) (k === "class" ? (e.className = v) : e.setAttribute(k, v));
  for (const k of kids.flat()) if (k != null) e.append(k.nodeType ? k : document.createTextNode(k));
  return e;
}
const fmt = n => n == null ? "–" : Number(n).toLocaleString("en-KE");
let TOKEN = "", EID = "";
const hdr = () => ({ "Authorization": "Bearer " + TOKEN });

async function get(path, extra) {
  const res = await fetch(`/api/command/${path}?election=${encodeURIComponent(EID)}${extra || ""}`, { headers: hdr() });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { const e = new Error(d.error || res.status); e.status = res.status; throw e; }
  return d;
}
const table = (head, rows) => el("div", { class: "scroll" }, el("table", {},
  el("thead", {}, el("tr", {}, ...head.map(h => el("th", {}, h)))), el("tbody", {}, ...rows.map(r => el("tr", {}, ...r.map(c => el("td", {}, c == null ? "" : String(c))))))));
const fail = (box, title, e) => box.replaceChildren(el("h2", {}, title), el("p", { class: e.status === 403 ? "sub" : "errmsg" }, e.message));

/* Bars of how many stations have reported, county by county, slowest first, so the call centre knows where to chase. */
function progressChart(d) {
  const pct = c => c.stations ? Math.round(100 * c.reporting / c.stations) : 0;
  const all = d.counties.filter(c => c.stations > 0);
  if (!all.length) return null;
  const total = d.stations, done = d.stations - d.silent, overall = total ? Math.round(100 * done / total) : 0;
  const rows = all.slice().sort((a, b) => pct(a) - pct(b) || b.silent - a.silent).slice(0, 15);
  const bar = (label, p, text, strong) => {
    const fill = el("span", { class: "barfill" + (p < 25 ? " low" : "") });
    fill.style.width = Math.max(p, p ? 1 : 0) + "%";          // set through the DOM: the page's security policy blocks style="" attributes
    return el("div", { class: "barrow" + (strong ? " strong" : ""), role: "img", "aria-label": `${label}: ${text}` },
      el("span", { class: "barlabel" }, label), el("span", { class: "bartrack" }, fill), el("span", { class: "barval" }, text));
  };
  return el("div", { class: "barchart" },
    el("h3", {}, "Reporting by county: slowest first"),
    bar("All stations", overall, `${overall}% · ${fmt(done)} of ${fmt(total)}`, true),
    ...rows.map(c => bar(c.county, pct(c), `${pct(c)}% · ${fmt(c.reporting)} of ${fmt(c.stations)}`)),
    all.length > rows.length ? el("p", { class: "sub" }, `Showing the ${rows.length} slowest of ${all.length} counties.`) : null);
}

async function silent(county) {
  const box = $("#silent");
  try {
    const d = await get("silent", county ? "&county=" + encodeURIComponent(county) : "");
    const dl = el("button", { type: "button", id: "dl" }, "Download call list (CSV)");
    dl.addEventListener("click", async () => {
      const res = await fetch(`/api/command/silent.csv?election=${encodeURIComponent(EID)}${county ? "&county=" + encodeURIComponent(county) : ""}`, { headers: hdr() });
      if (!res.ok) return;
      const a = el("a", { href: URL.createObjectURL(await res.blob()), download: "silent_stations.csv" });
      document.body.append(a); a.click(); a.remove();
    });
    const pick = el("select", { id: "cty", "aria-label": "County" }, el("option", { value: "" }, "All counties in your area"),
      ...d.counties.map(c => el("option", { value: c.county }, `${c.county} (${c.silent} silent)`)));
    pick.addEventListener("change", () => silent(pick.value));
    box.replaceChildren(el("h2", {}, `Not reporting yet: ${fmt(d.silent)} of ${fmt(d.stations)} stations`),
      el("p", { class: "sub" }, "Stations with no counted result. A station marked 'held' has sent numbers that a reviewer must check."),
      progressChart(d),
      el("p", {}, pick, " ", dl),
      table(["County", "Stations", "Reporting", "Silent"], d.counties.slice(0, 12).map(c => [c.county, fmt(c.stations), fmt(c.reporting), fmt(c.silent)])),
      el("h3", {}, "Stations to chase"),
      table(["Code", "Station", "Ward", "Agent", "Phone", ""], d.list.slice(0, 100).map(r => [r.station_code, r.station, r.ward, r.agent, r.phone, r.held ? "held" : ""])),
      d.list.length > 100 || d.list_truncated ? el("p", { class: "sub" }, "Showing the first 100: download the CSV for the full list.") : null);
    if (county) $("#cty").value = county;
  } catch (e) { fail(box, "Not reporting yet", e); }
}

async function alerts() {
  const box = $("#alerts");
  try {
    const d = await get("alerts");
    const held = Object.entries(d.held_by_reason).map(([k, v]) => `${k.replace(/_/g, " ")}: ${fmt(v)}`).join(", ") || "none";
    box.replaceChildren(el("h2", {}, "Worth a phone call"),
      el("p", { class: "sub" }, `These are prompts to look, not conclusions. Held entries by reason: ${held}. Stations that differ from the official form: ${fmt(d.official_differ)}.`),
      d.items.length ? table(["Station", "Ward", "County", "What"], d.items.map(i => [`${i.station_code} ${i.station}`, i.ward, i.county, i.text])) : el("p", { class: "sub" }, "Nothing unusual so far."),
      d.truncated ? el("p", { class: "sub" }, "Showing the first 100.") : null);
  } catch (e) { fail(box, "Worth a phone call", e); }
}

async function compare() {
  const box = $("#compare");
  try {
    const d = await get("compare");
    box.replaceChildren(el("h2", {}, "Our count against the official forms"),
      d.official_stations ? el("p", { class: "sub" }, `${fmt(d.official_stations)} stations have an official form loaded; ${fmt(d.compared)} could be compared: ${fmt(d.match)} match, ${fmt(d.differ)} differ. ${fmt(d.official_not_yet_ours)} official forms have no count from us yet.`)
        : el("p", { class: "sub" }, "No official forms have been loaded yet. Load the IEBC's published Form 34A figures with 'manage.py official'."),
      d.items.length ? table(["Station", "Seat", "Item", "Our count", "Official"], d.items.flatMap(i => i.diffs.map(x => [`${i.station_code} ${i.station}`, x.race, x.what, fmt(x.ours), fmt(x.official)]))) : null);
  } catch (e) { fail(box, "Our count against the official forms", e); }
}

async function standing() {
  const box = $("#standing");
  try {
    const d = await get("standing");
    const est = d.estimate;
    box.replaceChildren(el("h2", {}, `Where ${d.party} stands (counted so far)`),
      table(["Seat", "Votes", "Share of counted", "Place"], d.seats.map(s => [s.race, fmt(s.party_votes), s.share == null ? "–" : s.share + "%", s.rank || "–"])),
      el("h3", {}, "Rough estimate of the final national share"),
      el("p", {}, est.share == null ? "Not enough counted yet." : `${est.share}% (from ${est.counties_used} counties covering ${est.share_of_voters_covered}% of registered voters)`),
      el("p", { class: "sub" }, est.note),
      el("h3", {}, `By county (${d.race_for_counties})`),
      table(["County", "Stations counted", "Share of registered voters counted", "Our share"], d.counties.map(c => [c.county, fmt(c.stations_counted), c.coverage + "%", c.share == null ? "–" : c.share + "%"])));
  } catch (e) { fail(box, "Where we stand", e); }
}

$("#go").addEventListener("click", async () => {
  TOKEN = $("#token").value.trim(); EID = $("#eid").value.trim();
  $("#msg").replaceChildren();
  try { await get("silent"); } catch (e) { $("#msg").replaceChildren(el("div", { class: "errmsg" }, e.message)); return; }
  $("#login").hidden = true; $("#app").hidden = false;
  silent(); alerts(); compare(); standing();
  setInterval(() => { silent($("#cty") ? $("#cty").value : ""); alerts(); compare(); standing(); }, 30000);
});
fetch("/api/elections").then(r => r.json()).then(els => $("#elist").replaceChildren(...els.map(e => el("option", { value: e.id }, e.name)))).catch(() => {});

/* Fill in the election so it cannot be left blank: the server's default if it exists, otherwise the only/first one. */
(async () => {
  try {
    const cfg = await (await fetch("/api/config")).json();
    const els = await (await fetch("/api/elections", { headers: typeof auth === "function" ? auth() : {} })).json().catch(() => []);
    const ids = Array.isArray(els) ? els.map(e => e.id) : [];
    const pick = ids.includes(cfg.default_election) ? cfg.default_election : (ids[0] || cfg.default_election || "");
    if (pick && !$("#eid").value) $("#eid").value = pick;
  } catch (e) { /* leave it for the person to type */ }
})();
