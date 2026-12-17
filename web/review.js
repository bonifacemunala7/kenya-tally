"use strict";
/* Reviewer page: results the automatic checks held back. Approve to count them, reject to discard them. */
const $ = s => document.querySelector(s);
function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v != null) (k === "class" ? (e.className = v) : e.setAttribute(k, v));
  for (const k of kids.flat()) if (k != null) e.append(k.nodeType ? k : document.createTextNode(k));
  return e;
}
const fmt = n => Number(n).toLocaleString("en-KE");
const auth = () => ({ "Authorization": "Bearer " + $("#token").value });

let LAST_ID = 0;
async function load(more) {
  const msg = $("#msg"), view = $("#view").value, eid = encodeURIComponent($("#eid").value.trim());
  msg.replaceChildren();
  if (!$("#eid").value.trim()) { msg.replaceChildren(el("div", { class: "errmsg" }, "Type the election id (for example tx2027) first.")); return; }
  try {
    if (view === "held") {                                    // what needs a decision: oldest first, with Approve / Reject
      $("#morewrap").hidden = true;
      const res = await fetch("/api/admin/held?election=" + eid, { headers: auth() });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || res.status);
      msg.replaceChildren(el("div", { class: "sub" }, data.length ? `${data.length} waiting (oldest first).` : "Nothing is waiting for review. Clean results are counted automatically and are under 'Counted'."));
      $("#list").replaceChildren(...data.map(card));
      return;
    }
    const qs = `?election=${eid}&status=${encodeURIComponent(view)}&find=${encodeURIComponent($("#find").value.trim())}` + (more && LAST_ID ? "&before=" + LAST_ID : "");
    const res = await fetch("/api/admin/recent" + qs, { headers: auth() });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || res.status);
    const cards = data.items.map(readonly);
    if (more) $("#list").append(...cards); else $("#list").replaceChildren(...cards);
    if (data.items.length) LAST_ID = data.items[data.items.length - 1].id;
    msg.replaceChildren(el("div", { class: "sub" }, $("#list").children.length ? `Showing ${$("#list").children.length}, newest first.` : "Nothing found."));
    $("#morewrap").hidden = !data.more;
  } catch (e) { msg.replaceChildren(el("div", { class: "errmsg" }, String(e.message))); }
}

const STATUS = { accepted: "Counted", held: "Waiting for review", rejected: "Not accepted", superseded: "Replaced by newer numbers" };
function readonly(s) {
  const holder = el("div", {}), out = el("div", { class: "sub", "aria-live": "polite" });
  const photo = async () => {
    const res = await fetch("/api/admin/photo?id=" + s.id, { headers: auth() });
    if (!res.ok) { out.textContent = "Could not load the photo."; return; }
    holder.replaceChildren(el("img", { src: URL.createObjectURL(await res.blob()), class: "formphoto", alt: "Photo of the signed form" }));
  };
  const btn = s.has_photo ? el("button", { type: "button" }, "Show photo") : null;
  if (btn) btn.addEventListener("click", photo);
  return el("section", { class: "card" },
    el("div", { class: "seathead" }, el("h2", {}, `${s.station} (${s.station_code})`), el("span", { class: "chip c-" + s.status }, STATUS[s.status] || s.status)),
    el("p", { class: "sub" }, `${s.ward ? s.ward + " · " : ""}${s.registered ? fmt(s.registered) + " registered · " : ""}sent ${s.received_at.replace("T", " ")} by ${s.agent || "agent"}`),
    ...s.results.map(r => el("p", { class: "sub" }, el("b", {}, r.race + ": "), r.candidates.map(x => `${x.name} ${fmt(x.votes)}`).join(", "), `, rejected ${fmt(r.rejected)}`)),
    s.reasons.length ? el("ul", { class: "flags" }, ...s.reasons.map(r => el("li", {}, r))) : null,
    btn ? el("p", {}, btn) : el("p", { class: "sub" }, "No photo was attached."), holder, s.status === "accepted" ? pullback(s, out) : null, out);
}

/* Pull a counted entry back: needs a reason, recorded with the reviewer's name. Any entry it replaced is counted again. */
function pullback(s, out) {
  const why = el("input", { class: "w-lg", placeholder: "Why is this being pulled back? (required)", "aria-label": "Reason" });
  const go = el("button", { type: "button" }, "Pull back this entry");
  go.addEventListener("click", async () => {
    if (!confirm(`Pull back ${s.station}? Its numbers stop being counted.`)) return;
    const res = await fetch("/api/admin/unaccept", { method: "POST", headers: { ...auth(), "Content-Type": "application/json" },
      body: JSON.stringify({ id: s.id, note: why.value, reviewer: $("#who").value }) });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) { out.textContent = d.error || "Failed"; return; }
    out.textContent = "Pulled back. Press Show to refresh the list.";
    go.disabled = true;
  });
  return el("p", {}, why, " ", go);
}

function card(s) {
  const note = el("input", { class: "w-lg", placeholder: "Note (optional)", "aria-label": "Note" });
  const out = el("div", { class: "sub", "aria-live": "polite" });
  const holder = el("div", {});
  const checked = el("input", { type: "checkbox", id: "chk" + s.id });
  const decide = async decision => {
    const res = await fetch("/api/admin/review", { method: "POST", headers: { ...auth(), "Content-Type": "application/json" },
      body: JSON.stringify({ id: s.id, decision, note: note.value, reviewer: $("#who").value, photo_checked: checked.checked }) });
    const d = await res.json();
    if (!res.ok) { out.textContent = d.error || "Failed"; return; }
    c.replaceChildren(el("p", { class: "okmsg" }, `${s.station}: ${d.status}.`));
  };
  const photo = async () => {
    const res = await fetch("/api/admin/photo?id=" + s.id, { headers: auth() });
    if (!res.ok) { out.textContent = "Could not load the photo."; return; }
    holder.replaceChildren(el("img", { src: URL.createObjectURL(await res.blob()), class: "formphoto", alt: "Photo of the signed form" }));
  };
  const c = el("section", { class: "card" },
    el("h2", {}, `${s.station} (${s.station_code})`),
    el("p", { class: "sub" }, `${s.registered ? fmt(s.registered) + " registered · " : ""}sent ${s.received_at.replace("T", " ")} by ${s.agent || "agent"}`),
    el("ul", { class: "flags" }, ...s.reasons.map(r => el("li", {}, r))),
    ...s.results.map(r => el("p", { class: "sub" }, el("b", {}, r.race + ": "), r.candidates.map(x => `${x.name} ${fmt(x.votes)}`).join(", "), `, rejected ${fmt(r.rejected)}`)),
    s.has_photo ? el("p", {}, el("button", { type: "button", onclick: null, id: "ph" + s.id }, "Show photo")) : el("p", { class: "sub" }, "No photo was attached."),
    holder,
    s.has_photo ? el("p", {}, checked, el("label", { for: "chk" + s.id }, " I looked at the photo and the numbers above match it")) : null,
    note,
    el("p", {}, el("button", { type: "button", id: "ok" + s.id }, "Approve and count"), " ", el("button", { type: "button", id: "no" + s.id }, "Reject")), out);
  c.querySelector("#ok" + s.id).addEventListener("click", () => decide("approve"));
  c.querySelector("#no" + s.id).addEventListener("click", () => decide("reject"));
  const ph = c.querySelector("#ph" + s.id);
  if (ph) ph.addEventListener("click", photo);
  return c;
}

$("#token").addEventListener("change", async () => {            // a reviewer's own code carries their name
  try {
    const d = await (await fetch("/api/admin/me", { headers: auth() })).json();
    if (d.name) { $("#who").value = d.name; $("#who").readOnly = true; }
  } catch (e) { /* ignore */ }
});
$("#load").addEventListener("click", () => { LAST_ID = 0; load(false); });
$("#more").addEventListener("click", () => load(true));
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
