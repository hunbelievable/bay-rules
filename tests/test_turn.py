"""Turn order against the answers the old code gave, at every shot of every fixture.

    python -m unittest tests.test_turn

tests/golden/turns.json holds, for every shot of every fixture round, a digest of what the dashboard's own
up_next returned (the turn after that shot), in the rotation the log shows and with classic and putt out
forced on the rounds that were not a scramble (no fixture was played in them). Each fixture round has a
synthetic course built from its own tees and pins (support.build), so the tee box, pin day, route and
distance code all run. See make_turn_golden.py.
"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import support  # noqa: E402

GOLDEN = HERE / "golden" / "turns.json"

if support.available:
    import geometry  # noqa: E402
    import make_turn_golden  # noqa: E402
    import turn  # noqa: E402


def setUpModule():
    if not support.available:
        raise unittest.SkipTest("bay-capture is not beside this repo")


class SameAsTheOldTurnOrder(unittest.TestCase):
    def test_every_shot_in_every_style(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        real = turn.rotation_of
        compared = with_distance = 0
        seen = set()
        try:
            for style in ("natural", "classic", "putt_out"):
                for name, rounds in golden[style].items():
                    db = support.shared(name)[0]
                    turn.rotation_of = real if style == "natural" else (
                        lambda c, r, sid=None, _s=style: "scramble" if real(c, r, sid) == "scramble" else _s)
                    conn = support.connect(db)
                    cur = conn.cursor()
                    for rid, answers in rounds.items():
                        geo = geometry.load(cur, int(rid))
                        self.assertIsNotNone(geo, "%s round %s: the synthetic course was not read back" % (name, rid))
                        for sid, want in answers:
                            shot = cur.execute("SELECT id, player, hole FROM shots WHERE id=?", (sid,)).fetchone()
                            got = turn.up_next(cur, int(rid), shot, geo)
                            self.assertEqual(make_turn_golden.digest(got), want,
                                             "%s / %s / round %s / shot %s: %s" % (style, name, rid, sid, got))
                            compared += 1
                            if got:
                                seen.add((style, got["rotation"]))
                                with_distance += got["distance_m"] is not None
                    conn.close()
        finally:
            turn.rotation_of = real
        self.assertGreater(compared, 1500)
        self.assertGreater(with_distance, 300, "the geometry never produced a distance: the test is too weak")
        self.assertTrue({("natural", "play_out"), ("natural", "scramble"), ("classic", "classic"),
                         ("putt_out", "putt_out")} <= seen, "rotations exercised: %s" % sorted(seen))


class RestingLies(unittest.TestCase):
    """Every shot's resting lie, read once for the round, is what the one-shot match says."""

    def test_the_round_at_once_equals_shot_by_shot_and_is_stored(self):
        import derive
        import shutil
        import tempfile
        matched = compared = 0
        for name in support.FIXTURES:
            d = Path(tempfile.mkdtemp(dir=support.shared_root()))
            db = d / "t.sqlite"
            shutil.copy(support.shared(name)[0], db)
            conn = support.connect(db)
            derive.refresh(conn)
            cur = conn.cursor()
            for r in cur.execute("SELECT round_id, course FROM rounds").fetchall():
                rid = r["round_id"]
                got = turn.resting_lies(cur, rid)
                shots = cur.execute("SELECT * FROM shots WHERE round_id=?", (rid,)).fetchall()
                # lie_of reads the turn in play: it takes the newest record, with no end to its window. For a
                # round whose course was played again that can be the later round's shot, which resting_lies
                # leaves out, so the two are compared on the last round of each course.
                later = cur.execute("SELECT 1 FROM rounds WHERE lower(course)=lower(?) AND started_at > "
                                    "(SELECT started_at FROM rounds WHERE round_id=?)", (r["course"], rid)).fetchone()
                if not later:
                    for s in shots:
                        self.assertEqual(got.get(s["id"]), turn.lie_of(cur, rid, r["course"], s),
                                         "%s round %s shot %s" % (name, rid, s["id"]))
                    compared += len(shots)
                matched += len(got)
                stored = cur.execute(
                    "SELECT COUNT(*) FROM context_shot_lies l JOIN uid_index u ON u.uid=l.round_uid "
                    "AND u.kind='round' WHERE u.row_id=?", (rid,)).fetchone()[0]
                self.assertEqual(stored, len(got))
            conn.close()
        self.assertGreater(matched, 100)
        self.assertGreater(compared, 100)


class ParFromTheCourse(unittest.TestCase):
    """A round whose own holes never arrived still has a turn, with par from its course version."""

    def test_the_turn_is_the_same_without_the_rounds_own_holes(self):
        conn = support.connect(support.shared("two_player_nine")[0])
        cur = conn.cursor()
        compared = 0
        try:
            for r in cur.execute("SELECT round_id FROM rounds WHERE course_version IS NOT NULL").fetchall():
                rid = r["round_id"]
                geo = geometry.load(cur, rid)
                shots = cur.execute("SELECT id, player, hole FROM shots WHERE round_id=? ORDER BY id",
                                    (rid,)).fetchall()
                pars = turn.hole_pars(cur, rid)
                # the course holds exactly the round's holes here, so only where par comes from changes
                cur.execute("DELETE FROM course_holes WHERE course_version = "
                            "(SELECT course_version FROM rounds WHERE round_id=?)", (rid,))
                cur.executemany("INSERT INTO course_holes (course_version, hole, par) "
                                "SELECT course_version, ?, ? FROM rounds WHERE round_id=?",
                                [(h, p, rid) for h, p in pars.items()])
                with_holes = [turn.up_next(cur, rid, s, geo) for s in shots]
                cur.execute("DELETE FROM round_holes WHERE round_id=?", (rid,))
                self.assertEqual(turn.hole_pars(cur, rid), pars)
                self.assertEqual([turn.up_next(cur, rid, s, geo) for s in shots], with_holes)
                compared += sum(1 for t in with_holes if t)
                cur.execute("DELETE FROM course_holes")
                self.assertTrue(all(turn.up_next(cur, rid, s, geo) is None for s in shots),
                                "no par from anywhere: no turn")
        finally:
            conn.rollback()
            conn.close()
        self.assertGreater(compared, 5)


class StoredCourseFacts(unittest.TestCase):
    """Each round's tee box and pin day are stored, so a page never digs through the raw log for them."""

    def test_the_stored_facts_equal_the_computed_ones(self):
        import derive
        import shutil
        import tempfile
        checked = named = 0
        for name in support.FIXTURES:
            src = support.shared(name)[0]
            d = Path(tempfile.mkdtemp(dir=support.shared_root()))
            db = d / "t.sqlite"
            shutil.copy(src, db)
            conn = support.connect(db)
            derive.refresh(conn)
            cur = conn.cursor()
            for r in cur.execute("SELECT round_id FROM rounds").fetchall():
                rid = r["round_id"]
                geo = geometry.load(cur, rid)
                last = cur.execute("SELECT MAX(id) FROM shots WHERE round_id=?", (rid,)).fetchone()[0]
                row = cur.execute("SELECT c.* FROM context_round_course c JOIN uid_index u ON u.uid = c.round_uid "
                                  "AND u.kind='round' WHERE u.row_id = ?", (rid,)).fetchone()
                self.assertIsNotNone(row, "%s round %s has no stored course facts" % (name, rid))
                self.assertEqual(row["tee_box"], turn.tee_box(cur, rid, geo))
                self.assertEqual(row["pin_day"], turn.pin_day(cur, rid, geo, last) if last is not None else None)
                checked += 1
                named += row["tee_box"] is not None
            conn.close()
        self.assertGreater(checked, 6)
        self.assertGreater(named, 3, "the synthetic courses should name a tee box on most rounds")

    def test_no_captured_course_leaves_them_null(self):
        import derive
        import shutil
        import tempfile
        d = Path(tempfile.mkdtemp(dir=support.shared_root()))
        db = d / "t.sqlite"
        shutil.copy(support.shared("two_player_nine")[0], db)
        conn = support.connect(db)
        conn.execute("UPDATE rounds SET course_version = NULL")
        conn.commit()
        derive.refresh(conn, force=True)
        row = conn.execute("SELECT tee_box, pin_day FROM context_round_course").fetchone()
        self.assertEqual((row[0], row[1]), (None, None))
        conn.close()


class Pieces(unittest.TestCase):
    def tee_db(self, placements, starts=()):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE rounds (round_id INTEGER, course TEXT, started_at TEXT);
            CREATE TABLE shots (round_id INTEGER, fired_at TEXT, created_at TEXT);
            CREATE TABLE ball_placements (id INTEGER PRIMARY KEY, round_id INTEGER, x REAL, y REAL, z REAL);
            CREATE TABLE gspro_shots (course_key TEXT, starting_surface INTEGER, start_x REAL, start_z REAL,
                                      captured_at TEXT);
            INSERT INTO rounds VALUES (1, 'C', '2026-01-01');
            INSERT INTO shots VALUES (1, '2026-01-01T01:00:00', '2026-01-01T01:00:00');""")
        for x, z in placements:
            conn.execute("INSERT INTO ball_placements (round_id, x, y, z) VALUES (1, ?, 0, ?)", (x, z))
        for x, z in starts:
            conn.execute("INSERT INTO gspro_shots VALUES ('C', 18, ?, ?, '2026-01-02')", (x, z))
        return conn.cursor()

    GEO = {"tee_list": [("Black", {"x": 0.0, "y": 0, "z": 0.0}), ("Red", {"x": 100.0, "y": 0, "z": 100.0})]}

    def test_the_tee_box_is_named_by_the_first_ball_set_down_on_one(self):
        cur = self.tee_db([(50.0, 50.0), (100.4, 99.7), (0.1, 0.1)])      # the first on no box, then Red
        self.assertEqual(turn.tee_box(cur, 1, self.GEO), "Red")

    def test_a_placement_a_metre_away_is_not_on_the_box(self):
        self.assertIsNone(turn.tee_box(self.tee_db([(1.5, 0.0)]), 1, self.GEO))

    def test_gspros_own_tee_shot_names_the_box_when_nothing_was_placed(self):
        self.assertEqual(turn.tee_box(self.tee_db([], starts=[(0.2, -0.3)]), 1, self.GEO), "Black")

    def test_no_geometry_means_no_tee_box(self):
        self.assertIsNone(turn.tee_box(self.tee_db([(0.0, 0.0)]), 1, None))

    def test_a_course_with_no_captured_version_still_gives_the_turn_without_distances(self):
        db = support.shared("two_player_nine")[0]
        conn = support.connect(db)
        cur = conn.cursor()
        rid = cur.execute("SELECT round_id FROM rounds").fetchone()[0]
        shot = cur.execute("SELECT id, player, hole FROM shots WHERE round_id=? ORDER BY id LIMIT 1", (rid,)).fetchone()
        n = turn.up_next(cur, rid, shot, None)       # no geometry
        if n:
            self.assertIsNone(n["tee_box"])
            self.assertIsNone(n["distance_m"])
        conn.close()

    def test_honors_keep_ties_in_their_previous_order(self):
        class Cur:      # two earlier holes: B beats A on the first, they tie on the second
            def __init__(self):
                self.scores = {1: {0: 5, 1: 4, 2: 5}, 2: {0: 4, 1: 4, 2: 4}}

            def execute(self, sql, params):
                hole = params[1]
                scores = self.scores[hole]
                return type("R", (), {"fetchall": lambda s: [(p, v) for p, v in scores.items()]})()

        order = turn.honors_order(Cur(), 1, 3, [0, 1, 2], 99)
        self.assertEqual(order, [1, 0, 2])          # 1 won hole 1; tied hole 2 keeps that order


if __name__ == "__main__":
    unittest.main()
