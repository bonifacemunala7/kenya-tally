"""Tests for the 2022 geography/winner data and for the update tooling (admin API, migration, backup)."""
import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core, server  # noqa: E402
from test_all import Base  # noqa: E402


class TestData2022(Base):
    def test_geography_complete_and_consistent(self):
        n = dict(self.con.execute("SELECT level, COUNT(*) FROM regions WHERE election_id='ke2022' GROUP BY level"))
        self.assertEqual((n["county"], n["constituency"], n["ward"]), (47, 290, 1450))
        total = self.con.execute("SELECT SUM(registered) FROM regions WHERE election_id='ke2022' AND level='ward'").fetchone()[0]
        self.assertEqual(total, 22102532)
        bad = self.con.execute("""SELECT COUNT(*) FROM regions p WHERE p.election_id='ke2022' AND p.level='constituency'
            AND p.registered != (SELECT SUM(c.registered) FROM regions c WHERE c.parent_id=p.id)""").fetchone()[0]
        self.assertEqual(bad, 0)
        self.assertEqual(self.con.execute("SELECT registered FROM regions WHERE election_id='ke2022' AND level='ward' AND code='0001'").fetchone()[0], 17817)

    def test_no_errors_in_2022_checks(self):
        self.assertFalse([m for s, m in core.check(self.con, "ke2022", self.cfg) if s == "error"])

    def test_winner_only_views(self):
        v = core.view(self.con, "ke2022", "senator")
        self.assertEqual(v["total_contests"], 47)
        self.assertTrue(all(c["has_data"] and c["coverage"] == "winner_only" and c["leader"]["votes"] > 0 for c in v["contests"]))
        nairobi = core.Index(self.con, "ke2022").find("county", "047")
        g = core.view(self.con, "ke2022", "governor", nairobi)
        self.assertTrue(g["has_data"])
        self.assertEqual(g["candidates"][0]["name"], "Johnson Sakaja")
        self.assertEqual(g["coverage"], "winner_only")
        mp = core.view(self.con, "ke2022", "mp", nairobi)
        self.assertEqual(mp["total_contests"], 17)
        m = core.view(self.con, "ke2022", "mca", nairobi)["contests"][0]
        self.assertEqual((m["has_data"], m["coverage"]), (True, "winner_only"))      # MCAs are winner-only too

    def test_every_seat_loaded_with_gazette_votes(self):
        idx = core.Index(self.con, "ke2022")
        for race, n in (("governor", 47), ("senator", 47), ("woman_rep", 47), ("mp", 290)):
            v = core.view(self.con, "ke2022", race)
            self.assertEqual(v["total_contests"], n, race)
            self.assertTrue(all(c["has_data"] and c["leader"] for c in v["contests"]), race)     # first page
        for code, name, votes in (("023", "Napotikan", 66631), ("024", "Kitalei", 86476), ("044", "Mbogo", 175226)):
            c = core.view(self.con, "ke2022", "governor", idx.find("county", code))["candidates"][0]
            self.assertIn(name, c["name"])
            self.assertEqual(c["votes"], votes)
        kericho = core.view(self.con, "ke2022", "woman_rep", idx.find("county", "035"))
        self.assertTrue(kericho["has_data"])
        self.assertFalse(kericho["candidates"][0]["votes"])          # elected unopposed: no count
        with open(os.path.join(core.HERE, "data", "2022", "review_needed.csv"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("Mandera", text)                               # identical governor/senator counts are flagged, not hidden

    def test_no_party_orphans(self):
        parties = {r[0] for r in self.con.execute("SELECT abbr FROM parties WHERE election_id='ke2022'")}
        used = {r[0] for r in self.con.execute("SELECT DISTINCT party FROM candidates WHERE election_id='ke2022' AND party!=''")}
        self.assertEqual(used - parties, set())


CSV = {
    "regions.csv": "level,code,name,parent_code,registered\ncounty,001,Testland,,1000\nconstituency,001,Test Central,001,1000\nward,0001,Test Ward,001,1000\n",
    "candidates.csv": "race,region_code,candidate,party,running_mate\nmp,001,Ada One,UDA,\nmp,001,Ben Two,ODM,\n",
    "results.csv": "race,region_level,region_code,candidate,votes,source,contest_code\nmp,ward,0001,Ada One,400,,\nmp,ward,0001,Ben Two,300,,\n",
    "status.csv": "race,region_level,region_code,registered,valid,rejected,coverage,source\nmp,ward,0001,1000,700,10,complete,\n",
}
META = {"name": "Test Election", "year": 2099, "kind": "official", "status": "live"}


class TestAdmin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "t.db")
        cls.cfg = core.load_config()
        con = core.connect(cls.db)
        core.init_db(con)
        con.close()
        cls.srv = server.serve_in_thread(cls.db, cls.cfg, admin_token="test-token-123")
        cls.port = cls.srv.server_address[1]
        cls.off = server.serve_in_thread(cls.db, cls.cfg, admin_token="")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.off.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def post(self, path, body, token="test-token-123", port=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port or self.port}{path}", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def exists(self, eid):
        con = sqlite3.connect(self.db)
        try:
            return bool(con.execute("SELECT 1 FROM elections WHERE id=?", (eid,)).fetchone())
        finally:
            con.close()

    def test_flow(self):
        # auth
        self.assertEqual(self.post("/api/admin/load", {"election": "t1", "files": CSV}, token="wrong")[0], 401)
        self.assertEqual(self.post("/api/admin/load", {"election": "t1", "files": CSV}, token=None)[0], 401)
        self.assertEqual(self.post("/api/admin/load", {"election": "t1", "files": CSV}, port=self.off.server_address[1])[0], 404)
        # dry run: valid, reports, saves nothing
        code, r = self.post("/api/admin/load", {"election": "t1", "meta": META, "files": CSV, "dry_run": True})
        self.assertEqual((code, r["ok"], r["committed"]), (200, True, False))
        self.assertEqual(r["summary"]["results.csv"], 2)
        self.assertFalse(self.exists("t1"))
        # bad data: refused, nothing created
        bad = dict(CSV, **{"results.csv": CSV["results.csv"].replace("400", "-4")})
        code, r = self.post("/api/admin/load", {"election": "t1", "meta": META, "files": bad, "dry_run": False})
        self.assertEqual(code, 400); self.assertIn("negative", r["error"])
        self.assertFalse(self.exists("t1"))
        # unexpected file, bad id, missing meta
        self.assertEqual(self.post("/api/admin/load", {"election": "t1", "meta": META, "files": {"evil.sh": "x"}})[0], 400)
        self.assertEqual(self.post("/api/admin/load", {"election": "../x", "meta": META, "files": CSV})[0], 400)
        self.assertEqual(self.post("/api/admin/load", {"election": "t1", "files": CSV})[0], 400)
        # real load: committed, backup made, visible through the public API
        code, r = self.post("/api/admin/load", {"election": "t1", "meta": META, "files": CSV, "dry_run": False})
        self.assertEqual((code, r["committed"]), (200, True))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "backups", r["backup"])))
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/view?election=t1&race=mp") as resp:
            v = json.loads(resp.read())
        self.assertEqual(v["contests"][0]["leader"]["name"], "Ada One")
        # update an existing election: add a late result, vote totals change
        more = {"results.csv": "race,region_level,region_code,candidate,votes,source,contest_code\nmp,ward,0001,Ben Two,650,,\n",
                "status.csv": "race,region_level,region_code,registered,valid,rejected,coverage,source\nmp,ward,0001,1000,1050,10,complete,\n"}
        code, r = self.post("/api/admin/load", {"election": "t1", "files": more, "dry_run": False})
        self.assertEqual(code, 200)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/view?election=t1&race=mp") as resp:
            v = json.loads(resp.read())
        self.assertEqual(v["contests"][0]["leader"]["name"], "Ben Two")
        # status endpoint
        self.assertEqual(self.post("/api/admin/status", {"election": "t1", "status": "declared"})[0], 200)
        self.assertEqual(self.post("/api/admin/status", {"election": "t1", "status": "nonsense"})[0], 400)
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("SELECT status FROM elections WHERE id='t1'").fetchone()[0], "declared")
        self.assertIsNone(core.verify_log(core.connect(self.db)))
        con.close()

    def test_oversized_body_refused_before_reading(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.putrequest("POST", "/api/admin/load")
        c.putheader("Authorization", "Bearer test-token-123")
        c.putheader("Content-Length", str(server.MAX_BODY + 1))
        c.endheaders()
        self.assertEqual(c.getresponse().status, 413)
        c.close()

    def test_admin_page_served(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/admin.html") as r:
            self.assertIn(b"Load or update data", r.read())


class TestMigration(unittest.TestCase):
    def test_v1_database_is_upgraded_without_data_loss(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "old.db")
            old = sqlite3.connect(path)
            old.executescript("""CREATE TABLE results(candidate_id INTEGER NOT NULL, region_id INTEGER NOT NULL,
                votes INTEGER NOT NULL CHECK(votes >= 0), source_id INTEGER, PRIMARY KEY(candidate_id, region_id));
                INSERT INTO results VALUES(1, 2, 300, NULL);""")
            old.close()
            con = core.connect(path)
            core.init_db(con)
            self.assertEqual(con.execute("SELECT votes FROM results WHERE candidate_id=1").fetchone()[0], 300)
            con.execute("INSERT INTO results VALUES(2, 2, NULL, NULL)")          # now allowed
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], core.SCHEMA_VERSION)
            core.init_db(con)                                                    # idempotent
            self.assertEqual(con.execute("SELECT COUNT(*) FROM results").fetchone()[0], 2)
            con.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
