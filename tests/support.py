"""Shared test setup: fixture databases built by the capture repo's real projector, with a synthetic
course for each fixture's courses (built from the rounds' own tees and pins) stored the way the course
collector stores real files, so the projector replays them with a course version. Also the cuts that
turn a finished fixture into a round still being played.

Needs bay-capture beside this repo (for the projector, its fixtures and the dashboard API);
`available` is False without it.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# GSPRO_CAPTURE_REPO points at another checkout of bay-capture (make_golden.py uses one of an
# older commit, whose dashboard API still computed everything itself).
SIBLING = Path(os.environ["GSPRO_CAPTURE_REPO"]) if os.environ.get("GSPRO_CAPTURE_REPO") else ROOT.parent / "bay-capture"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("GSPRO_CONTEXT_CONFIG", str(Path(__file__).parent / "no_such_override.toml"))

try:
    sys.path[:0] = [str(SIBLING / "tests"), str(SIBLING), str(SIBLING / "dashboard"), str(SIBLING / "mcp")]
    import api  # noqa: E402
    import course_collector  # noqa: E402
    import run_fixtures  # noqa: E402
    available = True
except ImportError:
    api = course_collector = run_fixtures = None
    available = False

FIXTURES = ["back_to_back", "gimmes_mulligans", "real_putts", "reset_round", "scramble", "two_player_nine"]
EARLY = "2000-01-01T00:00:00+00:00"


def connect(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def synthetic_gkd(cur, rid_course):
    """A GKD of the rounds' own geometry: a Blue tee at each hole's tee; aim points on every third hole
    (two on every sixth); a green centre at the pin; four pin days, the first the real pin; and hazards: one
    outline near the green of every second hole (an island green on every fourth), one far from any green."""
    holes = {}
    hazards = []
    for rid, slug in rid_course:
        for r in cur.execute("SELECT * FROM round_holes WHERE round_id=? ORDER BY hole", (rid,)):
            h = holes.setdefault(r["hole"], {"Enabled": True, "HoleNumber": r["hole"], "Par": r["par"] or 4,
                                             "Index": r["hole"], "Tees": [], "Pins": []})
            if r["tee_x"] is not None and not h["Tees"]:
                tee = {"x": r["tee_x"], "y": r["tee_y"], "z": r["tee_z"]}
                h["Tees"].append({"TeeType": "Blue", "Enabled": True, "Distance": 100.0, "Position": tee})
                if r["hole"] % 3 == 0:
                    h["Tees"].append({"TeeType": "AimPoint1", "Enabled": True,
                                      "Position": {"x": tee["x"] + 30, "y": tee["y"], "z": tee["z"] + 60}})
                if r["hole"] % 6 == 0:
                    h["Tees"].append({"TeeType": "AimPoint2", "Enabled": True,
                                      "Position": {"x": tee["x"] + 60, "y": tee["y"], "z": tee["z"] + 90}})
            if r["pin_x"] is not None and not h["Pins"]:
                for i, day in enumerate(("Thursday", "Friday", "Saturday", "Sunday")):
                    h["Pins"].append({"Day": day, "Position": {"x": r["pin_x"] + 7 * i, "y": r["pin_y"],
                                                               "z": r["pin_z"] + 5 * i}})
                h["Tees"].append({"TeeType": "GreenCenterPoint", "Enabled": True,
                                  "Position": {"x": r["pin_x"], "y": r["pin_y"], "z": r["pin_z"]}})
                if r["hole"] % 2 == 0:
                    px, pz = r["pin_x"], r["pin_z"]
                    hazards.append({"islandGreen": r["hole"] % 4 == 0, "coords": [
                        {"x": px - 20, "y": 0, "z": pz - 20}, {"x": px + 20, "y": 0, "z": pz - 20},
                        {"x": px + 20, "y": 0, "z": pz + 20}, {"x": px - 20, "y": 0, "z": pz + 20}]})
                    hazards.append({"coords": [{"x": px + 500, "z": pz + 500}, {"x": px + 520, "z": pz + 520}]})
    return {"gkversion": 4.09, "CourseName": "Synthetic", "CoursePar": 72,
            "Holes": [holes[k] for k in sorted(holes)], "Hazards": hazards}


def build(name, root):
    """The fixture `name` projected into root/name/t.sqlite with its synthetic course in place.
    Returns (db path, {course slug: gkd dict})."""
    d = Path(root) / name
    d.mkdir()
    db = d / "t.sqlite"
    run_fixtures.load(SIBLING / "tests" / "fixtures" / name, db)
    cfg = run_fixtures.write_config(d, db)
    run_fixtures.project(cfg)
    conn = connect(db)
    cur = conn.cursor()
    courses = {}
    for r in cur.execute("SELECT round_id, course FROM rounds").fetchall():
        courses.setdefault(r["course"], []).append((r["round_id"], r["course"]))
    gkds = {slug: synthetic_gkd(cur, rc) for slug, rc in courses.items()}
    logged_pars = cur.execute("SELECT par, handicap_index, round_id, hole FROM round_holes").fetchall()
    logged_pars = [tuple(r) for r in logged_pars]
    conn.executescript(course_collector.SCHEMA)
    for slug, gkd in gkds.items():
        data = json.dumps(gkd).encode()
        conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, sha1, content, created_at) "
                     "VALUES (?,?,?,?,?,?,?)", (slug, slug + ".GKD", len(data), EARLY, "x" + slug,
                                                zlib.compress(data), EARLY))
        # the course's own name, as the .gspcrse.csv carries it: here the slug itself, so a page that shows it
        # shows what the golden files (made with the name patched to the slug) hold
        name = ("CourseName\t%s\n" % slug).encode()
        conn.execute("INSERT INTO raw_course_files (course, name, size, file_mtime, sha1, content, created_at) "
                     "VALUES (?,?,?,?,?,?,?)", (slug, slug + ".gspcrse.csv", len(name), EARLY, "n" + slug,
                                                zlib.compress(name), EARLY))
    conn.commit()
    conn.close()
    env = dict(os.environ, GSPRO_SIM_CONFIG=str(cfg), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, str(SIBLING / "mcp" / "projector.py"), "--replay", "--once"],
                       cwd=str(SIBLING), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, r.stderr[-1500:]
    # The replay gives a round's holes the synthetic course's par. The golden files were made from rounds
    # with only the pars their logs gave, so put those back: the rules are compared on the same data.
    conn = connect(db)
    conn.executemany("UPDATE round_holes SET par = ?, handicap_index = ? WHERE round_id = ? AND hole = ?",
                     logged_pars)
    conn.commit()
    conn.close()
    return db, gkds


_SHARED = {}
_SHARED_ROOT = []


def shared(name):
    """build(name) once per process: the tests that need the same projected fixture share it."""
    if name not in _SHARED:
        if not _SHARED_ROOT:
            _SHARED_ROOT.append(Path(tempfile.mkdtemp()))
        _SHARED[name] = build(name, _SHARED_ROOT[0])
    return _SHARED[name]


def shared_root():
    shared(FIXTURES[0])
    return _SHARED_ROOT[0]


def load_mcp_server():
    """bay-capture's mcp/server.py, imported with a stand-in for the MCP package (not needed to
    call its tools as plain functions). Returns the module; point `module.DB_PATH` at a database to use it."""
    import importlib.util
    import types

    class MCPServer:
        def __init__(self, name):
            self.name = name

        def tool(self, *a, **k):
            return lambda f: f

    fake = {n: types.ModuleType(n) for n in ("mcp", "mcp.server", "mcp.server.mcpserver")}
    fake["mcp"].__path__ = fake["mcp.server"].__path__ = []
    fake["mcp.server.mcpserver"].MCPServer = MCPServer
    saved = {n: sys.modules.get(n) for n in fake}
    sys.modules.update(fake)
    try:
        spec = importlib.util.spec_from_file_location("gspro_mcp_server", SIBLING / "mcp" / "server.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for n, old in saved.items():
            if old is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = old
    return module


def cut_points(cur, rid, n=4):
    """Evenly spaced shot ids of a round: the states at which to freeze it as 'still being played'."""
    ids = [r[0] for r in cur.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id", (rid,))]
    if len(ids) < 8:
        return ids[len(ids) // 2:len(ids) // 2 + 1]
    return [ids[max(1, (len(ids) * (i + 1)) // (n + 1) - 1)] for i in range(n)]


def cut(db, dest_dir, rid, shot_id):
    """A copy of the database with round `rid` reopened just after shot `shot_id`: later shots gone, and
    the later holes' events and putts with them. Returns the copy's path."""
    dest = Path(tempfile.mkdtemp(dir=dest_dir)) / "t.sqlite"
    shutil.copy(db, dest)
    c = sqlite3.connect(dest)
    hole = c.execute("SELECT hole FROM shots WHERE id=?", (shot_id,)).fetchone()[0]
    c.execute("DELETE FROM shots WHERE round_id=? AND id>?", (rid, shot_id))
    for t in ("hole_events", "hole_putts"):
        c.execute("DELETE FROM %s WHERE round_id=? AND hole>?" % t, (rid, hole))
        # a player with no shot left has no putts or hole events either: it cannot happen in play
        c.execute("DELETE FROM %s WHERE round_id=? AND player NOT IN (SELECT player FROM shots WHERE round_id=?)" % t,
                  (rid, rid))
    c.execute("UPDATE rounds SET ended_at=NULL WHERE round_id=?", (rid,))
    c.commit()
    c.close()
    return dest
