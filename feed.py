"""The turn in play as GSPro's own event stream (the Streamer API, 4.2.2 and later) says it.

The feed says what is happening now, the log says what happened. While a round is live and the feed
can be relied on, who is up, on which hole and at which stroke come from its latest `player_up`, and an
open `penalty` (water or out of bounds, its relief not yet chosen) makes the penalized player the one up.
The log's rules (turn.py) still give everything else about the turn (distance, lie, order, who is
next), for that player, and the whole turn whenever the feed cannot be relied on. History stays derived
from the log; only events carry what the feed said.

The feed is relied on for a round when all of these hold, so a missing or broken feed falls back by itself:
- it has said something since the round started, and no later round has started before it;
- the connection has not closed or reopened since (the collector's `open` / `closed` rows);
- it has seen the log's latest shot of the round: a feed that has stopped while the log goes on is behind.

Reads the capture project's streamer_* tables (mcp/streamer_project.py), which already deal with the
feed's habits (the distance-0 and after-hole-out `player_up`s are not turns, there).
"""
import events
import geometry
import names as names_mod
import turn

STRIKE_SLACK_S = 5.0    # the log's strike against the feed's shot_sent: about 0.2 s apart
STORED_SLACK_S = 15.0   # a mouse shot has no strike: its stored row is a few seconds after the ball rests


def _has(cur, table):
    return cur.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone() is not None


def available(cur):
    return _has(cur, "streamer_turns") and _has(cur, "raw_streamer_events")


def latest(cur):
    """What the feed said last, whichever round it belongs to: {turn, penalty, seen, raw_id}, or None."""
    if not available(cur):
        return None
    t = cur.execute("SELECT raw_id, at, player, seat, hole, stroke FROM streamer_turns "
                    "ORDER BY raw_id DESC LIMIT 1").fetchone()
    p = cur.execute("SELECT raw_id, kind, opened_at, cleared_at, player, seat, hole, stroke, cleared_stroke "
                    "FROM streamer_penalties ORDER BY raw_id DESC LIMIT 1").fetchone() \
        if _has(cur, "streamer_penalties") else None
    s = cur.execute("SELECT raw_id, sent_at, complete_at FROM streamer_shots ORDER BY raw_id DESC LIMIT 1").fetchone() \
        if _has(cur, "streamer_shots") else None
    if t is None:
        return None
    times = [t["at"]] + ([p["opened_at"], p["cleared_at"]] if p else []) + ([s["sent_at"], s["complete_at"]] if s else [])
    return {"turn": dict(t), "penalty": dict(p) if p else None, "seen": max(x for x in times if x is not None),
            "raw_id": max(r["raw_id"] for r in (t, p, s) if r is not None)}


def _round_window(cur, rid):
    """(from, to) in Unix seconds: the time whose feed messages can belong to the round."""
    r = cur.execute("SELECT started_at FROM rounds WHERE round_id=?", (rid,)).fetchone()
    start = events.epoch(r[0]) if r else None
    if start is None:
        return None
    following = cur.execute("SELECT MIN(started_at) FROM rounds WHERE started_at > ?", (r[0],)).fetchone()[0]
    end = events.epoch(following) if following else None
    return start - 60, end if end is not None else float("inf")


def _player(cur, rid, name, seat):
    """The log's player index for a feed message: by name, else by seat."""
    if name:
        row = cur.execute("SELECT player_index FROM round_players WHERE round_id=? AND lower(name)=lower(?)",
                          (rid, name)).fetchone()
        if row:
            return row[0]
    return (seat or 1) - 1


def live(cur, rid, facts=None):
    """The feed's turn in play for round `rid`, or None when it cannot be relied on (see the module):
    {player, hole, stroke, at, raw_id, penalty}. stroke is None while a penalty's relief is being chosen
    (GSPro gives the stroke once it is cleared); penalty is {kind, since, stroke} while one is open."""
    if facts is None:
        facts = latest(cur)
    if facts is None:
        return None
    ended = cur.execute("SELECT ended_at FROM rounds WHERE round_id=?", (rid,)).fetchone()
    if ended is None or ended[0]:
        return None
    window = _round_window(cur, rid)
    if window is None or not (window[0] <= facts["seen"] < window[1]):
        return None
    t, p = facts["turn"], facts["penalty"]
    if not (window[0] <= t["at"] < window[1]):
        return None
    if cur.execute("SELECT 1 FROM raw_streamer_events WHERE id > ? AND kind IN ('open', 'closed') LIMIT 1",
                   (t["raw_id"],)).fetchone():
        return None
    last = cur.execute("SELECT fired_at, created_at FROM shots WHERE round_id=? ORDER BY id DESC LIMIT 1",
                       (rid,)).fetchone()
    if last:
        fired, stored = events.epoch(last["fired_at"]), events.epoch(last["created_at"])
        if fired is not None and facts["seen"] < fired - STRIKE_SLACK_S:
            return None
        if fired is None and stored is not None and facts["seen"] < stored - STORED_SLACK_S:
            return None
    if p and p["cleared_at"] is None and p["raw_id"] > t["raw_id"] and window[0] <= p["opened_at"] < window[1]:
        return {"player": _player(cur, rid, p["player"], p["seat"]), "hole": p["hole"], "stroke": None,
                "at": p["opened_at"], "raw_id": p["raw_id"],
                "penalty": {"kind": p["kind"], "since": p["opened_at"], "stroke": p["stroke"]}}
    return {"player": _player(cur, rid, t["player"], t["seat"]), "hole": t["hole"], "stroke": t["stroke"],
            "at": t["at"], "raw_id": t["raw_id"], "penalty": None}


def signature(cur, rid, facts=None):
    """What of the feed the round's turn depends on: changes when the feed's turn for it does."""
    f = live(cur, rid, facts)
    pens = [(p["raw_id"], p["cleared_at"] is not None) for p in penalties(cur, rid)]
    return [None if f is None else [f["raw_id"], f["player"], f["hole"], f["stroke"]], pens]


def _ball(cur, rid, player, hole):
    return cur.execute(
        "SELECT * FROM shots WHERE round_id = ? AND player = ? AND hole = ? AND launch_speed IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", (rid, player, hole)).fetchone()


def apply(cur, rid, card, tn, f):
    """The turn in play: turn.live's answer `tn`, with who is up, the hole and the stroke from the feed's
    `f` (live()) when there is one. Marks `source` ("feed" or "log") and `penalty`. A feed naming
    someone else than the log's rules (or another hole) gets the log's view of that player's ball:
    distance and lie from their latest shot on the hole, the rest of the order behind them as it was."""
    if f is None:
        if tn is not None:
            tn.update(source="log", penalty=None)
        return tn
    last = cur.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
    if tn is None and last is not None:
        return None         # the log's rules say nobody is up (the round is played out): a stray message
    pid, hole = f["player"], f["hole"]
    if tn is not None and tn["player"]["player"] == pid and tn["hole"] == hole:
        n = tn
    else:
        geo = geometry.load(cur, rid)
        sid = last["id"] if last else None
        rotation = tn["rotation"] if tn else turn.rotation_of(cur, rid, sid)
        if tn:
            behind = [(o["player"], o["done"] if hole == tn["hole"] else False) for o in tn["order"] if o["player"] != pid]
        else:
            behind = [(q, False) for q in sorted(names_mod.player_names(cur, rid)) if q != pid]
        ball = _ball(cur, rid, pid, hole) if f["stroke"] != 1 else None
        n = turn.next_turn(cur, rid, geo, sid, hole, pid, [(pid, False)] + behind, rotation, ball=ball)
        if n is None:       # a hole the round does not have (the feed's stray message past the last hole)
            return tn and dict(tn, source="log", penalty=None)
        if n["on_tee"]:
            n["lie"] = "Tee"
        else:
            course = (cur.execute("SELECT course FROM rounds WHERE round_id = ?", (rid,)).fetchone() or [None])[0]
            n["lie"] = turn.lie_of(cur, rid, course, ball)
        tp = [e["to_par"] for h, e in card["scores"].get(pid, {}).items()
              if h != hole and not e["in_progress"] and e["to_par"] is not None]
        n["to_par"] = sum(tp) if tp else 0
    n["shot_number"] = f["stroke"]
    n["next_up"] = turn.next_up_after(cur, rid, n, last["id"]) if last else None
    n.update(source="feed", penalty=f["penalty"], feed_at=f["at"], feed_raw_id=f["raw_id"])
    return n


def penalties(cur, rid):
    """Every penalty the feed reported within the round's window: dicts of streamer_penalties with the
    log's player index. The feed's messages are permanent raw data, so this is the same on a replay."""
    if not _has(cur, "streamer_penalties"):
        return []
    window = _round_window(cur, rid)
    if window is None:
        return []
    out = []
    for p in cur.execute("SELECT * FROM streamer_penalties WHERE opened_at >= ? AND opened_at < ? ORDER BY raw_id",
                         window).fetchall():
        p = dict(p)
        p["player_index"] = _player(cur, rid, p["player"], p["seat"])
        out.append(p)
    return out
