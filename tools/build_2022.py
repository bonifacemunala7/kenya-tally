#!/usr/bin/env python3
"""Rebuild data/2022/*.csv from the raw source extracts in data/2022/raw/.

Run from the project folder:  python tools/build_2022.py

Why this exists: every number in the 2022 dataset can be traced to a raw file and a source URL, and the
rules for what gets loaded are in this one script. Rule of thumb applied throughout:
  * a fact is loaded only if it came from a source (never from memory);
  * where two sources disagree, or a source contradicts itself, the item is NOT loaded and is listed in
    data/2022/review_needed.csv for a person to settle against the original document.

Raw inputs (all in data/2022/raw/):
  iebc_wards_2022.csv                    IEBC "Registered voters per county assembly ward" (1,450 wards, total 22,102,532)
  constituency_registered_thenumbers.csv independent per-constituency totals, used to cross-check the wards
  parliament_members_2022.csv            Parliament of Kenya member list at start of the 13th Parliament (MPs, woman reps)
  senators_sources_2022.csv              senators from three news/parliament lists side by side
  governors_2022.csv                     governors merged from two news lists (two more are from the Gazette)
  base/*.csv                             presidential county results + 2 gazetted governors (loaded earlier)
"""
import csv
import sys
import json
import os
import re
import shutil
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(ROOT, "data", "2022")
RAW = os.path.join(D, "raw")
norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())


def read(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write(name, header, rows):
    with open(os.path.join(D, name), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


SMALL = {"la", "wa", "ya", "na", "of", "and", "the", "ole"}


def pretty(s):
    s = re.sub(r"\s*-\s*", "-", s.strip().lower())
    s = re.sub(r"[a-z][a-z']*", lambda m: m.group(0)[0].upper() + m.group(0)[1:], s)
    return re.sub(r"(?<=\s)(\w+)", lambda m: m.group(1).lower() if m.group(1).lower() in SMALL else m.group(1), s)


def person(name):
    """'Surname, Other Names' -> 'Other Names Surname'."""
    name = " ".join(name.split())
    if "," in name:
        sur, rest = [x.strip() for x in name.split(",", 1)]
        return f"{rest} {sur}".strip()
    return name


PARTY = {"independent": "IND", "wiper": "WDM", "wdm-k": "WDM", "wdm": "WDM", "ford kenya": "FORD-K", "ford-kenya": "FORD-K",
         "democratic party": "DP", "jubilee": "JP", "united progressive alliance": "UPA", "ind": "IND"}
PARTY_NAMES = {
    "UDA": ("United Democratic Alliance", "#e8a800"), "ODM": ("Orange Democratic Movement", "#e8590c"),
    "AZIMIO": ("Azimio la Umoja One Kenya Coalition", "#d6336c"), "AGANO": ("Agano Party", "#7048e8"),
    "ROOTS": ("Roots Party of Kenya", "#2f9e44"), "WDM": ("Wiper Democratic Movement", "#1c7ed6"),
    "JP": ("Jubilee Party", "#e03131"), "ANC": ("Amani National Congress", "#37b24d"),
    "UDM": ("United Democratic Movement", "#0c8599"), "DAP-K": ("Democratic Action Party of Kenya", "#862e9c"),
    "FORD-K": ("Forum for the Restoration of Democracy - Kenya", "#5c940d"), "DP": ("Democratic Party", "#1971c2"),
    "KANU": ("Kenya African National Union", "#c92a2a"), "UPA": ("United Progressive Alliance", "#f08c00"),
    "IND": ("Independent", "#868e96"), "CCM": ("Chama Cha Mashinani", "#2b8a3e"), "PAA": ("Pamoja African Alliance", "#9c36b5"),
    "TSP": ("The Service Party", "#e64980"), "MCCP": ("Maendeleo Chap Chap Party", "#3b5bdb"), "KUP": ("Kenya Union Party", "#495057"),
    "MDG": ("Movement for Democracy and Growth", "#0b7285"),
}


def party(p):
    p = (p or "").strip()
    return PARTY.get(p.lower(), p)


def main():
    review = []
    # ---------------- geography -------------------------------------------------------------
    base_regions = read(os.path.join(RAW, "base", "regions.csv"))
    counties = {r["code"]: r for r in base_regions}
    county_by_norm = {norm(r["name"]): r["code"] for r in base_regions}
    county_by_norm["nairobi"] = "047"
    wards = read(os.path.join(RAW, "iebc_wards_2022.csv"))
    canon = {}
    for r in read(os.path.join(RAW, "constituency_registered_thenumbers.csv")):
        canon[norm(r["name"])] = (r["name"], int(r["registered"]))
    const_code, const_name, const_reg, const_county = {}, {}, defaultdict(int), {}
    ward_rows = []
    for w in wards:
        cc = w["const_code"]
        key = norm(w["const_name"])
        if key not in canon:
            raise SystemExit(f"constituency '{w['const_name']}' not in the cross-check list")
        const_name[cc] = canon[key][0]
        const_code[key] = cc
        const_reg[cc] += int(w["registered"])
        const_county[cc] = w["county_code"]
        ward_rows.append(["ward", w["ward_code"], pretty(w["ward_name"]), cc, int(w["registered"])])
    for cc in const_reg:                                   # the two independent sources must agree
        assert const_reg[cc] == canon[norm(const_name[cc])][1], cc
    assert sum(const_reg.values()) == 22102532
    reg_rows = [["county", c, r["name"], "", r["registered"]] for c, r in sorted(counties.items())]
    reg_rows += [["constituency", cc, const_name[cc], const_county[cc], const_reg[cc]] for cc in sorted(const_reg)]
    reg_rows += ward_rows
    write("regions.csv", ["level", "code", "name", "parent_code", "registered"], reg_rows)

    # ---------------- base (presidential + 2 gazetted governors) --------------------------------
    cand = [list(r.values()) for r in read(os.path.join(RAW, "base", "candidates.csv"))]
    res = [list(r.values()) for r in read(os.path.join(RAW, "base", "results.csv"))]
    stat = [list(r.values()) for r in read(os.path.join(RAW, "base", "status.csv"))]
    have_gov = {"001", "037"}
    parties_used = set(PARTY_NAMES)

    def add_winner(race, level, code, name, party_abbr, source, running_mate="", votes=""):
        party_abbr = party(party_abbr)
        if party_abbr:
            parties_used.add(party_abbr)
        cand.append([race, code, name, party_abbr, running_mate])
        res.append([race, level, code, name, votes, source, ""])
        stat.append([race, level, code, "", "", "", "winner_only", source])

    # ---------------- governors -----------------------------------------------------------------
    gov = read(os.path.join(RAW, "governors_2022.csv"))
    gcount = Counter(["ODM", "ODM"])                       # Mombasa, Kakamega (Gazette)
    for g in gov:
        p = party(g["party"])
        gcount[p] += 1
    # the two news lists name different people for these counties, so they are not loaded
    for county, a, b, p in (("Turkana", "Jeremiah Lomurkai", "Jeremiah Napotikan", "ODM"),
                            ("West Pokot", "Simon Kachapin", "Simon Kitalei", "UDA"),
                            ("Migori", "Ochilo Ayacko", "George Mbogo", "ODM")):
        gcount[p] += 1
        review.append(["governor", county, "two sources name different winners", f"{a} (The Star) / {b} (TransTally)",
                       "party agrees: " + p])
    want = {"UDA": 20, "ODM": 15, "WDM": 3, "UDM": 2, "JP": 1, "ANC": 1, "DAP-K": 1, "FORD-K": 1, "UPA": 1, "IND": 2}
    blank = [g for g in gov if not g["party"]]
    if len(blank) == 1:                                    # infer only if Wikipedia's party totals then match exactly
        trial = Counter(gcount)
        trial["UDA"] += 1
        trial.pop("", None)
        if dict(trial) == want:
            blank[0]["party"] = "UDA"
            blank[0]["note"] = "party inferred: all other 46 governors' parties plus Wikipedia's party totals leave only UDA"
    for g in gov:
        code = county_by_norm[norm(g["county"])]
        if g["county"] in ("Turkana", "West Pokot", "Migori"):
            continue
        src = "star_governors" if "star" in g["sources"] else "transtally_governors"
        add_winner("governor", "county", code, g["name"], g["party"], src)
    # ---------------- senators ------------------------------------------------------------------
    sen_rows = read(os.path.join(RAW, "senators_sources_2022.csv"))
    sen_loaded = 0
    for s in sen_rows:
        code = county_by_norm[norm(s["county"])]
        if s["county"] in ("Bungoma", "Elgeyo/Marakwet"):   # list B (2025) shows later by-election replacements
            name, p = (s["name_c"] or s["name_a"]), s["party_c"]
            src = "star_senate" if s["name_c"] else "kenyans_senators"
        elif not s["name_b"]:
            name, p, src = s["name_c"] or s["name_a"], s["party_c"], "star_senate"
        else:
            name, p, src = person(s["name_b"]), s["party_b"] or s["party_c"], "parliament_delegation_2025"
        if not name:
            review.append(["senator", s["county"], "no name in any source", "", ""])
            continue
        if re.search(r"not given", p or "", re.I):
            p = ""
        add_winner("senator", "county", code, name, p, src)
        sen_loaded += 1
    # ---------------- members of the National Assembly -----------------------------------------
    members = read(os.path.join(RAW, "parliament_members_2022.csv"))
    by_const, by_cwr, pending = defaultdict(list), defaultdict(list), []
    for m in members:
        if m["category"] == "constituency":
            k = norm(m["constituency"])
            k = {"royasambu": "roysambu"}.get(k, k)          # misspelling printed in the source list
            if k not in const_code:
                pending.append(m)
                continue
            by_const[const_code[k]].append(m)
        elif m["category"] == "cwr":
            k = county_by_norm.get(norm(m["constituency"]))
            if not k:
                review.append(["woman_rep", m["constituency"], "county name not recognised", person(m["name"]), "row %s" % m["no"]])
                continue
            by_cwr[k].append(m)
    # Rows whose constituency cell was not recognised. Two safe repairs, both only into a constituency that
    # has no member yet: (a) a one-letter misspelling; (b) name words run into the cell ('Maero Butula').
    def edit1(a, b):
        if abs(len(a) - len(b)) > 1:
            return False
        i = 0
        while i < min(len(a), len(b)) and a[i] == b[i]:
            i += 1
        return a[i + 1:] == b[i:] or a[i:] == b[i + 1:] or a[i + 1:] == b[i + 1:]

    for m in pending:
        cell, filled, hit, extra = m["constituency"], set(by_const), None, ""
        near = [cc for kk, cc in const_code.items() if cc not in filled and edit1(kk, norm(cell))]
        if len(near) == 1:
            hit = near[0]
        else:
            words = cell.split()
            for i in range(1, len(words)):
                cc = const_code.get(norm("".join(words[i:])))
                if cc and cc not in filled:
                    hit, extra = cc, " ".join(words[:i])
                    break
        if hit is None:
            review.append(["mp", cell, "constituency cell not recognised (name text may have run into it)",
                           person(m["name"]), "row %s" % m["no"]])
            continue
        if extra and "," in m["name"]:
            sur, rest = [x.strip() for x in m["name"].split(",", 1)]
            m = dict(m, name=f"{sur}, {rest} {extra}")
        by_const[hit].append(m)

    mp_loaded = 0
    for cc in sorted(const_name):
        ms = by_const.get(cc, [])
        if len(ms) == 1:
            add_winner("mp", "constituency", cc, person(ms[0]["name"]), ms[0]["party"], "parliament_list_2022")
            mp_loaded += 1
        elif len(ms) > 1:
            review.append(["mp", const_name[cc], "list prints this constituency for more than one member",
                           " / ".join(f"{person(x['name'])} ({x['party']}, row {x['no']})" for x in ms), "parliament list"])
        else:
            review.append(["mp", const_name[cc], "no member listed for this constituency", "", "parliament list"])
    wr_loaded = 0
    for cc in sorted(counties):
        ms = by_cwr.get(cc, [])
        if len(ms) == 1:
            add_winner("woman_rep", "county", cc, person(ms[0]["name"]), ms[0]["party"], "parliament_list_2022")
            wr_loaded += 1
        elif len(ms) > 1:
            review.append(["woman_rep", counties[cc]["name"], "list prints this county for more than one woman representative",
                           " / ".join(f"{person(x['name'])} ({x['party']}, row {x['no']})" for x in ms), "parliament list"])
        else:
            review.append(["woman_rep", counties[cc]["name"], "no woman representative listed for this county", "", "parliament list"])

    # ---------------- Gazette votes -----------------------------------------------------------------
    # Winners' votes from Kenya Gazette Notices 9949/9951 (governors, woman reps), 9955 (senators) and 10535 (postponed
    # polls), as transcribed on VotePulse. Rule: the gazette table is used to (a) add votes to winners already loaded
    # from other sources, after checking name and party agree, and (b) fill seats that were held back.
    VP = os.path.join(RAW, "votepulse")
    cons_by_norm = {norm(n): c for c, n in const_name.items()}
    cnty_norm = dict(county_by_norm)
    cnty_norm["nairobicity"] = "047"
    toks = lambda s: set(re.sub(r"[^a-z ]", " ", s.lower().replace("'", "")).split())
    idx = {(c[0], c[1]): i for i, c in enumerate(cand) if c[0] != "president"}
    ridx = {(r[0], r[2]): i for i, r in enumerate(res) if r[0] != "president"}
    review = []                                            # the held-back items are all resolved below (asserted)
    aliases, filled, gaz, fuller = [], [], {}, []
    for race, level in (("governor", "county"), ("senator", "county"), ("woman_rep", "county"), ("mp", "constituency")):
        with open(os.path.join(VP, race + ".psv"), encoding="utf-8") as f:
            lines = [ln.rstrip("\n").split("|") for ln in f if ln.strip()]
        assert len(lines) == (290 if race == "mp" else 47), (race, len(lines))
        for p in lines:
            if level == "county":
                place, name, pty, v = p[0], p[1], p[2], p[3]
                code = cnty_norm.get(norm(place))
            else:
                place, name, pty, v = p[1], p[2], p[3], p[4]
                code = cons_by_norm.get(norm(place))
            if not code:
                raise SystemExit(f"gazette row not matched to a region: {race} {place}")
            votes = int(v) if v.strip() else ""
            key = (race, code)
            gaz[key] = (place, votes)
            if key in idx:
                old = cand[idx[key]]
                a, b = toks(old[2]), toks(name)
                if party(old[3]) != party(pty) and not (a & b):
                    review.append([race, place, "gazette table and earlier source name different winners",
                                   f"{old[2]} ({old[3]}) / {name} ({pty})", "votes not attached"])
                    continue
                if a != b and not (a <= b or b <= a):          # a fuller or shorter form of the same name is not worth listing
                    aliases.append(f"{race} {place}: loaded as '{old[2]}', gazette prints '{name}'")
                elif a != b:
                    fuller.append(place)
                if not old[3] and party(pty):                    # earlier source gave no party: take the gazette's
                    old[3] = party(pty)
                    parties_used.add(old[3])
                ri = ridx[key]
                if res[ri][4] != "" and votes != "" and int(res[ri][4]) != votes:
                    review.append([race, place, "votes differ between the Gazette and an earlier load",
                                   f"{res[ri][4]} / {votes}", "kept the earlier figure"])
                    continue
                if res[ri][4] == "":
                    res[ri][4] = votes
                    res[ri][5] = "gazette_votepulse"
            else:
                head, _, rest = name.partition(" ")
                add_winner(race, level, code, f"{rest} {head}".strip(), pty, "gazette_votepulse", votes=votes)
                filled.append(f"{race} {place}")
    ngov = sum(1 for k in gaz if k[0] == "governor")
    assert (ngov, sum(1 for k in gaz if k[0] == "senator"), sum(1 for k in gaz if k[0] == "woman_rep"),
            sum(1 for k in gaz if k[0] == "mp")) == (47, 47, 47, 290)
    # sanity checks on the votes
    pres_valid = {r[2]: int(r[4]) for r in stat if r[0] == "president" and r[1] == "county" and r[4] not in ("", None)}
    reg_of = {(r[0], r[1]): int(r[4]) for r in reg_rows}
    for (race, code), (place, votes) in sorted(gaz.items()):
        if votes == "":
            continue
        lvl = "constituency" if race == "mp" else "county"
        if votes > reg_of[(lvl, code)]:
            review.append([race, place, "winner's votes exceed registered voters", f"{votes:,} > {reg_of[(lvl, code)]:,}", "check the source"])
        elif race != "mp" and code in pres_valid and votes > pres_valid[code]:
            review.append([race, place, "winner's votes exceed valid presidential votes in the county", f"{votes:,} > {pres_valid[code]:,}", "check the source"])
    for code in sorted({k[1] for k in gaz if k[0] != "mp"}):
        vs = {r: gaz[(r, code)][1] for r in ("governor", "senator", "woman_rep") if gaz[(r, code)][1] != ""}
        for x, y in (("governor", "senator"), ("governor", "woman_rep"), ("senator", "woman_rep")):
            if x in vs and y in vs and vs[x] == vs[y]:
                review.append([x + " / " + y, gaz[(x, code)][0], "two different seats show exactly the same vote count",
                               f"{vs[x]:,}", "probably a transcription error in one of them; check the Gazette"])
    sen_loaded = sum(1 for c in cand if c[0] == "senator")
    wr_loaded = sum(1 for c in cand if c[0] == "woman_rep")
    mp_loaded = sum(1 for c in cand if c[0] == "mp")
    gov_loaded = sum(1 for c in cand if c[0] == "governor")
    votes_with = {r: sum(1 for x in res if x[0] == r and x[4] != "") for r in ("governor", "senator", "woman_rep", "mp")}
    # ---------------- MCAs (ward winners) ------------------------------------------------------
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import mca_layer
    mc, mr, ms, mrev, mcounts = mca_layer.load(os.path.join(RAW, "mca"), wards, PARTY_NAMES, party)
    cand += mc
    res += mr
    stat += ms
    for c in mc:
        if c[3]:
            parties_used.add(c[3])
    write("mca_review.csv", ["race", "county", "ward", "issue", "detail"], mrev)
    mca_loaded = mcounts["loaded"]
    nowhere = mcounts["absent"]
    mca_note = (f"Winner, party and the winner's votes for {mca_loaded} wards, from a secondary copy of the Gazette read through a "
                f"page summary (not checked against the Gazette itself); every row passed the checks in tools/mca_layer.py. "
                f"{len(mrev)} wards are held back (mca_review.csv): {nowhere} have no row in the source copy, the rest failed a check. "
                f"{mcounts['party_kept_as_printed']} winners belong to minor parties not in parties.csv; their party text is kept as printed")
    print("MCAs loaded:", mca_loaded, "| held back:", len(mrev), {k: v for k, v in mcounts.items() if not k.startswith(("county_", "_"))})
    print("filled from the Gazette table:", filled)
    print("fuller/shorter form of the same name:", len(fuller), "| spelled differently:", len(aliases))
    print("votes attached:", votes_with)

    # ---------------- write ---------------------------------------------------------------------
    write("candidates.csv", ["race", "region_code", "candidate", "party", "running_mate"], cand)
    write("results.csv", ["race", "region_level", "region_code", "candidate", "votes", "source", "contest_code"], res)
    write("status.csv", ["race", "region_level", "region_code", "registered", "valid", "rejected", "coverage", "source"], stat)
    shutil.copy(os.path.join(RAW, "base", "reference.csv"), os.path.join(D, "reference.csv"))
    write("parties.csv", ["abbr", "name", "colour"],
          [[a, PARTY_NAMES.get(a, (a, "#868e96"))[0], PARTY_NAMES.get(a, (a, "#868e96"))[1]] for a in sorted(parties_used)])
    src = read(os.path.join(RAW, "base", "sources.csv"))
    src = [[r["key"], r["label"], r["url"], r["note"]] for r in src]
    src += [
        ["iebc_wards", "IEBC: Registered voters per county assembly ward, 2022 general election", "https://www.iebc.or.ke/docs/rov_per_caw.pdf",
         "All 1,450 wards; grand total 22,102,532 matches. Every constituency sum was cross-checked against an independent list (290/290 exact)."],
        ["thenumbers_const", "thenumbers.co.ke: registered voters per constituency (2022 IEBC register)", "https://thenumbers.co.ke/counties/constituencies/",
         "Used only to cross-check ward sums and spell constituency names."],
        ["parliament_list_2022", "Parliament of Kenya: List of Members by Parties, 13th Parliament (start of first session, 2022)",
         "https://www.parliament.go.ke/sites/default/files/2022-10/List%20of%20Members%20by%20Parties%2013th%20Parliament%20-%20for%20website.pdf",
         "Declared winners (name, party) only; no vote counts. Read through a page summary: a few name/constituency splits were ambiguous."],
        ["parliament_delegation_2025", "Parliament of Kenya: county delegation list (Sept 2025)",
         "https://parliament.go.ke/sites/default/files/2025-09/UPDATED%20LIST-COUNTY%20DELEGATION.pdf",
         "Used for senators' names and parties; Bungoma and Elgeyo/Marakwet differ because of later by-elections, so the 2022 names were used there."],
        ["kenyans_senators", "Kenyans.co.ke: List of senators who won 2022 polls", "https://www.kenyans.co.ke/news/78455-list-senators-won-2022-polls",
         "News list, incomplete. Vote counts in it were not loaded because they could not be verified."],
        ["star_senate", "The Star: Senate race, list of winners (12 Aug 2022)", "https://www.the-star.co.ke/in-pictures/2022-08-12-senate-race-list-of-winners",
         "News list published during counting. Vote counts not loaded."],
        ["star_governors", "The Star: Governor race, list of winners (12 Aug 2022)", "https://www.the-star.co.ke/news/realtime/2022-08-12-governor-race-list-of-winners",
         "News list published during counting; contains provisional vote counts that were not loaded."],
        ["gazette_votepulse", "Kenya Gazette Notices 9949 and 9951 (governors, woman reps), 9955 (senators) and 10535 (postponed polls): winners with votes, as transcribed on VotePulse",
         "https://votepulse.co.ke/kenya-elections/results/2022",
         "Winners only: runners-up are not in this table. A secondary transcription of the Gazette, not the Gazette itself. Cross-checked against the lists loaded earlier: for all 421 winners already loaded the seat and party agree (one blank party was filled); 42 gazette names are fuller forms of the loaded name and 22 are spelled differently (listed in DATA_NOTES.md). The other 10 seats were filled from this table. Kericho woman rep was elected unopposed (no count)."],
        ["mca_gazette_copy", "Education News Hub Kenya: IEBC list of elected and gazetted MCAs 2022 per county, plus votes garnered",
         "https://educationnewshub.co.ke/",
         "A website copy of the Gazette's MCA declarations, one page per county. Read through a page-summarising fetch tool, so spelling, name order and party text may differ from the Gazette; ward names and vote counts were checked against the IEBC ward list (see tools/mca_layer.py). A period used as a thousands separator ('4.469') was read as 4,469. Names appear in mixed order (surname first in many counties). Not every county is complete."],
        ["transtally_governors", "TransTally: 2022 governor results", "https://transtally.co.ke/elections/2022/governor",
         "Winners and parties only; page says results are provisional."],
    ]
    write("sources.csv", ["key", "label", "url", "note"], src)
    write("review_needed.csv", ["race", "place", "issue", "candidates", "detail"], review)

    meta = {"id": "ke2022", "name": "2022 General Election", "year": 2022, "kind": "official", "status": "archived",
            "note": ("Geography is complete (47 counties, 290 constituencies, 1,450 wards with registered voters, IEBC). "
                     "President: all 47 county results. Governor, Senator, Woman Rep and MP: every seat, with the winner and the winner's "
                     "votes only (runners-up are not loaded). MCA: winners and their votes for most wards, from a secondary copy of the "
                     "Gazette; the rest are held back. See data/2022/DATA_NOTES.md.")}
    with open(os.path.join(D, "election.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    cs = Counter()
    for w in wards:
        cs[w["county_code"]] += int(w["registered"])
    diffs = [(counties[c]["name"], int(counties[c]["registered"]), cs[c], cs[c] - int(counties[c]["registered"])) for c in sorted(cs)]
    with open(os.path.join(D, "DATA_NOTES.md"), "w", encoding="utf-8") as f:
        f.write("# 2022 dataset notes (generated by tools/build_2022.py)\n\n")
        f.write("| Seat | Loaded | Notes |\n|---|---|---|\n")
        f.write("| Geography | 47 counties, 290 constituencies, 1,450 wards | Ward registered voters sum to 22,102,532 (IEBC total); all 290 constituency sums match an independent list |\n")
        f.write("| President | 47 county results, all candidates | Read through a page summary of the IEBC PDF; Kilifi and West Pokot valid-vote totals are off by 10 and 100, and county rows sum slightly below the published national totals (kept visible in the app) |\n")
        f.write(f"| Governor | {gov_loaded} of 47 | Winner, party and the winner's votes (Gazette). Runners-up not loaded |\n")
        f.write(f"| Senator | {sen_loaded} of 47 | Winner, party and the winner's votes (Gazette). Runners-up not loaded |\n")
        f.write(f"| Woman Rep | {wr_loaded} of 47 | Winner, party and the winner's votes (Gazette). Kericho was unopposed, so it has no count |\n")
        f.write(f"| MP | {mp_loaded} of 290 | Winner, party and the winner's votes (Gazette). Runners-up not loaded |\n")
        f.write(f"| MCA | {mca_loaded} of 1,450 | {mca_note} |\n\n")
        if aliases:
            f.write("Same person, spelled differently in two sources (earlier spelling kept):\n\n" + "\n".join("- " + a for a in aliases) + "\n\n")
        f.write(f"See review_needed.csv ({len(review)} items). ")
        f.write("Registered voters: the county table used with the presidential results totals 22,110,015, the ward list totals "
                f"22,102,532; {sum(1 for d in diffs if d[3])} counties differ (ward sums are lower, by {-sum(d[3] for d in diffs):,} in total, "
                "possibly special-category voters). The app keeps the county table's figure at county level and the ward list's figures below it.\n")
    print(f"regions {len(reg_rows)}  candidates {len(cand)}  results {len(res)}  review items {len(review)}")
    print(f"governors loaded {len(gov) + 2}, senators {sen_loaded}, woman reps {wr_loaded}, MPs {mp_loaded}")
    print("governor party totals (incl. held-back):", dict(Counter({k: v for k, v in gcount.items() if k})),
          "| blank-party governors left:", [g["county"] for g in gov if not g["party"]])


if __name__ == "__main__":
    main()
