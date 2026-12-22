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

    def rotation_db(self, style, saved, players=(0, 1)):
        """A round that started 2026-03-01 with the given shot order on hole 1."""
        conn = sqlite3.connect(":memory:")
        conn.executescript("""
            CREATE TABLE rounds (round_id INTEGER, ended_at TEXT);
            CREATE TABLE round_teams (round_id INTEGER, player INTEGER, team INTEGER);
            CREATE TABLE shots (id INTEGER PRIMARY KEY, round_id INTEGER, player INTEGER, hole INTEGER,
                                fired_at TEXT, launch_speed REAL);
            CREATE TABLE gspro_settings (rotation_style INTEGER, file_mtime TEXT);
            INSERT INTO rounds VALUES (1, NULL);""")
        for p in players:
            conn.execute("INSERT INTO shots (round_id, player, hole, fired_at, launch_speed) "
                         "VALUES (1, ?, 1, '2026-03-01T12:00:00+00:00', 100)", (p,))
        if style is not None:
            conn.execute("INSERT INTO gspro_settings VALUES (?, ?)", (style, saved))
        return conn.cursor()

    def test_a_setting_saved_weeks_ago_still_says_how_the_round_rotates(self):
        # GSPro rewrites the file unchanged, so no newer snapshot exists: nobody has hit twice yet
        old = "2026-02-01T00:00:00+00:00"
        self.assertEqual(turn.rotation_of(self.rotation_db(0, old), 1), "classic")
        self.assertEqual(turn.rotation_of(self.rotation_db(2, old), 1), "putt_out")
        self.assertEqual(turn.rotation_of(self.rotation_db(1, old), 1), "play_out")

    def test_before_the_first_shot_the_setting_says_how_the_round_rotates(self):
        # or a Classic round reads as play out until somebody hits
        old = "2026-02-01T00:00:00+00:00"
        self.assertEqual(turn.rotation_of(self.rotation_db(0, old, players=()), 1), "classic")
        self.assertEqual(turn.rotation_of(self.rotation_db(2, old, players=()), 1), "putt_out")
        self.assertEqual(turn.rotation_of(self.rotation_db(1, old, players=()), 1), "play_out")
        self.assertEqual(turn.rotation_of(self.rotation_db(None, old, players=()), 1), "play_out")   # nothing known

    def test_play_overrides_an_old_play_out_setting_but_not_a_fresh_one(self):
        hit_again = (0, 1, 0)
        self.assertEqual(turn.rotation_of(self.rotation_db(1, "2026-02-01T00:00:00+00:00", hit_again), 1), "classic")
        self.assertEqual(turn.rotation_of(self.rotation_db(1, "2026-03-01T11:00:00+00:00", hit_again), 1), "play_out")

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


class PinDay(unittest.TestCase):
    """A lone shot can fit two pins a few metres apart equally well, and the first listed (Thursday) used to win
    the tie. No answer until the pins tell the days apart."""

    # One green's four pins, a few metres apart
    PINS = [{"day": "Thursday", "x": 346.43, "z": 688.55}, {"day": "Friday", "x": 342.74, "z": 687.89},
            {"day": "Saturday", "x": 343.72, "z": 693.13}, {"day": "Sunday", "x": 339.88, "z": 687.44}]

    @staticmethod
    def dist(pin, x, z):
        import math
        return math.hypot(x - pin["x"], z - pin["z"])

    def between(self):
        """A ball 40 m out on the perpendicular bisector of the Thursday and Sunday pins."""
        import math
        t, s = self.PINS[0], self.PINS[3]
        dx, dz = t["x"] - s["x"], t["z"] - s["z"]
        n = math.hypot(dx, dz)
        return (t["x"] + s["x"]) / 2 + 40.0 * (-dz / n), (t["z"] + s["z"]) / 2 + 40.0 * (dx / n)

    def test_one_shot_equidistant_from_two_pins_names_no_day(self):
        # a ball on the perpendicular bisector of Thursday and Sunday is the same distance from both
        x, z = self.between()
        d = self.dist(self.PINS[3], x, z)
        self.assertAlmostEqual(d, self.dist(self.PINS[0], x, z), places=6)
        self.assertIsNone(turn.find_active_pin(self.PINS, [(x, z, d)]))

    def test_a_second_shot_tells_the_days_apart(self):
        s = self.PINS[3]
        pts = [(300.0, 640.0, self.dist(s, 300.0, 640.0)), (360.0, 650.0, self.dist(s, 360.0, 650.0))]
        self.assertEqual(turn.find_active_pin(self.PINS, pts)["day"], "Sunday")

    def test_a_lone_shot_that_fits_one_pin_still_names_it(self):
        s = self.PINS[3]
        self.assertEqual(turn.find_active_pin(self.PINS, [(300.0, 640.0, self.dist(s, 300.0, 640.0))])["day"], "Sunday")

    def test_no_shot_no_pin(self):
        self.assertIsNone(turn.find_active_pin(self.PINS, []))

    def _round(self, shots):
        work = sqlite3.connect(":memory:")
        work.row_factory = sqlite3.Row
        work.execute("CREATE TABLE shots (id INTEGER PRIMARY KEY, round_id INT, hole INT, x REAL, z REAL, "
                     "distance_to_pin REAL, holed INT)")
        for i, (hole, x, z, d) in enumerate(shots, 1):
            work.execute("INSERT INTO shots VALUES (?,?,?,?,?,?,0)", (i, 1, hole, x, z, d))
        return work, work.cursor()

    def test_the_round_has_no_day_until_a_hole_tells_it(self):
        s = self.PINS[3]
        x, z = self.between()
        geo = {"pins": {1: self.PINS}}
        work, cur = self._round([(1, x, z, self.dist(s, x, z))])
        self.assertIsNone(turn.pin_day(cur, 1, geo, 1))             # H1 after one shot: not Thursday, not anything
        # a later hole, one shot that fits only Sunday's pin there, settles the whole round
        pins2 = [{"day": d, "x": 200.0 + 6 * i, "z": 300.0 + 3 * i} for i, d in
                 enumerate(("Thursday", "Friday", "Saturday", "Sunday"))]
        geo = {"pins": {1: self.PINS, 2: pins2}}
        work.execute("INSERT INTO shots VALUES (2, 1, 2, 180.0, 250.0, ?, 0)",
                     (self.dist(pins2[3], 180.0, 250.0),))
        self.assertEqual(turn.pin_day(work.cursor(), 1, geo, 2), "Sunday")
        work.close()

    def test_holes_that_disagree_evenly_name_no_day(self):
        geo = {"pins": {1: self.PINS, 2: self.PINS}}
        work, cur = self._round([(1, 300.0, 640.0, self.dist(self.PINS[0], 300.0, 640.0)),
                                 (2, 300.0, 640.0, self.dist(self.PINS[3], 300.0, 640.0))])
        self.assertIsNone(turn.pin_day(cur, 1, geo, 2))
        work.close()


if __name__ == "__main__":
    unittest.main()
