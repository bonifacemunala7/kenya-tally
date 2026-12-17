# Field rehearsal: testing with real phones

The load test used one machine and no real phones. Only a rehearsal can show how the system behaves on real handsets and real mobile networks. Run one at least twice, a few weeks before the election, with a fresh database marked as a PRACTICE (simulation) election so nothing real is mixed in.

## Set-up (about an hour)
1. Server online with https (see `deploy/README.md`), then `python deploy/preflight.py --url https://YOUR-ADDRESS`. Fix every FAIL.
2. Load a practice election and a small list of real-looking stations (a few wards): `manage.py check-stations`, then `stations`.
3. Roster of 20 to 50 volunteers (station_code, name, phone). `manage.py links tx-practice roster.csv links.csv --base https://YOUR-ADDRESS`. Send each volunteer their own link.
4. One reviewer code and one clerk code each: `manage.py staff tx-practice "Name" --role reviewer` / `--role clerk`.

## Volunteers (give them a printed sheet)
Each volunteer gets a practice Form 34A for their station with invented numbers, plus one deliberately wrong one (turnout over 100%). Ask them to:
- open the link on their own phone and send President, then Governor, then the others, each with a photo;
- send one seat with the phone in aeroplane mode, then switch it back on (the outbox must deliver it, once);
- send the same seat twice (must not double count);
- send one by SMS (`KT P=...`) and, if USSD is set up, one by USSD;
- phone the call centre and read out one seat.

## What to record
| Check | Pass when |
|---|---|
| Time from tap to "counted" on a normal 3G/4G signal | under 10 seconds for numbers, under 30 with photo |
| Offline send | arrives once after the signal returns |
| Duplicate | national total unchanged |
| Wrong form (turnout over 100%) | held; reviewer sees it with photo and flags |
| Pull back | counted total falls; earlier numbers return |
| Agents who could not sign in | none after the sheet is followed; note every confusion |
| Photo size and time on slow data | note the slowest |
| Phones tried | list make/Android version; note any page that failed |

## After
`manage.py verify-tx` must say the chain is intact. Count what went wrong, fix it, rehearse again. Delete the practice database; never reuse its agent links.
