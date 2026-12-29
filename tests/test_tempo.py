"""Tempo and phase from onsets (the stand-in for Music Assistant's beats without Smart Fades)."""

from __future__ import annotations

import random

import pytest

from custom_components.music_light_sync.tempo import OnsetTempo

FRAME = 66_667  # onsets are detected per visualizer frame (15 frames/s)


def _detected(ts: float) -> int:
    return int(-(-ts // FRAME) * FRAME)


def _song(bpm: float, seed: int, miss: float = 0.15, offbeats: float = 0.6) -> list[tuple[int, int]]:
    """Kicks on the beat (some missed), weaker off-beat hits, snapped to visualizer frames."""
    rng = random.Random(seed)
    period = 60e6 / bpm
    onsets = set()
    for i in range(int(10e6 / period)):
        beat = 1_000_000 + i * period
        if rng.random() > miss:
            onsets.add((_detected(beat + rng.randint(-10_000, 10_000)), rng.randint(100, 220)))
        if rng.random() < offbeats:
            onsets.add((_detected(beat + period / 2), rng.randint(15, 70)))
    return sorted(onsets)


def _estimate(onsets: list[tuple[int, int]]) -> tuple[int, int] | None:
    tempo = OnsetTempo()
    for ts, strength in onsets:
        tempo.add(ts, strength)
    return tempo.estimate(11_000_000)


@pytest.mark.parametrize("bpm", [85, 100, 128, 150, 165])
def test_tempo_and_phase_from_irregular_onsets(bpm: int) -> None:
    period = 60e6 / bpm
    locked = 0
    for seed in range(10):
        estimate = _estimate(_song(bpm, seed))
        if estimate is None:
            continue
        found, anchor = estimate
        assert abs(60e6 / found - bpm) / bpm < 0.015  # not half or double time
        offset = (anchor - 1_000_000) % period
        # On the kicks, not the off-beats half a beat away. Onsets are only seen once
        # per visualizer frame, up to 67 ms late, so the kicks as detected are the reference.
        assert min(offset, period - offset) < 0.25 * period
        locked += 1
    assert locked >= 9


def test_no_tempo_from_random_onsets() -> None:
    locked = 0
    for seed in range(20):
        rng = random.Random(seed)
        onsets, ts = [], 1_000_000
        while ts < 11_000_000:
            ts += rng.randint(90_000, 900_000)
            onsets.append((_detected(ts), rng.randint(10, 200)))
        locked += _estimate(onsets) is not None
    assert locked <= 4  # speech or beatless music rarely passes for a beat


def test_too_few_onsets_give_no_tempo() -> None:
    assert _estimate([(1_000_000 + i * 500_000, 200) for i in range(5)]) is None
