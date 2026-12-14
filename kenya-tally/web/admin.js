"use strict";
/* Admin page: sends CSV text to /api/admin/load. Nothing is trusted or stored here; the server validates
   every row and the token is only held in memory. */
const $ = s => document.querySelector(s);
const ALLOWED = ["regions.csv", "parties.csv", "candidates.csv", "results.csv", "status.csv", "reference.csv", "sources.csv"];

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v != null) (k === "class" ? (e.className = v) : e.setAttribute(k, v));
  for (const k of kids.flat()) if (k != null) e.append(k.nodeType ? k : document.createTextNode(k));
  return e;
}

async function boot() {
  try {
    const st = await (await fetch("/api/admin/status")).json();
    $("#disabled").hidden = st.enabled;
    const els = await (await fetch("/api/elections")).json();
    $("#elist").replaceChildren(...els.map(e => el("option", { value: e.id }, e.name)));
  } catch (e) { $("#disabled").hidden = false; }
}

$("#files").addEventListener("change", () => {
  $("#flist").replaceChildren(...[...$("#files").files].map(f =>
    el("li", {}, f.name + (ALLOWED.includes(f.name) ? "" : "  ← not a recognised file name, it will be refused"))));
});

function meta() {
  const m = {};
  if ($("#ename").value.trim()) m.name = $("#ename").value.trim();
  if ($("#eyear").value) m.year = Number($("#eyear").value);
  m.kind = $("#ekind").value; m.status = $("#estatus").value;
  if ($("#enote").value.trim()) m.note = $("#enote").value.trim();
  return m;
}

async function post(path, body) {
  const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json", "Authorization": "Bearer " + $("#token").value },
    body: JSON.stringify(body) });
  let data = {};
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  return { status: res.status, data };
}

function show(out, r, dry) {
  const d = r.data, kids = [];
  if (!d.ok) {
    kids.push(el("div", { class: "banner sim" }, r.status === 401 ? "Wrong or missing admin token." : "Nothing was changed. " + (d.error || "Request failed.")));
  } else {
    kids.push(el("div", { class: "banner" }, dry ? "Checked: everything is valid. Nothing was saved yet." : "Loaded and saved." + (d.backup ? " Backup: " + d.backup : "")));
    kids.push(el("table", {}, el("tbody", {}, Object.entries(d.summary).map(([f, n]) => el("tr", {}, el("td", {}, f), el("td", { class: "n" }, n + " rows"))))));
    const f = d.findings.filter(x => x.severity !== "info"), info = d.findings.filter(x => x.severity === "info");
    if (f.length) kids.push(el("p", { class: "sub" }, "Checks across the whole election, including data loaded earlier:"));
    if (f.length) kids.push(el("ul", { class: "flags" }, f.map(x => el("li", {}, "[" + x.severity + "] " + x.message))));
    if (info.length) kids.push(el("details", {}, el("summary", {}, info.length + " notes"), el("ul", {}, info.map(x => el("li", {}, x.message)))));
  }
  out.replaceChildren(...kids);
}

async function run(dry) {
  const out = $("#out");
  const files = {};
  for (const f of $("#files").files) files[f.name] = await f.text();
  if (!$("#eid").value.trim() || !Object.keys(files).length) { out.replaceChildren(el("div", { class: "banner" }, "Enter an election id and choose at least one file.")); return; }
  if (!dry && !confirm("Save these files into the database for '" + $("#eid").value.trim() + "'? A backup is made first.")) return;
  out.replaceChildren(el("div", { class: "empty" }, "Working…"));
  show(out, await post("/api/admin/load", { election: $("#eid").value.trim(), meta: meta(), files, dry_run: dry }), dry);
}
$("#check").addEventListener("click", () => run(true));
$("#load").addEventListener("click", () => run(false));
$("#setstatus").addEventListener("click", async () => {
  const r = await post("/api/admin/status", { election: $("#eid").value.trim(), status: $("#sstatus").value });
  $("#sout").replaceChildren(el("div", { class: "banner" + (r.data.ok ? "" : " sim") }, r.data.ok ? "Status updated." : (r.data.error || "Failed.")));
});
boot();
