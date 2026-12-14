"""JSON API + static file server (standard library only, works in Termux).

Public, read-only:
    GET /api/config                      branding, theme, race list (from config.json)
    GET /api/elections                   elections in the database
    GET /api/summary?election=ID         per-race coverage
    GET /api/view?election=&race=&region=&page=
    GET /api/search?election=&q=
    GET /api/health

Admin (only if the KT_ADMIN_TOKEN environment variable is set; send it as "Authorization: Bearer <token>"):
    GET  /api/admin/status               {"enabled": true|false}
    POST /api/admin/load                 {"election", "meta"?, "files": {"results.csv": "<text>"}, "dry_run": bool}
    POST /api/admin/status               {"election", "status"}

A load validates every row first and changes nothing if any row is bad. With dry_run=true it also changes
nothing when everything is fine, and returns the findings so you can look before committing. Every real load
makes a backup copy of the database first (backups/ next to the .db file).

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

WEB = os.path.join(core.HERE, "web")
CSP = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; base-uri 'none'; form-action 'none'"
MAX_BODY = 20 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = "KenyaTally/1.1"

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

    def _api(self, route, q):
        try:
            if route == "health":
                return self._json({"ok": True})
            if route == "config":
                return self._json(self.server.cfg)
            if route == "admin/status":
                return self._json({"enabled": bool(self.server.admin_token)})
            con = core.connect(self.server.db)
            try:
                if route == "elections":
                    return self._json([dict(r) for r in con.execute(
                        "SELECT id,name,year,kind,status,note FROM elections ORDER BY year DESC, id")])
                election = q.get("election", "")
                if not con.execute("SELECT 1 FROM elections WHERE id=?", (election,)).fetchone():
                    return self._json({"error": "unknown election"}, 404)
                if route == "summary":
                    return self._json(core.summary(con, election))
                if route == "search":
                    return self._json(core.search(con, election, q.get("q", "")))
                if route == "view":
                    rid = int(q["region"]) if q.get("region", "").isdigit() else None
                    page = int(q["page"]) if q.get("page", "").isdigit() else 1
                    return self._json(core.view(con, election, q.get("race", ""), rid, page,
                                                self.server.cfg.get("features", {}).get("page_size", 50)))
            finally:
                con.close()
            self._json({"error": "unknown route"}, 404)
        except core.DataError as e:
            self._json({"error": str(e)}, 400)
        except sqlite3.Error:
            self._json({"error": "database error"}, 500)

    # ------------------------------------------------------------------ POST (admin only)
    def do_POST(self):
        route = urlparse(self.path).path
        if route not in ("/api/admin/load", "/api/admin/status"):
            return self._json({"error": "unknown route"}, 404)
        if not self.server.admin_token:
            return self._json({"error": "admin is disabled: start the server with KT_ADMIN_TOKEN set"}, 404)
        given = self.headers.get("Authorization", "")
        if not given.startswith("Bearer ") or not hmac.compare_digest(given[7:].encode(), self.server.admin_token.encode()):
            time.sleep(0.5)                                      # slow down guessing
            return self._json({"error": "wrong or missing admin token"}, 401)
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n <= 0 or n > MAX_BODY:
            return self._json({"error": f"body must be 1 byte to {MAX_BODY // (1024 * 1024)} MB"}, 413)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            return self._json({"error": "body must be a JSON object"}, 400)
        try:
            with self.server.write_lock:
                con = core.connect(self.server.db)
                try:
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


def make_server(db, cfg, host="127.0.0.1", port=8080, verbose=False, admin_token=None):
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.db, srv.cfg, srv.verbose = db, cfg, verbose
    srv.admin_token = os.environ.get("KT_ADMIN_TOKEN", "") if admin_token is None else admin_token
    srv.write_lock = threading.Lock()
    return srv


def serve_in_thread(db, cfg, port=0, admin_token=None):
    srv = make_server(db, cfg, "127.0.0.1", port, admin_token=admin_token)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
