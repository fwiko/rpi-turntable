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


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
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
    # An empty override uses the dashboard's own live.mp3 route.
    public_stream_url: str = field(default_factory=lambda: _env("PUBLIC_STREAM_URL"))
    db_path: str = field(default_factory=lambda: _env("DB_PATH", "/data/history.db"))

    # Optional Sonos output. Disabled by default so existing installations do
    # not perform SSDP discovery or expose speaker controls.
    sonos_enabled: bool = field(default_factory=lambda: _env_bool("SONOS_ENABLED"))
    sonos_stream_url: str = field(
        default_factory=lambda: _env("SONOS_STREAM_URL").strip()
    )
    sonos_discovery_timeout: int = field(
        default_factory=lambda: _env_int("SONOS_DISCOVERY_TIMEOUT", 3)
    )

    # Host-loopback port for the Liquidsoap input-gain control socket.
    input_gain_control_port: int = field(
        default_factory=lambda: _env_int("INPUT_GAIN_CONTROL_PORT", 12345)
    )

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
    recognition_timeout: float = field(
        default_factory=lambda: _env_float("RECOGNITION_TIMEOUT_SECONDS", 15.0)
    )
    resume_window_seconds: float = field(
        default_factory=lambda: _env_float("RESUME_WINDOW_SECONDS", 300.0)
    )

    @property
    def icecast_metadata_url(self) -> str:
        return f"{self.icecast_url.rstrip('/')}/admin/metadata"

    @property
    def lastfm_enabled(self) -> bool:
        return all(
            [self.lastfm_api_key, self.lastfm_api_secret, self.lastfm_session_key]
        )
