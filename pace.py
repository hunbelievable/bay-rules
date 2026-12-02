"""Pace of play: how long each player takes between the previous ball landing and their own swing.

Reading only: takes a sqlite3 cursor (row_factory sqlite3.Row), a round id and its players, and returns
plain data. Ported from bay-capture's dashboard/api.py api_scoreboard; tests/test_context.py
checks it equals the timers there on every fixture.

How it is timed
---------------
Every shot of the round, in the order it was fired. A shot's `fired_at` is GSPro's "Shot Fired!" line and
`created_at` is when GSPro finished logging it (the ball at rest), so the difference is its flight.
A player's prep time is the gap from when the latest ball (anyone's) came to rest to the moment they
fire: the time the group waited on them. A gap of ten minutes or more is a pause, a hole change or a
break, and is left out.
"""
from datetime import datetime

PAUSE_S = 600       # a gap this long between one landing and the next swing is not preparation


def _parse(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def compute(cur, rid, players):
    """{player: {avg_prep_s, max_prep_s, total_prep_s, shots_timed, last_fired_at}}. A player with no
    timed shot has nulls and 0 shots_timed. `last_fired_at` is the UTC ISO time of their latest swing."""
    rows = cur.execute(
        "SELECT player, hole, score, fired_at, created_at FROM shots "
        "WHERE round_id = ? AND fired_at IS NOT NULL AND created_at IS NOT NULL ORDER BY fired_at",
        (rid,)).fetchall()
    prep = {p: [] for p in players}
    last_fired = {p: None for p in players}
    prev_landed = None
    for r in rows:
        p = r["player"]
        fired, landed = _parse(r["fired_at"]), _parse(r["created_at"])
        if fired and prev_landed:
            gap = (fired - prev_landed).total_seconds()
            if 0 < gap < PAUSE_S:
                prep.setdefault(p, []).append(gap)
        if fired and (last_fired.get(p) is None or fired > _parse(last_fired[p])):
            last_fired[p] = r["fired_at"]
        if landed and (prev_landed is None or landed > prev_landed):
            prev_landed = landed

    out = {}
    for p in players:
        t = prep.get(p, [])
        out[p] = {
            "avg_prep_s": round(sum(t) / len(t), 1) if t else None,
            "max_prep_s": round(max(t), 1) if t else None,
            "total_prep_s": round(sum(t), 1) if t else None,
            "shots_timed": len(t),
            "last_fired_at": last_fired.get(p),
        }
    return out
