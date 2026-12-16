"use strict";
/* Polling-station agent page. Built for a bad network:
   - the entry is saved on the phone BEFORE it is sent and resent (with the same key) until the server confirms,
     so a dropped connection can neither lose it nor count it twice;
   - sums are checked as the agent types, so mistakes are caught at the station, not at the control room. */
const $ = s => document.querySelector(s);
const KEY = "kt_agent_token", OUT = "kt_agent_outbox", FKEY = "kt_agent_form";
let FORM = null, TOKEN = "", PHOTO = null, PENDING = null;

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v != null) (k === "class" ? (e.className = v) : e.setAttribute(k, v));
  for (const k of kids.flat()) if (k != null) e.append(k.nodeType ? k : document.createTextNode(k));
  return e;
}
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode: works for this visit only */ } },
  del(k) { try { localStorage.removeItem(k); } catch (e) { /* ignore */ } },
};
const num = v => { const n = parseInt(String(v).replace(/[^0-9]/g, ""), 10); return Number.isFinite(n) ? n : 0; };
const fmt = n => n.toLocaleString("en-KE");

async function call(path, opts) {
  const res = await fetch(path, { ...opts, headers: { "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json" } });
  let data = {};
  try { data = await res.json(); } catch (e) { /* not json */ }
  if (!res.ok) { const err = new Error(data.error || ("Server said " + res.status)); err.status = res.status; throw err; }
  return data;
}

/* ---------- sign in ---------- */
async function start(token) {
  TOKEN = token.trim();
  $("#loginmsg").hidden = true;
  try {
    FORM = await call("/api/agent/form");
    store.set(FKEY, JSON.stringify(FORM));
  } catch (e) {
    if (e.status === 401) { store.del(KEY); store.del(FKEY); $("#login").hidden = false; $("#app").hidden = true; $("#loginmsg").textContent = "That code is not recognised. Check it and try again."; $("#loginmsg").hidden = false; return; }
    let cached = null;
    try { cached = JSON.parse(store.get(FKEY) || "null"); } catch (x) { /* ignore */ }
    if (!cached || !store.get(KEY)) { $("#loginmsg").textContent = "No network yet. " + e.message; $("#loginmsg").hidden = false; return; }
    FORM = cached;                                              // no signal: the form saved on this phone still works
    $("#outbox").hidden = false;
    $("#outbox").textContent = "No network right now. You can still fill in the form: it is saved on this phone and sent when the signal returns.";
  }
  store.set(KEY, TOKEN);
  $("#login").hidden = true; $("#app").hidden = false;
  draw();
  flushOutbox();
}

/* ---------- form ---------- */
function draw() {
  const s = FORM.station;
  $("#who").textContent = (FORM.agent ? FORM.agent + " · " : "") + s.code;
  $("#sname").textContent = s.name;
  $("#sinfo").textContent = [s.ward, s.constituency, s.county].filter(Boolean).join(" · ") + (s.registered ? " · " + fmt(s.registered) + " registered voters" : "");
  const last = FORM.last;
  $("#last").replaceChildren(last ? statusNote(last.status, last.reasons, "Last sent " + last.received_at.replace("T", " ").replace("Z", " UTC")) : "");
  $("#races").replaceChildren(...FORM.races.map(r => el("section", { class: "card", "data-race": r.code },
    el("h2", {}, r.name),
    ...r.candidates.map(c => el("div", { class: "numrow" },
      el("label", { for: `c${c.id}`, class: "numname" }, c.name, c.party ? el("small", {}, " " + c.party) : null),
      el("input", { id: `c${c.id}`, class: "numin", inputmode: "numeric", pattern: "[0-9]*", autocomplete: "off", "data-cand": c.id, "data-race": r.code }))),
    el("div", { class: "numrow" }, el("label", { for: `rej-${r.code}`, class: "numname" }, "Rejected ballots"),
      el("input", { id: `rej-${r.code}`, class: "numin", inputmode: "numeric", pattern: "[0-9]*", autocomplete: "off", "data-rej": r.code })),
    el("div", { class: "sub", id: `sum-${r.code}` }))));
  document.querySelectorAll(".numin").forEach(i => i.addEventListener("input", sums));
  sums();
  $("#practice").hidden = FORM.kind !== "simulation";
  const sm = FORM.sms;
  $("#smscard").replaceChildren(el("details", {}, el("summary", {}, "No data signal? Send by text message"),
    sm && sm.enabled
      ? el("div", {}, el("p", { class: "sub" }, `Text this to ${sm.number || "the number your coordinator gave you"} from the phone registered for this station. Votes go in ballot order, then the rejected ballots last:`),
          el("p", {}, el("code", {}, sm.example)), el("p", { class: "sub" }, "Ballot order:"),
          el("ul", {}, ...sm.order.map(o => el("li", {}, o))))
      : el("p", { class: "sub" }, "Text entry is not switched on for this tally. Ask your coordinator."),
    el("p", { class: "sub" }, "Always check the reply you get back. If you have no reply, call your coordinator.")));
}

function statusNote(status, reasons, when) {
  const text = { accepted: "Received and counted.", held: "Received. A reviewer will check it before it is counted.", rejected: "A reviewer did not accept this. Contact the control room.", superseded: "Replaced by newer numbers." }[status] || status;
  return el("div", { class: status === "accepted" ? "okmsg" : "banner" }, el("b", {}, text), " ", when || "",
    ...(reasons && reasons.length ? [el("ul", {}, ...reasons.map(r => el("li", {}, r)))] : []));
}

function collect() {
  const results = {};
  for (const r of FORM.races) {
    const votes = {};
    r.candidates.forEach(c => { votes[c.id] = num($(`#c${c.id}`).value); });
    results[r.code] = { votes, rejected: num($(`#rej-${r.code}`).value) };
  }
  return results;
}

function sums() {
  const reg = FORM.station.registered;
  let problems = 0;
  for (const r of FORM.races) {
    const v = r.candidates.reduce((a, c) => a + num($(`#c${c.id}`).value), 0), rej = num($(`#rej-${r.code}`).value), cast = v + rej;
    const box = $(`#sum-${r.code}`);
    const over = reg && cast > reg;
    box.className = over ? "sub warn" : "sub";
    box.textContent = `Valid ${fmt(v)} + rejected ${fmt(rej)} = ${fmt(cast)} ballots` + (reg ? ` (${(100 * cast / reg).toFixed(0)}% of ${fmt(reg)} registered)` : "") + (over ? ". More than the registered voters: check again." : "");
    if (over) problems++;
  }
  return problems;
}

/* ---------- photo: shrink on the phone so it uploads on a weak signal ---------- */
$("#photo").addEventListener("change", async () => {
  const f = $("#photo").files[0];
  PHOTO = null;
  if (!f) return;
  $("#photomsg").textContent = "Preparing photo…";
  try {
    const bmp = await createImageBitmap(f);
    const k = Math.min(1, 1400 / Math.max(bmp.width, bmp.height));
    const c = document.createElement("canvas");
    c.width = Math.round(bmp.width * k); c.height = Math.round(bmp.height * k);
    c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
    const blob = await new Promise(res => c.toBlob(res, "image/jpeg", 0.62));
    PHOTO = await new Promise((res, rej) => { const fr = new FileReader(); fr.onload = () => res(String(fr.result).split(",")[1]); fr.onerror = rej; fr.readAsDataURL(blob); });
    $("#photomsg").textContent = `Photo ready (${Math.round(blob.size / 1000)} KB).`;
  } catch (e) { $("#photomsg").textContent = "Could not read that photo. Try taking it again."; }
});

/* ---------- two-step send ---------- */
function setStep(confirming) { $("#send").hidden = confirming; $("#confirm").hidden = !confirming; $("#back").hidden = !confirming; }
$("#send").addEventListener("click", () => {
  const res = collect(), msg = $("#sendmsg");
  msg.replaceChildren();
  if (sums()) { msg.replaceChildren(el("div", { class: "errmsg" }, "Some totals are more than the registered voters. Check the numbers marked above.")); return; }
  const lines = FORM.races.map(r => `${r.name}: ` + r.candidates.map(c => `${c.name} ${fmt(res[r.code].votes[c.id])}`).join(", ") + `, rejected ${fmt(res[r.code].rejected)}`);
  $("#check").replaceChildren(el("b", {}, "Read these back against the form:"), el("ul", {}, ...lines.map(l => el("li", {}, l))),
    PHOTO ? "Photo attached." : el("span", { class: "warn" }, "No photo attached. You can still send, but a photo helps the reviewers."));
  setStep(true);
});
$("#back").addEventListener("click", () => { $("#check").replaceChildren(); setStep(false); });
$("#confirm").addEventListener("click", async () => {
  const entry = { idem: (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(36).slice(2)).replace(/[^A-Za-z0-9_-]/g, ""), results: collect() };
  if (PHOTO) entry.photo = PHOTO;
  try { store.set(OUT, JSON.stringify(entry)); } catch (e) { /* photo too big to keep: still try to send now */ }
  PENDING = entry;
  $("#check").replaceChildren(); setStep(false);
  await flushOutbox();
});

/* ---------- send with retries ---------- */
let sending = false;
async function flushOutbox() {
  let entry = PENDING;
  if (!entry) { try { entry = JSON.parse(store.get(OUT) || "null"); } catch (e) { entry = null; } }
  if (!entry || sending || !TOKEN) { $("#outbox").hidden = !entry; return; }
  sending = true;
  const msg = $("#sendmsg");
  try {
    const out = await call("/api/agent/submit", { method: "POST", body: JSON.stringify(entry) });
    store.del(OUT); PENDING = null; $("#outbox").hidden = true;
    msg.replaceChildren(statusNote(out.status, out.reasons, out.duplicate ? "(already received)" : ""));
    try { FORM = await call("/api/agent/form"); store.set(FKEY, JSON.stringify(FORM)); draw(); } catch (x) { /* sent; the refresh can wait */ }
  } catch (e) {
    if (e.status && e.status < 500 && e.status !== 429) {        // refused for a reason the agent can fix: do not keep resending it
      store.del(OUT); PENDING = null; $("#outbox").hidden = true;
      msg.replaceChildren(el("div", { class: "errmsg" }, e.message));
    } else {
      $("#outbox").hidden = false;
      $("#outbox").textContent = "Saved on this phone. It will be sent automatically when there is a network. Do not close this page.";
      msg.replaceChildren(el("div", { class: "banner" }, "Not sent yet: " + e.message));
    }
  } finally { sending = false; }
}
window.addEventListener("online", flushOutbox);
setInterval(flushOutbox, 15000);

/* ---------- boot ---------- */
$("#signin").addEventListener("click", () => start($("#token").value));
$("#token").addEventListener("keydown", e => { if (e.key === "Enter") start($("#token").value); });
(function boot() {
  const fromLink = location.hash.slice(1);                      // agent.html#<code>, so a code can be sent as a link
  if (fromLink) { history.replaceState(null, "", location.pathname); start(fromLink); return; }
  const saved = store.get(KEY);
  if (saved) start(saved);
})();

/* ---------- work offline: the page itself is kept on the phone ---------- */
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => { /* needs https (or localhost) */ });
