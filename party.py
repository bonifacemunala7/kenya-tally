"""Tools for a party running a PARALLEL tally: command-centre views, comparison with the official forms,
close-contest stations, scoped logins for party staff, an evidence pack for disputes.

Nothing here invents data. The official figures are whatever you import from the IEBC's published Form 34A
(`manage.py official`), and every view says what it is computed from.
"""
import csv
import io
import json
import os
import re
import secrets
import statistics
import zipfile
from collections import defaultdict

import core
import transmit

_sha, _now = transmit._sha, transmit._now


# --------------------------------------------------------------------------- helpers
def find_region(con, election, ref):
    """A region by numeric id, by code, or by 'level:code' when a code is used at more than one level."""
    ref = str(ref).strip()
    if ":" in ref:
        level, code = ref.split(":", 1)
        rows = con.execute("SELECT * FROM regions WHERE election_id=? AND level=? AND code=?", (election, level, code)).fetchall()
    else:
        rows = con.execute("SELECT * FROM regions WHERE election_id=? AND code=?", (election, ref)).fetchall()
        if not rows and ref.isdigit():                            # codes first (they can be all digits); then the internal id
            rows = con.execute("SELECT * FROM regions WHERE id=? AND election_id=?", (int(ref), election)).fetchall()
    if not rows:
        raise core.DataError(f"no place with code or id '{ref}' in {election}")
    if len(rows) > 1:
        raise core.DataError(f"'{ref}' matches {len(rows)} places ({', '.join(r['level'] for r in rows)}): write it as level:code, e.g. {rows[0]['level']}:{ref}")
    return rows[0]


def _prefix(scope):
    return (scope or "/") + "%"


def _names(con, election):
    return {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM regions WHERE election_id=? AND level!='station'", (election,))}


def _first_national_race(con, election):
    r = con.execute("SELECT code, name FROM races WHERE election_id=? AND level='national' ORDER BY ord LIMIT 1", (election,)).fetchone()
    if not r:
        r = con.execute("SELECT code, name FROM races WHERE election_id=? ORDER BY ord LIMIT 1", (election,)).fetchone()
    return r


# --------------------------------------------------------------------------- close-contest stations
def watch_region(con, election, ref, reason=""):
    """Mark every station under a place as needing a second agent (or a reviewer) before its numbers count."""
    reg = find_region(con, election, ref)
    ts = _now()
    cur = con.execute("INSERT OR IGNORE INTO watch_stations(election_id,station_id,reason,added_at) "
                      "SELECT ?, id, ?, ? FROM regions WHERE election_id=? AND level='station' AND path LIKE ?",
                      (election, reason, ts, election, reg["path"] + "%"))
    con.commit()
    return reg, cur.rowcount


def unwatch_region(con, election, ref):
    reg = find_region(con, election, ref)
    cur = con.execute("DELETE FROM watch_stations WHERE election_id=? AND station_id IN "
                      "(SELECT id FROM regions WHERE election_id=? AND level='station' AND path LIKE ?)",
                      (election, election, reg["path"] + "%"))
    con.commit()
    return reg, cur.rowcount


# --------------------------------------------------------------------------- party staff logins
def issue_viewer(con, election, name, role="viewer", scope_ref=None):
    """A login for party staff. role 'viewer' sees the whole tally; 'coordinator' only the command views inside scope_ref."""
    if role not in ("viewer", "coordinator"):
        raise core.DataError("role must be viewer or coordinator")
    name = (name or "").strip()
    if not name:
        raise core.DataError("give the person's name")
    scope = ""
    if scope_ref:
        scope = find_region(con, election, scope_ref)["path"]
    elif role == "coordinator":
        raise core.DataError("a coordinator needs a place to be responsible for (a county, constituency or ward code)")
    token = secrets.token_urlsafe(12)
    con.execute("INSERT INTO viewers(election_id,token_hash,name,role,scope_path,active,created_at) VALUES(?,?,?,?,?,1,?)",
                (election, _sha(token), name, role, scope, _now()))
    con.commit()
    return token


def viewer_for_token(con, token):
    if not token or len(token) > 100:
        return None
    return con.execute("SELECT id, election_id, name, role, scope_path FROM viewers WHERE token_hash=? AND active=1", (_sha(token),)).fetchone()


# --------------------------------------------------------------------------- per-station numbers for one seat
def _station_stats(con, election, race, party, prefix):
    q = """SELECT x.region_id AS rid, r.path, r.registered AS reg, SUM(x.votes) AS valid, MAX(x.votes) AS top,
                  SUM(CASE WHEN c.party=? THEN x.votes ELSE 0 END) AS mine
           FROM results x JOIN candidates c ON c.id=x.candidate_id JOIN regions r ON r.id=x.region_id
           WHERE c.election_id=? AND c.race=? AND r.level='station' AND r.path LIKE ? GROUP BY x.region_id"""
    rej = {r["region_id"]: r["rejected"] for r in con.execute(
        "SELECT region_id, rejected FROM contest_status WHERE race=? AND region_id IN (SELECT id FROM regions WHERE election_id=? AND level='station' AND path LIKE ?)",
        (race, election, prefix))}
    out = {}
    for r in con.execute(q, (party or "", election, race, prefix)):
        d = dict(r)
        d["rej"] = rej.get(r["rid"]) or 0
        d["cast"] = (d["valid"] or 0) + d["rej"]
        out[r["rid"]] = d
    return out


# --------------------------------------------------------------------------- who has not reported
def silent(con, election, scope="", county=None, limit=200):
    """Stations with no counted result yet, with the agent to chase; plus a count per county."""
    prefix = _prefix(scope)
    names = _names(con, election)
    first = _first_national_race(con, election)                  # pecking order: a station has "reported" once the first seat is counted
    counted = {r["region_id"] for r in con.execute(
        "SELECT c.region_id FROM contest_status c JOIN regions r ON r.id=c.region_id WHERE c.race=? AND r.election_id=? AND r.level='station' AND r.path LIKE ?",
        (first["code"] if first else "", election, prefix))}
    held = {r["station_id"] for r in con.execute(
        "SELECT DISTINCT s.station_id FROM submissions s JOIN regions r ON r.id=s.station_id WHERE s.election_id=? AND s.status='held' AND r.path LIKE ?",
        (election, prefix))}
    agents = {}
    for a in con.execute("SELECT station_id, name, phone FROM agents WHERE election_id=? AND active=1", (election,)):
        if a["station_id"] not in agents or (a["phone"] and not agents[a["station_id"]]["phone"]):   # chase the agent with a phone
            agents[a["station_id"]] = a
    per_county = defaultdict(lambda: [0, 0])
    rows, total_silent = [], 0
    cpath = None
    if county:
        c = find_region(con, election, county)
        cpath = c["path"]
        if scope and not cpath.startswith(scope) and not scope.startswith(cpath):
            raise core.DataError("that county is outside your area")
    for r in con.execute("SELECT id, code, name, path, registered FROM regions WHERE election_id=? AND level='station' AND path LIKE ? ORDER BY path",
                         (election, prefix)):
        ids = r["path"].strip("/").split("/")
        cid = int(ids[1])
        per_county[cid][0] += 1
        if r["id"] in counted:
            per_county[cid][1] += 1
            continue
        total_silent += 1
        if cpath and not r["path"].startswith(cpath):
            continue
        if len(rows) < limit:
            a = agents.get(r["id"])
            rows.append({"station_code": r["code"], "station": r["name"], "registered": r["registered"],
                         "ward": names.get(int(ids[3])), "constituency": names.get(int(ids[2])), "county": names.get(cid),
                         "agent": a["name"] if a else "", "phone": a["phone"] if a else "", "held": r["id"] in held})
    return {"seat": first["name"] if first else None, "silent": total_silent, "stations": sum(v[0] for v in per_county.values()),
            "counties": sorted(({"county": names.get(k), "stations": v[0], "reporting": v[1], "silent": v[0] - v[1]}
                                for k, v in per_county.items()), key=lambda x: -x["silent"]),
            "list": rows, "list_truncated": total_silent > len(rows) and not cpath}


def silent_csv(con, election, scope="", county=None):
    data = silent(con, election, scope, county, limit=10 ** 6)
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["station_code", "station", "ward", "constituency", "county", "agent", "phone", "has_held_entry"])
    for r in data["list"]:
        w.writerow([r["station_code"], r["station"], r["ward"], r["constituency"], r["county"], r["agent"], r["phone"], "yes" if r["held"] else ""])
    return out.getvalue()


# --------------------------------------------------------------------------- odd patterns
OUTLIER_GAP = 0.25            # turnout this far from the ward's middle value
OUTLIER_MIN_STATIONS = 5
HIGH_TURNOUT = 0.90
LANDSLIDE_VALID, LANDSLIDE = 100, 0.95


def alerts(con, election, scope="", party=None, limit=100):
    """Things worth a phone call. These are prompts to look, never conclusions."""
    prefix = _prefix(scope)
    held_by = defaultdict(int)
    for r in con.execute("SELECT s.reasons FROM submissions s JOIN regions r ON r.id=s.station_id WHERE s.election_id=? AND s.status='held' AND r.path LIKE ?",
                         (election, prefix)):
        for x in json.loads(r["reasons"]):
            if x.get("hold"):
                held_by[x["code"]] += 1
    race = _first_national_race(con, election)
    items = []
    names = _names(con, election)
    stats = _station_stats(con, election, race["code"], party, prefix) if race else {}
    sname = {r["id"]: (r["code"], r["name"]) for r in con.execute(
        "SELECT id, code, name FROM regions WHERE election_id=? AND level='station' AND path LIKE ?", (election, prefix))} if stats else {}
    by_ward = defaultdict(list)
    for rid, d in stats.items():
        d["turnout"] = d["cast"] / d["reg"] if d["reg"] else None
        by_ward[int(d["path"].strip("/").split("/")[3])].append(d)

    def add(kind, severity, d, text):
        code, nm = sname.get(d["rid"], ("", ""))
        ids = d["path"].strip("/").split("/")
        items.append({"kind": kind, "severity": severity, "station_code": code, "station": nm, "ward": names.get(int(ids[3])),
                      "county": names.get(int(ids[1])), "text": text})

    for ward, ds in by_ward.items():
        ts = [d["turnout"] for d in ds if d["turnout"] is not None]
        mid = statistics.median(ts) if len(ts) >= OUTLIER_MIN_STATIONS else None
        wvalid = sum(d["valid"] or 0 for d in ds)
        lead = bool(party and wvalid and sum(d["mine"] or 0 for d in ds) / wvalid >= 0.5)
        for d in ds:
            v = d["valid"] or 0
            if v >= LANDSLIDE_VALID and d["top"] >= LANDSLIDE * v:
                add("landslide", 2, d, f"{race['name']}: one candidate has {100 * d['top'] / v:.1f}% of {v:,} valid votes")
            t = d["turnout"]
            if t is None:
                continue
            if t >= HIGH_TURNOUT:
                add("high_turnout", 2, d, f"turnout {100 * t:.0f}% of registered voters")
            elif mid is not None and t <= mid - OUTLIER_GAP:
                add("low_turnout_in_stronghold" if lead else "low_turnout", 1, d,
                    f"turnout {100 * t:.0f}% while the ward's middle station is at {100 * mid:.0f}%" + (" (a ward where your party leads)" if lead else ""))
            elif mid is not None and t >= mid + OUTLIER_GAP:
                add("turnout_above_ward", 1, d, f"turnout {100 * t:.0f}% while the ward's middle station is at {100 * mid:.0f}%")
    cmp_ = compare(con, election, scope, limit=0)
    items.sort(key=lambda i: (-i["severity"], i["kind"], i["station_code"]))
    return {"race": race["name"] if race else None, "held_by_reason": dict(held_by),
            "official_differ": cmp_["differ"], "counts": {k: sum(1 for i in items if i["kind"] == k) for k in sorted({i["kind"] for i in items})},
            "items": items[:limit], "truncated": len(items) > limit}


# --------------------------------------------------------------------------- compare with the official forms
def import_official(con, election, rows, source):
    """rows: dicts station_code, race, candidate (id or name), votes [, party]. A candidate 'REJECTED' gives the rejected
    ballots. All or nothing: any bad row and nothing is stored. Returns the number of station-seat forms stored."""
    if not (source or "").strip():
        raise core.DataError("say where these figures come from (--source), e.g. the IEBC's published Form 34A")
    stations = {r["code"]: r for r in con.execute("SELECT id, code, path FROM regions WHERE election_id=? AND level='station'", (election,))}
    races = {r["code"] for r in con.execute("SELECT code FROM races WHERE election_id=?", (election,))}
    cache, forms, errors = {}, {}, []

    def cands(st, race):
        key = (st["id"], race)
        if key not in cache:
            allr = transmit._station_races(con, {"election_id": election, "spath": st["path"]})
            cache.update({(st["id"], c): cl for c, _, cl in allr})
        return cache[key]

    for n, r in enumerate(rows, 2):
        if len(errors) >= 20:
            break
        where = f"line {r.get('_line', n)}"
        st = stations.get((r.get("station_code") or "").strip())
        race = (r.get("race") or "").strip()
        if not st:
            errors.append(f"{where}: no station with code '{r.get('station_code')}'"); continue
        if race not in races:
            errors.append(f"{where}: unknown seat '{race}'"); continue
        cl = cands(st, race)
        who = (r.get("candidate") or "").strip()
        try:
            votes = transmit._count(r.get("votes"), where)
        except core.DataError as e:
            errors.append(str(e)); continue
        f = forms.setdefault((st["id"], race), {"votes": {}, "rejected": None})
        if who.upper() == "REJECTED":
            f["rejected"] = votes
            continue
        hit = [c for c in cl if str(c["id"]) == who] or [c for c in cl if c["name"].lower() == who.lower()
                                                         and (not r.get("party") or (c["party"] or "").lower() == r["party"].strip().lower())]
        if len(hit) != 1:
            errors.append(f"{where}: {'no candidate' if not hit else 'more than one candidate (add a party column)'} '{who}' for {race} at {st['code']}"); continue
        if str(hit[0]["id"]) in f["votes"]:
            errors.append(f"{where}: {who} appears twice for {race} at {st['code']}"); continue
        f["votes"][str(hit[0]["id"])] = votes
    for (sid, race), f in forms.items():
        st = next(s for s in stations.values() if s["id"] == sid)
        miss = [c["name"] for c in cands(st, race) if str(c["id"]) not in f["votes"]]
        if miss and len(errors) < 20:
            errors.append(f"{st['code']} {race}: no figure for {', '.join(miss[:3])}{'…' if len(miss) > 3 else ''} (a form must list every candidate)")
    if errors:
        raise core.DataError("nothing was stored. " + " | ".join(errors))
    ts = _now()
    for (sid, race), f in forms.items():
        con.execute("INSERT OR REPLACE INTO official_forms(election_id,station_id,race,payload,source,imported_at) VALUES(?,?,?,?,?,?)",
                    (election, sid, race, json.dumps(f, sort_keys=True), source.strip(), ts))
    con.commit()
    return len(forms)


def compare(con, election, scope="", limit=100):
    """Our counted numbers against the official forms, station by station."""
    prefix = _prefix(scope)
    ours = transmit.merged_payloads(con, election, scope or "/")
    off = defaultdict(dict)
    for r in con.execute("SELECT o.station_id, o.race, o.payload FROM official_forms o JOIN regions r ON r.id=o.station_id "
                         "WHERE o.election_id=? AND r.path LIKE ?", (election, prefix)):
        off[r["station_id"]][r["race"]] = json.loads(r["payload"])
    sname = {r["id"]: (r["code"], r["name"]) for r in con.execute(
        "SELECT id, code, name FROM regions WHERE election_id=? AND level='station' AND path LIKE ?", (election, prefix))} if off or ours else {}
    differ, match, items = 0, 0, []
    for sid, forms in off.items():
        mine = ours.get(sid)
        if not mine:
            continue
        diffs, looked = [], 0
        for race, f in forms.items():
            m = mine.get(race)
            if not m:
                continue                                         # that seat has not been sent yet: not a difference
            looked += 1
            for cid, v in f["votes"].items():
                if m["votes"].get(cid) != v:
                    diffs.append((race, cid, m["votes"].get(cid), v))
            if f["rejected"] is not None and m["rejected"] != f["rejected"]:
                diffs.append((race, "rejected", m["rejected"], f["rejected"]))
        if not looked:
            continue
        if diffs:
            differ += 1
            if len(items) < limit:
                code, nm = sname.get(sid, ("", ""))
                items.append({"station_code": code, "station": nm, "diffs": diffs})
        else:
            match += 1
    ids = {int(d[1]) for it in items for d in it["diffs"] if str(d[1]).isdigit()}
    cn = {r["id"]: (r["name"], r["party"]) for r in con.execute("SELECT id, name, party FROM candidates WHERE id IN (%s)" % ",".join("?" * len(ids)), list(ids))} if ids else {}
    for it in items:
        it["diffs"] = [{"race": race, "what": (f"{cn[int(c)][0]} ({cn[int(c)][1]})" if str(c).isdigit() and int(c) in cn else c),
                        "ours": a, "official": b} for race, c, a, b in it["diffs"]]
    return {"official_stations": len(off), "compared": match + differ, "match": match, "differ": differ,
            "official_not_yet_ours": sum(1 for s in off if s not in ours),
            "ours_without_official": sum(1 for s in ours if s not in off), "items": items}


# --------------------------------------------------------------------------- where we stand
MIN_COVERAGE = 0.20


def standing(con, election, party):
    """The party's votes seat by seat from what is counted so far, plus a rough estimate of the final national share
    for the first national seat. The estimate is a guess: stations do not report in a representative order."""
    if not party:
        raise core.DataError("no party set: start the server with KT_PARTY_CODE (the party's abbreviation as it appears on the ballot list)")
    seats = []
    for r in con.execute("SELECT code, name FROM races WHERE election_id=? ORDER BY ord", (election,)).fetchall():
        rows = con.execute("""SELECT c.party AS party, SUM(x.votes) AS v FROM results x JOIN candidates c ON c.id=x.candidate_id
                              WHERE c.election_id=? AND c.race=? AND x.votes IS NOT NULL GROUP BY c.party ORDER BY v DESC""", (election, r["code"])).fetchall()
        valid = sum(x["v"] for x in rows)
        mine = next((x["v"] for x in rows if x["party"] == party), 0)
        seats.append({"race": r["name"], "party_votes": mine, "valid_counted": valid, "share": round(100 * mine / valid, 2) if valid else None,
                      "rank": next((i for i, x in enumerate(rows, 1) if x["party"] == party), None),
                      "top": [{"party": x["party"], "votes": x["v"]} for x in rows[:4]]})
    race = _first_national_race(con, election)
    stats = _station_stats(con, election, race["code"], party, "/%") if race else {}
    cnames = {r["id"]: r for r in con.execute("SELECT id, name, registered FROM regions WHERE election_id=? AND level='county'", (election,))}
    agg = defaultdict(lambda: {"reg": 0, "cast": 0, "valid": 0, "mine": 0, "n": 0})
    for d in stats.values():
        a = agg[int(d["path"].strip("/").split("/")[1])]
        a["reg"] += d["reg"] or 0; a["cast"] += d["cast"]; a["valid"] += d["valid"] or 0; a["mine"] += d["mine"] or 0; a["n"] += 1
    counties, num, den, covered_reg, all_reg = [], 0.0, 0.0, 0, sum((c["registered"] or 0) for c in cnames.values())
    for cid, c in sorted(cnames.items(), key=lambda kv: kv[1]["name"]):
        a = agg.get(cid)
        if not a or not a["valid"]:
            counties.append({"county": c["name"], "stations_counted": a["n"] if a else 0, "coverage": 0, "share": None})
            continue
        cov = a["reg"] / c["registered"] if c["registered"] else 0
        share = a["mine"] / a["valid"]
        counties.append({"county": c["name"], "stations_counted": a["n"], "coverage": round(100 * cov, 1), "share": round(100 * share, 2),
                         "party_votes": a["mine"], "valid": a["valid"]})
        if cov >= MIN_COVERAGE and a["reg"]:
            w = (c["registered"] or 0) * (a["cast"] / a["reg"])
            num += share * w; den += w; covered_reg += c["registered"] or 0
    est = {"share": round(100 * num / den, 2) if den else None,
           "counties_used": sum(1 for c in counties if c["coverage"] >= 100 * MIN_COVERAGE),
           "share_of_voters_covered": round(100 * covered_reg / all_reg, 1) if all_reg else None,
           "note": f"A rough guess, not a result. Only counties with at least {int(100 * MIN_COVERAGE)}% of their registered voters counted are used, "
                   "each weighted by its likely number of voters. Early stations are rarely typical (towns often report before rural areas), "
                   "so treat this as a direction, not a number to announce."}
    return {"party": party, "seats": seats, "race_for_counties": race["name"] if race else None, "counties": counties, "estimate": est}


# --------------------------------------------------------------------------- evidence pack
def _safe(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s))[:60]


def dispute_pack(con, election, ref, out_path, photo_dir):
    """A zip for lawyers and petitions: every submission under a place (all statuses), the audit events, the comparison with the
    official forms, the photos, and a SHA-256 manifest. Includes agent names but not phone numbers."""
    reg = find_region(con, election, ref)
    prefix = reg["path"] + "%"
    files = {}

    def csv_of(header, rows):
        b = io.StringIO()
        w = csv.writer(b, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)
        return b.getvalue().encode("utf-8")

    subs = con.execute("""SELECT s.id, s.received_at, s.status, s.reasons, s.payload_hash, s.photo_sha256, s.photo_path, s.prev_hash, s.hash,
                                 r.code AS scode, r.name AS sname, a.name AS agent
                          FROM submissions s JOIN regions r ON r.id=s.station_id JOIN agents a ON a.id=s.agent_id
                          WHERE s.election_id=? AND r.path LIKE ? ORDER BY s.id""", (election, prefix)).fetchall()
    files["submissions.csv"] = csv_of(
        ["submission_id", "station_code", "station", "agent", "received_at_utc", "status", "reasons", "numbers_sha256", "photo_sha256", "prev_hash", "hash"],
        [[s["id"], s["scode"], s["sname"], s["agent"], s["received_at"], s["status"], "; ".join(x["text"] for x in json.loads(s["reasons"])),
          s["payload_hash"], s["photo_sha256"] or "", s["prev_hash"], s["hash"]] for s in subs])
    cn = {r["id"]: (r["name"], r["party"]) for r in con.execute("SELECT id, name, party FROM candidates WHERE election_id=?", (election,))}
    rows = []
    scodes = {r["id"]: r["code"] for r in con.execute("SELECT id, code FROM regions WHERE election_id=? AND level='station' AND path LIKE ?", (election, prefix))}
    merged = transmit.merged_payloads(con, election, reg["path"])
    for sid in sorted(merged, key=lambda i: scodes.get(i, "")):
        for race, f in merged[sid].items():
            for cid, v in f["votes"].items():
                rows.append([scodes[sid], race, cn.get(int(cid), ("?", ""))[0], cn.get(int(cid), ("", ""))[1], v])
            rows.append([scodes[sid], race, "REJECTED BALLOTS", "", f["rejected"]])
    files["counted_numbers.csv"] = csv_of(["station_code", "seat", "candidate", "party", "votes"], rows)
    files["audit_events.csv"] = csv_of(
        ["time_utc", "submission_id", "station_code", "event", "by", "note"],
        [[e["ts"], e["submission_id"], e["code"], e["event"], e["actor"], e["note"]] for e in con.execute(
            "SELECT e.ts, e.submission_id, r.code, e.event, e.actor, e.note FROM tx_events e JOIN regions r ON r.id=e.station_id "
            "WHERE e.election_id=? AND r.path LIKE ? ORDER BY e.id", (election, prefix))])
    cmp_ = compare(con, election, reg["path"], limit=10 ** 6)
    files["official_comparison.csv"] = csv_of(
        ["station_code", "seat", "candidate_or_item", "our_count", "official_form_count"],
        [[it["station_code"], d["race"], d["what"], d["ours"], d["official"]] for it in cmp_["items"] for d in it["diffs"]])
    nphotos = 0
    for s in subs:
        if s["photo_path"]:
            full = os.path.realpath(os.path.join(photo_dir, s["photo_path"]))
            if full.startswith(os.path.realpath(photo_dir) + os.sep) and os.path.isfile(full):
                with open(full, "rb") as f:
                    files[f"photos/{_safe(s['scode'])}_submission{s['id']}.jpg"] = f.read()
                nphotos += 1
    ok, msg = transmit.verify_submissions(con)
    files["README.txt"] = (
        f"Evidence pack: {reg['name']} ({reg['level']}), election {election}\n"
        f"Generated {_now()} (UTC)\n\n"
        "WHAT THIS IS: the party's own parallel tally for this area. It is NOT an official result.\n"
        f"Submissions: {len(subs)}; photos: {nphotos}.\n"
        f"Integrity check of the whole submission log at generation time: {'PASSED' if ok else 'FAILED'} ({msg}).\n"
        "Each submission's hash covers the previous one, so a later change to any record breaks the chain.\n"
        f"Official forms compared: {cmp_['compared']} stations ({cmp_['differ']} differ). The official figures were typed or imported "
        "by the party from the IEBC's published forms; check them against the originals.\n"
        "Agent phone numbers are not included. manifest.sha256 lists a hash of every other file.\n").encode()
    files["manifest.sha256"] = "".join(f"{_sha(v)}  {k}\n" for k, v in sorted(files.items())).encode()
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in sorted(files.items()):
            z.writestr(k, v)
    return {"region": reg["name"], "submissions": len(subs), "photos": nphotos, "chain_ok": ok}


# --------------------------------------------------------------------------- after the election
def wipe_personal(con, election):
    """Erase agents' names and phone numbers (and the phone numbers in the SMS log). Results, hashes and photos stay."""
    a = con.execute("UPDATE agents SET name='', phone='' WHERE election_id=?", (election,)).rowcount
    s = con.execute("UPDATE sms_log SET phone='(erased)' WHERE election_id=?", (election,)).rowcount
    con.commit()
    return a, s
