"use strict";
/* Applies the branding in the server's config (name, colours, logo, "private party tally" bar) to any page.
   The agent, reviewer and command pages use this; the main results page does the same job in app.js. */
(async function () {
  let cfg;
  try { cfg = await (await fetch("/api/config")).json(); } catch (e) { return; }
  const app = cfg.app || {}, theme = cfg.theme || {}, root = document.documentElement;
  if (theme.accent) root.style.setProperty("--accent", theme.accent);
  if (theme.radius) root.style.setProperty("--radius", theme.radius);
  for (const logo of document.querySelectorAll(".logo")) {
    if (app.logo_image) {
      const img = document.createElement("img");
      img.src = app.logo_image; img.alt = app.title || ""; img.className = "logoimg";
      img.addEventListener("error", () => { logo.textContent = app.logo_text || ""; img.remove(); });
      logo.textContent = ""; logo.classList.add("hasimg"); logo.append(img);
    } else if (app.logo_text) logo.textContent = app.logo_text;
  }
  if (cfg.test_mode && !document.querySelector(".testbar")) {
    const t = document.createElement("div");
    t.className = "testbar";
    t.textContent = "TEST MODE: logins are off. For trying things out on this device only.";
    document.body.prepend(t);
    const code = document.querySelector("#token");
    if (code && location.pathname.endsWith("agent.html")) code.placeholder = "a station code, e.g. 0001-001";
  }
  if (cfg.party && cfg.party.name && cfg.party.private !== false && !document.querySelector(".partybar")) {
    const bar = document.createElement("div");
    bar.className = "partybar";
    bar.textContent = cfg.party.name + " · private party tally · not an official result";
    document.body.prepend(bar);
  }
  if (app.title && !document.title.includes(app.title)) document.title = document.title + " · " + app.title;
})();
