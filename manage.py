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
  python manage.py rehearse [tx2027]      simulated election with ~55,000 stations and agents, for testing transmission
  python manage.py verify-tx              check the hash chain over every submission ever received
  python manage.py serve [--port 8080] [--host 127.0.0.1]
      set KT_ADMIN_TOKEN=<long secret> before serve to enable the upload page at /admin.html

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
    srv = server.make_server(path, cfg, a.host, a.port, verbose=a.verbose)
    print(f"Serving on http://{a.host}:{a.port}  (database {path}).  Ctrl+C to stop.")
    print("Admin upload page: " + ("ON at /admin.html" if srv.admin_token else "off (set KT_ADMIN_TOKEN to enable)"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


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
    s = sub.add_parser("rehearse"); s.add_argument("election", nargs="?", default="tx2027"); s.add_argument("--from-election", default="ke2022")
    s.add_argument("--per-station", type=int, default=400); s.add_argument("--out"); s.set_defaults(fn=cmd_rehearse)
    sub.add_parser("verify-tx").set_defaults(fn=cmd_verify_tx)
    s = sub.add_parser("serve"); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=8080)
    s.add_argument("--verbose", action="store_true"); s.set_defaults(fn=cmd_serve)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
