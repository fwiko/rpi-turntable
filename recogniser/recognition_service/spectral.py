"""Local FFT analysis for the turntable recogniser.

Two compact representations are produced for every 12-second snippet:

* a *band fingerprint* -- 16 log-spaced band energies per frame (log dB, mean
  removed per frame) used to spot discontinuities between consecutive snippets;
* *landmark hashes* -- peaks from a finer log-frequency spectrogram paired in
  time, used to match a snippet against fingerprints from earlier, confirmed
  plays of the same recording (robust to surface noise and gain differences).

Everything is local: numpy is the only dependency beyond the standard library.
"""

from __future__ import annotations

import math
import wave
import zlib
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

import numpy as np

# ---- band fingerprint (song change detection) -----------------------------
FRAME_SIZE = 4096
BAND_HOP = 4096
BAND_COUNT = 16
BAND_F_MIN = 50.0
BAND_F_MAX = 16000.0
BAND_QUANT_SCALE = 1.0  # int8 units per dB
EDGE_SECONDS = 1.0
EDGE_FRAME_SECONDS = 2.0  # window used when looking for a jump inside a snippet
EDGE_FRAME_STRIDE = 0.5
MIN_SECONDS = 2.0

DEFAULT_CHANGE_THRESHOLD = 3.0  # dB RMS on the 1-second boundary edge
DEFAULT_STD_THRESHOLD = 3.5     # dB RMS between dynamic (std) profiles
DEFAULT_INTERNAL_THRESHOLD = 10.0  # dB RMS jump inside a single snippet

# ---- landmark hashes (local reference matching) ---------------------------
HASH_HOP = 1024
HASH_F_MIN = 100.0
HASH_F_MAX = 8000.0
HASH_OCT = 48  # log-frequency bins per octave
HASH_PEAK_RADIUS_T = 3
HASH_PEAK_RADIUS_F = 4
HASH_PEAK_RELATIVE = 1.8
HASH_PEAKS_PER_SECOND = 25
HASH_TARGET_FRAMES = 40  # max time delta between paired peaks (~0.93 s)
HASH_TARGET_FREQ = 24    # max log-frequency distance between paired peaks
HASH_MAX_PAIRS = 4

# Packed hash layout: f1 (9 bits) | f2 (9 bits) | dt (6 bits)
_HASH_TIME_BITS = 6
_HASH_FREQ_BITS = 9
_HASH_SHIFT_F2 = _HASH_TIME_BITS
_HASH_SHIFT_F1 = _HASH_TIME_BITS + _HASH_FREQ_BITS
_MAX_HASH_FREQ = (1 << _HASH_FREQ_BITS) - 1
_MAX_HASH_DT = (1 << _HASH_TIME_BITS) - 1


def band_centers_hz() -> List[float]:
    """Geometric centre frequency of each stored log band."""
    edges = np.geomspace(BAND_F_MIN, BAND_F_MAX, BAND_COUNT + 1)
    return [round(float(math.sqrt(edges[i] * edges[i + 1])), 1) for i in range(BAND_COUNT)]


@dataclass
class Analysis:
    """Result of analysing one audio snippet."""

    duration: float
    sample_rate: int
    bands: np.ndarray          # (frames, BAND_COUNT) float32, centred log dB
    hash_keys: np.ndarray      # (n,) uint32 packed landmark hashes
    hash_times: np.ndarray     # (n,) uint16 frame index for each hash
    hash_index: Dict[int, List[int]] = field(init=False, repr=False)

    def __post_init__(self):
        self.hash_index = build_hash_index(self.hash_keys, self.hash_times)

    @property
    def frames(self) -> int:
        return int(self.bands.shape[0])

    @property
    def band_count(self) -> int:
        return int(self.bands.shape[1])

    @property
    def mean_profile(self) -> np.ndarray:
        return self.bands.mean(axis=0)

    @property
    def std_profile(self) -> np.ndarray:
        return self.bands.std(axis=0)

    @property
    def hash_total(self) -> int:
        return int(len(self.hash_keys))


def _rms(values: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(values))))


def _read_wav(path: str) -> Optional[Tuple[np.ndarray, int]]:
    try:
        with wave.open(path, "rb") as wf:
            sample_rate = wf.getframerate()
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            frame_count = wf.getnframes()
            if width != 2 or sample_rate <= 0 or frame_count <= 0:
                return None
            raw = wf.readframes(frame_count)
    except Exception:
        return None

    if len(raw) != frame_count * channels * width:
        return None

    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if len(samples) < max(int(MIN_SECONDS * sample_rate), FRAME_SIZE):
        return None
    return samples, sample_rate


def _frames_for_hop(samples: np.ndarray, hop: int) -> np.ndarray:
    count = 1 + (len(samples) - FRAME_SIZE) // hop
    if count <= 0:
        return np.empty((0, FRAME_SIZE), dtype=np.float32)
    view = np.lib.stride_tricks.sliding_window_view(samples, FRAME_SIZE)
    return view[::hop][:count]


@lru_cache(maxsize=8)
def _band_masks(sample_rate: int) -> Tuple[np.ndarray, ...]:
    freqs = np.fft.rfftfreq(FRAME_SIZE, 1.0 / sample_rate)
    edges = np.geomspace(BAND_F_MIN, BAND_F_MAX, BAND_COUNT + 1)
    masks = []
    for i in range(BAND_COUNT):
        mask = (freqs >= edges[i]) & (freqs < edges[i + 1])
        if not mask.any():
            mask = np.zeros_like(freqs, dtype=bool)
            mask[int(np.argmin(np.abs(freqs - edges[i])))] = True
        masks.append(mask)
    return tuple(masks)


@lru_cache(maxsize=8)
def _hash_groups(sample_rate: int) -> Tuple[np.ndarray, ...]:
    freqs = np.fft.rfftfreq(FRAME_SIZE, 1.0 / sample_rate)
    valid = (freqs >= HASH_F_MIN) & (freqs <= HASH_F_MAX)
    bin_count = int(HASH_OCT * math.log2(HASH_F_MAX / HASH_F_MIN))
    assignments = np.full(len(freqs), -1, dtype=np.int32)
    assignments[valid] = np.clip(
        np.floor(HASH_OCT * np.log2(freqs[valid] / HASH_F_MIN)).astype(np.int32),
        0,
        bin_count - 1,
    )
    groups = []
    for i in range(bin_count):
        groups.append(np.where(assignments == i)[0])
    return tuple(groups)


@lru_cache(maxsize=8)
def _window(sample_rate: int) -> np.ndarray:
    del sample_rate
    return np.hanning(FRAME_SIZE).astype(np.float32)


def _band_fingerprint(samples: np.ndarray, sample_rate: int) -> np.ndarray:
    frames = _frames_for_hop(samples, BAND_HOP)
    window = _window(sample_rate)
    spectrum = np.abs(np.fft.rfft(frames * window, axis=1)) ** 2
    masks = _band_masks(sample_rate)
    bands = np.stack(
        [spectrum[:, mask].mean(axis=1) for mask in masks], axis=1
    )
    db = 10.0 * np.log10(bands + 1e-9)
    db -= db.mean(axis=1, keepdims=True)
    return db.astype(np.float32)


def _hash_spectrogram(samples: np.ndarray, sample_rate: int) -> np.ndarray:
    frames = _frames_for_hop(samples, HASH_HOP)
    window = _window(sample_rate)
    spectrum = np.abs(np.fft.rfft(frames * window, axis=1))
    groups = _hash_groups(sample_rate)
    logspec = np.empty((frames.shape[0], len(groups)), dtype=np.float32)
    for i, group in enumerate(groups):
        if len(group):
            logspec[:, i] = spectrum[:, group].max(axis=1)
        else:
            logspec[:, i] = 0.0
    return np.log1p(logspec * 10.0)


def _peaks(logspec: np.ndarray, sample_rate: int) -> List[Tuple[int, int]]:
    """Pick stable 2D local maxima, capped per 250 ms bucket."""
    height, width = logspec.shape
    rt, rf = HASH_PEAK_RADIUS_T, HASH_PEAK_RADIUS_F
    if height <= 2 * rt or width <= 2 * rf:
        return []
    padded = np.pad(logspec, ((rt, rt), (rf, rf)), mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(
        padded, (2 * rt + 1, 2 * rf + 1)
    )
    local_max = windows.max(axis=(2, 3))
    local_mean = windows.mean(axis=(2, 3))
    mask = (logspec >= local_max) & (logspec > local_mean * HASH_PEAK_RELATIVE)
    ts, fs = np.where(mask)
    keep = (ts >= rt) & (ts < height - rt) & (fs >= rf) & (fs < width - rf)
    ts, fs = ts[keep], fs[keep]
    if len(ts) == 0:
        return []
    values = logspec[ts, fs]
    order = np.argsort(-values)
    bucket_limit = max(1, int(round(HASH_PEAKS_PER_SECOND / 4)))
    buckets: Dict[int, int] = defaultdict(int)
    peaks: List[Tuple[int, int]] = []
    for idx in order:
        t, f = int(ts[idx]), int(fs[idx])
        bucket = int(t * HASH_HOP * 4 / sample_rate)
        if buckets[bucket] >= bucket_limit:
            continue
        buckets[bucket] += 1
        peaks.append((t, f))
    peaks.sort()
    return peaks


def _hash_occurrences(
    logspec: np.ndarray, sample_rate: int
) -> Tuple[np.ndarray, np.ndarray]:
    peaks = _peaks(logspec, sample_rate)
    by_time: Dict[int, List[int]] = defaultdict(list)
    for t, f in peaks:
        by_time[t].append(f)

    keys: List[int] = []
    times: List[int] = []
    for t, f1 in peaks:
        pairs = 0
        for dt in range(1, HASH_TARGET_FRAMES + 1):
            candidates = by_time.get(t + dt)
            if not candidates:
                continue
            for f2 in candidates:
                if abs(f2 - f1) <= HASH_TARGET_FREQ:
                    if f1 > _MAX_HASH_FREQ or f2 > _MAX_HASH_FREQ:
                        continue
                    key = (
                        (f1 << _HASH_SHIFT_F1)
                        | (f2 << _HASH_SHIFT_F2)
                        | dt
                    )
                    keys.append(key)
                    times.append(t)
                    pairs += 1
                    if pairs >= HASH_MAX_PAIRS:
                        break
            if pairs >= HASH_MAX_PAIRS:
                break

    if not keys:
        return np.empty(0, dtype=np.uint32), np.empty(0, dtype=np.uint16)

    key_array = np.asarray(keys, dtype=np.uint32)
    time_array = np.asarray(times, dtype=np.uint16)
    order = np.lexsort((time_array, key_array))
    return key_array[order], time_array[order]


def analyse(path: str) -> Optional[Analysis]:
    """Return the local FFT analysis for a WAV snippet, or None."""
    loaded = _read_wav(path)
    if loaded is None:
        return None
    samples, sample_rate = loaded
    try:
        bands = _band_fingerprint(samples, sample_rate)
        logspec = _hash_spectrogram(samples, sample_rate)
        keys, times = _hash_occurrences(logspec, sample_rate)
    except Exception:
        return None
    duration = len(samples) / float(sample_rate)
    return Analysis(
        duration=duration,
        sample_rate=sample_rate,
        bands=bands,
        hash_keys=keys,
        hash_times=times,
    )


# ---- persistence helpers --------------------------------------------------


def encode_bands(bands: np.ndarray) -> bytes:
    quantised = np.clip(
        np.rint(bands * BAND_QUANT_SCALE), -127, 127
    ).astype(np.int8)
    return zlib.compress(quantised.tobytes(), 6)


def decode_bands(blob: bytes, frames: int, band_count: int) -> np.ndarray:
    if frames <= 0 or band_count <= 0:
        return np.empty((max(frames, 0), max(band_count, 0)), dtype=np.float32)
    raw = zlib.decompress(blob)
    values = np.frombuffer(raw, dtype=np.int8, count=frames * band_count)
    return (values.astype(np.float32) / BAND_QUANT_SCALE).reshape(
        frames, band_count
    )


def encode_hashes(keys: np.ndarray, times: np.ndarray) -> bytes:
    keys = np.asarray(keys, dtype="<u4")
    times = np.asarray(times, dtype="<u2")
    if len(keys) != len(times):
        raise ValueError("hash keys and times must have equal length")
    raw = keys.tobytes() + times.tobytes()
    return zlib.compress(raw, 6)


def decode_hashes(blob: bytes) -> Tuple[np.ndarray, np.ndarray]:
    raw = zlib.decompress(blob)
    if len(raw) % 6:
        raise ValueError("corrupt hash data")
    count = len(raw) // 6
    keys = np.frombuffer(raw, dtype="<u4", count=count, offset=0).copy()
    times = np.frombuffer(raw, dtype="<u2", count=count, offset=4 * count).copy()
    return keys, times


def build_hash_index(keys: np.ndarray, times: np.ndarray) -> Dict[int, List[int]]:
    index: Dict[int, List[int]] = defaultdict(list)
    for key, time_frame in zip(keys.tolist(), times.tolist()):
        index[int(key)].append(int(time_frame))
    return dict(index)


# ---- comparison helpers ----------------------------------------------------


def hash_match_score(
    query_index: Dict[int, List[int]],
    reference_index: Dict[int, List[int]],
) -> Tuple[float, int]:
    """Best fraction of query/reference hashes agreeing on one time offset."""
    if not query_index or not reference_index:
        return 0.0, 0
    query_total = sum(len(v) for v in query_index.values())
    reference_total = sum(len(v) for v in reference_index.values())
    # Iterate the smaller mapping; time offsets are negated when swapped but
    # only their consistency matters.
    if len(query_index) > len(reference_index):
        query_index, reference_index = reference_index, query_index
    offsets: Dict[int, int] = defaultdict(int)
    for key, query_times in query_index.items():
        reference_times = reference_index.get(key)
        if not reference_times:
            continue
        for qt in query_times:
            for rt in reference_times:
                offsets[rt - qt] += 1
    if not offsets:
        return 0.0, 0
    matches = max(offsets.values())
    return matches / float(min(query_total, reference_total)), matches


@dataclass
class BoundaryMetrics:
    edge_db: float
    std_db: float
    internal_db: float
    score: float
    boundary: bool
    split_fraction: float = 0.0  # position (0..1) of an internal jump

    def to_dict(self) -> dict:
        return {
            "edge_db": round(self.edge_db, 3),
            "std_db": round(self.std_db, 3),
            "internal_db": round(self.internal_db, 3),
            "score": round(self.score, 3),
            "boundary": self.boundary,
            "split_fraction": round(self.split_fraction, 3),
        }


def _frames_per_second(analysis: Analysis) -> float:
    return analysis.frames / max(analysis.duration, 1e-6)


def internal_step(
    bands: np.ndarray,
    frames_per_second: float,
    window_seconds: float = EDGE_FRAME_SECONDS,
    stride_seconds: float = EDGE_FRAME_STRIDE,
) -> Tuple[float, float]:
    """Largest band-profile jump inside a snippet and where it happens.

    Returns ``(jump_db, fraction)`` where ``fraction`` is 0..1 through the
    snippet. ``(0.0, 0.0)`` is returned when the snippet is too short.
    """
    window = max(1, int(round(window_seconds * frames_per_second)))
    stride = max(1, int(round(stride_seconds * frames_per_second)))
    if len(bands) < 2 * window + 1:
        return 0.0, 0.0
    best = 0.0
    best_fraction = 0.0
    total = max(1, len(bands))
    for split in range(window, len(bands) - window + 1, stride):
        left = bands[split - window:split].mean(axis=0)
        right = bands[split:split + window].mean(axis=0)
        jump = _rms(left - right)
        if jump > best:
            best = jump
            best_fraction = split / float(total)
    return best, best_fraction


def boundary_metrics(
    previous: Analysis,
    current: Analysis,
    edge_threshold: float = DEFAULT_CHANGE_THRESHOLD,
    std_threshold: float = DEFAULT_STD_THRESHOLD,
    internal_threshold: float = DEFAULT_INTERNAL_THRESHOLD,
) -> BoundaryMetrics:
    fps_prev = _frames_per_second(previous)
    fps_cur = _frames_per_second(current)
    edge_prev = max(1, int(round(EDGE_SECONDS * fps_prev)))
    edge_cur = max(1, int(round(EDGE_SECONDS * fps_cur)))
    edge_db = _rms(
        previous.bands[-edge_prev:].mean(axis=0)
        - current.bands[:edge_cur].mean(axis=0)
    )
    std_db = _rms(previous.std_profile - current.std_profile)
    internal_db, internal_fraction = internal_step(current.bands, fps_cur)
    edge_term = edge_db / max(edge_threshold, 1e-6)
    std_term = std_db / max(std_threshold, 1e-6)
    internal_term = internal_db / max(internal_threshold, 1e-6)
    score = max(edge_term, std_term, internal_term)
    boundary = score >= 1.0
    # Only use the internal position when that is what actually triggered the
    # change; an edge jump means the boundary is at the start of this snippet.
    split_fraction = (
        internal_fraction
        if boundary
        and internal_term >= 1.0
        and internal_term >= 0.8 * score
        else 0.0
    )
    return BoundaryMetrics(
        edge_db=float(edge_db),
        std_db=float(std_db),
        internal_db=float(internal_db),
        score=float(score),
        boundary=boundary,
        split_fraction=float(split_fraction),
    )
