"""The live turn from GSPro's event stream (feed.py), and the club and screen events (events.live_readings), on a
real fixture round reopened part-way through.

Needs bay-capture beside this repo.
"""
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.support import SIBLING, connect, run_fixtures

import derive
import events
import feed

TMP = None
DB = None
RAW = """CREATE TABLE IF NOT EXISTS raw_streamer_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, payload TEXT, received_at TEXT NOT NULL)"""


def setUpModule():
    global TMP, DB
    if run_fixtures is None:
        raise unittest.SkipTest("bay-capture is not beside this repo")
    TMP = Path(tempfile.mkdtemp())
    DB = TMP / "t.sqlite"
    run_fixtures.load(SIBLING / "tests" / "fixtures" / "two_player_nine", DB)
    run_fixtures.project(run_fixtures.write_config(TMP, DB))


def tearDownModule():
    if TMP:
        shutil.rmtree(TMP, ignore_errors=True)


class RoundInPlay(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp(dir=TMP))
        shutil.copy(DB, d / "t.sqlite")
        self.conn = connect(d / "t.sqlite")
        self.addCleanup(self.conn.close)
        c = self.conn
        c.execute("UPDATE rounds SET ended_at = NULL")          # a round in play, on hole 4
        for t in ("shots", "hole_events", "hole_putts"):
            c.execute("DELETE FROM %s WHERE hole > 4" % t)
        c.execute(RAW)
        c.commit()
        last = c.execute("SELECT fired_at, created_at FROM shots ORDER BY id DESC LIMIT 1").fetchone()
        self.last_at = events.epoch(last["fired_at"])
        self.names = {r["player_index"]: r["name"] for r in c.execute("SELECT player_index, name FROM round_players")}
        self.uid = c.execute("SELECT uid FROM uid_index WHERE kind='round'").fetchone()[0]


class LiveTurn(RoundInPlay):
    def raw(self, kind="msg"):
        return self.conn.execute("INSERT INTO raw_streamer_events (kind, payload, received_at) VALUES (?, '{}', '')",
                                 (kind,)).lastrowid

    def player_up(self, player, hole, stroke, after_s=3.0):
        rid = self.raw()
        self.conn.execute("INSERT INTO streamer_turns (raw_id, at, player, seat, hole, stroke, surface, distance_m) "
                          "VALUES (?,?,?,?,?,?,'fairway',100.0)",
                          (rid, self.last_at + after_s, self.names[player], player + 1, hole, stroke))
        self.conn.commit()
        return rid

    def turn(self):
        return self.conn.execute("SELECT * FROM context_turn").fetchone()

    def turn_events(self):
        return [json.loads(r[0]) for r in self.conn.execute(
            "SELECT data FROM context_events WHERE kind='turn.changed' ORDER BY seq")]

    def test_without_a_feed_the_log_rules_stand(self):
        derive.refresh(self.conn)
        self.assertEqual(self.turn()["source"], "log")
        self.assertEqual(self.turn_events()[-1]["source"], "log")

    def test_the_feed_names_who_is_up_and_the_stroke(self):
        derive.refresh(self.conn)
        log = self.turn()
        other = 1 - log["player"]
        self.player_up(other, log["hole"], 7)
        self.assertEqual(derive.refresh(self.conn)[0], 1)        # the feed's message alone recomputes the round
        t = self.turn()
        self.assertEqual((t["source"], t["player"], t["hole"], t["shot_number"]), ("feed", other, log["hole"], 7))
        order = self.conn.execute("SELECT player FROM context_turn_order ORDER BY position").fetchall()
        self.assertEqual(order[0][0], other)
        said = self.turn_events()
        self.assertEqual(len(said), 2)                           # the log's answer, then the feed's correction
        self.assertEqual((said[-1]["player"], said[-1]["source"]), (other, "feed"))
        self.assertEqual(derive.refresh(self.conn, force=True)[0], 1)
        self.assertEqual(len(self.turn_events()), 2)             # deriving again adds nothing

    def test_a_feed_agreeing_with_the_log_only_gives_the_stroke(self):
        derive.refresh(self.conn)
        log = self.turn()
        self.player_up(log["player"], log["hole"], log["shot_number"])
        derive.refresh(self.conn)
        t = self.turn()
        self.assertEqual(t["source"], "feed")
        self.assertEqual({k: t[k] for k in ("distance_m", "lie", "tee_box")},
                         {k: log[k] for k in ("distance_m", "lie", "tee_box")})
        self.assertEqual(len(self.turn_events()), 1)             # same answer: no new event

    def test_a_closed_connection_falls_back_to_the_log(self):
        derive.refresh(self.conn)
        log = self.turn()
        self.player_up(1 - log["player"], log["hole"], 7)
        derive.refresh(self.conn)
        self.raw("closed")
        self.conn.commit()
        derive.refresh(self.conn)
        t = self.turn()
        self.assertEqual((t["source"], t["player"]), ("log", log["player"]))
        said = self.turn_events()
        self.assertEqual([e["source"] for e in said], ["log", "feed", "log"])   # back to the log's answer, said again

    def test_a_feed_behind_the_log_is_not_used(self):
        derive.refresh(self.conn)
        log = self.turn()
        self.player_up(1 - log["player"], log["hole"], 7, after_s=-60)
        derive.refresh(self.conn)
        self.assertEqual((self.turn()["source"], self.turn()["player"]), ("log", log["player"]))

    def test_an_ended_round_has_no_feed_turn(self):
        self.player_up(0, 4, 3)
        self.conn.execute("UPDATE rounds SET ended_at = '2026-09-27T17:51:38+00:00'")
        self.conn.commit()
        derive.refresh(self.conn)
        self.assertIsNone(self.turn())
        self.assertIsNone(feed.live(self.conn.cursor(), self.conn.execute("SELECT round_id FROM rounds").fetchone()[0]))

    def test_an_open_penalty_makes_the_penalized_player_up(self):
        derive.refresh(self.conn)
        log = self.turn()
        who = 1 - log["player"]
        self.player_up(log["player"], log["hole"], 3, after_s=1)
        pid = self.raw()
        self.conn.execute("INSERT INTO streamer_penalties (raw_id, kind, opened_at, player, seat, hole, stroke) "
                          "VALUES (?, 'hazard', ?, ?, ?, ?, 2)", (pid, self.last_at + 2, self.names[who], who + 1,
                                                                  log["hole"]))
        self.conn.commit()
        derive.refresh(self.conn)
        t = self.turn()
        self.assertEqual((t["player"], t["penalty"], t["shot_number"]), (who, "hazard", None))
        self.assertEqual(self.turn_events()[-1]["penalty"]["kind"], "hazard")
        opened = self.conn.execute("SELECT data FROM context_events WHERE kind='penalty.opened'").fetchall()
        self.assertEqual(len(opened), 1)
        self.assertEqual(json.loads(opened[0][0])["player"], who)

        self.conn.execute("UPDATE streamer_penalties SET cleared_at=?, cleared_stroke=4", (self.last_at + 20,))
        self.player_up(who, log["hole"], 4, after_s=20)
        derive.refresh(self.conn)
        t = self.turn()
        self.assertEqual((t["player"], t["penalty"], t["shot_number"]), (who, None, 4))
        cleared = self.conn.execute("SELECT data FROM context_events WHERE kind='penalty.cleared'").fetchall()
        self.assertEqual(json.loads(cleared[0][0])["cleared_stroke"], 4)


T0 = 1_800_000_000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


class LiveReadings(RoundInPlay):
    """club.changed and screen.changed, from the projector's live_state, for the round in play."""

    def setUp(self):
        super().setUp()
        self.conn.execute("DELETE FROM live_state")
        self.conn.commit()
        derive.refresh(self.conn)       # the round's own events first, as the service has them

    def store(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO live_state (key, value, updated_at) VALUES (?,?,'')",
                          (key, json.dumps(value)))
        self.conn.commit()

    def club(self, code, name, at):
        self.store("club", {"code": code, "name": name, "set_at": iso(at)})

    def wind(self, speed, at, status="ok", expires=None):
        self.store("wind", {"status": status, "read_at": iso(at), "value_at": iso(at),
                            "expires_at": expires and iso(expires),
                            "values": {"wind_speed": speed, "wind_unit": "mph", "wind_dir_deg": 90}})

    def lie(self, up, right, at):
        self.store("lie", {"status": "ok", "read_at": iso(at), "value_at": iso(at), "expires_at": None,
                           "source": "screen", "values": {"up_deg": up, "right_deg": right}})

    def said(self, kind):
        return [(r[0], json.loads(r[1])) for r in self.conn.execute(
            "SELECT at, data FROM context_events WHERE kind=? AND round_uid=? ORDER BY seq", (kind, self.uid))]

    def test_a_club_change_is_said_once(self):
        self.club("DR", "Driver", T0)
        derive.refresh(self.conn)
        self.club("DR", "Driver", T0 + 30)      # GSPro says the same club again: no news
        derive.refresh(self.conn)
        self.club("I7", "7 Iron", T0 + 60)
        derive.refresh(self.conn)
        derive.refresh(self.conn)
        self.assertEqual(self.said("club.changed"), [
            (T0, {"code": "DR", "name": "Driver", "set_at": T0}),
            (T0 + 60, {"code": "I7", "name": "7 Iron", "set_at": T0 + 60})])

    def test_back_to_an_earlier_club_is_a_change(self):
        for i, code in enumerate(("DR", "I7", "DR")):
            self.club(code, code, T0 + i)
            events.live_readings(self.conn, now=T0 + 10)
        self.assertEqual([d["code"] for _, d in self.said("club.changed")], ["DR", "I7", "DR"])

    def test_the_screen_is_said_when_what_is_drawn_changes(self):
        self.lie(2.5, -1.0, T0)
        self.wind(9, T0 + 1)
        events.live_readings(self.conn, now=T0 + 2)
        self.wind(9, T0 + 3, status="moving", expires=T0 + 20)     # panel moving, same numbers: nothing
        events.live_readings(self.conn, now=T0 + 4)
        self.wind(12, T0 + 5)
        events.live_readings(self.conn, now=T0 + 6)
        got = self.said("screen.changed")
        self.assertEqual(got[0], (T0 + 1, {"lie": {"up_deg": 2.5, "right_deg": -1.0},
                                           "wind": {"speed": 9, "unit": "mph", "direction_deg": 90}}))
        self.assertEqual(len(got), 2)
        self.assertEqual(got[1][0], T0 + 5)     # only the wind moved: its time
        self.assertEqual(got[1][1]["wind"]["speed"], 12)
        self.assertEqual(got[1][1]["lie"], got[0][1]["lie"])

    def test_a_carried_reading_going_away_is_news(self):
        self.wind(9, T0, status="moving", expires=T0 + 20)
        events.live_readings(self.conn, now=T0 + 1)
        events.live_readings(self.conn, now=T0 + 19)
        events.live_readings(self.conn, now=T0 + 21)
        events.live_readings(self.conn, now=T0 + 40)
        got = self.said("screen.changed")
        self.assertEqual([d["wind"]["speed"] for _, d in got], [9, None])
        self.assertEqual((got[1][0], got[1][1]["lie"]), (T0 + 20, None))

    def test_nothing_without_a_round_in_play(self):
        self.club("DR", "Driver", T0)
        self.lie(1.0, 0.0, T0)
        self.conn.execute("UPDATE rounds SET ended_at = '2026-09-27T17:51:38+00:00'")
        self.conn.commit()
        derive.refresh(self.conn)
        self.assertEqual((self.said("club.changed"), self.said("screen.changed")), ([], []))

    def test_an_older_database_without_live_state_is_fine(self):
        self.conn.execute("DROP TABLE live_state")
        self.conn.commit()
        self.assertEqual(events.live_readings(self.conn), 0)
        derive.refresh(self.conn)


if __name__ == "__main__":
    unittest.main()
