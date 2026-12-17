"""Who may do what, beyond the agent's own secret code.

Staff:    reviewers (approve, reject, pull back: each by their own name) and clerks (call-centre: enter a station's results
          from what an agent reads out over the phone). Only a hash of each code is stored.
Sign-in:  an agent whose phone number is registered can get a one-time code by text and use it instead of the long secret
          (one code per request, 10 minutes, 5 tries, then a 12-hour session).
"""
import hashlib
import json
import secrets
import urllib.request

import core
import transmit

ROLES = ("reviewer", "clerk")
OTP_MINUTES, OTP_TRIES, SESSION_HOURS = 10, 5, 12


def _sha(x):
    return hashlib.sha256(x.encode("utf-8")).hexdigest()


def _later(minutes):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + minutes * 60))


def issue_staff(con, election, name, role):
    if role not in ROLES:
        raise core.DataError("role must be reviewer or clerk")
    name = " ".join((name or "").split())
    if not 2 <= len(name) <= 60:
        raise core.DataError("give the person's name (2 to 60 letters)")
    if not con.execute("SELECT 1 FROM elections WHERE id=?", (election,)).fetchone():
        raise core.DataError(f"unknown election '{election}'")
    token = secrets.token_urlsafe(12)
    con.execute("INSERT INTO staff(election_id,token_hash,name,role,active,created_at) VALUES(?,?,?,?,1,?)",
                (election, _sha(token), name, role, transmit._now()))
    con.commit()
    return token


def staff_for_token(con, token):
    if not token or len(token) > 100:
        return None
    return con.execute("SELECT id, election_id, name, role FROM staff WHERE token_hash=? AND active=1", (_sha(token),)).fetchone()


def revoke_staff(con, election, name):
    n = con.execute("UPDATE staff SET active=0 WHERE election_id=? AND name=? AND active=1", (election, name.strip())).rowcount
    con.commit()
    if not n:
        raise core.DataError(f"no active staff member called '{name}'")
    return n


# --------------------------------------------------------------------------- one-time codes
def otp_request(con, phone, send, expose=False):
    """Create a code for a registered agent phone and pass it to send(phone, text). Same answer whether or not the phone is
    known (so numbers cannot be probed). expose=True (TEST MODE) also returns the code."""
    p = transmit.norm_phone(phone)
    out = {"ok": True, "message": "If this number is registered, a code has been sent by text."}
    if not p or not con.execute("SELECT 1 FROM agents WHERE phone=? AND active=1", (p,)).fetchone():
        return out
    last = con.execute("SELECT created_at FROM otp_codes WHERE phone=? ORDER BY id DESC LIMIT 1", (p,)).fetchone()
    recent = con.execute("SELECT COUNT(*) n FROM otp_codes WHERE phone=? AND created_at>?", (p, _later(-60))).fetchone()["n"]
    if recent >= 5:
        return out                                             # at most 5 codes an hour per phone
    code = "%06d" % secrets.randbelow(10 ** 6)
    con.execute("INSERT INTO otp_codes(phone,code_hash,expires_at,created_at) VALUES(?,?,?,?)",
                (p, _sha(p + ":" + code), _later(OTP_MINUTES), transmit._now()))
    con.commit()
    send(p, f"Your tally code is {code}. It works for {OTP_MINUTES} minutes. Do not share it.")
    if expose:
        out["dev_code"] = code
    return out


def otp_verify(con, phone, code):
    """-> a session token that works like the agent's secret code for 12 hours, or raises transmit.AuthError."""
    p = transmit.norm_phone(phone)
    bad = transmit.AuthError("that code is wrong or has expired")
    row = con.execute("SELECT * FROM otp_codes WHERE phone=? AND used=0 ORDER BY id DESC LIMIT 1", (p,)).fetchone() if p else None
    if not row or row["expires_at"] < transmit._now() or row["tries"] >= OTP_TRIES:
        raise bad
    con.execute("UPDATE otp_codes SET tries=tries+1 WHERE id=?", (row["id"],))
    if row["code_hash"] != _sha(p + ":" + "".join(ch for ch in str(code) if ch.isdigit())):
        con.commit()
        raise bad
    con.execute("UPDATE otp_codes SET used=1 WHERE id=?", (row["id"],))
    agent = con.execute("SELECT id FROM agents WHERE phone=? AND active=1 ORDER BY election_id DESC, id LIMIT 1", (p,)).fetchone()
    token = secrets.token_urlsafe(18)
    con.execute("INSERT INTO agent_sessions(token_hash,agent_id,expires_at) VALUES(?,?,?)",
                (_sha(token), agent["id"], _later(SESSION_HOURS * 60)))
    con.execute("DELETE FROM agent_sessions WHERE expires_at<?", (transmit._now(),))
    con.commit()
    return token


def gateway_sender(url, key=""):
    """send(phone, text) that POSTs JSON {"to","text"} to the SMS gateway you set in KT_SMS_OUT_URL (with KT_SMS_OUT_KEY as
    a Bearer key if given). Returns False on failure: the person can ask again."""
    def send(phone, text):
        if not url:
            return False
        req = urllib.request.Request(url, json.dumps({"to": "+" + phone, "text": text}).encode(),
                                     {"Content-Type": "application/json", **({"Authorization": "Bearer " + key} if key else {})})
        try:
            urllib.request.urlopen(req, timeout=8).read()
            return True
        except Exception:
            return False
    return send


# --------------------------------------------------------------------------- call-centre
def agent_for_station(con, election, station_code, clerk_name):
    """The agent identity a clerk's entry is stored under: the station's own active agent if it has one, otherwise a
    call-centre agent for that station (created once, with a secret nobody holds). The clerk is named in the entry."""
    st = con.execute("SELECT id FROM regions WHERE election_id=? AND level='station' AND code=?", (election, (station_code or "").strip())).fetchone()
    if not st:
        raise core.DataError(f"no polling station with code '{station_code}'")
    q = """SELECT a.id, a.election_id, a.station_id, a.name AS agent_name, r.code AS scode, r.name AS sname,
        r.registered AS sreg, r.path AS spath FROM agents a JOIN regions r ON r.id=a.station_id
        WHERE a.station_id=? AND a.active=1 ORDER BY a.id LIMIT 1"""
    row = con.execute(q, (st["id"],)).fetchone()
    if not row:
        con.execute("INSERT INTO agents(election_id,station_id,token_hash,name,phone,active,created_at) VALUES(?,?,?,?,?,1,?)",
                    (election, st["id"], _sha(secrets.token_hex(16)), "call centre", "", transmit._now()))
        con.commit()
        row = con.execute(q, (st["id"],)).fetchone()
    return row
