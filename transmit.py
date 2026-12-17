"""Result transmission: polling-station agents send their Form 34A numbers, the database updates itself.

How it fits the rest of the system
  * A polling station is a region of level 'station' under its ward, so the tree is
    national > county > constituency > ward > station and every existing view already sums votes upward.
  * An ACCEPTED submission writes ordinary `results` rows at the station, so ward, constituency, county and
    national figures change the moment it is accepted. Nothing else has to be refreshed.
  * Every submission is stored first, in an append-only hash chain (`submissions`), then decided:
      - clean            -> accepted and counted at once
      - anything odd     -> held (stored, NOT counted) until a reviewer approves or rejects it, or until a
                            second agent at the same station sends identical numbers
      - malformed        -> refused with a message the agent can act on, nothing stored
  * The same submission can be sent twice (bad network) without double counting: each carries an `idem` key.

Nothing here talks to the network; server.py exposes it. Standard library only.
"""
import base64
import binascii
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque

import core

IDEM_RE = re.compile(r"^[A-Za-z0-9_\-]{8,64}$")
MAX_PHOTO = 1_500_000            # bytes after decoding
MAX_COUNT = 100_000              # no polling station has more voters than this on one ballot
RATE_MAX, RATE_WINDOW = 40, 3600  # submissions per agent per hour (resubmissions are rare)
TX_SOURCE_KEY = "transmission"

# Rules that put a submission on hold. Tuned to be rare on honest data, so reviewers see few.
HIGH_TURNOUT = 0.97              # of registered voters at the station
MANY_REJECTED = 0.10             # of ballots cast
LANDSLIDE = 0.99                 # one candidate's share of valid votes ...
LANDSLIDE_MIN_VALID = 300        # ... only when at least this many valid votes
SEAT_SPREAD = 0.25               # ballots counted differ by more than this between seats at one station


class AuthError(core.DataError):
    """Missing or wrong token."""


class RateError(core.DataError):
    """Too many submissions from one agent."""


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha(x):
    return hashlib.sha256(x if isinstance(x, bytes) else x.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- stations
def import_stations(con, election, rows):
    """rows: dicts with station_code, station_name, ward_code, registered. All or nothing.
    Returns (stations added/updated, list of wards whose stations' registered voters differ from the ward figure)."""
    if not con.execute("SELECT 1 FROM elections WHERE id=?", (election,)).fetchone():
        raise core.DataError(f"unknown election '{election}'")
    idx = core.Index(con, election)
    seen, parsed = set(), []
    for n, r in enumerate(rows, 2):
        n = r.get("_line", n)
        code = (r.get("station_code") or "").strip()
        name = (r.get("station_name") or "").strip()
        if not code or not name:
            raise core.DataError(f"line {n}: station_code and station_name are both required")
        if code in seen:
            raise core.DataError(f"line {n}: station_code '{code}' appears twice")
        seen.add(code)
        ward = idx.find("ward", (r.get("ward_code") or "").strip(), n)
        parsed.append((code, name, ward, core.to_int(r.get("registered"), "registered", n)))
    try:
        for code, name, ward, reg in parsed:
            core.add_region(con, election, "station", code, name, ward, reg)
        con.commit()
    except Exception:
        con.rollback()
        raise
    diff = con.execute("""SELECT w.name, w.registered AS ward_reg, SUM(s.registered) AS stations_reg
        FROM regions w JOIN regions s ON s.parent_id=w.id AND s.level='station'
        WHERE w.election_id=? AND w.level='ward' GROUP BY w.id
        HAVING w.registered IS NOT NULL AND w.registered != SUM(s.registered)""", (election,)).fetchall()
    return len(parsed), [dict(d) for d in diff]


def check_stations(con, election, rows, big=1500):
    """Look over a station list WITHOUT loading it. Returns {"rows", "errors": [...], "warnings": [...]}; load only when errors is empty.
    errors stop an import; warnings are things worth checking against the source (nothing is guessed or corrected)."""
    errors, warnings = [], []
    if not con.execute("SELECT 1 FROM elections WHERE id=?", (election,)).fetchone():
        return {"rows": 0, "errors": [f"unknown election '{election}'"], "warnings": []}
    idx = core.Index(con, election)
    seen, per_ward = {}, {}
    for n, r in enumerate(rows, 2):
        n = r.get("_line", n)
        code, name = (r.get("station_code") or "").strip(), (r.get("station_name") or "").strip()
        if not code or not name:
            errors.append(f"line {n}: station_code and station_name are both required"); continue
        if code in seen:
            errors.append(f"line {n}: station_code '{code}' also on line {seen[code]}"); continue
        seen[code] = n
        try:
            ward = idx.find("ward", (r.get("ward_code") or "").strip(), n)
            reg = core.to_int(r.get("registered"), "registered", n)
        except core.DataError as e:
            errors.append(str(e)); continue
        if reg == 0:
            warnings.append(f"line {n}: {code} has 0 registered voters")
        elif reg > big:
            warnings.append(f"line {n}: {code} has {reg:,} registered voters, unusually many for one station: check the source")
        per_ward[ward] = per_ward.get(ward, 0) + reg
    for wid, total in per_ward.items():
        w = con.execute("SELECT name, registered FROM regions WHERE id=?", (wid,)).fetchone()
        if w["registered"] is not None and w["registered"] != total:
            warnings.append(f"ward {w['name']}: stations add up to {total:,} but the ward figure is {w['registered']:,}")
    missing = con.execute("""SELECT COUNT(*) n FROM regions w WHERE w.election_id=? AND w.level='ward'
        AND NOT EXISTS (SELECT 1 FROM regions s WHERE s.parent_id=w.id AND s.level='station')""", (election,)).fetchone()["n"]
    have_wards = len(per_ward)
    total_wards = con.execute("SELECT COUNT(*) n FROM regions WHERE election_id=? AND level='ward'", (election,)).fetchone()["n"]
    if total_wards and have_wards < total_wards:
        warnings.append(f"{total_wards - have_wards} of {total_wards} wards have no station in this file")
    return {"rows": len(rows), "errors": errors, "warnings": warnings}


def import_stations_file(con, election, path):
    return import_stations(con, election, core.read_csv(path, ["station_code", "station_name", "ward_code", "registered"]))


def simulate_stations(con, election, per_station=400):
    """Split every ward's registered voters into stations of about `per_station` voters (for rehearsals)."""
    n = 0
    for w in con.execute("SELECT id, code, name, registered FROM regions WHERE election_id=? AND level='ward' ORDER BY code",
                         (election,)).fetchall():
        reg = w["registered"] or per_station
        k = max(1, math.ceil(reg / per_station))
        for i, part in enumerate(core.lr_alloc(reg, [1] * k), 1):
            core.add_region(con, election, "station", f"{w['code']}-{i:03d}", f"{w['name'].title()} station {i}", w["id"], part)
            n += 1
    con.commit()
    return n


# --------------------------------------------------------------------------- agents
def norm_phone(p):
    """Digits only, Kenyan style: 0712 345 678, +254712345678 and 254712345678 all become 254712345678. '' if not a phone."""
    d = "".join(ch for ch in str(p or "") if ch.isdigit())
    if len(d) == 10 and d[0] == "0":
        d = "254" + d[1:]
    elif len(d) == 9 and d[0] in "71":
        d = "254" + d
    return d if 11 <= len(d) <= 15 else ""


def issue_agents(con, election, roster=None):
    """Create agents and return [(station_code, station_name, agent_name, token)]. The token is shown ONCE here
    and only its hash is stored. roster: optional dicts station_code, name, phone; with no roster every station
    that has no active agent gets one."""
    out = []
    if roster:
        by_code = {r["code"]: r for r in con.execute(
            "SELECT id, code, name FROM regions WHERE election_id=? AND level='station'", (election,))}
        todo = []
        for n, r in enumerate(roster, 2):
            st = by_code.get((r.get("station_code") or "").strip())
            if not st:
                raise core.DataError(f"line {r.get('_line', n)}: no station with code '{r.get('station_code')}'")
            raw = (r.get("phone") or "").strip()
            if raw and not norm_phone(raw):
                raise core.DataError(f"line {r.get('_line', n)}: '{raw}' is not a phone number")
            todo.append((st, (r.get("name") or "").strip(), norm_phone(raw)))
    else:
        todo = [(s, "", "") for s in con.execute(
            """SELECT s.id, s.code, s.name FROM regions s WHERE s.election_id=? AND s.level='station'
               AND NOT EXISTS (SELECT 1 FROM agents a WHERE a.station_id=s.id AND a.active=1) ORDER BY s.code""", (election,))]
    ts = _now()
    for st, name, phone in todo:
        token = secrets.token_urlsafe(9)
        con.execute("INSERT INTO agents(election_id,station_id,token_hash,name,phone,active,created_at) VALUES(?,?,?,?,?,1,?)",
                    (election, st["id"], _sha(token), name, phone, ts))
        out.append((st["code"], st["name"], name, token))
    con.commit()
    return out


def agent_for_token(con, token, station_code_ok=False):
    """station_code_ok is for the no-login TEST MODE only: a station's code (e.g. 0001-001) then works in place of the secret code."""
    if not token or len(token) > 100:
        raise AuthError("wrong or missing agent token")
    q = """SELECT a.id, a.election_id, a.station_id, a.name AS agent_name, r.code AS scode, r.name AS sname,
        r.registered AS sreg, r.path AS spath FROM agents a JOIN regions r ON r.id=a.station_id
        WHERE %s AND a.active=1 %s"""
    row = con.execute(q % ("a.token_hash=?", ""), (_sha(token),)).fetchone()
    if not row:
        sess = con.execute("SELECT agent_id FROM agent_sessions WHERE token_hash=? AND expires_at>?", (_sha(token), _now())).fetchone()
        if sess:
            row = con.execute(q % ("a.id=?", ""), (sess["agent_id"],)).fetchone()
    if not row and station_code_ok:
        row = con.execute(q % ("r.code=?", "ORDER BY a.election_id DESC, a.id LIMIT 1"), (token.strip(),)).fetchone()
    if not row:
        raise AuthError("wrong or missing agent token")
    return row


_RATE, _RATE_LOCK = defaultdict(deque), threading.Lock()


def check_rate(agent_id, t=None):
    t = time.time() if t is None else t
    with _RATE_LOCK:
        dq = _RATE[agent_id]
        while dq and dq[0] < t - RATE_WINDOW:
            dq.popleft()
        if len(dq) >= RATE_MAX:
            raise RateError("too many submissions from this agent in the last hour; wait, or call the control room")
        dq.append(t)


def reset_rate():
    with _RATE_LOCK:
        _RATE.clear()


# --------------------------------------------------------------------------- what a station votes on
_CAND_CACHE, _CAND_LOCK = {}, threading.Lock()


def clear_cache():
    with _CAND_LOCK:
        _CAND_CACHE.clear()


def _station_races(con, agent):
    """[(race_code, race_name, [candidate rows])] for the contests this station takes part in, in config order."""
    ids = [int(x) for x in agent["spath"].strip("/").split("/")]
    out = []
    for race in con.execute("SELECT code, name, level FROM races WHERE election_id=? ORDER BY ord", (agent["election_id"],)):
        contest = ids[core.LEVELS.index(race["level"])]
        key = (agent["election_id"], race["code"], contest)
        with _CAND_LOCK:
            hit = _CAND_CACHE.get(key)
        if hit is None or hit[0] < time.time() - 30:
            rows = [dict(r) for r in con.execute(
                "SELECT id, name, party FROM candidates WHERE election_id=? AND race=? AND contest_region_id=? ORDER BY id",
                (agent["election_id"], race["code"], contest))]
            hit = (time.time(), rows)
            with _CAND_LOCK:
                _CAND_CACHE[key] = hit
        out.append((race["code"], race["name"], hit[1]))
    return out


def form(con, agent):
    """Everything the agent's page needs: the station, and the ballot for each seat."""
    anc = {a["level"]: a["name"] for a in core.ancestors_of(con, {"path": agent["spath"]})}
    last = con.execute("SELECT id, status, reasons, received_at, payload FROM submissions WHERE agent_id=? ORDER BY id DESC LIMIT 1",
                       (agent["id"],)).fetchone()
    kind = con.execute("SELECT kind FROM elections WHERE id=?", (agent["election_id"],)).fetchone()
    seats = {}                                                    # latest submission per seat from anyone at this station
    for r in con.execute("SELECT id, status, reasons, received_at, payload FROM submissions WHERE station_id=? ORDER BY id", (agent["station_id"],)):
        for seat, d in json.loads(r["payload"]).items():
            seats[seat] = {"id": r["id"], "status": r["status"], "received_at": r["received_at"], "numbers": d,
                           "reasons": [x["text"] for x in json.loads(r["reasons"])]}
    return {
        "election": agent["election_id"],
        "kind": kind["kind"] if kind else "",
        "station": {"code": agent["scode"], "name": agent["sname"], "registered": agent["sreg"], "ward": anc.get("ward"),
                    "constituency": anc.get("constituency"), "county": anc.get("county")},
        "agent": agent["agent_name"],
        "seats": seats,
        "races": [{"code": c, "name": n, "candidates": cands} for c, n, cands in _station_races(con, agent) if cands],
        "last": ({"id": last["id"], "status": last["status"], "received_at": last["received_at"],
                  "reasons": [r["text"] for r in json.loads(last["reasons"])], "results": json.loads(last["payload"])}
                 if last else None),
    }


# --------------------------------------------------------------------------- validation
def _count(v, what):
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise core.DataError(f"{what}: must be a whole number")
    if isinstance(v, str):
        v = v.strip().replace(",", "")
        if not v.isdigit():
            raise core.DataError(f"{what}: '{v}' is not a whole number")
    v = int(v)
    if not 0 <= v <= MAX_COUNT:
        raise core.DataError(f"{what}: {v} is outside 0 to {MAX_COUNT:,}")
    return v


def _canonical(races, results):
    """Check the shape of what the agent sent and return it in a fixed form, or raise a message they can act on."""
    if not isinstance(results, dict):
        raise core.DataError("results must be an object with one entry per seat")
    active = {c: (n, cands) for c, n, cands in races if cands}
    extra = [c for c in results if c not in active]
    if extra:
        raise core.DataError("not a seat at this station: " + ", ".join(map(str, extra)))
    if not results:
        raise core.DataError("send the numbers for at least one seat (President first)")
    out = {}
    for code, (name, cands) in active.items():          # in ballot order; any subset of seats may be sent, one seat at a time is normal
        if code not in results:
            continue
        r = results[code]
        if not isinstance(r, dict) or not isinstance(r.get("votes"), dict):
            raise core.DataError(f"{name}: send a count for every candidate")
        if {str(k) for k in r["votes"]} != {str(c["id"]) for c in cands}:
            raise core.DataError(f"{name}: send a count (0 if none) for exactly the {len(cands)} candidates on this ballot")
        by_id = {str(k): v for k, v in r["votes"].items()}
        out[code] = {"votes": {str(c["id"]): _count(by_id[str(c["id"])], f"{name}, {c['name']}") for c in cands},
                     "rejected": _count(r.get("rejected", 0), f"{name}, rejected ballots")}
    return out


def _assess(canon, names, registered, others=None):
    """Reasons to hold a submission (and notes that do not hold it). `others`: ballots already counted at this station for seats not in this
    submission, so seats sent one at a time are still compared with each other."""
    reasons, cast = [], {}
    for code, r in canon.items():
        valid = sum(r["votes"].values())
        total = valid + r["rejected"]
        cast[code] = total
        n = names[code]
        if registered:
            if total > registered:
                reasons.append({"code": "over_registered", "hold": True,
                                "text": f"{n}: {total:,} ballots counted but only {registered:,} voters are registered here"})
            elif registered >= 50 and total >= HIGH_TURNOUT * registered:
                reasons.append({"code": "very_high_turnout", "hold": True,
                                "text": f"{n}: turnout {100 * total / registered:.1f}% of registered voters"})
        if total >= 20 and r["rejected"] > MANY_REJECTED * total:
            reasons.append({"code": "many_rejected", "hold": True,
                            "text": f"{n}: {r['rejected']:,} of {total:,} ballots rejected ({100 * r['rejected'] / total:.0f}%)"})
        if valid >= LANDSLIDE_MIN_VALID and max(r["votes"].values()) >= LANDSLIDE * valid:
            reasons.append({"code": "one_candidate_all_votes", "hold": True,
                            "text": f"{n}: one candidate has {100 * max(r['votes'].values()) / valid:.1f}% of {valid:,} valid votes"})
        if total == 0 and registered and registered >= 100:
            reasons.append({"code": "no_votes", "hold": True, "text": f"{n}: no ballots recorded at a station with {registered:,} voters"})
    cast = dict(others or {}, **cast)
    if len(cast) > 1:
        hi, lo = max(cast.values()), min(cast.values())
        if hi >= 20 and hi - lo > SEAT_SPREAD * hi:
            reasons.append({"code": "seats_disagree", "hold": True,
                            "text": f"ballots counted differ a lot between seats ({lo:,} to {hi:,})"})
    return reasons


def _source_id(con, election):
    row = con.execute("SELECT id FROM sources WHERE election_id=? AND key=?", (election, TX_SOURCE_KEY)).fetchone()
    if row:
        return row["id"]
    return con.execute("INSERT INTO sources(election_id,key,label,url,note) VALUES(?,?,?,?,?)",
                       (election, TX_SOURCE_KEY, "Live transmission from polling stations (Form 34A as entered by agents)", "",
                        "Counted when a submission passes automatic checks or a reviewer approves it.")).lastrowid


def _apply(con, election, station_id, registered, canon):
    """Write the station's numbers into `results` / `contest_status` (replacing any earlier numbers)."""
    src = _source_id(con, election)
    for code, r in canon.items():
        con.executemany("INSERT OR REPLACE INTO results(candidate_id,region_id,votes,source_id) VALUES(?,?,?,?)",
                        [(int(cid), station_id, v, src) for cid, v in r["votes"].items()])
        con.execute("INSERT OR REPLACE INTO contest_status(race,region_id,registered,valid,rejected,coverage,source_id) "
                    "VALUES(?,?,?,?,?,'complete',?)", (code, station_id, registered, sum(r["votes"].values()), r["rejected"], src))


def _event(con, election, sub_id, station_id, event, actor="", note=""):
    con.execute("INSERT INTO tx_events(ts,election_id,submission_id,station_id,event,actor,note) VALUES(?,?,?,?,?,?,?)",
                (_now(), election, sub_id, station_id, event, actor, note))


def effective(con, station_id):
    """{seat: {"votes", "rejected", "sub"}}: what is counted now at a station. A seat sent again replaces the earlier numbers for
    that seat only, so the latest accepted submission containing a seat is the one that stands."""
    out = {}
    for r in con.execute("SELECT id, payload FROM submissions WHERE station_id=? AND status='accepted' ORDER BY id", (station_id,)):
        for seat, d in json.loads(r["payload"]).items():
            out[seat] = dict(d, sub=r["id"])
    return out


def merged_payloads(con, election, prefix="/"):
    """station_id -> {seat: {"votes", "rejected"}} for every station under a path prefix (counted numbers only)."""
    out = {}
    for r in con.execute("SELECT s.station_id, s.payload FROM submissions s JOIN regions g ON g.id=s.station_id "
                         "WHERE s.election_id=? AND s.status='accepted' AND g.path LIKE ? ORDER BY s.id", (election, prefix + "%")):
        out.setdefault(r["station_id"], {}).update(json.loads(r["payload"]))
    return out


def _accept(con, election, station_id, registered, sub_id, phash, canon, actor, note=""):
    """Count a submission: write the numbers, and retire an earlier counted submission only when every seat in it is replaced."""
    _apply(con, election, station_id, registered, canon)
    con.execute("UPDATE submissions SET status='accepted' WHERE id=?", (sub_id,))
    for old in con.execute("SELECT id, payload FROM submissions WHERE station_id=? AND status='accepted' AND id!=?",
                           (station_id, sub_id)).fetchall():
        if set(json.loads(old["payload"])) <= set(canon):
            con.execute("UPDATE submissions SET status='superseded' WHERE id=?", (old["id"],))
            _event(con, election, old["id"], station_id, "superseded", actor, f"replaced by submission {sub_id}")
    _event(con, election, sub_id, station_id, "accepted", actor, note)


# --------------------------------------------------------------------------- photos
def save_photo(photo_dir, election, b64):
    """Store a JPEG of the signed form. Content-addressed, so a resend does not use more space. -> (sha256, relpath)"""
    try:
        raw = base64.b64decode(b64.split(",", 1)[-1], validate=True)
    except (binascii.Error, ValueError, AttributeError):
        raise core.DataError("photo: not valid base64")
    if not raw or len(raw) > MAX_PHOTO:
        raise core.DataError(f"photo: must be a JPEG of at most {MAX_PHOTO // 1000} KB")
    if raw[:3] != b"\xff\xd8\xff":
        raise core.DataError("photo: must be a JPEG image")
    sha = _sha(raw)
    rel = os.path.join(election, sha[:2], sha + ".jpg")
    full = os.path.join(photo_dir, rel)
    if not os.path.exists(full):
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp" + secrets.token_hex(4)
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, full)
    return sha, rel


def read_photo(con, photo_dir, sub_id):
    row = con.execute("SELECT photo_path FROM submissions WHERE id=?", (sub_id,)).fetchone()
    if not row or not row["photo_path"]:
        raise core.DataError("no photo for this submission")
    full = os.path.realpath(os.path.join(photo_dir, row["photo_path"]))
    if not full.startswith(os.path.realpath(photo_dir) + os.sep) or not os.path.isfile(full):
        raise core.DataError("photo file is missing")
    with open(full, "rb") as f:
        return f.read()


# --------------------------------------------------------------------------- submit
def _result(con, sub_id, duplicate=False):
    r = con.execute("SELECT id, status, reasons FROM submissions WHERE id=?", (sub_id,)).fetchone()
    return {"ok": True, "id": r["id"], "status": r["status"], "duplicate": duplicate,
            "reasons": [x["text"] for x in json.loads(r["reasons"])]}


def submit(con, agent, body, photo=None):
    """Store and decide one submission. Call with the database write lock held.
    photo: (sha256, relpath) from save_photo, or None."""
    idem = body.get("idem")
    if not isinstance(idem, str) or not IDEM_RE.match(idem):
        raise core.DataError("idem must be 8 to 64 letters, digits, - or _ (make one per submission and resend it unchanged on retry)")
    again = con.execute("SELECT id FROM submissions WHERE agent_id=? AND idem=?", (agent["id"], idem)).fetchone()
    if again:
        return _result(con, again["id"], duplicate=True)
    races = _station_races(con, agent)
    canon = _canonical(races, body.get("results"))
    names = {c: n for c, n, _ in races}
    phash = _sha(json.dumps(canon, sort_keys=True, separators=(",", ":")))
    same = con.execute("SELECT id FROM submissions WHERE agent_id=? AND payload_hash=? AND status IN ('accepted','held') "
                       "ORDER BY id DESC LIMIT 1", (agent["id"], phash)).fetchone()
    if same:                                                     # same numbers re-sent under a new key
        return _result(con, same["id"], duplicate=True)

    election, station, registered = agent["election_id"], agent["station_id"], agent["sreg"]
    others = {r["race"]: r["valid"] + r["rejected"] for r in con.execute(
        "SELECT race, valid, rejected FROM contest_status WHERE region_id=?", (station,)) if r["race"] not in canon}
    reasons = _assess(canon, names, registered, others)
    now = effective(con, station)
    changed = [names[c] for c, r in canon.items() if c in now and (now[c]["votes"] != r["votes"] or now[c]["rejected"] != r["rejected"])]
    if changed:
        reasons.append({"code": "changed_after_accept", "hold": True,
                        "text": "different numbers from the ones already counted for this station: " + ", ".join(changed)})
    sent = set(canon)                                            # pecking order: President, then Governor, Senator, ...
    for r in con.execute("SELECT payload FROM submissions WHERE station_id=? AND status IN ('accepted','held','superseded')", (station,)):
        sent |= set(json.loads(r["payload"]))
    order = [c for c, _n, cl in races if cl]
    skipped = []
    for code in canon:
        before = [names[c] for c in order[:order.index(code)] if c not in sent]
        if before:
            skipped.append(f"{names[code]} before {before[0]}")
    if skipped:
        reasons.append({"code": "out_of_order", "hold": False, "text": "sent out of order: " + "; ".join(skipped)})
    if con.execute("SELECT 1 FROM watch_stations WHERE election_id=? AND station_id=?", (election, station)).fetchone():
        reasons.append({"code": "critical_station", "hold": True,
                        "text": "close-contest station: needs a second agent with the same numbers, or a reviewer"})
    if body.get("via") == "callcentre":
        reasons.append({"code": "callcentre", "hold": False, "text": "entered by call-centre clerk " + str(body.get("clerk", ""))[:60] + " from what the agent read out"})
    if body.get("via") in ("sms", "ussd"):
        reasons.append({"code": body["via"], "hold": False,
                        "text": ("sent by text message" if body["via"] == "sms" else "sent by USSD menu") + " (identified by phone number only)"})
    if photo is None:
        reasons.append({"code": "no_photo", "hold": False, "text": "no photo of the signed form was attached"})

    held_twin = None
    if any(r["hold"] for r in reasons):                          # a second agent sending identical numbers settles it
        held_twin = con.execute("SELECT id FROM submissions WHERE station_id=? AND status='held' AND payload_hash=? "
                                "AND agent_id!=? ORDER BY id LIMIT 1", (station, phash, agent["id"])).fetchone()
        if held_twin:
            reasons.append({"code": "confirmed", "hold": False, "text": "a second agent at this station sent the same numbers"})
    hold = any(r["hold"] for r in reasons) and not held_twin

    ts = _now()
    prev = con.execute("SELECT hash FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
    prev = prev["hash"] if prev else "0" * 64
    h = _sha("|".join([prev, election, str(station), str(agent["id"]), idem, ts, phash, photo[0] if photo else ""]))
    try:
        cur = con.execute(
            "INSERT INTO submissions(election_id,station_id,county_id,agent_id,idem,received_at,payload,payload_hash,photo_sha256,"
            "photo_path,status,reasons,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (election, station, int(agent["spath"].strip("/").split("/")[1]), agent["id"], idem, ts,
             json.dumps(canon, sort_keys=True, separators=(",", ":")), phash, photo[0] if photo else None,
             photo[1] if photo else None, "held" if hold else "accepted", json.dumps(reasons), prev, h))
        sub_id = cur.lastrowid
        _event(con, election, sub_id, station, "received", agent["agent_name"] or str(agent["id"]))
        if hold:
            _event(con, election, sub_id, station, "held", "auto", "; ".join(r["text"] for r in reasons if r["hold"]))
        else:
            _accept(con, election, station, registered, sub_id, phash, canon, "auto",
                    "confirmed by a second agent" if held_twin else "passed automatic checks")
            if held_twin:                                        # the earlier held entry is now confirmed too
                con.execute("UPDATE submissions SET status='accepted' WHERE id=?", (held_twin["id"],))
                _event(con, election, held_twin["id"], station, "accepted", "auto", "confirmed by a second agent")
        con.commit()
    except Exception:
        con.rollback()
        raise
    return _result(con, sub_id)


# --------------------------------------------------------------------------- reviewers
def _cards(con, election, subs, all_reasons=False):
    ids = {int(c) for s in subs for r in json.loads(s["payload"]).values() for c in r["votes"]}
    cands = {r["id"]: r for r in con.execute("SELECT id, name, party FROM candidates WHERE id IN (%s)" % ",".join("?" * len(ids)),
                                             list(ids))} if ids else {}
    names = {r["code"]: r["name"] for r in con.execute("SELECT code, name FROM races WHERE election_id=?", (election,))}
    out = []
    for s in subs:
        payload = json.loads(s["payload"])
        out.append({"id": s["id"], "received_at": s["received_at"], "status": s["status"], "station": s["station"], "station_code": s["scode"],
                    "ward": s["ward"], "registered": s["registered"], "agent": s["agent"], "has_photo": bool(s["photo_path"]),
                    "reasons": [x["text"] for x in json.loads(s["reasons"]) if all_reasons or x["hold"]],
                    "results": [{"race": names.get(code, code), "rejected": r["rejected"],
                                 "candidates": [{"name": cands[int(i)]["name"], "party": cands[int(i)]["party"], "votes": v}
                                                for i, v in r["votes"].items()]} for code, r in payload.items()]})
    return out


_SUBQ = """SELECT s.id, s.received_at, s.status, s.payload, s.reasons, s.photo_path, s.station_id, r.name AS station,
        r.code AS scode, r.registered, a.name AS agent, w.name AS ward FROM submissions s JOIN regions r ON r.id=s.station_id
        JOIN agents a ON a.id=s.agent_id LEFT JOIN regions w ON w.id=r.parent_id WHERE s.election_id=?"""


def held(con, election, limit=100):
    subs = con.execute(_SUBQ + " AND s.status='held' ORDER BY s.id LIMIT ?", (election, limit)).fetchall()
    return _cards(con, election, subs)


def recent(con, election, status=None, find="", limit=30, before=0):
    """Newest first, any status, for the reviewer to look back over what has been sent. status: held|accepted|rejected|superseded|None=all.
    find: part of a station name or code. before: an entry id, to page back from."""
    if status not in (None, "", "held", "accepted", "rejected", "superseded"):
        raise core.DataError("unknown status")
    q, args = _SUBQ, [election]
    if status:
        q += " AND s.status=?"; args.append(status)
    find = (find or "").strip()[:60]
    if find:
        q += " AND (r.name LIKE ? ESCAPE '\\' OR r.code LIKE ? ESCAPE '\\')"
        like = "%" + find.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        args += [like, like]
    if before:
        q += " AND s.id<?"; args.append(int(before))
    limit = max(1, min(int(limit), 100))
    subs = con.execute(q + " ORDER BY s.id DESC LIMIT ?", args + [limit + 1]).fetchall()
    more = len(subs) > limit
    return {"items": _cards(con, election, subs[:limit], all_reasons=True), "more": more}


def review(con, sub_id, decision, actor="reviewer", note="", photo_checked=None):
    """photo_checked: None = not asked (library use); True/False = what the reviewer ticked. Approving an entry that
    has a photo requires True: the reviewer must have looked at the photo and confirmed the numbers match it."""
    if decision not in ("approve", "reject"):
        raise core.DataError("decision must be approve or reject")
    s = con.execute("""SELECT s.id, s.election_id, s.station_id, s.payload, s.payload_hash, s.status, s.photo_path, r.registered
        FROM submissions s JOIN regions r ON r.id=s.station_id WHERE s.id=?""", (sub_id,)).fetchone()
    if not s:
        raise core.DataError("unknown submission")
    if s["status"] != "held":
        raise core.DataError(f"this submission is already {s['status']}")
    if decision == "approve" and s["photo_path"] and photo_checked is False:
        raise core.DataError("look at the photo and tick 'the numbers match the photo' before approving")
    if decision == "approve" and photo_checked:
        note = ("numbers checked against the photo. " + note).strip()
    try:
        if decision == "approve":
            _accept(con, s["election_id"], s["station_id"], s["registered"], s["id"], s["payload_hash"],
                    json.loads(s["payload"]), actor, note or "approved by reviewer")
        else:
            con.execute("UPDATE submissions SET status='rejected' WHERE id=?", (s["id"],))
            _event(con, s["election_id"], s["id"], s["station_id"], "rejected", actor, note)
        con.commit()
    except Exception:
        con.rollback()
        raise
    return {"ok": True, "status": "accepted" if decision == "approve" else "rejected"}


def unaccept(con, sub_id, actor, note):
    """Pull a COUNTED submission back (a reviewer approved or the checks passed something wrong). The entry becomes 'rejected';
    any earlier entry it had replaced is counted again; the station's numbers are rebuilt from what then stands; the reason
    and the person are recorded. Nothing is deleted."""
    note = " ".join((note or "").split())
    if len(note) < 3:
        raise core.DataError("give the reason for pulling this back (it is recorded)")
    s = con.execute("SELECT id, election_id, station_id, status FROM submissions WHERE id=?", (sub_id,)).fetchone()
    if not s:
        raise core.DataError("unknown submission")
    if s["status"] != "accepted":
        raise core.DataError(f"only a counted entry can be pulled back; this one is {s['status']}")
    try:
        con.execute("UPDATE submissions SET status='rejected' WHERE id=?", (sub_id,))
        _event(con, s["election_id"], sub_id, s["station_id"], "unaccepted", actor, note)
        for ev in con.execute("SELECT submission_id FROM tx_events WHERE election_id=? AND station_id=? AND event='superseded' AND note=?",
                              (s["election_id"], s["station_id"], f"replaced by submission {sub_id}")).fetchall():
            con.execute("UPDATE submissions SET status='accepted' WHERE id=? AND status='superseded'", (ev["submission_id"],))
            _event(con, s["election_id"], ev["submission_id"], s["station_id"], "reinstated", actor, f"submission {sub_id} was pulled back")
        _rebuild_station(con, s["election_id"], s["station_id"])
        con.commit()
    except Exception:
        con.rollback()
        raise
    return {"ok": True, "status": "rejected"}


def _rebuild_station(con, election, station_id):
    """Rewrite a station's counted numbers from the submissions that now stand (none: the station has no numbers)."""
    reg = con.execute("SELECT registered FROM regions WHERE id=?", (station_id,)).fetchone()["registered"]
    con.execute("DELETE FROM results WHERE region_id=?", (station_id,))
    con.execute("DELETE FROM contest_status WHERE region_id=?", (station_id,))
    eff = effective(con, station_id)
    if eff:
        _apply(con, election, station_id, reg, {seat: {"votes": d["votes"], "rejected": d["rejected"]} for seat, d in eff.items()})


# --------------------------------------------------------------------------- progress
_TOTALS, _TOTALS_LOCK = {}, threading.Lock()


def _station_totals(con, election):
    with _TOTALS_LOCK:
        hit = _TOTALS.get(election)
    if hit and hit[0] > time.time() - 60:
        return hit[1]
    counties = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM regions WHERE election_id=? AND level='county'", (election,))}
    totals = {i: 0 for i in counties}
    for r in con.execute("SELECT path FROM regions WHERE election_id=? AND level='station'", (election,)):
        cid = int(r["path"].split("/")[2])
        if cid in totals:
            totals[cid] += 1
    val = (counties, totals)
    with _TOTALS_LOCK:
        _TOTALS[election] = (time.time(), val)
    return val


def live(con, election):
    """Cheap progress snapshot for the public page. `version` changes whenever anything changes."""
    counties, totals = _station_totals(con, election)
    version = con.execute("SELECT COALESCE(MAX(id),0) FROM tx_events WHERE election_id=?", (election,)).fetchone()[0]
    reporting = {r["county_id"]: r["n"] for r in con.execute(
        "SELECT county_id, COUNT(DISTINCT station_id) n FROM submissions WHERE election_id=? AND status='accepted' GROUP BY county_id",
        (election,))}
    held_n = con.execute("SELECT COUNT(DISTINCT station_id) FROM submissions WHERE election_id=? AND status='held'", (election,)).fetchone()[0]
    total, got = sum(totals.values()), sum(reporting.values())
    per_seat = {r["race"]: r["n"] for r in con.execute(
        "SELECT c.race, COUNT(*) n FROM contest_status c JOIN regions g ON g.id=c.region_id WHERE g.election_id=? AND g.level='station' GROUP BY c.race",
        (election,))}
    seats = [{"code": r["code"], "name": r["name"], "reporting": per_seat.get(r["code"], 0)}
             for r in con.execute("SELECT code, name FROM races WHERE election_id=? ORDER BY ord", (election,))]
    return {"election": election, "version": version, "stations_total": total, "reporting": got, "held": held_n, "seats": seats,
            "percent": round(100.0 * got / total, 2) if total else None,
            "counties": [{"id": i, "name": counties[i], "total": totals[i], "reporting": reporting.get(i, 0)}
                         for i in sorted(counties, key=lambda k: counties[k])]}


def verify_submissions(con):
    """Recompute the hash chain. Returns (ok, message)."""
    prev, n = "0" * 64, 0
    for r in con.execute("""SELECT s.id, s.election_id, s.station_id, s.agent_id, s.idem, s.received_at, s.payload,
            s.payload_hash, s.photo_sha256, s.prev_hash, s.hash FROM submissions s ORDER BY s.id"""):
        if _sha(r["payload"]) != r["payload_hash"]:
            return False, f"submission {r['id']}: stored numbers do not match their hash"
        want = _sha("|".join([prev, r["election_id"], str(r["station_id"]), str(r["agent_id"]), r["idem"], r["received_at"],
                              r["payload_hash"], r["photo_sha256"] or ""]))
        if r["prev_hash"] != prev or r["hash"] != want:
            return False, f"submission {r['id']}: the chain is broken here"
        prev, n = r["hash"], n + 1
    return True, f"{n} submissions, chain intact"


# --------------------------------------------------------------------------- rehearsal
PARTY_COLOURS = ["#e8a800", "#e8590c", "#7048e8", "#2f9e44", "#1c7ed6", "#c2255c"]


def rehearsal(con, cfg, election="tx2027", from_election="ke2022", per_station=400, seed=2027):
    """A SIMULATED election with real geography, placeholder candidates, simulated stations and one agent per
    station. Use it to test the whole flow; it contains no results."""
    import random
    if not con.execute("SELECT 1 FROM regions WHERE election_id=? AND level='ward'", (from_election,)).fetchone():
        raise core.DataError(f"'{from_election}' has no wards to copy the geography from: run `python manage.py build` first")
    rng = random.Random(seed)
    core.upsert_election(con, {"id": election, "name": "2027 transmission rehearsal (SIMULATED)", "year": 2027, "kind": "simulation",
                               "status": "rehearsal", "note": "Simulated stations and candidates for testing live transmission. Not results."},
                         cfg["races"])
    root = core.ensure_root(con, election)
    for i, col in enumerate(PARTY_COLOURS, 1):
        con.execute("INSERT OR REPLACE INTO parties(election_id,abbr,name,colour) VALUES(?,?,?,?)", (election, f"P{i}", f"Party {i}", col))
    ids = {}
    for r in con.execute("SELECT * FROM regions WHERE election_id=? AND level!='station' ORDER BY length(path), path", (from_election,)):
        ids[r["id"]] = root if r["level"] == "national" else core.add_region(
            con, election, r["level"], r["code"], r["name"], ids[r["parent_id"]], r["registered"])

    def cand(race, contest, name, party, mate=""):
        con.execute("INSERT OR IGNORE INTO candidates(election_id,race,contest_region_id,name,party,running_mate) VALUES(?,?,?,?,?,?)",
                    (election, race, contest, name, party, mate))

    for j, c in enumerate("ABCD", 1):
        cand("president", root, f"Aspirant {c}", f"P{j}", f"Running mate {c}")
    for level, races in (("county", ("governor", "senator", "woman_rep")), ("constituency", ("mp",)), ("ward", ("mca",))):
        for r in con.execute("SELECT id FROM regions WHERE election_id=? AND level=? ORDER BY code", (election, level)).fetchall():
            for race in races:
                n = rng.randint(3, 5)
                for j, p in enumerate(rng.sample(range(1, 7), n)):
                    cand(race, r["id"], f"Aspirant {'ABCDE'[j]}", f"P{p}")
    con.commit()
    stations = simulate_stations(con, election, per_station)
    tokens = issue_agents(con, election)
    return {"election": election, "stations": stations, "agents": len(tokens)}, tokens
