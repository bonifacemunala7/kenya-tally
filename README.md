# Kenya results database and frontend

One SQLite database holds any number of elections (2022 archive, 2027 live, rehearsals) for all six elective
seats: President, Governor, Senator, Woman Representative, Member of the National Assembly, Member of County
Assembly. A small Python server exposes it as JSON and serves a mobile-friendly frontend and an admin page for
loading data. Standard library only, so it runs in Termux.

## Run it

```
pkg install python          # Termux only
python manage.py build      # creates kenya_tally.db: 2022 data + a simulated 2027 rehearsal
python manage.py serve      # open http://127.0.0.1:8080
python -m unittest discover -s tests     # optional: 24 tests
```

## What is in the 2022 data

| Seat | Loaded | What you get |
|---|---|---|
| Geography | 47 counties, 290 constituencies, 1,450 wards | IEBC ward list with registered voters. Ward total 22,102,532 matches the IEBC total; all 290 constituency sums match an independent list |
| President | 47 county results, all four candidates | Full votes. Read through a page summary of the IEBC PDF, so verify (see below) |
| Governor | 47 of 47 | Winner, party and the winner's votes (Kenya Gazette notices, via a website transcription) |
| Senator | 47 of 47 | Winner, party and the winner's votes |
| Woman Rep | 47 of 47 | Winner, party and the winner's votes (Kericho was unopposed, so it has no count) |
| MP | 290 of 290 | Winner, party and the winner's votes |
| MCA | 1,384 of 1,450 | Winner, party and the winner's votes, from a website copy of the Gazette read through a page summary. 73 wards are held back, listed in `data/2022/mca_review.csv` (Meru 35, Mombasa 15 with no votes printed, the rest failed a check) |

**Runners-up are not loaded for any seat.** Only the winner and the winner's votes are, so the app shows no
percentage shares for those seats. President is the only seat with every candidate.

**How the new data was checked.** The winners already loaded from other lists were compared with the Gazette
table: seat and party agree for all 421 (22 names are spelled differently and 42 are fuller forms; listed in
`DATA_NOTES.md`). Votes were checked against registered voters at county, constituency and ward level.
Every MCA row had to match an IEBC ward name and have votes of at most 85% of that ward's registered voters
(`tools/mca_layer.py`). Minor parties not in `parties.csv` keep their party text as printed (121 winners).

**Still to verify.** MCA names and votes came through a page summary, so open the Gazette to spot-check before
anything is published. One item is in `data/2022/review_needed.csv`: Mandera's governor and senator show exactly
the same vote count (53,861), so one of them is probably a transcription error. Every fact traces to a file in
`data/2022/raw/` and a URL in `sources.csv`; `python tools/build_2022.py` regenerates the CSVs from the raw files.

**Known problems in the presidential data** (shown in the app and by `python manage.py check ke2022`): Kilifi and
West Pokot valid-vote totals are off by 10 and 100; county rows sum 2,190 below Ruto's published national total
and 3,727 below Odinga's (possibly diaspora/prison votes, or transcription errors). The county table's registered
voters total 22,110,015 against 22,102,532 in the ward list; the app keeps each source's figure at its own level.
Check against https://www.iebc.or.ke/uploads/resources/QLTlLJx0Vr.pdf before publishing.

## Updating the data (any election)

Data goes in as CSV files (templates in `data/templates/`):

| File | Purpose |
|---|---|
| `regions.csv` | `level,code,name,parent_code,registered`: county, constituency, ward (and `station`) |
| `parties.csv` | `abbr,name,colour` |
| `candidates.csv` | `race,region_code,candidate,party,running_mate` (region = where the contest is decided; blank for president) |
| `results.csv` | `race,region_level,region_code,candidate,votes,source,contest_code`. Votes at the lowest level you have; totals add up automatically. Blank votes = declared winner, count not known |
| `status.csv` | registered / valid / rejected per reporting area, and `coverage` = complete, winner_only or partial |
| `reference.csv` | officially published totals, reconciled against the summed rows |
| `sources.csv` | where each number came from (shown on the page) |

Loading is **all-or-nothing**: a bad row (negative votes, unknown candidate, wrong level) refuses the whole
load and names the line. Loading again **updates** rows instead of duplicating them, so you can reload as results
come in. Each loaded file is recorded in a hash-chained import log.

**Option A, the admin page** (easiest, works from a phone browser):
```
KT_ADMIN_TOKEN=a-long-random-secret python manage.py serve
```
Open `/admin.html`, enter the token, choose the election and files, press **Check only** (validates everything and
saves nothing), then **Load**. A backup copy of the database is made before every real load. Without
`KT_ADMIN_TOKEN` the upload endpoints do not exist.

**Option B, the command line:**
```
python manage.py load data/2022
python manage.py check ke2022
python manage.py list
python manage.py set-status ke2027 declared     # rehearsal | live | declared | archived
python manage.py backup
python manage.py export ke2027 results.csv      # flat file anyone can re-add
```

## Setting up 2027

1. `python manage.py new-election ke2027 "2027 General Election" 2027 --copy-geography-from ke2022`
   (or create it from the admin page). Boundaries and registered voters can change before 2027: load the IEBC's
   new `regions.csv` over the copy.
2. Load parties and candidates when nominations close, then results as they arrive. Keep status `live` while
   counting (pages say "LEADING"), switch to `declared` when final (pages say "WON").
3. Edit `config.json` to rebrand: title, logo text, colours (`theme.accent`), seat names and order, level labels,
   `default_election`. No code changes; restart the server.
4. Station-level Form 34A data fits the same schema (`level = station`); votes sum upward to ward, constituency,
   county and national automatically.
5. Older databases upgrade themselves: run any `manage.py` command and the schema migrates without losing data.

## Before real use

* **No login for the public site and no TLS.** Put it behind a reverse proxy with HTTPS if public, and use a long
  random admin token. Anyone with the token can change results, so keep it secret and rotate it after use.
* The admin API refuses bodies over 20 MB, slows down wrong-token attempts, serialises writes and backs up first.
* SQLite is fine for one machine serving results. A live national tally with thousands of simultaneous submitters
  should move to Postgres behind a queue.
* The official tally is the IEBC's legal mandate. Present this as an independent or parallel tally unless you
  have an agreement with them.
