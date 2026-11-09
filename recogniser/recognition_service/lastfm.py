import logging

import pylast

from .config import Config
from .models.track import Track

log = logging.getLogger(__name__)


class LastFm:
    def __init__(self, config: Config):
        self.config = config
        self.network = pylast.LastFMNetwork(
            api_key=config.lastfm_api_key,
            api_secret=config.lastfm_api_secret,
            session_key=config.lastfm_session_key,
        )

    def update_now_playing(self, track: Track):
        try:
            self.network.update_now_playing(
                artist=track.artist,
                title=track.title,
                album=track.album,
                duration=int(track.duration_seconds) if track.duration_seconds else None,
            )
        except Exception as e:
            log.warning("Error setting Last.fm now playing: %s", e)

    def scrobble(self, track: Track, timestamp: float) -> bool:
        try:
            self.network.scrobble(
                artist=track.artist,
                title=track.title,
                timestamp=int(timestamp),
                album=track.album,
                duration=int(track.duration_seconds) if track.duration_seconds else None,
            )
            log.info("Scrobbled: %s", track)
            return True
        except Exception as e:
            log.warning("Last.fm scrobble error: %s", e)
            return False

    def calculate_scrobble_threshold(self, track: Track) -> float:
        # Last.fm rule: half the track or 4 minutes, whichever comes first.
        if track.duration_seconds:
            return min(track.duration_seconds * 0.5, self.config.max_scrobble_seconds)
        return self.config.min_play_seconds
