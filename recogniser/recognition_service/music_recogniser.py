import asyncio
import inspect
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
    def __init__(self, timeout: Optional[float] = None, shazam=None, shazam_factory=None):
        self._owns_shazam = shazam is None
        self._shazam_factory = shazam_factory or Shazam
        self.shazam = shazam if shazam is not None else self._shazam_factory()
        if timeout is None:
            try:
                timeout = float(os.getenv("RECOGNITION_TIMEOUT_SECONDS", "15"))
            except ValueError:
                timeout = 15.0
        self.timeout = max(1.0, min(float(timeout), 120.0))

    async def _reset_timed_out_client(self):
        """Release a cancelled request's pooled connections and start clean."""
        close = getattr(self.shazam, "close", None)
        if callable(close):
            try:
                closing = close()
                if inspect.isawaitable(closing):
                    await asyncio.wait_for(closing, timeout=2.0)
            except Exception as exc:
                log.debug("Error closing timed-out Shazam client: %s", exc)
        if self._owns_shazam:
            try:
                self.shazam = self._shazam_factory()
            except Exception as exc:
                log.warning("Could not create a fresh Shazam client: %s", exc)

    async def recognise(self, file_path: str) -> Optional[Track]:
        try:
            result = await asyncio.wait_for(self.shazam.recognize(file_path), timeout=self.timeout)
        except asyncio.TimeoutError:
            log.warning("Recognition timed out after %.1f seconds; skipping this snippet", self.timeout)
            await self._reset_timed_out_client()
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
