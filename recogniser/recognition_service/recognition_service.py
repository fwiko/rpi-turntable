import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from . import spectral
from .audio_processor import AudioProcessor
from .clips import ClipStore
from .config import Config
from .events import EventHub
from .gain import GainError, InputGainController
from .history import History
from .icecast import Icecast
from .lastfm import LastFm
from .local_library import LocalLibrary, LocalMatch
from .models.state import State
from .models.track import Track
from .music_recogniser import MusicRecogniser

log = logging.getLogger(__name__)

_SNIPPET_NAME = re.compile(r"^snippet_(\d+)\.wav$")


@dataclass
class LocalState:
    """Tracking for the local FFT fallback pipeline."""

    prev: Optional[spectral.Analysis] = None
    change_score: float = 0.0
    change_metrics: dict = field(default_factory=dict)
    last_boundary: bool = False
    segment_active: bool = False
    segment_started_at: Optional[float] = None
    review_id: Optional[int] = None
    review_reason: Optional[str] = None
    review_dismissed: bool = False
    miss_streak: int = 0
    miss_started_at: Optional[float] = None
    miss_snips: List[Tuple[Optional[int], spectral.Analysis]] = field(default_factory=list)
    last_match: Optional[dict] = None
    sample_counter: int = 0
    prev_snippet_index: Optional[int] = None
    prev_captured_at: Optional[float] = None
    last_split_fraction: float = 0.0


class RecognitionService:
    def __init__(
        self,
        config: Config,
        history: History,
        events: EventHub,
        gain: Optional[InputGainController] = None,
    ):
        self.config = config
        self.history = history
        self.events = events
        self.gain = gain
        self.audio_processor = AudioProcessor(config)
        self.recogniser = MusicRecogniser(timeout=config.recognition_timeout)
        self.icecast = Icecast(config)
        self.lastfm = LastFm(config) if config.lastfm_enabled else None
        self.state = State()
        self.library = LocalLibrary(history) if config.local_fft_enabled else None
        self.clips = ClipStore(
            config.resolved_clip_dir, limit=config.review_clip_limit
        )
        self.local = LocalState()
        self._last_processed: Optional[str] = None
        self._restore_open_play()

    def _restore_open_play(self):
        """Continue a recently recognised record across a short app restart."""
        max_age = max(0.0, min(float(self.config.resume_window_seconds), 86_400.0))
        row = self.history.resume_open_play(max_age)
        if not row:
            return
        track = Track(
            artist=row["artist"],
            title=row["title"],
            duration_seconds=row["duration"],
            album=row["album"],
            cover_url=row["cover_url"],
            shazam_url=row["shazam_url"],
        )
        self.state.current_track = track
        self.state.start_time = row["started_at"]
        self.state.scrobbled = bool(row["scrobbled"])
        self.state.play_id = row["id"]
        log.info("Resumed tracking from before restart: %s", track)

    async def run_blocking(self, func, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, func, *args)

    # ---- status -----------------------------------------------------------

    def snapshot(self) -> dict:
        s = self.state
        track = s.current_track
        threshold = (
            self.lastfm.calculate_scrobble_threshold(track)
            if self.lastfm and track
            else None
        )
        return {
            "status": s.status,
            "track": track.to_dict() if track else None,
            "started_at": s.start_time,
            "scrobbled": s.scrobbled,
            "scrobble_threshold": threshold,
            "lastfm_enabled": self.lastfm is not None,
            "rms": s.last_rms,
            "peak": s.last_peak,
            # PCM16 full scale is 32768; peaks at/above 32000 are within
            # roughly 0.2 dB of the ceiling and indicate clipping risk.
            "clipping": s.last_peak is not None and s.last_peak >= 32000,
            "input_gain_linear": round(s.input_gain_linear, 6),
            # Observed RMS is after the software preamp, so show the effective
            # threshold in those same units on the dashboard meter.
            "silence_threshold": round(
                self.config.silence_rms_threshold * s.input_gain_linear, 1
            ),
            "last_check_at": s.last_check_at,
            "last_match_at": s.last_match_at,
            "pending_reviews": self.history.pending_review_count(),
            "fft": {
                "enabled": self.config.local_fft_enabled,
                "last_change_score": round(self.local.change_score, 3),
                "last_boundary": bool(self.local.last_boundary),
                "last_match": self.local.last_match,
            },
            "server_time": time.time(),
        }

    def publish(self, kind: str = "status"):
        self.events.publish(kind)

    # ---- track lifecycle --------------------------------------------------

    async def end_current_track(self, ended_at: Optional[float] = None):
        """Scrobble if eligible, then close the history row."""
        if not self.state.current_track:
            return
        # The pending scrobble will be discarded when the row closes, so make
        # one final attempt now even if the periodic retry backoff is active.
        await self.check_scrobble(force=True)
        if self.state.play_id is not None:
            self.history.end_play(self.state.play_id, ended_at)
        self.state.reset()

    def _reset_segment_state(self):
        self.local.prev = None
        self.local.change_score = 0.0
        self.local.change_metrics = {}
        self.local.last_boundary = False
        self.local.segment_active = False
        self.local.segment_started_at = None
        self.local.review_id = None
        self.local.review_reason = None
        self.local.review_dismissed = False
        self.local.miss_streak = 0
        self.local.miss_started_at = None
        self.local.miss_snips = []
        self.local.prev_snippet_index = None
        self.local.prev_captured_at = None
        self.local.last_split_fraction = 0.0

    async def handle_silence(self):
        self.state.silent_count += 1
        self.state.status = "silent"
        # Silence breaks the continuity that the FFT boundary comparison uses.
        self.local.prev = None
        self.local.change_score = 0.0
        self.local.last_boundary = False
        self.local.last_split_fraction = 0.0
        self.local.prev_captured_at = None

        if self.state.silent_count >= self.config.silence_reset_count:
            if self.state.current_track:
                log.info("Silence detected, clearing now playing")
                await self.end_current_track()
                await self.run_blocking(self.icecast.update_metadata, None)
                self.publish("history")
            if self.local.review_id is not None:
                self.history.close_review(self.local.review_id, ended_at=time.time())
                self.publish("history")
            self._reset_segment_state()

    def handle_track_detection(self, track: Track, required: Optional[int] = None) -> bool:
        if track == self.state.last_detected:
            self.state.detect_count += 1
        else:
            self.state.last_detected = track
            self.state.detect_count = 1

        needed = self.config.debounce_required if required is None else max(1, int(required))
        return self.state.detect_count >= needed

    async def handle_new_track(
        self,
        track: Track,
        started_at: Optional[float] = None,
        end_previous_at: Optional[float] = None,
    ):
        await self.end_current_track(ended_at=end_previous_at)

        now = time.time()
        start_time = started_at if started_at is not None else now
        self.state.current_track = track
        self.state.start_time = start_time
        self.state.scrobbled = False
        self.state.play_id = self.history.start_play(track, start_time)
        # end_current_track() reset the debounce state; restore it so the
        # next matching snippet doesn't look like a fresh detection.
        self.state.last_detected = track
        self.state.detect_count = self.config.debounce_required

        self.local.segment_started_at = start_time
        self.local.sample_counter = 0
        self.local.review_id = None
        self.local.review_reason = None
        self.local.review_dismissed = False
        self.local.miss_streak = 0
        self.local.miss_started_at = None
        self.local.miss_snips = []

        await self.run_blocking(self.icecast.update_metadata, track)
        if self.lastfm:
            await self.run_blocking(self.lastfm.update_now_playing, track)

        log.info("Now playing: %s", track)
        self.publish("history")

    async def check_scrobble(self, force: bool = False):
        s = self.state
        if not self.lastfm or not s.current_track or s.scrobbled:
            return
        if not force and time.time() < s.scrobble_retry_at:
            return

        if s.get_play_time() < self.lastfm.calculate_scrobble_threshold(s.current_track):
            return

        ok = await self.run_blocking(
            self.lastfm.scrobble, s.current_track, s.start_time
        )
        if ok:
            s.scrobbled = True
            s.scrobble_failures = 0
            s.scrobble_retry_at = 0.0
            if s.play_id is not None:
                self.history.mark_scrobbled(s.play_id)
            self.publish("history")
        else:
            # Do not hammer Last.fm every second during an outage. Back off
            # exponentially from 30 seconds to a five-minute ceiling and retry
            # the same pending scrobble once the service is reachable again.
            s.scrobble_failures += 1
            delay = min(300, 30 * (2 ** (s.scrobble_failures - 1)))
            s.scrobble_retry_at = time.time() + delay
            log.warning(
                "Last.fm scrobble failed for %s; retrying in %d seconds",
                s.current_track,
                delay,
            )

    # ---- local FFT fallback & manual review queue -------------------------

    def _store_analysis(self, analysis: spectral.Analysis, now: float) -> Optional[int]:
        try:
            return self.history.add_fingerprint(
                captured_at=now,
                duration=analysis.duration,
                sample_rate=analysis.sample_rate,
                frames=analysis.frames,
                band_count=analysis.band_count,
                band_data=spectral.encode_bands(analysis.bands),
            )
        except Exception:
            log.exception("Could not store local FFT fingerprint")
            return None

    def _ensure_hashes(self, fp_id: Optional[int], analysis: Optional[spectral.Analysis]):
        if fp_id is None or analysis is None:
            return
        try:
            blob = spectral.encode_hashes(analysis.hash_keys, analysis.hash_times)
            self.history.set_fingerprint_hashes(fp_id, blob, analysis.hash_total)
        except Exception:
            log.exception("Could not store local FFT hashes")

    @staticmethod
    def _snippet_index(path: Optional[str]) -> Optional[int]:
        if not path:
            return None
        match = _SNIPPET_NAME.match(path.rsplit("/", 1)[-1])
        return int(match.group(1)) if match else None

    def _update_local_metrics(
        self, analysis: spectral.Analysis, now: float, path: Optional[str] = None
    ) -> bool:
        local = self.local
        snippet_index = self._snippet_index(path)
        if local.prev is None or not local.segment_active:
            local.prev = analysis
            local.prev_snippet_index = snippet_index
            local.prev_captured_at = now
            local.change_score = 0.0
            local.last_boundary = False
            local.last_split_fraction = 0.0
            local.change_metrics = {}
            if not local.segment_active:
                local.segment_active = True
                local.segment_started_at = now - analysis.duration
            return False

        # Boundary metrics compare *consecutive* snippets. If the loop fell
        # behind or missed a snippet, comparing across the gap creates a
        # phantom song change, so re-baseline instead.
        previous = local.prev
        if snippet_index is not None and local.prev_snippet_index is not None:
            contiguous = snippet_index == local.prev_snippet_index + 1
        elif local.prev_captured_at is not None:
            contiguous = (now - local.prev_captured_at) <= max(
                analysis.duration * 1.5, 2.0
            )
        else:
            contiguous = True

        local.prev = analysis
        local.prev_snippet_index = snippet_index
        local.prev_captured_at = now
        if not contiguous:
            local.change_score = 0.0
            local.last_boundary = False
            local.last_split_fraction = 0.0
            local.change_metrics = {"skipped": True}
            return False

        metrics = spectral.boundary_metrics(
            previous,
            analysis,
            edge_threshold=self.config.fft_change_threshold,
            std_threshold=self.config.fft_std_threshold,
            internal_threshold=self.config.fft_internal_threshold,
        )
        local.change_score = metrics.score
        local.last_boundary = metrics.boundary
        local.change_metrics = metrics.to_dict()
        local.last_split_fraction = (
            metrics.split_fraction if metrics.boundary else 0.0
        )
        return metrics.boundary

    def _boundary_start(self, now: float, analysis: spectral.Analysis) -> float:
        """Estimate where the new segment began inside the current snippet."""
        offset = max(0.0, min(1.0, self.local.last_split_fraction)) * analysis.duration
        start = now - analysis.duration + offset
        base = self.state.start_time if self.state.current_track is not None else None
        if base is not None and start < base + 0.001:
            # The current play began within the last snippet (fast transitions
            # or tests); split it in half rather than producing a negative row.
            start = (base + now) / 2.0 if now > base else base
        return min(start, now)

    def _unknown_split_start(self, now: float, analysis: spectral.Analysis) -> float:
        """Split point for a long Shazam failure with only weak spectral change."""
        candidate = self.local.miss_started_at or (now - analysis.duration)
        base = self.state.start_time if self.state.current_track is not None else None
        if base is not None and candidate < base + 0.001:
            candidate = (base + now) / 2.0 if now > base else base
        return min(candidate, now)

    def _link_review_fp(
        self,
        review_id: Optional[int],
        fp_id: Optional[int],
        analysis: Optional[spectral.Analysis],
    ):
        if review_id is None or fp_id is None:
            return
        self._ensure_hashes(fp_id, analysis)
        try:
            self.history.link_review_fingerprint(review_id, fp_id)
        except Exception:
            log.exception("Could not link FFT fingerprint to review %s", review_id)

    def _store_clip(self, review_id: int, source_path: Optional[str]):
        if not source_path:
            return
        saved, removed = self.clips.save(review_id, source_path)
        if saved:
            self.history.set_review_clip(review_id, saved)
        for filename in removed:
            self.history.clear_review_clip_by_file(filename)

    def _create_review_segment(
        self,
        reason: str,
        analysis: spectral.Analysis,
        fp_id: Optional[int],
        source_path: Optional[str],
        now: float,
        started_at: Optional[float] = None,
        shazam_track: Optional[Track] = None,
        play_id: Optional[int] = None,
        link_misses: bool = True,
    ) -> int:
        start = started_at if started_at is not None else now - analysis.duration
        review_id = self.history.create_review(
            reason,
            start,
            shazam_track=shazam_track,
            play_id=play_id,
        )
        self._link_review_fp(review_id, fp_id, analysis)
        if link_misses:
            for miss_fp_id, miss_analysis in self.local.miss_snips:
                if miss_fp_id != fp_id:
                    self._link_review_fp(review_id, miss_fp_id, miss_analysis)
        self._store_clip(review_id, source_path)
        self.local.review_id = review_id
        self.local.review_reason = reason
        self.local.review_dismissed = False
        self.local.segment_started_at = start
        self.local.miss_streak = 0
        self.local.miss_started_at = None
        self.local.miss_snips = []
        log.info(
            "Queued %s review #%d for %.1f s segment starting %.1f",
            reason,
            review_id,
            analysis.duration,
            start,
        )
        return review_id

    def _flag_suspect_review(
        self,
        track: Track,
        analysis: spectral.Analysis,
        fp_id: Optional[int],
        source_path: Optional[str],
        now: float,
    ):
        """Audio changed while the same track is still being reported."""
        if self.local.review_id is not None:
            review = self.history.get_review(self.local.review_id)
            if (
                review
                and review["status"] == "pending"
                and review["reason"] == "suspect"
            ):
                self._link_review_fp(review["id"], fp_id, analysis)
                return
            self.local.review_id = None
            self.local.review_reason = None
        if self.local.review_dismissed:
            return
        self._create_review_segment(
            "suspect",
            analysis,
            fp_id,
            source_path,
            now,
            started_at=self._boundary_start(now, analysis),
            shazam_track=track,
            play_id=self.state.play_id,
            link_misses=False,
        )

    async def _begin_unrecognised_segment(
        self,
        analysis: spectral.Analysis,
        fp_id: Optional[int],
        source_path: Optional[str],
        now: float,
        started_at: Optional[float] = None,
    ):
        self._create_review_segment(
            "unrecognised",
            analysis,
            fp_id,
            source_path,
            now,
            started_at=started_at,
            link_misses=True,
        )
        self.state.status = "listening"

    async def _handle_unidentified(
        self,
        analysis: spectral.Analysis,
        fp_id: Optional[int],
        source_path: Optional[str],
        now: float,
        boundary: bool,
    ):
        review = None
        if self.local.review_id is not None:
            review = self.history.get_review(self.local.review_id)
            if not review or review["status"] != "pending":
                self.local.review_id = None
                self.local.review_reason = None
                review = None

        if review is not None:
            if boundary:
                self.history.close_review(
                    review["id"], ended_at=self._boundary_start(now, analysis)
                )
                self.local.review_id = None
                self.local.review_reason = None
                self._create_review_segment(
                    "unrecognised",
                    analysis,
                    fp_id,
                    source_path,
                    now,
                    started_at=self._boundary_start(now, analysis),
                    link_misses=False,
                )
                self.publish("history")
            else:
                # More audio from the same unidentified segment; keep adding
                # its fingerprints so one classification builds a fuller reference.
                self._link_review_fp(review["id"], fp_id, analysis)
            return

        if self.local.review_dismissed:
            if boundary:
                self.local.review_dismissed = False
                self._create_review_segment(
                    "unrecognised",
                    analysis,
                    fp_id,
                    source_path,
                    now,
                    started_at=now - analysis.duration,
                    link_misses=True,
                )
                self.publish("history")
            return

        if self.local.miss_streak >= self.config.fft_review_after_misses:
            self._create_review_segment(
                "unrecognised",
                analysis,
                fp_id,
                source_path,
                now,
                started_at=self.local.miss_started_at or (now - analysis.duration),
                link_misses=True,
            )
            self.publish("history")

    def _add_reference_sample(
        self,
        track: Optional[Track],
        fp_id: Optional[int],
        analysis: Optional[spectral.Analysis],
        now: float,
        force: bool = False,
    ):
        if (
            self.library is None
            or track is None
            or fp_id is None
            or analysis is None
        ):
            return
        self.local.sample_counter += 1
        if not force and self.local.sample_counter % 2 == 0:
            return
        self._ensure_hashes(fp_id, analysis)
        try:
            self.library.add_sample(
                track,
                fp_id,
                analysis.hash_keys,
                analysis.hash_times,
                source="auto",
                now=now,
            )
        except Exception:
            log.exception("Could not add local reference sample")

    async def _start_track(
        self,
        track: Track,
        analysis: Optional[spectral.Analysis],
        fp_id: Optional[int],
        source_path: Optional[str],
        now: float,
        used_local: bool,
        boundary_start: Optional[float] = None,
    ):
        live = None
        started_at = None
        end_previous_at = None
        if self.local.review_id is not None:
            candidate = self.history.get_review(self.local.review_id)
            if candidate and candidate["status"] == "pending":
                live = candidate
                started_at = candidate["started_at"]
                if candidate["reason"] == "suspect":
                    end_previous_at = started_at
        elif boundary_start is not None:
            started_at = boundary_start
            end_previous_at = boundary_start

        await self.handle_new_track(
            track, started_at=started_at, end_previous_at=end_previous_at
        )
        if live is not None:
            self.history.resolve_review(
                live["id"],
                "superseded",
                track=track,
                play_id=self.state.play_id,
                now=now,
                note="Recognised automatically",
            )
            if self.library is not None:
                # The pending segment's clips belong to the track that has now
                # been identified; learn from them before discarding the queue item.
                for fp in self.history.review_fingerprints(live["id"]):
                    if fp["id"] == fp_id:
                        continue
                    blob = fp.get("hash_data")
                    if not blob:
                        continue
                    try:
                        keys, times = spectral.decode_hashes(blob)
                        self.library.add_sample(
                            track, fp["id"], keys, times, source="auto", now=now
                        )
                    except Exception:
                        log.exception("Could not learn from superseded review")
            self.publish("history")
        log.info(
            "Local FFT %s: %s",
            "reference matched" if used_local else "boundary accepted",
            track,
        )
        self._add_reference_sample(track, fp_id, analysis, now)

    async def classify_review(self, review_id: int, track: Track) -> dict:
        review = self.history.get_review(review_id)
        if not review:
            raise LookupError("Review item not found")
        if review["status"] != "pending":
            raise ValueError("Review item has already been resolved")

        now = time.time()
        if self.library is not None:
            self.library.add_track(track, source="manual", now=now)
        else:
            ref_id = self.history.upsert_reference(track, source="manual", now=now)
        for fp in self.history.review_fingerprints(review_id):
            blob = fp.get("hash_data")
            if not blob:
                continue
            try:
                keys, times = spectral.decode_hashes(blob)
            except Exception:
                continue
            if self.library is not None:
                self.library.add_sample(
                    track, fp["id"], keys, times, source="manual", now=now
                )
            else:
                self.history.add_reference_fingerprint(ref_id, fp["id"], now)

        live = self.local.review_id == review_id and review["ended_at"] is None
        if live:
            seg_start = review["started_at"]
            if (
                review["reason"] == "suspect"
                and self.state.current_track is not None
                and self.state.current_track != track
            ):
                old_play_id = review.get("play_id") or self.state.play_id
                if old_play_id is not None:
                    self.history.shorten_play(old_play_id, seg_start)
                await self.end_current_track(ended_at=seg_start)

            play_id, merged_ids = self.history.save_resolved_play(
                track,
                seg_start,
                None,
                live=True,
                gap_seconds=self.config.review_merge_gap_seconds,
            )
            play_row = self.history.get_play(play_id) or {}
            self.state.current_track = track
            self.state.start_time = float(play_row.get("started_at", seg_start))
            self.state.scrobbled = bool(play_row.get("scrobbled"))
            self.state.scrobble_failures = 0
            self.state.scrobble_retry_at = 0.0
            self.state.play_id = play_id
            self.state.last_detected = track
            self.state.detect_count = self.config.debounce_required
            self.state.status = "playing"

            self.local.review_id = None
            self.local.review_reason = None
            self.local.review_dismissed = False
            self.local.miss_streak = 0
            self.local.miss_started_at = None
            self.local.miss_snips = []
            self.local.segment_started_at = seg_start
            self.local.sample_counter = 0

            self.history.resolve_review(
                review_id,
                "classified",
                track=track,
                play_id=play_id,
                now=now,
            )
            await self.run_blocking(self.icecast.update_metadata, track)
            if self.lastfm:
                await self.run_blocking(self.lastfm.update_now_playing, track)
            self.publish("history")
        else:
            if review["reason"] == "suspect" and review.get("play_id"):
                self.history.shorten_play(review["play_id"], review["started_at"])
            ended_at = review["ended_at"]
            if ended_at is None or ended_at <= review["started_at"]:
                ended_at = review["started_at"] + 12.0
            play_id, merged_ids = self.history.save_resolved_play(
                track,
                review["started_at"],
                ended_at,
                live=False,
                gap_seconds=self.config.review_merge_gap_seconds,
            )
            # If the merged row is the play currently being tracked live
            # (e.g. a past clip matched the record still on the platter), keep
            # the state pointing at the surviving row.
            if self.state.play_id in merged_ids:
                self.state.play_id = play_id
                row = self.history.get_play(play_id) or {}
                if self.state.current_track is not None and self.state.current_track == track:
                    if row.get("started_at") is not None:
                        self.state.start_time = float(row["started_at"])
                    self.state.scrobbled = bool(row.get("scrobbled"))
            self.history.resolve_review(
                review_id,
                "classified",
                track=track,
                play_id=play_id,
                now=now,
            )
            self.publish("history")

        updated = self.history.get_review(review_id)
        return {"review": updated, "track": track.to_dict()}

    def reload_library(self):
        if self.library is not None:
            self.library.reload()

    def delete_fingerprint(self, fingerprint_id: int) -> bool:
        ok = self.history.delete_fingerprint(fingerprint_id)
        if ok:
            self.reload_library()
            self.publish("history")
        return ok

    def delete_reference(self, reference_id: int) -> bool:
        ok = self.history.delete_reference(reference_id)
        if ok:
            self.reload_library()
            self.publish("history")
        return ok

    def prune_fingerprints(self, cutoff: float) -> dict:
        result = self.history.prune_fingerprints(cutoff)
        self.reload_library()
        self.publish("history")
        return result

    def delete_review(self, review_id: int) -> bool:
        row = self.history.get_review(review_id)
        if not row:
            return False
        if self.local.review_id == review_id:
            self.local.review_id = None
            self.local.review_reason = None
            self.local.review_dismissed = True
        deleted = self.history.delete_review(review_id)
        if not deleted:
            return False
        clip = deleted.get("clip_file")
        if clip:
            self.clips.remove(clip)
        self.reload_library()
        self.publish("history")
        return True

    def dismiss_review(self, review_id: int) -> dict:
        review = self.history.get_review(review_id)
        if not review:
            raise LookupError("Review item not found")
        if review["status"] != "pending":
            raise ValueError("Review item has already been resolved")
        self.history.resolve_review(review_id, "dismissed", now=time.time())
        if self.local.review_id == review_id:
            self.local.review_id = None
            if self.local.review_reason != "suspect":
                self.local.review_reason = None
            self.local.review_dismissed = True
        self.publish("history")
        return {"review": self.history.get_review(review_id)}

    # ---- main loop --------------------------------------------------------

    async def process_audio_file(self, file_path: str) -> bool:
        if self.gain is not None:
            try:
                gain_state = await self.gain.status()
                linear = float(gain_state["linear"])
                if linear > 0:
                    self.state.input_gain_linear = linear
            except (GainError, KeyError, TypeError, ValueError) as exc:
                # Keep the last known multiplier. Gain control being unavailable
                # must not stop recognition or silence handling.
                log.debug("Could not read input gain for silence analysis: %s", exc)

        levels = await self.run_blocking(self.audio_processor.levels, file_path)
        self.state.last_check_at = time.time()

        if levels is None:
            self.state.last_rms = None
            self.state.last_peak = None
            self.state.reset_detection()
            self.state.silent_count = 0
            return False

        rms, peak = levels
        self.state.last_rms = rms
        self.state.last_peak = peak

        # SILENCE_RMS_THRESHOLD is calibrated before software gain. Normalise
        # by the current multiplier so boosting quiet records does not make
        # amplified surface noise look like programme material forever.
        if self.audio_processor.is_silent(rms, self.state.input_gain_linear):
            self.state.reset_detection()
            await self.handle_silence()
            return False

        self.state.silent_count = 0

        # Tell connected dashboards about fresh audio immediately. A Shazam
        # lookup may take several seconds (or reach its timeout); the meter and
        # "Listening for a track" state should not wait for that result.
        if self.state.current_track is None:
            self.state.status = "listening"
        self.publish("status")

        # Pipeline stage 1: Shazam check.
        track = await self.recogniser.recognise(file_path)

        # Pipeline stage 2: local FFT check. Analyse the same snippet, measure
        # spectral change from the previous snippet and look for a known local
        # reference if Shazam did not give us an answer.
        analysis = None
        fp_id = None
        if self.config.local_fft_enabled:
            try:
                analysis = await self.run_blocking(spectral.analyse, file_path)
            except Exception:
                log.exception("Local FFT analysis failed for %s", file_path)
        now = time.time()
        boundary = False
        if analysis is not None:
            fp_id = self._store_analysis(analysis, now)
            boundary = self._update_local_metrics(analysis, now, file_path)

        local_match: Optional[LocalMatch] = None
        if analysis is not None and self.library is not None:
            try:
                local_match = self.library.match(
                    analysis.hash_index,
                    analysis.hash_total,
                    threshold=self.config.fft_match_threshold,
                )
            except Exception:
                log.exception("Local reference match failed")
        self.local.last_match = local_match.to_dict() if local_match else None

        effective = track
        used_local = False
        if local_match is not None:
            if track is None:
                effective = local_match.track
                used_local = True
            elif (
                local_match.track != track
                and local_match.score >= self.config.fft_strong_match_threshold
            ):
                # A confirmed local reference overrules a contradictory Shazam ID.
                effective = local_match.track
                used_local = True

        if effective is not None:
            self.local.miss_streak = 0
            self.local.miss_started_at = None
            self.local.miss_snips = []
            self.state.last_match_at = now

            if boundary and analysis is not None:
                split_time = self._boundary_start(now, analysis)
                if self.state.current_track is not None and effective == self.state.current_track:
                    # Shazam keeps repeating the same track even though the
                    # spectrum jumped. Leave playback alone, but ask the user
                    # to check the clip.
                    self._flag_suspect_review(
                        effective, analysis, fp_id, file_path, now
                    )
                    self.state.status = "playing"
                    self.publish("status")
                    return True
                await self._start_track(
                    effective, analysis, fp_id, file_path, now, used_local,
                    boundary_start=split_time,
                )
                self.state.status = "playing"
                return True

            required = 1 if used_local else self.config.debounce_required
            if not self.handle_track_detection(effective, required=required):
                self.state.status = (
                    "playing" if self.state.current_track else "listening"
                )
                return False

            if effective != self.state.current_track:
                await self._start_track(
                    effective, analysis, fp_id, file_path, now, used_local
                )
            elif self.local.review_reason == "suspect":
                # Audio is currently flagged as a possible misrecognition:
                # collect samples for the suspected segment instead of
                # polluting the current track's local reference.
                if self.local.review_id is not None:
                    self._link_review_fp(self.local.review_id, fp_id, analysis)
            else:
                self._add_reference_sample(
                    self.state.current_track, fp_id, analysis, now
                )

            self.state.status = "playing"
            return True

        # Shazam had nothing and no local reference matched.
        if analysis is not None:
            if self.local.miss_streak == 0:
                self.local.miss_started_at = now - analysis.duration
            self.local.miss_streak += 1
            self.local.miss_snips.append((fp_id, analysis))
            if len(self.local.miss_snips) > 4:
                self.local.miss_snips.pop(0)

        if self.state.current_track is not None:
            self.state.reset_detection()
            if analysis is not None and (
                boundary
                or (
                    self.local.miss_streak >= self.config.fft_miss_limit
                    and self.local.change_score >= self.config.fft_weak_change_threshold
                )
            ):
                if boundary:
                    boundary_start = self._boundary_start(now, analysis)
                else:
                    boundary_start = self._unknown_split_start(now, analysis)
                await self.end_current_track(ended_at=boundary_start)
                await self._begin_unrecognised_segment(
                    analysis,
                    fp_id,
                    file_path,
                    now,
                    started_at=boundary_start,
                )
                self.publish("history")
            self.state.status = (
                "playing" if self.state.current_track else "listening"
            )
            return False

        self.state.reset_detection()
        self.state.status = "listening"
        if analysis is not None:
            await self._handle_unidentified(
                analysis, fp_id, file_path, now, boundary
            )
        return False

    async def tick(self):
        # Time-based, so it runs even if recognition is failing for a while.
        await self.check_scrobble()

        files = self.audio_processor.get_audio_files()
        # The newest file is still being written by ffmpeg.
        if len(files) < 2:
            return

        candidate = files[-2]
        if candidate == self._last_processed:
            return
        if not self.audio_processor.is_file_ready(candidate):
            return

        self._last_processed = candidate
        try:
            await self.process_audio_file(candidate)
        finally:
            self.audio_processor.cleanup_old_files(files)
            self.publish("status")

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("Error in main loop")

            # Poll frequently; the _last_processed guard stops re-processing,
            # so each snippet is handled shortly after ffmpeg finishes it.
            await asyncio.sleep(1)
