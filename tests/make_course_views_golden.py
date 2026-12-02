"""Freeze the hole map and the per-shot view as golden files, from the code that read course files from disk.

    python tests/make_course_views_golden.py            # writes tests/golden/course_views.json

For every fixture round and hole: a digest of api_hole_map (tees, aim points, green centre, pins, hazard
outlines near the green, the pin the shots fit, and the shots). For every shot: a digest of api_current_shot
(the shot as GSPro showed it: distances from the tee box or the previous ball, the live pin, the raw lines).
Generated from the dashboard API in bay-capture, which found the course with
load_gkd (a disk read) and the tee box with round_tee_box (the raw log): the old code is not in this repository. The synthetic course (support.synthetic_gkd) is handed to it in place of the disk.
"""
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import make_golden  # noqa: E402
import support  # noqa: E402

GOLDEN = HERE / "golden" / "course_views.json"
CONTEXT = HERE.parent


def digest(x):
    return hashlib.sha1(json.dumps(make_golden.normal(x), sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def generate():
    api = support.api
    root = Path(tempfile.mkdtemp())
    out = {"hole_map": {}, "current_shot": {}}
    try:
        for name in support.FIXTURES:
            db, gkds = support.build(name, root)
            make_golden.prepare_api({name: gkds})
            api._CONTEXT_DIR = CONTEXT                    # the old checkout is not beside bay-rules
            conn = support.connect(db)
            conn.execute(api.SHOT_CHECKS_SCHEMA)         # the server creates it at startup
            cur = conn.cursor()
            for r in cur.execute("SELECT round_id FROM rounds").fetchall():
                rid = r["round_id"]
                for (hole,) in cur.execute("SELECT DISTINCT hole FROM shots WHERE round_id=? ORDER BY hole", (rid,)).fetchall():
                    out["hole_map"].setdefault(name, {}).setdefault(str(rid), {})[str(hole)] = digest(
                        api.api_hole_map(cur, rid, hole))
                for (sid,) in cur.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id", (rid,)).fetchall():
                    out["current_shot"].setdefault(name, {})[str(sid)] = digest(api.api_current_shot(cur, shot_id=sid))
            conn.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return out


if __name__ == "__main__":
    if not support.available:
        sys.exit("bay-capture is not beside this repo")
    data = generate()
    GOLDEN.parent.mkdir(exist_ok=True)
    GOLDEN.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    holes = sum(len(h) for fx in data["hole_map"].values() for h in fx.values())
    shots = sum(len(v) for v in data["current_shot"].values())
    print("wrote %s: %d hole maps, %d shots, %d KB" % (GOLDEN, holes, shots, GOLDEN.stat().st_size // 1024))
