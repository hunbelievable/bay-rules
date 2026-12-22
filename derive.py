"""Derived tables: the scorecard of every round, written beside the projections.

bay-capture's projector writes rounds, shots and holes. This turns them into what
a golfer reads (scores, to-par, totals) and stores it in `context_*` tables of the same
database, so apps read finished answers and never repeat the rules.

Keyed by the round's UUID (bay-capture's mcp/identity.py), which a replay of the
projections brings back. Each round stores a signature of the projected data it was computed
from; a round is recomputed when the signature changes, and dropped when its round is gone.
So after a projector `--replay` the next pass rebuilds whatever differs, and nothing here ever
needs patching by hand: fix the rule, run `python context_service.py --rebuild`.

Only context_* tables are written. The projected tables are read, never changed.
"""
import json
import sqlite3
from datetime import datetime, timezone

import events
import feed
import geometry
import handicap
import names
import pace
import scorecard
import stats
import turn

SCHEMA = """
CREATE TABLE IF NOT EXISTS context_rounds (
    round_uid TEXT PRIMARY KEY,
    signature TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS context_scorecard (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    hole INTEGER NOT NULL,
    strokes INTEGER,
    par INTEGER,
    to_par INTEGER,
    conceded INTEGER NOT NULL,
    in_progress INTEGER NOT NULL,
    team INTEGER,
    PRIMARY KEY (round_uid, player, hole)
);
CREATE TABLE IF NOT EXISTS context_totals (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    holes_finished INTEGER NOT NULL,
    strokes INTEGER NOT NULL,
    to_par INTEGER,
    PRIMARY KEY (round_uid, player)
);

-- Which tee box a round is played from and which pin day GSPro uses, worked out from where GSPro set the
-- ball down and where the shots finished, against the course version the round was played on. Null until
-- known, and when no version of the course was captured.
CREATE TABLE IF NOT EXISTS context_round_course (
    round_uid TEXT PRIMARY KEY,
    tee_box TEXT,
    pin_day TEXT
);

-- The holes of the round and their par (null where it is not known): the round's own holes once GSPro has
-- logged them, else the course's, for the holes with shots.
CREATE TABLE IF NOT EXISTS context_holes (
    round_uid TEXT NOT NULL,
    hole INTEGER NOT NULL,
    par INTEGER,
    PRIMARY KEY (round_uid, hole)
);

-- Scramble only. Teams, their score on each hole (the highest among teammates: they share one), their
-- skins, and how many of each player's balls the team played on each hole.
CREATE TABLE IF NOT EXISTS context_teams (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    team INTEGER NOT NULL,
    PRIMARY KEY (round_uid, player)
);
CREATE TABLE IF NOT EXISTS context_team_scores (
    round_uid TEXT NOT NULL,
    team INTEGER NOT NULL,
    hole INTEGER NOT NULL,
    strokes INTEGER,
    par INTEGER,
    to_par INTEGER,
    conceded INTEGER NOT NULL,
    in_progress INTEGER NOT NULL,
    PRIMARY KEY (round_uid, team, hole)
);
CREATE TABLE IF NOT EXISTS context_team_skins (
    round_uid TEXT NOT NULL,
    team INTEGER NOT NULL,
    skins_won INTEGER NOT NULL,
    PRIMARY KEY (round_uid, team)
);
CREATE TABLE IF NOT EXISTS context_balls_used (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    hole INTEGER NOT NULL,
    balls INTEGER NOT NULL,
    PRIMARY KEY (round_uid, player, hole)
);

-- Skins. A hole's winner is a player, or a team in a scramble (winner_is_team): then skins_won of
-- every member is the team's. winner is NULL for a hole that was tied or is undecided: it carries.
CREATE TABLE IF NOT EXISTS context_skins (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    skins_won INTEGER NOT NULL,
    PRIMARY KEY (round_uid, player)
);
CREATE TABLE IF NOT EXISTS context_hole_winners (
    round_uid TEXT NOT NULL,
    hole INTEGER NOT NULL,
    winner INTEGER,
    winner_is_team INTEGER NOT NULL,
    PRIMARY KEY (round_uid, hole)
);
CREATE TABLE IF NOT EXISTS context_round_stats (
    round_uid TEXT PRIMARY KEY,
    skins_pending INTEGER NOT NULL,   -- skins still undecided and carrying
    fir_eligible INTEGER NOT NULL     -- par 4 and 5 holes played: what FIR counts out of
);

-- gir / fir: holes reached in regulation / tee shots finished on the fairway. longest_drive_yd:
-- a tee shot at rest on the fairway, yards. putts: real putts plus auto-putted and conceded strokes.
CREATE TABLE IF NOT EXISTS context_player_stats (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    gir INTEGER NOT NULL,
    fir INTEGER NOT NULL,
    putts INTEGER NOT NULL,
    longest_drive_yd REAL,
    sand_opportunities INTEGER NOT NULL,
    sand_saves INTEGER NOT NULL,
    PRIMARY KEY (round_uid, player)
);

-- Pace of play: seconds from the latest ball coming to rest to this player's swing, over the shots
-- where that gap is under ten minutes. last_fired_at is the UTC ISO time of their latest swing.
CREATE TABLE IF NOT EXISTS context_pace (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    avg_prep_s REAL,
    max_prep_s REAL,
    total_prep_s REAL,
    shots_timed INTEGER NOT NULL,
    last_fired_at TEXT,
    PRIMARY KEY (round_uid, player)
);

-- The turn in play, for a round that has not ended: whose ball is next and from how far. One row
-- per round, recomputed after every shot. distance_m / distance_yd / flat_yd / elevation_yd are null
-- when the course's geometry was not captured. next_up_* is who plays after them (null when unsettled).
CREATE TABLE IF NOT EXISTS context_turn (
    round_uid TEXT PRIMARY KEY,
    hole INTEGER NOT NULL,
    par INTEGER,
    rotation TEXT NOT NULL,
    player INTEGER NOT NULL,
    on_tee INTEGER NOT NULL,
    on_green INTEGER NOT NULL,
    tee_box TEXT,
    pin_day TEXT,
    distance_m REAL,
    distance_yd REAL,
    flat_yd REAL,
    elevation_yd REAL,
    lie TEXT,
    shot_number INTEGER,
    to_par INTEGER,
    next_up_player INTEGER,
    next_up_hole INTEGER,
    source TEXT NOT NULL DEFAULT 'log',
    penalty TEXT,
    penalty_since REAL
);
CREATE TABLE IF NOT EXISTS context_turn_order (
    round_uid TEXT NOT NULL,
    position INTEGER NOT NULL,
    player INTEGER NOT NULL,
    done INTEGER NOT NULL,
    PRIMARY KEY (round_uid, position)
);

-- Handicap strokes (pops) and net scores, individual play only. hcp is GSPro's own number for the player (a golfer
-- receiving 8 strokes is -8); source says where the player's pops come from: their saved profile or only GSPro's
-- log. pops: strokes taken on the hole (negative for a plus handicap), for every hole of the round, ahead of play
-- too; gspro_pops: what GSPro's log said for the hole, once played (it wins over the profile's number);
-- net: strokes less pops, only for a finished hole. gspro_counts: GSPro has logged handicap strokes in this
-- round, the only sign that its own handicap scoring is on.
CREATE TABLE IF NOT EXISTS context_handicaps (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    hcp INTEGER,
    source TEXT,
    net_strokes INTEGER,
    net_to_par INTEGER,
    net_holes INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (round_uid, player)
);
CREATE TABLE IF NOT EXISTS context_pops (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    hole INTEGER NOT NULL,
    pops INTEGER,
    gspro_pops INTEGER,
    source TEXT,
    net INTEGER,
    PRIMARY KEY (round_uid, player, hole)
);
CREATE TABLE IF NOT EXISTS context_round_handicap (
    round_uid TEXT PRIMARY KEY,
    gspro_counts INTEGER NOT NULL
);

-- Where each shot's ball came to rest, from GSPro's own record of it (the log only says what it first
-- bounced on). A shot with no matching record has no row. Keyed by shot UUID.
CREATE TABLE IF NOT EXISTS context_shot_lies (
    round_uid TEXT NOT NULL,
    shot_uid TEXT NOT NULL,
    resting_surface TEXT NOT NULL,
    PRIMARY KEY (round_uid, shot_uid)
);

-- Closest to the pin on a tee shot that finished on the green, nearest first (rank 1).
CREATE TABLE IF NOT EXISTS context_ctp (
    round_uid TEXT NOT NULL,
    hole INTEGER NOT NULL,
    rank INTEGER NOT NULL,
    player INTEGER NOT NULL,
    distance_to_pin_m REAL,
    PRIMARY KEY (round_uid, hole, rank)
);

-- Average distance left (metres) by the distance the shot started from, in yards: band_from_yd up to
-- band_to_yd. The start distance is GSPro's distance_to_pin (metres) converted to yards.
CREATE TABLE IF NOT EXISTS context_proximity (
    round_uid TEXT NOT NULL,
    player INTEGER NOT NULL,
    band_from_yd INTEGER NOT NULL,
    band_to_yd INTEGER NOT NULL,
    average_left_m REAL NOT NULL,
    shots INTEGER NOT NULL,
    PRIMARY KEY (round_uid, player, band_from_yd)
);
"""

DERIVED = ("context_scorecard", "context_totals", "context_skins", "context_hole_winners",
           "context_round_stats", "context_player_stats", "context_ctp", "context_proximity",
           "context_round_course", "context_holes", "context_teams", "context_team_scores", "context_team_skins",
           "context_balls_used", "context_turn", "context_turn_order", "context_pace", "context_shot_lies",
           "context_handicaps", "context_pops", "context_round_handicap", "context_rounds")


# Bump it whenever a rule changes what is stored: every round is then recomputed on the next pass, which
# is what a rule change needs (the data did not change, so no signature would). History:
#   1 the first scorecard, stats and turn
#   2 proximity bands compared in yards (they were compared to metres), and the table's columns renamed
#   3 the holes' pars, scramble team scores and balls used are stored (what the dashboard pages read)
#   4 each round's tee box and pin day are stored (what the hole map and the per-shot view read)
#   5 the turn takes par from the course version when the round has no holes of its own
#   6 where each shot came to rest is stored
#   7 handicap strokes (pops) and net scores are stored
#  10 the rotation style comes from the latest settings snapshot however old it is (the 6-hour limit
#     made Classic rounds read as play out until somebody had hit twice)
#  11 a round reads GSPro's shot records only up to names.records_end, not every later one on its course
#  12 GSPro's surface 12 is the semi rough, not the fringe
#  13 the live turn's player, hole and stroke come from GSPro's event stream while it can be relied on
#     (feed.py), and an open penalty there makes the penalized player the one up; turn.changed is
#     corrected when a later answer differs; penalty events from the stream
#  14 pin_day is None until the pins tell the days apart (a tie went to Thursday)
#  15 before a round's first shot the rotation style is the settings snapshot's too (it read play out until then)
# (Numbers missing here were never released.)
RULES_VERSION = 15


def _migrate(conn):
    """Tables whose columns changed: derived data, so drop them and let them be recomputed."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(context_proximity)")}
    if cols and "band_lo" in cols:
        conn.execute("DROP TABLE context_proximity")
        conn.execute("DELETE FROM context_rounds")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(context_turn)")}
    if cols and "source" not in cols:
        conn.execute("DROP TABLE context_turn")
        conn.execute("DELETE FROM context_rounds")


def ensure_schema(conn):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name IN ('context_proximity', 'context_turn')").fetchone():
        _migrate(conn)
    conn.executescript(SCHEMA)
    events.ensure_schema(conn)      # permanent: not in DERIVED, never cleared, see events.py
    conn.commit()


def gspro_signature(cur, rid):
    """GSPro's own shot records (currentRound.dat) of this round's course, from its start to `records_end`."""
    try:
        return tuple(cur.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid),0) FROM gspro_shots WHERE lower(course_key) = "
            "lower((SELECT course FROM rounds WHERE round_id=?)) AND captured_at >= "
            "(SELECT started_at FROM rounds WHERE round_id=?) AND captured_at < ?",
            (rid, rid, names.records_end(cur, rid))).fetchone())
    except Exception:
        return (0, 0)


def settings_signature(cur):
    """The rotation style comes from the latest Settings.vgs: a new snapshot can change a round's turn order."""
    try:
        return tuple(cur.execute("SELECT COALESCE(MAX(file_id),0) FROM gspro_settings").fetchone())
    except Exception:
        return (0,)


def handicap_signature(cur, rid):
    """GSPro's handicap strokes for the round, and the profile snapshots (a new one can change the handicaps)."""
    try:
        return tuple(cur.execute(
            "SELECT (SELECT COUNT(*) FROM hole_pops WHERE round_id=?), (SELECT COALESCE(MAX(id),0) FROM hole_pops "
            "WHERE round_id=?), (SELECT COALESCE(MAX(file_id),0) FROM gspro_profiles), "
            "(SELECT COUNT(*) FROM gspro_profiles)", (rid, rid)).fetchone())
    except Exception:
        return (0, 0, 0, 0)


def prompts_signature(cur, rid):
    """A hazard or scramble dialog opening or closing is an event, though no shot changes."""
    try:
        return tuple(cur.execute("SELECT COUNT(*), COUNT(closed_at) FROM screen_prompts WHERE round_id=?",
                                 (rid,)).fetchone())
    except Exception:
        return (0, 0)


def signature(cur, rid, facts=None):
    """A cheap fingerprint of everything scorecard.compute reads for this round. `facts`: feed.latest()."""
    one = lambda sql: tuple(cur.execute(sql, (rid,)).fetchone())  # noqa: E731
    return json.dumps([
        RULES_VERSION,
        one("SELECT COUNT(*), COALESCE(MAX(id),0), COALESCE(SUM(score),0), COALESCE(SUM(holed),0), "
            "COALESCE(SUM(on_green),0), COALESCE(SUM(putt),0), COALESCE(SUM(distance_to_pin),0), "
            "COALESCE(SUM(carry),0), COUNT(fired_at), COALESCE(MAX(created_at),'') FROM shots WHERE round_id=?"),
        one("SELECT COUNT(*) FROM round_players WHERE round_id=?"),
        one("SELECT COUNT(*) FROM ball_placements WHERE round_id=?"),
        one("SELECT COALESCE(course_version,'') FROM rounds WHERE round_id=?"),
        settings_signature(cur),
        prompts_signature(cur, rid),
        handicap_signature(cur, rid),
        gspro_signature(cur, rid),
        one("SELECT COUNT(*), COALESCE(MAX(id),0), COALESCE(SUM(conceded),0), COALESCE(SUM(concede_score),0) "
            "FROM hole_events WHERE round_id=?"),
        one("SELECT COUNT(*), COALESCE(SUM(putts),0) FROM hole_putts WHERE round_id=?"),
        one("SELECT COUNT(*), COALESCE(SUM(team),0) FROM round_teams WHERE round_id=?"),
        one("SELECT COUNT(*), COALESCE(SUM(par),0) FROM round_holes WHERE round_id=?"),
        one("SELECT COALESCE(ended_at,'') FROM rounds WHERE round_id=?"),
        feed.signature(cur, rid, facts),
    ])


def course_facts(cur, rid):
    """The round's tee box and pin day against its course version. The pin day is as of the latest shot: it
    is one GSPro setting for every hole, and the shots seen so far are what reveal it."""
    geo = geometry.load(cur, rid)
    last = cur.execute("SELECT MAX(id) FROM shots WHERE round_id=?", (rid,)).fetchone()[0]
    return {"tee_box": turn.tee_box(cur, rid, geo),
            "pin_day": turn.pin_day(cur, rid, geo, last) if last is not None else None}


def _write(conn, uid, card, st, tn, pc, rc, lies, hc, sig):
    c = conn.cursor()
    for t in DERIVED[:-1]:
        c.execute("DELETE FROM %s WHERE round_uid=?" % t, (uid,))
    for p, holes in card["scores"].items():
        for h, e in holes.items():
            c.execute("INSERT INTO context_scorecard (round_uid, player, hole, strokes, par, to_par, "
                      "conceded, in_progress, team) VALUES (?,?,?,?,?,?,?,?,?)",
                      (uid, p, h, e["strokes"], e["par"], e["to_par"], int(e["conceded"]),
                       int(e["in_progress"]), card["teams"].get(p)))
    for p, t in card["totals"].items():
        c.execute("INSERT INTO context_totals (round_uid, player, holes_finished, strokes, to_par) "
                  "VALUES (?,?,?,?,?)", (uid, p, t["holes_finished"], t["strokes"], t["to_par"]))
    c.execute("INSERT INTO context_round_handicap (round_uid, gspro_counts) VALUES (?,?)",
              (uid, int(hc["gspro_counts"])))
    for p, e in hc["players"].items():
        c.execute("INSERT INTO context_handicaps (round_uid, player, hcp, source, net_strokes, net_to_par, net_holes) "
                  "VALUES (?,?,?,?,?,?,?)", (uid, p, e["hcp"], e["source"], e["net_strokes"], e["net_to_par"],
                                             e["net_holes"]))
        for h, v in e["holes"].items():
            c.execute("INSERT INTO context_pops (round_uid, player, hole, pops, gspro_pops, source, net) "
                      "VALUES (?,?,?,?,?,?,?)", (uid, p, h, v["pops"], v["gspro_pops"], v["source"], v["net"]))
    c.execute("INSERT INTO context_round_course (round_uid, tee_box, pin_day) VALUES (?,?,?)",
              (uid, rc["tee_box"], rc["pin_day"]))
    for h, par in card["pars"].items():
        c.execute("INSERT INTO context_holes (round_uid, hole, par) VALUES (?,?,?)", (uid, h, par))
    tm = st.get("team")
    if tm:
        for p in card["players"]:
            if card["teams"].get(p) is not None:
                c.execute("INSERT INTO context_teams (round_uid, player, team) VALUES (?,?,?)",
                          (uid, p, card["teams"][p]))
        for k, holes in tm["scores"].items():
            for h, e in holes.items():
                c.execute("INSERT INTO context_team_scores (round_uid, team, hole, strokes, par, to_par, conceded, "
                          "in_progress) VALUES (?,?,?,?,?,?,?,?)",
                          (uid, k, h, e["strokes"], e["par"], e["to_par"], int(e["conceded"]), int(e["in_progress"])))
        for k, n in tm["skins"].items():
            c.execute("INSERT INTO context_team_skins (round_uid, team, skins_won) VALUES (?,?,?)", (uid, k, n))
        for (p, h), n in tm["balls_used"].items():
            c.execute("INSERT INTO context_balls_used (round_uid, player, hole, balls) VALUES (?,?,?,?)",
                      (uid, p, h, n))
    c.execute("INSERT INTO context_round_stats (round_uid, skins_pending, fir_eligible) VALUES (?,?,?)",
              (uid, st["skins_pending"], st["fir_eligible"]))
    for p, n in st["skins_won"].items():
        c.execute("INSERT INTO context_skins (round_uid, player, skins_won) VALUES (?,?,?)", (uid, p, n))
    for h, w in st["hole_winner"].items():
        c.execute("INSERT INTO context_hole_winners (round_uid, hole, winner, winner_is_team) VALUES (?,?,?,?)",
                  (uid, h, w, int(st["winner_is_team"])))
    for p in st["players"]:
        c.execute("INSERT INTO context_player_stats (round_uid, player, gir, fir, putts, longest_drive_yd, "
                  "sand_opportunities, sand_saves) VALUES (?,?,?,?,?,?,?,?)",
                  (uid, p, st["gir"][p], st["fir"][p], st["putts"][p], st["longest_drive"][p],
                   st["sand_opportunities"].get(p, 0), st["sand_saves"].get(p, 0)))
    for h, entries in st["ctp"].items():
        for rank, e in enumerate(entries, start=1):
            c.execute("INSERT INTO context_ctp (round_uid, hole, rank, player, distance_to_pin_m) "
                      "VALUES (?,?,?,?,?)", (uid, h, rank, e["player"], e["dist"]))
    for p, bands in st["proximity"].items():
        for (lo, hi), v in bands.items():
            c.execute("INSERT INTO context_proximity (round_uid, player, band_from_yd, band_to_yd, average_left_m, "
                      "shots) "
                      "VALUES (?,?,?,?,?,?)", (uid, p, lo, hi, v["average"], v["shots"]))
    for p, t in pc.items():
        c.execute("INSERT INTO context_pace (round_uid, player, avg_prep_s, max_prep_s, total_prep_s, "
                  "shots_timed, last_fired_at) VALUES (?,?,?,?,?,?,?)",
                  (uid, p, t["avg_prep_s"], t["max_prep_s"], t["total_prep_s"], t["shots_timed"],
                   t["last_fired_at"]))
    if tn:
        nu = tn.get("next_up") or {}
        c.execute("INSERT INTO context_turn (round_uid, hole, par, rotation, player, on_tee, on_green, tee_box, "
                  "pin_day, distance_m, distance_yd, flat_yd, elevation_yd, lie, shot_number, to_par, "
                  "next_up_player, next_up_hole, source, penalty, penalty_since) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (uid, tn["hole"], tn["par"], tn["rotation"], tn["player"]["player"], int(tn["on_tee"]),
                   int(tn["on_green"]), tn["tee_box"], tn["pin_day"], tn["distance_m"], tn["distance_yd"],
                   tn["flat_yd"], tn["elevation_yd"], tn["lie"], tn["shot_number"], tn["to_par"],
                   nu.get("player"), nu.get("hole"), tn.get("source", "log"),
                   (tn.get("penalty") or {}).get("kind"), (tn.get("penalty") or {}).get("since")))
        for i, o in enumerate(tn["order"]):
            c.execute("INSERT INTO context_turn_order (round_uid, position, player, done) VALUES (?,?,?,?)",
                      (uid, i, o["player"], int(o["done"])))
    c.executemany("INSERT INTO context_shot_lies (round_uid, shot_uid, resting_surface) "
                  "SELECT ?, uid, ? FROM uid_index WHERE kind = 'shot' AND row_id = ?",
                  [(uid, surface, sid) for sid, surface in lies.items()])
    c.execute("INSERT OR REPLACE INTO context_rounds (round_uid, signature, computed_at) VALUES (?,?,?)",
              (uid, sig, datetime.now(timezone.utc).isoformat()))


LIVE = 3        # the newest rounds are looked at on every pass


def due(cur, position, batch):
    """What one pass of the service looks at: the rounds that can be in play (the newest LIVE and the one the
    latest shot went to), then the next `batch` of the older ones, going round them from `position`. Looking at
    every round takes over a second on a full database, which is too long to keep a live score waiting.
    Returns (round ids, the next position)."""
    try:
        newest = [r[0] for r in cur.execute("SELECT round_id FROM rounds ORDER BY started_at DESC")]
        shot = cur.execute("SELECT round_id FROM shots ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return [], 0        # the projector has not made its tables yet
    live = newest[:LIVE]
    if shot and shot[0] in newest and shot[0] not in live:
        live.append(shot[0])
    older = [r for r in newest if r not in live]
    if position >= len(older):
        position = 0
    return live[::-1] + older[position:position + batch], position + batch


def refresh(conn, force=False, only=None):
    """Recompute every round whose projected data changed (all of them with force), looking at the round ids in
    `only`, in that order, or at all of them. Returns (rounds recomputed, rounds dropped). `conn` needs
    row_factory sqlite3.Row."""
    cur = conn.cursor()
    ensure_schema(conn)
    have_ids = cur.execute("SELECT 1 FROM sqlite_master WHERE name='uid_index'").fetchone()
    rounds = cur.execute(
        "SELECT r.round_id, u.uid FROM rounds r JOIN uid_index u ON u.kind='round' AND u.row_id=r.round_id"
    ).fetchall() if have_ids else []
    stored = {r["round_uid"]: r["signature"] for r in cur.execute("SELECT round_uid, signature FROM context_rounds")}

    if only is None:
        look_at = rounds
    else:
        uids = {r[0]: r[1] for r in rounds}
        look_at = [(rid, uids[rid]) for rid in only if rid in uids]

    done = 0
    facts = feed.latest(cur)
    for rid, uid in look_at:
        sig = signature(cur, rid, facts)
        if not force and stored.get(uid) == sig:
            continue
        card = scorecard.compute(cur, rid)
        ended = cur.execute("SELECT ended_at FROM rounds WHERE round_id=?", (rid,)).fetchone()[0]
        tn = None if ended else turn.live(cur, rid, card)      # nobody is up once the round has ended
        if not ended:
            tn = feed.apply(cur, rid, card, tn, feed.live(cur, rid, facts))
        lies = turn.resting_lies(cur, rid)
        _write(conn, uid, card, stats.compute(cur, rid, card), tn, pace.compute(cur, rid, card["players"]),
               course_facts(cur, rid), lies, handicap.compute(cur, rid, card), sig)
        events.for_round(conn, rid, uid, card, tn, feed.penalties(cur, rid), lies)
        conn.commit()
        done += 1
    if events.live_readings(conn):      # club and screen readings: every pass, no signature can see them
        conn.commit()

    live = {uid for _, uid in rounds}
    gone = [u for u in stored if u not in live]
    for u in gone:
        for t in DERIVED:
            conn.execute("DELETE FROM %s WHERE round_uid=?" % t, (u,))
    if gone:
        conn.commit()
    return done, len(gone)
