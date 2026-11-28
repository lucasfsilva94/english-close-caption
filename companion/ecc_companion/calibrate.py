"""Find where the player's clock sits on the playlist's timeline.

The player's video.currentTime and the HLS playlist's own timeline usually
agree, but not always (start offsets, trimmed intros, a different rendition).
We compare the *sound*: a recent stretch of the tab audio (whose video time we
know) is matched against the playlist audio around the same spot, using
loudness envelopes and normalised cross-correlation.

    playlist_time = video_time + offset
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

SR = 16000
HOP = 320  # 20 ms frames
FRAME_S = HOP / SR


@dataclass
class Match:
    offset: float  # playlist_time - video_time
    score: float  # Pearson correlation at the peak (0..1)
    margin: float  # how much better than the best other candidate

    @property
    def strong(self) -> bool:
        return self.score >= 0.75 and self.margin >= 0.2

    @property
    def usable(self) -> bool:
        return self.score >= 0.55 and self.margin >= 0.1


def envelope(audio: np.ndarray) -> np.ndarray:
    frames = len(audio) // HOP
    if frames == 0:
        return np.zeros(0, np.float32)
    power = np.mean(audio[: frames * HOP].reshape(frames, HOP).astype(np.float64) ** 2, axis=1)
    return np.log(power + 1e-7)


def has_detail(audio: np.ndarray) -> bool:
    """A chunk of silence (or a flat drone) can't be matched reliably."""
    env = envelope(audio)
    return len(env) > 50 and float(np.std(env)) > 1.0


def find_offset(live: np.ndarray, live_video_start: float, ref: np.ndarray, ref_playlist_start: float) -> Match | None:
    """`live` starts at video time `live_video_start`; `ref` (longer) starts at
    playlist time `ref_playlist_start`."""
    a = envelope(live)
    b = envelope(ref)
    n = len(a)
    if n < 50 or len(b) <= n:
        return None
    std_a = a.std()
    if std_a < 1e-6:
        return None
    az = (a - a.mean()) / std_a
    # Sliding mean/std of b over windows of n frames.
    c1 = np.concatenate([[0.0], np.cumsum(b)])
    c2 = np.concatenate([[0.0], np.cumsum(b * b)])
    mean = (c1[n:] - c1[:-n]) / n
    var = np.maximum((c2[n:] - c2[:-n]) / n - mean**2, 1e-9)
    dot = np.correlate(b, az, mode="valid")  # sum_k b[i+k] * az[k]
    score = dot / (n * np.sqrt(var))

    k = int(np.argmax(score))
    peak = float(score[k])
    guard = int(0.5 / FRAME_S)
    others = np.concatenate([score[: max(0, k - guard)], score[k + guard + 1 :]])
    second = float(others.max()) if len(others) else -1.0

    # Sub-frame peak position (parabola through the three samples).
    frac = 0.0
    if 0 < k < len(score) - 1:
        y0, y1, y2 = score[k - 1], score[k], score[k + 1]
        denom = y0 - 2 * y1 + y2
        if abs(denom) > 1e-9:
            frac = float(np.clip(0.5 * (y0 - y2) / denom, -0.5, 0.5))
    playlist_at_live_start = ref_playlist_start + (k + frac) * FRAME_S
    return Match(offset=playlist_at_live_start - live_video_start, score=peak, margin=peak - second)
