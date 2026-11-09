import audioop
import logging
import os
import time
import wave
from pathlib import Path
from typing import List, Optional

from .config import Config

log = logging.getLogger(__name__)


class AudioProcessor:
    def __init__(self, config: Config):
        self.config = config

    def rms(self, path: str) -> Optional[int]:
        try:
            with wave.open(path, "rb") as wf:
                frames = wf.readframes(wf.getnframes())
                return audioop.rms(frames, wf.getsampwidth())
        except Exception as e:
            log.warning("Error reading %s: %s", path, e)
            return None

    def is_silent(self, rms: Optional[int]) -> bool:
        return rms is None or rms < self.config.silence_rms_threshold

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
