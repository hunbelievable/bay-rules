"""The hole map and the per-shot view, now reading the stored course, against what the disk-reading code gave.

    python -m unittest tests.test_course_views

tests/golden/course_views.json holds a digest of api_hole_map for every hole of every fixture round and of
api_current_shot for every shot, from the dashboard API that found the course with load_gkd (a disk read) and
the tee box with round_tee_box (the raw log). The same synthetic course (support.synthetic_gkd: tee boxes, aim
points, green centres, four pin days, hazards near some greens and far from others) is now captured the way
the course collector captures a real one, projected, and read back. A pass means no page can see the change.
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

GOLDEN = HERE / "golden" / "course_views.json"

if support.available:
    import derive  # noqa: E402
    import make_course_views_golden as mk  # noqa: E402
    import make_golden  # noqa: E402


def setUpModule():
    if not support.available:
        raise unittest.SkipTest("bay-capture is not beside this repo")


def processed(name):
    """A copy of the fixture's database after bay-rules has worked through it."""
    d = Path(tempfile.mkdtemp(dir=support.shared_root()))
    db = d / "t.sqlite"
    shutil.copy(support.shared(name)[0], db)
    conn = support.connect(db)
    derive.refresh(conn)
    conn.execute(support.api.SHOT_CHECKS_SCHEMA)         # the server creates it at startup
    conn.commit()
    conn.close()
    return db


class SameAsTheDiskReadingCode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.golden = json.loads(GOLDEN.read_text(encoding="utf-8"))

    def test_hole_maps(self):
        api = support.api
        compared = hazards = pins = active = tees = aims = 0
        for name, rounds in self.golden["hole_map"].items():
            db = processed(name)
            make_golden.prepare_api({name: support.shared(name)[1]})
            conn = support.connect(db)
            cur = conn.cursor()
            for rid, holes in rounds.items():
                for hole, want in holes.items():
                    got = api.api_hole_map(cur, int(rid), int(hole))
                    self.assertEqual(mk.digest(got), want, "%s / round %s / hole %s: %s" % (name, rid, hole, json.dumps(
                        make_golden.normal(got["geo"]))[:400]))
                    compared += 1
                    geo = got["geo"]
                    hazards += bool(geo.get("hazards"))
                    pins += bool(geo.get("pins"))
                    active += bool(geo.get("active_pin"))
                    tees += bool(geo.get("tees"))
                    aims += bool(geo.get("aim1")) + bool(geo.get("aim2"))
            conn.close()
        self.assertGreater(compared, 60)
        for what, n in (("hazard outlines", hazards), ("pins", pins), ("an active pin", active), ("tee boxes", tees),
                        ("aim points", aims)):
            self.assertGreater(n, 5, "the hole maps compared hold too little: %s" % what)

    def test_per_shot_views(self):
        api = support.api
        compared = from_tee = from_ball = fit_pin = 0
        for name, shots in self.golden["current_shot"].items():
            db = processed(name)
            make_golden.prepare_api({name: support.shared(name)[1]})
            conn = support.connect(db)
            cur = conn.cursor()
            for sid, want in shots.items():
                got = api.api_current_shot(cur, shot_id=int(sid))
                # `conditions` (the lie and wind on GSPro's screen at the strike) was added to this view after
                # the golden was made; everything else must still be exactly what it was.
                self.assertIn("conditions", got, "%s / shot %s" % (name, sid))
                got = {k: v for k, v in got.items() if k != "conditions"}
                self.assertEqual(mk.digest(got), want, "%s / shot %s" % (name, sid))
                compared += 1
                src = got["display"]["total_from"]
                from_tee += bool(src and "tee" in src and src != "previous shot")
                from_ball += src == "previous shot"
                fit_pin += bool(got["active_pin"])
            conn.close()
        self.assertGreater(compared, 550)
        self.assertGreater(from_tee, 20, "no shot measured from a tee box: the tee box is not exercised")
        self.assertGreater(from_ball, 100)
        self.assertGreater(fit_pin, 50)


class WhatCannotBeKnown(unittest.TestCase):
    def test_a_round_with_no_captured_course_has_no_geometry_and_no_name(self):
        api = support.api
        db = processed("two_player_nine")
        conn = support.connect(db)
        conn.execute("UPDATE rounds SET course_version = NULL")
        conn.execute("DELETE FROM course_versions")
        conn.commit()
        cur = conn.cursor()
        rid = cur.execute("SELECT round_id FROM rounds").fetchone()[0]
        self.assertEqual(api.api_hole_map(cur, rid, 1)["geo"], {})
        self.assertEqual(api.course_display_name(cur, "RW_GSP"), "")
        self.assertEqual(api.course_display_name(cur, ""), "")
        sid = cur.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id LIMIT 1", (rid,)).fetchone()[0]
        view = api.api_current_shot(cur, shot_id=sid)
        self.assertIsNone(view["active_pin"])
        conn.close()

    def test_the_name_is_the_newest_capture_of_that_course_whatever_the_case(self):
        api = support.api
        db = processed("two_player_nine")
        conn = support.connect(db)
        cur = conn.cursor()
        course = cur.execute("SELECT course FROM rounds").fetchone()[0]
        self.assertEqual(api.course_display_name(cur, course), course)               # the csv's CourseName row
        self.assertEqual(api.course_display_name(cur, course.upper()), course)       # a different case of the slug
        cur.execute("INSERT INTO course_versions (course_version, course, status, display_name) "
                    "VALUES ('later', ?, 'ok', 'A Newer Name')", (course,))
        self.assertEqual(api.course_display_name(cur, course), "A Newer Name")
        conn.close()


if __name__ == "__main__":
    unittest.main()
