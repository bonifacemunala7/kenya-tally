"""Run:  python -m unittest discover -s tests -v     (from the project folder)"""
import csv
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import core, demo, server  # noqa: E402

HERE = core.HERE


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "t.db")
        cls.cfg = core.load_config()
        cls.con = core.connect(cls.db)
        core.init_db(cls.con)
        core.load_dir(cls.con, os.path.join(HERE, "data", "2022"), cls.cfg)
        demo.build(cls.con, cls.cfg)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)


class TestData(Base):
    def test_2022_presidential_sums(self):
        v = core.view(self.con, "ke2022", "president")
        votes = {c["name"]: c["votes"] for c in v["candidates"]}
        self.assertEqual(votes["William Ruto"], 7173951)       # sum of the 47 county rows as loaded
        self.assertEqual(len(v["children"]), 47)
        self.assertEqual(v["coverage"], "complete")

    def test_known_discrepancies_are_flagged(self):
        msgs = " ".join(m for _, m in core.check(self.con, "ke2022", self.cfg))
        self.assertIn("Kilifi", msgs)
        self.assertIn("West Pokot", msgs)
        self.assertIn("published total 7,176,141", msgs)

    def test_winner_only_governor(self):
        v = core.view(self.con, "ke2022", "governor", core.Index(self.con, "ke2022").find("county", "001"))
        self.assertEqual(v["coverage"], "winner_only")
        self.assertEqual(v["candidates"][0]["votes"], 119083)

    def test_simulation_all_six_races_complete_and_consistent(self):
        s = {r["code"]: r for r in core.summary(self.con, "sim2027")}
        want = {"president": 1, "governor": 47, "senator": 47, "woman_rep": 47, "mp": 290, "mca": 1450}
        for race, n in want.items():
            self.assertEqual(s[race]["contests"], n, race)
            self.assertEqual(s[race]["with_results"], n, race)
        self.assertEqual(core.check(self.con, "sim2027", self.cfg), [])
        k = core.Index(self.con, "sim2027")
        reg = self.con.execute("SELECT registered FROM regions WHERE level='national' AND election_id='sim2027'").fetchone()[0]
        self.assertEqual(reg, sum(r["registered"] for r in self.con.execute(
            "SELECT registered FROM regions WHERE level='county' AND election_id='sim2027'")))

    def test_rollups_match_children(self):
        v = core.view(self.con, "sim2027", "president")
        child_total = sum(c["total"] for c in v["children"])
        self.assertEqual(child_total, v["totals"]["candidate_votes"])

    def test_contest_list_paging(self):
        v = core.view(self.con, "sim2027", "mca", None, page=2, per=50)
        self.assertEqual(v["mode"], "contests")
        self.assertEqual(len(v["contests"]), 50)
        self.assertEqual(v["total_contests"], 1450)

    def test_import_is_idempotent(self):
        before = self.con.execute("SELECT COUNT(*) FROM results").fetchone()[0]
        core.load_dir(self.con, os.path.join(HERE, "data", "2022"), self.cfg)
        self.assertEqual(before, self.con.execute("SELECT COUNT(*) FROM results").fetchone()[0])

    def test_import_log_chain(self):
        self.assertIsNone(core.verify_log(self.con))
        self.con.execute("UPDATE import_log SET rows=rows+1 WHERE seq=2")
        self.assertEqual(core.verify_log(self.con), 2)
        self.con.rollback()
        self.assertIsNone(core.verify_log(self.con))

    def test_search(self):
        self.assertTrue(any(r["name"] == "Nairobi City" for r in core.search(self.con, "ke2022", "nairo")))
        self.assertEqual(core.search(self.con, "ke2022", "n"), [])


class TestBadImports(Base):
    def _load(self, results_rows):
        d = tempfile.mkdtemp()
        try:
            shutil.copytree(os.path.join(HERE, "data", "2022"), os.path.join(d, "e"))
            with open(os.path.join(d, "e", "results.csv"), "a", newline="") as f:
                csv.writer(f).writerows(results_rows)
            return core.load_dir(self.con, os.path.join(d, "e"), self.cfg)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_negative_votes_rejected_and_nothing_changes(self):
        n = self.con.execute("SELECT COUNT(*) FROM results").fetchone()[0]
        with self.assertRaisesRegex(core.DataError, "negative"):
            self._load([["president", "county", "001", "William Ruto", -5, "", ""]])
        self.assertEqual(n, self.con.execute("SELECT COUNT(*) FROM results").fetchone()[0])

    def test_unknown_candidate_rejected(self):
        with self.assertRaisesRegex(core.DataError, "not registered"):
            self._load([["president", "county", "001", "Nobody", 5, "", ""]])

    def test_wrong_level_rejected(self):
        with self.assertRaisesRegex(core.DataError, "cannot hold results"):
            self._load([["mp", "county", "001", "Nobody", 5, "", ""]])


class TestServer(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = server.serve_in_thread(cls.db, cls.cfg)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        super().tearDownClass()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def test_api_and_headers(self):
        code, body, hdr = self.get("/api/view?election=ke2022&race=president")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["mode"], "contest")
        self.assertIn("default-src 'self'", hdr["Content-Security-Policy"])

    def test_static_and_traversal(self):
        self.assertEqual(self.get("/")[0], 200)
        self.assertEqual(self.get("/../core.py")[0], 404)
        self.assertEqual(self.get("/..%2fcore.py")[0], 404)

    def test_bad_input(self):
        self.assertEqual(self.get("/api/view?election=nope&race=mp")[0], 404)
        self.assertEqual(self.get("/api/view?election=ke2022&race=nope")[0], 400)
        self.assertEqual(self.get("/api/view?election=ke2022&race=mp&region=999999")[0], 400)
        code, body, _ = self.get("/api/search?election=ke2022&q=%27%3BDROP%20TABLE%20results--")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), [])
        self.assertGreater(self.con.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
