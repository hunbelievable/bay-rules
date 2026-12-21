"""The event log: what happened, in order, for anything that wants to react to a round as it is played.

Events are derived from the projected tables and appended to `context_events`, which is permanent: a
projector replay or `context_service.py --rebuild` rebuilds everything else but never touches it. Each
event has a natural key (kind + what it is about), unique, so deriving the same fact twice, which a
replay does, adds nothing and the sequence number clients hold stays valid.

Kinds
-----
round.started    a round began (course, GSPro version)
round.ended      GSPro said the round is complete
shot.recorded    a shot has landed and is stored; carries when it was fired. A shot is stored only once
                 it has come to rest, so there is no earlier "fired" event to give.
hole.completed   a player finished a hole (strokes, to par). Emitted once: a later retake of the hole
                 is not announced again.
turn.changed     the turn in play moved: who is up, on which hole, at which stroke (only while a round is
                 live). `source` says where it came from: "feed" (GSPro's event stream, at its message's time)
                 or "log" (worked out from play, at the latest shot's time). Emitted whenever the answer
                 differs from the round's latest turn.changed, so a first answer worked out again later
                 (the round's group arrived, the feed caught up) is corrected by a newer event; the newest
                 seq is the turn. `penalty` is {kind, since, stroke} while GSPro waits on relief.
penalty.opened / penalty.cleared
                 GSPro's event stream reported a water ("hazard") or out-of-bounds ("ob") ball, and later
                 that the relief was taken: `stroke` then, `cleared_stroke` after. From the stream only.
prompt.opened / prompt.closed
                 a GSPro dialog is waiting on a tap (hazard options, a scramble pick)

Not here yet: a capture gap (a collector down), which nothing in the database records.

Every event: {seq, type, at (Unix seconds, UTC: when it happened in GSPro, not when it was derived),
round_id (the round's UUID), data}. Ids inside `data` are UUIDs too.
"""
import json
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS context_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    natural_key TEXT NOT NULL,
    at REAL,
    round_uid TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (kind, natural_key)
);
CREATE INDEX IF NOT EXISTS context_events_round ON context_events (round_uid, seq);
"""

ORDER = {"round.started": 0, "shot.recorded": 1, "penalty.opened": 2, "penalty.cleared": 3, "turn.changed": 4,
         "prompt.opened": 5, "prompt.closed": 6, "hole.completed": 7, "round.ended": 8}

TURN_FIELDS = ("player", "hole", "shot_number", "penalty")


def epoch(iso):
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def ensure_schema(conn):
    conn.executescript(SCHEMA)


def _turn_event(cur, uid, turn_row, last_shot_uid, last_shot_at):
    """(at, kind, key, data) for the turn in play, or None when the round's latest turn.changed already
    says it. A key already used by an earlier, since-replaced answer (the turn went back to it) gets the
    count of the round's turn events added, so the answer is said again."""
    source = turn_row.get("source", "log")
    anchor = ("feed:%s" % turn_row["feed_raw_id"]) if source == "feed" else last_shot_uid
    if anchor is None:
        return None
    data = {"hole": turn_row["hole"], "player": turn_row["player"]["player"], "rotation": turn_row["rotation"],
            "on_tee": turn_row["on_tee"], "shot_number": turn_row["shot_number"], "source": source,
            "penalty": turn_row.get("penalty")}
    said = cur.execute("SELECT data FROM context_events WHERE round_uid=? AND kind='turn.changed' "
                       "ORDER BY seq DESC LIMIT 1", (uid,)).fetchone()
    if said:
        before = json.loads(said[0])
        if all(before.get(k) == data[k] for k in TURN_FIELDS):
            return None
    key = "%s|%s|%s|%s|%s" % (uid, anchor, data["player"], data["hole"], data["shot_number"])
    if data["penalty"]:
        key += "|%s" % data["penalty"]["kind"]
    if cur.execute("SELECT 1 FROM context_events WHERE kind='turn.changed' AND natural_key=?", (key,)).fetchone():
        key += "|%d" % cur.execute("SELECT COUNT(*) FROM context_events WHERE round_uid=? AND kind='turn.changed'",
                                   (uid,)).fetchone()[0]
    at = turn_row.get("feed_at") if source == "feed" else last_shot_at
    return at, "turn.changed", key, data


def for_round(conn, rid, uid, card, turn_row, penalties=()):
    """Derive every event of one round from its projected tables and append the new ones. `card` is the
    round's scorecard; `turn_row` the turn in play (feed.apply's result) or None; `penalties` the
    feed's (feed.penalties). Returns how many were new."""
    cur = conn.cursor()
    found = []      # (at, kind, key, data)

    r = cur.execute("SELECT course, started_at, ended_at, gspro_version FROM rounds WHERE round_id=?",
                    (rid,)).fetchone()
    found.append((epoch(r["started_at"]), "round.started", uid,
                  {"course": r["course"], "gspro_version": r["gspro_version"]}))
    if r["ended_at"]:
        found.append((epoch(r["ended_at"]), "round.ended", uid, {}))

    last_shot_uid = last_shot_at = None
    for s in cur.execute(
            "SELECT s.id, s.player, s.hole, s.fired_at, s.created_at, u.uid FROM shots s "
            "JOIN uid_index u ON u.kind='shot' AND u.row_id = s.id WHERE s.round_id = ? ORDER BY s.id", (rid,)):
        found.append((epoch(s["created_at"]), "shot.recorded", s["uid"],
                      {"shot_id": s["uid"], "player": s["player"], "hole": s["hole"],
                       "fired_at": epoch(s["fired_at"])}))
        last_shot_uid, last_shot_at = s["uid"], epoch(s["created_at"])

    for p, holes in card["scores"].items():
        for h, e in holes.items():
            if e["in_progress"]:
                continue
            done = cur.execute(
                "SELECT MAX(t) FROM (SELECT MAX(created_at) AS t FROM shots WHERE round_id=? AND player=? AND hole=? "
                "UNION ALL SELECT MAX(created_at) FROM hole_events WHERE round_id=? AND player=? AND hole=?)",
                (rid, p, h, rid, p, h)).fetchone()[0]
            found.append((epoch(done), "hole.completed", "%s|%s|%s" % (uid, p, h),
                          {"player": p, "hole": h, "strokes": e["strokes"], "to_par": e["to_par"],
                           "conceded": e["conceded"]}))

    if turn_row:
        e = _turn_event(cur, uid, turn_row, last_shot_uid, last_shot_at)
        if e:
            found.append(e)

    for p in penalties:
        data = {"kind": p["kind"], "player": p["player_index"], "hole": p["hole"], "stroke": p["stroke"]}
        found.append((p["opened_at"], "penalty.opened", "feed:%s" % p["raw_id"], data))
        if p["cleared_at"] is not None:
            found.append((p["cleared_at"], "penalty.cleared", "feed:%s" % p["raw_id"],
                          dict(data, cleared_stroke=p["cleared_stroke"], opened_at=p["opened_at"])))

    try:
        for p in cur.execute("SELECT kind, player, hole, opened_at, closed_at FROM screen_prompts WHERE round_id=?",
                             (rid,)):
            data = {"kind": p["kind"], "player": p["player"], "hole": p["hole"]}
            found.append((epoch(p["opened_at"]), "prompt.opened", "%s|%s|%s" % (uid, p["kind"], p["opened_at"]), data))
            if p["closed_at"]:
                found.append((epoch(p["closed_at"]), "prompt.closed",
                              "%s|%s|%s" % (uid, p["kind"], p["opened_at"]), dict(data, opened_at=epoch(p["opened_at"]))))
    except Exception:
        pass        # an older database without screen_prompts

    found.sort(key=lambda e: (e[0] if e[0] is not None else 0, ORDER[e[1]], e[2]))
    new = 0
    stamp = datetime.now(timezone.utc).isoformat()
    for at, kind, key, data in found:
        new += cur.execute(
            "INSERT OR IGNORE INTO context_events (kind, natural_key, at, round_uid, data, created_at) "
            "VALUES (?,?,?,?,?,?)", (kind, key, at, uid, json.dumps(data, separators=(",", ":")), stamp)).rowcount
    return new
