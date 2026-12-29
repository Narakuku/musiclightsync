"""Tempo and beat phase from onsets, for when Music Assistant sends no beats.

Music Assistant's beat tracker runs with Smart Fades' audio analysis. Without
it the visualizer still sends onsets (``peak`` events: sudden energy jumps,
strength 0-255), but onsets are irregular: off-beat hits, missed kicks, and
only as fine as the visualizer frame rate. This turns them into a steady beat
grid, the way a lighting operator taps along:

* tempo: a histogram of the intervals between recent onsets (all pairs, so a
  missed beat still counts at twice the period), scored at each candidate
  beat period and its multiples, with a broad preference for ~120 BPM that
  settles double/half-time ambiguity;
* phase: the grid offset that the strong recent onsets line up with best;
* refinement: a least-squares line through the onsets near the grid, which
  pins the period to well under a millisecond;
* confidence: most of the onset strength must fall on that grid. Random
  onsets (speech, beatless ambient music) land on it by chance only.

Pure Python; times are in microseconds and passed in.
"""

from __future__ import annotations

import math
from collections import deque

WINDOW_US = 8_000_000  # onsets considered for the tempo
PHASE_WINDOW_US = 4_000_000  # onsets considered for the phase (recent: follows drift)
MIN_ONSETS = 8
MIN_PERIOD_US = 300_000  # 200 BPM
MAX_PERIOD_US = 1_000_000  # 60 BPM
PERIOD_STEP_US = 5_000
BIN_US = 10_000
# Onsets come in visualizer frames (66 ms at 15 frames/s), so an interval is only
# known to within about +-33 ms: each candidate collects the intervals near it.
KERNEL_SIGMA_US = 25_000
KERNEL_REACH = 3 * KERNEL_SIGMA_US // BIN_US
MAX_IOI_US = 3 * MAX_PERIOD_US
PRIOR_CENTER_US = 500_000  # 120 BPM
PRIOR_WIDTH_OCTAVES = 1.0
ON_GRID_TOLERANCE = 0.12  # of a beat: an onset this close to a grid beat is on the grid
MIN_ON_GRID = 0.65  # share of the onset strength on the grid for a confident tempo
PHASE_STEPS = 24
KEEP = 256


class OnsetTempo:
    """Estimates beat period and phase from onset events."""

    def __init__(self) -> None:
        self._onsets: deque[tuple[int, int]] = deque(maxlen=KEEP)

    def reset(self) -> None:
        self._onsets.clear()

    def add(self, ts_us: int, strength: int) -> None:
        if self._onsets and ts_us <= self._onsets[-1][0]:
            return
        self._onsets.append((ts_us, max(1, strength)))

    def strengths(self, until_us: int) -> list[int]:
        """Strengths of the onsets in the tempo window ending at ``until_us``."""
        return [s for t, s in self._onsets if until_us - WINDOW_US <= t <= until_us]

    def estimate(self, until_us: int) -> tuple[int, int] | None:
        """(beat period, a beat time) from the onsets up to ``until_us``; None if there is no clear pulse."""
        onsets = [(t, s / 255) for t, s in self._onsets if until_us - WINDOW_US <= t <= until_us]
        if len(onsets) < MIN_ONSETS:
            return None
        period = self._period(onsets)
        if period is None:
            return None
        recent = [(t, w) for t, w in onsets if t >= until_us - PHASE_WINDOW_US] or onsets
        # The histogram may settle on half time (a kick every other beat looks the same);
        # then only half the onsets are on its grid, and the double tempo is the one.
        candidates = [period] + ([period // 2] if period // 2 >= MIN_PERIOD_US else [])
        for candidate in candidates:
            if (grid := self._grid(onsets, recent, candidate)) is not None:
                return grid
        return None

    def _grid(
        self, onsets: list[tuple[int, float]], recent: list[tuple[int, float]], period: int
    ) -> tuple[int, int] | None:
        anchor = self._phase(recent, period)
        for _ in range(2):
            fitted = self._fit(onsets, period, anchor)
            if fitted is None:
                return None
            period, anchor = fitted
        if self.on_grid(onsets, period, anchor) < MIN_ON_GRID:
            return None
        # The fit is most exact mid-window; the grid continues from the newest onsets.
        return period, self._phase(recent, period)

    @staticmethod
    def _fit(onsets: list[tuple[int, float]], period: int, anchor: int) -> tuple[int, int] | None:
        """Weighted least squares of onset time against beat number, for the onsets near the grid."""
        points = []
        for t, w in onsets:
            n = round((t - anchor) / period)
            if abs(t - anchor - n * period) < 0.2 * period:
                points.append((n, t, w))
        total = sum(w for _, _, w in points)
        if len(points) < MIN_ONSETS // 2 or total <= 0:
            return None
        mean_n = sum(n * w for n, _, w in points) / total
        mean_t = sum(t * w for _, t, w in points) / total
        var = sum(w * (n - mean_n) ** 2 for n, _, w in points)
        if var <= 0:
            return None
        slope = sum(w * (n - mean_n) * (t - mean_t) for n, t, w in points) / var
        if not 0.95 * period <= slope <= 1.05 * period:
            return None  # the fit wandered off: not one steady tempo
        return round(slope), round(mean_t - slope * mean_n)

    @staticmethod
    def on_grid(onsets: list[tuple[int, float]], period: int, anchor: int) -> float:
        """Share of the onset strength within ON_GRID_TOLERANCE of a grid beat."""
        total = hit = 0.0
        for t, w in onsets:
            d = (t - anchor) % period
            total += w
            if min(d, period - d) < ON_GRID_TOLERANCE * period:
                hit += w
        return hit / total if total else 0.0

    @staticmethod
    def _period(onsets: list[tuple[int, float]]) -> int | None:
        bins = MAX_IOI_US // BIN_US + 2
        hist = [0.0] * bins
        for i, (t1, w1) in enumerate(onsets):
            for t2, w2 in onsets[i + 1 :]:
                gap = t2 - t1
                if gap > MAX_IOI_US:
                    break
                hist[round(gap / BIN_US)] += w1 * w2
        scores: list[tuple[float, int]] = []
        for period in range(MIN_PERIOD_US, MAX_PERIOD_US + 1, PERIOD_STEP_US):
            score = 0.0
            for k in (1, 2, 3):
                center = k * period
                base = round(center / BIN_US)
                for index in range(max(1, base - KERNEL_REACH), min(bins, base + KERNEL_REACH + 1)):
                    if hist[index]:
                        weight = math.exp(-0.5 * ((index * BIN_US - center) / KERNEL_SIGMA_US) ** 2)
                        score += hist[index] * weight / math.sqrt(k)
            prior = math.exp(-0.5 * (math.log2(period / PRIOR_CENTER_US) / PRIOR_WIDTH_OCTAVES) ** 2)
            scores.append((score * prior, period))
        best_score, best = max(scores)
        return best if best_score > 0 else None

    @staticmethod
    def _phase(onsets: list[tuple[int, float]], period: int) -> int:
        """A beat time: the grid offset the onsets fall closest to (weighted by strength)."""
        origin = onsets[-1][0]
        tolerance = 0.15 * period
        best_score, best_offset = -1.0, 0
        for step in range(PHASE_STEPS):
            offset = step * period // PHASE_STEPS
            score = 0.0
            for t, w in onsets:
                d = (t - origin - offset) % period
                d = min(d, period - d)
                if d < tolerance:
                    score += w * (1 - d / tolerance)
            if score > best_score:
                best_score, best_offset = score, offset
        # Refine between the steps: the strength-weighted mean deviation of the onsets that matched.
        shift_sum = weight_sum = 0.0
        for t, w in onsets:
            d = (t - origin - best_offset) % period
            if d > period / 2:
                d -= period
            if abs(d) < tolerance:
                shift_sum += w * d
                weight_sum += w
        if weight_sum:
            best_offset += round(shift_sum / weight_sum)
        return origin + best_offset

    @property
    def newest_us(self) -> int | None:
        return self._onsets[-1][0] if self._onsets else None
