"""In-memory index of local reference fingerprints backed by SQLite."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import spectral
from .models.track import Track

log = logging.getLogger(__name__)

MAX_SAMPLES_PER_REFERENCE = 48


@dataclass
class LocalMatch:
    track: Track
    score: float
    matches: int
    reference_id: int

    def to_dict(self) -> dict:
        return {
            "artist": self.track.artist,
            "title": self.track.title,
            "score": round(self.score, 3),
            "matches": self.matches,
        }


class LocalLibrary:
    """Landmark-hash index of confirmed recordings for local recognition."""

    def __init__(self, history):
        self.history = history
        self._references: Dict[int, dict] = {}
        self._index: Dict[int, List[Tuple[int, int]]] = defaultdict(list)
        self._sample_totals: Dict[int, int] = {}
        self._sample_ref: Dict[int, int] = {}
        self._sample_counts: Dict[int, int] = {}
        self._next_sample_id = 1
        self._load()

    def reload(self):
        """Rebuild the in-memory index after fingerprints/references change."""
        self._references.clear()
        self._index.clear()
        self._sample_totals.clear()
        self._sample_ref.clear()
        self._sample_counts.clear()
        self._next_sample_id = 1
        self._load()

    def _load(self):
        try:
            rows = self.history.reference_samples(MAX_SAMPLES_PER_REFERENCE)
        except Exception as exc:
            log.warning("Could not load local reference fingerprints: %s", exc)
            return
        for row in rows:
            ref_id = int(row["reference_id"])
            self._references.setdefault(
                ref_id,
                {
                    "artist": row["artist"],
                    "title": row["title"],
                    "album": row.get("album"),
                    "duration": row.get("duration"),
                    "cover_url": row.get("cover_url"),
                    "shazam_url": row.get("shazam_url"),
                },
            )
            try:
                keys, times = spectral.decode_hashes(row["hash_data"])
            except Exception:
                continue
            self._index_sample(ref_id, keys, times)

    def _index_sample(self, ref_id: int, keys: np.ndarray, times: np.ndarray):
        if len(keys) == 0:
            return
        sample_id = self._next_sample_id
        self._next_sample_id += 1
        self._sample_totals[sample_id] = int(len(keys))
        self._sample_ref[sample_id] = ref_id
        self._sample_counts[ref_id] = self._sample_counts.get(ref_id, 0) + 1
        for key, time_frame in zip(keys.tolist(), times.tolist()):
            self._index[int(key)].append((sample_id, int(time_frame)))

    def _remember_reference(self, ref_id: int, track: Track):
        previous = self._references.get(ref_id, {})
        self._references[ref_id] = {
            "artist": track.artist,
            "title": track.title,
            "album": track.album if track.album is not None else previous.get("album"),
            "duration": (
                track.duration_seconds
                if track.duration_seconds is not None
                else previous.get("duration")
            ),
            "cover_url": (
                track.cover_url
                if track.cover_url is not None
                else previous.get("cover_url")
            ),
            "shazam_url": (
                track.shazam_url
                if track.shazam_url is not None
                else previous.get("shazam_url")
            ),
        }

    def add_track(self, track: Track, source: str = "manual", now: Optional[float] = None) -> int:
        ref_id = self.history.upsert_reference(track, source, now)
        self._remember_reference(ref_id, track)
        return ref_id

    def add_sample(
        self,
        track: Track,
        fingerprint_id: int,
        keys: np.ndarray,
        times: np.ndarray,
        source: str = "auto",
        now: Optional[float] = None,
    ) -> int:
        ref_id = self.add_track(track, source, now)
        if (
            source != "manual"
            and self._sample_counts.get(ref_id, 0) >= MAX_SAMPLES_PER_REFERENCE
        ):
            # Keep automatic references bounded; manual review clips are
            # always accepted because they come from an explicit confirmation.
            return ref_id
        self.history.add_reference_fingerprint(ref_id, fingerprint_id, now)
        self._index_sample(ref_id, keys, times)
        return ref_id

    def match(
        self,
        query_index: Dict[int, List[int]],
        query_total: Optional[int] = None,
        threshold: float = 0.08,
        margin: float = 1.5,
    ) -> Optional[LocalMatch]:
        if not query_index or not self._index:
            return None
        if query_total is None:
            query_total = sum(len(v) for v in query_index.values())
        if not query_total:
            return None

        offsets: Dict[int, Dict[int, int]] = {}
        for key, query_times in query_index.items():
            entries = self._index.get(key)
            if not entries:
                continue
            for sample_id, stored_time in entries:
                per_sample = offsets.get(sample_id)
                if per_sample is None:
                    per_sample = offsets[sample_id] = {}
                for query_time in query_times:
                    offset = stored_time - query_time
                    per_sample[offset] = per_sample.get(offset, 0) + 1

        if not offsets:
            return None

        best_by_ref: Dict[int, Tuple[float, int]] = {}
        for sample_id, per_sample in offsets.items():
            matches = max(per_sample.values())
            total = self._sample_totals[sample_id]
            score = matches / float(min(query_total, total))
            ref_id = self._sample_ref[sample_id]
            current = best_by_ref.get(ref_id)
            if current is None or score > current[0]:
                best_by_ref[ref_id] = (score, matches)

        ordered = sorted(best_by_ref.items(), key=lambda item: item[1][0], reverse=True)
        best_ref, (best_score, best_matches) = ordered[0]
        runner_up = ordered[1][1][0] if len(ordered) > 1 else 0.0
        if best_score < threshold:
            return None
        if runner_up > 0 and best_score < margin * runner_up:
            return None

        meta = self._references.get(best_ref)
        if not meta:
            return None
        track = Track(
            artist=meta["artist"],
            title=meta["title"],
            duration_seconds=meta.get("duration"),
            album=meta.get("album"),
            cover_url=meta.get("cover_url"),
            shazam_url=meta.get("shazam_url"),
        )
        return LocalMatch(
            track=track,
            score=best_score,
            matches=best_matches,
            reference_id=best_ref,
        )
