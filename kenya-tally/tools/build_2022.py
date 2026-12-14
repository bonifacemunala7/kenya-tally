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

    def add_winner(race, level, code, name, party_abbr, source, running_mate=""):
        party_abbr = party(party_abbr)
        if party_abbr:
            parties_used.add(party_abbr)
        cand.append([race, code, name, party_abbr, running_mate])
        res.append([race, level, code, name, "", source, ""])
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
        ["transtally_governors", "TransTally: 2022 governor results", "https://transtally.co.ke/elections/2022/governor",
         "Winners and parties only; page says results are provisional."],
    ]
    write("sources.csv", ["key", "label", "url", "note"], src)
    write("review_needed.csv", ["race", "place", "issue", "candidates", "detail"], review)

    meta = {"id": "ke2022", "name": "2022 General Election", "year": 2022, "kind": "official", "status": "archived",
            "note": ("Partly complete. Geography is complete (47 counties, 290 constituencies, 1,450 wards with registered voters, "
                     "IEBC). President: all 47 county results. Governor, Senator, Woman Rep and MP: declared winners only, with no vote "
                     "counts, and a handful of seats held back for review. MCA winners are not loaded. See data/2022/DATA_NOTES.md.")}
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
        f.write(f"| Governor | {len(gov) + 2} of 47 | Winner and party only (votes for Mombasa and Kakamega from the Gazette). 3 counties held back: sources disagree |\n")
        f.write(f"| Senator | {sen_loaded} of 47 | Winner and party only |\n")
        f.write(f"| Woman Rep | {wr_loaded} of 47 | Winner and party only |\n")
        f.write(f"| MP | {mp_loaded} of 290 | Winner and party only |\n")
        f.write("| MCA | 0 of 1,450 | Not loaded: no usable source reached |\n\n")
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
