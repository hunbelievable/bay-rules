"""Player names for a round, from what the database holds.

Weakest source first, so better ones overwrite: the log's own names (`round_players`), then GSPro's
own shot records (`gspro_shots`, from currentRound.dat) matched to our shots on the same course and
hole by ball speed (GSPro's BallSpeed is our launch_speed); the name matched most often wins.
Anyone still unnamed is "Player N". `round_players` already holds GSPro.db's one stored name for
player 1 where the log gave none (the capture project's mcp/host_names.py).

Only records up to `records_end` answer for a round.
"""
from datetime import datetime, timedelta

# GSPro's record of a shot arrives within seconds of it. This long after a round's last shot, one may still be its own.
GRACE = timedelta(minutes=10)
OPEN = "9999"       # later than any capture time


def records_end(cur, rid):
    """Up to when GSPro's shot records can belong to this round: until the next round starts, or GRACE after
    its own last shot if that is later (a round is sometimes played on after another has started). No limit
    while there is no later round. Without a limit every old round on a course read each new shot there, and
    was recomputed for it, ahead of the round being played."""
    row = cur.execute(
        "SELECT (SELECT MIN(n.started_at) FROM rounds n WHERE n.started_at > r.started_at), "
        "(SELECT MAX(created_at) FROM shots WHERE round_id = r.round_id) FROM rounds r WHERE r.round_id = ?",
        (rid,)).fetchone()
    if not row or not row[0]:
        return OPEN
    following, last = row[0], row[1]
    return max(following, (datetime.fromisoformat(last) + GRACE).isoformat()) if last else following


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
             AND lower(g.course_key) = lower(r.course) AND g.captured_at < ?
            WHERE s.round_id = ? AND s.launch_speed IS NOT NULL AND g.player_name IS NOT NULL
            GROUP BY s.player, g.player_name
            ORDER BY n
            """, (records_end(cur, rid), rid)).fetchall()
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
