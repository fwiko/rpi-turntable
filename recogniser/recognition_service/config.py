import os
from dataclasses import dataclass, field
from typing import Tuple


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Config:
    icecast_url: str = field(
        default_factory=lambda: _env("ICECAST_URL", "http://icecast-stream:8000")
    )
    icecast_mount: str = field(default_factory=lambda: _env("ICECAST_MOUNT", "/live.mp3"))
    icecast_auth: Tuple[str, str] = field(
        default_factory=lambda: (
            _env("ICECAST_ADMIN_USER", "admin"),
            _env("ICECAST_ADMIN_PASSWORD", "admin"),
        )
    )
    audio_dir: str = field(default_factory=lambda: _env("AUDIO_DIR", "/audio"))

    lastfm_api_key: str = field(default_factory=lambda: _env("LASTFM_API_KEY"))
    lastfm_api_secret: str = field(default_factory=lambda: _env("LASTFM_API_SECRET"))
    lastfm_session_key: str = field(default_factory=lambda: _env("LASTFM_SESSION_KEY"))

    # Dashboard
    web_host: str = field(default_factory=lambda: _env("WEB_HOST", "0.0.0.0"))
    web_port: int = field(default_factory=lambda: _env_int("WEB_PORT", 8081))
    # URL the *browser* uses for the live stream. Empty = same host as the
    # dashboard on port 8000.
    public_stream_url: str = field(default_factory=lambda: _env("PUBLIC_STREAM_URL"))
    db_path: str = field(default_factory=lambda: _env("DB_PATH", "/data/history.db"))

    min_file_size: int = 200_000
    max_snippets: int = 5
    min_file_age: int = 3
    silence_rms_threshold: int = field(
        default_factory=lambda: _env_int("SILENCE_RMS_THRESHOLD", 500)
    )
    silence_reset_count: int = 3

    min_play_seconds: int = 30
    max_scrobble_seconds: int = 240
    debounce_required: int = field(default_factory=lambda: _env_int("DEBOUNCE_REQUIRED", 2))

    @property
    def icecast_metadata_url(self) -> str:
        return f"{self.icecast_url.rstrip('/')}/admin/metadata"

    @property
    def lastfm_enabled(self) -> bool:
        return all(
            [self.lastfm_api_key, self.lastfm_api_secret, self.lastfm_session_key]
        )
