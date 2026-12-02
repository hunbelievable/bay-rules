"""Player names for a round, from what the database holds.

Weakest source first, so better ones overwrite: the log's own names (`round_players`), then GSPro's
own shot records (`gspro_shots`, from currentRound.dat) matched to our shots on the same course and
hole by ball speed (GSPro's BallSpeed is our launch_speed); the name matched most often wins.
Anyone still unnamed is "Player N". `round_players` already holds GSPro.db's one stored name for
player 1 where the log gave none (the capture project's mcp/host_names.py).
"""


def file_names(cur, rid):
    """{player: name} from GSPro's own shot records alone."""
    try:
        rows = cur.execute(
            """
            SELECT s.player, g.player_name, COUNT(*) AS n
            FROM shots s
            JOIN rounds r ON r.round_id = s.round_id
            JOIN gspro_shots g
              ON g.hole = s.hole AND ABS(g.ball_speed - s.launch_speed) < 0.01
             AND lower(g.course_key) = lower(r.course)
            WHERE s.round_id = ? AND s.launch_speed IS NOT NULL AND g.player_name IS NOT NULL
            GROUP BY s.player, g.player_name
            ORDER BY n
            """, (rid,)).fetchall()
    except Exception:
        return {}       # gspro_shots does not exist until the projector has run once
    return {r[0]: r[1] for r in rows}


def player_names(cur, rid):
    """{player index: name} for every player of the round."""
    names = {r["player_index"]: r["name"] for r in cur.execute(
        "SELECT player_index, name FROM round_players WHERE round_id = ? ORDER BY player_index", (rid,))}
    names.update(file_names(cur, rid))
    for (p,) in cur.execute("SELECT DISTINCT player FROM shots WHERE round_id = ?", (rid,)).fetchall():
        names.setdefault(p, "Player %d" % (p + 1))
    return names


def index_by_name(cur, rid):
    """{lower-case name: player index}, to find a player from GSPro's own records."""
    return {str(v).lower(): int(k) for k, v in player_names(cur, rid).items() if v}
