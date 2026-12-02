"""Freeze the old turn-order code's answer after every shot of every fixture as a golden file.

    python tests/make_turn_golden.py            # writes tests/golden/turns.json

For every shot of every fixture round: what the dashboard's own up_next returned (the turn after that shot),
in the rotation the log shows, and with classic and putt out forced on the rounds that were not a scramble
(no fixture was played in them, and those branches would otherwise go unchecked). A digest of each answer is
stored (sha1 of its sorted JSON), keyed by shot id: small, and a failure names the shot.

Generated from the dashboard API before it read bay-rules's tables (bay-capture): the old code is not in this repository.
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

GOLDEN = HERE / "golden" / "turns.json"
STYLES = (None, "classic", "putt_out")        # None: the rotation the round shows


def digest(x):
    return hashlib.sha1(json.dumps(make_golden.normal(x), sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def generate():
    api = support.api
    root = Path(tempfile.mkdtemp())
    out = {}
    real = api.round_rotation
    try:
        for name in support.FIXTURES:
            db, gkds = support.build(name, root)
            make_golden.prepare_api(gkds)
            conn = support.connect(db)
            cur = conn.cursor()
            for style in STYLES:
                api.round_rotation = real if style is None else (
                    lambda c, r, sid=None, _s=style: "scramble" if real(c, r, sid) == "scramble" else _s)
                for r in cur.execute("SELECT round_id, course FROM rounds").fetchall():
                    rid = r["round_id"]
                    if style and real(cur, rid) == "scramble":
                        continue
                    shots = cur.execute("SELECT id, player, hole FROM shots WHERE round_id=? ORDER BY id", (rid,)).fetchall()
                    out.setdefault(style or "natural", {}).setdefault(name, {})[str(rid)] = [
                        [s["id"], digest(api.up_next(cur, rid, s, gkds[r["course"]]))] for s in shots]
            api.round_rotation = real
            conn.close()
    finally:
        api.round_rotation = real
        shutil.rmtree(root, ignore_errors=True)
    return out


if __name__ == "__main__":
    if not support.available:
        sys.exit("bay-capture is not beside this repo")
    data = generate()
    GOLDEN.parent.mkdir(exist_ok=True)
    GOLDEN.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    n = sum(len(v) for st in data.values() for fx in st.values() for v in [fx] for v in v.values())
    print("wrote %s: %d answers, %d KB" % (GOLDEN, n, GOLDEN.stat().st_size // 1024))
