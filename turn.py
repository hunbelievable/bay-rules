"""Whose turn it is: who plays next, from where and how far, between shots.

GSPro does not log it, so it is worked out from play. Reading only: every function takes a sqlite3
cursor (row_factory sqlite3.Row) over the projected database and a round id, and returns plain data.
Ported from bay-capture's dashboard/api.py (up_next and what it calls); tests/test_context.py
checks the two agree at every shot of every fixture.

The rotation styles
-------------------
* classic / putt out: players yet to tee off go first, in honors order; after that the ball farthest
  from the pin plays. Putt out orders turns exactly like classic in play.
* play out hole: each player plays the hole out; whoever finished the previous hole last tees off
  first, then the rest in honors order.
* scramble: each team's members hit once per rotation in player order, then GSPro picks the ball they
  all play next. Between teams the farthest ball plays, and a hole starts in team honors order.

Honors: players sorted by each earlier hole's score, ties keeping their previous place (a stable sort):
neither the previous hole's tee order nor the running total breaks ties the way GSPro does.

Geometry (tee box, pin day, the route a tee shot is measured along) comes from the course version the
round was played on (geometry.py), never from the disk.
"""
import math
import sqlite3
from datetime import datetime, timedelta, timezone

import geometry
import names as names_mod
from unfinished import player_finished

M_TO_YD = 1.0936133

# GSPro's Settings.vgs RotationStyle. 0 (Classic) and 2 (Putt Out) are confirmed (switched mid-round
# 2026-09-11); 1 = Play Out Hole by menu order.
ROTATION_STYLES = {0: "classic", 1: "play_out", 2: "putt_out"}

# GSPro's surface codes in currentRound.dat, decoded by cross-checking its StartingSurface against the
# log's "Penalty Surface TVGxxx" lines, putts and hole-outs. Unknown codes deliberately show nothing.
# 12 is the semi rough: the shot JSON names it "semirough", and it lies the length of a hole, not just round greens.
SURFACE_CODES = {1: "Rough", 2: "Fairway", 3: "Deep Rough", 5: "Green", 11: "Sand", 12: "Semi Rough", 18: "Tee"}
TEE_SURFACE = 18


# -- who has played and how they scored ----------------------------------------------------------

def hole_scores(cur, rid, hole, upto_id):
    """{player: score} on one hole, counted the scoreboard's way (MAX(score)+1, or the conceded score)."""
    rows = cur.execute(
        """
        SELECT s.player,
               CASE WHEN MAX(he.conceded) = 1 THEN MAX(he.concede_score)
                    ELSE MAX(s.score) + 1
               END AS score
        FROM shots s
        LEFT JOIN hole_events he
            ON he.round_id = s.round_id AND he.player = s.player AND he.hole = s.hole
        WHERE s.round_id = ? AND s.hole = ? AND s.id <= ?
        GROUP BY s.player
        HAVING COUNT(s.score) > 0
        """, (rid, hole, upto_id)).fetchall()
    return {r[0]: r[1] for r in rows}


def honors_order(cur, rid, hole, players, upto_id):
    """Honors for `hole`: start in player order, then re-sort by each earlier hole's score, ties keeping
    their previous honors place."""
    inf = float("inf")
    honors = list(players)
    for h in range(1, hole):
        score = hole_scores(cur, rid, h, upto_id)
        honors.sort(key=lambda q: score.get(q, inf))      # list.sort is stable
    return honors


def tee_order(cur, rid, hole, players, upto_id):
    """Tee order when each player plays out the hole: whoever finished the previous hole last tees off
    first, then the rest in honors order."""
    prev = cur.execute(
        "SELECT player, MAX(id) FROM shots WHERE round_id = ? AND hole = ? AND id <= ? GROUP BY player",
        (rid, hole - 1, upto_id)).fetchall()
    if not prev:
        return list(players)
    last = max(prev, key=lambda r: r[1])[0]
    return [last] + [q for q in honors_order(cur, rid, hole, players, upto_id) if q != last]


def round_players_upto(cur, rid, sid):
    return sorted(
        {r[0] for r in cur.execute("SELECT player_index FROM round_players WHERE round_id = ?", (rid,))}
        | {r[0] for r in cur.execute("SELECT DISTINCT player FROM shots WHERE round_id = ? AND id <= ?",
                                     (rid, sid))})


def rotation_of(cur, rid, sid=None):
    """How turns rotate: "scramble", "classic", "putt_out" or "play_out". Scramble comes from team
    records; otherwise GSPro's RotationStyle from the latest Settings.vgs saved before the turn in
    question (GSPro rewrites it when the setting is changed mid-round): the shot after `sid`, or now
    while the round is live. Only changed contents are captured, so that snapshot may be weeks old
    and still be what GSPro is using. Play itself is the check on it: a player hitting again after
    someone else mid-hole only happens in Classic, which overrides a play-out setting saved more than
    6 hours before the round. Before anyone has hit, the snapshot alone decides. With no snapshot, play
    decides; the default is play out hole."""
    if cur.execute("SELECT 1 FROM round_teams WHERE round_id = ?", (rid,)).fetchone():
        return "scramble"
    setting = None
    # Before the round's first shot the setting holds just the same, and play has nothing to say yet.
    first = (cur.execute("SELECT MIN(fired_at) FROM shots WHERE round_id = ?", (rid,)).fetchone()[0]
             or datetime.now(timezone.utc).isoformat())
    recent = (datetime.fromisoformat(first) - timedelta(hours=6)).isoformat()
    at = None
    if sid is not None:
        nxt = cur.execute("SELECT fired_at FROM shots WHERE round_id = ? AND id > ? "
                          "AND fired_at IS NOT NULL ORDER BY id LIMIT 1", (rid, sid)).fetchone()
        at = nxt[0] if nxt else None
    if at is None:
        ended = cur.execute("SELECT ended_at FROM rounds WHERE round_id = ?", (rid,)).fetchone()
        at = ended[0] if ended and ended[0] else datetime.now(timezone.utc).isoformat()
    try:
        row = cur.execute(
            "SELECT rotation_style, file_mtime FROM gspro_settings WHERE file_mtime <= ? "
            "ORDER BY file_mtime DESC LIMIT 1", (at,)).fetchone()
    except Exception:
        row = None      # gspro_settings does not exist until the projector has run
    if row and row[0] in ROTATION_STYLES:
        setting = ROTATION_STYLES[row[0]]
        if setting != "play_out" or row[1] >= recent:
            return setting
    by_hole = {}
    for p, h in cur.execute("SELECT player, hole FROM shots WHERE round_id = ? "
                            "AND launch_speed IS NOT NULL ORDER BY id", (rid,)):
        by_hole.setdefault(h, []).append(p)
    for seq in by_hole.values():
        runs = [p for i, p in enumerate(seq) if i == 0 or seq[i - 1] != p]
        if len(runs) != len(set(runs)):
            return "classic"
    return setting or "play_out"


# -- the course, as played ----------------------------------------------------------------------

def tee_box(cur, rid, geo):
    """Which tee box (Blue, Red, Junior...) the round is played from. GSPro logs where it sets a ball
    down (ball_placements); the first one sitting on a tee box names it. Not every tee shot logs one:
    failing that, GSPro's own record of a tee shot (StartingSurface 18) starts exactly on the box."""
    if not geo:
        return None
    if not cur.execute("SELECT MIN(fired_at) FROM shots WHERE round_id = ?", (rid,)).fetchone()[0]:
        return None
    tees = geo["tee_list"]
    for x, z in cur.execute("SELECT x, z FROM ball_placements WHERE round_id = ? ORDER BY id", (rid,)):
        for name, pos in tees:
            if math.hypot(x - pos["x"], z - pos["z"]) < 1.0:
                return name
    row = cur.execute("SELECT course, started_at FROM rounds WHERE round_id = ?", (rid,)).fetchone()
    try:
        starts = cur.execute(
            "SELECT start_x, start_z FROM gspro_shots WHERE lower(course_key) = lower(?) "
            "AND starting_surface = 18 AND captured_at >= ? AND captured_at < ? ORDER BY captured_at",
            (row["course"], row["started_at"], names_mod.records_end(cur, rid))).fetchall() if row else []
    except Exception:
        starts = []
    for sx, sz in starts:
        for name, pos in tees:
            if sx is not None and math.hypot(sx - pos["x"], sz - pos["z"]) < 1.0:
                return name
    return None


def find_active_pin(pins, pts, tol=0.5):
    """Which pin (Thursday-Sunday) GSPro is using: the one the most shots sit exactly distance_to_pin
    away from. It is a GSPro setting, not the calendar day. None until a shot fits within tol metres,
    and None while two pins fit equally well: the days' pins sit a few metres apart and a shot only
    fixes a distance, so early on a hole (one shot) the first listed pin, Thursday, used to win a
    tie it had not earned."""
    best, tied = None, False
    for p in pins:
        fits = sum(1 for x, z, d in pts if abs(math.hypot(x - p["x"], z - p["z"]) - d) <= tol)
        if not fits:
            continue
        if best is None or fits > best[0]:
            best, tied = (fits, p), False
        elif fits == best[0]:
            tied = True
    return best[1] if best and not tied else None


def pin_day(cur, rid, geo, upto_id):
    """The pin day GSPro uses for the round, or None until the pins tell the days apart. It is one
    setting for every hole, so a hole nobody has hit on yet takes the day located on the holes before
    it. A hole whose shots fit two days equally says nothing; if the holes that do say something split
    evenly between days the answer is None too, never a guess."""
    if not geo:
        return None
    days = {}
    for (h,) in cur.execute("SELECT DISTINCT hole FROM shots WHERE round_id = ? AND id <= ?",
                            (rid, upto_id)).fetchall():
        pts = [(r["x"], r["z"], r["distance_to_pin"]) for r in cur.execute(
            "SELECT x, z, distance_to_pin, holed FROM shots WHERE round_id = ? AND hole = ? AND id <= ?",
            (rid, h, upto_id)) if r["x"] is not None and r["distance_to_pin"] is not None and not r["holed"]]
        pin = find_active_pin(geo["pins"].get(h, []), pts)
        if pin:
            days[pin["day"]] = days.get(pin["day"], 0) + 1
    if not days:
        return None
    top = max(days.values())
    leaders = [d for d, n in days.items() if n == top]
    return leaders[0] if len(leaders) == 1 else None


def hole_tee_pin(cur, rid, geo, hole, sid):
    """(tee box name, pin day, tee position, pin position, tee-shot route) for a hole. The route is the
    points GSPro measures a tee distance along: through the aim points when the hole has a second one
    (339.9 yd as GSPro shows, on a hole of Johnny Goodman), otherwise straight to the pin even on a
    dogleg with a single aim point (223.4 yd). Two observations: recheck on more two-aim-point holes."""
    tees = (geo or {}).get("tees", {}).get(hole, {})
    box = tee_box(cur, rid, geo)
    day = pin_day(cur, rid, geo, sid)
    tee = tees.get(box) if box else None
    pin = next((p for p in (geo or {}).get("pins", {}).get(hole, []) if p["day"] == day), None)
    route = None
    if tee and pin:
        aims = [tees[a] for a in ("AimPoint1", "AimPoint2") if a in tees]
        route = [tee] + aims + [pin] if "AimPoint2" in tees else [tee, pin]
    return box, day, tee, pin, route


# -- the turn ------------------------------------------------------------------------------------

def hole_pars(cur, rid):
    """{hole: par} for the round: its own holes, or when none are in yet (GSPro loaded the course before
    its file was captured) those of the course version it is played on. Empty when neither is known."""
    pars = {r[0]: r[1] for r in cur.execute("SELECT hole, par FROM round_holes WHERE round_id = ?", (rid,))}
    if pars:
        return pars
    try:
        return {r[0]: r[1] for r in cur.execute(
            "SELECT h.hole, h.par FROM course_holes h JOIN rounds r ON r.course_version = h.course_version "
            "WHERE r.round_id = ?", (rid,))}
    except sqlite3.OperationalError:
        return {}       # no course has been captured: the table does not exist yet


def next_turn(cur, rid, geo, sid, hole, player, order, rotation, ball=None):
    """The up-next payload. order = [(player, done)]. ball = the player's latest shot row on the hole
    when they play from a lie (distance and elevation from it); None when they play from the tee (tee
    box to pin in 3D, as GSPro's leaderboard shows). None past the last hole."""
    pars = hole_pars(cur, rid)
    if hole not in pars:
        return None
    names = names_mod.player_names(cur, rid)
    box, day, tee, pin, route = hole_tee_pin(cur, rid, geo, hole, sid)
    out = {
        "hole": hole,
        "par": pars[hole],
        "rotation": rotation,
        "player": {"player": player, "name": names.get(player)},
        "order": [{"player": q, "name": names.get(q), "done": done} for q, done in order],
        "on_tee": ball is None,
        # GSPro shows a ball on the green that still has to putt in feet
        "on_green": bool(ball is not None and ball["on_green"]),
        "tee_box": box,
        "pin_day": day,
        "distance_m": None,
        "distance_yd": None,
        "flat_yd": None,
        "elevation_yd": None,
    }
    if route:
        legs = list(zip(route, route[1:]))
        d = sum(math.sqrt((b["x"] - a["x"]) ** 2 + (b["y"] - a["y"]) ** 2 + (b["z"] - a["z"]) ** 2)
                for a, b in legs)
        flat = sum(math.hypot(b["x"] - a["x"], b["z"] - a["z"]) for a, b in legs)
        out["flat_yd"] = flat * M_TO_YD      # the hole header's figure, rounded
        if ball is None:
            out.update(distance_m=d, distance_yd=d * M_TO_YD, elevation_yd=(pin["y"] - tee["y"]) * M_TO_YD)
    if ball is not None and ball["distance_to_pin"] is not None:
        out.update(distance_m=ball["distance_to_pin"], distance_yd=ball["distance_to_pin"] * M_TO_YD)
        if pin and ball["y"] is not None:
            out["elevation_yd"] = (pin["y"] - ball["y"]) * M_TO_YD
    return out


def classic_up_next(cur, rid, sid, h, players, geo, putt_out=False):
    """Classic rotation: players yet to tee off go first, in honors order; after that the ball farthest
    from the pin plays. When everyone has finished the hole, the next one starts in honors order (no
    "last to finish tees off first"). Putt Out is the same except a player whose ball is on the green
    keeps putting until they have holed out, which in play orders turns exactly like Classic."""
    remaining = [q for q in players if not player_finished(cur, rid, q, h, sid)]
    hole = h
    if not remaining:
        hole, remaining = h + 1, list(players)
    honors = honors_order(cur, rid, hole, players, sid)
    balls = {q: cur.execute(
        "SELECT distance_to_pin, x, y, z, on_green FROM shots WHERE round_id = ? AND player = ? AND hole = ? "
        "AND id <= ? AND launch_speed IS NOT NULL ORDER BY id DESC LIMIT 1",
        (rid, q, hole, sid)).fetchone() for q in remaining}
    inf = float("inf")

    def farthest_first(q):
        b = balls[q]
        d = inf if b is None else (b["distance_to_pin"] if b["distance_to_pin"] is not None else -1)
        return (-d, honors.index(q))

    order = sorted(remaining, key=farthest_first)
    done = [q for q in honors if q not in remaining]
    nxt = order[0]
    return next_turn(cur, rid, geo, sid, hole, nxt, [(q, False) for q in order] + [(q, True) for q in done],
                     "putt_out" if putt_out else "classic", ball=balls[nxt])


def team_honors(cur, rid, hole, members, upto_id):
    """Teams in honors order for `hole`: team index order, re-sorted by each earlier hole's team score
    (teammates share a score, so the team's is the max of theirs), ties keeping their previous place."""
    inf = float("inf")
    order = sorted(members)
    for h in range(1, hole):
        sc = hole_scores(cur, rid, h, upto_id)
        team_sc = {t: max((sc[p] for p in members[t] if p in sc), default=inf) for t in order}
        order.sort(key=lambda t: team_sc[t])      # list.sort is stable
    return order


def scramble_up_next(cur, rid, sid, h, geo):
    """Scramble: each team's members hit once per rotation in player order, then GSPro picks the ball
    they all play next. Between teams the farthest ball plays, and a hole starts in team honors order."""
    members = {}
    for r in cur.execute("SELECT player, team FROM round_teams WHERE round_id = ?", (rid,)):
        members.setdefault(r["team"], []).append(r["player"])
    if not members:
        return None
    for t in members:
        members[t].sort()

    def hole_state(hole):
        """Per team: shots so far this hole, whose turn within the rotation, the ball they are playing
        from (their last pick) and whether they have finished."""
        state = {}
        for t, mem in members.items():
            marks = ",".join("?" * len(mem))
            shots = cur.execute(
                "SELECT id, player, distance_to_pin, y, on_green, holed, scramble_chosen FROM shots "
                "WHERE round_id = ? AND hole = ? AND player IN (%s) AND id <= ? ORDER BY id" % marks,
                (rid, hole, *mem, sid)).fetchall()
            later = cur.execute(
                "SELECT 1 FROM shots WHERE round_id = ? AND hole = ? AND player IN (%s) AND id > ?" % marks,
                (rid, hole, *mem, sid)).fetchone()
            done = not later and (
                any(s["holed"] for s in shots)
                or bool(cur.execute("SELECT 1 FROM hole_putts WHERE round_id = ? AND hole = ? "
                                    "AND player IN (%s)" % marks, (rid, hole, *mem)).fetchone()))
            mid = len(shots) % len(mem)      # 0 = rotation complete, else this many have hit
            rotation_start = shots[len(shots) - mid]["id"] if mid else None
            picks = [s for s in shots if s["scramble_chosen"] == 1
                     and (rotation_start is None or s["id"] < rotation_start)]
            state[t] = {"shots": shots, "mid": mid, "ball": picks[-1] if picks else None, "done": done}
        return state

    hole = h
    state = hole_state(hole)
    if all(v["done"] for v in state.values()):
        hole += 1
        state = hole_state(hole)
    order = team_honors(cur, rid, hole, members, sid)
    live = [t for t in order if not state[t]["done"]]
    if not live:
        return None

    mid_team = next((t for t in live if state[t]["mid"]), None)
    if mid_team is not None:
        team = mid_team                          # part-way through a rotation: next member hits
    else:
        untee = [t for t in live if not state[t]["shots"]]
        if untee:
            team = untee[0]                      # still to tee off, in honors order
        else:
            team = max(live, key=lambda t: (state[t]["ball"]["distance_to_pin"]
                                            if state[t]["ball"] and state[t]["ball"]["distance_to_pin"] is not None
                                            else float("inf")))
    st = state[team]
    nxt = members[team][st["mid"]] if st["mid"] < len(members[team]) else members[team][0]
    seq = [(q, False) for q in members[team][st["mid"]:]]
    seq += [(q, False) for t in live if t != team for q in members[t]]
    seq += [(q, True) for t in order if state[t]["done"] for q in members[t]]
    return next_turn(cur, rid, geo, sid, hole, nxt, seq, "scramble", ball=st["ball"])


def up_next(cur, rid, shot, geo):
    """Who plays next and from how far, between turns. Classic: after every shot. Play out hole: once
    `shot` ends its player's hole, the next to tee off; None while they are still on the hole (they hit
    again). Scramble: the team rotates. `shot` needs id, hole and player."""
    rotation = rotation_of(cur, rid, shot["id"])
    sid, h = shot["id"], shot["hole"]
    if rotation == "scramble":
        return scramble_up_next(cur, rid, sid, h, geo)
    players = round_players_upto(cur, rid, sid)
    if rotation in ("classic", "putt_out"):
        return classic_up_next(cur, rid, sid, h, players, geo, putt_out=rotation == "putt_out")

    def finished(q):
        return player_finished(cur, rid, q, h, sid)

    if not finished(shot["player"]):
        return None
    started = {r[0] for r in cur.execute(
        "SELECT DISTINCT player FROM shots WHERE round_id = ? AND hole = ? AND id <= ?", (rid, h, sid))}
    if any(q not in started for q in players):
        hole = h
    elif all(finished(q) for q in started):
        hole = h + 1
    else:
        return None      # someone who started the hole is still playing it
    order = tee_order(cur, rid, hole, players, sid)
    waiting = [q for q in order if q not in started] if hole == h else order
    return next_turn(cur, rid, geo, sid, hole, waiting[0],
                     [(q, q in started and hole == h) for q in order], "play_out")


# -- for the HUDs --------------------------------------------------------------------------------

def lie_of(cur, rid, course, shot):
    """Where a ball actually came to rest, from GSPro's own record of the shot (EndingSurface); our log
    line only says what it first bounced on. Matched on the player's name, hole and ball speed, not on
    the shot count: GSPro adds a record with the same ball speed for a penalty, re-tee or auto-putt."""
    if not shot or shot["launch_speed"] is None or not course:
        return None
    name = names_mod.file_names(cur, rid).get(shot["player"])
    if not name:
        return None
    try:
        row = cur.execute(
            "SELECT ending_surface FROM gspro_shots WHERE lower(course_key) = lower(?) "
            "AND hole = ? AND player_name = ? AND abs(ball_speed - ?) <= 0.05 AND captured_at < ? "
            # a conceded putt is recorded as a gimme; prefer a normal record if both exist
            "ORDER BY is_gimme, captured_at DESC, hole_shot DESC LIMIT 1",
            (course, shot["hole"], name, shot["launch_speed"], names_mod.records_end(cur, rid))).fetchone()
    except Exception:
        return None
    return SURFACE_CODES.get(row["ending_surface"]) if row else None


def resting_lies(cur, rid):
    """{shot id: where the ball came to rest} for a whole round, by lie_of's match, from one read of
    GSPro's records. Only the records captured from the round's start until the next round starts: the
    same course played again must not answer for this round. Shots with no matching record are left out."""
    row = cur.execute("SELECT course, started_at FROM rounds WHERE round_id = ?", (rid,)).fetchone()
    if not row or not row[0] or not row[1]:
        return {}
    course, started = row[0], row[1]
    following = cur.execute("SELECT MIN(started_at) FROM rounds WHERE started_at > ?", (started,)).fetchone()[0]
    try:
        records = cur.execute(
            "SELECT hole, player_name, ball_speed, ending_surface FROM gspro_shots "
            "WHERE lower(course_key) = lower(?) AND captured_at >= ? AND (? IS NULL OR captured_at < ?) "
            # best first, as lie_of orders them
            "ORDER BY is_gimme, captured_at DESC, hole_shot DESC", (course, started, following, following)).fetchall()
    except sqlite3.OperationalError:
        return {}       # no GSPro records at all
    by_player = {}
    for r in records:
        if r[2] is not None:
            by_player.setdefault((r[0], r[1]), []).append((r[2], r[3]))
    names = names_mod.file_names(cur, rid)
    out = {}
    for sid, player, hole, speed in cur.execute(
            "SELECT id, player, hole, launch_speed FROM shots WHERE round_id = ? AND launch_speed IS NOT NULL",
            (rid,)).fetchall():
        for ball_speed, surface in by_player.get((hole, names.get(player)), ()):
            if abs(ball_speed - speed) <= 0.05:
                if surface in SURFACE_CODES:
                    out[sid] = SURFACE_CODES[surface]
                break
    return out


def next_up_after(cur, rid, n, sid):
    """Who plays after the player at the ball: {player, name, hole}.
    * Someone else still to play this hole: the first of them in n["order"].
    * Otherwise the next hole's first to tee, once it is known: play out hole, whoever finishes the hole
      last tees off first (the player at the ball now); classic and putt out, honors: best score on this
      hole, ties keeping this hole's honors order. The player at the ball will score at least the shot
      they are about to hit, so if even that cannot take honors, the leader among the finished players
      tees off first. Otherwise it is not settled yet: None.
    * None on the round's last hole, and for scramble."""
    at, hole = n["player"]["player"], n["hole"]
    for o in n["order"][1:]:
        if not o["done"] and o["player"] != at:
            return {"player": o["player"], "name": o["name"], "hole": hole}
    if n["rotation"] not in ("play_out", "classic", "putt_out"):
        return None
    last_hole = max(hole_pars(cur, rid), default=None)
    if last_hole is None or hole >= last_hole:
        return None
    if n["rotation"] == "play_out":
        return {"player": at, "name": n["player"]["name"], "hole": hole + 1}

    players = [o["player"] for o in n["order"]]
    scores = hole_scores(cur, rid, hole, sid)      # final for everyone but `at`
    if n.get("shot_number") is None:
        return None
    scores[at] = n["shot_number"]                  # `at`'s best possible score
    inf = float("inf")
    first = sorted(honors_order(cur, rid, hole, players, sid), key=lambda q: scores.get(q, inf))[0]
    if first == at:
        return None                                # `at` can still take honors
    name = next((o["name"] for o in n["order"] if o["player"] == first), None)
    return {"player": first, "name": name, "hole": hole + 1}


def live(cur, rid, card, last=None):
    """The turn in play, as the HUDs show it: up_next plus the lie the next player hits from, the shot
    number they are about to play, their score to par before this hole, and who plays after them. None
    for a round with no shot, or when nobody is up (a play-out hole's player still on it falls back to
    them again). `card` is the round's scorecard (scorecard.compute); `last` is the shot to read the
    turn after (default: the latest)."""
    if last is None:
        last = cur.execute(
            "SELECT id, player, hole, score, distance_to_pin, carry, surface, club_name, strokes, vla, hla, "
            "on_green, holed, launch_speed FROM shots WHERE round_id = ? ORDER BY id DESC LIMIT 1",
            (rid,)).fetchone()
    if not last:
        return None
    geo = geometry.load(cur, rid)
    course = (cur.execute("SELECT course FROM rounds WHERE round_id = ?", (rid,)).fetchone() or [None])[0]
    n = up_next(cur, rid, last, geo)
    if not n and rotation_of(cur, rid, last["id"]) == "play_out" \
            and not player_finished(cur, rid, last["player"], last["hole"], last["id"]):
        # Play out hole: up_next is None while the shooter is still on the hole, but the HUD needs their
        # next shot, which is them again, from their ball.
        ball = cur.execute(
            "SELECT distance_to_pin, x, y, z, on_green FROM shots WHERE round_id = ? AND player = ? "
            "AND hole = ? AND id <= ? AND launch_speed IS NOT NULL ORDER BY id DESC LIMIT 1",
            (rid, last["player"], last["hole"], last["id"])).fetchone()
        # Everyone else in tee order (not player number), those who have finished the hole marked done.
        tee = tee_order(cur, rid, last["hole"], round_players_upto(cur, rid, last["id"]), last["id"])
        order = [(last["player"], False)] + [
            (q, player_finished(cur, rid, q, last["hole"], last["id"])) for q in tee if q != last["player"]]
        n = next_turn(cur, rid, geo, last["id"], last["hole"], last["player"], order, "play_out", ball=ball)
    if not n:
        return None
    pid, hole = n["player"]["player"], n["hole"]
    if n["on_tee"]:
        n["lie"] = "Tee"
    else:
        ball = cur.execute(
            "SELECT * FROM shots WHERE round_id = ? AND player = ? AND hole = ? "
            "AND launch_speed IS NOT NULL ORDER BY id DESC LIMIT 1", (rid, pid, hole)).fetchone()
        n["lie"] = lie_of(cur, rid, course, ball)

    # score on a shot row = strokes before that shot, so the next is MAX(score) + 2
    prev = cur.execute("SELECT MAX(score) FROM shots WHERE round_id = ? AND player = ? AND hole = ? AND id <= ?",
                       (rid, pid, hole, last["id"])).fetchone()[0]
    n["shot_number"] = 1 if prev is None else prev + 2

    tp = [e["to_par"] for h, e in card["scores"].get(pid, {}).items()
          if h != hole and not e["in_progress"] and e["to_par"] is not None]
    n["to_par"] = sum(tp) if tp else 0
    n["next_up"] = next_up_after(cur, rid, n, last["id"])
    return n
