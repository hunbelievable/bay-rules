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
shot.rested      GSPro's own record of a shot named where the ball came to rest: `shot_id`, `player`, `hole`,
                 `resting_surface`. It lands a moment after the shot (often in the same pass). None when no
                 record ever matches the shot.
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
club.changed     the club GSPro hands the launch monitor changed: `code`, `name`, `set_at` (the projector's
                 live_state `club`). `at` is set_at.
screen.changed   what a page draws of the screen readings changed: `lie` {up_deg, right_deg} and `wind` {speed,
                 unit, direction_deg} (the projector's live_state `lie` and `wind`, named as /v1/state names them),
                 each null when never read. A carried reading past its expiry is all nulls, so its going away is
                 news too; the reading's status and age are not, so a panel that moves and settles on the same
                 numbers says nothing. `at` is when the newest of the changed readings was taken (or expired).

club.changed and screen.changed are live_readings', not for_round's: they say what the projector sees now, not
what the round's history says, so they are written on every pass of the service for the newest round only, while
it is live (no round.ended), and only when the answer differs from that round's latest event of the kind. Each
round's first one says the value in effect when it began. A replay writes none for old rounds.

shot.rested is written only for the newest round, and only while no round.ended has been written for it, so
adding it did not refill the log with every old round's history.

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

ORDER = {"round.started": 0, "shot.recorded": 1, "shot.rested": 2, "penalty.opened": 3, "penalty.cleared": 4,
         "turn.changed": 5, "prompt.opened": 6, "prompt.closed": 7, "hole.completed": 8, "round.ended": 9}

TURN_FIELDS = ("player", "hole", "shot_number", "penalty")

# live_state's screen readings as screen.changed (and /v1/state) names them: {reading: ((name, stored key), ...)}
SCREEN_FIELDS = {"lie": (("up_deg", "up_deg"), ("right_deg", "right_deg")),
                 "wind": (("speed", "wind_speed"), ("unit", "wind_unit"), ("direction_deg", "wind_dir_deg"))}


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


def for_round(conn, rid, uid, card, turn_row, penalties=(), lies=None):
    """Derive every event of one round from its projected tables and append the new ones. `card` is the
    round's scorecard; `turn_row` the turn in play (feed.apply's result) or None; `penalties` the
    feed's (feed.penalties); `lies` {shot row id: resting surface} (turn.resting_lies). Returns how many
    were new."""
    cur = conn.cursor()
    found = []      # (at, kind, key, data)
    lies = lies or {}
    # shot.rested: the round in play only, never a refill of old rounds' history
    newest = cur.execute("SELECT round_id FROM rounds ORDER BY started_at DESC, round_id DESC LIMIT 1").fetchone()
    current = (newest is not None and newest[0] == rid and not cur.execute(
        "SELECT 1 FROM context_events WHERE round_uid=? AND kind='round.ended'", (uid,)).fetchone())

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
        if current and lies.get(s["id"]) is not None:
            found.append((epoch(s["created_at"]), "shot.rested", s["uid"],
                          {"shot_id": s["uid"], "player": s["player"], "hole": s["hole"],
                           "resting_surface": lies[s["id"]]}))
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


def drawn_screen(stored, now, fields):
    """A live_state screen reading as a page draws it: {name: value}, all None once a carried value has
    expired; None when the region was never read."""
    if stored is None:
        return None
    values, expires = stored.get("values"), epoch(stored.get("expires_at"))
    if values is None or (expires is not None and now > expires):
        values = {}
    return {name: values.get(key) for name, key in fields}


def _screen_since(stored, now):
    """When a reading's drawn value began: when it expired, else when it was taken (or last read)."""
    if stored is None:
        return None
    expires = epoch(stored.get("expires_at"))
    if stored.get("values") is not None and expires is not None and now > expires:
        return expires
    return epoch(stored.get("value_at") or stored.get("read_at"))


def _latest(cur, uid, kind):
    row = cur.execute("SELECT data FROM context_events WHERE round_uid=? AND kind=? ORDER BY seq DESC LIMIT 1",
                      (uid, kind)).fetchone()
    return json.loads(row[0]) if row else None


def live_readings(conn, now=None):
    """club.changed and screen.changed for the round in play, from the projector's live_state, when either
    differs from that round's latest event of its kind. `now` (Unix seconds) decides whether a carried screen
    reading has expired. Returns how many were new."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    cur = conn.cursor()
    try:
        r = cur.execute("SELECT r.round_id, r.ended_at, u.uid FROM rounds r JOIN uid_index u "
                        "ON u.kind='round' AND u.row_id=r.round_id "
                        "ORDER BY r.started_at DESC, r.round_id DESC LIMIT 1").fetchone()
        stored = {k: json.loads(v) for k, v in cur.execute("SELECT key, value FROM live_state")}
    except Exception:
        return 0        # the projector has not made its tables yet, or an older database
    if r is None or r[1] or cur.execute(
            "SELECT 1 FROM context_events WHERE round_uid=? AND kind='round.ended'", (r[2],)).fetchone():
        return 0
    uid, found = r[2], []

    club = stored.get("club")
    if club and club.get("code"):
        said = _latest(cur, uid, "club.changed")
        if said is None or said.get("code") != club["code"]:
            found.append((epoch(club["set_at"]), "club.changed", "%s|%s|%s" % (uid, club["set_at"], club["code"]),
                          {"code": club["code"], "name": club["name"], "set_at": epoch(club["set_at"])}))

    data = {k: drawn_screen(stored.get(k), now, f) for k, f in SCREEN_FIELDS.items()}
    if any(v is not None for v in data.values()):
        said = _latest(cur, uid, "screen.changed")
        if said != data:
            moved = [k for k in SCREEN_FIELDS if said is None or said.get(k) != data[k]]
            at = max((t for t in (_screen_since(stored.get(k), now) for k in moved) if t is not None), default=None)
            n = cur.execute("SELECT COUNT(*) FROM context_events WHERE round_uid=? AND kind='screen.changed'",
                            (uid,)).fetchone()[0]
            found.append((at, "screen.changed", "%s|%d" % (uid, n), data))

    new = 0
    stamp = datetime.now(timezone.utc).isoformat()
    for at, kind, key, data in found:
        new += cur.execute(
            "INSERT OR IGNORE INTO context_events (kind, natural_key, at, round_uid, data, created_at) "
            "VALUES (?,?,?,?,?,?)", (kind, key, at, uid, json.dumps(data, separators=(",", ":")), stamp)).rowcount
    return new
