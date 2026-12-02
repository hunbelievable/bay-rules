"""Freeze the MCP server's scorecard and match-state answers as a golden file.

    python tests/make_mcp_golden.py            # writes tests/golden/mcp.json

Same states as make_golden.py (every fixture as it ended, and at points part-way through). Generated from
mcp/server.py when it still scored for itself (before it read bay-rules's tables), so the golden is
what its get_round_summary and get_match_state used to answer. Needs a capture repo whose server.py still
does that; the old code is not in this repository.
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import make_golden  # noqa: E402
import support  # noqa: E402

GOLDEN = HERE / "golden" / "mcp.json"


def answers(server, db, round_ids):
    server.DB_PATH = Path(db)
    return {str(rid): {"summary": json.loads(json.dumps(server.get_round_summary(rid), default=str)),
                       "match": json.loads(json.dumps(server.get_match_state(rid), default=str))}
            for rid in round_ids}


def generate():
    server = support.load_mcp_server()
    root = Path(tempfile.mkdtemp())
    golden = {}
    try:
        for name, label, db, gkds, rid in make_golden.iter_states(root):
            conn = support.connect(db)
            ids = [rid] if rid is not None else [r["round_id"] for r in conn.execute("SELECT round_id FROM rounds")]
            conn.close()
            golden.setdefault(name, {})[label] = answers(server, db, ids)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return golden


if __name__ == "__main__":
    if not support.available:
        sys.exit("bay-capture is not beside this repo")
    data = generate()
    GOLDEN.parent.mkdir(exist_ok=True)
    GOLDEN.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    print("wrote %s: %d states, %d KB" % (GOLDEN, sum(len(s) for s in data.values()), GOLDEN.stat().st_size // 1024))
