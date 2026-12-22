"""The scorecard against the code it replaces, on every fixture of bay-capture.

    python -m unittest discover -s tests -t .

Databases are built by that repo's real projector from its scrubbed fixtures, so it must sit
beside this one. No GSPro needed. The parity test is the safety net for the extraction: the
scores, in-progress flags and concessions must equal what the dashboard API computes today.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIBLING = ROOT.parent / "bay-capture"
sys.path.insert(0, str(ROOT))
os.environ["GSPRO_CONTEXT_CONFIG"] = str(Path(__file__).parent / "no_such_override.toml")

import derive  # noqa: E402
import events  # noqa: E402
import names  # noqa: E402
import pace  # noqa: E402
import scorecard  # noqa: E402
import stats  # noqa: E402

try:
    sys.path[:0] = [str(SIBLING / "tests"), str(SIBLING), str(SIBLING / "dashboard")]
    import run_fixtures  # noqa: E402
except ImportError:
    run_fixtures = None

FIXTURES = ["back_to_back", "gimmes_mulligans", "real_putts", "reset_round", "scramble", "two_player_nine"]
TMP = None
DBS = {}


def setUpModule():
    global TMP
    if run_fixtures is None:
        raise unittest.SkipTest("bay-capture is not beside this repo")
    TMP = Path(tempfile.mkdtemp())
    for name in FIXTURES:
        d = TMP / name
        d.mkdir()
        db = d / "t.sqlite"
        run_fixtures.load(SIBLING / "tests" / "fixtures" / name, db)
        run_fixtures.project(run_fixtures.write_config(d, db))
        DBS[name] = db


def tearDownModule():
    if TMP:
        shutil.rmtree(TMP, ignore_errors=True)


def connect(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


class Stats(unittest.TestCase):
    def test_a_shot_by_a_player_the_card_does_not_list_yet_is_left_out(self):
        # 2026-12-18: the first tee shot was stored before the card listed its player; KeyError 0 ended the service
        conn = connect(DBS["two_player_nine"])
        cur = conn.cursor()
        rid = cur.execute("SELECT round_id FROM rounds ORDER BY round_id LIMIT 1").fetchone()[0]
        card = scorecard.compute(cur, rid)
        gone = card["players"][0]
        with mock.patch.object(stats, "_gspro_shots", return_value=[]):   # no GSPro record: the stored shots answer
            out = stats.compute(cur, rid, card | {"players": [p for p in card["players"] if p != gone]})
        self.assertNotIn(gone, out["fir"])
        self.assertNotIn(gone, out["gir"])
        conn.close()


class Events(unittest.TestCase):
    def fresh(self, name):
        d = Path(tempfile.mkdtemp(dir=TMP))
        shutil.copy(DBS[name], d / "t.sqlite")
        return d / "t.sqlite"

    def log(self, conn):
        return [dict(r) for r in conn.execute("SELECT * FROM context_events ORDER BY seq")]

    def count(self, conn, kind):
        return conn.execute("SELECT COUNT(*) FROM context_events WHERE kind=?", (kind,)).fetchone()[0]

    def test_a_round_becomes_its_events(self):
        conn = connect(self.fresh("scramble"))          # has hazard and team-pick dialogs
        derive.refresh(conn)
        shots = conn.execute("SELECT COUNT(*) FROM shots").fetchone()[0]
        self.assertEqual(self.count(conn, "round.started"), 1)
        self.assertEqual(self.count(conn, "round.ended"), 1)
        self.assertEqual(self.count(conn, "shot.recorded"), shots)
        finished = conn.execute("SELECT COUNT(*) FROM context_scorecard WHERE in_progress = 0").fetchone()[0]
        self.assertEqual(self.count(conn, "hole.completed"), finished)
        prompts = conn.execute("SELECT COUNT(*), COUNT(closed_at) FROM screen_prompts").fetchone()
        self.assertGreater(prompts[0], 0)
        self.assertEqual(self.count(conn, "prompt.opened"), prompts[0])
        self.assertEqual(self.count(conn, "prompt.closed"), prompts[1])
        conn.close()

    def test_events_arrive_in_the_order_things_happened(self):
        conn = connect(self.fresh("two_player_nine"))
        derive.refresh(conn)
        log = self.log(conn)
        times = [e["at"] for e in log]
        self.assertEqual(times, sorted(times))
        self.assertEqual(log[0]["kind"], "round.started")
        self.assertEqual(log[-1]["kind"], "round.ended")
        self.assertEqual([e["seq"] for e in log], list(range(1, len(log) + 1)))
        # Nothing internal leaks: ids are UUIDs, not row numbers.
        shot = next(e for e in log if e["kind"] == "shot.recorded")
        self.assertEqual(len(json.loads(shot["data"])["shot_id"]), 36)
        self.assertEqual(len(shot["round_uid"]), 36)
        conn.close()

    def test_a_resting_surface_is_said_once_it_is_known(self):
        conn = connect(self.fresh("two_player_nine"))
        conn.execute("UPDATE rounds SET ended_at = NULL")
        conn.commit()
        derive.refresh(conn)
        rid, uid = conn.execute("SELECT r.round_id, u.uid FROM rounds r JOIN uid_index u "
                                "ON u.kind='round' AND u.row_id=r.round_id").fetchone()
        import turn
        lies = turn.resting_lies(conn.cursor(), rid)
        self.assertTrue(lies)                                        # the fixture has GSPro's own records
        uids = {r[0]: r[1] for r in conn.execute("SELECT row_id, uid FROM uid_index WHERE kind='shot'")}
        rested = {d["shot_id"]: d["resting_surface"] for d in
                  (json.loads(e["data"]) for e in self.log(conn) if e["kind"] == "shot.rested")}
        self.assertEqual(rested, {uids[sid]: v for sid, v in lies.items()})
        # a surface that arrives later: said once, by shot.rested alone
        conn.execute("DELETE FROM context_events WHERE kind='shot.rested'")
        card = scorecard.compute(conn.cursor(), rid)
        first = conn.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id LIMIT 1", (rid,)).fetchone()[0]
        events.for_round(conn, rid, uid, card, None, (), {first: "fairway"})
        events.for_round(conn, rid, uid, card, None, (), {first: "fairway"})
        got = [json.loads(e["data"]) for e in self.log(conn) if e["kind"] == "shot.rested"]
        self.assertEqual([d["resting_surface"] for d in got], ["fairway"])
        conn.close()

    def test_an_ended_round_gets_no_resting_surface_events(self):
        conn = connect(self.fresh("two_player_nine"))
        derive.refresh(conn)                                         # the first pass writes round.ended
        conn.execute("DELETE FROM context_events WHERE kind = 'shot.rested'")
        rid, uid = conn.execute("SELECT r.round_id, u.uid FROM rounds r JOIN uid_index u "
                                "ON u.kind='round' AND u.row_id=r.round_id").fetchone()
        first = conn.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id LIMIT 1", (rid,)).fetchone()[0]
        events.for_round(conn, rid, uid, scorecard.compute(conn.cursor(), rid), None, (), {first: "fairway"})
        self.assertEqual(self.count(conn, "shot.rested"), 0)
        conn.close()

    def test_deriving_again_adds_nothing(self):
        conn = connect(self.fresh("two_player_nine"))
        derive.refresh(conn)
        before = self.log(conn)
        derive.refresh(conn, force=True)
        self.assertEqual(self.log(conn), before)
        conn.close()

    def test_events_survive_a_replay_with_the_same_sequence(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        derive.refresh(conn)
        before = [(e["seq"], e["kind"], e["natural_key"]) for e in self.log(conn)]
        conn.close()
        cfg = Path(db).parent / "config.toml"
        cfg.write_text("[paths]\ndb = '%s'\ngspro_courses = '%s'\n"
                       % (Path(db).as_posix(), (Path(db).parent / "none").as_posix()), encoding="utf-8")
        env = dict(os.environ, GSPRO_SIM_CONFIG=str(cfg), PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, str(SIBLING / "mcp" / "projector.py"), "--replay", "--once"],
                           cwd=str(SIBLING), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        conn = connect(db)
        derive.refresh(conn)
        self.assertEqual([(e["seq"], e["kind"], e["natural_key"]) for e in self.log(conn)], before)
        conn.close()

    def test_the_turn_changes_only_while_a_round_is_live(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        derive.refresh(conn)
        self.assertEqual(self.count(conn, "turn.changed"), 0)          # ended: nobody is up
        conn.close()
        conn = connect(self.fresh("two_player_nine"))
        conn.execute("UPDATE rounds SET ended_at = NULL")
        for t in ("shots", "hole_events", "hole_putts"):
            conn.execute("DELETE FROM %s WHERE hole > 4" % t)
        conn.commit()
        derive.refresh(conn)
        self.assertEqual(self.count(conn, "turn.changed"), 1)
        self.assertEqual(self.count(conn, "round.ended"), 0)
        turn_event = conn.execute("SELECT data FROM context_events WHERE kind='turn.changed'").fetchone()[0]
        self.assertEqual(set(json.loads(turn_event)), {"hole", "player", "rotation", "on_tee", "shot_number", "source", "penalty"})
        conn.close()

    def test_a_vanished_round_keeps_its_history(self):
        conn = connect(self.fresh("two_player_nine"))
        derive.refresh(conn)
        n = conn.execute("SELECT COUNT(*) FROM context_events").fetchone()[0]
        conn.execute("DELETE FROM uid_index WHERE kind='round'")
        conn.commit()
        derive.refresh(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM context_events").fetchone()[0], n)
        conn.close()


class ProximityBands(unittest.TestCase):
    """distance_to_pin is metres and the bands are yards: the start distance is converted first."""

    def run_shots(self, starts_m):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE shots (round_id, player, hole, score, distance_to_pin)")
        for i, d in enumerate(starts_m):           # each start on its own hole, then a shot that left 5 m
            conn.execute("INSERT INTO shots VALUES (1, 0, ?, 0, ?)", (i + 1, d))
            conn.execute("INSERT INTO shots VALUES (1, 0, ?, 1, 5.0)", (i + 1,))
        return stats.proximity(conn.cursor(), 1).get(0, {})

    def test_a_distance_goes_in_the_band_of_its_yards(self):
        got = self.run_shots([140.0])               # 140 m is 153.1 yd: not the 125-150 band it used to fall in
        self.assertEqual(list(got), [(150, 175)])
        got = self.run_shots([137.0])               # 137 m is 149.8 yd: just under 150
        self.assertEqual(list(got), [(125, 150)])

    def test_the_edges_are_yards(self):
        edge = 150 / 1.0936133                      # 150 yd in metres
        self.assertEqual(list(self.run_shots([edge - 0.01])), [(125, 150)])
        self.assertEqual(list(self.run_shots([edge + 0.01])), [(150, 175)])

    def test_the_lowest_band_starts_at_ten_yards_not_ten_metres(self):
        self.assertEqual(list(self.run_shots([9.5])), [(10, 30)])      # 10.4 yd: counted (was dropped as < 10 m)
        self.assertEqual(self.run_shots([9.0]), {})                    # 9.8 yd: under the first band
        self.assertEqual(list(self.run_shots([205.0])), [(200, 225)])  # 224.2 yd: the last band
        self.assertEqual(self.run_shots([206.0]), {})                  # 225.3 yd: beyond it

    def test_averages_stay_in_metres_and_shots_are_counted(self):
        got = self.run_shots([100.0, 101.0])                           # both 109-110 yd: one band, 5 m left each
        self.assertEqual(got, {(100, 125): {"average": 5.0, "shots": 2}})


class PaceRules(unittest.TestCase):
    def test_the_rules_on_a_hand_made_round(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE shots (round_id, player, hole, score, fired_at, created_at)")
        T = lambda s: "2026-01-01T00:%02d:%02d+00:00" % (s // 60, s % 60)  # noqa: E731
        # A fires at 0:00, lands 0:05. B fires at 0:15 (10 s after), lands 0:20. A fires at 0:50 (30 s
        # after B landed), lands 0:55. B fires 20 minutes later: a pause, not preparation.
        for p, f, c in ((0, 0, 5), (1, 15, 20), (0, 50, 55)):
            conn.execute("INSERT INTO shots VALUES (1, ?, 1, 0, ?, ?)", (p, T(f), T(c)))
        conn.execute("INSERT INTO shots VALUES (1, 1, 2, 0, ?, ?)", ("2026-01-01T00:20:00+00:00", "2026-01-01T00:20:05+00:00"))
        out = pace.compute(conn.cursor(), 1, [0, 1, 2])
        self.assertEqual(out[0], {"avg_prep_s": 30.0, "max_prep_s": 30.0, "total_prep_s": 30.0,
                                  "shots_timed": 1, "last_fired_at": T(50)})
        self.assertEqual(out[1]["shots_timed"], 1)                   # the 20 minute gap is left out
        self.assertEqual(out[1]["avg_prep_s"], 10.0)
        self.assertEqual(out[2], {"avg_prep_s": None, "max_prep_s": None, "total_prep_s": None,
                                  "shots_timed": 0, "last_fired_at": None})     # nobody to time


class Totals(unittest.TestCase):
    def test_totals_skip_unfinished_holes(self):
        conn = connect(DBS["two_player_nine"])
        cur = conn.cursor()
        rid = cur.execute("SELECT round_id FROM rounds").fetchone()[0]
        card = scorecard.compute(cur, rid)
        for p, t in card["totals"].items():
            done = [e for e in card["scores"][p].values() if not e["in_progress"]]
            self.assertEqual(t["holes_finished"], len(done))
            self.assertEqual(t["strokes"], sum(e["strokes"] for e in done))
        # An unfinished hole has strokes so far but no to-par.
        for holes in card["scores"].values():
            for e in holes.values():
                if e["in_progress"]:
                    self.assertIsNone(e["to_par"])
        conn.close()


class Derived(unittest.TestCase):
    def fresh(self, name):
        d = Path(tempfile.mkdtemp(dir=TMP))
        shutil.copy(DBS[name], d / "t.sqlite")
        return d / "t.sqlite"

    def test_refresh_writes_then_settles(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        done, gone = derive.refresh(conn)
        self.assertEqual((done, gone), (1, 0))
        n = conn.execute("SELECT COUNT(*) FROM context_scorecard").fetchone()[0]
        self.assertGreater(n, 10)
        self.assertEqual(derive.refresh(conn), (0, 0))        # nothing changed: nothing recomputed
        self.assertEqual(derive.refresh(conn, force=True), (1, 0))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM context_scorecard").fetchone()[0], n)
        conn.close()

    def test_stats_are_stored(self):
        db = self.fresh("scramble")
        conn = connect(db)
        derive.refresh(conn)
        rounds = conn.execute("SELECT COUNT(*) FROM context_round_stats").fetchone()[0]
        self.assertEqual(rounds, 1)
        players = conn.execute("SELECT COUNT(*) FROM context_player_stats").fetchone()[0]
        self.assertEqual(players, conn.execute("SELECT COUNT(DISTINCT player) FROM context_totals").fetchone()[0])
        self.assertGreater(conn.execute("SELECT COUNT(*) FROM context_hole_winners").fetchone()[0], 0)
        # A scramble's hole winners are teams.
        self.assertEqual(conn.execute("SELECT DISTINCT winner_is_team FROM context_hole_winners").fetchall()[0][0], 1)
        conn.close()

    def test_the_turn_is_stored_only_while_a_round_is_live(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        conn.execute("UPDATE rounds SET ended_at = NULL")       # reopen it part-way through: a turn is in play
        for t in ("shots", "hole_events", "hole_putts"):
            conn.execute("DELETE FROM %s WHERE hole > 4" % t)
        conn.commit()
        derive.refresh(conn)
        turns = conn.execute("SELECT * FROM context_turn").fetchall()
        self.assertEqual(len(turns), 1)
        t = turns[0]
        self.assertIn(t["rotation"], ("classic", "putt_out", "play_out", "scramble"))
        order = conn.execute("SELECT player, done FROM context_turn_order ORDER BY position").fetchall()
        self.assertGreater(len(order), 1)
        self.assertIn(t["player"], [o["player"] for o in order])
        conn.close()
        db = self.fresh("two_player_nine")           # as it was, ended: nobody is up
        conn = connect(db)
        derive.refresh(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM context_turn").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM context_turn_order").fetchone()[0], 0)
        conn.close()

    def test_pace_is_stored(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        derive.refresh(conn)
        rows = conn.execute("SELECT * FROM context_pace").fetchall()
        self.assertEqual(len(rows), conn.execute("SELECT COUNT(*) FROM context_totals").fetchone()[0])
        self.assertGreater(sum(r["shots_timed"] for r in rows), 5)
        conn.close()

    def test_the_renamed_proximity_table_is_migrated_and_recomputed(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        derive.refresh(conn)
        n = conn.execute("SELECT COUNT(*) FROM context_proximity").fetchone()[0]
        self.assertGreater(n, 0)
        # An older database: the table has the old column names and the round is up to date.
        conn.execute("DROP TABLE context_proximity")
        conn.execute("CREATE TABLE context_proximity (round_uid TEXT NOT NULL, player INTEGER NOT NULL, "
                     "band_lo INTEGER NOT NULL, band_hi INTEGER NOT NULL, average_left_m REAL NOT NULL, "
                     "shots INTEGER NOT NULL, PRIMARY KEY (round_uid, player, band_lo))")
        conn.commit()
        conn.close()
        conn = connect(db)
        self.assertEqual(derive.refresh(conn), (1, 0))             # recomputed though nothing in the data changed
        cols = [r[1] for r in conn.execute("PRAGMA table_info(context_proximity)")]
        self.assertIn("band_from_yd", cols)
        self.assertNotIn("band_lo", cols)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM context_proximity").fetchone()[0], n)
        conn.close()

    def test_a_new_rules_version_recomputes_every_round(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        derive.refresh(conn)
        self.assertEqual(derive.refresh(conn), (0, 0))
        old = derive.RULES_VERSION
        derive.RULES_VERSION = old + 1
        try:
            self.assertEqual(derive.refresh(conn), (1, 0))         # a rule changed: same data, recomputed
        finally:
            derive.RULES_VERSION = old
        conn.close()

    def test_a_changed_round_is_recomputed(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        derive.refresh(conn)
        conn.execute("DELETE FROM hole_events WHERE id = (SELECT MAX(id) FROM hole_events)")
        conn.commit()
        self.assertEqual(derive.refresh(conn)[0], 1)
        conn.close()

    def test_rows_follow_a_replay(self):
        """A projector --replay clears and rebuilds the projections. The round gets its uid back
        and its row ids change, so the next pass recomputes it and must land on the same rows."""
        db = self.fresh("two_player_nine")
        conn = connect(db)
        derive.refresh(conn)
        before = [tuple(r) for r in conn.execute("SELECT * FROM context_scorecard ORDER BY 1,2,3")]
        conn.close()
        cfg = Path(db).parent / "config.toml"
        cfg.write_text("[paths]\ndb = '%s'\ngspro_courses = '%s'\n"
                       % (Path(db).as_posix(), (Path(db).parent / "none").as_posix()), encoding="utf-8")
        env = dict(os.environ, GSPRO_SIM_CONFIG=str(cfg), PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, str(SIBLING / "mcp" / "projector.py"), "--replay", "--once"],
                           cwd=str(SIBLING), env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        conn = connect(db)
        self.assertEqual(derive.refresh(conn), (1, 0))
        after = [tuple(r) for r in conn.execute("SELECT * FROM context_scorecard ORDER BY 1,2,3")]
        self.assertEqual(before, after)
        self.assertEqual(derive.refresh(conn), (0, 0))      # and then settles
        conn.close()

    def test_a_vanished_round_is_dropped(self):
        db = self.fresh("two_player_nine")
        conn = connect(db)
        derive.refresh(conn)
        conn.execute("DELETE FROM uid_index WHERE kind='round'")
        conn.commit()
        self.assertEqual(derive.refresh(conn), (0, 1))
        for t in derive.DERIVED:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0], 0)
        conn.close()

    def test_a_later_shot_on_the_course_leaves_the_earlier_round_alone(self):
        """back_to_back is two rounds on one course. Every record GSPro wrote for the second used to count
        for the first as well, so each live shot recomputed every round ever played there."""
        db = self.fresh("back_to_back")
        conn = connect(db)
        derive.refresh(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(gspro_shots)")]
        one = dict(conn.execute("SELECT * FROM gspro_shots ORDER BY captured_at DESC LIMIT 1").fetchone())
        one.update(shot_id="one-more", captured_at="2100-01-01T00:00:00+00:00")
        conn.execute("INSERT INTO gspro_shots (%s) VALUES (%s)" % (",".join(cols), ",".join("?" * len(cols))),
                     [one[c] for c in cols])
        conn.commit()
        self.assertEqual(derive.refresh(conn), (1, 0))        # the later round only
        conn.close()

    def test_a_pass_can_look_at_some_rounds_only(self):
        db = self.fresh("back_to_back")
        conn = connect(db)
        ids = [r[0] for r in conn.execute("SELECT round_id FROM rounds ORDER BY started_at")]
        self.assertEqual(derive.refresh(conn, only=ids[1:]), (1, 0))
        self.assertEqual(derive.refresh(conn, only=ids[1:]), (0, 0))
        self.assertEqual(derive.refresh(conn), (1, 0))        # the other was still to do, and nothing was dropped
        conn.close()

    def test_projected_tables_are_never_written(self):
        db = self.fresh("scramble")
        conn = connect(db)
        tables = ["rounds", "shots", "hole_events", "hole_putts", "round_teams", "round_holes"]
        snap = lambda: {t: [tuple(r) for r in conn.execute("SELECT * FROM %s ORDER BY 1,2" % t)]  # noqa: E731
                        for t in tables}
        before = snap()
        derive.refresh(conn, force=True)
        self.assertEqual(snap(), before)
        conn.close()


def rounds_db(starts, shots):
    """A bare database: rounds {id: start} and the shots [(round id, time)] in the order they were taken."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE rounds (round_id INTEGER, started_at TEXT)")
    conn.execute("CREATE TABLE shots (id INTEGER PRIMARY KEY, round_id INTEGER, created_at TEXT)")
    conn.executemany("INSERT INTO rounds VALUES (?,?)", starts.items())
    conn.executemany("INSERT INTO shots (round_id, created_at) VALUES (?,?)", shots)
    return conn


def at(hour, minute=0):
    return "2026-01-01T%02d:%02d:00+00:00" % (hour, minute)


class RecordsEnd(unittest.TestCase):
    def test_it_is_the_next_rounds_start_unless_the_round_went_on(self):
        conn = rounds_db({1: at(9), 2: at(12), 3: at(13)}, [(1, at(10)), (2, at(14)), (3, at(13, 5))])
        cur = conn.cursor()
        self.assertEqual(names.records_end(cur, 1), at(12))
        self.assertEqual(names.records_end(cur, 2), at(14, 10))        # played on after round 3 had started
        self.assertEqual(names.records_end(cur, 3), names.OPEN)        # nothing later: no limit
        conn.close()


class Due(unittest.TestCase):
    def test_the_rounds_in_play_every_pass_and_the_rest_in_turn(self):
        conn = rounds_db({n: at(n) for n in range(1, 11)}, [(2, at(2))])     # round 2 was resumed
        cur = conn.cursor()
        seen, position = set(), 0
        for _ in range(3):
            look, position = derive.due(cur, position, 2)
            self.assertEqual(look[:4], [2, 8, 9, 10])         # oldest first
            seen.update(look)
        self.assertEqual(seen, set(range(1, 11)))
        self.assertEqual(derive.due(cur, position, 2)[0], derive.due(cur, 0, 2)[0])        # and round again
        conn.close()


if __name__ == "__main__":
    unittest.main()
