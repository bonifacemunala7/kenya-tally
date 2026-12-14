"""Builds a clearly-labelled SIMULATED election covering all six seats, so the frontend and the whole
pipeline can be rehearsed end to end before real data exists.

Nothing here is a forecast: candidate names are placeholders ("Aspirant A"), shares are random, and the
election is stored with kind='simulation' so the UI shows a banner on every page. It reuses the real 2022
geography (47 counties, 290 constituencies, 1,450 wards), so it is also a ready-made template for 2027.
"""
import os
import random

import core

PARTY_COLOURS = ["#e8a800", "#e8590c", "#7048e8", "#2f9e44", "#1c7ed6", "#c2255c"]
LETTERS = "ABCDE"


def build(con, cfg, seed=2027, election_id="sim2027"):
    rng = random.Random(seed)
    meta = {"id": election_id, "name": "2027 rehearsal (SIMULATED DATA)", "year": 2027, "kind": "simulation",
            "status": "rehearsal",
            "note": "Simulated numbers for testing the system end to end. Not results, not a forecast."}
    core.upsert_election(con, meta, cfg["races"])
    root = core.ensure_root(con, election_id)
    for i, col in enumerate(PARTY_COLOURS, 1):
        con.execute("INSERT OR REPLACE INTO parties(election_id,abbr,name,colour) VALUES(?,?,?,?)",
                    (election_id, f"P{i}", f"Party {i}", col))
    core.import_regions(con, election_id, os.path.join(core.HERE, "data", "2022", "regions.csv"))

    def regions(level):
        return con.execute("SELECT id,name,registered FROM regions WHERE election_id=? AND level=? ORDER BY code",
                           (election_id, level)).fetchall()

    def candidate(race, contest_id, name, party, running_mate=""):
        row = con.execute("SELECT id FROM candidates WHERE election_id=? AND race=? AND contest_region_id=? AND name=?",
                          (election_id, race, contest_id, name)).fetchone()
        if row:
            return row["id"]
        return con.execute("INSERT INTO candidates(election_id,race,contest_region_id,name,party,running_mate) "
                           "VALUES(?,?,?,?,?,?)", (election_id, race, contest_id, name, party, running_mate)).lastrowid

    def vote(race, contest_id, report_id, reg, cands):
        total = int(reg * rng.uniform(0.5, 0.8))
        rej = int(total * rng.uniform(0.01, 0.02))
        for cid, v in zip(cands, core.lr_alloc(total - rej, [rng.random() ** 2 + 0.1 for _ in cands])):
            con.execute("INSERT OR REPLACE INTO results(candidate_id,region_id,votes,source_id) VALUES(?,?,?,NULL)",
                        (cid, report_id, v))
        con.execute("INSERT OR REPLACE INTO contest_status(race,region_id,registered,valid,rejected,coverage,source_id) "
                    "VALUES(?,?,?,?,?,'complete',NULL)", (race, report_id, reg, total - rej, rej))

    def local_contest(race, region):
        n = rng.randint(3, 5)
        parties = rng.sample(range(1, len(PARTY_COLOURS) + 1), n)
        cands = [candidate(race, region["id"], f"Aspirant {LETTERS[j]}", f"P{parties[j]}") for j in range(n)]
        vote(race, region["id"], region["id"], region["registered"], cands)

    pres = [candidate("president", root, f"Aspirant {c}", f"P{j + 1}", f"Running mate {c}") for j, c in enumerate("ABCD")]
    for county in regions("county"):
        for race in ("governor", "senator", "woman_rep"):
            local_contest(race, county)
        vote("president", root, county["id"], county["registered"], pres)     # national contest, reported per county
    for const in regions("constituency"):
        local_contest("mp", const)
    for ward in regions("ward"):
        local_contest("mca", ward)
    con.commit()
    return election_id
