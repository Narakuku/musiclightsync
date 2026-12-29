"""Effect engine behaviour: timing, Zigbee budget, mode semantics."""

from __future__ import annotations

import itertools
import random

from custom_components.music_light_sync.engine import (
    GROUP,
    PRIO_BEAT,
    Command,
    EffectEngine,
    EngineSettings,
    Mode,
)

BEAT = 500_000  # 120 BPM
LEAD = 80_000


def run(engine: EffectEngine, start: int, end: int, tick: int = 20_000, lead: int = LEAD) -> list[tuple[int, Command]]:
    """Step the engine like the controller does; return (send_time, command)."""
    out: list[tuple[int, Command]] = []
    now = start
    while now <= end:
        out.extend((now, cmd) for cmd in engine.step(now, lead))
        now += tick
    return out


def feed_beats(engine: EffectEngine, first: int, count: int, interval: int = BEAT, bar: int = 4) -> list[int]:
    stamps = [first + i * interval for i in range(count)]
    for i, ts in enumerate(stamps):
        engine.add_beat(ts, i % bar == 0)
    return stamps


def test_breathe_flashes_on_beats_one_and_three() -> None:
    engine = EffectEngine(EngineSettings(bulbs=5, min_level=40, max_level=254), Mode.BREATHE)
    engine.budget_per_s = 20  # 5 frames/pulse x 2 beats/s = 10 <= 0.75 x 20: pulse every beat
    engine.tracks_downbeats = True
    beats = feed_beats(engine, 1_000_000, 16)
    sent = run(engine, 0, beats[-1])
    levels = [(t, c) for t, c in sent if c.level is not None and c.target == 0]
    # One level frame per beat for bulb 0, sent `lead` before the beat.
    assert [c.effect_us for _, c in levels] == beats
    assert all(LEAD - 20_000 < c.effect_us - t <= LEAD for t, c in levels)
    for i, (_, cmd) in enumerate(levels):
        if i % 4 in (0, 2):  # beats 1 and 3: instant attack to full
            assert cmd.level > 40 and cmd.transition_ds == 0, f"beat {i} should flash"
        else:  # beats 2 and 4: release over most of the beat
            assert cmd.level == 40 and cmd.transition_ds == 4, f"beat {i} should release"
    # Colors only change on flashes.
    color_times = {c.effect_us for _, c in sent if c.rgb is not None}
    assert color_times <= {ts for i, ts in enumerate(beats) if i % 4 in (0, 2)}


def test_breathe_halves_pulse_rate_when_budget_is_tight() -> None:
    engine = EffectEngine(EngineSettings(bulbs=5), Mode.BREATHE)
    engine.budget_per_s = 12  # 10 level frames/s would exceed 75 % of 12
    engine.tracks_downbeats = True
    beats = feed_beats(engine, 1_000_000, 16)
    sent = run(engine, 0, beats[-1])
    frames = [c for _, c in sent]
    seconds = (beats[-1] - beats[0]) / 1e6
    assert len(frames) / seconds <= 0.75 * 12 + 1
    bulb0 = [c for c in frames if c.level is not None and c.target == 0]
    assert [c.effect_us for c in bulb0] == beats[::2]  # beats 1 and 3
    assert [c.transition_ds for c in bulb0[:2]] == [0, 9]  # flash, then release over 2 beats


def test_breathe_fast_tempo_pulses_per_bar_and_still_alternates() -> None:
    engine = EffectEngine(EngineSettings(bulbs=5, min_level=40), Mode.BREATHE)
    engine.budget_per_s = 7  # 5 frames x 3.3 pulses/s: divisor 4, one pulse per bar
    engine.tracks_downbeats = True
    beats = feed_beats(engine, 1_000_000, 32, interval=300_000)  # 200 BPM
    sent = run(engine, 0, beats[-1])
    bulb0 = [c for _, c in sent if c.level is not None and c.target == 0]
    assert [c.effect_us for c in bulb0] == beats[::4]
    assert [c.transition_ds == 0 for c in bulb0] == [i % 2 == 0 for i in range(len(bulb0))]


def test_stale_beats_are_skipped_not_sent_late() -> None:
    engine = EffectEngine(EngineSettings(bulbs=2), Mode.BREATHE)
    engine.budget_per_s = 20
    feed_beats(engine, 1_000_000, 4)
    # First step happens 1 s after the first beat should have fired.
    out = engine.step(2_000_000, LEAD)
    assert all(c.effect_us >= 2_000_000 + LEAD - 150_000 for c in out)


def test_bar_shift_uses_one_group_frame_per_bar_and_respects_spacing() -> None:
    settings = EngineSettings(bulbs=5, has_group=True, group_min_interval_us=2_000_000)
    engine = EffectEngine(settings, Mode.BAR)
    engine.tracks_downbeats = True
    beats = feed_beats(engine, 1_000_000, 32, interval=400_000)  # 150 BPM: bar = 1.6 s
    sent = run(engine, 0, beats[-1])
    groups = [c for _, c in sent if c.target == GROUP]
    assert groups and all(c.rgb is not None for c in groups)
    assert len([c for _, c in sent if c.target != GROUP]) == 0
    gaps = [b.effect_us - a.effect_us for a, b in itertools.pairwise(groups)]
    assert min(gaps) >= 2_000_000  # every other bar at 150 BPM
    assert len({c.rgb for c in groups[:2]}) == 2  # color actually changes


def test_bar_shift_without_group_rotates_colors_across_bulbs() -> None:
    engine = EffectEngine(EngineSettings(bulbs=3), Mode.BAR)
    engine.set_palette([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
    engine.tracks_downbeats = True
    beats = feed_beats(engine, 1_000_000, 8)
    sent = run(engine, 0, beats[-1])
    bars = {}
    for _, c in sent:
        bars.setdefault(c.effect_us, {})[c.target] = c.rgb
    first, second = (bars[ts] for ts in sorted(bars)[:2])
    assert set(first.values()) == {(255, 0, 0), (0, 255, 0), (0, 0, 255)}
    assert first[0] == second[2] or first[0] != second[0]  # palette rotated


def test_reactive_stays_within_budget_and_follows_bands() -> None:
    engine = EffectEngine(EngineSettings(bulbs=5, min_level=10, max_level=254), Mode.REACTIVE)
    engine.budget_per_s = 12
    # Bass loud, treble silent; spectrum frames every 66 ms for 6 s.
    for i in range(90):
        ts = 1_000_000 + i * 66_000
        loud = 60_000 if (i // 8) % 2 else 20_000  # bass pumps
        engine.add_spectrum(ts, [loud, loud, 30_000, 30_000, 25_000, 25_000, 10_000, 10_000, 0, 0])
    sent = run(engine, 900_000, 6_900_000)
    frames = [c for _, c in sent]
    assert len(frames) / 6.0 <= 12
    bass = [c.level for c in frames if c.target == 0]
    treble = [c.level for c in frames if c.target == 4]
    assert max(bass) > 200 and min(bass) < 150  # follows the pumping bass
    assert all(level <= 60 for level in treble)  # silent band stays dim


def run_live(
    engine: EffectEngine, start: int, end: int, peaks: list[tuple[int, int]], ahead: int = 600_000
) -> list[tuple[int, Command]]:
    """Like run(), but onsets arrive the way Music Assistant sends them: a little ahead of being heard."""
    out: list[tuple[int, Command]] = []
    pending = sorted(peaks)
    now = start
    while now <= end:
        while pending and pending[0][0] <= now + ahead:
            engine.add_peak(*pending.pop(0))
        out.extend((now, cmd) for cmd in engine.step(now, LEAD))
        now += 20_000
    return out


def _pulses(sent: list[tuple[int, Command]]) -> list[int]:
    return sorted({c.effect_us for _, c in sent if c.level is not None and c.priority == PRIO_BEAT})


def test_few_onsets_drive_pulses_when_no_beats_arrive() -> None:
    """Too few onsets for a tempo: each strong enough onset is a pulse, as before."""
    engine = EffectEngine(EngineSettings(bulbs=2), Mode.BREATHE)
    engine.budget_per_s = 20
    peaks = [(1_000_000, 200), (1_100_000, 200), (1_700_000, 200), (2_600_000, 200)]  # one too close
    sent = run_live(engine, 0, 3_000_000, peaks)
    assert _pulses(sent) == [1_000_000, 1_700_000, 2_600_000]
    assert engine.beat_source == "onsets"


def test_weak_onsets_still_pulse_relative_to_the_track() -> None:
    """Quiet, smooth music: strength is judged against the track's own onsets, not a fixed bar."""
    engine = EffectEngine(EngineSettings(bulbs=2), Mode.BREATHE)
    engine.budget_per_s = 20
    peaks = [(1_000_000, 30), (1_200_000, 5), (1_900_000, 35), (2_100_000, 4), (2_700_000, 32), (2_900_000, 6)]
    sent = run_live(engine, 0, 3_200_000, peaks)
    assert _pulses(sent) == [1_000_000, 1_900_000, 2_700_000]


def test_onsets_settle_into_a_steady_beat_grid() -> None:
    """Without beats, regular onsets with misses, off-beats and frame jitter become an even grid."""
    engine = EffectEngine(EngineSettings(bulbs=2), Mode.BREATHE)
    engine.budget_per_s = 20
    period = 468_750  # 128 BPM
    frame = 66_667  # onsets are detected per visualizer frame (15 frames/s)
    rng = random.Random(7)

    def detected(ts: int) -> int:
        return -(-(ts + rng.randint(-10_000, 10_000)) // frame) * frame

    peaks = []
    for i in range(40):
        if i % 7 != 3:  # the detector misses some kicks
            peaks.append((detected(1_000_000 + i * period), rng.randint(120, 200)))
        if i % 2:
            peaks.append((detected(1_000_000 + i * period + period // 2), rng.randint(20, 60)))  # off-beat hi-hat
    sent = run_live(engine, 0, 20_000_000, peaks)
    assert engine.beat_source == "tempo"
    assert abs(engine.bpm - 128) < 2
    late = [p for p in _pulses(sent) if p > 8_000_000]
    gaps = [b - a for a, b in itertools.pairwise(late)]
    # Even spacing (beat or a whole number of beats with Breathe's divisor), no jitter or misses copied.
    assert all(abs(g / period - round(g / period)) < 0.06 for g in gaps)
    # On the kicks, not the hi-hats.
    assert all(abs(((p - 1_000_000 + period / 2) % period) - period / 2) < 70_000 for p in late)


def _steady(first: int, last: int, period: int = 500_000) -> list[tuple[int, int]]:
    """Kicks every beat with weaker off-beats: easy to lock onto."""
    peaks = []
    ts = first
    while ts < last:
        peaks += [(ts, 180), (ts + period // 2, 40)]
        ts += period
    return peaks


def _loudness(engine: EffectEngine, first: int, last: int, db: float) -> None:
    for ts in range(first, last, 66_667):
        engine.add_loudness(ts, round((db + 60) * 65535 / 60))


def test_grid_keeps_time_through_a_passage_without_clear_onsets() -> None:
    """A sustained chorus or breakdown (few transients, music still loud) must not drop to ambient."""
    engine = EffectEngine(EngineSettings(bulbs=2), Mode.BREATHE)
    engine.budget_per_s = 20
    _loudness(engine, 0, 30_000_000, -12)
    peaks = _steady(500_000, 10_000_000) + [(14_000_000, 90), (19_000_000, 60)] + _steady(24_000_000, 30_000_000)
    sent = run_live(engine, 0, 30_000_000, peaks)
    ambient = [c for t, c in sent if t > 9_000_000 and c.transition_ds == 80]
    assert not ambient
    held = [p for p in _pulses(sent) if 11_000_000 < p < 23_000_000]
    assert held and all(abs((p - 500_000) % 500_000) < 1_000 or (p - 500_000) % 500_000 > 499_000 for p in held)
    assert engine.beat_source == "tempo"


def test_grid_stops_on_silence() -> None:
    engine = EffectEngine(EngineSettings(bulbs=2), Mode.BREATHE)
    engine.budget_per_s = 20
    _loudness(engine, 0, 10_000_000, -12)
    _loudness(engine, 10_000_000, 20_000_000, -70)
    sent = run_live(engine, 0, 20_000_000, _steady(500_000, 10_000_000))
    assert not [p for p in _pulses(sent) if p > 15_000_000]
    assert engine.beat_source == "none"


def test_music_assistants_beats_take_over_from_the_grid() -> None:
    engine = EffectEngine(EngineSettings(bulbs=2), Mode.BREATHE)
    engine.budget_per_s = 20
    peaks = [(500_000 + i * 600_000, 150) for i in range(30)]
    run_live(engine, 0, 8_000_000, peaks)
    assert engine.beat_source == "tempo"
    feed_beats(engine, 8_500_000, 16, interval=480_000)
    sent = run_live(engine, 8_020_000, 15_000_000, [])
    assert engine.beat_source == "beats"
    assert _pulses(sent)[0] >= 8_500_000  # no grid beat in between
    assert set(_pulses(sent)) <= {8_500_000 + i * 480_000 for i in range(16)}


def test_ambient_is_gentle_and_cycles_palette() -> None:
    settings = EngineSettings(bulbs=5, ambient_period_us=10_000_000)
    engine = EffectEngine(settings, Mode.AMBIENT)
    engine.set_palette([(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (255, 0, 255)])
    sent = run(engine, 0, 30_000_000)
    assert len(sent) / 30 <= 1.5
    colors = [c for _, c in sent if c.rgb is not None and c.target == 0]
    assert len({c.rgb for c in colors}) >= 3
    assert all(c.transition_ds == 80 for c in colors)


def test_no_pulse_falls_back_to_ambient_in_beat_modes() -> None:
    engine = EffectEngine(EngineSettings(bulbs=5), Mode.BREATHE)
    sent = run(engine, 0, 12_000_000)
    assert sent and all(c.transition_ds == 80 for _, c in sent)
    assert engine.beat_source == "none"


def test_tempo_estimate_uses_upcoming_beats() -> None:
    engine = EffectEngine(EngineSettings(bulbs=1), Mode.BREATHE)
    feed_beats(engine, 1_000_000, 8, interval=468_750)  # 128 BPM
    engine.step(1_000_000, 0)
    assert engine.bpm == 128.0


def test_breathe_in_three_four_flashes_on_every_downbeat() -> None:
    engine = EffectEngine(EngineSettings(bulbs=1, min_level=40), Mode.BREATHE)
    engine.budget_per_s = 20
    engine.tracks_downbeats = True
    beats = feed_beats(engine, 1_000_000, 13, bar=3)
    sent = run(engine, 0, beats[-1])
    pulses = {c.effect_us: c for _, c in sent if c.level is not None and c.priority == PRIO_BEAT}
    for i, ts in enumerate(beats):
        flash = pulses[ts].transition_ds == 0 and pulses[ts].level > 40
        assert flash == (i % 3 == 0), f"beat {i}"


def test_107_bpm_pulses_every_beat_at_default_budget() -> None:
    """Jon's test track: 107-108 BPM must flash on beats 1 and 3 at the default 12 frames/s."""
    engine = EffectEngine(EngineSettings(bulbs=5, min_level=40), Mode.BREATHE)
    engine.budget_per_s = 12
    engine.tracks_downbeats = True
    beats = feed_beats(engine, 1_000_000, 16, interval=560_748)  # 107 BPM
    sent = run(engine, 0, beats[-1])
    bulb0 = [c for _, c in sent if c.level is not None and c.target == 0]
    assert [c.effect_us for c in bulb0] == beats
    flashes = [c.effect_us for c in bulb0 if c.transition_ds == 0]
    assert flashes == [ts for i, ts in enumerate(beats) if i % 4 in (0, 2)]
    assert len(sent) / ((beats[-1] - beats[0]) / 1e6) <= 12


SPUTNIK = [(x, y) for y in (0.12, 0.37) for x in (0.2, 0.4, 0.6, 0.8)]  # two levels of four


def test_rings_follow_the_levels_of_the_layout() -> None:
    engine = EffectEngine(EngineSettings(bulbs=8, layout=SPUTNIK), Mode.ROTATE)
    assert engine.rings() == [[0, 1, 2, 3], [4, 5, 6, 7]]
    ring = [(0.5, 0.1), (0.9, 0.5), (0.5, 0.9), (0.1, 0.5)]  # one ring seen from above
    assert sorted(EffectEngine(EngineSettings(bulbs=4, layout=ring), Mode.ROTATE).rings()[0]) == [0, 1, 2, 3]
    assert EffectEngine(EngineSettings(bulbs=3), Mode.ROTATE).rings() == [[0, 1, 2]]


def _rgb_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    return sum((x - y) ** 2 for x, y in zip(a, b, strict=True)) ** 0.5


def _rotate_run(bpm: float, budget: float, bulbs: int = 8, db: float = -10.0, beats: int = 17):
    layout = SPUTNIK if bulbs == 8 else None
    engine = EffectEngine(EngineSettings(bulbs=bulbs, layout=layout, min_level=10), Mode.ROTATE)
    engine.budget_per_s = budget
    engine.set_palette([(255, 0, 0), (0, 0, 255), (0, 255, 0), (255, 255, 0)])
    interval = int(60e6 / bpm)
    stamps = feed_beats(engine, 1_000_000, beats, interval=interval)
    for ts in range(0, stamps[-1] + interval, 66_667):
        engine.add_loudness(ts, round((db + 60) * 65535 / 60))
    return engine, stamps, run(engine, 0, stamps[-1] + interval)


def test_rotate_hits_on_the_beat_and_glides_colors_between() -> None:
    _, beats, sent = _rotate_run(bpm=100, budget=30)  # 12 frames/pulse x 1.67/s = 20 <= 0.85 x 30
    levels: dict[int, set[int]] = {}
    colors: dict[int, dict[int, tuple[int, int, int]]] = {}
    for _, c in sent:
        if c.level is not None:
            levels.setdefault(c.effect_us, set()).add(c.level)
        if c.rgb is not None:
            pulse = max(b for b in beats if b <= c.effect_us)  # colors are spread through their pulse
            colors.setdefault(pulse, {})[c.target] = c.rgb
    assert sorted(levels) == beats  # brightness on every beat
    hits = [max(levels[b]) for b in beats[0::2]]
    rests = [max(levels[b]) for b in beats[1::2]]
    assert min(hits) > 2 * max(rests)  # hit, release, hit...: it pulses
    assert sorted(colors) == beats[1::2]  # colors move on the release beats
    full_switch = _rgb_distance((255, 0, 0), (0, 0, 255))
    steps = [colors[b] for b in sorted(colors)]
    for step in steps:
        for ring in ([0, 1, 2, 3], [4, 5, 6, 7]):
            # A level shows close shades of one part of the color loop.
            assert all(_rgb_distance(step[a], step[b]) < 0.45 * full_switch for a, b in itertools.pairwise(ring))
    for before, after in itertools.pairwise(steps):
        assert all(_rgb_distance(before[b], after[b]) < 0.3 * full_switch for b in range(8))  # a glide
    for before, after in zip(steps, steps[2:], strict=False):
        for ring in ([0, 1, 2, 3], [4, 5, 6, 7]):
            for pos in range(3):  # two steps on, each shade has moved to the next bulb
                assert _rgb_distance(after[ring[pos + 1]], before[ring[pos]]) <= 2
    assert steps[0][0] == steps[0][4]  # the levels show the same band


def test_rotate_travels_through_every_palette_color() -> None:
    from custom_components.music_light_sync.palette import hue_of  # noqa: PLC0415

    _, _, sent = _rotate_run(bpm=100, budget=30, beats=140)
    hues = [hue_of(c.rgb) for _, c in sent if c.rgb is not None]
    for color in [(255, 0, 0), (0, 0, 255), (0, 255, 0), (255, 255, 0)]:
        assert any(min(abs(h - hue_of(color)), 1 - abs(h - hue_of(color))) < 0.03 for h in hues)


def test_rotate_hits_follow_the_loudness_and_the_budget() -> None:
    _, _, loud = _rotate_run(bpm=100, budget=30, db=-6)
    _, _, quiet = _rotate_run(bpm=100, budget=30, db=-40)
    assert max(c.level for _, c in loud if c.level) > max(c.level for _, c in quiet if c.level)
    _, beats, tight = _rotate_run(bpm=120, budget=20)  # 12 x 2/s = 24 > 17: pulses every 2 beats
    pulses = sorted({c.effect_us for _, c in tight if c.level is not None})
    assert pulses == beats[0::2]
    span_s = (beats[-1] - beats[0]) / 1e6
    assert len([c for _, c in tight]) / span_s <= 20


def test_gradient_blends_through_vivid_hues() -> None:
    from custom_components.music_light_sync.palette import blend, gradient_loop  # noqa: PLC0415

    assert blend((255, 0, 0), (0, 0, 255), 0.5) == (255, 0, 255)  # magenta, not a dim purple-grey
    assert gradient_loop([(255, 0, 0), (0, 0, 255)], 0.0) == (255, 0, 0)
    assert gradient_loop([(255, 0, 0), (0, 0, 255)], 0.5) == (0, 0, 255)
    assert gradient_loop([(255, 0, 0), (0, 0, 255)], 1.0) == (255, 0, 0)  # a loop


def test_rotate_colors_reach_every_bulb_through_a_busy_mesh() -> None:
    """Live, a third of the frames were dropped as late and one bulb kept its old color.

    Through the real governor with the house's limits (6 frames in flight, 145 ms
    round trip), every bulb must get every color step.
    """
    from custom_components.music_light_sync.governor import Governor  # noqa: PLC0415

    engine, beats, _ = _rotate_run(bpm=115, budget=30, beats=1)
    engine.reset()
    engine.set_mode(Mode.ROTATE)
    interval = int(60e6 / 115)
    beats = feed_beats(engine, 1_000_000, 24, interval=interval)
    governor = Governor(rate_max=30, max_inflight=6)
    in_flight: list[int] = []
    delivered = []
    now = 0
    while now <= beats[-1] + interval:
        while in_flight and in_flight[0] <= now:
            in_flight.pop(0)
            governor.on_result(now / 1e6, 0.145, True)
        governor.offer(engine.step(now, 70_000))
        for cmd in governor.take(now / 1e6, now + 70_000):
            delivered.append(cmd)
            in_flight.append(now + 145_000)
            in_flight.sort()
        now += 20_000
    released = len(beats[1::2])
    colors = [c for c in delivered if c.rgb is not None]
    assert len(colors) == 8 * released  # no bulb left behind
