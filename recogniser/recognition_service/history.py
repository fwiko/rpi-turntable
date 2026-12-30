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

-- Local FFT data is kept even after audio clips are rotated out.
CREATE TABLE IF NOT EXISTS fingerprints (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at  REAL NOT NULL,
    duration     REAL NOT NULL,
    sample_rate  INTEGER NOT NULL,
    frames       INTEGER NOT NULL,
    band_count   INTEGER NOT NULL,
    band_data    BLOB NOT NULL,
    hash_data    BLOB,
    hash_count   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS fingerprints_captured_at ON fingerprints (captured_at);

CREATE TABLE IF NOT EXISTS track_references (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    track_key   TEXT NOT NULL UNIQUE,
    artist      TEXT NOT NULL,
    title       TEXT NOT NULL,
    album       TEXT,
    duration    REAL,
    cover_url   TEXT,
    shazam_url  TEXT,
    source      TEXT NOT NULL DEFAULT 'auto',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS reference_fingerprints (
    reference_id   INTEGER NOT NULL REFERENCES track_references (id) ON DELETE CASCADE,
    fingerprint_id INTEGER NOT NULL REFERENCES fingerprints (id) ON DELETE CASCADE,
    added_at       REAL NOT NULL,
    PRIMARY KEY (reference_id, fingerprint_id)
);

CREATE TABLE IF NOT EXISTS reviews (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at         REAL NOT NULL,
    started_at         REAL NOT NULL,
    ended_at           REAL,
    reason             TEXT NOT NULL,
    shazam_artist      TEXT,
    shazam_title       TEXT,
    shazam_album       TEXT,
    shazam_duration    REAL,
    shazam_cover_url   TEXT,
    shazam_url         TEXT,
    clip_file          TEXT,
    status             TEXT NOT NULL DEFAULT 'pending',
    resolved_at        REAL,
    resolved_artist    TEXT,
    resolved_title     TEXT,
    resolved_album     TEXT,
    resolved_duration  REAL,
    resolved_cover_url TEXT,
    resolved_shazam_url TEXT,
    play_id            INTEGER,
    note               TEXT
);
CREATE INDEX IF NOT EXISTS reviews_status ON reviews (status, created_at DESC);

CREATE TABLE IF NOT EXISTS review_fingerprints (
    review_id      INTEGER NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    fingerprint_id INTEGER NOT NULL REFERENCES fingerprints (id) ON DELETE CASCADE,
    PRIMARY KEY (review_id, fingerprint_id)
);
"""

# Zero-length rows were produced when an older version closed an in-progress
# play during shutdown. They are bookkeeping artefacts, not listening history.
VALID_PLAY = "NOT (ended_at IS NOT NULL AND ended_at <= started_at)"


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
            # Keep at most the newest unfinished row available for resumption.
            # Anything else must be a stale duplicate and is closed harmlessly.
            open_rows = self._db.execute(
                "SELECT id FROM plays WHERE ended_at IS NULL ORDER BY started_at DESC"
            ).fetchall()
            for row in open_rows[1:]:
                self._db.execute(
                    "UPDATE plays SET ended_at = started_at WHERE id = ?", (row["id"],)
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

    def resume_open_play(self, max_age_seconds: float, now: Optional[float] = None) -> Optional[dict]:
        """Return the newest unfinished play if it is recent enough to resume.

        A play still open in SQLite means the previous recogniser stopped
        without closing it (a container recreate or unclean shutdown). If the
        record kept playing through a short restart, continuing that row avoids
        duplicating the track and preserves its original scrobble timing.
        Older open rows are closed at their start time and hidden from history.
        """
        now = now or time.time()
        with self._lock, self._db:
            rows = self._db.execute(
                "SELECT * FROM plays WHERE ended_at IS NULL ORDER BY started_at DESC"
            ).fetchall()
            for extra in rows[1:]:
                self._db.execute(
                    "UPDATE plays SET ended_at = started_at WHERE id = ?", (extra["id"],)
                )
            if not rows:
                return None
            row = rows[0]
            age = now - row["started_at"]
            if age < 0 or age > max_age_seconds:
                self._db.execute(
                    "UPDATE plays SET ended_at = started_at WHERE id = ?", (row["id"],)
                )
                return None
            return dict(row)

    # ---- local FFT index, references and review queue ---------------------

    @staticmethod
    def track_key(artist: str, title: str) -> str:
        return f"{artist.strip().casefold()}\x1f{title.strip().casefold()}"

    def add_fingerprint(
        self,
        *,
        captured_at: float,
        duration: float,
        sample_rate: int,
        frames: int,
        band_count: int,
        band_data: bytes,
        hash_data: Optional[bytes] = None,
        hash_count: int = 0,
    ) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO fingerprints (captured_at, duration, sample_rate,"
                " frames, band_count, band_data, hash_data, hash_count)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    captured_at,
                    duration,
                    sample_rate,
                    frames,
                    band_count,
                    band_data,
                    hash_data,
                    hash_count,
                ),
            )
            return cur.lastrowid

    def set_fingerprint_hashes(
        self, fingerprint_id: int, hash_data: bytes, hash_count: int
    ):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE fingerprints SET hash_data = ?, hash_count = ? WHERE id = ?",
                (hash_data, hash_count, fingerprint_id),
            )

    def get_fingerprint(self, fingerprint_id: int) -> Optional[dict]:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM fingerprints WHERE id = ?", (fingerprint_id,)
            ).fetchone()
        return dict(row) if row else None

    def fingerprint_count(self) -> int:
        with self._lock:
            return int(
                self._db.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0]
            )

    def upsert_reference(
        self, track: Track, source: str = "auto", now: Optional[float] = None
    ) -> int:
        now = now or time.time()
        key = self.track_key(track.artist, track.title)
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT * FROM track_references WHERE track_key = ?", (key,)
            ).fetchone()
            if row:
                # A manual confirmation must not be downgraded by auto samples.
                final_source = (
                    "manual"
                    if source == "manual" or row["source"] == "manual"
                    else source
                )
                self._db.execute(
                    "UPDATE track_references SET artist = ?, title = ?,"
                    " album = COALESCE(?, album),"
                    " duration = COALESCE(?, duration),"
                    " cover_url = COALESCE(?, cover_url),"
                    " shazam_url = COALESCE(?, shazam_url),"
                    " source = ?, updated_at = ? WHERE id = ?",
                    (
                        track.artist,
                        track.title,
                        track.album,
                        track.duration_seconds,
                        track.cover_url,
                        track.shazam_url,
                        final_source,
                        now,
                        row["id"],
                    ),
                )
                return row["id"]
            cur = self._db.execute(
                "INSERT INTO track_references (track_key, artist, title, album,"
                " duration, cover_url, shazam_url, source, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key,
                    track.artist,
                    track.title,
                    track.album,
                    track.duration_seconds,
                    track.cover_url,
                    track.shazam_url,
                    source,
                    now,
                    now,
                ),
            )
            return cur.lastrowid

    def add_reference_fingerprint(
        self, reference_id: int, fingerprint_id: int, now: Optional[float] = None
    ):
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO reference_fingerprints"
                " (reference_id, fingerprint_id, added_at) VALUES (?, ?, ?)",
                (reference_id, fingerprint_id, now or time.time()),
            )

    def reference_samples(self, max_per_reference: int = 48) -> List[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT r.id AS reference_id, r.artist, r.title, r.album,"
                " r.duration, r.cover_url, r.shazam_url, r.source,"
                " rf.fingerprint_id, rf.added_at, f.hash_data, f.hash_count"
                " FROM reference_fingerprints rf"
                " JOIN track_references r ON r.id = rf.reference_id"
                " JOIN fingerprints f ON f.id = rf.fingerprint_id"
                " WHERE f.hash_data IS NOT NULL"
                " ORDER BY rf.added_at DESC, rf.fingerprint_id DESC"
            ).fetchall()
        counts = {}
        samples = []
        for row in rows:
            ref_id = row["reference_id"]
            if counts.get(ref_id, 0) >= max_per_reference:
                continue
            counts[ref_id] = counts.get(ref_id, 0) + 1
            samples.append(dict(row))
        return samples

    def create_review(
        self,
        reason: str,
        started_at: float,
        ended_at: Optional[float] = None,
        shazam_track: Optional[Track] = None,
        play_id: Optional[int] = None,
        note: Optional[str] = None,
    ) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO reviews (created_at, started_at, ended_at, reason,"
                " shazam_artist, shazam_title, shazam_album, shazam_duration,"
                " shazam_cover_url, shazam_url, play_id, note)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    started_at,
                    ended_at,
                    reason,
                    getattr(shazam_track, "artist", None),
                    getattr(shazam_track, "title", None),
                    getattr(shazam_track, "album", None),
                    getattr(shazam_track, "duration_seconds", None),
                    getattr(shazam_track, "cover_url", None),
                    getattr(shazam_track, "shazam_url", None),
                    play_id,
                    note,
                ),
            )
            return cur.lastrowid

    def link_review_fingerprint(self, review_id: int, fingerprint_id: int):
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO review_fingerprints"
                " (review_id, fingerprint_id) VALUES (?, ?)",
                (review_id, fingerprint_id),
            )

    def review_fingerprints(self, review_id: int) -> List[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT f.* FROM review_fingerprints rf"
                " JOIN fingerprints f ON f.id = rf.fingerprint_id"
                " WHERE rf.review_id = ? ORDER BY f.id",
                (review_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_review_clip(self, review_id: int, filename: Optional[str]):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE reviews SET clip_file = ? WHERE id = ?",
                (filename, review_id),
            )

    def clear_review_clip_by_file(self, filename: str):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE reviews SET clip_file = NULL WHERE clip_file = ?",
                (filename,),
            )

    def close_review(self, review_id: int, ended_at: Optional[float] = None):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE reviews SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                (ended_at or time.time(), review_id),
            )

    def resolve_review(
        self,
        review_id: int,
        status: str,
        track: Optional[Track] = None,
        play_id: Optional[int] = None,
        now: Optional[float] = None,
        note: Optional[str] = None,
    ):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE reviews SET status = ?, resolved_at = ?,"
                " resolved_artist = ?, resolved_title = ?, resolved_album = ?,"
                " resolved_duration = ?, resolved_cover_url = ?,"
                " resolved_shazam_url = ?,"
                " play_id = COALESCE(?, play_id),"
                " note = COALESCE(?, note) WHERE id = ?",
                (
                    status,
                    now or time.time(),
                    getattr(track, "artist", None),
                    getattr(track, "title", None),
                    getattr(track, "album", None),
                    getattr(track, "duration_seconds", None),
                    getattr(track, "cover_url", None),
                    getattr(track, "shazam_url", None),
                    play_id,
                    note,
                    review_id,
                ),
            )

    _REVIEW_SELECT = (
        "SELECT r.*, (SELECT COUNT(*) FROM review_fingerprints rf"
        " WHERE rf.review_id = r.id) AS fingerprint_count FROM reviews r"
    )

    def get_review(self, review_id: int) -> Optional[dict]:
        with self._lock:
            row = self._db.execute(
                self._REVIEW_SELECT + " WHERE r.id = ?", (review_id,)
            ).fetchone()
        return dict(row) if row else None

    def reviews(self, status: str = "pending", limit: int = 50) -> List[dict]:
        if status == "pending":
            where, order = " WHERE r.status = 'pending'", "r.created_at DESC"
        elif status == "resolved":
            where, order = " WHERE r.status != 'pending'", "r.resolved_at DESC, r.created_at DESC"
        else:
            where, order = "", "r.created_at DESC"
        with self._lock:
            rows = self._db.execute(
                self._REVIEW_SELECT + where + " ORDER BY " + order + " LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_review_count(self) -> int:
        with self._lock:
            return int(
                self._db.execute(
                    "SELECT COUNT(*) FROM reviews WHERE status = 'pending'"
                ).fetchone()[0]
            )

    def get_play(self, play_id: int) -> Optional[dict]:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM plays WHERE id = ?", (play_id,)
            ).fetchone()
        return dict(row) if row else None

    def shorten_play(self, play_id: int, ended_at: float):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE plays SET ended_at = ? WHERE id = ?"
                " AND (ended_at IS NULL OR ended_at > ?)",
                (ended_at, play_id, ended_at),
            )

    def update_play_track(self, play_id: int, track: Track):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE plays SET artist = ?, title = ?, album = ?, duration = ?,"
                " cover_url = ?, shazam_url = ? WHERE id = ?",
                (
                    track.artist,
                    track.title,
                    track.album,
                    track.duration_seconds,
                    track.cover_url,
                    track.shazam_url,
                    play_id,
                ),
            )

    @staticmethod
    def _track_match_sql() -> str:
        return "lower(trim(artist)) = ? AND lower(trim(title)) = ?"

    def save_resolved_play(
        self,
        track: Track,
        started_at: float,
        ended_at: Optional[float] = None,
        *,
        live: bool = False,
        gap_seconds: float = 45.0,
        exclude_ids=(),
    ):
        """Create or merge a play for a manually classified segment.

        Fragmented review clips of the same song (or a clip adjacent to the
        currently playing copy) are folded into one history row rather than
        producing a string of tiny duplicate plays. Returns ``(play_id,
        removed_ids)``.
        """
        now = time.time()
        end_ref = max(started_at, ended_at if ended_at is not None else now)
        gap = max(0.0, float(gap_seconds))
        excluded = {int(item) for item in exclude_ids if item is not None}
        artist_key = track.artist.strip().casefold()
        title_key = track.title.strip().casefold()

        with self._lock, self._db:
            rows = self._db.execute(
                "SELECT * FROM plays WHERE " + self._track_match_sql()
                + " ORDER BY started_at, id",
                (artist_key, title_key),
            ).fetchall()

            matches = []
            for row in rows:
                if row["id"] in excluded:
                    continue
                row_start = float(row["started_at"])
                row_end = row["ended_at"]
                if row_end is None:
                    # An open play reaches through the present.
                    if row_start <= end_ref + gap:
                        matches.append(row)
                else:
                    row_end = float(row_end)
                    if row_end >= started_at - gap and row_start <= end_ref + gap:
                        matches.append(row)

            if matches:
                primary = min(matches, key=lambda r: (r["started_at"], r["id"]))
                primary_id = int(primary["id"])
                new_start = min([started_at] + [float(r["started_at"]) for r in matches])
                is_open = live or any(r["ended_at"] is None for r in matches)
                if is_open:
                    new_end = None
                else:
                    new_end = max(
                        [end_ref]
                        + [float(r["ended_at"]) for r in matches if r["ended_at"] is not None]
                    )
                scrobbled = max(int(r["scrobbled"]) for r in matches)
                self._db.execute(
                    "UPDATE plays SET artist = ?, title = ?, started_at = ?,"
                    " ended_at = ?, scrobbled = ?,"
                    " album = COALESCE(album, ?), duration = COALESCE(duration, ?),"
                    " cover_url = COALESCE(cover_url, ?), shazam_url = COALESCE(shazam_url, ?)"
                    " WHERE id = ?",
                    (
                        track.artist,
                        track.title,
                        new_start,
                        new_end,
                        scrobbled,
                        track.album,
                        track.duration_seconds,
                        track.cover_url,
                        track.shazam_url,
                        primary_id,
                    ),
                )
                removed = []
                for row in matches:
                    row_id = int(row["id"])
                    if row_id == primary_id:
                        continue
                    self._db.execute(
                        "UPDATE reviews SET play_id = ? WHERE play_id = ?",
                        (primary_id, row_id),
                    )
                    self._db.execute("DELETE FROM plays WHERE id = ?", (row_id,))
                    removed.append(row_id)
                return primary_id, removed

            cur = self._db.execute(
                "INSERT INTO plays (artist, title, album, duration, cover_url,"
                " shazam_url, started_at, ended_at, scrobbled)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    track.artist,
                    track.title,
                    track.album,
                    track.duration_seconds,
                    track.cover_url,
                    track.shazam_url,
                    started_at,
                    None if live else end_ref,
                ),
            )
            return int(cur.lastrowid), []

    def coalesce_adjacent_plays(
        self, gap_seconds: float = 2.0, since: Optional[float] = None
    ) -> List[dict]:
        """Merge touching history rows of the same track (maintenance).

        Intended for cleaning up fragmented rows created before review
        classification merged adjacent clips. Rows are only merged when their
        keys match and the time between them is at most ``gap_seconds``.
        ``since`` optionally restricts the cleanup to rows starting after a
        timestamp.
        """
        gap = max(0.0, float(gap_seconds))
        merges: List[dict] = []
        with self._lock, self._db:
            if since is None:
                rows = self._db.execute(
                    "SELECT * FROM plays ORDER BY started_at, id"
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT * FROM plays WHERE started_at >= ? ORDER BY started_at, id",
                    (float(since),),
                ).fetchall()
            groups = []
            for row in rows:
                key = (
                    row["artist"].strip().casefold(),
                    row["title"].strip().casefold(),
                )
                if groups:
                    group = groups[-1]
                    last = group["rows"][-1]
                    last_end = last["ended_at"]
                    contiguous = (
                        last_end is not None
                        and float(row["started_at"]) <= float(last_end) + gap
                        and float(row["started_at"]) >= float(last["started_at"])
                    )
                    if group["key"] == key and contiguous:
                        group["rows"].append(row)
                        continue
                groups.append({"key": key, "rows": [row]})

            for group in groups:
                members = group["rows"]
                if len(members) < 2:
                    continue
                primary = members[0]
                primary_id = int(primary["id"])
                new_start = min(float(r["started_at"]) for r in members)
                if any(r["ended_at"] is None for r in members):
                    # Only the final member can be open; keep that semantics.
                    new_end = None
                else:
                    new_end = max(float(r["ended_at"]) for r in members)
                scrobbled = max(int(r["scrobbled"]) for r in members)
                self._db.execute(
                    "UPDATE plays SET started_at = ?, ended_at = ?, scrobbled = ? WHERE id = ?",
                    (new_start, new_end, scrobbled, primary_id),
                )
                removed = []
                for row in members[1:]:
                    row_id = int(row["id"])
                    self._db.execute(
                        "UPDATE reviews SET play_id = ? WHERE play_id = ?",
                        (primary_id, row_id),
                    )
                    self._db.execute("DELETE FROM plays WHERE id = ?", (row_id,))
                    removed.append(row_id)
                merges.append({"kept": primary_id, "removed": removed})
        return merges

    # ---- FFT database management -----------------------------------------

    def _delete_empty_references_locked(self) -> int:
        rows = self._db.execute(
            "SELECT r.id FROM track_references r WHERE NOT EXISTS ("
            " SELECT 1 FROM reference_fingerprints rf WHERE rf.reference_id = r.id)"
        ).fetchall()
        for row in rows:
            self._db.execute("DELETE FROM track_references WHERE id = ?", (row["id"],))
        return len(rows)

    def delete_fingerprint(self, fingerprint_id: int) -> bool:
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT id FROM fingerprints WHERE id = ?", (fingerprint_id,)
            ).fetchone()
            if not row:
                return False
            self._db.execute(
                "DELETE FROM review_fingerprints WHERE fingerprint_id = ?",
                (fingerprint_id,),
            )
            self._db.execute(
                "DELETE FROM reference_fingerprints WHERE fingerprint_id = ?",
                (fingerprint_id,),
            )
            self._db.execute("DELETE FROM fingerprints WHERE id = ?", (fingerprint_id,))
            self._delete_empty_references_locked()
            return True

    def delete_reference(self, reference_id: int) -> bool:
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT id FROM track_references WHERE id = ?", (reference_id,)
            ).fetchone()
            if not row:
                return False
            self._db.execute(
                "DELETE FROM reference_fingerprints WHERE reference_id = ?",
                (reference_id,),
            )
            self._db.execute(
                "DELETE FROM track_references WHERE id = ?", (reference_id,)
            )
            return True

    def delete_review(self, review_id: int) -> Optional[dict]:
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT * FROM reviews WHERE id = ?", (review_id,)
            ).fetchone()
            if not row:
                return None
            self._db.execute(
                "DELETE FROM review_fingerprints WHERE review_id = ?", (review_id,)
            )
            self._db.execute("DELETE FROM reviews WHERE id = ?", (review_id,))
            return dict(row)

    def prune_fingerprints(self, cutoff: float) -> dict:
        with self._lock, self._db:
            ids = [
                int(row["id"])
                for row in self._db.execute(
                    "SELECT id FROM fingerprints WHERE captured_at < ?", (cutoff,)
                ).fetchall()
            ]
            for fp_id in ids:
                self._db.execute(
                    "DELETE FROM review_fingerprints WHERE fingerprint_id = ?", (fp_id,)
                )
                self._db.execute(
                    "DELETE FROM reference_fingerprints WHERE fingerprint_id = ?", (fp_id,)
                )
                self._db.execute("DELETE FROM fingerprints WHERE id = ?", (fp_id,))
            empty_refs = self._delete_empty_references_locked()
            return {"fingerprints": len(ids), "references": empty_refs}

    def fft_summary(self) -> dict:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS total,"
                " COALESCE(SUM(CASE WHEN hash_data IS NOT NULL THEN 1 ELSE 0 END), 0) AS hashed,"
                " MIN(captured_at) AS oldest, MAX(captured_at) AS newest,"
                " COALESCE(SUM(LENGTH(band_data) + COALESCE(LENGTH(hash_data), 0)), 0) AS bytes"
                " FROM fingerprints"
            ).fetchone()
            refs = self._db.execute(
                "SELECT COUNT(*) FROM track_references"
            ).fetchone()[0]
            reviews = self._db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
            pending = self._db.execute(
                "SELECT COUNT(*) FROM reviews WHERE status = 'pending'"
            ).fetchone()[0]
        return {
            "fingerprints": int(row["total"]),
            "fingerprints_with_hashes": int(row["hashed"]),
            "oldest_captured_at": row["oldest"],
            "newest_captured_at": row["newest"],
            "fft_bytes": int(row["bytes"]),
            "references": int(refs),
            "reviews": int(reviews),
            "pending_reviews": int(pending),
        }

    def references_with_counts(self) -> List[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT r.*, (SELECT COUNT(*) FROM reference_fingerprints rf"
                " WHERE rf.reference_id = r.id) AS sample_count"
                " FROM track_references r ORDER BY r.updated_at DESC, r.id DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    _FINGERPRINT_LINKS = (
        "SELECT f.*, LENGTH(f.band_data) AS band_bytes,"
        " CASE WHEN f.hash_data IS NULL THEN 0 ELSE 1 END AS has_hashes,"
        " (SELECT GROUP_CONCAT(rf.review_id) FROM review_fingerprints rf"
        "  WHERE rf.fingerprint_id = f.id) AS review_ids,"
        " (SELECT GROUP_CONCAT(tr.artist || ' – ' || tr.title, ' | ')"
        "  FROM reference_fingerprints rf2"
        "  JOIN track_references tr ON tr.id = rf2.reference_id"
        "  WHERE rf2.fingerprint_id = f.id) AS reference_labels,"
        " (SELECT rv.id FROM review_fingerprints rf3"
        "  JOIN reviews rv ON rv.id = rf3.review_id"
        "  WHERE rf3.fingerprint_id = f.id AND rv.clip_file IS NOT NULL"
        "  ORDER BY rv.id DESC LIMIT 1) AS clip_review_id"
        " FROM fingerprints f"
    )

    @staticmethod
    def _fingerprint_link_row(row) -> dict:
        item = dict(row)
        review_ids = item.pop("review_ids", None)
        item["review_ids"] = (
            [int(value) for value in str(review_ids).split(",") if value]
            if review_ids
            else []
        )
        item["reference_labels"] = (
            [part for part in str(item.get("reference_labels")).split(" | ") if part]
            if item.get("reference_labels")
            else []
        )
        item["has_hashes"] = bool(item.get("has_hashes"))
        clip_review_id = item.get("clip_review_id")
        item["audio_preview_url"] = (
            f"/api/reviews/{clip_review_id}/preview.mp3" if clip_review_id else None
        )
        return item

    def fingerprints_page(
        self, limit: int = 50, before_id: Optional[int] = None
    ) -> List[dict]:
        sql = self._FINGERPRINT_LINKS
        params: list = []
        if before_id is not None:
            sql += " WHERE f.id < ?"
            params.append(int(before_id))
        sql += " ORDER BY f.id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = self._fingerprint_link_row(row)
            item.pop("band_data", None)
            item.pop("hash_data", None)
            result.append(item)
        return result

    def get_fingerprint_detail(self, fingerprint_id: int) -> Optional[dict]:
        with self._lock:
            row = self._db.execute(
                self._FINGERPRINT_LINKS + " WHERE f.id = ?", (fingerprint_id,)
            ).fetchone()
        return self._fingerprint_link_row(row) if row else None

    def recent(self, limit: int = 50) -> List[dict]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM plays WHERE {VALID_PLAY} ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self, now: Optional[float] = None) -> dict:
        now = now or time.time()
        day_ago = now - 86_400
        week_ago = now - 7 * 86_400

        with self._lock:
            q = self._db.execute
            plays_24h = q(
                f"SELECT COUNT(*) FROM plays WHERE started_at >= ? AND {VALID_PLAY}",
                (day_ago,),
            ).fetchone()[0]
            scrobbles_24h = q(
                f"SELECT COUNT(*) FROM plays WHERE started_at >= ? AND scrobbled = 1 AND {VALID_PLAY}",
                (day_ago,),
            ).fetchone()[0]
            listening_24h = q(
                "SELECT COALESCE(SUM(COALESCE(ended_at, ?) - started_at), 0)"
                f" FROM plays WHERE started_at >= ? AND {VALID_PLAY}",
                (now, day_ago),
            ).fetchone()[0]
            artists_7d = q(
                f"SELECT COUNT(DISTINCT lower(artist)) FROM plays WHERE started_at >= ? AND {VALID_PLAY}",
                (week_ago,),
            ).fetchone()[0]
            total = q(f"SELECT COUNT(*) FROM plays WHERE {VALID_PLAY}").fetchone()[0]
            top_artists = [
                {"artist": r[0], "plays": r[1]}
                for r in q(
                    f"SELECT artist, COUNT(*) AS n FROM plays WHERE started_at >= ? AND {VALID_PLAY}"
                    " GROUP BY lower(artist) ORDER BY n DESC, artist LIMIT 8",
                    (week_ago,),
                ).fetchall()
            ]
            hour_rows = q(
                "SELECT CAST((started_at - ?) / 3600 AS INTEGER) AS h, COUNT(*)"
                f" FROM plays WHERE started_at >= ? AND {VALID_PLAY} GROUP BY h",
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
