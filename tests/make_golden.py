"""Freeze the dashboard API's scoring output as golden files.

    python tests/make_golden.py            # writes tests/golden/dashboard.json

The golden file is what api_scoreboard and live_up_next returned, on every fixture round as it ended
and as it stood at several points part-way through (the states where "in progress" and the turn
matter). It was generated from the dashboard's own computing code just before that code was replaced by a
reader of this repo's tables (bay-capture), so it is the proof that the switch changed nothing a page can see.

Regenerate it only on purpose, after reading the diff: a changed golden is a changed answer on a page.
Needs a dashboard API that still computes (api.api_scoreboard from before the switch); after the switch it
cannot be regenerated, only updated by hand with `--accept` from the tables' output.
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import support  # noqa: E402

GOLDEN = HERE / "golden" / "dashboard.json"


def normal(x):
    """Through JSON, as a page receives it: int keys become strings, tuples lists."""
    return json.loads(json.dumps(x, default=str))


def prepare_api(gkds):
    api = support.api
    api.gspro_db_first_player = lambda *a, **k: None               # this machine's GSPro.db is not a fixture
    api._file_names_cache.clear()
    if hasattr(api, "load_gkd"):
        # The dashboard API from before it read the stored course (what the generators run against): it found
        # the course and its name on disk, so hand it the synthetic course in place of the folders.
        api.course_display_name = lambda slug: slug
        api.load_gkd = lambda slug: next((g for fx in gkds.values() for s, g in fx.items() if s == slug), None)
        api._tee_box_cache.clear()


def view(db, gkds, name):
    """What the dashboard returns for every round of `db`, as ended and (when the round has shots)
    with the live turn at its latest shot."""
    api = support.api
    prepare_api({name: gkds})
    conn = support.connect(db)
    cur = conn.cursor()
    out = {}
    for r in cur.execute("SELECT round_id, course, ended_at FROM rounds").fetchall():
        rid = r["round_id"]
        entry = {"scoreboard": normal(api.api_scoreboard(cur, rid))}
        last = cur.execute("SELECT id, player, hole, score, distance_to_pin, carry, surface, club_name, strokes, "
                           "vla, hla, on_green, holed, launch_speed FROM shots WHERE round_id=? "
                           "ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
        entry["live"] = normal(api.live_up_next(cur, rid, r["course"], last)) if last else None
        entry["ended"] = r["ended_at"] is not None
        out[str(rid)] = entry
    conn.close()
    return out


def iter_states(root):
    """(fixture, state label, database, gkds, round id or None) for every fixture as it ended ("whole") and
    each of its rounds at several points part-way through: the states the golden files cover."""
    for name in support.FIXTURES:
        db, gkds = support.build(name, root)
        yield name, "whole", db, gkds, None
        conn = support.connect(db)
        cuts = {r["round_id"]: support.cut_points(conn.cursor(), r["round_id"])
                for r in conn.execute("SELECT round_id FROM rounds").fetchall()}
        conn.close()
        for rid, shots in cuts.items():
            for sid in shots:
                yield name, "round %s after shot %s" % (rid, sid), support.cut(db, root, rid, sid), gkds, rid


def generate():
    support_root = Path(tempfile.mkdtemp())
    golden = {}
    try:
        for name, label, db, gkds, rid in iter_states(support_root):
            got = view(db, gkds, name)
            golden.setdefault(name, {})[label] = got if rid is None else {k: v for k, v in got.items() if k == str(rid)}
    finally:
        shutil.rmtree(support_root, ignore_errors=True)
    return golden


if __name__ == "__main__":
    if not support.available:
        sys.exit("bay-capture is not beside this repo")
    data = generate()
    GOLDEN.parent.mkdir(exist_ok=True)
    GOLDEN.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    n = sum(len(s) for s in data.values())
    print("wrote %s: %d fixtures, %d states, %d KB" % (GOLDEN, len(data), n, GOLDEN.stat().st_size // 1024))
