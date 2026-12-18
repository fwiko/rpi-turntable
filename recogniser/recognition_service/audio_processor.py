import audioop
import logging
import os
import time
import wave
from pathlib import Path
from typing import List, Optional, Tuple

from .config import Config

log = logging.getLogger(__name__)


class AudioProcessor:
    def __init__(self, config: Config):
        self.config = config

    def levels(self, path: str) -> Optional[Tuple[int, int]]:
        """Return (RMS, peak absolute sample) for a complete WAV snippet."""
        try:
            with open(path, "rb") as source, wave.open(source, "rb") as wf:
                frame_count = wf.getnframes()
                size = frame_count * wf.getnchannels() * wf.getsampwidth()
                # An interrupted ffmpeg write can leave a multi-GB placeholder
                # in the header of an otherwise small file.
                if not size or size > os.fstat(source.fileno()).st_size:
                    return None
                frames = wf.readframes(frame_count)
                if len(frames) != size:
                    return None
                width = wf.getsampwidth()
                return audioop.rms(frames, width), audioop.max(frames, width)
        except Exception as e:
            log.warning("Error reading %s: %s", path, e)
            return None

    def rms(self, path: str) -> Optional[int]:
        levels = self.levels(path)
        return levels[0] if levels else None

    def is_silent(self, rms: int, gain_linear: float = 1.0) -> bool:
        """Compare level with a threshold expressed before software gain."""
        return rms < self.config.silence_rms_threshold * max(gain_linear, 0.0)

    def get_audio_files(self) -> List[str]:
        """Snippets ordered oldest -> newest.

        Sorted by mtime rather than name: ffmpeg restarts numbering from 0 when
        the segmenter restarts, so name order would put new snippets first.
        """
        audio_dir = Path(self.config.audio_dir)
        if not audio_dir.exists():
            return []

        entries = []
        for p in audio_dir.glob("*.wav"):
            try:
                entries.append((p.stat().st_mtime, str(p)))
            except FileNotFoundError:
                continue
        return [path for _, path in sorted(entries)]

    def cleanup_old_files(self, files: List[str]):
        files = list(files)
        while len(files) > self.config.max_snippets:
            try:
                os.remove(files.pop(0))
            except FileNotFoundError:
                pass

    def is_file_ready(self, path: str) -> bool:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return False

        if time.time() - st.st_mtime < self.config.min_file_age:
            return False

        return st.st_size >= self.config.min_file_size
