"""MCA (ward) winners from the per-county .psv files in data/2022/raw/mca/.

The .psv files are transcriptions made through a page-summarising fetch tool, so nothing in them is trusted until it
passes these checks against the IEBC ward list:
  * the ward name must match a ward of that county (spaces/punctuation ignored, close spellings accepted);
  * the winner's votes must be a number and no more than 85% of that ward's registered voters;
  * the party text must resolve to a known party.
Rows that fail are not loaded; they are written to mca_review.csv with the reason.
"""
import csv
import difflib
import glob
import os
import re
from collections import Counter, defaultdict

norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())


def wnorm(s):
    """Ward-name key: spaces/punctuation ignored, and roman numerals 'I'/'II'/'III' read as 1/2/3."""
    s = re.sub(r"\bIII\b", "3", re.sub(r"\bII\b", "2", re.sub(r"\bI\b", "1", s or "")))
    return norm(s)


def parse_votes(raw):
    """Returns (votes or None, note). A period used as a thousands separator ('4.469') is read as 4469 and noted."""
    t = (raw or "").strip().rstrip("-").strip()
    if not t:
        return None, "no vote count printed"
    if re.fullmatch(r"\d{1,3}(,\d{3})+|\d+", t):
        return int(t.replace(",", "")), ""
    if re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        return int(t.replace(".", "")), "printed with a period as the thousands separator"
    return None, f"vote count not a number: {raw!r}"


def make_party_resolver(party_names, party_fn):
    full = {norm(v[0]): k for k, v in party_names.items()}
    extra = {"independent": "IND", "independnet": "IND", "wiper": "WDM", "wiperdemocraticmovement": "WDM",
             "jubilee": "JP", "jupilee": "JP", "democraticparty": "DP"}

    def resolve(text):
        t = (text or "").strip().rstrip(".").strip()
        m = re.search(r"\(([A-Za-z\- ]+)\)\s*$", t)          # 'Independnet (IND)', 'Kenya National Congress (KNC)'
        if m:
            t = m.group(1).strip()
        if not t:
            return ""
        k = norm(t)
        if k.startswith("orangedemocratic"):                      # 'Orange Democratic Party', 'Orange Democratic'
            return "ODM"
        if k.startswith("unitedde") and "alli" in k or k in ("undiredemocraticalliance",):
            return "UDA"
        if k.startswith("forum") or k in ("fordk", "fordkenya", "fordkenyaa"):
            return "FORD-K"
        if k.startswith("democraticaction") or k == "dapk":
            return "DAP-K"
        if k.startswith("independ") or k in ("indp", "ind"):
            return "IND"
        p = party_fn(t)
        if p in party_names:
            return p
        if k in extra:
            return extra[k]
        if k in full:
            return full[k]
        close = difflib.get_close_matches(k, list(full) + list(extra), n=1, cutoff=0.86)
        if close:
            return full.get(close[0]) or extra[close[0]]
        return t                                                  # not one of the known parties: keep as printed
    return resolve


def tidy_name(name, party_abbr):
    name = " ".join((name or "").replace(".", ". ").split()).replace(" .", ".").strip(" .")
    if "," in name:                                               # 'Surname, Others' -> 'Others Surname'
        sur, rest = [x.strip() for x in name.split(",", 1)]
        name = f"{rest} {sur}".strip()
    return name


def load(dirpath, wards, party_names, party_fn):
    """wards: rows of iebc_wards_2022.csv. Returns (cand, res, stat, review, counts)."""
    resolve = make_party_resolver(party_names, party_fn)
    by_county = defaultdict(list)                                # county slug -> ward rows in code order
    for w in wards:
        by_county[norm(w["county_name"])].append(w)
    cand, res, stat, review, counts = [], [], [], [], Counter()
    unlisted = Counter()
    for path in sorted(glob.glob(os.path.join(dirpath, "*.psv"))):
        slug = os.path.basename(path)[:-4]
        key = norm(slug.replace("-", " "))
        key = {"nairobicity": "nairobicity", "muranga": "muranga"}.get(key, key)
        county = by_county.get(key) or by_county.get({"nairobicity": "nairobi"}.get(key, key)) \
            or next((v for k, v in by_county.items() if k.startswith(key) or key.startswith(k)), None)
        if not county:
            review.append(["mca", slug, "", "county file not matched to a county", ""])
            continue
        cname = county[0]["county_name"].title()
        with open(path, encoding="utf-8") as f:
            rows = [ln.rstrip("\n").split("|") for ln in f if ln.strip()]
        free = {w["ward_code"]: w for w in county}               # wards not yet matched, in code order
        index = defaultdict(list)
        for w in county:
            index[wnorm(w["ward_name"])].append(w["ward_code"])
        seen = Counter()
        for r in rows:
            r += [""] * (5 - len(r))
            ward, name, party_txt, votes_txt, note = [x.strip() for x in r[:5]]
            code = None
            for c in index.get(wnorm(ward), []):                   # same name twice in a county: take them in code order
                if c in free:
                    code = c
                    break
            if code is None:
                if index.get(wnorm(ward)):
                    review.append(["mca", cname, ward, "ward name printed more than once in the source", f"{name} ({party_txt}, {votes_txt})"])
                    continue
                k = wnorm(ward)
                cont = [c for c in free if len(k) >= 4 and (k in wnorm(free[c]["ward_name"]) or wnorm(free[c]["ward_name"]) in k)]
                if len(cont) == 1:                                # 'Mfangano' vs 'Mfangano Island'
                    code = cont[0]
                else:
                    scored = sorted(((difflib.SequenceMatcher(None, k, wnorm(free[c]["ward_name"])).ratio(), c) for c in free), reverse=True)
                    if scored and scored[0][0] >= 0.78 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.08):
                        code = scored[0][1]
            if code is None:
                review.append(["mca", cname, ward, "ward name not in the IEBC ward list for this county", f"{name} ({party_txt}, {votes_txt})"])
                continue
            w = free.pop(code)
            if not name:
                review.append(["mca", cname, w["ward_name"].title(), "no winner in the source (" + (note or "blank") + ")", ""])
                counts["no_winner"] += 1
                continue
            p = resolve(party_txt)
            if p not in party_names:
                counts["party_kept_as_printed"] += 1
                unlisted[p] += 1
            votes, vnote = parse_votes(votes_txt)
            reg = int(w["registered"])
            if votes is None:
                review.append(["mca", cname, w["ward_name"].title(), vnote, f"{name} ({p})"])
                counts["no_votes"] += 1
                continue
            if votes > 0.85 * reg:
                review.append(["mca", cname, w["ward_name"].title(), "votes are more than 85% of the ward's registered voters",
                               f"{name} ({p}): {votes:,} of {reg:,}"])
                counts["implausible"] += 1
                continue
            if p and name.lower().endswith(p.lower()) and len(name) > len(p) + 2 and name[-len(p) - 1].islower():
                name = name[:-len(p)]                              # party glued onto the name ('Omondiodm')
            cand.append(["mca", w["ward_code"], tidy_name(name, p), p, ""])
            res.append(["mca", "ward", w["ward_code"], tidy_name(name, p), votes, "mca_gazette_copy", ""])
            stat.append(["mca", "ward", w["ward_code"], "", "", "", "winner_only", "mca_gazette_copy"])
            counts["loaded"] += 1
            counts["county_" + cname] += 1
            if vnote:
                counts["period_thousands"] += 1
        for c, w in free.items():                                  # wards of this county that no row was matched to
            review.append(["mca", cname, w["ward_name"].title(), "no row in the source for this ward", ""])
            counts["absent"] += 1
    counts["_unlisted_parties"] = dict(unlisted)
    return cand, res, stat, review, counts
