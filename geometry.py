"""A round's course geometry, from the course_* tables of the version it was played on.

bay-capture stores the course files as they were when the round started and projects
them (course_versions, course_tees, course_pins), so this never reads the disk and never sees a
later course update. None when no version of the course was captured.
"""


def load(cur, rid):
    """{"tees": {hole: {tee_type: {x,y,z}}}, "tee_list": [(tee_type, {x,y,z})] in course order,
    "pins": {hole: [{day,x,y,z}]}}, or None."""
    try:
        row = cur.execute("SELECT course_version FROM rounds WHERE round_id = ?", (rid,)).fetchone()
        if not row or not row[0]:
            return None
        version = row[0]
        if not cur.execute("SELECT 1 FROM course_versions WHERE course_version = ? AND status = 'ok'",
                           (version,)).fetchone():
            return None
        tees, tee_list, pins = {}, [], {}
        for hole, tee_type, kind, x, y, z in cur.execute(
                "SELECT hole, tee_type, kind, x, y, z FROM course_tees WHERE course_version = ? ORDER BY rowid",
                (version,)):
            pos = {"x": x, "y": y, "z": z}
            tees.setdefault(hole, {})[tee_type] = pos
            if kind == "tee":
                tee_list.append((tee_type, pos))
        for hole, day, x, y, z in cur.execute(
                "SELECT hole, day, x, y, z FROM course_pins WHERE course_version = ? ORDER BY rowid", (version,)):
            pins.setdefault(hole, []).append({"day": day, "x": x, "y": y, "z": z})
        return {"tees": tees, "tee_list": tee_list, "pins": pins}
    except Exception:
        return None     # an older database without the course tables
