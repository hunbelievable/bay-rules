"""Which holes a player has finished, read from the projected tables.

A hole is a result only once the player has finished it. Until then its strokes are the count
so far: a first shot on a par 4 is not an eagle, and it must not win a skin.

Ported from bay-capture's scoring.py (the original stays there until its dashboard
API uses this repo); tests/test_parity.py checks the two agree on every fixture.
"""


def player_finished(cur, rid, q, hole, sid):
    """Has player q finished `hole` as of shot sid? Finished = an auto-putt or gimme
    (hole_putts), a holed shot, or a hole_events row of q's own (a concede, a holed
    putt, or the hole's AllPlayersHoledOut logged on q's turn: everyone is done by
    then). hole_putts and hole_events carry no shot id, so it also needs no later
    shot by q on the hole (the auto-putt or gimme lands in the block of the player's
    last shot). Individual play only: see team_finished for a scramble."""
    if cur.execute("SELECT 1 FROM shots WHERE round_id = ? AND player = ? AND hole = ? AND id > ?",
                   (rid, q, hole, sid)).fetchone():
        return False
    return bool(
        cur.execute("SELECT 1 FROM hole_putts WHERE round_id = ? AND player = ? AND hole = ?",
                    (rid, q, hole)).fetchone()
        or cur.execute("SELECT 1 FROM shots WHERE round_id = ? AND player = ? AND hole = ? "
                       "AND holed = 1 AND id <= ?", (rid, q, hole, sid)).fetchone()
        or cur.execute("SELECT 1 FROM hole_events WHERE round_id = ? AND player = ? AND hole = ?",
                       (rid, q, hole)).fetchone()
    )


def team_finished(cur, rid, members, hole):
    """Has a scramble team finished `hole`? Yes once a member holed out or has a
    hole_events row there, or GSPro logged AllPlayersHoledOut for the hole: a
    non-conceded hole_events row whose player did not hole out (the holed-shot path
    writes one for the holer alone; AllPlayersHoledOut writes one for whoever was
    active, and means every team is done). Not hole_putts: GSPro auto-putts every
    member's ball before it picks the team's, so one is written while the team is
    still choosing."""
    marks = ",".join("?" * len(members))
    return bool(
        cur.execute("SELECT 1 FROM shots WHERE round_id = ? AND hole = ? AND holed = 1 "
                    "AND player IN (%s)" % marks, (rid, hole, *members)).fetchone()
        or cur.execute(
            "SELECT 1 FROM hole_events he WHERE he.round_id = ? AND he.hole = ? "
            "AND (he.player IN (%s) OR (he.conceded = 0 AND NOT EXISTS ("
            "  SELECT 1 FROM shots s WHERE s.round_id = he.round_id AND s.hole = he.hole "
            "  AND s.player = he.player AND s.holed = 1)))" % marks,
            (rid, hole, *members)).fetchone()
    )


def unfinished_holes(cur, rid):
    """{(player, hole)}: holes a player has started and not finished. Only a player's
    latest hole can be unfinished: a shot on another hole after it means they moved
    on. Otherwise player_finished decides, or in a scramble team_finished, the team
    being the unit (its latest hole is that of its members' latest shot).

    Holes of an ended round stay unfinished if nothing says they were finished (a round
    ended mid-hole). Remote players of an online round have no finish signal in the log,
    so their latest hole reads unfinished until they hit on the next one."""
    teams = {}
    for player, team in cur.execute(
            "SELECT player, team FROM round_teams WHERE round_id = ?", (rid,)).fetchall():
        if team is not None:
            teams.setdefault(team, []).append(player)
    in_team = {p for members in teams.values() for p in members}
    # SQLite takes the bare columns from the MAX(id) row
    latest = {player: (hole, sid) for player, hole, sid in cur.execute(
        "SELECT player, hole, MAX(id) FROM shots WHERE round_id = ? GROUP BY player",
        (rid,)).fetchall()}

    out = {(p, h) for p, (h, sid) in latest.items()
           if p not in in_team and not player_finished(cur, rid, p, h, sid)}
    for members in teams.values():
        played = [latest[p] for p in members if p in latest]
        if not played:
            continue
        hole = max(played, key=lambda hs: hs[1])[0]
        if not team_finished(cur, rid, members, hole):
            out |= {(p, hole) for p in members if cur.execute(
                "SELECT 1 FROM shots WHERE round_id = ? AND player = ? AND hole = ?",
                (rid, p, hole)).fetchone()}
    return out
