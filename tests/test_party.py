"""Tests for the party (parallel tally) tools: close-contest stations, SMS, official-form comparison, command-centre views,
scoped logins, the private-tally gate, evidence pack, reviewer rules, erasing personal details."""
import base64
import csv
import hashlib
import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import core
import party
import server
import sms
import transmit
from test_transmit import Base, CFG, JPEG


def agent_of(con, token):
    return transmit.agent_for_token(con, token)


def clean(con, agent, valid_a=60, valid_b=30, rej=2, idem="xx-00001", photo=None):
    races = transmit._station_races(con, agent)
    res = {c: {"votes": {str(cl[0]["id"]): valid_a, str(cl[1]["id"]): valid_b}, "rejected": rej} for c, _n, cl in races}
    return transmit.submit(con, agent, {"idem": idem, "results": res}, photo)


class TestPhone(unittest.TestCase):
    def test_norm(self):
        for raw in ("0712 345 678", "+254712345678", "254712345678", "712345678"):
            self.assertEqual(transmit.norm_phone(raw), "254712345678")
        self.assertEqual(transmit.norm_phone("12"), "")
        self.assertEqual(transmit.norm_phone(""), "")


class TestWatch(Base):
    def test_critical_station_needs_second_agent(self):
        reg, n = party.watch_region(self.con, "t27", "county:001", "close")
        self.assertEqual(n, 2)                                      # S1 and S2 are under county 1
        out = clean(self.con, agent_of(self.con, self.tokens["S1"]))
        self.assertEqual(out["status"], "held")
        self.assertTrue(any("close-contest" in r for r in out["reasons"]))
        second = {c: t for c, _, _, t in transmit.issue_agents(self.con, "t27", [{"station_code": "S1", "name": "Second"}])}["S1"]
        out2 = clean(self.con, agent_of(self.con, second), idem="yy-00001")
        self.assertEqual(out2["status"], "accepted")                # a second agent with the same numbers settles it
        self.assertEqual(self.con.execute("SELECT status FROM submissions WHERE id=?", (out["id"],)).fetchone()[0], "accepted")

    def test_other_station_unaffected_and_unwatch(self):
        party.watch_region(self.con, "t27", "county:001")
        self.assertEqual(clean(self.con, agent_of(self.con, self.tokens["S3"]))["status"], "accepted")
        party.unwatch_region(self.con, "t27", "county:001")
        self.assertEqual(clean(self.con, agent_of(self.con, self.tokens["S1"]))["status"], "accepted")

    def test_ambiguous_code_is_explained(self):
        with self.assertRaises(core.DataError) as cm:
            party.find_region(self.con, "t27", "001")                # county 001 and constituency 001
        self.assertIn("level:code", str(cm.exception))


class TestSms(Base):
    def setUp(self):
        super().setUp()
        transmit.issue_agents(self.con, "t27", [{"station_code": "S3", "name": "Sam", "phone": "0722 111 222"}])
        self.rows = self.con.execute("SELECT 1").fetchall()

    def text(self, body, phone="+254722111222"):
        return sms.handle(self.con, phone, body)

    def test_list_and_submit(self):
        r = self.text("kt list")
        self.assertIn("P=President", r)
        self.assertIn("Pres A", r)
        msg = "KT P=50,40,2 G=50,40,2 S=50,40,2 W=50,40,2 M=50,40,2 C=50,40,2"
        r = self.text(msg)
        self.assertTrue(r.startswith("OK #"), r)
        self.assertIn("of 400 registered", r)
        v = core.view(self.con, "t27", "president")
        self.assertEqual([c["votes"] for c in v["candidates"]], [50, 40])
        again = self.text(msg)
        self.assertIn("already received", again)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM submissions").fetchone()[0], 1)
        flagged = json.loads(self.con.execute("SELECT reasons FROM submissions").fetchone()[0])
        self.assertTrue(any(x["code"] == "sms" for x in flagged))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM sms_log").fetchone()[0], 3)

    def test_seat_by_seat_in_order(self):
        r = self.text("KT P=50,40,2")
        self.assertTrue(r.startswith("OK #"), r)
        self.assertIn("Still to send: G S W M C", r)
        self.assertEqual([c["votes"] for c in core.view(self.con, "t27", "president")["candidates"]], [50, 40])
        r = self.text("KT G=50,40,2")
        self.assertIn("Still to send: S W M C", r)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM submissions WHERE status='accepted'").fetchone()[0], 2)
        flagged = [json.loads(x[0]) for x in self.con.execute("SELECT reasons FROM submissions")]
        self.assertFalse(any(y["code"] == "out_of_order" for f in flagged for y in f))

    def test_station_code_form_and_lowercase(self):
        r = self.text("kt s3 p=50,40,2 g=50,40,2 s=50,40,2 w=50,40,2 m=50,40,2 c=50,40,2")
        self.assertTrue(r.startswith("OK #"), r)

    def test_refusals_store_nothing(self):
        for body, want in (("hello", "Start with KT"),
                           ("KT P=50,40", "send 2 candidate counts"),
                           ("KT Z=1,2,3", "not a seat"),
                           ("KT S1X P=1,1,0 G=1,1,0 S=1,1,0 W=1,1,0 M=1,1,0 C=1,1,0", "registered to S3")):
            self.assertIn(want, self.text(body), body)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM submissions").fetchone()[0], 0)
        self.assertIn("not registered", sms.handle(self.con, "0700000000", "KT LIST"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)

    def test_odd_numbers_are_held_not_counted(self):
        r = self.text("KT P=300,90,50 G=300,90,50 S=300,90,50 W=300,90,50 M=300,90,50 C=300,90,50")   # 440 ballots, 400 registered
        self.assertTrue(r.startswith("Received"), r)
        self.assertIn("held", r)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)

    def test_two_stations_one_phone_needs_the_code(self):
        transmit.issue_agents(self.con, "t27", [{"station_code": "S2", "name": "Sam", "phone": "0722111222"}])
        self.assertIn("more than one station", self.text("KT P=1,1,0 G=1,1,0 S=1,1,0 W=1,1,0 M=1,1,0 C=1,1,0"))
        r = self.text("KT S2 P=50,40,2 G=50,40,2 S=50,40,2 W=50,40,2 M=50,40,2 C=50,40,2")
        self.assertTrue(r.startswith("OK"), r)

    def test_bad_roster_phone(self):
        with self.assertRaises(core.DataError):
            transmit.issue_agents(self.con, "t27", [{"station_code": "S1", "name": "X", "phone": "abc"}])


class TestOfficial(Base):
    def rows(self, a=60, b=30, rej=2):
        return [{"station_code": "S1", "race": "president", "candidate": "Pres A", "votes": str(a)},
                {"station_code": "S1", "race": "president", "candidate": "Pres B", "votes": str(b)},
                {"station_code": "S1", "race": "president", "candidate": "REJECTED", "votes": str(rej)}]

    def test_match_and_differ(self):
        clean(self.con, agent_of(self.con, self.tokens["S1"]))
        self.assertEqual(party.import_official(self.con, "t27", self.rows(), "IEBC Form 34A"), 1)
        c = party.compare(self.con, "t27")
        self.assertEqual((c["compared"], c["match"], c["differ"]), (1, 1, 0))
        party.import_official(self.con, "t27", self.rows(a=61), "IEBC Form 34A")
        c = party.compare(self.con, "t27")
        self.assertEqual(c["differ"], 1)
        d = c["items"][0]["diffs"][0]
        self.assertEqual((d["ours"], d["official"], d["race"]), (60, 61, "president"))
        self.assertIn("Pres A", d["what"])

    def test_bad_import_stores_nothing(self):
        bad = self.rows() + [{"station_code": "S1", "race": "president", "candidate": "Nobody", "votes": "5"}]
        with self.assertRaises(core.DataError) as cm:
            party.import_official(self.con, "t27", bad, "x")
        self.assertIn("nothing was stored", str(cm.exception))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM official_forms").fetchone()[0], 0)
        with self.assertRaises(core.DataError):
            party.import_official(self.con, "t27", self.rows()[:1], "x")          # form must list every candidate
        with self.assertRaises(core.DataError):
            party.import_official(self.con, "t27", self.rows(), "")               # source is required
        with self.assertRaises(core.DataError):
            party.import_official(self.con, "t27", [dict(self.rows()[0], votes="-4")], "x")

    def test_official_without_ours_is_counted_separately(self):
        party.import_official(self.con, "t27", self.rows(), "x")
        c = party.compare(self.con, "t27")
        self.assertEqual((c["compared"], c["official_not_yet_ours"]), (0, 1))


class TestCommand(Base):
    def test_silent_lists_agent_to_chase(self):
        transmit.issue_agents(self.con, "t27", [{"station_code": "S3", "name": "Sam", "phone": "0722 111 222"}])
        clean(self.con, agent_of(self.con, self.tokens["S1"]))
        d = party.silent(self.con, "t27")
        self.assertEqual((d["stations"], d["silent"]), (3, 2))
        s3 = next(r for r in d["list"] if r["station_code"] == "S3")
        self.assertEqual((s3["agent"], s3["phone"], s3["county"]), ("Sam", "254722111222", "County 2"))
        self.assertNotIn("S1", [r["station_code"] for r in d["list"]])
        rows = list(csv.DictReader(io.StringIO(party.silent_csv(self.con, "t27"))))
        self.assertEqual({r["station_code"] for r in rows}, {"S2", "S3"})
        c1 = party.silent(self.con, "t27", county=self.con.execute("SELECT id FROM regions WHERE level='county' AND code='002'").fetchone()[0])
        self.assertEqual([r["station_code"] for r in c1["list"]], ["S3"])

    def test_scope_limits_the_view(self):
        d = party.silent(self.con, "t27", scope=party.find_region(self.con, "t27", "county:002")["path"])
        self.assertEqual(d["stations"], 1)

    def test_alerts_flag_landslide_and_high_turnout(self):
        clean(self.con, agent_of(self.con, self.tokens["S1"]), valid_a=196, valid_b=4, rej=0)       # 98% for one, below the hold rule
        a = party.alerts(self.con, "t27", "", "P1")
        kinds = {i["kind"] for i in a["items"]}
        self.assertIn("landslide", kinds)
        self.assertEqual(a["race"], "President")

    def test_standing_and_estimate(self):
        clean(self.con, agent_of(self.con, self.tokens["S1"]))
        clean(self.con, agent_of(self.con, self.tokens["S3"]), valid_a=10, valid_b=20, idem="s3-00001")
        d = party.standing(self.con, "t27", "P1")
        pres = next(s for s in d["seats"] if s["race"] == "President")
        self.assertEqual((pres["party_votes"], pres["valid_counted"], pres["rank"]), (120, 120, 1))
        self.assertIn("not a result", d["estimate"]["note"])
        with self.assertRaises(core.DataError):
            party.standing(self.con, "t27", "")

    def test_estimate_withheld_when_little_is_counted(self):
        d = party.standing(self.con, "t27", "P1")
        self.assertIsNone(d["estimate"]["share"])


class TestViewers(Base):
    def test_tokens_are_hashed_and_scoped(self):
        tok = party.issue_viewer(self.con, "t27", "Jane", "coordinator", "county:001")
        raw = " ".join(str(tuple(r)) for r in self.con.execute("SELECT * FROM viewers"))
        self.assertNotIn(tok, raw)
        v = party.viewer_for_token(self.con, tok)
        self.assertEqual((v["role"], v["name"]), ("coordinator", "Jane"))
        self.assertIsNone(party.viewer_for_token(self.con, "nope"))
        with self.assertRaises(core.DataError):
            party.issue_viewer(self.con, "t27", "Joe", "coordinator")     # a coordinator needs an area
        with self.assertRaises(core.DataError):
            party.issue_viewer(self.con, "t27", "", "viewer")


class TestReviewerRules(Base):
    def held_with_photo(self):
        photo = transmit.save_photo(self.dir.name, "t27", base64.b64encode(JPEG).decode())
        out = clean(self.con, agent_of(self.con, self.tokens["S1"]), valid_a=400, valid_b=200, rej=1, photo=photo)   # 601 ballots, 500 registered
        self.assertEqual(out["status"], "held", out)
        return out["id"]

    def test_photo_must_be_checked_before_approving(self):
        sid = self.held_with_photo()
        with self.assertRaises(core.DataError):
            transmit.review(self.con, sid, "approve", "reviewer: Jane", "", photo_checked=False)
        transmit.review(self.con, sid, "approve", "reviewer: Jane", "ok", photo_checked=True)
        ev = self.con.execute("SELECT actor, note FROM tx_events WHERE submission_id=? AND event='accepted'", (sid,)).fetchone()
        self.assertEqual(ev["actor"], "reviewer: Jane")
        self.assertIn("checked against the photo", ev["note"])

    def test_rejecting_needs_no_photo_check(self):
        sid = self.held_with_photo()
        self.assertEqual(transmit.review(self.con, sid, "reject", "reviewer: Jane", "bad", photo_checked=False)["status"], "rejected")


class TestPack(Base):
    def test_dispute_pack(self):
        transmit.issue_agents(self.con, "t27", [{"station_code": "S2", "name": "Pat", "phone": "0733 444 555"}])
        up = os.path.join(self.dir.name, "up")
        photo = transmit.save_photo(up, "t27", base64.b64encode(JPEG).decode())
        clean(self.con, agent_of(self.con, self.tokens["S1"]), photo=photo)
        out = os.path.join(self.dir.name, "pack.zip")
        info = party.dispute_pack(self.con, "t27", "county:001", out, up)
        self.assertEqual((info["submissions"], info["photos"], info["chain_ok"]), (1, 1, True))
        z = zipfile.ZipFile(out)
        names = z.namelist()
        for n in ("README.txt", "manifest.sha256", "submissions.csv", "counted_numbers.csv", "audit_events.csv", "official_comparison.csv"):
            self.assertIn(n, names)
        self.assertTrue(any(n.startswith("photos/S1_") for n in names))
        manifest = dict(reversed(l.split("  ", 1)) for l in z.read("manifest.sha256").decode().splitlines())
        for n, h in manifest.items():
            self.assertEqual(hashlib.sha256(z.read(n)).hexdigest(), h, n)
        self.assertIn("NOT an official result", z.read("README.txt").decode())
        for n in names:
            if not n.endswith(".jpg"):
                self.assertNotIn(b"254733444555", z.read(n))
        self.assertIn(b"Pres A", z.read("counted_numbers.csv"))

    def test_other_county_not_included(self):
        clean(self.con, agent_of(self.con, self.tokens["S3"]))
        out = os.path.join(self.dir.name, "pack.zip")
        self.assertEqual(party.dispute_pack(self.con, "t27", "county:001", out, self.dir.name)["submissions"], 0)


class TestWipe(Base):
    def test_wipe_personal(self):
        transmit.issue_agents(self.con, "t27", [{"station_code": "S3", "name": "Sam", "phone": "0722 111 222"}])
        sms.handle(self.con, "0722111222", "KT LIST")
        a, s = party.wipe_personal(self.con, "t27")
        self.assertGreaterEqual(a, 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM agents WHERE name!='' OR phone!=''").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM sms_log WHERE phone!='(erased)'").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM agents WHERE active=1").fetchone()[0], 4)   # logins still work


class TestPartyHTTP(Base):
    def setUp(self):
        super().setUp()
        transmit.issue_agents(self.con, "t27", [{"station_code": "S3", "name": "Sam", "phone": "0722 111 222"}])
        self.viewer = party.issue_viewer(self.con, "t27", "Vic", "viewer")
        self.coord = party.issue_viewer(self.con, "t27", "Cora", "coordinator", "county:001")
        self.srv = server.serve_in_thread(self.db, CFG, admin_token="admin-secret-token", photo_dir=os.path.join(self.dir.name, "up"),
                                          party_name="Linda Mwananchi Movement", party_code="P1", sms_secret="gw-secret", sms_number="22222")
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None, token=None, headers=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, method=method, data=data,
                                     headers={"Content-Type": ctype, **({"Authorization": "Bearer " + token} if token else {}), **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                b = r.read()
                return r.status, (json.loads(b) if r.headers["Content-Type"].startswith("application/json") else b)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def test_private_tally_gate(self):
        self.assertEqual(self.call("GET", "/api/config")[1]["party"]["name"], "Linda Mwananchi Movement")
        self.assertEqual(self.call("GET", "/api/health")[0], 200)
        for path in ("/api/summary?election=t27", "/api/live?election=t27", "/api/elections", "/api/view?election=t27&race=president"):
            self.assertEqual(self.call("GET", path)[0], 401, path)
            self.assertEqual(self.call("GET", path, token="wrong")[0], 401, path)
            self.assertEqual(self.call("GET", path, token=self.viewer)[0], 200, path)
            self.assertEqual(self.call("GET", path, token="admin-secret-token")[0], 200, path)
            self.assertEqual(self.call("GET", path, token=self.coord)[0], 403, path)        # coordinators: command centre only

    def test_agents_still_work_when_private(self):
        self.assertEqual(self.call("GET", "/api/agent/form", token=self.tokens["S1"])[0], 200)

    def test_viewer_for_other_election_refused(self):
        self.con.execute("UPDATE viewers SET election_id='other' WHERE name='Vic'"); self.con.commit()
        self.assertEqual(self.call("GET", "/api/summary?election=t27", token=self.viewer)[0], 403)

    def test_command_scope_for_coordinator(self):
        c, d = self.call("GET", "/api/command/silent?election=t27", token=self.coord)
        self.assertEqual((c, d["stations"]), (200, 2))                  # county 1 only
        c, d = self.call("GET", "/api/command/silent?election=t27", token=self.viewer)
        self.assertEqual(d["stations"], 3)
        self.assertEqual(self.call("GET", "/api/command/silent?election=t27&region=county:002", token=self.coord)[0], 403)
        self.assertEqual(self.call("GET", "/api/command/silent?election=t27&region=county:001", token=self.coord)[0], 200)
        self.assertEqual(self.call("GET", "/api/command/standing?election=t27", token=self.coord)[0], 403)
        self.assertEqual(self.call("GET", "/api/command/standing?election=t27", token=self.viewer)[0], 200)
        self.assertEqual(self.call("GET", "/api/command/silent?election=t27")[0], 401)
        for name in ("alerts", "compare"):
            self.assertEqual(self.call("GET", f"/api/command/{name}?election=t27", token=self.coord)[0], 200, name)
        c, csv_ = self.call("GET", "/api/command/silent.csv?election=t27", token=self.coord)
        self.assertEqual(c, 200)
        self.assertIn(b"S1", csv_)
        self.assertNotIn(b"S3", csv_)

    def test_sms_endpoint(self):
        body = "from=%2B254722111222&text=" + urllib.parse.quote("KT LIST")
        ctype = "application/x-www-form-urlencoded"
        self.assertEqual(self.call("POST", "/api/sms", raw=body.encode(), ctype=ctype)[0], 401)
        self.assertEqual(self.call("POST", "/api/sms", raw=body.encode(), ctype=ctype, headers={"X-Gateway-Secret": "bad"})[0], 401)
        c, d = self.call("POST", "/api/sms", raw=body.encode(), ctype=ctype, headers={"X-Gateway-Secret": "gw-secret"})
        self.assertEqual(c, 200)
        self.assertIn("Pres A", d["reply"])
        text = "KT P=50,40,2 G=50,40,2 S=50,40,2 W=50,40,2 M=50,40,2 C=50,40,2"
        c, d = self.call("POST", "/api/sms?secret=gw-secret", {"from": "0722111222", "text": text})
        self.assertTrue(d["reply"].startswith("OK #"), d)
        c, v = self.call("GET", "/api/view?election=t27&race=president", token=self.viewer)
        self.assertEqual([x["votes"] for x in v["candidates"]], [50, 40])

    def test_agent_form_has_sms_card_and_kind(self):
        d = self.call("GET", "/api/agent/form", token=self.tokens["S1"])[1]
        self.assertEqual(d["kind"], "simulation")
        self.assertEqual((d["sms"]["enabled"], d["sms"]["number"]), (True, "22222"))
        self.assertTrue(d["sms"]["example"].startswith("KT P=0,0,0"))

    def test_recent_route_is_admin_only(self):
        self.assertEqual(self.call("GET", "/api/admin/recent?election=t27")[0], 401)
        self.assertEqual(self.call("GET", "/api/admin/recent?election=t27", token=self.viewer)[0], 401)
        c, d = self.call("GET", "/api/admin/recent?election=t27&status=accepted", token="admin-secret-token")
        self.assertEqual((c, d["items"]), (200, []))
        self.assertEqual(self.call("GET", "/api/admin/recent?election=t27&status=zzz", token="admin-secret-token")[0], 400)

    def test_reviewer_must_give_name(self):
        photo = base64.b64encode(JPEG).decode()
        res = {r["code"]: {"votes": {str(c["id"]): v for c, v in zip(r["candidates"], (400, 200))}, "rejected": 1}
               for r in self.call("GET", "/api/agent/form", token=self.tokens["S1"])[1]["races"]}
        out = self.call("POST", "/api/agent/submit", {"idem": "rv-00001", "results": res, "photo": photo}, self.tokens["S1"])[1]
        self.assertEqual(out.get("status"), "held", out)
        adm = "admin-secret-token"
        self.assertEqual(self.call("POST", "/api/admin/review", {"id": out["id"], "decision": "approve", "photo_checked": True}, adm)[0], 400)
        c, d = self.call("POST", "/api/admin/review", {"id": out["id"], "decision": "approve", "reviewer": "Jane W"}, adm)
        self.assertEqual(c, 400)
        self.assertIn("photo", d["error"])
        self.assertEqual(self.call("POST", "/api/admin/review", {"id": out["id"], "decision": "approve", "reviewer": "Jane W", "photo_checked": True}, adm)[0], 200)


class TestOpenTestMode(Base):
    """--no-login: every login off, for trying the system out on one device."""

    def setUp(self):
        super().setUp()
        self.rate = transmit.RATE_MAX
        self.srv = server.serve_in_thread(self.db, CFG, party_name="Linda Mwananchi Movement", party_code="P1", open_test=True,
                                          photo_dir=os.path.join(self.dir.name, "up"))
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()
        transmit.RATE_MAX = self.rate
        super().tearDown()

    call = TestPartyHTTP.call

    def test_everything_opens_without_a_login(self):
        for path in ("/api/summary?election=t27", "/api/live?election=t27", "/api/elections", "/api/command/silent?election=t27",
                     "/api/command/standing?election=t27", "/api/admin/held?election=t27", "/api/admin/recent?election=t27"):
            self.assertEqual(self.call("GET", path)[0], 200, path)
        cfg = self.call("GET", "/api/config")[1]
        self.assertTrue(cfg["test_mode"])
        self.assertFalse(cfg["party"]["private"])

    def test_agent_page_takes_a_station_code(self):
        self.assertEqual(self.call("GET", "/api/agent/form", token="S1")[1]["station"]["code"], "S1")
        races = self.call("GET", "/api/agent/form", token="S1")[1]["races"]
        res = {races[0]["code"]: {"votes": {str(c["id"]): 30 for c in races[0]["candidates"]}, "rejected": 1}}
        self.assertEqual(self.call("POST", "/api/agent/submit", {"idem": "test-0001", "results": res}, "S1")[1]["status"], "accepted")
        self.assertEqual(self.call("GET", "/api/agent/form", token="NOPE")[0], 401)       # still has to be a real station

    def test_reviewing_needs_no_token_or_name(self):
        out = self.call("POST", "/api/agent/submit", {"idem": "test-0002", "results": {
            r["code"]: {"votes": {str(c["id"]): 400 for c in r["candidates"]}, "rejected": 1}
            for r in self.call("GET", "/api/agent/form", token="S1")[1]["races"]}}, "S1")[1]
        self.assertEqual(out["status"], "held")
        c, d = self.call("POST", "/api/admin/review", {"id": out["id"], "decision": "reject"})
        self.assertEqual((c, d["status"]), (200, "rejected"))
        self.assertEqual(self.con.execute("SELECT actor FROM tx_events WHERE event='rejected'").fetchone()[0], "reviewer: tester")

    def test_no_rate_limit(self):
        self.assertGreater(transmit.RATE_MAX, 1000)

    def test_only_on_this_device(self):
        with self.assertRaises(RuntimeError):
            server.make_server(self.db, CFG, "0.0.0.0", 0, open_test=True)

    def test_normal_server_unaffected(self):
        srv = server.serve_in_thread(self.db, CFG, admin_token="a" * 12)
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            req = urllib.request.Request(base + "/api/agent/form", headers={"Authorization": "Bearer S1"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req)
            self.assertEqual(cm.exception.code, 401)                  # a station code is not a login outside test mode
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(base + "/api/admin/held?election=t27")
            self.assertEqual(cm.exception.code, 401)
        finally:
            srv.shutdown(); srv.server_close()


class TestSmsDisabled(Base):
    def test_off_by_default(self):
        srv = server.serve_in_thread(self.db, CFG, admin_token="a" * 12, sms_secret="")
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/sms", method="POST", data=b'{"from":"1","text":"KT"}',
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req)
            self.assertEqual(cm.exception.code, 404)
        finally:
            srv.shutdown(); srv.server_close()


if __name__ == "__main__":
    unittest.main()
