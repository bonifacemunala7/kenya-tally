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
    GET  /api/admin/photo?id=            the photo of a submission (image/jpeg)
    POST /api/admin/review               {"id", "decision": "approve"|"reject", "note"?}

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

import core
import transmit

WEB = os.path.join(core.HERE, "web")
CSP = "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; base-uri 'none'; form-action 'none'"
MAX_BODY = 20 * 1024 * 1024
MAX_AGENT_BODY = 3 * 1024 * 1024                  # numbers plus a downsized photo
CACHED = ("elections", "summary", "search", "view", "live")
POST_ADMIN = ("/api/admin/load", "/api/admin/status", "/api/admin/review")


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

    def _admin_ok(self):
        """True if the admin token is right; otherwise sends the error and returns False."""
        if not self.server.admin_token:
            self._json({"error": "admin is disabled: start the server with KT_ADMIN_TOKEN set"}, 404)
            return False
        if not hmac.compare_digest(self._bearer().encode(), self.server.admin_token.encode()):
            time.sleep(0.5)                                      # slow down guessing
            self._json({"error": "wrong or missing admin token"}, 401)
            return False
        return True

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
                return self._json(self.server.cfg)
            if route == "admin/status":
                return self._json({"enabled": bool(self.server.admin_token)})
            if route == "agent/form":
                con = core.connect(self.server.db)
                try:
                    return self._json(transmit.form(con, transmit.agent_for_token(con, self._bearer())))
                except transmit.AuthError as e:
                    time.sleep(0.3)
                    return self._json({"error": str(e)}, 401)
                finally:
                    con.close()
            if route in ("admin/held", "admin/photo"):
                if not self._admin_ok():
                    return
                con = core.connect(self.server.db)
                try:
                    if route == "admin/held":
                        return self._json(transmit.held(con, q.get("election", ""), 100))
                    data = transmit.read_photo(con, self.server.photo_dir, int(q["id"]) if q.get("id", "").isdigit() else 0)
                    return self._send(200, data, "image/jpeg", {"Cache-Control": "private, no-store"})
                finally:
                    con.close()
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
        if route not in POST_ADMIN:
            return self._json({"error": "unknown route"}, 404)
        if not self._admin_ok():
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
                        return self._json(transmit.review(con, int(body.get("id") or 0), str(body.get("decision", "")), "reviewer",
                                                          str(body.get("note", ""))[:500]))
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

    def _agent_submit(self):
        token = self._bearer()
        body = self._read_json(MAX_AGENT_BODY)
        if body is None:
            return
        con = core.connect(self.server.db)
        try:
            agent = transmit.agent_for_token(con, token)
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


def make_server(db, cfg, host="127.0.0.1", port=8080, verbose=False, admin_token=None, cache_ttl=None, photo_dir=None):
    ThreadingHTTPServer.request_queue_size = 512          # a burst of agents must not be refused at the door
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.db, srv.cfg, srv.verbose = db, cfg, verbose
    srv.admin_token = os.environ.get("KT_ADMIN_TOKEN", "") if admin_token is None else admin_token
    srv.write_lock = threading.Lock()
    srv.cache, srv.cache_ttl = {}, float(os.environ.get("KT_CACHE_TTL", "2")) if cache_ttl is None else cache_ttl
    srv.photo_dir = photo_dir or os.environ.get("KT_PHOTO_DIR") or os.path.join(os.path.dirname(os.path.abspath(db)), "uploads")
    return srv


def serve_in_thread(db, cfg, port=0, admin_token=None, cache_ttl=0, photo_dir=None):
    srv = make_server(db, cfg, "127.0.0.1", port, admin_token=admin_token, cache_ttl=cache_ttl, photo_dir=photo_dir)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
