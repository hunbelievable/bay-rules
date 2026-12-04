"""Handicap strokes (pops) and net scores.

    python -m unittest tests.test_handicap

The rule is checked against what GSPro itself did on Briggs Ranch (handicaps 3, 8, 25; stored as GSPro
prints them: -3, -8, -25), from the capture repo's `handicap_pops` fixture: a real two-round session, the
first with handicaps off, the second on. bay-capture must sit beside this repo.
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIBLING = ROOT.parent / "bay-capture"
sys.path.insert(0, str(ROOT))
os.environ["GSPRO_CONTEXT_CONFIG"] = str(Path(__file__).parent / "no_such_override.toml")

import derive  # noqa: E402
import handicap  # noqa: E402
import scorecard  # noqa: E402

try:
    sys.path[:0] = [str(SIBLING / "tests"), str(SIBLING), str(SIBLING / "dashboard")]
    import run_fixtures  # noqa: E402
except ImportError:
    run_fixtures = None

# Briggs Ranch's stroke indexes, holes 1-18 (from its .gspcrse.csv)
BRIGGS = [5, 11, 15, 13, 3, 9, 1, 17, 7, 10, 2, 6, 4, 16, 14, 12, 18, 8]


class Rule(unittest.TestCase):
    def pops(self, hcp):
        return [handicap.strokes_on_hole(hcp, i) for i in BRIGGS]

    def test_what_gspro_did_on_the_first_five_holes(self):
        # (handicap as GSPro stores it, pops on holes 1-5): the log's HCP lines and the scorecard's x / xx
        got = {h: self.pops(h)[:5] for h in (0, -3, -8, -25)}
        self.assertEqual(got[0], [0, 0, 0, 0, 0])
        self.assertEqual(got[-3], [0, 0, 0, 0, 1])           # index 3 only
        self.assertEqual(got[-8], [1, 0, 0, 0, 1])
        self.assertEqual(got[-25], [2, 1, 1, 1, 2])          # 25 = 18 + 7: a second pop where index <= 7

    def test_x_marks_on_the_scorecard(self):
        # GSPro's card showed Jacob (3) x on holes 5, 7, 11 and Jeff (8) x on 5, 7, 9, 11, 12, 13, 18
        self.assertEqual([h for h, p in enumerate(self.pops(-3), 1) if p], [5, 7, 11])
        self.assertEqual([h for h, p in enumerate(self.pops(-8), 1) if p], [1, 5, 7, 9, 11, 12, 13, 18])

    def test_totals_add_up(self):
        for strokes in (0, 1, 8, 17, 18, 19, 25, 36, 40):
            self.assertEqual(sum(self.pops(-strokes)), strokes)

    def test_eighteen_is_one_everywhere_and_thirty_six_two(self):
        self.assertEqual(set(self.pops(-18)), {1})
        self.assertEqual(set(self.pops(-36)), {2})

    def test_a_plus_handicap_gives_strokes_back_on_the_easiest_holes(self):
        # unconfirmed against GSPro: plus 3 on the three highest indexes (18, 17, 16)
        back = [h for h, p in enumerate(self.pops(3), 1) if p]
        self.assertEqual(back, [8, 14, 17])
        self.assertEqual(set(self.pops(3)) - {0}, {-1})

    def test_nothing_without_a_handicap_or_an_index(self):
        self.assertIsNone(handicap.strokes_on_hole(None, 5))
        self.assertIsNone(handicap.strokes_on_hole(-8, None))


TMP = None
DB = None


def setUpModule():
    global TMP, DB
    if run_fixtures is None:
        raise unittest.SkipTest("bay-capture is not beside this repo")
    TMP = Path(tempfile.mkdtemp())
    DB = TMP / "t.sqlite"
    run_fixtures.load(SIBLING / "tests" / "fixtures" / "handicap_pops", DB)
    run_fixtures.project(run_fixtures.write_config(TMP, DB))


def tearDownModule():
    if TMP:
        shutil.rmtree(TMP, ignore_errors=True)


def connect():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def rounds(cur):
    return [r["round_id"] for r in cur.execute("SELECT round_id FROM rounds ORDER BY started_at")]


def prepare(cur, rid):
    """What live capture adds and the fixture does not carry: the round's player names (from
    currentRound.dat) and its holes' stroke indexes (from the course files)."""
    for p, name in enumerate(("PlayerA", "PlayerB", "PlayerC", "PlayerD")):
        cur.execute("INSERT OR REPLACE INTO round_players (round_id, player_index, name) VALUES (?,?,?)",
                    (rid, p, name))
    for h, i in enumerate(BRIGGS, 1):
        cur.execute("INSERT OR IGNORE INTO round_holes (round_id, hole, par) VALUES (?,?,4)", (rid, h))
        cur.execute("UPDATE round_holes SET handicap_index=? WHERE round_id=? AND hole=?", (i, rid, h))


class OnTheRealRounds(unittest.TestCase):
    def setUp(self):
        self.conn = connect()
        self.cur = self.conn.cursor()
        self.off, self.on = rounds(self.cur)
        prepare(self.cur, self.on)

    def tearDown(self):
        self.conn.close()

    def hc(self, rid):
        return handicap.compute(self.cur, rid, scorecard.compute(self.cur, rid))

    def test_a_round_with_handicaps_off_logs_none(self):
        self.assertFalse(self.hc(self.off)["gspro_counts"])
        self.assertEqual({p["source"] for p in self.hc(self.off)["players"].values()}, {None})

    def test_gspro_log_alone_gives_the_played_holes(self):
        # no saved profile for these players, so only what GSPro logged is known (players 1-3; the first
        # player never logs a line)
        r = self.hc(self.on)
        self.assertTrue(r["gspro_counts"])
        self.assertEqual(r["players"][0]["source"], None)
        joe = r["players"][3]
        self.assertEqual(joe["source"], "gspro_log")
        self.assertEqual([joe["holes"][h]["pops"] for h in (1, 2, 3, 4, 5)], [2, 1, 1, 1, 2])
        self.assertEqual(joe["holes"][1]["net"], joe["holes"][1]["pops"] and
                         scorecard.compute(self.cur, self.on)["scores"][3][1]["strokes"] - 2)

    def test_played_holes_are_listed_even_when_the_course_is_unknown(self):
        self.cur.execute("UPDATE round_holes SET handicap_index = NULL WHERE round_id = ?", (self.on,))
        self.cur.execute("DELETE FROM round_holes WHERE round_id = ?", (self.on,))
        joe = self.hc(self.on)["players"][3]
        self.assertEqual([h for h in (1, 2, 3, 4, 5) if h in joe["holes"]], [1, 2, 3, 4, 5])
        self.assertEqual(joe["holes"][2]["pops"], 1)                   # GSPro's own line

    def with_profiles(self, hcps):
        """The fixture's players named as the round names them, with saved handicaps."""
        names = {r["player_index"]: r["name"] for r in self.cur.execute(
            "SELECT player_index, name FROM round_players WHERE round_id=?", (self.on,))}
        self.cur.execute("DELETE FROM gspro_profiles")
        for p, h in hcps.items():
            self.cur.execute("INSERT INTO gspro_profiles (file_id, file_mtime, name, hcp, use_gsphc, use_cloud) "
                             "VALUES (1, '2000-01-01T00:00:00+00:00', ?, ?, 0, 0)", (names[p], h))

    def test_a_saved_handicap_gives_pops_before_play_and_agrees_with_gspro(self):
        self.with_profiles({0: 0, 1: -3, 2: -8, 3: -25})
        r = self.hc(self.on)
        joe = r["players"][3]
        self.assertEqual(joe["source"], "profile")
        self.assertEqual(joe["hcp"], -25)
        self.assertEqual(len(joe["holes"]), 18)                       # every hole, played or not
        self.assertEqual(joe["holes"][7]["pops"], 2)                  # index 1
        self.assertIsNone(joe["holes"][7]["gspro_pops"])              # not played: GSPro has said nothing
        self.assertIsNone(joe["holes"][7]["net"])
        for p in (1, 2, 3):                                           # every pop GSPro logged is ours too
            for h, v in r["players"][p]["holes"].items():
                if v["gspro_pops"] is not None:
                    self.assertEqual(v["gspro_pops"], handicap.strokes_on_hole(
                        {1: -3, 2: -8, 3: -25}[p], dict(zip(range(1, 19), BRIGGS))[h]), (p, h))
        self.assertEqual(r["players"][0]["holes"][1]["pops"], 0)      # scratch: no strokes, no log line

    def test_net_is_gross_less_pops_on_finished_holes_only(self):
        self.with_profiles({0: 0, 1: -3, 2: -8, 3: -25})
        card = scorecard.compute(self.cur, self.on)
        r = handicap.compute(self.cur, self.on, card)
        e = r["players"][3]
        done = [h for h, s in card["scores"][3].items() if not s["in_progress"]]
        want = sum(card["scores"][3][h]["strokes"] - e["holes"][h]["pops"] for h in done)
        self.assertEqual(e["net_strokes"], want)
        self.assertEqual(e["net_holes"], len(done))
        for h, v in e["holes"].items():
            if h not in done:
                self.assertIsNone(v["net"])

    def test_gspro_wins_where_it_disagrees(self):
        self.with_profiles({0: 0, 1: -3, 2: -8, 3: 0})                # the profile says scratch, GSPro said 2
        r = self.hc(self.on)
        self.assertEqual(r["players"][3]["holes"][1]["pops"], 2)
        self.assertEqual(r["players"][3]["holes"][1]["source"], "gspro")
        self.assertEqual(r["players"][3]["holes"][7]["pops"], 0)      # not played: the profile's number

    def test_the_snapshot_in_effect_when_the_round_started_is_used(self):
        self.with_profiles({1: -3})
        self.cur.execute("UPDATE gspro_profiles SET file_mtime='2999-01-01T00:00:00+00:00'")   # saved after the round
        self.cur.execute("INSERT INTO gspro_profiles (file_id, file_mtime, name, hcp, use_gsphc, use_cloud) "
                         "SELECT 2, '2000-01-02T00:00:00+00:00', name, -10, 0, 0 FROM gspro_profiles")
        r = self.hc(self.on)
        self.assertEqual(r["players"][1]["hcp"], -10)


class Stored(unittest.TestCase):
    def test_derived_tables_follow_the_rules(self):
        conn = connect()
        cur = conn.cursor()
        prepare(cur, rounds(cur)[1])
        conn.commit()
        derive.refresh(conn)
        uid = {r["row_id"]: r["uid"] for r in cur.execute("SELECT row_id, uid FROM uid_index WHERE kind='round'")}
        off, on = rounds(cur)
        self.assertEqual(cur.execute("SELECT gspro_counts FROM context_round_handicap WHERE round_uid=?",
                                     (uid[off],)).fetchone()[0], 0)
        self.assertEqual(cur.execute("SELECT gspro_counts FROM context_round_handicap WHERE round_uid=?",
                                     (uid[on],)).fetchone()[0], 1)
        self.assertEqual([r["pops"] for r in cur.execute(
            "SELECT pops FROM context_pops WHERE round_uid=? AND player=3 AND hole<=5 ORDER BY hole", (uid[on],))],
            [2, 1, 1, 1, 2])
        conn.close()


if __name__ == "__main__":
    unittest.main()
