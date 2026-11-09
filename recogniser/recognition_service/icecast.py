import logging
from typing import Optional

import requests

from .config import Config
from .models.track import Track

log = logging.getLogger(__name__)


class Icecast:
    def __init__(self, config: Config):
        self.config = config

    def update_metadata(self, track: Optional[Track]):
        # Pass the song via params so characters like '&' or '#' in artist /
        # title names are URL-encoded rather than truncating the request.
        params = {
            "mount": self.config.icecast_mount,
            "mode": "updinfo",
            "song": str(track) if track else "",
        }
        try:
            resp = requests.get(
                self.config.icecast_metadata_url,
                params=params,
                auth=self.config.icecast_auth,
                timeout=5,
            )
            resp.raise_for_status()
        except Exception as e:
            log.warning("Icecast update error: %s", e)
