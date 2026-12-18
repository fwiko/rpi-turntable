import asyncio
import logging
import os
from typing import Optional

from shazamio import Shazam

from .models.track import Track

log = logging.getLogger(__name__)


def _album_from_sections(track_data: dict) -> Optional[str]:
    for section in track_data.get("sections") or []:
        for item in section.get("metadata") or []:
            if item.get("title") == "Album":
                return item.get("text")
    return None


class MusicRecogniser:
    def __init__(self, timeout: Optional[float] = None, shazam=None):
        self.shazam = shazam or Shazam()
        if timeout is None:
            try:
                timeout = float(os.getenv("RECOGNITION_TIMEOUT_SECONDS", "15"))
            except ValueError:
                timeout = 15.0
        self.timeout = max(1.0, min(float(timeout), 120.0))

    async def recognise(self, file_path: str) -> Optional[Track]:
        try:
            result = await asyncio.wait_for(self.shazam.recognize(file_path), timeout=self.timeout)
        except asyncio.TimeoutError:
            log.warning("Recognition timed out after %.1f seconds; skipping this snippet", self.timeout)
            return None
        except Exception as e:
            log.warning("Recognition error: %s", e)
            return None

        track_data = (result or {}).get("track")
        if not track_data:
            return None

        artist = track_data.get("subtitle")
        title = track_data.get("title")
        if not artist or not title:
            return None

        duration_ms = track_data.get("duration_ms")
        images = track_data.get("images") or {}

        return Track(
            artist=artist,
            title=title,
            duration_seconds=duration_ms / 1000 if duration_ms else None,
            album=_album_from_sections(track_data),
            cover_url=images.get("coverarthq") or images.get("coverart"),
            shazam_url=track_data.get("url"),
        )
