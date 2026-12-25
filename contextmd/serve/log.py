"""Read the serving log the Chromeria serving module writes, read-only."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path


_CHUNK_SIZE = 500


def records(db_path: Path, session: str | None = None):
    """One dict per moment, oldest first, with its candidates under ``serves``."""
    if not db_path.exists():
        return
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        query = "SELECT * FROM moments" + (" WHERE session = ?" if session else "") + " ORDER BY id"
        cur = db.execute(query, (session,) if session else ())
        while True:
            batch = cur.fetchmany(_CHUNK_SIZE)
            if not batch:
                break
            ids = [m["id"] for m in batch]
            placeholders = ",".join("?" * len(ids))
            serves_by_moment: dict[int, list[dict]] = {mid: [] for mid in ids}
            for c in db.execute(
                f"SELECT * FROM candidates WHERE moment_id IN ({placeholders}) ORDER BY moment_id, id",
                ids,
            ):
                serve = {k: v for k, v in dict(c).items() if v is not None and k not in ("id", "moment_id")}
                if "extra_json" in serve:
                    serve.update(json.loads(serve.pop("extra_json")))
                serves_by_moment[c["moment_id"]].append(serve)
            for m in batch:
                rec = dict(m)
                rec["owners"] = json.loads(rec.pop("owners_json") or "{}")
                if "cue_json" in rec:  # Cue's service-side timing and window size, from a server with the Cue lane
                    rec["cue"] = json.loads(rec.pop("cue_json") or "null")
                rec["serves"] = serves_by_moment[m["id"]]
                yield rec
    finally:
        db.close()
