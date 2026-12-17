"""JSON API + static file server (standard library only, works in Termux).

Public, read-only:
    GET /api/config                      branding, theme, race list (from config.json)
    GET /api/elections                   elections in the database
    GET /api/summary?election=ID         per-race coverage
    GET /api/view?election=&race=&region=&page=
    GET /api/search?election=&q=
    GET /api/live?election=ID            live transmission progress (stations reporting) and a change counter
    GET /api/health

Polling-station agents (send their personal token as "Authorization: Bearer <token>"):
    GET  /api/agent/form                 the station and the ballot for each seat
    POST /api/agent/submit               {"idem", "results": {race: {"votes": {candidate_id: n}, "rejected": n}}, "photo"?}

Admin (only if the KT_ADMIN_TOKEN environment variable is set; send it as "Authorization: Bearer <token>"):
    GET  /api/admin/status               {"enabled": true|false}
    POST /api/admin/load                 {"election", "meta"?, "files": {"results.csv": "<text>"}, "dry_run": bool}
    POST /api/admin/status               {"election", "status"}
    GET  /api/admin/held?election=       submissions waiting for a reviewer
    GET  /api/admin/recent?election=&status=&find=&before=   everything sent, newest first (status: held|accepted|rejected|superseded)
    GET  /api/admin/photo?id=            the photo of a submission (image/jpeg)
    POST /api/admin/review               {"id", "decision": "approve"|"reject", "note"?}
    POST /api/admin/unaccept             {"id", "note"}  pull a counted entry back (reason required, recorded)
    (reviewer codes from `manage.py staff` work on held/recent/photo/review/unaccept; only the admin token can load data)
Call centre: a clerk code (manage.py staff ... --role clerk) with header X-Station: <station code> uses the agent routes for that station.
Sign-in by text code (set KT_SMS_OUT_URL): POST /api/agent/code/request {"phone"}, POST /api/agent/code/verify {"phone","code"} -> {"token"}.
USSD: POST /api/ussd (gateway secret as for /api/sms; fields sessionId, phoneNumber, text) -> "CON ..." / "END ...".

Party tally (set KT_PARTY="Party name" and KT_PARTY_CODE=<abbreviation>): the public read routes then need an access code
(from `manage.py viewers`) or the admin token, and these command-centre routes exist (admin, viewer, or coordinator within scope):
    GET /api/command/silent?election=&county=   stations not yet reporting, with the agent to chase    (.csv for a call list)
    GET /api/command/alerts?election=           odd patterns worth a phone call
    GET /api/command/compare?election=          our numbers against the imported official forms
    GET /api/command/standing?election=         the party's votes by seat, and a rough estimate of its national share
Text messages (set KT_SMS_SECRET): POST /api/sms with the gateway secret in X-Gateway-Secret or ?secret=, body {"from","text"}
(JSON or a form); the JSON reply's "reply" is the text to send back.

TEST MODE (manage.py serve --no-login, or KT_OPEN_TEST=1; only on 127.0.0.1): every login is off, the agent page accepts a station code
(0001-001) in place of the secret code, reviewers need no name. For trying the system out on one device, never for real results.

A load validates every row first and changes nothing if any row is bad. With dry_run=true it also changes
nothing when everything is fine, and returns the findings so you can look before committing. Every real load
makes a backup copy of the database first (backups/ next to the .db file).

Public reads are cached for a couple of seconds (KT_CACHE_TTL), so a crowd of viewers costs the database one
query per page per interval, not one per viewer.

Binds to 127.0.0.1 by default. There is no TLS: put it behind a reverse proxy with HTTPS before exposing it
to the internet, and use a long random admin token.
"""
import hmac
import json
import mimetypes
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import access
import core
import party
import sms
import transmit

WEB = os.path.join(core.HERE, "web")
CSP = "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; base-uri 'none'; form-action 'none'"
MAX_BODY = 20 * 1024 * 1024
MAX_AGENT_BODY = 3 * 1024 * 1024                  # numbers plus a downsized photo
CACHED = ("elections", "summary", "search", "view", "live")
POST_ADMIN = ("/api/admin/load", "/api/admin/status", "/api/admin/review", "/api/admin/unaccept")
REVIEWER_OK = ("/api/admin/review", "/api/admin/unaccept")
GATED = CACHED + ("command/silent", "command/silent.csv", "command/alerts", "command/compare", "command/standing")
MAX_SMS_BODY = 8192
COMMAND_TTL = 10


class Handler(BaseHTTPRequestHandler):
    server_version = "KenyaTally/2.0"
    protocol_version = "HTTP/1.1"                 # keep-alive: an agent's phone or a proxy can reuse the connection

    def log_message(self, fmt, *args):
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    # ------------------------------------------------------------------ auth helpers
    def _bearer(self):
        given = self.headers.get("Authorization", "")
        return given[7:] if given.startswith("Bearer ") else ""

    def _admin_ok(self, reviewer=False):
        """True if the admin token is right (or, where reviewer=True, a reviewer's own code); otherwise sends the error and returns False.
        A reviewer's name is then in self.staff_name and is what gets recorded against their decisions."""
        self.staff_name = ""
        if self.server.open_test:
            return True
        if reviewer and self._bearer() and not (self.server.admin_token and hmac.compare_digest(self._bearer().encode(), self.server.admin_token.encode())):
            con = core.connect(self.server.db)
            try:
                st = access.staff_for_token(con, self._bearer())
            finally:
                con.close()
            if st and st["role"] == "reviewer":
                self.staff_name = st["name"]
                return True
            if not self.server.admin_token:
                time.sleep(0.5)
                self._json({"error": "wrong or missing reviewer code"}, 401)
                return False
        if not self.server.admin_token:
            self._json({"error": "admin is disabled: start the server with KT_ADMIN_TOKEN set"}, 404)
            return False
        if not hmac.compare_digest(self._bearer().encode(), self.server.admin_token.encode()):
            time.sleep(0.5)                                      # slow down guessing
            self._json({"error": "wrong or missing admin token"}, 401)
            return False
        return True

    def _who(self):
        """('admin', None) | ('viewer'|'coordinator', row) | (None, None) for the token sent with the request."""
        if self.server.open_test:
            return "admin", None
        tok = self._bearer()
        if not tok:
            return None, None
        if self.server.admin_token and hmac.compare_digest(tok.encode(), self.server.admin_token.encode()):
            return "admin", None
        con = core.connect(self.server.db)
        try:
            v = party.viewer_for_token(con, tok)
        finally:
            con.close()
        return (v["role"], v) if v else (None, None)

    def _agent(self, con):
        """The agent this request acts as: the person's own code, a sign-in-code session, or (header X-Station) a call-centre
        clerk / admin / test mode acting for that station. Raises AuthError."""
        station = self.headers.get("X-Station", "").strip()
        tok = self._bearer()
        if station:
            name = ""
            if self.server.open_test:
                name = "tester"
            elif self.server.admin_token and tok and hmac.compare_digest(tok.encode(), self.server.admin_token.encode()):
                name = "admin"
            else:
                st = access.staff_for_token(con, tok)
                if st and st["role"] == "clerk":
                    name = st["name"]
            if not name:
                raise transmit.AuthError("this code is not a call-centre code")
            try:
                base = access.agent_for_station(con, self._default_election(con), station, name)
            except core.DataError as e:
                raise transmit.AuthError(str(e))
            a = dict(base)
            a["clerk"] = name
            a["agent_name"] = "call centre: " + name              # recorded as the actor on the entry
            return a
        return dict(transmit.agent_for_token(con, tok, self.server.open_test))

    def _default_election(self, con):
        e = self.headers.get("X-Election", "").strip()
        if e:
            return e
        r = con.execute("SELECT id FROM elections WHERE kind IN ('parallel','simulation') ORDER BY year DESC, id DESC LIMIT 1").fetchone()
        return r["id"] if r else ""

    def _deny(self, code, msg):
        if code == 401:
            time.sleep(0.3)
        self._json({"error": msg}, code)

    def _read_json(self, limit):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n <= 0 or n > limit:
            self._json({"error": f"body must be 1 byte to {limit // (1024 * 1024)} MB"}, 413)
            return None
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError
            return body
        except (ValueError, UnicodeDecodeError):
            self._json({"error": "body must be a JSON object"}, 400)
            return None

    # ------------------------------------------------------------------ GET
    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/api/"):
            return self._api(u.path[5:], {k: v[0] for k, v in parse_qs(u.query).items()})
        self._static(u.path)

    def _static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.realpath(os.path.join(WEB, path.lstrip("/")))
        if not full.startswith(WEB + os.sep) or not os.path.isfile(full):
            return self._json({"error": "not found"}, 404)
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype, {"Cache-Control": "no-cache"})

    def _cached(self, route, q, compute):
        ttl = self.server.cache_ttl
        key = route + "?" + "&".join(f"{k}={v}" for k, v in sorted(q.items()))
        if ttl > 0:
            hit = self.server.cache.get(key)
            if hit and hit[0] > time.time() - ttl:
                return self._send(200, hit[1], "application/json; charset=utf-8", {"Cache-Control": "no-store"})
        body = json.dumps(compute()).encode()
        if ttl > 0:
            if len(self.server.cache) > 2000:
                self.server.cache.clear()
            self.server.cache[key] = (time.time(), body)
        self._send(200, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    def _api(self, route, q):
        try:
            if route == "health":
                return self._json({"ok": True})
            if route == "config":
                return self._json(dict(self.server.cfg, test_mode=self.server.open_test,
                                       signin={"code": bool(self.server.sms_out_url) or self.server.open_test},
                                       party=({"name": self.server.party, "private": not self.server.open_test} if self.server.party else None)))
            if route == "admin/status":
                return self._json({"enabled": bool(self.server.admin_token)})
            if route == "agent/form":
                con = core.connect(self.server.db)
                try:
                    agent = self._agent(con)
                    data = transmit.form(con, agent)
                    data["sms"] = dict(sms.sms_card(transmit._station_races(con, agent)), number=self.server.sms_number,
                                       enabled=bool(self.server.sms_secret))
                    return self._json(data)
                except transmit.AuthError as e:
                    time.sleep(0.3)
                    return self._json({"error": str(e)}, 401)
                finally:
                    con.close()
            if route in ("admin/held", "admin/photo", "admin/recent", "admin/me"):
                if not self._admin_ok(reviewer=True):
                    return
                if route == "admin/me":
                    return self._json({"name": self.staff_name, "role": "reviewer" if self.staff_name else "admin"})
                con = core.connect(self.server.db)
                try:
                    if route == "admin/held":
                        return self._json(transmit.held(con, q.get("election", ""), 100))
                    if route == "admin/recent":
                        try:
                            return self._json(transmit.recent(con, q.get("election", ""), q.get("status") or None, q.get("find", ""), 30,
                                                              int(q["before"]) if q.get("before", "").isdigit() else 0))
                        except core.DataError as e:
                            return self._json({"error": str(e)}, 400)
                    data = transmit.read_photo(con, self.server.photo_dir, int(q["id"]) if q.get("id", "").isdigit() else 0)
                    return self._send(200, data, "image/jpeg", {"Cache-Control": "private, no-store"})
                finally:
                    con.close()
            if route.startswith("command/") or (self.server.party and route in GATED):
                who, v = self._who()
                if who is None:
                    return self._deny(401, "this tally is private: sign in with your access code")
                if v is not None and "election" in q and v["election_id"] != q["election"]:
                    return self._deny(403, "your access code is for a different election")
                if route.startswith("command/"):
                    return self._command(route, q, who, v)
                if who == "coordinator":
                    return self._deny(403, "coordinator codes open the command centre only")
            con = core.connect(self.server.db)
            try:
                if route == "elections":
                    return self._cached(route, q, lambda: [dict(r) for r in con.execute(
                        "SELECT id,name,year,kind,status,note FROM elections ORDER BY year DESC, id")])
                election = q.get("election", "")
                if not con.execute("SELECT 1 FROM elections WHERE id=?", (election,)).fetchone():
                    return self._json({"error": "unknown election"}, 404)
                if route == "summary":
                    return self._cached(route, q, lambda: core.summary(con, election))
                if route == "search":
                    return self._cached(route, q, lambda: core.search(con, election, q.get("q", "")))
                if route == "live":
                    return self._cached(route, q, lambda: transmit.live(con, election))
                if route == "view":
                    rid = int(q["region"]) if q.get("region", "").isdigit() else None
                    page = int(q["page"]) if q.get("page", "").isdigit() else 1
                    return self._cached(route, q, lambda: core.view(con, election, q.get("race", ""), rid, page,
                                                                    self.server.cfg.get("features", {}).get("page_size", 50)))
            finally:
                con.close()
            self._json({"error": "unknown route"}, 404)
        except core.DataError as e:
            self._json({"error": str(e)}, 400)
        except sqlite3.Error:
            self._json({"error": "database error"}, 500)

    # ------------------------------------------------------------------ POST
    def do_POST(self):
        route = urlparse(self.path).path
        if route == "/api/agent/submit":
            return self._agent_submit()
        if route == "/api/sms":
            return self._sms()
        if route == "/api/ussd":
            return self._ussd()
        if route in ("/api/agent/code/request", "/api/agent/code/verify"):
            return self._agent_code(route.rsplit("/", 1)[1])
        if route not in POST_ADMIN:
            return self._json({"error": "unknown route"}, 404)
        if not self._admin_ok(reviewer=route in REVIEWER_OK):
            return
        body = self._read_json(MAX_BODY)
        if body is None:
            return
        try:
            with self.server.write_lock:
                con = core.connect(self.server.db)
                try:
                    self.server.cache.clear()
                    transmit.clear_cache()
                    if route == "/api/admin/review":
                        who = self.staff_name or " ".join(str(body.get("reviewer", "")).split()) or ("tester" if self.server.open_test else "")
                        if not 2 <= len(who) <= 60:
                            raise core.DataError("enter your name (2 to 60 letters): every decision is recorded against it")
                        return self._json(transmit.review(con, int(body.get("id") or 0), str(body.get("decision", "")), "reviewer: " + who,
                                                          str(body.get("note", ""))[:500], photo_checked=bool(body.get("photo_checked"))))
                    if route == "/api/admin/unaccept":
                        who = self.staff_name or " ".join(str(body.get("reviewer", "")).split()) or ("tester" if self.server.open_test else "")
                        if not 2 <= len(who) <= 60:
                            raise core.DataError("enter your name (2 to 60 letters): every decision is recorded against it")
                        return self._json(transmit.unaccept(con, int(body.get("id") or 0), "reviewer: " + who, str(body.get("note", ""))[:500]))
                    if route == "/api/admin/status":
                        core.set_status(con, str(body.get("election", "")), str(body.get("status", "")))
                        return self._json({"ok": True})
                    files = body.get("files")
                    if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
                        raise core.DataError("files must be an object of {file name: csv text}")
                    dry = bool(body.get("dry_run", True))
                    meta = body.get("meta") if isinstance(body.get("meta"), dict) else None
                    backup = None
                    if not dry:
                        backup = os.path.basename(core.backup(self.server.db))
                    summary, findings = core.load_files(con, str(body.get("election", "")), files, self.server.cfg,
                                                        meta, dry_run=dry)
                    return self._json({"ok": True, "committed": not dry, "summary": summary, "backup": backup,
                                       "findings": [{"severity": s, "message": m} for s, m in findings]})
                finally:
                    con.close()
        except core.DataError as e:
            self._json({"ok": False, "error": str(e)}, 400)
        except sqlite3.Error as e:
            self._json({"ok": False, "error": "database error: " + str(e)}, 500)

    def _command(self, route, q, who, v):
        election = q.get("election", "")
        con = core.connect(self.server.db)
        try:
            if not con.execute("SELECT 1 FROM elections WHERE id=?", (election,)).fetchone():
                return self._json({"error": "unknown election"}, 404)
            scope = v["scope_path"] if who == "coordinator" else ""
            if q.get("region"):                                   # narrow further, never wider
                p = party.find_region(con, election, q["region"])["path"]
                if scope and not p.startswith(scope):
                    return self._deny(403, "that place is outside your area")
                scope = p
            name = route[8:]
            ckey = ("cmd", name, election, scope, q.get("county") or "")
            hit = self.server.cache.get(ckey)
            if hit and hit[0] > time.time() - COMMAND_TTL:
                return self._send(200, hit[1], hit[2], hit[3])
            _send = self._send

            def keep(code, body, ctype, extra=None):                 # command views take 1-2 s at national scale: reuse for a few seconds
                if code == 200 and self.server.cache_ttl > 0:
                    self.server.cache[ckey] = (time.time(), body, ctype, extra)
                _send(code, body, ctype, extra)
            self._send = keep
            if name == "silent.csv":
                return self._send(200, party.silent_csv(con, election, scope, q.get("county") or None).encode(),
                                  "text/csv; charset=utf-8", {"Cache-Control": "no-store", "Content-Disposition": "attachment; filename=silent_stations.csv"})
            if name == "silent":
                return self._json(party.silent(con, election, scope, q.get("county") or None))
            if name == "alerts":
                return self._json(party.alerts(con, election, scope, self.server.party_code))
            if name == "compare":
                return self._json(party.compare(con, election, scope))
            if name == "standing":
                if who == "coordinator":
                    return self._deny(403, "the national standing is not open to coordinator codes")
                return self._json(party.standing(con, election, self.server.party_code))
            return self._json({"error": "unknown route"}, 404)
        finally:
            con.close()

    def _sms(self):
        if not (self.server.sms_secret or self.server.open_test):
            return self._json({"error": "SMS is not enabled: start the server with KT_SMS_SECRET set"}, 404)
        u = urlparse(self.path)
        given = self.headers.get("X-Gateway-Secret", "") or parse_qs(u.query).get("secret", [""])[0]
        if not self.server.open_test and not hmac.compare_digest(given.encode(), self.server.sms_secret.encode()):
            return self._deny(401, "wrong or missing gateway secret")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n <= 0 or n > MAX_SMS_BODY:
            return self._json({"error": "bad body size"}, 413)
        raw = self.rfile.read(n).decode("utf-8", "replace")
        if "json" in self.headers.get("Content-Type", ""):
            try:
                d = json.loads(raw)
            except ValueError:
                return self._json({"error": "body must be JSON or a form"}, 400)
            if not isinstance(d, dict):
                return self._json({"error": "body must be an object"}, 400)
        else:
            d = {k: v[0] for k, v in parse_qs(raw).items()}
        sender = str(d.get("from") or d.get("sender") or d.get("phone") or "")
        text = str(d.get("text") or d.get("message") or d.get("body") or "")
        con = core.connect(self.server.db)
        try:
            with self.server.write_lock:
                self.server.cache.clear()
                reply = sms.handle(con, sender, text, str(d.get("id") or ""))
        except sqlite3.Error:
            return self._json({"error": "could not save just now; send again"}, 503)
        finally:
            con.close()
        return self._json({"reply": reply})

    def _gateway_form(self):
        """Shared by /api/sms and /api/ussd: check the gateway secret, read a JSON or form body -> dict, or None (error sent)."""
        if not (self.server.sms_secret or self.server.open_test):
            self._json({"error": "not enabled: start the server with KT_SMS_SECRET set"}, 404)
            return None
        u = urlparse(self.path)
        given = self.headers.get("X-Gateway-Secret", "") or parse_qs(u.query).get("secret", [""])[0]
        if not self.server.open_test and not hmac.compare_digest(given.encode(), self.server.sms_secret.encode()):
            self._deny(401, "wrong or missing gateway secret")
            return None
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n <= 0 or n > MAX_SMS_BODY:
            self._json({"error": "bad body size"}, 413)
            return None
        raw = self.rfile.read(n).decode("utf-8", "replace")
        if "json" in self.headers.get("Content-Type", ""):
            try:
                d = json.loads(raw)
            except ValueError:
                d = None
            if not isinstance(d, dict):
                self._json({"error": "body must be a JSON object or a form"}, 400)
                return None
            return d
        return {k: v[0] for k, v in parse_qs(raw).items()}

    def _ussd(self):
        d = self._gateway_form()
        if d is None:
            return
        con = core.connect(self.server.db)
        try:
            with self.server.write_lock:
                self.server.cache.clear()
                try:
                    out = sms.ussd(con, str(d.get("phoneNumber") or d.get("phone") or ""), str(d.get("sessionId") or ""), str(d.get("text") or ""))
                except transmit.RateError as e:
                    out = "END " + str(e)
                except core.DataError as e:
                    out = "END " + str(e)[:150]
        except sqlite3.Error:
            out = "END Could not save just now. Dial again."
        finally:
            con.close()
        self._send(200, out.encode("utf-8"), "text/plain; charset=utf-8", {"Cache-Control": "no-store"})

    def _agent_code(self, step):
        """Sign in with a one-time code texted to the agent's registered phone, instead of the long secret code."""
        if not (self.server.sms_out_url or self.server.open_test):
            return self._json({"error": "sign-in by text code is not enabled on this server"}, 404)
        body = self._read_json(4096)
        if body is None:
            return
        con = core.connect(self.server.db)
        try:
            with self.server.write_lock:
                if step == "request":
                    return self._json(access.otp_request(con, str(body.get("phone", "")), self.server.sms_out, expose=self.server.open_test))
                try:
                    return self._json({"token": access.otp_verify(con, str(body.get("phone", "")), str(body.get("code", "")))})
                except transmit.AuthError as e:
                    time.sleep(0.5)
                    return self._json({"error": str(e)}, 401)
        finally:
            con.close()

    def _agent_submit(self):
        token = self._bearer()
        body = self._read_json(MAX_AGENT_BODY)
        if body is None:
            return
        con = core.connect(self.server.db)
        try:
            agent = self._agent(con)
            if agent.get("clerk"):
                body["via"], body["clerk"] = "callcentre", agent["clerk"]
            else:
                body.pop("via", None)
            transmit.check_rate(agent["id"])
            photo = transmit.save_photo(self.server.photo_dir, agent["election_id"], body["photo"]) if body.get("photo") else None
            with self.server.write_lock:                         # one writer at a time; decisions are quick
                result = transmit.submit(con, agent, body, photo)
            return self._json(result)
        except transmit.AuthError as e:
            time.sleep(0.3)
            self._json({"error": str(e)}, 401)
        except transmit.RateError as e:
            self._json({"error": str(e)}, 429)
        except core.DataError as e:
            self._json({"error": str(e)}, 422)
        except sqlite3.Error:
            self._json({"error": "the server could not save this just now; send it again"}, 503)
        finally:
            con.close()


def make_server(db, cfg, host="127.0.0.1", port=8080, verbose=False, admin_token=None, cache_ttl=None, photo_dir=None,
                party_name=None, party_code=None, sms_secret=None, sms_number=None, open_test=None):
    ThreadingHTTPServer.request_queue_size = 512          # a burst of agents must not be refused at the door
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.db, srv.cfg, srv.verbose = db, cfg, verbose
    srv.admin_token = os.environ.get("KT_ADMIN_TOKEN", "") if admin_token is None else admin_token
    env = os.environ.get
    srv_open = (env("KT_OPEN_TEST", "") == "1") if open_test is None else bool(open_test)
    if srv_open and host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError("TEST MODE switches every login off, so it only runs on this device (127.0.0.1). Never use it on a network or the internet.")
    if srv_open:
        transmit.RATE_MAX = 10 ** 6                              # no limit on how often a test agent may send
    srv.party = env("KT_PARTY", "") if party_name is None else party_name              # set = private party tally: sign-in required
    srv.party_code = env("KT_PARTY_CODE", "") if party_code is None else party_code    # the party's abbreviation on the ballot list
    srv.sms_secret = env("KT_SMS_SECRET", "") if sms_secret is None else sms_secret
    srv.sms_number = env("KT_SMS_NUMBER", "") if sms_number is None else sms_number
    srv.sms_out_url = env("KT_SMS_OUT_URL", "")                  # gateway address for texting sign-in codes
    srv.sms_out = access.gateway_sender(srv.sms_out_url, env("KT_SMS_OUT_KEY", ""))
    srv.open_test = srv_open
    srv.write_lock = threading.Lock()
    srv.cache, srv.cache_ttl = {}, float(os.environ.get("KT_CACHE_TTL", "2")) if cache_ttl is None else cache_ttl
    srv.photo_dir = photo_dir or os.environ.get("KT_PHOTO_DIR") or os.path.join(os.path.dirname(os.path.abspath(db)), "uploads")
    return srv


def serve_in_thread(db, cfg, port=0, admin_token=None, cache_ttl=0, photo_dir=None, **kw):
    srv = make_server(db, cfg, "127.0.0.1", port, admin_token=admin_token, cache_ttl=cache_ttl, photo_dir=photo_dir, **kw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
