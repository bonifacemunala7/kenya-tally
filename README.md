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

## Transmission (2027 results from polling stations)

Each polling station is a region under its ward. An agent at the station sends the counts for every seat; an
accepted entry becomes ordinary results at that station, so county, constituency and ward totals, the public pages
and the live "N of M stations reporting" bar all update by themselves.

Set-up, in order:

    python manage.py new-election ke2027 "2027 General Election" 2027 --copy-geography-from ke2022
    python manage.py stations ke2027 stations.csv      # your real station list (all-or-nothing import)
    python manage.py agents ke2027 tokens.csv          # one secret code per station; keep this file private
    KT_ADMIN_TOKEN=<long secret> python manage.py serve --host 0.0.0.0 --port 8080
    python manage.py rehearse                          # a SIMULATED election with 55,974 stations, for practice
    python tools/loadtest.py --db copy.db --tokens tokens.csv --election tx2027

* Agents open `/agent.html#<code>` on a phone. Counts are saved on the phone before sending and resent with the
  same key until the server confirms, so a dropped signal never loses or double-counts an entry. A photo of the
  signed form is shrunk on the phone to about 200 KB or less.
* Checks: malformed entries are refused. Entries that look wrong (more votes than registered voters, turnout of
  97% or more, over 10% rejected, one candidate with 99% or more, seats that disagree on ballots cast, a changed
  entry after acceptance) are held. A reviewer approves or rejects them at `/review.html` (admin token), or a
  second agent at the same station sending the same numbers confirms them.
* Every submission is stored append-only and hash-chained; `python manage.py verify-tx` re-checks the chain.
* The codes are stored only as hashes. The token CSVs are git-ignored; do not commit them.

Measured load test (the rehearsal database, 55,974 stations, one form fetch plus one submission each, run on a
2-core sandbox that also ran the load generator): all 55,974 accepted with 0 errors in 152 s (about 370 per
second); submit latency p50 208 ms, p95 292 ms; national totals equalled the sum sent for all six seats; hash
chain intact. During the flood the public live/summary refresh had p95 of 1.3 s. Real election night spreads
this over hours, so the capacity is well above the need. This does not test real phones, real networks or
a server on the internet.

Seat by seat (`--staged`, 20,000 stations x 6 seats = 120,000 submissions, same machine): all accepted, 0 errors, steady 540 submissions per
second for the whole run (p50 168 ms, p95 200 ms), every seat's national total equal to the sum sent, hash chain intact. A first run exposed a
missing index (the rate fell as the log grew); it is fixed and the run above is after the fix. The full 55,974 x 6 run was not repeated after the fix.

Deploying for real: this must run on an internet-facing server behind an HTTPS proxy (not on a phone in Termux).
SQLite with one writer suits this volume; if you want several app servers, move to PostgreSQL. Store photos in
object storage (55,000 photos at 200 KB is about 11 GB). The agent page needs a decision on identity (how codes
are handed out and revoked), and SMS/USSD for stations with no data is not built.

## Sending results seat by seat, President first

Counting at a station takes hours and each seat has its own Form 34A, so agents send **one seat at a time**: President, then Governor,
Senator, Woman Representative, MP and MCA, each with its own photo as soon as that count is done. Each seat is checked, counted, compared and
corrected on its own, so the President totals move without waiting for the other five. On the agent page every seat is a card with a status
chip (next / counted / with reviewer / waiting for signal); numbers already typed in other cards are kept when one seat is sent.

* Sending a seat out of order is **allowed but flagged** ("sent out of order: MP before Governor") for the command centre. It is not held.
* Seats sent separately are still compared with each other (ballots cast per seat should be about the same), using the seats already counted.
* Sending a seat again with different numbers is held for a reviewer ("changed after accept") and replaces only that seat when approved.
* The public live bar follows the President count; the other seats' counts are shown beneath it. A station counts as reporting once its President is in.
* Text messages work the same way: `KT P=120,90,5,3` for the President, later `KT G=...`; the reply says which seats are still to send.
* `python tools/loadtest.py ... --staged` tests it as it will happen: six submissions per station.

## Test mode: no logins

For trying the system out on one device: `python manage.py --config config.lmm.json serve --no-login`. Every login is off: results, command centre
and reviewer pages open without codes, agents open `/agent.html#<station code>` (for example `#0001-001`) instead of a secret code, reviewers
need no name, and the send limit is lifted. It refuses to run on anything but 127.0.0.1, and every page shows an orange TEST MODE bar. It is
for practice only: with it on, anyone who can reach the address can read, send and approve results. Never use it for real results.

## Party parallel tally (e.g. Linda Mwananchi Movement)

Run the same system as a **private party tally**. Branding is in `config.lmm.json` (name, "LMM", blue). To use your own logo, put
the image file in `web/` (e.g. `web/lmm-logo.png`) and set `"logo_image": "/lmm-logo.png"`. Every page then shows a bar saying it is a
private party tally and not an official result.

    KT_ADMIN_TOKEN=<long secret> KT_PARTY="Linda Mwananchi Movement" KT_PARTY_CODE=<party abbreviation on the ballot list> \
    KT_SMS_SECRET=<gateway secret> KT_SMS_NUMBER=<the number agents text> \
    python manage.py --config config.lmm.json serve

| Need | How |
|---|---|
| Only party people see results | Setting `KT_PARTY` makes the results pages need an access code: `python manage.py viewer tx2027 "Jane Wanjiru"` (whole tally) or `... --role coordinator --scope <county/constituency/ward code>` (command centre, own area only). Codes are shown once and stored hashed. |
| Command centre | `/command.html`: stations not reporting (with the agent's phone and a CSV call list), odd patterns, comparison with the official forms, the party's votes by seat and a rough, clearly labelled national estimate. |
| Compare with the official forms | Type or export the IEBC's published Form 34A figures into a CSV (`station_code,race,candidate,votes`, plus a `REJECTED` row per seat) and run `python manage.py official tx2027 forms.csv --source "IEBC Form 34A"`. All or nothing. Nothing is filled in for you. |
| Close races | `python manage.py watch tx2027 <place code>`: every station there needs a second agent with the same numbers, or a reviewer. |
| Text messages | Agents text `KT P=120,90,5,3 G=... S=... W=... M=... C=...` (votes in ballot order, rejected last; `KT LIST` shows the order). Your SMS gateway POSTs `{"from","text"}` to `/api/sms` with the secret; the JSON `reply` is what to send back. Needs a gateway account and a small adapter for its format; not tested against any real gateway. No USSD. |
| Works offline | The agent page installs on the phone and opens with no signal; entries are kept and sent when the signal returns. Needs HTTPS in production. |
| Reviewer rules | Reviewers give their name; approving an entry with a photo requires ticking that the numbers match the photo; both are in the audit log. |
| Evidence pack | `python manage.py dispute tx2027 <place code> pack.zip`: all submissions, audit trail, comparison, photos, and a SHA-256 manifest. |
| After the election | `python manage.py wipe-personal tx2027 --yes` erases agent names and phone numbers. See `docs/DATA_PROTECTION.md`. |
| Real server | `deploy/` has a Docker + HTTPS (Caddy) setup and a backup script. Not tested here. |

Not built: agent login by one-time SMS code (agents use their secret code; SMS entry is identified by phone number only), USSD, a
call-centre screen (a clerk can use the agent page with the station's code), and the real 2027 polling-station list, which you must load.

## Before real use

* **No login for the public site and no TLS.** Put it behind a reverse proxy with HTTPS if public, and use a long
  random admin token. Anyone with the token can change results, so keep it secret and rotate it after use.
* The admin API refuses bodies over 20 MB, slows down wrong-token attempts, serialises writes and backs up first.
* SQLite is fine for one machine serving results. A live national tally with thousands of simultaneous submitters
  should move to Postgres behind a queue.
* The official tally is the IEBC's legal mandate. Present this as an independent or parallel tally unless you
  have an agreement with them.


## Reviewers, call centre, sign-in codes, USSD (v12)
- **Own codes for reviewers and clerks:** `python manage.py staff ELECTION "Name" --role reviewer` (or `--role clerk`). A reviewer's decisions are recorded under the name on their code. The admin token still works but only the admin token can load data.
- **Pull back a counted entry:** on the reviewer page choose Show: Counted, then "Pull back this entry" with a reason. The entry becomes "Not accepted", any entry it had replaced counts again, and the station's numbers are rebuilt. Nothing is deleted; the audit trail shows who and why.
- **Call centre:** `/callcentre.html`. A clerk enters the station code and their clerk code, then types in what the agent reads out. Entries are flagged as phone entries and carry the clerk's name.
- **Agent links:** `python manage.py links ELECTION roster.csv links.csv --base https://your-address` makes one link per agent (and a WhatsApp link if a phone is given).
- **Sign in by text code:** set `KT_SMS_OUT_URL` (and `KT_SMS_OUT_KEY`) to your SMS gateway; the server POSTs `{"to","text"}`. The agent enters their registered phone number and the 6-digit code.
- **USSD:** point your gateway at `POST /api/ussd` (fields `sessionId`, `phoneNumber`, `text`; same `KT_SMS_SECRET`).
- **Before real use:** `python manage.py check-stations`, `python deploy/preflight.py`, and `docs/FIELD_REHEARSAL.md`. The SMS gateway, USSD and text-code sign-in have been tested only against simulated gateways.
