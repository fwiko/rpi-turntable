import wave

import numpy as np


def write_wav(path, samples, sample_rate=44100):
    clipped = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wf.writeframes(pcm.tobytes())
    return str(path)


def make_song(path, seconds=12.0, base=110.0, sample_rate=44100):
    """A deterministic, tone-based 'song' good enough for FFT tests.

    Songs with different base frequencies live in different spectral bands, so
    boundary detection and landmark hashes both see them as distinct, while
    the rhythmic amplitude envelope gives the hashes a time structure.
    """
    t = np.arange(int(seconds * sample_rate), dtype=np.float32) / sample_rate
    wave_ = np.zeros_like(t)
    for harmonic, amplitude in enumerate((1.0, 0.55, 0.3, 0.2, 0.12), start=1):
        wave_ += amplitude * np.sin(2 * np.pi * base * harmonic * t + harmonic * 0.7)
    envelope = 0.78 + 0.22 * (np.sin(2 * np.pi * 1.7 * t) > 0)
    envelope *= 0.9 + 0.1 * np.sin(2 * np.pi * 0.37 * t) ** 2
    subjects = wave_ * envelope
    peak = float(np.max(np.abs(subjects))) or 1.0
    return write_wav(path, 0.6 * subjects / peak, sample_rate)


def slice_wav(source, destination, start_seconds=0.0, seconds=12.0):
    with wave.open(str(source), "rb") as wf:
        params = wf.getparams()
        sample_rate = wf.getframerate()
        start = int(start_seconds * sample_rate)
        count = int(seconds * sample_rate)
        wf.setpos(start)
        frames = wf.readframes(count)
    with wave.open(str(destination), "wb") as out:
        out.setparams(params)
        out.writeframes(frames)
    return str(destination)
