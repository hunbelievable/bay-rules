"""The switched dashboard returns exactly what the old, self-computing one did.

    python -m unittest tests.test_dashboard_view

tests/golden/dashboard.json is what the dashboard API's api_scoreboard and live_up_next returned, from the
old code that computed everything itself, for every fixture round as it ended and at several points part-way
through (see make_golden.py). This rebuilds each of those states, lets bay-rules process it, and asks the
switched API (which only reads context's tables) the same questions: the answers must be identical, key for
key. A pass means no page can see the switch; a failure is a changed answer on a page.
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import support  # noqa: E402
from support import FIXTURES  # noqa: E402
GOLDEN = HERE / "golden" / "dashboard.json"

if support.available:
    import derive  # noqa: E402
    import make_golden  # noqa: E402

TMP = None
BUILT = {}


def setUpModule():
    global TMP
    if not support.available:
        raise unittest.SkipTest("bay-capture is not beside this repo")
    TMP = Path(tempfile.mkdtemp())
    for name in FIXTURES:
        BUILT[name] = support.build(name, TMP)


def tearDownModule():
    if TMP:
        shutil.rmtree(TMP, ignore_errors=True)


def processed(db):
    """The database after bay-rules has worked through it, as the running service would."""
    conn = support.connect(db)
    derive.refresh(conn)
    conn.close()
    return db


class SameAsTheOldDashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.golden = json.loads(GOLDEN.read_text(encoding="utf-8"))

    def compare(self, name, state, db, expected):
        db, gkds = processed(db), BUILT[name][1]
        got = make_golden.view(db, gkds, name)
        for rid, want in expected.items():
            where = "%s / %s / round %s" % (name, state, rid)
            self.assertEqual(got[rid]["scoreboard"], want["scoreboard"], where + " scoreboard")
            # api_live_state shows no turn once a round has ended, so that is the answer a page sees.
            want_live = None if want["ended"] else want["live"]
            got_live = None if got[rid]["ended"] else got[rid]["live"]
            self.assertEqual(got_live, want_live, where + " live turn")

    def test_whole_rounds(self):
        for name in FIXTURES:
            self.compare(name, "whole", BUILT[name][0], self.golden[name]["whole"])

    def test_rounds_part_way_through(self):
        compared = 0
        for name in FIXTURES:
            for state, expected in self.golden[name].items():
                if state == "whole":
                    continue
                words = state.split()                       # "round R after shot S"
                copy = support.cut(BUILT[name][0], TMP, int(words[1]), int(words[4]))
                self.compare(name, state, copy, expected)
                compared += 1
        self.assertGreater(compared, 25)       # a vacuous pass would be a bug

    def test_the_golden_covers_what_pages_show(self):
        """The comparison above means little if the golden is thin: it must hold live turns, scramble team
        views, an unfinished hole, and every statistic."""
        seen = {"live": 0, "scramble_turn": 0, "teams": 0, "in_progress": 0, "skins": 0, "ctp": 0, "prox": 0,
                "timers": 0}
        for states in self.golden.values():
            for rounds in states.values():
                for e in rounds.values():
                    sb = e["scoreboard"]
                    if e["live"] and not e["ended"]:
                        seen["live"] += 1
                        seen["scramble_turn"] += e["live"]["rotation"] == "scramble"
                    seen["teams"] += bool(sb.get("teams"))
                    seen["in_progress"] += any(h["in_progress"] for p in sb["scores"].values() for h in p.values())
                    seen["skins"] += any(sb["skins_won"].values())
                    seen["ctp"] += bool(sb["ctp"])
                    seen["prox"] += any(sb["proximity"].values())
                    seen["timers"] += any(t["shots_timed"] for t in sb["timers"].values())
        self.assertEqual([k for k, v in seen.items() if not v], [], seen)


class NotReady(unittest.TestCase):
    """Without bay-rules having run, the pages are told so rather than shown an empty round."""

    def test_the_answer_says_so(self):
        name = "two_player_nine"
        src = support.connect(BUILT[name][0])
        rid0 = src.execute("SELECT round_id FROM rounds").fetchone()[0]
        sid0 = src.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id LIMIT 1 OFFSET 20", (rid0,)).fetchone()[0]
        src.close()
        db = support.cut(BUILT[name][0], TMP, rid0, sid0)                  # not processed by derive
        conn = support.connect(db)
        cur = conn.cursor()
        rid = cur.execute("SELECT round_id FROM rounds").fetchone()[0]
        got = support.api.api_scoreboard(cur, rid)
        self.assertEqual(got["context"], "not_ready")
        self.assertEqual((got["players"], got["scores"]), ([], {}))
        self.assertEqual(got["course"], cur.execute("SELECT course FROM rounds").fetchone()[0])
        self.assertIsNone(support.api.live_up_next(cur, rid, got["course"], {"id": 1}))
        conn.close()


if __name__ == "__main__":
    unittest.main()
