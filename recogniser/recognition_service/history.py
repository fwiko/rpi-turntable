import os
import sqlite3
import threading
import time
from typing import List, Optional

from .models.track import Track

SCHEMA = """
CREATE TABLE IF NOT EXISTS plays (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    artist       TEXT NOT NULL,
    title        TEXT NOT NULL,
    album        TEXT,
    duration     REAL,
    cover_url    TEXT,
    shazam_url   TEXT,
    started_at   REAL NOT NULL,
    ended_at     REAL,
    scrobbled    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS plays_started_at ON plays (started_at);
"""


class History:
    """Small SQLite-backed play log. Thread-safe; calls are quick enough to run
    inline on the event loop for a single-user Pi."""

    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(SCHEMA)
            # Close out any play left open by a crash/restart.
            self._db.execute(
                "UPDATE plays SET ended_at = started_at WHERE ended_at IS NULL"
            )

    def close(self):
        with self._lock:
            self._db.close()

    def start_play(self, track: Track, started_at: float) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO plays (artist, title, album, duration, cover_url,"
                " shazam_url, started_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    track.artist,
                    track.title,
                    track.album,
                    track.duration_seconds,
                    track.cover_url,
                    track.shazam_url,
                    started_at,
                ),
            )
            return cur.lastrowid

    def end_play(self, play_id: int, ended_at: Optional[float] = None):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE plays SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                (ended_at or time.time(), play_id),
            )

    def mark_scrobbled(self, play_id: int):
        with self._lock, self._db:
            self._db.execute("UPDATE plays SET scrobbled = 1 WHERE id = ?", (play_id,))

    def recent(self, limit: int = 50) -> List[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM plays ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self, now: Optional[float] = None) -> dict:
        now = now or time.time()
        day_ago = now - 86_400
        week_ago = now - 7 * 86_400

        with self._lock:
            q = self._db.execute
            plays_24h = q(
                "SELECT COUNT(*) FROM plays WHERE started_at >= ?", (day_ago,)
            ).fetchone()[0]
            scrobbles_24h = q(
                "SELECT COUNT(*) FROM plays WHERE started_at >= ? AND scrobbled = 1",
                (day_ago,),
            ).fetchone()[0]
            listening_24h = q(
                "SELECT COALESCE(SUM(COALESCE(ended_at, ?) - started_at), 0)"
                " FROM plays WHERE started_at >= ?",
                (now, day_ago),
            ).fetchone()[0]
            artists_7d = q(
                "SELECT COUNT(DISTINCT lower(artist)) FROM plays WHERE started_at >= ?",
                (week_ago,),
            ).fetchone()[0]
            total = q("SELECT COUNT(*) FROM plays").fetchone()[0]
            top_artists = [
                {"artist": r[0], "plays": r[1]}
                for r in q(
                    "SELECT artist, COUNT(*) AS n FROM plays WHERE started_at >= ?"
                    " GROUP BY lower(artist) ORDER BY n DESC, artist LIMIT 8",
                    (week_ago,),
                ).fetchall()
            ]
            hour_rows = q(
                "SELECT CAST((started_at - ?) / 3600 AS INTEGER) AS h, COUNT(*)"
                " FROM plays WHERE started_at >= ? GROUP BY h",
                (day_ago, day_ago),
            ).fetchall()

        # 24 hourly buckets, oldest first; bucket i covers [day_ago + i h, +1h)
        per_hour = [0] * 24
        for h, n in hour_rows:
            if 0 <= h < 24:
                per_hour[h] = n

        return {
            "plays_24h": plays_24h,
            "scrobbles_24h": scrobbles_24h,
            "listening_seconds_24h": round(listening_24h),
            "artists_7d": artists_7d,
            "total_plays": total,
            "top_artists_7d": top_artists,
            "plays_per_hour": {"start": day_ago, "counts": per_hour},
        }
