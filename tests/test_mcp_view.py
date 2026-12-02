"""The MCP server's scorecard and match state, now read from this repo's tables.

    python -m unittest tests.test_mcp_view

tests/golden/mcp.json is what get_round_summary and get_match_state answered when the server scored for
itself (see make_mcp_golden.py). It ignored concessions: a conceded hole counted the strokes of the last
logged shot, and one fixture hole came out as 1 stroke for a player who scored 5. The tools now answer from
bay-rules, so every answer must be identical to the old one EXCEPT in conceded holes, where it must be
the conceded score the dashboard shows.
"""
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import support  # noqa: E402
from support import FIXTURES  # noqa: E402

GOLDEN = HERE / "golden" / "mcp.json"

if support.available:
    import derive  # noqa: E402
    import make_mcp_golden  # noqa: E402

SERVER = None


def setUpModule():
    global SERVER
    if not support.available:
        raise unittest.SkipTest("bay-capture is not beside this repo")
    SERVER = support.load_mcp_server()


def processed(db):
    conn = support.connect(db)
    derive.refresh(conn)
    conn.close()
    return db


def conceded(db):
    """{(round_id, player, hole): strokes} of every conceded hole, from the context tables."""
    conn = support.connect(db)
    try:
        return {(r["round_id"], r["player"], r["hole"]): r["strokes"] for r in conn.execute(
            "SELECT r.round_id, c.player, c.hole, c.strokes FROM context_scorecard c "
            "JOIN uid_index u ON u.uid = c.round_uid AND u.kind = 'round' "
            "JOIN rounds r ON r.round_id = u.row_id WHERE c.conceded = 1")}
    finally:
        conn.close()


class MatchesTheOldAnswers(unittest.TestCase):
    def test_every_state(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        compared = changed = moved_matches = 0
        for name in FIXTURES:
            base_db = support.shared(name)[0]
            for label, expected in golden[name].items():
                if label == "whole":
                    db = processed(base_db)
                else:
                    words = label.split()                    # "round R after shot S"
                    db = processed(support.cut(base_db, support.shared_root(), int(words[1]), int(words[4])))
                got = make_mcp_golden.answers(SERVER, db, [int(r) for r in expected])
                gave_up = conceded(db)
                for rid, want in expected.items():
                    where = "%s / %s / round %s" % (name, label, rid)
                    # A match result can turn on a conceded hole, so only a round with one may move.
                    if got[rid]["match"] != want["match"]:
                        self.assertTrue(any(k[0] == int(rid) for k in gave_up),
                                        where + " match state changed with no conceded hole")
                        moved_matches += 1
                    # The scorecard: the same, but for a conceded hole.
                    a, w = got[rid]["summary"], want["summary"]
                    if a == w:
                        compared += 1
                        continue
                    self.assertEqual((a["status"], a["players"]), (w["status"], w["players"]), where)
                    self.assertEqual(len(a["scorecard"]), len(w["scorecard"]), where)
                    for ra, rw in zip(a["scorecard"], w["scorecard"]):
                        for key in ra:
                            if ra[key] == rw[key]:
                                continue
                            self.assertTrue(key.endswith("_strokes"), "%s hole %s %s" % (where, ra["hole"], key))
                            player = int(key.split("_")[1])
                            owed = gave_up.get((int(rid), player, ra["hole"]))
                            self.assertEqual(ra[key], owed, "%s hole %s player %s is not a conceded hole"
                                             % (where, ra["hole"], player))
                            changed += 1
                    compared += 1
        self.assertGreater(compared, 30)           # rounds, in 38 states
        self.assertGreater(changed, 0, "the fixtures hold conceded holes: the exception must be exercised")


class NotReady(unittest.TestCase):
    def setUp(self):
        name = "two_player_nine"
        src = support.connect(support.shared(name)[0])
        self.rid = src.execute("SELECT round_id FROM rounds").fetchone()[0]
        sid = src.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id LIMIT 1 OFFSET 20", (self.rid,)).fetchone()[0]
        src.close()
        self.db = support.cut(support.shared(name)[0], support.shared_root(), self.rid, sid)   # not processed
        # an older database: no context tables at all
        conn = support.connect(self.db)
        for t in ("context_rounds", "context_scorecard"):
            conn.execute("DROP TABLE IF EXISTS %s" % t)
        conn.commit()
        conn.close()
        SERVER.DB_PATH = Path(self.db)

    def test_both_tools_say_so_instead_of_guessing(self):
        for tool in (SERVER.get_round_summary, SERVER.get_match_state):
            out = tool(self.rid)
            self.assertEqual(out["status"], "context_not_ready", tool.__name__)
            self.assertIn("context_service.py", out["reason"])

    def test_no_shots_and_wrong_player_count_are_still_answered_without_it(self):
        conn = support.connect(self.db)
        conn.execute("DELETE FROM shots WHERE round_id=? AND player=1", (self.rid,))
        conn.commit()
        conn.close()
        self.assertEqual(SERVER.get_match_state(self.rid)["status"], "unsupported")      # one player


if __name__ == "__main__":
    unittest.main()
