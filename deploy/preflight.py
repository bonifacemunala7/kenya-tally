"""Check a server is ready before real results go through it:  python deploy/preflight.py [--db kenya_tally.db] [--url https://tally.example.org]
Prints PASS / FAIL / WARN per check and exits 1 if anything FAILs. It tests settings and the database; it cannot test your network,
your certificate authority or real phones (the --url check only asks /api/health)."""
import argparse
import os
import shutil
import sqlite3
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import core  # noqa: E402

bad = 0


def show(level, text):
    global bad
    bad += level == "FAIL"
    print(f"{level:5} {text}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("KT_DB", "kenya_tally.db"))
    ap.add_argument("--url", default="")
    a = ap.parse_args()
    env = os.environ.get
    tok = env("KT_ADMIN_TOKEN", "")
    show("PASS" if len(tok) >= 24 else "FAIL", "KT_ADMIN_TOKEN is set and at least 24 characters" if len(tok) >= 24 else "KT_ADMIN_TOKEN is missing or shorter than 24 characters (use: python -c 'import secrets;print(secrets.token_urlsafe(32))')")
    show("FAIL" if env("KT_OPEN_TEST") == "1" else "PASS", "TEST MODE (logins off) is ON: switch it off" if env("KT_OPEN_TEST") == "1" else "test mode is off")
    show("PASS" if env("KT_PARTY") else "WARN", "private party tally is on" if env("KT_PARTY") else "KT_PARTY not set: the tally pages are public")
    if env("KT_PARTY"):
        show("PASS" if env("KT_PARTY_CODE") else "FAIL", "KT_PARTY_CODE is set" if env("KT_PARTY_CODE") else "KT_PARTY_CODE (the party's abbreviation on the ballot) is not set: the standing view cannot work")
    sec = env("KT_SMS_SECRET", "")
    show("PASS" if len(sec) >= 16 else "WARN", "SMS/USSD gateway secret is set" if len(sec) >= 16 else "KT_SMS_SECRET not set or short: text and USSD entry are off")
    show("PASS" if env("KT_SMS_OUT_URL") else "WARN", "sign-in codes by text are on" if env("KT_SMS_OUT_URL") else "KT_SMS_OUT_URL not set: agents cannot sign in by text code")
    if os.path.exists(a.db):
        con = sqlite3.connect(a.db)
        show("PASS" if con.execute("PRAGMA integrity_check").fetchone()[0] == "ok" else "FAIL", "database integrity check")
        v = con.execute("PRAGMA user_version").fetchone()[0]
        show("PASS" if v == core.SCHEMA_VERSION else "WARN", f"database schema version {v} (this code expects {core.SCHEMA_VERSION}; opening it with manage.py upgrades it)")
        try:
            n = con.execute("SELECT COUNT(*) FROM agents WHERE active=1").fetchone()[0]
            show("PASS" if n else "WARN", f"{n} active agents")
            tx = con.execute("SELECT COUNT(*) FROM elections WHERE kind='simulation'").fetchone()[0]
            show("WARN" if tx else "PASS", f"{tx} PRACTICE (simulation) election(s) in this database: use a fresh database for the real one" if tx else "no practice elections in this database")
        except sqlite3.Error:
            show("WARN", "no transmission tables yet")
    else:
        show("FAIL", f"database {a.db} not found")
    free = shutil.disk_usage(os.path.dirname(os.path.abspath(a.db)) or ".").free / 2 ** 30
    show("PASS" if free >= 5 else "WARN", f"{free:.1f} GB free (photos are about 150 KB each; 56,000 stations x 6 seats can reach 50 GB)")
    show("PASS" if os.path.isdir(os.path.join(os.path.dirname(os.path.abspath(a.db)), "backups")) else "WARN", "backups folder exists (deploy/backup.sh fills it)")
    if a.url:
        show("PASS" if a.url.startswith("https://") else "FAIL", "address uses https" if a.url.startswith("https://") else "address is not https: phones would send results in the clear")
        try:
            urllib.request.urlopen(a.url.rstrip("/") + "/api/health", timeout=8).read()
            show("PASS", "server answers /api/health")
        except Exception as e:
            show("FAIL", f"cannot reach {a.url}: {e}")
    print("\nREADY" if not bad else f"\n{bad} problem(s) to fix before going live")
    sys.exit(1 if bad else 0)


main()
