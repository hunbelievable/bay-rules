"""A round's skins and statistics, from the projected tables and a scorecard.

Reading only: takes a sqlite3 cursor (row_factory sqlite3.Row), a round id and that round's
scorecard (scorecard.compute) and returns plain data. Ported from bay-capture's
dashboard/api.py api_scoreboard; tests/test_context.py checks every figure against it on every
fixture.

Where the ball finished
-----------------------
`shots.surface` is only the FIRST BOUNCE and `shots.on_green` comes from a log line GSPro mostly
writes for auto-putts. GSPro's own per-shot records (currentRound.dat, projected into
`gspro_shots`) carry EndingSurface: where the ball came to rest. GIR, FIR and closest to pin use
those for every player they cover, and fall back to the log columns for anyone they do not (rounds
captured before the round-file collector existed).

Not here yet: pace of play (timers) and turn order.
"""
import names as names_mod
from skins import compute_skins

GREEN_SURFACE = 5        # GSPro's EndingSurface codes in currentRound.dat
FAIRWAY_SURFACE = 2
TEE_SURFACE = 18
YARDS_PER_METRE = 1.0936133   # GSPro positions and TotalDistance are metres

# Proximity: the band is chosen by the distance the shot started from, in yards (distance_to_pin is
# metres, converted here), and the result is the average distance_to_pin left, still in metres. The
# edges are the ones the dashboard has always used; they were once compared to metres by mistake.
PROX_BANDS = [(10, 30), (30, 50), (50, 100), (100, 125), (125, 150), (150, 175), (175, 200), (200, 225)]


def _gspro_shots(cur, rid, course):
    """GSPro's own per-shot records for this round, bounded by its window: from its start until the
    next round begins. Empty when the round-file collector was not running."""
    row = cur.execute("SELECT started_at FROM rounds WHERE round_id = ?", (rid,)).fetchone()
    if not row or not row["started_at"] or not course:
        return []
    nxt = cur.execute("SELECT MIN(started_at) FROM rounds WHERE started_at > ?", (row["started_at"],)).fetchone()[0]
    try:
        return cur.execute(
            "SELECT player_name, hole, hole_shot, starting_surface, ending_surface, is_putt, "
            "distance_to_pin, total_distance FROM gspro_shots "
            "WHERE lower(course_key) = lower(?) AND captured_at >= ? AND (? IS NULL OR captured_at < ?) "
            # ShotResult 1 is a shot taken back by a mulligan; GSPro keeps some in the file.
            "AND COALESCE(shot_result, 0) <> 1 ORDER BY hole, hole_shot",
            (course, row["started_at"], nxt, nxt)).fetchall()
    except Exception:
        return []


def compute(cur, rid, card):
    players, scores, teams, pars = card["players"], card["scores"], card["teams"], card["pars"]
    holes = sorted(pars)
    out = {"players": players}

    # -- skins ----------------------------------------------------------------------------
    # `players` is everyone who has hit, so it is the whole field only once play has moved past the
    # round's first hole: before that, in play out the first player to finish hole 1 would win it
    # before the next one tees off.
    unsettled = set()
    ended = cur.execute("SELECT ended_at FROM rounds WHERE round_id = ?", (rid,)).fetchone()
    first = cur.execute("SELECT hole FROM shots WHERE round_id = ? ORDER BY id LIMIT 1", (rid,)).fetchone()
    if first and not (ended and ended[0]) and not cur.execute(
            "SELECT 1 FROM shots WHERE round_id = ? AND hole != ?", (rid, first[0])).fetchone():
        unsettled.add(first[0])

    skins_won, hole_winner, pending = compute_skins(scores, holes, players, unsettled)
    out["winner_is_team"] = False
    if teams:
        # Scramble: the team is the unit, teammates always tie, so skins go to teams.
        keys = sorted({t for t in teams.values() if t is not None})
        members = {k: [p for p in players if teams.get(p) == k] for k in keys}
        keys = [k for k in keys if members[k]]
        team_scores = {}
        for k in keys:
            ts = {}
            for p in members[k]:
                for h, e in scores[p].items():
                    if h not in ts or e["strokes"] > ts[h]["strokes"]:
                        ts[h] = e
            team_scores[k] = ts
        team_skins, hole_winner, pending = compute_skins(team_scores, holes, keys, unsettled)
        skins_won = {p: team_skins.get(teams.get(p), 0) for p in players}
        out["winner_is_team"] = True
        # How many of each player's balls the team played on each hole (a scramble pick lands on one ball).
        balls = {(r["player"], r["hole"]): r["n"] for r in cur.execute(
            "SELECT player, hole, COUNT(*) AS n FROM shots WHERE round_id = ? AND scramble_chosen = 1 "
            "GROUP BY player, hole", (rid,))}
        out["team"] = {"members": members, "scores": team_scores, "skins": team_skins, "balls_used": balls}
    out.update(skins_won=skins_won, hole_winner=hole_winner, skins_pending=pending)

    # -- where the ball finished, from GSPro's own records ------------------------------------
    course = (cur.execute("SELECT course FROM rounds WHERE round_id = ?", (rid,)).fetchone() or [None])[0]
    gspro_rows = _gspro_shots(cur, rid, course)
    idx_by_name = names_mod.index_by_name(cur, rid)
    covered, tee_end, tee_dist, gir_set = set(), {}, {}, set()
    for r in gspro_rows:
        p = idx_by_name.get((r["player_name"] or "").lower())
        par = pars.get(r["hole"])
        if p is None or par is None:
            continue
        covered.add(p)
        if r["hole_shot"] == 1 and not r["is_putt"]:
            tee_end[(p, r["hole"])] = r["ending_surface"]
            tee_dist[(p, r["hole"])] = r["distance_to_pin"]
        if r["ending_surface"] == GREEN_SURFACE and not r["is_putt"] and r["hole_shot"] <= par - 2:
            gir_set.add((p, r["hole"]))

    # -- closest to pin: a tee shot that finishes on the green ---------------------------------
    ctp_rows = cur.execute(
        """
        SELECT hole, player, MIN(distance_to_pin) AS distance_to_pin
        FROM (
            SELECT hole, player, distance_to_pin, on_green, putt,
                   ROW_NUMBER() OVER (PARTITION BY player, hole ORDER BY id) AS shot_num
            FROM shots WHERE round_id = ?
        )
        -- putt = 0: when a hole's earlier shots are missing, its first row can be the holed putt
        WHERE shot_num = 1 AND on_green = 1 AND putt = 0 AND distance_to_pin IS NOT NULL
        GROUP BY hole, player
        ORDER BY hole, distance_to_pin ASC
        """, (rid,)).fetchall()
    ctp = {}
    for (p, h), surf in tee_end.items():
        if surf == GREEN_SURFACE and tee_dist.get((p, h)) is not None:
            ctp.setdefault(h, []).append({"player": p, "dist": tee_dist[(p, h)]})
    for r in ctp_rows:
        if r["player"] in covered:
            continue        # GSPro's own record already answered for this player
        ctp.setdefault(r["hole"], []).append({"player": r["player"], "dist": r["distance_to_pin"]})
    for h in ctp:
        ctp[h].sort(key=lambda e: e["dist"])
    out["ctp"] = ctp

    # -- GIR and FIR -------------------------------------------------------------------------
    # Shot rank within the hole, not the stored score: auto-putt fires extra ActivePlayer lines
    # that inflate the score before Logging tdist, so the score is no stroke counter.
    gir_holes = {p: set() for p in players}
    fir_holes = {p: set() for p in players}
    par45 = set()
    for p, h in gir_set:
        if p in gir_holes:
            gir_holes[p].add(h)
    for (p, h), surf in tee_end.items():
        if p in fir_holes and pars.get(h) in (4, 5):
            par45.add(h)
            if surf == FAIRWAY_SURFACE:
                fir_holes[p].add(h)
    for r in cur.execute(
            """SELECT player, hole, surface, on_green, putt,
                      ROW_NUMBER() OVER (PARTITION BY player, hole ORDER BY id) AS shot_num
               FROM shots WHERE round_id = ?""", (rid,)):
        p, h, par = r["player"], r["hole"], pars.get(r["hole"])
        if par is None or p in covered or p not in gir_holes:
            continue        # answered by GSPro's records, or a shot stored before the scorecard lists its player
        if r["on_green"] and not r["putt"] and r["shot_num"] <= par - 2:
            gir_holes[p].add(h)
        if r["shot_num"] == 1 and par in (4, 5):
            par45.add(h)
            if r["surface"] == "fairway":
                fir_holes[p].add(h)
    out["gir"] = {p: len(gir_holes[p]) for p in players}
    out["fir"] = {p: len(fir_holes[p]) for p in players}
    out["fir_eligible"] = len(par45)

    # -- putts: real putts (shot rows) plus auto-putted and conceded strokes ------------------
    putts = {p: 0 for p in players}
    for r in cur.execute("SELECT player, COUNT(*) AS cnt FROM shots WHERE round_id = ? AND putt = 1 "
                         "GROUP BY player", (rid,)):
        putts[r["player"]] = r["cnt"]
    for r in cur.execute("SELECT player, SUM(putts) AS total FROM hole_putts WHERE round_id = ? "
                         "GROUP BY player", (rid,)):
        putts[r["player"]] = putts.get(r["player"], 0) + (r["total"] or 0)
    out["putts"] = putts

    # -- longest drive (yards): a tee shot that came to rest on the fairway -------------------
    # GSPro's own TotalDistance (start to rest, metres). A tee shot is the hole's first or any
    # played off the tee (StartingSurface 18, e.g. a re-tee).
    longest, ld_covered = {}, set()
    for r in gspro_rows:
        p = idx_by_name.get((r["player_name"] or "").lower())
        if p is None:
            continue
        ld_covered.add(p)
        if ((r["hole_shot"] == 1 or r["starting_surface"] == TEE_SURFACE) and not r["is_putt"]
                and r["ending_surface"] == FAIRWAY_SURFACE and (r["total_distance"] or 0) > 0):
            longest[p] = max(longest.get(p, 0), r["total_distance"] * YARDS_PER_METRE)
    # Players GSPro's records do not cover: the log's carry (yards) + roll (feet) of a tee shot
    # (score 0) whose first bounce was fairway.
    for r in cur.execute(
            """SELECT player, MAX(carry + COALESCE(roll_ft, 0) / 3.0) AS ld FROM shots
               WHERE round_id = ? AND score = 0 AND surface = 'fairway' AND carry IS NOT NULL AND carry > 0
               GROUP BY player""", (rid,)):
        if r["player"] not in ld_covered:
            longest[r["player"]] = r["ld"]
    out["longest_drive"] = {p: (round(longest[p], 1) if p in longest else None) for p in players}

    # -- sand saves: holes where the player was in sand, and par or better ----------------------
    opps = {p: 0 for p in players}
    saves = {p: 0 for p in players}
    for r in cur.execute(
            """SELECT s.player, s.hole, MAX(s.score) + 1 AS hole_score,
                      MAX(CASE WHEN s.surface = 'sand' THEN 1 ELSE 0 END) AS in_sand, rh.par
               FROM shots s
               JOIN hole_events he ON he.round_id = s.round_id AND he.hole = s.hole
               LEFT JOIN round_holes rh ON rh.round_id = s.round_id AND rh.hole = s.hole
               WHERE s.round_id = ? GROUP BY s.player, s.hole""", (rid,)):
        e = scores.get(r["player"], {}).get(r["hole"])
        if e and e["in_progress"]:
            continue        # not saved or missed until the hole is finished
        if r["in_sand"]:
            p = r["player"]
            opps[p] = opps.get(p, 0) + 1
            hole_score = e["strokes"] if e else r["hole_score"]     # concedes, scramble team score
            if r["par"] is not None and hole_score <= r["par"]:
                saves[p] = saves.get(p, 0) + 1
    out["sand_opportunities"], out["sand_saves"] = opps, saves

    out["proximity"] = proximity(cur, rid)
    return out


def proximity(cur, rid):
    """{player: {(from_yd, to_yd): {"average", "shots"}}}: the average distance left (metres) by the
    distance a shot started from (yards). A shot's start is the previous shot's distance_to_pin."""
    acc = {}
    for r in cur.execute(
            """SELECT s1.player, s0.distance_to_pin AS start_dist, s1.distance_to_pin AS end_dist
               FROM shots s1
               JOIN shots s0 ON s0.round_id = s1.round_id AND s0.player = s1.player
                            AND s0.hole = s1.hole AND s0.score = s1.score - 1
               WHERE s1.round_id = ? AND s0.distance_to_pin IS NOT NULL AND s1.distance_to_pin IS NOT NULL
                 AND s0.distance_to_pin >= ?
               ORDER BY s1.player, s0.distance_to_pin""", (rid, PROX_BANDS[0][0] / YARDS_PER_METRE)):
        start_yd = r["start_dist"] * YARDS_PER_METRE
        for lo, hi in PROX_BANDS:
            if lo <= start_yd < hi:
                acc.setdefault(r["player"], {}).setdefault((lo, hi), []).append(r["end_dist"])
                break
    return {p: {band: {"average": round(sum(v) / len(v), 1), "shots": len(v)} for band, v in bands.items()}
            for p, bands in acc.items()}
