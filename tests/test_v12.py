"""Reviewer/clerk codes, pull-back, sign-in codes, USSD, station-list check, agent links."""
import csv
import json
import os
import sys
import urllib.error
import urllib.request
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import access
import core
import server
import sms
import transmit
from test_staged import Staged
from test_transmit import CFG


class TestUnaccept(Staged):
    def test_pulls_back_and_rebuilds(self):
        out = self.send("S1", ["president"])
        self.assertEqual(self.counted()["president"]["votes"], {str(k): v for k, v in self.counted()["president"]["votes"].items()})
        transmit.unaccept(self.con, out["id"], "reviewer: Rita", "wrong form")
        self.assertEqual(self.counted(), {})
        self.assertEqual(core.view(self.con, "t27", "president")["candidates"][0]["votes"], 0)
        self.assertEqual(self.con.execute("SELECT status FROM submissions WHERE id=?", (out["id"],)).fetchone()[0], "rejected")
        ev = self.con.execute("SELECT actor, note FROM tx_events WHERE event='unaccepted'").fetchone()
        self.assertEqual((ev[0], ev[1]), ("reviewer: Rita", "wrong form"))

    def test_earlier_numbers_return(self):
        a = self.send("S1", ["president"], a=60, b=30)
        b = self.send("S1", ["president"], a=70, b=20)                 # different numbers: held
        self.assertEqual(b["status"], "held")
        transmit.review(self.con, b["id"], "approve", "reviewer: Rita")
        self.assertEqual(self.con.execute("SELECT status FROM submissions WHERE id=?", (a["id"],)).fetchone()[0], "superseded")
        transmit.unaccept(self.con, b["id"], "reviewer: Rita", "typo on form")
        self.assertEqual(self.con.execute("SELECT status FROM submissions WHERE id=?", (a["id"],)).fetchone()[0], "accepted")
        self.assertEqual(sorted(self.counted()["president"]["votes"].values()), [30, 60])

    def test_needs_reason_and_counted_entry(self):
        out = self.send("S1", ["president"])
        with self.assertRaises(core.DataError):
            transmit.unaccept(self.con, out["id"], "x", " ")
        held = self.send("S2", ["president"], a=400, b=400)           # more than registered: held
        self.assertEqual(held["status"], "held")
        with self.assertRaises(core.DataError):
            transmit.unaccept(self.con, held["id"], "x", "because")


class HTTP(Staged):
    def setUp(self):
        super().setUp()
        transmit.issue_agents(self.con, "t27", [{"station_code": "S3", "name": "Sam", "phone": "0722 111 222"}])
        self.rev = access.issue_staff(self.con, "t27", "Rita Reviewer", "reviewer")
        self.clerk = access.issue_staff(self.con, "t27", "Carl Clerk", "clerk")
        self.srv = server.serve_in_thread(self.db, CFG, admin_token="admin-secret-token", photo_dir=os.path.join(self.dir.name, "up"),
                                          sms_secret="gw-secret")
        self.srv.sms_out_url = "gateway"
        self.sent = []
        self.srv.sms_out = lambda phone, text: self.sent.append((phone, text)) or True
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
                return r.status, (json.loads(b) if r.headers["Content-Type"].startswith("application/json") else b.decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")


class TestReviewerCodes(HTTP):
    def test_reviewer_works_on_review_routes_only(self):
        held = self.send("S2", ["president"], a=400, b=400)
        self.assertEqual(self.call("GET", "/api/admin/held?election=t27", token=self.rev)[0], 200)
        self.assertEqual(self.call("GET", "/api/admin/held?election=t27", token="nope")[0], 401)
        self.assertEqual(self.call("GET", "/api/admin/me", token=self.rev)[1]["name"], "Rita Reviewer")
        c, d = self.call("POST", "/api/admin/review", {"id": held["id"], "decision": "reject", "reviewer": "Someone Else"}, token=self.rev)
        self.assertEqual(c, 200, d)
        actor = self.con.execute("SELECT actor FROM tx_events WHERE event='rejected'").fetchone()[0]
        self.assertEqual(actor, "reviewer: Rita Reviewer")                 # the code's name, not the typed one
        self.assertEqual(self.call("POST", "/api/admin/status", {"election": "t27", "status": "final"}, token=self.rev)[0], 401)
        self.assertEqual(self.call("POST", "/api/admin/load", {"election": "t27", "files": {}}, token=self.rev)[0], 401)

    def test_clerk_cannot_review_and_revoked_code_stops(self):
        self.assertEqual(self.call("GET", "/api/admin/held?election=t27", token=self.clerk)[0], 401)
        access.revoke_staff(self.con, "t27", "Rita Reviewer")
        self.assertEqual(self.call("GET", "/api/admin/held?election=t27", token=self.rev)[0], 401)

    def test_unaccept_route(self):
        out = self.send("S1", ["president"])
        self.assertEqual(self.call("POST", "/api/admin/unaccept", {"id": out["id"], "note": ""}, token=self.rev)[0], 400)
        c, d = self.call("POST", "/api/admin/unaccept", {"id": out["id"], "note": "duplicate form"}, token=self.rev)
        self.assertEqual(c, 200, d)
        self.assertEqual(self.counted(), {})


class TestCallCentre(HTTP):
    def test_clerk_enters_for_a_station(self):
        h = {"X-Station": "S2"}
        c, form = self.call("GET", "/api/agent/form", token=self.clerk, headers=h)
        self.assertEqual((c, form["station"]["code"]), (200, "S2"))
        races = {r["code"]: r for r in form["races"]}
        res = {"president": {"votes": {str(x["id"]): 50 for x in races["president"]["candidates"]}, "rejected": 1}}
        c, d = self.call("POST", "/api/agent/submit", {"idem": "cc-000001", "results": res, "via": "sms"}, token=self.clerk, headers=h)
        self.assertEqual((c, d["status"]), (200, "accepted"), d)
        sid = self.con.execute("SELECT id FROM regions WHERE code='S2' AND level='station'").fetchone()[0]
        self.assertIn("president", transmit.effective(self.con, sid))
        reasons = [r["code"] for r in json.loads(self.con.execute("SELECT reasons FROM submissions WHERE id=?", (d["id"],)).fetchone()[0])]
        self.assertIn("callcentre", reasons); self.assertNotIn("sms", reasons)          # a caller cannot pose as another channel
        self.assertEqual(self.con.execute("SELECT actor FROM tx_events WHERE event='received' AND submission_id=?", (d["id"],)).fetchone()[0], "call centre: Carl Clerk")

    def test_others_cannot_use_station_header(self):
        h = {"X-Station": "S2"}
        self.assertEqual(self.call("GET", "/api/agent/form", token=self.tokens["S1"], headers=h)[0], 401)     # an agent cannot act for another station
        self.assertEqual(self.call("GET", "/api/agent/form", token=self.rev, headers=h)[0], 401)
        self.assertEqual(self.call("GET", "/api/agent/form", token=self.clerk, headers={"X-Station": "NOPE"})[0], 401)


class TestTextCode(HTTP):
    def code(self):
        return self.sent[-1][1].split("code is ")[1][:6]

    def test_sign_in_with_code(self):
        c, d = self.call("POST", "/api/agent/code/request", {"phone": "0722 111 222"})
        self.assertEqual(c, 200); self.assertEqual(len(self.sent), 1); self.assertEqual(self.sent[0][0], "254722111222")
        self.assertNotIn("dev_code", d)
        self.assertEqual(self.call("POST", "/api/agent/code/verify", {"phone": "0722111222", "code": "000000"})[0], 401)
        c, d = self.call("POST", "/api/agent/code/verify", {"phone": "+254 722 111 222", "code": self.code()})
        self.assertEqual(c, 200, d)
        self.assertEqual(self.call("GET", "/api/agent/form", token=d["token"])[1]["station"]["code"], "S3")
        self.assertEqual(self.call("POST", "/api/agent/code/verify", {"phone": "0722111222", "code": self.code()})[0], 401)   # used once only

    def test_unknown_phone_looks_the_same_and_sends_nothing(self):
        c, d = self.call("POST", "/api/agent/code/request", {"phone": "0799 000 111"})
        self.assertEqual(c, 200); self.assertEqual(self.sent, [])
        self.assertIn("If this number is registered", d["message"])

    def test_five_wrong_tries_lock_the_code(self):
        self.call("POST", "/api/agent/code/request", {"phone": "0722111222"})
        good = self.code()
        for _ in range(5):
            self.call("POST", "/api/agent/code/verify", {"phone": "0722111222", "code": "111111" if good != "111111" else "222222"})
        self.assertEqual(self.call("POST", "/api/agent/code/verify", {"phone": "0722111222", "code": good})[0], 401)

    def test_expired_session_refused(self):
        self.call("POST", "/api/agent/code/request", {"phone": "0722111222"})
        tok = self.call("POST", "/api/agent/code/verify", {"phone": "0722111222", "code": self.code()})[1]["token"]
        self.con.execute("UPDATE agent_sessions SET expires_at='2000-01-01T00:00:00Z'"); self.con.commit()
        self.assertEqual(self.call("GET", "/api/agent/form", token=tok)[0], 401)

    def test_off_without_gateway(self):
        self.srv.sms_out_url = ""
        self.assertEqual(self.call("POST", "/api/agent/code/request", {"phone": "0722111222"})[0], 404)


class TestUssd(HTTP):
    def ussd(self, text, phone="0722111222", secret="gw-secret"):
        raw = f"sessionId=ATUid1&phoneNumber=%2B{phone.lstrip('0') and '254' + phone[1:]}&text={text.replace('*', '%2A')}".encode()
        return self.call("POST", f"/api/ussd?secret={secret}", raw=raw, ctype="application/x-www-form-urlencoded")

    def test_menu_and_send(self):
        c, t = self.ussd("")
        self.assertTrue(t.startswith("CON ") and "S3" in t, t)
        self.assertTrue(self.ussd("1")[1].startswith("CON Which seat?"))
        t = self.ussd("1*1")[1]; self.assertTrue(t.startswith("CON President 1/3"), t)
        t = self.ussd("1*1*60*30*2")[1]; self.assertIn("total 92", t); self.assertIn("1 Send", t)
        t = self.ussd("1*1*60*30*2*1")[1]; self.assertTrue(t.startswith("END Counted"), t); self.assertIn("Still to send", t)
        sid = self.con.execute("SELECT id FROM regions WHERE code='S3' AND level='station'").fetchone()[0]
        self.assertEqual(sorted(transmit.effective(self.con, sid)["president"]["votes"].values()), [30, 60])
        self.assertIn("ussd", [r["code"] for r in json.loads(self.con.execute("SELECT reasons FROM submissions ORDER BY id DESC").fetchone()[0])])
        self.assertEqual(self.ussd("1*1*60*30*2*1")[1].startswith("END Counted"), True)       # redial of the same session: not counted twice
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM submissions").fetchone()[0], 1)
        t = self.ussd("2")[1]; self.assertTrue(t.startswith("END Counted: P"), t)

    def test_cancel_bad_input_and_unknown_number(self):
        self.assertTrue(self.ussd("1*1*60*30*2*2")[1].startswith("END Cancelled"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM submissions").fetchone()[0], 0)
        self.assertTrue(self.ussd("1*1*6x")[1].startswith("END Numbers only"))
        self.assertTrue(self.ussd("1*9")[1].startswith("END Not a seat"))
        self.assertTrue(self.ussd("", phone="0799000111")[1].startswith("END This number is not registered"))

    def test_secret_required(self):
        self.assertEqual(self.ussd("", secret="wrong")[0], 401)

    def test_short_screens(self):
        for text in ("", "1", "1*1", "1*1*60*30*2"):
            self.assertLessEqual(len(self.ussd(text)[1]), 182, text)


class TestStationCheck(Staged):
    def rows(self, *extra):
        return [{"station_code": "N1", "station_name": "New one", "ward_code": "0001", "registered": "100"}] + list(extra)

    def test_clean_and_nothing_loaded(self):
        before = self.con.execute("SELECT COUNT(*) FROM regions").fetchone()[0]
        rep = transmit.check_stations(self.con, "t27", self.rows())
        self.assertEqual(rep["errors"], [])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM regions").fetchone()[0], before)

    def test_problems_found(self):
        rep = transmit.check_stations(self.con, "t27", self.rows(
            {"station_code": "N1", "station_name": "dup", "ward_code": "0001", "registered": "5"},
            {"station_code": "N2", "station_name": "x", "ward_code": "9999", "registered": "5"},
            {"station_code": "N3", "station_name": "big", "ward_code": "0002", "registered": "9000"},
            {"station_code": "", "station_name": "x", "ward_code": "0002", "registered": "5"}))
        text = " ".join(rep["errors"])
        self.assertIn("also on line", text); self.assertIn("9999", text); self.assertIn("both required", text)
        self.assertTrue(any("unusually many" in w for w in rep["warnings"]))


class TestLinks(Staged):
    def test_links_file(self):
        import argparse
        import manage
        roster = os.path.join(self.dir.name, "r.csv")
        with open(roster, "w") as f:
            f.write("station_code,name,phone\nS1,Ann,0712 345 678\n")
        out = os.path.join(self.dir.name, "links.csv")
        self.con.execute("UPDATE agents SET active=0"); self.con.commit()
        a = argparse.Namespace(db=self.db, config=None, election="t27", roster=roster, out=out, base="https://tally.example.org/")
        manage.cmd_links(a)
        row = list(csv.DictReader(open(out)))[0]
        self.assertTrue(row["link"].startswith("https://tally.example.org/agent.html#"))
        self.assertIn("wa.me/254712345678", row["whatsapp_link"])
        tok = row["link"].split("#")[1]
        self.assertEqual(transmit.agent_for_token(self.con, tok)["scode"], "S1")


class TestQrAndGuide(Staged):
    def test_qr_shape(self):
        import qr
        m = qr.matrix("https://tally.example.org/agent.html#abcDEF123456")
        n = len(m)
        self.assertEqual((n - 17) % 4, 0)
        for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):                       # three finder patterns
            self.assertTrue(all(m[r0][c0 + i] and m[r0 + 6][c0 + i] and m[r0 + i][c0] and m[r0 + i][c0 + 6] for i in range(7)))
            self.assertFalse(m[r0 + 1][c0 + 1]); self.assertTrue(m[r0 + 3][c0 + 3])
        self.assertEqual(qr.matrix("abc"), qr.matrix("abc"))
        self.assertTrue(qr.svg("abc").startswith("<svg"))
        with self.assertRaises(ValueError):
            qr.matrix("x" * 300)

    def test_guide_page(self):
        import guide
        path = os.path.join(self.dir.name, "l.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["station_code", "station_name", "agent_name", "phone", "link"])
            w.writerow(["S1", "School <b>one</b>", "Ann", "", "https://x.example.org/agent.html#TOKEN123456"])
            w.writerow(["S2", "School two", "", "", "https://x.example.org/agent.html#TOKEN654321"])
        text, n = guide.build(path, core.load_config(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.lmm.json")),
                              sms_number="22222", ussd="*384#", help_phone="0700")
        self.assertEqual(n, 2)
        self.assertEqual(text.count('class="page"'), 2)
        self.assertIn("&lt;b&gt;one&lt;/b&gt;", text); self.assertNotIn("<b>one</b>", text)       # station names are escaped
        self.assertIn("Mwongozo wa wakala", text); self.assertIn("22222", text); self.assertIn("<svg", text)
        self.assertIn("Linda Mwananchi Movement", text)
        empty = os.path.join(self.dir.name, "e.csv"); open(empty, "w").write("station_code,link\n")
        with self.assertRaises(core.DataError):
            guide.build(empty, {"races": []})


if __name__ == "__main__":
    unittest.main()
