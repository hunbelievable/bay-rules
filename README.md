# bay-rules

The golf rules, applied once. Reads the projected rounds and shots that
[bay-capture](../bay-capture) builds from GSPro's logs, and writes what a
golfer actually reads (scores, to-par, totals) into `context_*` tables of the same database.
[bay-api](../bay-api) serves those tables; dashboards and automation read them instead of
repeating the rules.

```
raw capture -> projection -> context (this repo) -> API -> views and automation
```

**Status: all of the scoring logic.** Scorecard, skins (including scramble team skins), GIR, FIR, closest
to pin, putts, longest drive, sand saves, proximity, pace of play, and whose turn it is ("who plays
next, from how far"). Each piece was checked against the code it replaces, on that repo's fixtures.
The dashboard API and the MCP server in bay-capture read these tables and no longer compute any of it.

**The live turn** (player, hole, stroke) and penalties waiting on relief come from GSPro's own event stream, the
Streamer API of GSPro 4.2.2 and later, while it can be relied on (`feed.py` says when). With an older GSPro, or when
the stream drops or falls behind, the turn is worked out from the log. Scores and history always come from the log.

**Setting up:** with an AI agent, following [SETUP.md](../bay-capture/SETUP.md) in bay-capture.

## Run it

```
python context_service.py            # keeps the tables current
python context_service.py --once     # catch up and exit
python context_service.py --rebuild  # recompute everything (after changing a rule)
```

It writes only `context_*` tables and never touches what the projector wrote. One of them, `context_events`,
is an append-only log of what happened (round started and ended, shots, holes finished, the turn changing,
GSPro's dialogs): it is kept across rebuilds, so a listener's place in it stays valid. A round is recomputed
when the projected data it reads changes, and dropped when it is gone, so a projector `--replay`
needs no cleanup here. Round ids are the UUIDs from bay-capture's `mcp/identity.py`, so
start the projector once with it first.

Standard library only, Python 3.11+. Tests build databases from the capture repo's fixtures with
its real projector (that repo must sit beside this one): `python -m unittest discover -s tests -t .`

Licence: AGPL-3.0-or-later (code), CC BY-SA 4.0 (docs).
