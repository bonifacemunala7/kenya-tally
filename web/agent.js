"use strict";
/* Polling-station agent page. Built for a bad network:
   - seats are sent ONE AT A TIME, President first, as each count finishes (each seat has its own Form 34A and its own photo);
   - an entry is saved on the phone BEFORE it is sent and resent (with the same key) until the server confirms,
     so a dropped connection can neither lose it nor count it twice;
   - sums are checked as the agent types, so mistakes are caught at the station, not at the control room. */
const $ = s => document.querySelector(s);
const KEY = "kt_agent_token", OUT = "kt_agent_outbox", FKEY = "kt_agent_form";
let FORM = null, TOKEN = "", BUILT = "", STATION = "";
const CLERK = document.body.dataset.clerk === "1";      // call-centre page: a clerk enters results for a station an agent reads out by phone
const PHOTOS = {};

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
  const res = await fetch(path, { ...opts, headers: { "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json", ...(STATION ? { "X-Station": STATION } : {}) } });
  let data = {};
  try { data = await res.json(); } catch (e) { /* not json */ }
  if (!res.ok) { const err = new Error(data.error || ("Server said " + res.status)); err.status = res.status; throw err; }
  return data;
}

/* ---------- sign in ---------- */
async function start(token) {
  TOKEN = token.trim();
  $("#loginmsg").hidden = true;
  if (CLERK) {
    STATION = ($("#station").value || "").trim();
    if (!STATION) { $("#loginmsg").textContent = "Type the polling station code first."; $("#loginmsg").hidden = false; return; }
  }
  try {
    FORM = await call("/api/agent/form");
    store.set(FKEY, JSON.stringify(FORM));
  } catch (e) {
    if (CLERK) { $("#loginmsg").textContent = e.message; $("#loginmsg").hidden = false; return; }
    if (e.status === 401) { store.del(KEY); store.del(FKEY); $("#login").hidden = false; $("#app").hidden = true; $("#loginmsg").textContent = "That code is not recognised. Check it and try again."; $("#loginmsg").hidden = false; return; }
    let cached = null;
    try { cached = JSON.parse(store.get(FKEY) || "null"); } catch (x) { /* ignore */ }
    if (!cached || !store.get(KEY)) { $("#loginmsg").textContent = "No network yet. " + e.message; $("#loginmsg").hidden = false; return; }
    FORM = cached;                                              // no signal: the form saved on this phone still works
    $("#outbox").hidden = false;
    $("#outbox").textContent = "No network right now. You can still fill in the form: it is saved on this phone and sent when the signal returns.";
  }
  if (!CLERK) store.set(KEY, TOKEN);
  $("#login").hidden = true; $("#app").hidden = false;
  if (CLERK) $("#changest").hidden = false;
  draw();
  flushOutbox();
}

/* ---------- form ---------- */
const nextUnsent = () => FORM.races.find(r => !(FORM.seats && FORM.seats[r.code]));
function draw() {
  const s = FORM.station;
  $("#who").textContent = (FORM.agent ? FORM.agent + " · " : "") + s.code;
  $("#sname").textContent = s.name;
  $("#sinfo").textContent = [s.ward, s.constituency, s.county].filter(Boolean).join(" · ") + (s.registered ? " · " + fmt(s.registered) + " registered voters" : "");
  $("#practice").hidden = FORM.kind !== "simulation";
  const key = s.code + "|" + FORM.races.map(r => r.code).join(",");
  if (BUILT !== key) {                                          // build the cards once; later refreshes only repaint status, so typed numbers survive
    BUILT = key;
    $("#races").replaceChildren(...FORM.races.map(r => {
      const prior = FORM.seats && FORM.seats[r.code] ? FORM.seats[r.code].numbers : null;
      return el("section", { class: "card seat", "data-race": r.code },
        el("div", { class: "seathead" }, el("h2", {}, r.name), el("span", { class: "chip", id: `chip-${r.code}` })),
        el("div", { id: `stat-${r.code}` }),
        ...r.candidates.map(c => el("div", { class: "numrow" },
          el("label", { for: `c${c.id}`, class: "numname" }, c.name, c.party ? el("small", {}, " " + c.party) : null),
          el("input", { id: `c${c.id}`, class: "numin", inputmode: "numeric", pattern: "[0-9]*", autocomplete: "off", "data-race": r.code,
                        value: prior && prior.votes[c.id] != null ? String(prior.votes[c.id]) : "" }))),
        el("div", { class: "numrow" }, el("label", { for: `rej-${r.code}`, class: "numname" }, "Rejected ballots"),
          el("input", { id: `rej-${r.code}`, class: "numin", inputmode: "numeric", pattern: "[0-9]*", autocomplete: "off", "data-race": r.code,
                        value: prior ? String(prior.rejected) : "" })),
        el("div", { class: "sub", id: `sum-${r.code}` }),
        el("p", { class: "sub" }, `Photo of the signed Form 34A for ${r.name}: `, el("input", { type: "file", accept: "image/*", capture: "environment", id: `ph-${r.code}`, "data-race": r.code }),
          el("span", { id: `phm-${r.code}` })),
        el("div", { class: "sub", id: `chk-${r.code}` }),
        el("p", {}, el("button", { type: "button", id: `send-${r.code}`, "data-race": r.code }, "Check and send " + r.name),
          el("button", { type: "button", id: `ok-${r.code}`, "data-race": r.code, hidden: "" }, "Yes, send these numbers"),
          el("button", { type: "button", id: `back-${r.code}`, "data-race": r.code, hidden: "" }, "Go back")),
        el("div", { id: `msg-${r.code}`, "aria-live": "polite" }));
    }));
    document.querySelectorAll(".numin").forEach(i => i.addEventListener("input", () => sums(i.dataset.race)));
    document.querySelectorAll("input[type=file]").forEach(i => i.addEventListener("change", () => preparePhoto(i.dataset.race)));
    FORM.races.forEach(r => {
      $(`#send-${r.code}`).addEventListener("click", () => review(r.code));
      $(`#back-${r.code}`).addEventListener("click", () => { $(`#chk-${r.code}`).replaceChildren(); setStep(r.code, false); });
      $(`#ok-${r.code}`).addEventListener("click", () => queue(r.code));
      sums(r.code);
    });
  }
  paintStatus();
  const sm = FORM.sms;
  $("#smscard").replaceChildren(el("details", {}, el("summary", {}, "No data signal? Send by text message"),
    sm && sm.enabled
      ? el("div", {}, el("p", { class: "sub" }, `Text each seat to ${sm.number || "the number your coordinator gave you"} from the phone registered for this station, President first. Votes go in ballot order, then the rejected ballots last. You can send one seat at a time (KT P=...) or several together:`),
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

function paintStatus() {
  const nxt = nextUnsent(), queued = outbox().map(e => e.code);
  const done = FORM.races.filter(r => FORM.seats && FORM.seats[r.code]).length;
  $("#progress").textContent = nxt ? `${done} of ${FORM.races.length} seats sent. Next: ${nxt.name}.` : "All seats sent. Thank you.";
  FORM.races.forEach((r, i) => {
    const st = FORM.seats && FORM.seats[r.code], chip = $(`#chip-${r.code}`), box = $(`#stat-${r.code}`);
    const waiting = queued.includes(r.code);
    chip.textContent = waiting ? "waiting for signal" : st ? ({ accepted: "counted", held: "with reviewer", rejected: "not accepted", superseded: "replaced" }[st.status] || st.status) : nxt && nxt.code === r.code ? "next" : "";
    chip.className = "chip " + (waiting ? "c-wait" : st ? "c-" + st.status : nxt && nxt.code === r.code ? "c-next" : "");
    const earlier = FORM.races.slice(0, i).find(p => !(FORM.seats && FORM.seats[p.code]) && !queued.includes(p.code));
    box.replaceChildren(...[
      st ? statusNote(st.status, st.reasons, "Sent " + st.received_at.replace("T", " ").replace("Z", " UTC")) : null,
      !st && earlier ? el("p", { class: "sub warn" }, `${earlier.name} has not been sent yet. Send it first if the count is done; you can still send this seat, but it will be marked as sent out of order.`) : null].filter(Boolean));
    $(`#send-${r.code}`).textContent = (st ? "Check and send a correction to " : "Check and send ") + r.name;
  });
}

function collect(code) {
  const r = FORM.races.find(x => x.code === code), votes = {};
  r.candidates.forEach(c => { votes[c.id] = num($(`#c${c.id}`).value); });
  return { votes, rejected: num($(`#rej-${code}`).value) };
}

function sums(code) {
  const reg = FORM.station.registered, r = FORM.races.find(x => x.code === code), box = $(`#sum-${code}`);
  const v = r.candidates.reduce((a, c) => a + num($(`#c${c.id}`).value), 0), rej = num($(`#rej-${code}`).value), cast = v + rej;
  const over = reg && cast > reg;
  box.className = over ? "sub warn" : "sub";
  box.textContent = `Valid ${fmt(v)} + rejected ${fmt(rej)} = ${fmt(cast)} ballots` + (reg ? ` (${(100 * cast / reg).toFixed(0)}% of ${fmt(reg)} registered)` : "") + (over ? ". More than the registered voters: check again." : "");
  return !!over;
}

/* ---------- photo: shrink on the phone so it uploads on a weak signal ---------- */
async function preparePhoto(code) {
  const f = $(`#ph-${code}`).files[0], msg = $(`#phm-${code}`);
  delete PHOTOS[code];
  if (!f) { msg.textContent = ""; return; }
  msg.textContent = " Preparing photo…";
  try {
    const bmp = await createImageBitmap(f);
    const k = Math.min(1, 1400 / Math.max(bmp.width, bmp.height));
    const c = document.createElement("canvas");
    c.width = Math.round(bmp.width * k); c.height = Math.round(bmp.height * k);
    c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
    const blob = await new Promise(res => c.toBlob(res, "image/jpeg", 0.62));
    PHOTOS[code] = await new Promise((res, rej) => { const fr = new FileReader(); fr.onload = () => res(String(fr.result).split(",")[1]); fr.onerror = rej; fr.readAsDataURL(blob); });
    msg.textContent = ` Photo ready (${Math.round(blob.size / 1000)} KB).`;
  } catch (e) { msg.textContent = " Could not read that photo. Try taking it again."; }
}

/* ---------- two-step send, one seat at a time ---------- */
function setStep(code, confirming) { $(`#send-${code}`).hidden = confirming; $(`#ok-${code}`).hidden = !confirming; $(`#back-${code}`).hidden = !confirming; }
function review(code) {
  const r = FORM.races.find(x => x.code === code), res = collect(code), msg = $(`#msg-${code}`);
  msg.replaceChildren();
  if (sums(code)) { msg.replaceChildren(el("div", { class: "errmsg" }, "The total is more than the registered voters. Check the numbers.")); return; }
  $(`#chk-${code}`).replaceChildren(el("b", {}, `Read these back against the ${r.name} form:`),
    el("ul", {}, ...r.candidates.map(c => el("li", {}, `${c.name}: ${fmt(res.votes[c.id])}`)), el("li", {}, `Rejected: ${fmt(res.rejected)}`)),
    PHOTOS[code] ? "Photo attached." : el("span", { class: "warn" }, "No photo attached. You can still send, but a photo helps the reviewers."));
  setStep(code, true);
}

/* ---------- outbox: a queue, one entry per seat, kept on the phone until the server confirms ---------- */
function outbox() { try { const q = JSON.parse(store.get(OUT) || "[]"); return Array.isArray(q) ? q : []; } catch (e) { return []; } }
function saveOutbox(q) { try { store.set(OUT, JSON.stringify(q)); } catch (e) { /* photo too big to keep: still try to send now */ } }
function queue(code) {
  const entry = { code, idem: (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(36).slice(2)).replace(/[^A-Za-z0-9_-]/g, ""),
                  results: { [code]: collect(code) }, station: STATION };
  if (PHOTOS[code]) entry.photo = PHOTOS[code];
  const q = outbox().filter(e => e.code !== code); q.push(entry); saveOutbox(q);
  $(`#chk-${code}`).replaceChildren(); setStep(code, false);
  paintStatus();
  flushOutbox();
}

let sending = false;
async function flushOutbox() {
  if (sending || !TOKEN || !FORM) return;
  let q = outbox().filter(e => !CLERK || e.station === STATION);
  $("#outbox").hidden = !q.length;
  if (!q.length) return;
  const order = FORM.races.map(r => r.code);
  q.sort((a, b) => order.indexOf(a.code) - order.indexOf(b.code));             // President first
  sending = true;
  try {
    for (const entry of q) {
      const msg = $(`#msg-${entry.code}`);
      try {
        const out = await call("/api/agent/submit", { method: "POST", body: JSON.stringify({ idem: entry.idem, results: entry.results, photo: entry.photo }) });
        saveOutbox(outbox().filter(e => e.idem !== entry.idem));
        if (msg) msg.replaceChildren();                                           // the seat's status box above shows the outcome once the form refreshes
      } catch (e) {
        if (e.status && e.status < 500 && e.status !== 429) {                    // refused for a reason the agent can fix: do not keep resending it
          saveOutbox(outbox().filter(x => x.idem !== entry.idem));
          if (msg) msg.replaceChildren(el("div", { class: "errmsg" }, e.message));
          continue;
        }
        $("#outbox").hidden = false;
        $("#outbox").textContent = "Saved on this phone. It will be sent automatically when there is a network. Do not close this page.";
        if (msg) msg.replaceChildren(el("div", { class: "banner" }, "Not sent yet: " + e.message));
        break;
      }
    }
    try { FORM = await call("/api/agent/form"); store.set(FKEY, JSON.stringify(FORM)); draw(); } catch (x) { paintStatus(); }
    $("#outbox").hidden = !outbox().length;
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
  const saved = CLERK ? "" : store.get(KEY);
  if (saved) start(saved);
})();

/* ---------- sign in with a code sent by text, instead of the long secret ---------- */
(async function textCode() {
  if (CLERK || !$("#codebox")) return;
  try { if (!(await (await fetch("/api/config")).json()).signin.code) return; } catch (e) { return; }
  $("#codebox").hidden = false;
  const say = (t, bad) => { const m = $("#codemsg"); m.textContent = t; m.className = bad ? "errmsg" : "sub"; m.hidden = false; };
  const post = async (path, body) => { const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }); const d = await r.json().catch(() => ({})); if (!r.ok) throw new Error(d.error || "Server said " + r.status); return d; };
  $("#getcode").addEventListener("click", async () => {
    try { const d = await post("/api/agent/code/request", { phone: $("#phone").value }); say(d.message + (d.dev_code ? " (test mode: " + d.dev_code + ")" : "")); $("#codeentry").hidden = false; }
    catch (e) { say(e.message, true); }
  });
  $("#usecode").addEventListener("click", async () => {
    try { const d = await post("/api/agent/code/verify", { phone: $("#phone").value, code: $("#otp").value }); start(d.token); }
    catch (e) { say(e.message, true); }
  });
})();
if (CLERK) $("#changest").addEventListener("click", () => { $("#app").hidden = true; $("#login").hidden = false; $("#changest").hidden = true; BUILT = ""; FORM = null; });

/* ---------- work offline: the page itself is kept on the phone ---------- */
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => { /* needs https (or localhost) */ });
