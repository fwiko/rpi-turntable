import time
from dataclasses import dataclass
from typing import Optional

from .track import Track


@dataclass
class State:
    current_track: Optional[Track] = None
    start_time: Optional[float] = None
    scrobbled: bool = False
    play_id: Optional[int] = None  # history row for current_track
    scrobble_failures: int = 0
    scrobble_retry_at: float = 0.0

    silent_count: int = 0
    last_detected: Optional[Track] = None
    detect_count: int = 0

    # Diagnostics surfaced on the dashboard
    status: str = "starting"  # starting | silent | listening | playing
    last_rms: Optional[int] = None
    last_peak: Optional[int] = None
    input_gain_linear: float = 1.0
    last_check_at: Optional[float] = None
    last_match_at: Optional[float] = None

    def reset_detection(self):
        self.last_detected = None
        self.detect_count = 0

    def reset(self):
        self.current_track = None
        self.start_time = None
        self.scrobbled = False
        self.play_id = None
        self.scrobble_failures = 0
        self.scrobble_retry_at = 0.0
        self.reset_detection()

    def get_play_time(self) -> float:
        if self.start_time is None:
            return 0

        return time.time() - self.start_time
