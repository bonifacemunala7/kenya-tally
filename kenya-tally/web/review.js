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

async function load() {
  const msg = $("#msg");
  msg.replaceChildren();
  try {
    const res = await fetch("/api/admin/held?election=" + encodeURIComponent($("#eid").value.trim()), { headers: auth() });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || res.status);
    msg.replaceChildren(el("div", { class: "sub" }, data.length ? `${data.length} waiting (oldest first).` : "Nothing is waiting for review."));
    $("#list").replaceChildren(...data.map(card));
  } catch (e) { msg.replaceChildren(el("div", { class: "errmsg" }, String(e.message))); }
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

$("#load").addEventListener("click", load);
fetch("/api/elections").then(r => r.json()).then(els => $("#elist").replaceChildren(...els.map(e => el("option", { value: e.id }, e.name)))).catch(() => {});
