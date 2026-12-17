"""Tests for live transmission: stations, agents, submissions, review, roll-up, audit chain, HTTP."""
import base64
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import core
import server
import transmit

CFG = core.load_config()
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 200


def setUpModule():
    pass


class Base(unittest.TestCase):
    """Two counties, one constituency and one ward each (the first ward has two stations), 2 candidates per seat."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.dir.name, "t.db")
        self.con = core.connect(self.db)
        core.init_db(self.con)
        con = self.con
        core.upsert_election(con, {"id": "t27", "name": "T", "year": 2027, "kind": "simulation", "status": "rehearsal"}, CFG["races"])
        root = core.ensure_root(con, "t27")
        self.ward = {}
        for k in (1, 2):
            c = core.add_region(con, "t27", "county", f"00{k}", f"County {k}", root, None)
            k_ = core.add_region(con, "t27", "constituency", f"00{k}", f"Const {k}", c, None)
            w = core.add_region(con, "t27", "ward", f"000{k}", f"Ward {k}", k_, 800 if k == 1 else 400)
            self.ward[k] = w
            for race, contest in (("governor", c), ("senator", c), ("woman_rep", c), ("mp", k_), ("mca", w)):
                for j in "AB":
                    con.execute("INSERT INTO candidates(election_id,race,contest_region_id,name,party) VALUES('t27',?,?,?,?)",
                                (race, contest, f"{race[:3]}-{k}{j}", "P1"))
        for j in "AB":
            con.execute("INSERT INTO candidates(election_id,race,contest_region_id,name,party) VALUES('t27','president',?,?,'P1')",
                        (root, f"Pres {j}"))
        con.commit()
        transmit.import_stations(con, "t27", [
            {"station_code": "S1", "station_name": "School one", "ward_code": "0001", "registered": "500"},
            {"station_code": "S2", "station_name": "School two", "ward_code": "0001", "registered": "300"},
            {"station_code": "S3", "station_name": "School three", "ward_code": "0002", "registered": "400"}])
        self.tokens = {c: t for c, _, _, t in transmit.issue_agents(con, "t27")}
        transmit.reset_rate()
        transmit.clear_cache()

    def tearDown(self):
        self.con.close()
        self.dir.cleanup()

    def agent(self, station="S1", token=None):
        return transmit.agent_for_token(self.con, token or self.tokens[station])

    def body(self, agent, idem, a=100, b=60, rejected=4, **kw):
        """Same numbers for every seat: first candidate gets a, second b."""
        f = transmit.form(self.con, agent)
        res = {r["code"]: {"votes": {str(r["candidates"][0]["id"]): a, str(r["candidates"][1]["id"]): b}, "rejected": rejected}
               for r in f["races"]}
        d = {"idem": idem, "results": res}
        d.update(kw)
        return d

    def send(self, station="S1", idem="idem-0001", **kw):
        ag = self.agent(station)
        return transmit.submit(self.con, ag, self.body(ag, idem, **kw))

    def total(self, race, region_id=None, cand_name=None):
        v = core.view(self.con, "t27", race, region_id)
        return {c["name"]: c["votes"] for c in v["candidates"]}


class TestFlow(Base):
    def test_clean_submission_counts_at_once_and_rolls_up(self):
        r = self.send("S1")
        self.assertEqual(r["status"], "accepted")
        self.assertEqual(self.total("president"), {"Pres A": 100, "Pres B": 60})
        self.send("S3", "idem-0003", a=10, b=5)
        self.assertEqual(self.total("president"), {"Pres A": 110, "Pres B": 65})                  # national = both counties
        self.assertEqual(self.total("mca", self.ward[1]), {"mca-1A": 100, "mca-1B": 60})           # ward 1 has only S1 so far
        live = transmit.live(self.con, "t27")
        self.assertEqual((live["stations_total"], live["reporting"], live["held"]), (3, 2, 0))

    def test_station_totals_add_across_stations(self):
        self.send("S1")
        self.send("S2", "idem-0002", a=50, b=30, rejected=1)
        self.assertEqual(self.total("mca", self.ward[1]), {"mca-1A": 150, "mca-1B": 90})
        v = core.view(self.con, "t27", "mca", self.ward[1])
        self.assertEqual(v["totals"]["valid"], 240)
        self.assertEqual(v["totals"]["rejected"], 5)

    def test_resend_is_not_counted_twice(self):
        a = self.send("S1", "idem-0001")
        b = self.send("S1", "idem-0001")                            # same key (a retry after a bad network)
        c = self.send("S1", "idem-0002")                            # new key, same numbers
        self.assertEqual((a["id"], b["id"], c["id"]), (a["id"],) * 3)
        self.assertTrue(b["duplicate"] and c["duplicate"])
        self.assertEqual(self.total("president"), {"Pres A": 100, "Pres B": 60})
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM submissions").fetchone()[0], 1)

    def test_malformed_is_refused_and_stores_nothing(self):
        ag = self.agent("S1")
        good = self.body(ag, "idem-0001")
        bad = []
        b = json.loads(json.dumps(good)); b["results"] = {}; bad.append(b)                                    # no seat at all
        b = json.loads(json.dumps(good)); b["results"]["dogcatcher"] = b["results"]["mp"]; bad.append(b)       # not a seat here
        b = json.loads(json.dumps(good)); b["results"]["mp"]["votes"].popitem(); bad.append(b)           # missing candidate
        b = json.loads(json.dumps(good)); b["results"]["mp"]["votes"][next(iter(b["results"]["mp"]["votes"]))] = "12x"; bad.append(b)
        b = json.loads(json.dumps(good)); b["results"]["mp"]["rejected"] = -1; bad.append(b)
        b = json.loads(json.dumps(good)); b["results"]["mp"]["votes"][next(iter(b["results"]["mp"]["votes"]))] = True; bad.append(b)
        b = json.loads(json.dumps(good)); b["results"]["nonsense"] = {"votes": {}, "rejected": 0}; bad.append(b)
        b = json.loads(json.dumps(good)); b["idem"] = "x"; bad.append(b)
        for b in bad:
            with self.assertRaises(core.DataError):
                transmit.submit(self.con, ag, b)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM submissions").fetchone()[0], 0)
        self.assertEqual(self.total("president"), {"Pres A": 0, "Pres B": 0})

    def test_agent_only_sees_their_own_ballot(self):
        f1, f3 = transmit.form(self.con, self.agent("S1")), transmit.form(self.con, self.agent("S3"))
        self.assertEqual(f1["station"]["county"], "County 1")
        self.assertEqual(f3["station"]["county"], "County 2")
        names = lambda f: {c["name"] for r in f["races"] if r["code"] == "governor" for c in r["candidates"]}
        self.assertEqual(names(f1), {"gov-1A", "gov-1B"})
        self.assertEqual(names(f3), {"gov-2A", "gov-2B"})
        with self.assertRaises(core.DataError):                    # a candidate from another county is not on this ballot
            ag = self.agent("S1")
            b = self.body(ag, "idem-0001")
            other = self.con.execute("SELECT id FROM candidates WHERE name='gov-2A'").fetchone()["id"]
            b["results"]["governor"]["votes"] = {str(other): 5, str(next(iter(b["results"]["governor"]["votes"]))): 5}
            transmit.submit(self.con, ag, b)


class TestHold(Base):
    def test_over_registered_is_held_not_counted_until_approved(self):
        r = self.send("S2", "idem-0002", a=250, b=100)             # 354 ballots, 300 registered
        self.assertEqual(r["status"], "held")
        self.assertTrue(any("registered" in x for x in r["reasons"]))
        self.assertEqual(self.total("president"), {"Pres A": 0, "Pres B": 0})
        self.assertEqual(transmit.live(self.con, "t27")["held"], 1)
        h = transmit.held(self.con, "t27")
        self.assertEqual((len(h), h[0]["station_code"]), (1, "S2"))
        transmit.review(self.con, r["id"], "approve", "rev")
        self.assertEqual(self.total("president"), {"Pres A": 250, "Pres B": 100})
        self.assertEqual(transmit.held(self.con, "t27"), [])

    def test_reviewer_can_reject(self):
        r = self.send("S2", "idem-0002", a=250, b=100)
        transmit.review(self.con, r["id"], "reject", "rev", "numbers do not match the photo")
        self.assertEqual(self.total("president"), {"Pres A": 0, "Pres B": 0})
        with self.assertRaises(core.DataError):                    # already decided
            transmit.review(self.con, r["id"], "approve", "rev")

    def test_other_hold_rules(self):
        self.assertEqual(self.send("S1", "i-high-turn", a=480, b=10)["status"], "held")             # 98% turnout
        self.assertEqual(self.send("S2", "i-rejected1", a=100, b=100, rejected=60)["status"], "held")  # many spoilt
        self.assertEqual(self.send("S3", "i-landslide", a=395, b=1, rejected=0)["status"], "held")  # one candidate has it all, high turnout too

    def test_second_agent_confirming_settles_a_hold(self):
        first = self.send("S2", "idem-0002", a=250, b=100)
        self.assertEqual(first["status"], "held")
        tok = transmit.issue_agents(self.con, "t27", [{"station_code": "S2", "name": "Party agent"}])[0][3]
        ag2 = transmit.agent_for_token(self.con, tok)
        second = transmit.submit(self.con, ag2, self.body(ag2, "other-0001", a=250, b=100))
        self.assertEqual(second["status"], "accepted")
        self.assertEqual(self.total("president"), {"Pres A": 250, "Pres B": 100})
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM submissions WHERE status='held'").fetchone()[0], 0)

    def test_changed_numbers_replace_not_add(self):
        self.send("S1", "idem-0001", a=100, b=60)
        r = self.send("S1", "idem-0002", a=90, b=70)
        self.assertEqual(r["status"], "held")                       # a change after counting needs a reviewer
        self.assertEqual(self.total("president"), {"Pres A": 100, "Pres B": 60})
        transmit.review(self.con, r["id"], "approve", "rev")
        self.assertEqual(self.total("president"), {"Pres A": 90, "Pres B": 70})   # replaced, not 190/130
        st = [x["status"] for x in self.con.execute("SELECT status FROM submissions ORDER BY id")]
        self.assertEqual(st, ["superseded", "accepted"])


class TestSecurityAndAudit(Base):
    def test_wrong_token(self):
        for t in ("", "nope", "x" * 200):
            with self.assertRaises(transmit.AuthError):
                transmit.agent_for_token(self.con, t)

    def test_deactivated_agent_cannot_send(self):
        self.con.execute("UPDATE agents SET active=0"); self.con.commit()
        with self.assertRaises(transmit.AuthError):
            self.agent("S1")

    def test_tokens_are_stored_hashed(self):
        tok = self.tokens["S1"]
        dump = " ".join(str(tuple(r)) for r in self.con.execute("SELECT * FROM agents"))
        self.assertNotIn(tok, dump)

    def test_rate_limit(self):
        old = transmit.RATE_MAX
        transmit.RATE_MAX = 3
        try:
            for _ in range(3):
                transmit.check_rate(7)
            with self.assertRaises(transmit.RateError):
                transmit.check_rate(7)
        finally:
            transmit.RATE_MAX = old

    def test_hash_chain_detects_tampering(self):
        self.send("S1", "idem-0001"); self.send("S3", "idem-0003")
        self.assertTrue(transmit.verify_submissions(self.con)[0])
        self.con.execute("UPDATE submissions SET payload=replace(payload,'100','900') WHERE id=1"); self.con.commit()
        ok, msg = transmit.verify_submissions(self.con)
        self.assertFalse(ok)
        self.assertIn("submission 1", msg)

    def test_events_log_every_change(self):
        r = self.send("S2", "idem-0002", a=250, b=100)
        transmit.review(self.con, r["id"], "approve", "rev")
        ev = [x["event"] for x in self.con.execute("SELECT event FROM tx_events ORDER BY id")]
        self.assertEqual(ev, ["received", "held", "accepted"])

    def test_photo_rules(self):
        d = self.dir.name
        sha, rel = transmit.save_photo(d, "t27", base64.b64encode(JPEG).decode())
        self.assertTrue(os.path.isfile(os.path.join(d, rel)))
        for bad in (base64.b64encode(b"GIF89a" + b"0" * 50).decode(), "not base64!!", base64.b64encode(b"\xff\xd8\xff" + b"0" * (transmit.MAX_PHOTO + 1)).decode()):
            with self.assertRaises(core.DataError):
                transmit.save_photo(d, "t27", bad)
        ag = self.agent("S1")
        r = transmit.submit(self.con, ag, self.body(ag, "idem-0001"), (sha, rel))
        self.assertNotIn("no photo of the signed form was attached", r["reasons"])
        self.assertEqual(transmit.read_photo(self.con, d, r["id"]), JPEG)

    def test_station_import_is_all_or_nothing(self):
        before = self.con.execute("SELECT COUNT(*) FROM regions WHERE level='station'").fetchone()[0]
        for rows in ([{"station_code": "N1", "station_name": "x", "ward_code": "0001", "registered": "10"},
                      {"station_code": "N2", "station_name": "y", "ward_code": "9999", "registered": "10"}],
                     [{"station_code": "D1", "station_name": "x", "ward_code": "0001", "registered": "10"},
                      {"station_code": "D1", "station_name": "y", "ward_code": "0001", "registered": "10"}],
                     [{"station_code": "N3", "station_name": "x", "ward_code": "0001", "registered": "ten"}]):
            with self.assertRaises(core.DataError):
                transmit.import_stations(self.con, "t27", rows)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM regions WHERE level='station'").fetchone()[0], before)


class TestHTTP(Base):
    def setUp(self):
        super().setUp()
        self.srv = server.serve_in_thread(self.db, CFG, admin_token="admin-secret-token", photo_dir=os.path.join(self.dir.name, "up"))
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None, token=None):
        req = urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if r.headers["Content-Type"].startswith("application/json") else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def test_agent_round_trip_updates_public_views(self):
        tok = self.tokens["S1"]
        code, form = self.call("GET", "/api/agent/form", token=tok)
        self.assertEqual((code, form["station"]["code"]), (200, "S1"))
        res = {r["code"]: {"votes": {str(c["id"]): 50 + i for i, c in enumerate(r["candidates"])}, "rejected": 2} for r in form["races"]}
        code, out = self.call("POST", "/api/agent/submit", {"idem": "http-0001", "results": res,
                                                         "photo": base64.b64encode(JPEG).decode()}, tok)
        self.assertEqual((code, out["status"]), (200, "accepted"))
        code, live = self.call("GET", "/api/live?election=t27")
        self.assertEqual((live["reporting"], live["stations_total"]), (1, 3))
        v = self.call("GET", "/api/view?election=t27&race=president")[1]
        self.assertEqual([c["votes"] for c in v["candidates"]], [51, 50])

    def test_http_errors(self):
        self.assertEqual(self.call("GET", "/api/agent/form", token="wrong")[0], 401)
        self.assertEqual(self.call("POST", "/api/agent/submit", {"idem": "http-0001", "results": {}}, "wrong")[0], 401)
        code, out = self.call("POST", "/api/agent/submit", {"idem": "http-0001", "results": {}}, self.tokens["S1"])
        self.assertEqual(code, 422)
        self.assertIn("at least one seat", out["error"])
        self.assertEqual(self.call("GET", "/api/admin/held?election=t27")[0], 401)

    def test_reviewer_endpoints(self):
        tok = self.tokens["S2"]
        form = self.call("GET", "/api/agent/form", token=tok)[1]
        res = {r["code"]: {"votes": {str(c["id"]): 250 if i == 0 else 100 for i, c in enumerate(r["candidates"])}, "rejected": 4}
               for r in form["races"]}
        out = self.call("POST", "/api/agent/submit", {"idem": "http-0002", "results": res, "photo": base64.b64encode(JPEG).decode()}, tok)[1]
        self.assertEqual(out["status"], "held")
        held = self.call("GET", "/api/admin/held?election=t27", token="admin-secret-token")[1]
        self.assertEqual(len(held), 1)
        self.assertEqual(self.call("GET", f"/api/admin/photo?id={held[0]['id']}", token="admin-secret-token")[1], JPEG)
        self.assertEqual(self.call("POST", "/api/admin/review", {"id": held[0]["id"], "decision": "approve", "reviewer": "Jane W", "photo_checked": True}, "admin-secret-token")[0], 200)
        v = self.call("GET", "/api/view?election=t27&race=president")[1]
        self.assertEqual([c["votes"] for c in v["candidates"]], [250, 100])


if __name__ == "__main__":
    unittest.main()
