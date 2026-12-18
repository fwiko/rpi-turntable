import asyncio
import logging
import time
from typing import Optional

from .audio_processor import AudioProcessor
from .config import Config
from .events import EventHub
from .gain import GainError, InputGainController
from .history import History
from .icecast import Icecast
from .lastfm import LastFm
from .models.state import State
from .models.track import Track
from .music_recogniser import MusicRecogniser

log = logging.getLogger(__name__)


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
            "server_time": time.time(),
        }

    def publish(self, kind: str = "status"):
        self.events.publish(kind)

    # ---- track lifecycle --------------------------------------------------

    async def end_current_track(self):
        """Scrobble if eligible, then close the history row."""
        if not self.state.current_track:
            return
        # The pending scrobble will be discarded when the row closes, so make
        # one final attempt now even if the periodic retry backoff is active.
        await self.check_scrobble(force=True)
        if self.state.play_id is not None:
            self.history.end_play(self.state.play_id)
        self.state.reset()

    async def handle_silence(self):
        self.state.silent_count += 1
        self.state.status = "silent"

        if (
            self.state.silent_count >= self.config.silence_reset_count
            and self.state.current_track
        ):
            log.info("Silence detected, clearing now playing")
            await self.end_current_track()
            await self.run_blocking(self.icecast.update_metadata, None)
            self.publish("history")

    def handle_track_detection(self, track: Track) -> bool:
        if track == self.state.last_detected:
            self.state.detect_count += 1
        else:
            self.state.last_detected = track
            self.state.detect_count = 1

        return self.state.detect_count >= self.config.debounce_required

    async def handle_new_track(self, track: Track):
        await self.end_current_track()

        now = time.time()
        self.state.current_track = track
        self.state.start_time = now
        self.state.scrobbled = False
        self.state.play_id = self.history.start_play(track, now)
        # end_current_track() reset the debounce state; restore it so the
        # next matching snippet doesn't look like a fresh detection.
        self.state.last_detected = track
        self.state.detect_count = self.config.debounce_required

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

        track = await self.recogniser.recognise(file_path)
        if not track:
            self.state.reset_detection()
            self.state.status = "playing" if self.state.current_track else "listening"
            return False

        self.state.last_match_at = time.time()

        if not self.handle_track_detection(track):
            self.state.status = "playing" if self.state.current_track else "listening"
            return False

        if track != self.state.current_track:
            await self.handle_new_track(track)

        self.state.status = "playing"
        return True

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
