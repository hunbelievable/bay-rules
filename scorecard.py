"""A round's scorecard, from the projected tables.

Pure reading: takes a sqlite3 cursor (row_factory sqlite3.Row) over bay-capture's
projected database and a round id, returns plain data. Nothing here writes or knows about HTTP.

The rules:

* Never sum shot rows for a score. A hole's score is the running score GSPro logs (the highest
  `score` stored for the hole, plus one: it is logged before the stroke is counted), or the
  conceded score when the hole was conceded.
* A hole a player is still playing is `in_progress`: its strokes are the count so far and it is
  no result, so it has no to-par and every total skips it.
* Scramble: teammates share one score per hole, so every member gets the team's highest.
* Par comes from round_holes. A hole with no par has `par`/`to_par` null.
"""
from unfinished import unfinished_holes


def _has_table(cur, name):
    return cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def compute(cur, rid):
    pars = {r["hole"]: r["par"] for r in cur.execute(
        "SELECT hole, par FROM round_holes WHERE round_id = ? ORDER BY hole", (rid,))}
    if not pars:
        # The round's own holes are not in yet (nothing has logged them): the pars of the course
        # version it was played on, for the holes with shots. None where no course was captured.
        course = {r["hole"]: r["par"] for r in cur.execute(
            "SELECT h.hole, h.par FROM course_holes h JOIN rounds r ON r.course_version = h.course_version "
            "WHERE r.round_id = ?", (rid,))} if _has_table(cur, "course_holes") else {}
        pars = {r["hole"]: course.get(r["hole"]) for r in cur.execute(
            "SELECT DISTINCT hole FROM shots WHERE round_id = ? ORDER BY hole", (rid,))}

    players = [r["player"] for r in cur.execute(
        "SELECT DISTINCT player FROM shots WHERE round_id = ? ORDER BY player", (rid,))]

    scores = {}
    for p in players:
        scores[p] = {}
        rows = cur.execute(
            """
            SELECT s.hole,
                   CASE WHEN MAX(he.conceded) = 1 THEN MAX(he.concede_score)
                        ELSE MAX(s.score) + 1
                   END AS score,
                   MAX(COALESCE(he.conceded, 0)) AS conceded
            FROM shots s
            LEFT JOIN hole_events he
                ON he.round_id = s.round_id AND he.player = s.player AND he.hole = s.hole
            WHERE s.round_id = ? AND s.player = ?
            GROUP BY s.hole
            HAVING COUNT(s.score) > 0
            ORDER BY s.hole
            """, (rid, p)).fetchall()
        for r in rows:
            scores[p][r["hole"]] = {"strokes": r["score"], "conceded": bool(r["conceded"]),
                                    "in_progress": False}

    teams = {r["player"]: r["team"] for r in cur.execute(
        "SELECT player, team FROM round_teams WHERE round_id = ?", (rid,)) if r["team"] is not None}
    if teams:
        team_max = {}
        for p in players:
            if p in teams:
                for h, e in scores[p].items():
                    k = (teams[p], h)
                    team_max[k] = max(team_max.get(k, e["strokes"]), e["strokes"])
        for p in players:
            if p in teams:
                for h, e in scores[p].items():
                    e["strokes"] = team_max[(teams[p], h)]

    for p, h in unfinished_holes(cur, rid):
        e = scores.get(p, {}).get(h)
        if e:
            e["in_progress"] = True

    for p in players:
        for h, e in scores[p].items():
            par = pars.get(h)
            e["par"] = par
            e["to_par"] = None if e["in_progress"] or par is None else e["strokes"] - par

    totals = {}
    for p in players:
        done = [(h, e) for h, e in scores[p].items() if not e["in_progress"]]
        with_par = [e for _, e in done if e["to_par"] is not None]
        totals[p] = {"holes_finished": len(done),
                     "strokes": sum(e["strokes"] for _, e in done),
                     "to_par": sum(e["to_par"] for e in with_par) if with_par else None}

    return {"players": players, "scores": scores, "teams": teams, "totals": totals, "pars": pars}
