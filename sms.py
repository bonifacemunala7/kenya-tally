"""Results by text message, for stations with no data signal.

The agent texts one short message; a gateway (Africa's Talking, Twilio, a local aggregator, a modem) POSTs it to /api/sms.

    KT P=120,90,5,3 G=88,70,12,4 S=... W=... M=... C=...

Each seat is a letter, then the votes for the candidates IN BALLOT ORDER, then the rejected ballots as the last number.
`KT LIST` replies with the ballot order for the sender's station. A station code may follow KT (`KT 0001-001 P=...`);
it is required only when one phone number is registered to more than one station.

The sender is recognised by the phone number registered to the agent (see `manage.py agents --roster`). A phone number is a
weaker proof than the agent's secret code (numbers can be spoofed or SIM-swapped), so SMS entries are flagged `sms` and carry
no photo; treat them as a fallback and let the second-agent and reviewer checks do their work.
"""
import hashlib
import json
import re

import core
import transmit

LETTERS = {"president": "P", "governor": "G", "senator": "S", "woman_rep": "W", "mp": "M", "mca": "C"}
GROUP = re.compile(r"\b([A-Z])\s*[=:]\s*(\d+(?:\s*,\s*\d+)*)")
HELP = "KT <seat>=<votes in ballot order>,<rejected> e.g. KT P=120,90,5,3 G=88,70,12,4. Send KT LIST for the order."


def letters(races):
    out = {}
    for code, _name, _c in races:
        out[LETTERS.get(code, code[:1].upper())] = code
    return out


def order_text(races):
    """The ballot order for the SMS card and for `KT LIST`."""
    lm = {v: k for k, v in letters(races).items()}
    return [f"{lm[code]}={name}: " + ", ".join(f"{i}) {c['name']}{' (' + c['party'] + ')' if c['party'] else ''}" for i, c in enumerate(cands, 1))
            + f", then rejected" for code, name, cands in races if cands]


def sms_card(races):
    """What the agent page shows: the ballot order, and an example with the right number of slots."""
    lm = {v: k for k, v in letters(races).items()}
    example = " ".join(f"{lm[code]}=" + ",".join(["0"] * (len(cands) + 1)) for code, _n, cands in races if cands)
    return {"order": order_text(races), "example": "KT " + example}


def _agents_for_phone(con, phone, station):
    q = """SELECT a.id, a.election_id, a.station_id, a.name AS agent_name, r.code AS scode, r.name AS sname,
           r.registered AS sreg, r.path AS spath FROM agents a JOIN regions r ON r.id=a.station_id
           WHERE a.phone=? AND a.active=1"""
    rows = con.execute(q, (phone,)).fetchall()
    if station:
        rows = [r for r in rows if r["scode"].upper() == station.upper()]
    return rows


def parse(text, races):
    """-> (station_code or None, command or None, {race_code: {"votes": [..], "rejected": n}}). Raises DataError with a reply."""
    t = re.sub(r"\s+", " ", (text or "").strip().upper())
    if not t.startswith("KT"):
        raise core.DataError("Start with KT. " + HELP)
    body = t[2:].strip()
    if body in ("LIST", "ORDER", "HELP", ""):
        return None, body or "HELP", {}
    lm = letters(races)
    cands = {c: cl for c, _n, cl in races}
    first = body.split(" ", 1)[0]
    station = first if not re.search(r"[=:]", first) else None
    seats = {}
    for m in GROUP.finditer(body):
        letter = m.group(1)
        if letter not in lm:
            raise core.DataError(f"'{letter}' is not a seat here. Seats: " + ", ".join(sorted(lm)))
        if lm[letter] in seats:
            raise core.DataError(f"{letter} appears twice")
        nums = [int(x) for x in re.split(r"\s*,\s*", m.group(2))]
        want = len(cands[lm[letter]]) + 1
        if len(nums) != want:
            raise core.DataError(f"{letter}: send {want - 1} candidate counts then the rejected count ({want} numbers); you sent {len(nums)}. Send KT LIST for the order.")
        seats[lm[letter]] = {"votes": nums[:-1], "rejected": nums[-1]}
    leftover = GROUP.sub("", body).replace(station or "", "", 1).strip()
    if leftover:
        raise core.DataError(f"Could not read '{leftover[:30]}'. " + HELP)
    return station, None, seats


def _log(con, phone, agent, election, text, outcome, reply):
    con.execute("INSERT INTO sms_log(ts,phone,agent_id,election_id,body,outcome,reply) VALUES(?,?,?,?,?,?,?)",
                (transmit._now(), phone, agent["id"] if agent else None, election, (text or "")[:500], outcome, reply[:500]))
    con.commit()


def handle(con, sender, text, msg_id=""):
    """Process one text. Call with the write lock held. Returns the reply to send back; never raises for bad input."""
    phone = transmit.norm_phone(sender)
    agent = None
    try:
        if not phone:
            raise core.DataError("Unknown sender.")
        t = re.sub(r"\s+", " ", (text or "").strip().upper())
        m = re.match(r"KT\s+([^\s=:]+)(?:\s|$)", t)
        hint = m.group(1) if m and m.group(1) not in ("LIST", "ORDER", "HELP") else None
        rows = _agents_for_phone(con, phone, hint)
        if not rows and hint:
            rows = _agents_for_phone(con, phone, None)             # the first word was not a station code after all
            hint = None
        if not rows:
            raise core.DataError("This number is not registered to a polling station. Use the web form or ask your coordinator.")
        if len(rows) > 1:
            raise core.DataError("This number covers more than one station: send the station code after KT, e.g. KT " + rows[0]["scode"] + " P=...")
        agent = rows[0]
        races = transmit._station_races(con, agent)
        station, cmd, seats = parse(text, races)
        if cmd in ("LIST", "ORDER"):
            reply = f"{agent['scode']} {agent['sname']}. " + " | ".join(order_text(races))
            _log(con, phone, agent, agent["election_id"], text, "list", reply)
            return reply
        if cmd:
            _log(con, phone, agent, agent["election_id"], text, "help", HELP)
            return HELP
        if station and station.upper() != agent["scode"].upper():
            raise core.DataError(f"This number is registered to {agent['scode']}, not {station}.")
        transmit.check_rate(agent["id"])
        results = {}
        for code, _n, cl in races:
            if not cl:
                continue
            if code not in seats:
                raise core.DataError("Missing seat " + next(k for k, v in letters(races).items() if v == code) + ". " + HELP)
            results[code] = {"votes": {str(c["id"]): v for c, v in zip(cl, seats[code]["votes"])}, "rejected": seats[code]["rejected"]}
        norm = re.sub(r"\s+", " ", text.strip().upper())
        idem = "sms-" + hashlib.sha256((phone + "|" + norm).encode()).hexdigest()[:24]
        res = transmit.submit(con, agent, {"idem": idem, "results": results, "via": "sms"}, None)
        lm = {v: k for k, v in letters(races).items()}
        sums = " ".join(f"{lm[c]}:{sum(r['votes'].values()) + r['rejected']}" for c, r in results.items())
        reg = f" of {agent['sreg']} registered" if agent["sreg"] else ""
        if res["status"] == "accepted":
            reply = f"OK #{res['id']} {agent['scode']} counted{' (already received)' if res['duplicate'] else ''}. Ballots per seat {sums}{reg}."
        else:
            reply = f"Received #{res['id']} {agent['scode']}, held for a reviewer: " + "; ".join(res["reasons"][:2])[:200]
        _log(con, phone, agent, agent["election_id"], text, res["status"], reply)
        return reply
    except transmit.RateError as e:
        reply = str(e)
        _log(con, phone, agent, agent["election_id"] if agent else None, text, "rate_limited", reply)
        return reply
    except core.DataError as e:
        reply = str(e)
        _log(con, phone, agent, agent["election_id"] if agent else None, text, "refused", reply)
        return reply
