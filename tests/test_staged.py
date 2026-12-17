"""Seats sent one at a time, President first: each seat is counted, compared and corrected on its own."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import core
import party
import transmit
from test_transmit import Base

ORDER = ["president", "governor", "senator", "woman_rep", "mp", "mca"]


class Staged(Base):
    def send(self, station, seats, a=60, b=30, rej=2, idem=None, photo=None):
        ag = transmit.agent_for_token(self.con, self.tokens[station])
        races = {c: cl for c, _n, cl in transmit._station_races(self.con, ag)}
        res = {c: {"votes": {str(races[c][0]["id"]): a, str(races[c][1]["id"]): b}, "rejected": rej} for c in seats}
        idem = idem or f"{station}-{'-'.join(seats)}-{a}-{b}-{rej}".replace("_", "")[:60].ljust(8, "x")
        return transmit.submit(self.con, ag, {"idem": idem, "results": res}, photo)

    def counted(self, station="S1"):
        sid = self.con.execute("SELECT id FROM regions WHERE code=? AND level='station'", (station,)).fetchone()[0]
        return transmit.effective(self.con, sid)

    def reasons(self, out):
        return [x["code"] for x in json.loads(self.con.execute("SELECT reasons FROM submissions WHERE id=?", (out["id"],)).fetchone()[0])]


class TestSeatBySeat(Staged):
    def test_president_alone_is_counted_and_others_wait(self):
        out = self.send("S1", ["president"])
        self.assertEqual(out["status"], "accepted")
        self.assertEqual(list(self.counted()), ["president"])
        v = core.view(self.con, "t27", "president")
        self.assertEqual([c["votes"] for c in v["candidates"]], [60, 30])
        self.assertEqual(core.view(self.con, "t27", "governor")["totals"]["valid"] if "totals" in core.view(self.con, "t27", "governor") else 0, 0)
        live = transmit.live(self.con, "t27")
        self.assertEqual([(s["code"], s["reporting"]) for s in live["seats"]][:2], [("president", 1), ("governor", 0)])
        self.assertNotIn("out_of_order", self.reasons(out))

    def test_following_seats_in_order_have_no_flag(self):
        for i, seat in enumerate(ORDER):
            out = self.send("S1", [seat])
            self.assertEqual(out["status"], "accepted", seat)
            self.assertNotIn("out_of_order", self.reasons(out), seat)
        self.assertEqual(list(self.counted()), ORDER)
        live = transmit.live(self.con, "t27")
        self.assertTrue(all(s["reporting"] == 1 for s in live["seats"]))

    def test_out_of_order_is_counted_but_flagged(self):
        out = self.send("S1", ["mp"])
        self.assertEqual(out["status"], "accepted")
        self.assertIn("out_of_order", self.reasons(out))
        self.assertTrue(any("President" in r for r in out["reasons"]))
        late = self.send("S1", ["president"])
        self.assertNotIn("out_of_order", self.reasons(late))
        again = self.send("S1", ["governor"])
        self.assertNotIn("out_of_order", self.reasons(again))      # President has now been sent
        skip = self.send("S1", ["mca"])
        self.assertIn("out_of_order", self.reasons(skip))           # Senator, Woman Rep still missing

    def test_seats_are_compared_across_separate_sends(self):
        self.send("S3", ["president"], a=50, b=40, rej=2)                         # 92 ballots
        out = self.send("S3", ["governor"], a=300, b=40, rej=2)                   # 342 ballots at the same station
        self.assertEqual(out["status"], "held")
        self.assertIn("seats_disagree", self.reasons(out))
        self.assertEqual(list(self.counted("S3")), ["president"])

    def test_correcting_one_seat_leaves_the_others(self):
        self.send("S1", ["president"]); self.send("S1", ["governor"])
        fix = self.send("S1", ["president"], a=61, b=30)
        self.assertEqual(fix["status"], "held")
        self.assertIn("changed_after_accept", self.reasons(fix))
        self.assertTrue(any("President" in r for r in fix["reasons"]))
        transmit.review(self.con, fix["id"], "approve", "reviewer: Jo", "typo fixed", photo_checked=None)
        now = self.counted()
        self.assertEqual(sorted(now["president"]["votes"].values()), [30, 61])
        self.assertEqual(sorted(now["governor"]["votes"].values()), [30, 60])      # untouched
        st = {r["id"]: r["status"] for r in self.con.execute("SELECT id, status FROM submissions")}
        self.assertEqual(sorted(st.values()), ["accepted", "accepted", "superseded"])

    def test_partial_overlap_keeps_the_unreplaced_seat(self):
        self.send("S1", ["president", "governor"])
        fix = self.send("S1", ["president"], a=62, b=30)
        transmit.review(self.con, fix["id"], "approve", "reviewer: Jo", "", photo_checked=None)
        now = self.counted()
        self.assertEqual(sorted(now["president"]["votes"].values()), [30, 62])
        self.assertEqual(sorted(now["governor"]["votes"].values()), [30, 60])
        rows = {r["race"]: r for r in self.con.execute("SELECT race, valid FROM contest_status WHERE region_id="
                                                        "(SELECT id FROM regions WHERE code='S1' AND level='station')")}
        self.assertEqual((rows["president"]["valid"], rows["governor"]["valid"]), (92, 90))
        statuses = sorted(r["status"] for r in self.con.execute("SELECT status FROM submissions"))
        self.assertEqual(statuses, ["accepted", "accepted"])        # the two-seat submission still stands for Governor

    def test_same_seat_resent_is_a_duplicate(self):
        a = self.send("S1", ["president"])
        b = self.send("S1", ["president"], idem="another-key-1")
        self.assertTrue(b["duplicate"])
        self.assertEqual(a["id"], b["id"])

    def test_form_reports_each_seat(self):
        self.send("S1", ["president"]); held = self.send("S1", ["governor"], a=400, b=200)
        self.assertEqual(held["status"], "held")
        ag = transmit.agent_for_token(self.con, self.tokens["S1"])
        seats = transmit.form(self.con, ag)["seats"]
        self.assertEqual((seats["president"]["status"], seats["governor"]["status"]), ("accepted", "held"))
        self.assertNotIn("senator", seats)

    def test_command_views_follow_the_first_seat(self):
        self.send("S1", ["governor"])                                # Governor only: the President is still missing
        d = party.silent(self.con, "t27")
        self.assertEqual((d["seat"], d["silent"]), ("President", 3))
        self.send("S1", ["president"])
        self.assertEqual(party.silent(self.con, "t27")["silent"], 2)

    def test_compare_skips_seats_not_sent_yet(self):
        self.send("S1", ["president"])
        ag = transmit.agent_for_token(self.con, self.tokens["S1"])
        races = {c: cl for c, _n, cl in transmit._station_races(self.con, ag)}
        rows = []
        for race in ("president", "governor"):
            for c, v in zip(races[race], (60, 30)):
                rows.append({"station_code": "S1", "race": race, "candidate": str(c["id"]), "votes": str(v)})
            rows.append({"station_code": "S1", "race": race, "candidate": "REJECTED", "votes": "2"})
        party.import_official(self.con, "t27", rows, "IEBC Form 34A")
        c = party.compare(self.con, "t27")
        self.assertEqual((c["compared"], c["match"], c["differ"]), (1, 1, 0))     # Governor not sent yet, so not a difference
        self.send("S1", ["governor"], a=61)                                      # Governor now sent: 61 against the form's 60
        c = party.compare(self.con, "t27")
        self.assertEqual(c["differ"], 1)                                          # now counted at 61 against the form's 60


if __name__ == "__main__":
    unittest.main()


class TestRecent(Staged):
    def test_recent_lists_every_status_newest_first(self):
        self.send("S1", ["president"]); self.send("S1", ["governor"])
        held = self.send("S3", ["president"], a=400, b=200)                       # over-registered: held
        r = transmit.recent(self.con, "t27")
        self.assertEqual([i["status"] for i in r["items"]], ["held", "accepted", "accepted"])
        self.assertEqual(r["items"][0]["id"], held["id"])
        self.assertFalse(r["more"])
        top = r["items"][0]
        self.assertEqual((top["station_code"], top["results"][0]["race"]), ("S3", "President"))
        self.assertTrue(any("registered" in x for x in top["reasons"]))           # all reasons, not only the holding ones
        self.assertEqual([i["status"] for i in transmit.recent(self.con, "t27", "accepted")["items"]], ["accepted", "accepted"])
        self.assertEqual(len(transmit.recent(self.con, "t27", "rejected")["items"]), 0)

    def test_find_and_paging(self):
        for seat in ORDER:
            self.send("S1", [seat])
        self.send("S2", ["president"])
        self.assertEqual({i["station_code"] for i in transmit.recent(self.con, "t27", find="s2")["items"]}, {"S2"})
        self.assertEqual(transmit.recent(self.con, "t27", find="%")["items"], [])        # a % is a letter to find, not a wildcard
        first = transmit.recent(self.con, "t27", limit=3)
        self.assertEqual((len(first["items"]), first["more"]), (3, True))
        nxt = transmit.recent(self.con, "t27", limit=100, before=first["items"][-1]["id"])
        self.assertEqual(len(nxt["items"]) + 3, 7)
        with self.assertRaises(core.DataError):
            transmit.recent(self.con, "t27", "bogus")
