"""Data layer: schema, CSV importers, import log, integrity checks and the read queries behind the API.

Standard library only (runs in Termux). Everything an election needs is data, not code:
add a new election by loading CSVs, not by editing this file.
"""
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LEVELS = ["national", "county", "constituency", "ward", "station"]
ROOT_CODE = "KE"


class DataError(Exception):
    """Bad input data. The message is meant to be shown to the person loading it."""


# --------------------------------------------------------------------------- connection / setup
def connect(path):
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA synchronous=NORMAL")                    # safe with WAL; far fewer disk syncs per submission
    return con


SCHEMA_VERSION = 5


def init_db(con):
    con.execute("PRAGMA journal_mode=WAL")                      # readers never block the writer (and vice versa)
    with open(os.path.join(HERE, "schema.sql"), encoding="utf-8") as f:
        con.executescript(f.read())
    migrate(con)
    con.commit()


def migrate(con):
    """Bring a database built by an older version up to date without losing data.
    v1 -> v2: results.votes became nullable (declared winners whose vote count is not loaded).
    v2 -> v3: live transmission tables (agents, submissions, tx_events); created by schema.sql, nothing to convert.
    v3 -> v4: party tables (watch_stations, official_forms, viewers, sms_log); created by schema.sql, nothing to convert."""
    info = {r["name"]: r for r in con.execute("PRAGMA table_info(results)")}
    if info and info["votes"]["notnull"]:
        con.executescript("""
            BEGIN;
            ALTER TABLE results RENAME TO results_old;
            CREATE TABLE results(
              candidate_id INTEGER NOT NULL, region_id INTEGER NOT NULL,
              votes INTEGER CHECK(votes IS NULL OR votes >= 0), source_id INTEGER,
              PRIMARY KEY(candidate_id, region_id));
            INSERT INTO results SELECT candidate_id, region_id, votes, source_id FROM results_old;
            DROP TABLE results_old;
            CREATE INDEX IF NOT EXISTS ix_results_region ON results(region_id);
            COMMIT;""")
    con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def load_config(path=None):
    with open(path or os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def upsert_election(con, meta, races):
    con.execute(
        "INSERT INTO elections(id,name,year,kind,status,note) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, year=excluded.year, kind=excluded.kind, "
        "status=excluded.status, note=excluded.note",
        (meta["id"], meta["name"], meta.get("year"), meta.get("kind", "official"),
         meta.get("status", "archived"), meta.get("note", "")))
    for i, r in enumerate(races):
        con.execute(
            "INSERT INTO races(election_id,code,name,level,ord) VALUES(?,?,?,?,?) "
            "ON CONFLICT(election_id,code) DO UPDATE SET name=excluded.name, level=excluded.level, ord=excluded.ord",
            (meta["id"], r["code"], r["name"], r["level"], i))


def lr_alloc(total, weights):
    """Split an integer total across weights exactly (largest remainder method)."""
    s = float(sum(weights))
    raw = [total * w / s for w in weights]
    base = [int(x) for x in raw]
    order = sorted(range(len(raw)), key=lambda i: raw[i] - base[i], reverse=True)
    for i in order[:total - sum(base)]:
        base[i] += 1
    return base


# --------------------------------------------------------------------------- regions
def add_region(con, election, level, code, name, parent_id, registered=None):
    row = con.execute("SELECT id FROM regions WHERE election_id=? AND level=? AND code=?",
                      (election, level, code)).fetchone()
    if row:
        con.execute("UPDATE regions SET name=?, registered=COALESCE(?,registered) WHERE id=?",
                    (name, registered, row["id"]))
        return row["id"]
    cur = con.execute("INSERT INTO regions(election_id,level,code,name,parent_id,path,registered) "
                      "VALUES(?,?,?,?,?,'',?)", (election, level, code, name, parent_id, registered))
    rid = cur.lastrowid
    ppath = "/"
    if parent_id:
        ppath = con.execute("SELECT path FROM regions WHERE id=?", (parent_id,)).fetchone()["path"]
    con.execute("UPDATE regions SET path=? WHERE id=?", (ppath + str(rid) + "/", rid))
    return rid


def ensure_root(con, election, name="Kenya"):
    return add_region(con, election, "national", ROOT_CODE, name, None)


def rollup_registered(con, election):
    """Fill missing registered-voter totals on parents from their children, bottom-up."""
    for level in reversed(LEVELS[:-1]):
        con.execute(
            "UPDATE regions SET registered=(SELECT SUM(c.registered) FROM regions c WHERE c.parent_id=regions.id) "
            "WHERE election_id=? AND level=? AND registered IS NULL AND EXISTS "
            "(SELECT 1 FROM regions c WHERE c.parent_id=regions.id AND c.registered IS NOT NULL)",
            (election, level))


class Index:
    """In-memory lookup of an election's regions, so bulk imports avoid one query per row."""

    def __init__(self, con, election):
        self.by_key, self.by_id = {}, {}
        for r in con.execute("SELECT id,level,code,path FROM regions WHERE election_id=?", (election,)):
            self.by_key[(r["level"], r["code"])] = r["id"]
            self.by_id[r["id"]] = (r["level"], r["path"])

    def find(self, level, code, line="?"):
        if level not in LEVELS:
            raise DataError(f"line {line}: unknown level '{level}' (use one of {', '.join(LEVELS)})")
        if level == "national" and not code:
            code = ROOT_CODE
        rid = self.by_key.get((level, code))
        if rid is None:
            raise DataError(f"line {line}: no {level} with code '{code}' (load regions.csv first)")
        return rid

    def ancestor_at(self, rid, level):
        """The region at `level` that is rid itself or one of its ancestors, or None."""
        for x in self.by_id[rid][1].strip("/").split("/"):
            if self.by_id[int(x)][0] == level:
                return int(x)
        return None


# --------------------------------------------------------------------------- CSV helpers
def read_csv(path, required):
    with open(path, newline="", encoding="utf-8-sig") as f:
        rd = csv.DictReader(f)
        missing = [c for c in required if c not in (rd.fieldnames or [])]
        if missing:
            raise DataError(f"{os.path.basename(path)}: missing column(s): {', '.join(missing)}")
        rows = []
        for i, r in enumerate(rd, 2):
            r = {k.strip(): (v or "").strip() for k, v in r.items() if k and not isinstance(v, list)}
            if any(r.values()):
                r["_line"] = i
                rows.append(r)
    return rows


def to_int(s, what, line, blank_ok=False):
    s = (s or "").replace(",", "").strip()
    if s == "":
        if blank_ok:
            return None
        raise DataError(f"line {line}: {what} is blank")
    try:
        v = int(s)
    except ValueError:
        raise DataError(f"line {line}: {what} '{s}' is not a whole number")
    if v < 0:
        raise DataError(f"line {line}: {what} is negative ({v})")
    return v


def _race_levels(con, election):
    return {r["code"]: r["level"] for r in con.execute("SELECT code,level FROM races WHERE election_id=?", (election,))}


def _source_ids(con, election):
    return {r["key"]: r["id"] for r in con.execute("SELECT id,key FROM sources WHERE election_id=?", (election,))}


def _cand_ids(con, election):
    return {(r["race"], r["contest_region_id"], r["name"]): r["id"]
            for r in con.execute("SELECT id,race,contest_region_id,name FROM candidates WHERE election_id=?", (election,))}


# --------------------------------------------------------------------------- importers
def import_sources(con, election, path):
    rows = read_csv(path, ["key", "label"])
    for r in rows:
        con.execute("INSERT INTO sources(election_id,key,label,url,note) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(election_id,key) DO UPDATE SET label=excluded.label,url=excluded.url,note=excluded.note",
                    (election, r["key"], r["label"], r.get("url", ""), r.get("note", "")))
    return len(rows)


def import_parties(con, election, path):
    rows = read_csv(path, ["abbr", "name"])
    for r in rows:
        con.execute("INSERT INTO parties(election_id,abbr,name,colour) VALUES(?,?,?,?) "
                    "ON CONFLICT(election_id,abbr) DO UPDATE SET name=excluded.name,colour=excluded.colour",
                    (election, r["abbr"], r["name"], r.get("colour", "")))
    return len(rows)


def import_regions(con, election, path):
    rows = read_csv(path, ["level", "code", "name"])
    for r in rows:
        if r["level"] not in LEVELS:
            raise DataError(f"line {r['_line']}: unknown level '{r['level']}'")
    rows.sort(key=lambda r: LEVELS.index(r["level"]))        # parents before children
    root = ensure_root(con, election)
    idx = {(r["level"], r["code"]): r["id"] for r in
           con.execute("SELECT id,level,code FROM regions WHERE election_id=?", (election,))}
    for r in rows:
        lvl = r["level"]
        if lvl == "national":
            add_region(con, election, "national", ROOT_CODE, r["name"], None)
            continue
        plevel = LEVELS[LEVELS.index(lvl) - 1]
        parent = root if plevel == "national" else idx.get((plevel, r.get("parent_code", "")))
        if parent is None:
            raise DataError(f"line {r['_line']}: {lvl} '{r['code']}' has unknown {plevel} parent_code "
                            f"'{r.get('parent_code', '')}'")
        idx[(lvl, r["code"])] = add_region(con, election, lvl, r["code"], r["name"], parent,
                                           to_int(r.get("registered"), "registered", r["_line"], True))
    rollup_registered(con, election)
    return len(rows)


def import_candidates(con, election, path):
    rows = read_csv(path, ["race", "region_code", "candidate"])
    levels, idx = _race_levels(con, election), Index(con, election)
    for r in rows:
        if r["race"] not in levels:
            raise DataError(f"line {r['_line']}: unknown race '{r['race']}'")
        contest = idx.find(levels[r["race"]], r["region_code"], r["_line"])
        con.execute("INSERT INTO candidates(election_id,race,contest_region_id,name,party,running_mate) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(election_id,race,contest_region_id,name) DO UPDATE SET "
                    "party=excluded.party, running_mate=excluded.running_mate",
                    (election, r["race"], contest, r["candidate"], r.get("party", ""), r.get("running_mate", "")))
    return len(rows)


def _resolve(r, levels, idx, line):
    race = r["race"]
    if race not in levels:
        raise DataError(f"line {line}: unknown race '{race}'")
    reg = idx.find(r["region_level"], r["region_code"], line)
    if r.get("contest_code"):
        contest = idx.find(levels[race], r["contest_code"], line)
        if not idx.by_id[reg][1].startswith(idx.by_id[contest][1]):
            raise DataError(f"line {line}: region is not inside contest '{r['contest_code']}'")
    else:
        contest = idx.ancestor_at(reg, levels[race])
        if contest is None:
            raise DataError(f"line {line}: a {r['region_level']} row cannot hold results for the "
                            f"{race} race (that contest is decided at {levels[race]} level)")
    return reg, contest


def import_results(con, election, path):
    rows = read_csv(path, ["race", "region_level", "region_code", "candidate", "votes"])
    levels, idx = _race_levels(con, election), Index(con, election)
    cands, srcs = _cand_ids(con, election), _source_ids(con, election)
    batch = []
    for r in rows:
        reg, contest = _resolve(r, levels, idx, r["_line"])
        cid = cands.get((r["race"], contest, r["candidate"]))
        if cid is None:
            raise DataError(f"line {r['_line']}: candidate '{r['candidate']}' is not registered for this "
                            f"{r['race']} contest (add them to candidates.csv)")
        # a blank vote count is allowed: it means "declared winner, votes not loaded" (use coverage=winner_only)
        batch.append((cid, reg, to_int(r["votes"], "votes", r["_line"], blank_ok=True), srcs.get(r.get("source", ""))))
    con.executemany("INSERT OR REPLACE INTO results(candidate_id,region_id,votes,source_id) VALUES(?,?,?,?)", batch)
    return len(batch)


def import_status(con, election, path):
    rows = read_csv(path, ["race", "region_level", "region_code"])
    levels, idx, srcs = _race_levels(con, election), Index(con, election), _source_ids(con, election)
    for r in rows:
        if r["race"] not in levels:
            raise DataError(f"line {r['_line']}: unknown race '{r['race']}'")
        reg = idx.find(r["region_level"], r["region_code"], r["_line"])
        cov = r.get("coverage") or "complete"
        if cov not in ("complete", "winner_only", "partial"):
            raise DataError(f"line {r['_line']}: coverage must be complete, winner_only or partial")
        con.execute("INSERT OR REPLACE INTO contest_status(race,region_id,registered,valid,rejected,coverage,source_id) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (r["race"], reg, to_int(r.get("registered"), "registered", r["_line"], True),
                     to_int(r.get("valid"), "valid", r["_line"], True),
                     to_int(r.get("rejected"), "rejected", r["_line"], True), cov, srcs.get(r.get("source", ""))))
    return len(rows)


def import_reference(con, election, path):
    rows = read_csv(path, ["race", "region_level", "region_code", "candidate", "votes"])
    levels, idx = _race_levels(con, election), Index(con, election)
    cands, srcs = _cand_ids(con, election), _source_ids(con, election)
    for r in rows:
        reg, contest = _resolve(r, levels, idx, r["_line"])
        cid = cands.get((r["race"], contest, r["candidate"]))
        if cid is None:
            raise DataError(f"line {r['_line']}: unknown candidate '{r['candidate']}'")
        con.execute("INSERT OR REPLACE INTO reference_totals(candidate_id,region_id,votes,source_id) VALUES(?,?,?,?)",
                    (cid, reg, to_int(r["votes"], "votes", r["_line"]), srcs.get(r.get("source", ""))))
    return len(rows)


LOAD_ORDER = [("sources.csv", import_sources), ("parties.csv", import_parties), ("regions.csv", import_regions),
              ("candidates.csv", import_candidates), ("results.csv", import_results),
              ("status.csv", import_status), ("reference.csv", import_reference)]


def log_import(con, election, path, rows):
    last = con.execute("SELECT hash FROM import_log ORDER BY seq DESC LIMIT 1").fetchone()
    prev = last["hash"] if last else "0" * 64
    with open(path, "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    h = hashlib.sha256("|".join([prev, ts, election, os.path.basename(path), sha, str(rows)]).encode()).hexdigest()
    con.execute("INSERT INTO import_log(ts,election_id,file,sha256,rows,prev_hash,hash) VALUES(?,?,?,?,?,?,?)",
                (ts, election, os.path.basename(path), sha, rows, prev, h))


def verify_log(con):
    """Returns the seq of the first broken import-log entry, or None if the chain is intact."""
    prev = "0" * 64
    for r in con.execute("SELECT * FROM import_log ORDER BY seq"):
        h = hashlib.sha256("|".join([prev, r["ts"], r["election_id"], r["file"], r["sha256"],
                                     str(r["rows"])]).encode()).hexdigest()
        if r["prev_hash"] != prev or r["hash"] != h:
            return r["seq"]
        prev = r["hash"]
    return None


def load_dir(con, datadir, cfg):
    """Load one election folder (election.json + any of the CSVs). All-or-nothing."""
    with open(os.path.join(datadir, "election.json"), encoding="utf-8") as f:
        meta = json.load(f)
    summary = {}
    try:
        upsert_election(con, meta, cfg["races"])
        ensure_root(con, meta["id"])
        for fname, fn in LOAD_ORDER:
            p = os.path.join(datadir, fname)
            if os.path.exists(p):
                try:
                    n = fn(con, meta["id"], p)
                except DataError as e:
                    raise DataError(f"{fname}: {e}")
                log_import(con, meta["id"], p, n)
                summary[fname] = n
        con.commit()
    except Exception:
        con.rollback()
        raise
    return meta["id"], summary


ALLOWED_FILES = [f for f, _ in LOAD_ORDER]
ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
STATUSES = ("rehearsal", "live", "declared", "archived")
KINDS = ("official", "parallel", "simulation")


def load_files(con, election, files, cfg, meta=None, dry_run=False):
    """Load CSV texts ({filename: text}) into an election, all-or-nothing. With dry_run=True everything is
    validated and checked, then rolled back, so nothing changes. Returns (summary, findings)."""
    if not ID_RE.match(election or ""):
        raise DataError("election id must be 2-32 characters: lowercase letters, digits, underscore, starting with a letter")
    bad = [n for n in files if n not in ALLOWED_FILES]
    if bad:
        raise DataError(f"unexpected file(s): {', '.join(bad)}. Allowed: {', '.join(ALLOWED_FILES)}")
    if not files:
        raise DataError("no files supplied")
    exists = con.execute("SELECT * FROM elections WHERE id=?", (election,)).fetchone()
    if not exists and not meta:
        raise DataError(f"election '{election}' does not exist: supply its name, year and kind to create it")
    m = dict(meta or {})
    if exists:
        for k in ("name", "year", "kind", "status", "note"):
            m.setdefault(k, exists[k])
    m["id"] = election
    if not m.get("name"):
        raise DataError("election name is required")
    if m.get("kind", "official") not in KINDS or m.get("status", "live") not in STATUSES:
        raise DataError(f"kind must be one of {KINDS} and status one of {STATUSES}")
    tmp = tempfile.mkdtemp()
    try:
        for n, text in files.items():
            with open(os.path.join(tmp, n), "w", encoding="utf-8", newline="") as f:
                f.write(text)
        summary = {}
        upsert_election(con, m, cfg["races"])
        ensure_root(con, election)
        for fname, fn in LOAD_ORDER:
            p = os.path.join(tmp, fname)
            if os.path.exists(p):
                try:
                    n = fn(con, election, p)
                except DataError as e:
                    raise DataError(f"{fname}: {e}")
                log_import(con, election, p, n)
                summary[fname] = n
        findings = check(con, election, cfg)
        if dry_run:
            con.rollback()
        else:
            con.commit()
        return summary, findings
    except Exception:
        con.rollback()
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def set_status(con, election, status):
    if status not in STATUSES:
        raise DataError(f"status must be one of {STATUSES}")
    if not con.execute("UPDATE elections SET status=? WHERE id=?", (status, election)).rowcount:
        raise DataError("unknown election")
    con.commit()


def backup(db_path, dest_dir=None, keep=20):
    """Consistent copy of the live database (safe while the server is running). Returns the new file's path."""
    dest_dir = dest_dir or os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")
    os.makedirs(dest_dir, exist_ok=True)
    out = os.path.join(dest_dir, os.path.splitext(os.path.basename(db_path))[0] + "-" +
                       time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + ".db")
    src, dst = sqlite3.connect(db_path), sqlite3.connect(out)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    olds = sorted(f for f in os.listdir(dest_dir) if f.endswith(".db"))
    for f in olds[:-keep]:
        os.remove(os.path.join(dest_dir, f))
    return out


# --------------------------------------------------------------------------- integrity checks
def check(con, election, cfg=None):
    """Return a list of (severity, message). severity: 'error' | 'warn' | 'info'."""
    out = []
    for s in con.execute("""SELECT s.race, s.coverage, g.name, s.valid, s.registered, s.rejected,
        (SELECT SUM(r.votes) FROM results r JOIN candidates c ON c.id=r.candidate_id
          WHERE r.region_id=s.region_id AND c.race=s.race) AS summed
        FROM contest_status s JOIN regions g ON g.id=s.region_id WHERE g.election_id=?""", (election,)):
        if s["coverage"] == "complete" and s["valid"] is not None and s["summed"] is not None \
                and s["summed"] != s["valid"]:
            out.append(("warn", f"{s['race']} / {s['name']}: valid votes {s['valid']:,} but candidate rows sum to "
                                f"{s['summed']:,} ({s['valid'] - s['summed']:+,})"))
        if s["registered"] is not None and s["valid"] is not None and \
                s["valid"] + (s["rejected"] or 0) > s["registered"]:
            out.append(("error", f"{s['race']} / {s['name']}: votes cast exceed registered voters"))
    for r in con.execute("""SELECT c.race, g.name, c.name AS cand, t.votes AS official,
        (SELECT SUM(r.votes) FROM results r JOIN regions x ON x.id=r.region_id
          WHERE r.candidate_id=c.id AND x.path>=g.path AND x.path<g.path||'z') AS summed
        FROM reference_totals t JOIN candidates c ON c.id=t.candidate_id JOIN regions g ON g.id=t.region_id
        WHERE g.election_id=?""", (election,)):
        d = (r["summed"] or 0) - r["official"]
        if d:
            out.append(("warn", f"{r['race']} / {r['cand']} in {r['name']}: published total "
                                f"{r['official']:,} vs summed rows {r['summed'] or 0:,} ({d:+,})"))
    for r in con.execute("""SELECT c.race, COUNT(*) n FROM candidates c WHERE c.election_id=? AND NOT EXISTS
        (SELECT 1 FROM results x WHERE x.candidate_id=c.id) GROUP BY c.race""", (election,)):
        out.append(("info", f"{r['race']}: {r['n']} candidate(s) have no results yet"))
    for r in con.execute("""SELECT c.race, COUNT(*) n FROM results x JOIN candidates c ON c.id=x.candidate_id
        WHERE c.election_id=? AND x.votes IS NULL GROUP BY c.race""", (election,)):
        out.append(("info", f"{r['race']}: {r['n']} declared winner(s) loaded without a vote count"))
    if cfg and cfg.get("expected_counts"):
        for level, want in cfg["expected_counts"].items():
            have = con.execute("SELECT COUNT(*) FROM regions WHERE election_id=? AND level=?", (election, level)).fetchone()[0]
            if have and have != want:
                out.append(("warn", f"{level}: {have} loaded, {want} expected"))
            elif not have:
                out.append(("info", f"{level}: none loaded (expected {want})"))
    broken = verify_log(con)
    if broken is not None:
        out.append(("error", f"import log chain is broken at entry {broken}"))
    return out


# --------------------------------------------------------------------------- read queries (API)
def _bounds(region):
    return region["path"], region["path"] + "z"


def region_dict(r):
    return {k: r[k] for k in ("id", "level", "code", "name", "registered")}


def get_region(con, rid):
    return con.execute("SELECT * FROM regions WHERE id=?", (rid,)).fetchone()


def root_region(con, election):
    return con.execute("SELECT * FROM regions WHERE election_id=? AND level='national' ORDER BY id LIMIT 1",
                       (election,)).fetchone()


def ancestors_of(con, r):
    ids = [int(x) for x in r["path"].strip("/").split("/")]
    rows = {x["id"]: x for x in con.execute(
        "SELECT * FROM regions WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)}
    return [region_dict(rows[i]) for i in ids if i in rows]


def _party_colours(con, election):
    return {r["abbr"]: r["colour"] for r in con.execute("SELECT abbr,colour FROM parties WHERE election_id=?", (election,))}


def contest_results(con, election, race, contest_id, region, colours):
    lo, hi = _bounds(region)
    rows = con.execute("""
        SELECT c.id, c.name, c.party, c.running_mate, COALESCE(SUM(r.votes),0) AS votes, COUNT(r.region_id) AS n
        FROM candidates c
        LEFT JOIN results r ON r.candidate_id=c.id AND r.region_id IN
            (SELECT id FROM regions WHERE election_id=? AND path>=? AND path<?)
        WHERE c.election_id=? AND c.race=? AND c.contest_region_id=?
        GROUP BY c.id ORDER BY votes DESC, c.name""", (election, lo, hi, election, race, contest_id)).fetchall()
    total = sum(r["votes"] for r in rows)
    return [{"id": r["id"], "name": r["name"], "party": r["party"], "party_colour": colours.get(r["party"]),
             "running_mate": r["running_mate"], "votes": r["votes"], "rows": r["n"],
             "share": (100.0 * r["votes"] / total) if total else None} for r in rows], total


def _status_totals(con, election, race, region):
    lo, hi = _bounds(region)
    s = con.execute("""SELECT SUM(s.registered) reg, SUM(s.valid) valid, SUM(s.rejected) rej, COUNT(*) n,
        SUM(s.coverage='winner_only') wo, SUM(s.coverage='partial') pa
        FROM contest_status s JOIN regions g ON g.id=s.region_id
        WHERE s.race=? AND g.election_id=? AND g.path>=? AND g.path<?""", (race, election, lo, hi)).fetchone()
    return s


def _coverage(has_data, st):
    if not has_data:
        return "no_data"
    if st["n"] and st["wo"]:
        return "winner_only"
    if st["n"] and st["pa"]:
        return "partial"
    return "complete" if st["n"] else "unverified"


def _flags(con, election, race, region):
    lo, hi = _bounds(region)
    flags = []
    for m in con.execute("""SELECT g.name, s.valid, s.registered, s.rejected,
        (SELECT SUM(r.votes) FROM results r JOIN candidates c ON c.id=r.candidate_id
          WHERE r.region_id=s.region_id AND c.race=s.race) AS summed
        FROM contest_status s JOIN regions g ON g.id=s.region_id
        WHERE s.race=? AND g.election_id=? AND g.path>=? AND g.path<? AND s.coverage='complete'
          AND g.level!='station'""",     # station rows are checked when they are submitted; scanning 55,000 of them per view is slow
                         (race, election, lo, hi)):
        if m["valid"] is not None and m["summed"] is not None and m["summed"] != m["valid"]:
            flags.append(f"{m['name']}: reported valid votes {m['valid']:,}, but candidate rows add up to "
                         f"{m['summed']:,} (difference {m['valid'] - m['summed']:+,}).")
        if m["registered"] is not None and m["valid"] is not None and \
                m["valid"] + (m["rejected"] or 0) > m["registered"]:
            flags.append(f"{m['name']}: votes cast exceed registered voters.")
    return flags


def view(con, election, race_code, rid=None, page=1, per=50):
    race = con.execute("SELECT * FROM races WHERE election_id=? AND code=?", (election, race_code)).fetchone()
    if not race:
        raise DataError("unknown race")
    region = get_region(con, rid) if rid else root_region(con, election)
    if not region or region["election_id"] != election:
        raise DataError("unknown region")
    colours = _party_colours(con, election)
    out = {"election": election, "race": {"code": race["code"], "name": race["name"], "level": race["level"]},
           "region": region_dict(region), "ancestors": ancestors_of(con, region)}
    rl, gl = LEVELS.index(race["level"]), LEVELS.index(region["level"])

    if gl >= rl:                                               # a single contest (or a part of one)
        contest = next((a for a in out["ancestors"] if a["level"] == race["level"]), None)
        cands, total = contest_results(con, election, race_code, contest["id"], region, colours)
        has_data = any(c["rows"] for c in cands)
        cands = [c for c in cands if c["rows"]] if has_data and not total else cands   # winner-only: show who won
        st = _status_totals(con, election, race_code, region)
        valid = st["valid"] if st["valid"] is not None else total
        registered = st["reg"] or region["registered"]
        rejected = st["rej"]
        turnout = (100.0 * (valid + (rejected or 0)) / registered) if registered and valid else None
        out.update(mode="contest", contest=contest, candidates=cands, has_data=has_data,
                   coverage=_coverage(has_data, st),
                   totals={"candidate_votes": total, "valid": valid if total else None, "registered": registered,
                           "rejected": rejected, "turnout": turnout}, flags=_flags(con, election, race_code, region))
        if contest["id"] == region["id"]:
            ref = con.execute("""SELECT c.name, t.votes FROM reference_totals t JOIN candidates c ON c.id=t.candidate_id
                WHERE c.race=? AND t.region_id=?""", (race_code, region["id"])).fetchall()
            if ref:
                summed = {c["name"]: c["votes"] for c in cands}
                out["reference"] = [{"candidate": r["name"], "published": r["votes"], "summed": summed.get(r["name"], 0),
                                     "diff": summed.get(r["name"], 0) - r["votes"]} for r in ref]
        kids = con.execute("SELECT * FROM regions WHERE parent_id=? ORDER BY code", (region["id"],)).fetchall()
        leaders = {}
        if kids and has_data:
            for row in con.execute("""SELECT ch.id AS child, c.name, c.party, COALESCE(SUM(r.votes),0) AS votes
                FROM regions ch
                JOIN regions g ON g.election_id=ch.election_id AND g.path>=ch.path AND g.path<ch.path||'z'
                JOIN results r ON r.region_id=g.id
                JOIN candidates c ON c.id=r.candidate_id AND c.race=? AND c.contest_region_id=?
                WHERE ch.parent_id=? GROUP BY ch.id, c.id""", (race_code, contest["id"], region["id"])):
                leaders.setdefault(row["child"], []).append(row)
        children = []
        for k in kids:
            d = region_dict(k)
            rows = leaders.get(k["id"])
            if rows:
                tot = sum(x["votes"] for x in rows)
                top = max(rows, key=lambda x: x["votes"])
                d.update(total=tot, leader={"name": top["name"], "party": top["party"],
                                            "party_colour": colours.get(top["party"]),
                                            "share": 100.0 * top["votes"] / tot if tot else None})
                if not tot:
                    d["total"] = None
            children.append(d)
        out["children"] = children
    else:                                                      # region is above the race level: list the contests
        lo, hi = _bounds(region)
        total_n = con.execute("SELECT COUNT(*) FROM regions WHERE election_id=? AND level=? AND path>=? AND path<?",
                              (election, race["level"], lo, hi)).fetchone()[0]
        page = max(1, page)
        contests = con.execute("""SELECT * FROM regions WHERE election_id=? AND level=? AND path>=? AND path<?
            ORDER BY code LIMIT ? OFFSET ?""", (election, race["level"], lo, hi, per, (page - 1) * per)).fetchall()
        items = []
        for c in contests:
            cands, total = contest_results(con, election, race_code, c["id"], c, colours)
            has_data = any(x["rows"] for x in cands)
            st = _status_totals(con, election, race_code, c)
            item = region_dict(c)
            item.update(total=total, has_data=has_data, coverage=_coverage(has_data, st), candidates_count=len(cands))
            if has_data:
                item["leader"] = cands[0]
                if total and len(cands) > 1:
                    item["margin"] = cands[0]["votes"] - cands[1]["votes"]
            items.append(item)
        out.update(mode="contests", contests=items, page=page, per=per, total_contests=total_n)
    lo_src = con.execute("""SELECT DISTINCT s.label, s.url, s.note FROM sources s JOIN results r ON r.source_id=s.id
        JOIN candidates c ON c.id=r.candidate_id WHERE c.race=? AND c.election_id=?""", (race_code, election)).fetchall()
    out["sources"] = [dict(x) for x in lo_src]
    return out


def summary(con, election):
    return [dict(r) for r in con.execute("""
        SELECT r.code, r.name, r.level,
          (SELECT COUNT(*) FROM regions g WHERE g.election_id=r.election_id AND g.level=r.level) AS contests,
          (SELECT COUNT(DISTINCT c.contest_region_id) FROM candidates c JOIN results x ON x.candidate_id=c.id
            WHERE c.election_id=r.election_id AND c.race=r.code) AS with_results,
          (SELECT COALESCE(SUM(x.votes),0) FROM results x JOIN candidates c ON c.id=x.candidate_id
            WHERE c.election_id=r.election_id AND c.race=r.code) AS votes
        FROM races r WHERE r.election_id=? ORDER BY r.ord""", (election,))]


def search(con, election, q, limit=20):
    q = (q or "").strip()
    if len(q) < 2:
        return []
    like = "%" + q.replace("%", "").replace("_", "") + "%"
    return [region_dict(r) for r in con.execute(
        "SELECT * FROM regions WHERE election_id=? AND name LIKE ? AND level!='national' "
        "ORDER BY CASE level WHEN 'county' THEN 1 WHEN 'constituency' THEN 2 ELSE 3 END, name LIMIT ?",
        (election, like, limit))]


def export_csv(con, election, path):
    """Flat results file: one row per candidate per reporting region (for sharing or audit)."""
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["race", "contest", "region_level", "region_code", "region", "candidate", "party", "votes"])
        for r in con.execute("""SELECT c.race, k.name AS contest, g.level, g.code, g.name AS region,
            c.name AS cand, c.party, r.votes FROM results r JOIN candidates c ON c.id=r.candidate_id
            JOIN regions g ON g.id=r.region_id JOIN regions k ON k.id=c.contest_region_id
            WHERE c.election_id=? ORDER BY c.race, k.code, g.code, c.name""", (election,)):
            w.writerow(list(r))
            n += 1
    return n
