"""bay-rules: keep the derived tables (scorecards, totals) current.

    python context_service.py              # run: the rounds in play every half second, older ones a few at a time
    python context_service.py --once       # catch up and exit
    python context_service.py --rebuild    # recompute every round now, then exit

Writes only the context_* tables of bay-capture's database. Safe to restart or
run twice: a round is recomputed from the projected tables, so the result never depends on
what ran before. Start it after the projector has run once with mcp/identity.py (it needs the
round UUIDs).
"""
import sqlite3
import sys
import time

import context_config as cfg
import derive


def connect(path):
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def main(argv):
    once, rebuild = "--once" in argv, "--rebuild" in argv
    db = cfg.path("paths.db")
    conn = connect(db)
    print("[context] database %s" % db)
    position, caught_up = 0, False
    while True:
        try:
            only = None             # the first pass looks at every round, oldest first, to catch up
            if caught_up:
                only, position = derive.due(conn.cursor(), position, cfg.get("service.sweep_rounds"))
            done, gone = derive.refresh(conn, force=rebuild, only=only)
        except sqlite3.OperationalError as e:      # locked while the projector catches up
            print("[context] %s -- trying again" % e)
            conn.rollback()
            done = gone = 0
        else:
            caught_up = True
            if done or gone:
                print("[context] recomputed %d round(s), dropped %d" % (done, gone))
        if once or rebuild:
            return
        time.sleep(cfg.get("service.poll_seconds"))


if __name__ == "__main__":
    main(sys.argv[1:])
