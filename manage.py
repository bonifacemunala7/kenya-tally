#!/usr/bin/env python3
"""Command line for the Kenya results database.

  python manage.py build                  create the database: 2022 data + simulated 2027 rehearsal
  python manage.py load data/2022         load (or reload) one election folder of CSVs
  python manage.py check ke2022           reconcile totals, find inconsistencies
  python manage.py new-election ke2027 "2027 General Election" 2027 [--copy-geography-from ke2022]
  python manage.py export ke2022 out.csv  flat results file
  python manage.py list                   elections and how much of each seat is loaded
  python manage.py set-status ke2027 live|declared|archived|rehearsal
  python manage.py backup [folder]        consistent copy of the database (safe while serving)
  python manage.py stations ke2027 stations.csv     load polling stations (station_code, station_name, ward_code, registered)
  python manage.py agents ke2027 tokens.csv [--roster roster.csv]   create one login token per station; writes them ONCE
  python manage.py check-stations ELECTION stations.csv               look a station list over before loading (loads nothing)
  python manage.py staff ELECTION NAME [--role reviewer|clerk] [--revoke]   a personal code for a reviewer or call-centre clerk
  python manage.py links ELECTION roster.csv out.csv --base URL       issue agents and write ready-to-send links/WhatsApp messages
  python manage.py guide links.csv guide.html [--sms-number N --ussd-code C --help-phone P]   printable English + Kiswahili page per agent, with QR
  python manage.py rehearse [tx2027]      simulated election with ~55,000 stations and agents, for testing transmission
  python manage.py verify-tx              check the hash chain over every submission ever received
  python manage.py serve [--port 8080] [--host 127.0.0.1] [--no-login]     (--no-login: TEST MODE, no logins, this device only)
      set KT_ADMIN_TOKEN=<long secret> before serve to enable the upload page at /admin.html

Party (parallel tally) tools:
  python manage.py --config config.lmm.json serve      party branding; KT_PARTY="Party name" KT_PARTY_CODE=<abbr> makes it private
  python manage.py viewer ke2027 "Jane Wanjiru" [--role coordinator --scope <county/constituency/ward code>]   a staff login, shown once
  python manage.py watch ke2027 <place code> [--reason "..."] [--remove]   close-contest stations: need a second agent or a reviewer
  python manage.py official ke2027 forms.csv --source "IEBC Form 34A"     import official figures to compare against
  python manage.py dispute ke2027 <place code> pack.zip                   evidence pack for a county, constituency or ward
  python manage.py wipe-personal ke2027 --yes                             erase agents' names and phone numbers after the election

The database file is kenya_tally.db (override with --db or the KT_DB environment variable).
"""
import argparse
import os
import sys

import core
import demo
import transmit

HERE = core.HERE


def open_db(a):
    path = a.db or os.environ.get("KT_DB") or os.path.join(HERE, "kenya_tally.db")
    con = core.connect(path)
    core.init_db(con)
    return con, path


def cmd_build(a):
    cfg = core.load_config(a.config)
    path = a.db or os.environ.get("KT_DB") or os.path.join(HERE, "kenya_tally.db")
    for p in (path, path + "-wal", path + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    con, path = open_db(a)
    eid, summ = core.load_dir(con, os.path.join(HERE, "data", "2022"), cfg)
    print(f"loaded {eid}: " + ", ".join(f"{k} {v}" for k, v in summ.items()))
    sim = demo.build(con, cfg)
    print(f"built simulated rehearsal election '{sim}'")
    print(f"database: {path}")


def cmd_load(a):
    con, _ = open_db(a)
    try:
        eid, summ = core.load_dir(con, a.dir, core.load_config(a.config))
    except core.DataError as e:
        sys.exit(f"Import failed, nothing was changed: {e}")
    print(f"loaded {eid}: " + ", ".join(f"{k} {v}" for k, v in summ.items()))
    for sev, msg in core.check(con, eid, core.load_config(a.config)):
        if sev != "info":
            print(f"  [{sev}] {msg}")


def cmd_check(a):
    con, _ = open_db(a)
    issues = core.check(con, a.election, core.load_config(a.config))
    for sev, msg in issues:
        print(f"[{sev}] {msg}")
    errs = sum(1 for s, _ in issues if s == "error")
    print(f"{len(issues)} finding(s), {errs} error(s)")
    sys.exit(1 if errs else 0)


def cmd_new(a):
    cfg = core.load_config(a.config)
    con, _ = open_db(a)
    meta = {"id": a.id, "name": a.name, "year": a.year, "kind": a.kind, "status": "live" if a.kind != "simulation" else "rehearsal",
            "note": a.note or ""}
    core.upsert_election(con, meta, cfg["races"])
    root = core.ensure_root(con, a.id)
    if a.copy_geography_from:
        src = {}
        for r in con.execute("SELECT * FROM regions WHERE election_id=? ORDER BY length(path), path", (a.copy_geography_from,)):
            if r["level"] == "national":
                src[r["id"]] = root
                continue
            src[r["id"]] = core.add_region(con, a.id, r["level"], r["code"], r["name"], src[r["parent_id"]], r["registered"])
        print(f"copied {len(src) - 1} regions from {a.copy_geography_from}. Boundaries and registered voters may have "
              f"changed for {a.year}: replace them with the IEBC's current list (regions.csv) before use.")
    con.commit()
    print(f"created election {a.id}")


def cmd_export(a):
    con, _ = open_db(a)
    print(f"wrote {core.export_csv(con, a.election, a.out)} rows to {a.out}")


def cmd_list(a):
    con, _ = open_db(a)
    for e in con.execute("SELECT * FROM elections ORDER BY year DESC, id"):
        print(f"{e['id']:10} {e['status']:9} {e['kind']:10} {e['name']}")
        for r in core.summary(con, e["id"]):
            print(f"    {r['name']:34} {r['with_results']:>5} of {r['contests']:<5} contests have results")


def cmd_status(a):
    con, _ = open_db(a)
    try:
        core.set_status(con, a.election, a.status)
    except core.DataError as e:
        sys.exit(str(e))
    print(f"{a.election} is now {a.status}")


def cmd_backup(a):
    _, path = open_db(a)
    print("backup written:", core.backup(path, a.folder))


def cmd_stations(a):
    con, _ = open_db(a)
    try:
        n, diff = transmit.import_stations_file(con, a.election, a.file)
    except core.DataError as e:
        sys.exit(f"Import failed, nothing was changed: {e}")
    print(f"loaded {n} polling stations into {a.election}")
    if diff:
        print(f"note: in {len(diff)} wards the stations' registered voters do not add up to the ward figure, e.g. "
              f"{diff[0]['name']}: ward {diff[0]['ward_reg']:,} vs stations {diff[0]['stations_reg']:,}")


def cmd_check_stations(a):
    con, _ = open_db(a)
    rep = transmit.check_stations(con, a.election, core.read_csv(a.file, ["station_code", "station_name", "ward_code", "registered"]))
    print(f"{rep['rows']} rows read. {len(rep['errors'])} problems that stop an import, {len(rep['warnings'])} things to check.")
    for e in rep["errors"][:40]:
        print("  PROBLEM:", e)
    for w in rep["warnings"][:40]:
        print("  check:  ", w)
    if len(rep["errors"]) + len(rep["warnings"]) > 80:
        print("  ... (first 40 of each shown)")
    print("Nothing was loaded." + (" Fix the problems, then run `stations`." if rep["errors"] else " No blocking problems: run `stations` to load."))
    sys.exit(1 if rep["errors"] else 0)


def cmd_staff(a):
    import access
    con, _ = open_db(a)
    try:
        if a.revoke:
            access.revoke_staff(con, a.election, a.name)
            print(f"{a.name}: code switched off")
            return
        tok = access.issue_staff(con, a.election, a.name, a.role)
    except core.DataError as e:
        sys.exit(str(e))
    page = "/review.html" if a.role == "reviewer" else "/callcentre.html"
    print(f"{a.role} code for {a.name}: {tok}\nShown once; only a hash is stored. Send it privately. Used at {page}.")


def cmd_links(a):
    """Issue agents from a roster and write a file of ready-to-send messages (one link per agent, opening the page already signed in)."""
    import csv
    import urllib.parse
    con, _ = open_db(a)
    roster = core.read_csv(a.roster, ["station_code"])
    phones = {(r.get("station_code") or "").strip(): transmit.norm_phone(r.get("phone")) for r in roster}
    try:
        tokens = transmit.issue_agents(con, a.election, roster)
    except core.DataError as e:
        sys.exit(str(e))
    base = a.base.rstrip("/")
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["station_code", "station_name", "agent_name", "phone", "link", "whatsapp_link", "message"])
        for code, sname, name, tok in tokens:
            link = f"{base}/agent.html#{tok}"
            msg = (f"Hello {name or 'agent'}. You are the agent for {sname} ({code}). Open this link on your phone to send results; "
                   f"it signs you in. Keep it private: {link}")
            ph = phones.get(code, "")
            w.writerow([code, sname, name, ph, link, f"https://wa.me/{ph}?text={urllib.parse.quote(msg)}" if ph else "", msg])
    os.chmod(a.out, 0o600)
    print(f"wrote {len(tokens)} links to {a.out}. Each link IS that agent's secret: send each only to its own agent, then delete the file.")


def cmd_guide(a):
    import guide
    cfg = core.load_config(a.config)
    try:
        text, n = guide.build(a.links, cfg, a.sms_number, a.ussd_code, a.help_phone, a.sample)
    except (core.DataError, OSError, ValueError) as e:
        sys.exit(str(e))
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(a.out, 0o600)
    print(f"wrote {n} one-page guides to {a.out}. Open it in a browser and print (or save as PDF). Every page holds that agent's "
          f"secret link: print, hand out, then delete this file and {a.links}.")


def _write_tokens(path, tokens):
    import csv
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["station_code", "station_name", "agent_name", "token"])
        w.writerows(tokens)
    os.chmod(path, 0o600)


def cmd_agents(a):
    con, _ = open_db(a)
    roster = None
    if a.roster:
        roster = core.read_csv(a.roster, ["station_code"])
    try:
        tokens = transmit.issue_agents(con, a.election, roster)
    except core.DataError as e:
        sys.exit(str(e))
    _write_tokens(a.out, tokens)
    print(f"created {len(tokens)} agent tokens in {a.out}. Hand each token only to its own agent; the database keeps "
          f"only a hash, so this file is the only copy. Delete it once the tokens are distributed.")


def cmd_rehearse(a):
    cfg = core.load_config(a.config)
    con, path = open_db(a)
    try:
        info, tokens = transmit.rehearsal(con, cfg, a.election, a.from_election, a.per_station)
    except core.DataError as e:
        sys.exit(str(e))
    out = a.out or os.path.join(HERE, a.election + "_tokens.csv")
    _write_tokens(out, tokens)
    print(f"{info['election']}: {info['stations']} stations, {info['agents']} agents. Tokens written to {out}")


def cmd_verify_tx(a):
    con, _ = open_db(a)
    ok, msg = transmit.verify_submissions(con)
    print(("OK: " if ok else "PROBLEM: ") + msg)
    sys.exit(0 if ok else 1)


def cmd_serve(a):
    import server
    cfg = core.load_config(a.config)
    _, path = open_db(a)
    try:
        srv = server.make_server(path, cfg, a.host, a.port, verbose=a.verbose, open_test=True if a.no_login else None)
    except RuntimeError as e:
        sys.exit(str(e))
    print(f"Serving on http://{a.host}:{a.port}  (database {path}).  Ctrl+C to stop.")
    if srv.open_test:
        print("*** TEST MODE: ALL LOGINS ARE OFF. Anyone who can reach this address can read, send and approve results. ***\n"
              "    Agents can open /agent.html#<station code>, e.g. /agent.html#0001-001. Only for trying things out on this device.")
    print("Admin upload page: " + ("ON at /admin.html" if srv.admin_token else "off (set KT_ADMIN_TOKEN to enable)"))
    print("Private party tally: " + (f"ON for {srv.party} (sign-in required; party code '{srv.party_code or 'NOT SET'}')" if srv.party else "off (public)"))
    print("Text messages: " + ("ON at /api/sms" if srv.sms_secret else "off (set KT_SMS_SECRET to enable)"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


def _photo_dir(path):
    return os.environ.get("KT_PHOTO_DIR") or os.path.join(os.path.dirname(os.path.abspath(path)), "uploads")


def cmd_viewer(a):
    import party
    con, _ = open_db(a)
    try:
        tok = party.issue_viewer(con, a.election, a.name, a.role, a.scope)
    except core.DataError as e:
        sys.exit(str(e))
    print(f"Access code for {a.name} ({a.role}{', ' + a.scope if a.scope else ''}): {tok}\nShown once; only a hash is stored. "
          f"Send it privately. It opens / (viewer) or /command.html.")


def cmd_watch(a):
    import party
    con, _ = open_db(a)
    try:
        reg, n = (party.unwatch_region if a.remove else party.watch_region)(*([con, a.election, a.place] + ([] if a.remove else [a.reason])))
    except core.DataError as e:
        sys.exit(str(e))
    print(f"{'removed' if a.remove else 'marked'} {n} stations under {reg['name']} ({reg['level']})")


def cmd_official(a):
    import party
    con, _ = open_db(a)
    try:
        n = party.import_official(con, a.election, core.read_csv(a.file, ["station_code", "race", "candidate", "votes"]), a.source)
    except core.DataError as e:
        sys.exit("Import failed, nothing was changed: " + str(e))
    print(f"stored {n} official station forms from {a.file}")


def cmd_dispute(a):
    import party
    con, path = open_db(a)
    try:
        info = party.dispute_pack(con, a.election, a.place, a.out, _photo_dir(path))
    except core.DataError as e:
        sys.exit(str(e))
    print(f"wrote {a.out}: {info['submissions']} submissions, {info['photos']} photos, integrity check {'passed' if info['chain_ok'] else 'FAILED'}")


def cmd_wipe(a):
    import party
    if not a.yes:
        sys.exit("This erases every agent's name and phone number for this election and cannot be undone. Run again with --yes.")
    con, _ = open_db(a)
    ag, sm = party.wipe_personal(con, a.election)
    print(f"erased details of {ag} agents and {sm} text-message log entries")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db")
    p.add_argument("--config")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build").set_defaults(fn=cmd_build)
    s = sub.add_parser("load"); s.add_argument("dir"); s.set_defaults(fn=cmd_load)
    s = sub.add_parser("check"); s.add_argument("election"); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("new-election"); s.add_argument("id"); s.add_argument("name"); s.add_argument("year", type=int)
    s.add_argument("--copy-geography-from"); s.add_argument("--kind", default="official", choices=["official", "parallel", "simulation"])
    s.add_argument("--note"); s.set_defaults(fn=cmd_new)
    s = sub.add_parser("export"); s.add_argument("election"); s.add_argument("out"); s.set_defaults(fn=cmd_export)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    s = sub.add_parser("set-status"); s.add_argument("election"); s.add_argument("status", choices=list(core.STATUSES)); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("backup"); s.add_argument("folder", nargs="?"); s.set_defaults(fn=cmd_backup)
    s = sub.add_parser("stations"); s.add_argument("election"); s.add_argument("file"); s.set_defaults(fn=cmd_stations)
    s = sub.add_parser("agents"); s.add_argument("election"); s.add_argument("out"); s.add_argument("--roster"); s.set_defaults(fn=cmd_agents)
    s = sub.add_parser("check-stations"); s.add_argument("election"); s.add_argument("file"); s.set_defaults(fn=cmd_check_stations)
    s = sub.add_parser("staff"); s.add_argument("election"); s.add_argument("name"); s.add_argument("--role", default="reviewer", choices=["reviewer", "clerk"]); s.add_argument("--revoke", action="store_true"); s.set_defaults(fn=cmd_staff)
    s = sub.add_parser("links"); s.add_argument("election"); s.add_argument("roster"); s.add_argument("out"); s.add_argument("--base", required=True, help="the address agents will open, e.g. https://tally.example.org"); s.set_defaults(fn=cmd_links)
    s = sub.add_parser("guide"); s.add_argument("links", help="the file written by `links`"); s.add_argument("out")
    s.add_argument("--sms-number", default=""); s.add_argument("--ussd-code", default=""); s.add_argument("--help-phone", default="")
    s.add_argument("--sample", action="store_true", help="stamp SAMPLE across each page"); s.set_defaults(fn=cmd_guide)
    s = sub.add_parser("rehearse"); s.add_argument("election", nargs="?", default="tx2027"); s.add_argument("--from-election", default="ke2022")
    s.add_argument("--per-station", type=int, default=400); s.add_argument("--out"); s.set_defaults(fn=cmd_rehearse)
    sub.add_parser("verify-tx").set_defaults(fn=cmd_verify_tx)
    s = sub.add_parser("viewer"); s.add_argument("election"); s.add_argument("name"); s.add_argument("--role", default="viewer", choices=["viewer", "coordinator"])
    s.add_argument("--scope"); s.set_defaults(fn=cmd_viewer)
    s = sub.add_parser("watch"); s.add_argument("election"); s.add_argument("place"); s.add_argument("--reason", default="close contest")
    s.add_argument("--remove", action="store_true"); s.set_defaults(fn=cmd_watch)
    s = sub.add_parser("official"); s.add_argument("election"); s.add_argument("file"); s.add_argument("--source", required=True); s.set_defaults(fn=cmd_official)
    s = sub.add_parser("dispute"); s.add_argument("election"); s.add_argument("place"); s.add_argument("out"); s.set_defaults(fn=cmd_dispute)
    s = sub.add_parser("wipe-personal"); s.add_argument("election"); s.add_argument("--yes", action="store_true"); s.set_defaults(fn=cmd_wipe)
    s = sub.add_parser("serve"); s.add_argument("--no-login", action="store_true", help="TEST MODE: switch every login off (127.0.0.1 only)"); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=8080)
    s.add_argument("--verbose", action="store_true"); s.set_defaults(fn=cmd_serve)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
