"""Handicap strokes ("pops") and net scores of a round, from the projected tables.

Pure reading, like scorecard.py: takes a sqlite3 cursor (row_factory sqlite3.Row) and a round id,
returns plain data. Nothing here writes, parses a log line, or knows about HTTP.

Two sources, and the order they win in:

* GSPro's own `HCP: N stroke(s) adjusted` line (`hole_pops`), written as a player holes out when the
  round counts handicaps. It is GSPro's answer for that hole, so it wins where it exists. It arrives
  only after the hole, so it can never be what a scorecard shows ahead of play.
* The saved profile's handicap (`gspro_profiles`, from Settings.vgs) against the hole's stroke index.
  It is known before the round, so pops can be shown on every hole ahead of play, as GSPro's own
  scorecard does (x, xx). Matched to the round's players by name, from the latest Settings.vgs
  snapshot at or before the round started: the file is rewritten at round setup.

The rule, confirmed against GSPro on Briggs Ranch over holes 1-5 (handicaps 0, 3, 8, 25 as stored
-3, -8, -25): a golfer receiving H strokes gets one on each hole whose stroke index is H or lower,
and a second on those at H - 18 or lower. GSPro stores and prints the profile number with the sign
turned: receiving 8 strokes is `hcp` -8. NOT yet confirmed against GSPro:
  * a plus handicap (`hcp` > 0): taken as strokes given back, on the easiest holes (highest indexes),
  * a course whose indexes stop below 18 (taken as that many holes).
Whether GSPro counts handicaps in a round (the setup toggle) is in neither the log nor a plain file:
the first `HCP:` line of the round is the only sign (`gspro_counts`).

Scramble has no individual handicap result: nothing is returned for players.
"""


def _has_table(cur, name):
    return cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def strokes_on_hole(hcp, index, holes=18):
    """Strokes a player takes on a hole, from GSPro's `hcp` number (negative: strokes received) and the
    hole's stroke index (1 = hardest). Negative for a plus handicap on an easy hole. None without both."""
    if hcp is None or index is None:
        return None
    receives = -hcp
    if receives >= 0:
        return receives // holes + (1 if index <= receives % holes else 0)
    owed = -receives
    return -(owed // holes + (1 if index > holes - owed % holes else 0))


def _indexes(cur, rid):
    """Stroke index by hole: the round's own holes, else the course version it was played on."""
    idx = {r["hole"]: r["handicap_index"] for r in cur.execute(
        "SELECT hole, handicap_index FROM round_holes WHERE round_id = ? AND handicap_index IS NOT NULL", (rid,))}
    if idx or not _has_table(cur, "course_holes"):
        return idx
    return {r["hole"]: r["handicap_index"] for r in cur.execute(
        "SELECT h.hole, h.handicap_index FROM course_holes h JOIN rounds r ON r.course_version = h.course_version "
        "WHERE r.round_id = ? AND h.handicap_index IS NOT NULL", (rid,))}


def _profiles(cur, rid):
    """{name: hcp} from the Settings.vgs snapshot in effect when the round started (the earliest one we
    hold when none is that old). Names compare ignoring case; the first profile of a name wins."""
    if not _has_table(cur, "gspro_profiles"):
        return {}
    started = cur.execute("SELECT started_at FROM rounds WHERE round_id = ?", (rid,)).fetchone()
    started = started[0] if started else None
    snap = None
    if started:
        snap = cur.execute(
            "SELECT file_id FROM gspro_profiles WHERE COALESCE(file_mtime, captured_at) <= ? "
            "GROUP BY file_id ORDER BY COALESCE(file_mtime, captured_at) DESC, file_id DESC LIMIT 1",
            (started,)).fetchone()
    if snap is None:
        snap = cur.execute("SELECT MIN(file_id) FROM gspro_profiles").fetchone()
    if snap is None or snap[0] is None:
        return {}
    out = {}
    for r in cur.execute("SELECT name, hcp FROM gspro_profiles WHERE file_id = ? ORDER BY rowid", (snap[0],)):
        out.setdefault(r["name"].casefold(), r["hcp"])
    return out


def compute(cur, rid, card):
    """Pops and net scores for every player of a round. `card` is scorecard.compute's result.

    {"gspro_counts": GSPro has logged handicap strokes in this round,
     "players": {player: {"hcp": GSPro's number or None, "source": "profile" | "gspro_log" | None,
                          "holes": {hole: {"pops", "gspro_pops", "source": "gspro" | "computed" | None,
                                           "net"}},
                          "net_strokes", "net_to_par", "net_holes"}}}
    net is the hole's strokes less its pops, only for a finished hole; the totals cover finished holes with
    a known pop count (net_to_par also needs the hole's par), and net_holes says how many that is: a total
    over fewer holes than the player has finished is partial (a hole whose stroke index is not known).
    A plus handicap gives pops below zero."""
    observed = {}
    if _has_table(cur, "hole_pops"):
        for r in cur.execute("SELECT hole, player, pops FROM hole_pops WHERE round_id = ? ORDER BY id", (rid,)):
            observed[(r["player"], r["hole"])] = r["pops"]
    counts = bool(observed)
    if card["teams"]:
        return {"gspro_counts": counts, "players": {}}

    index = _indexes(cur, rid)
    n_holes = max(index.values()) if index else 18
    played = {h for (_, h) in observed} | {h for per in card["scores"].values() for h in per}
    holes = sorted(set(index) | set(card["pars"]) | played)       # a played hole is listed even without a course
    names = {r["player_index"]: r["name"] for r in cur.execute(
        "SELECT player_index, name FROM round_players WHERE round_id = ?", (rid,))}
    profiles = _profiles(cur, rid)

    players = {}
    for p in card["players"]:
        name = names.get(p)
        hcp = profiles.get(name.casefold()) if name else None
        seen = {h: v for (q, h), v in observed.items() if q == p}
        if hcp is None and not seen:
            players[p] = {"hcp": None, "source": None, "holes": {}, "net_strokes": None, "net_to_par": None,
                          "net_holes": 0}
            continue
        entry_holes, net_total, net_par, have_par = {}, 0, 0, False
        for h in holes:
            computed = strokes_on_hole(hcp, index.get(h), n_holes)
            gs = seen.get(h)
            pops = gs if gs is not None else computed
            e = card["scores"].get(p, {}).get(h)
            net = e["strokes"] - pops if e and not e["in_progress"] and pops is not None else None
            entry_holes[h] = {"pops": pops, "gspro_pops": gs,
                              "source": "gspro" if gs is not None else ("computed" if computed is not None else None),
                              "net": net}
            if net is not None:
                net_total += net
                par = card["pars"].get(h)
                if par is not None:
                    net_par += net - par
                    have_par = True
        counted = [v["net"] for v in entry_holes.values() if v["net"] is not None]
        players[p] = {"hcp": hcp, "source": "profile" if hcp is not None else "gspro_log", "holes": entry_holes,
                      "net_strokes": net_total if counted else None,
                      "net_to_par": net_par if have_par else None, "net_holes": len(counted)}
    return {"gspro_counts": counts, "players": players}
