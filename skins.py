"""Skins.

Standard skins: the lowest score wins the hole outright, and a tie carries the skin to the next
hole. A hole nobody has finished is skipped (league nights play the back nine, so hole 1 may never
be played); a hole only some players have finished carries, since the outcome is not known yet.
A hole a player is still playing is no result (`in_progress`).

Ported from bay-capture's dashboard/api.py compute_skins; tests/test_parity.py checks
the two agree on every fixture.
"""


def compute_skins(scores, holes, players, unsettled=()):
    """scores: {player: {hole: {"strokes", "in_progress"}}}. `players` are the competitors (players,
    or team ids in a scramble); `unsettled` are holes that may still have players to come.

    Returns (skins_won {player: count}, hole_winner {hole: player or None}, carry), where carry is
    the number of skins still undecided."""
    skins_won = {p: 0 for p in players}
    hole_winner = {}
    carry = 0

    for h in holes:
        hole_scores = {}
        for p in players:
            entry = scores.get(p, {}).get(h)
            if entry and not entry.get("in_progress"):    # strokes so far are no result
                hole_scores[p] = entry["strokes"]

        if not players:
            break
        if not hole_scores:
            continue        # nobody has played it: still to come, or the round never started here

        if h in unsettled or len(hole_scores) < len(players):
            carry += 1      # some finished, others have not (or a data gap): unknown, carry
            hole_winner[h] = None
            continue

        low = min(hole_scores.values())
        winners = [p for p, s in hole_scores.items() if s == low]
        carry += 1
        if len(winners) == 1:
            skins_won[winners[0]] += carry
            hole_winner[h] = winners[0]
            carry = 0
        else:
            hole_winner[h] = None       # a tie: carry forward

    return skins_won, hole_winner, carry
