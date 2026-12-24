"""Beat-grid extrapolation from a short preview analysis."""

from __future__ import annotations

import numpy as np

from hue_music_sync.audio.beatseed import (
    EXTRAPOLATION_CONFIDENCE_CAP,
    extrapolate_beat_map,
)
from hue_music_sync.audio.trackmap import TrackMap


def _preview(
    *,
    start: float = 0.1,
    period: float = 0.5,
    n: int = 60,
    confidence: float = 0.8,
    downbeat: int = 1,
    features: bool = False,
) -> TrackMap:
    beats = start + np.arange(n, dtype=np.float64) * period
    accents = np.linspace(0.2, 1.0, n).astype(np.float32)
    return TrackMap(
        duration=float(beats[-1] + period),
        bpm=60.0 / period,
        confidence=confidence,
        beats=beats,
        accents=accents,
        downbeat=downbeat,
        features=None if not features else object(),
    )


def test_extrapolates_beats_across_the_whole_track():
    preview = _preview()  # 120 BPM, 30 s analysed
    seed = extrapolate_beat_map(preview, 240.0)
    assert seed is not None
    # Constant tempo extends far past the preview and stops at the duration.
    assert seed.beats.size > 400
    assert seed.beats[0] >= 0.0
    assert seed.beats[-1] <= 240.0 + 0.5
    assert seed.beats[-1] >= 239.0
    assert abs(seed.bpm - 120.0) < 1e-6
    # Beat-only map: no fabricated spectrum/sections, capped confidence.
    assert seed.features is None
    assert seed.sections == []
    assert seed.confidence == EXTRAPOLATION_CONFIDENCE_CAP
    assert seed.grid_usable


def test_grid_at_schedules_the_extrapolated_beats():
    preview = _preview()
    seed = extrapolate_beat_map(preview, 240.0)
    assert seed is not None
    # A position well past the 30 s preview still has a locked schedule and
    # fires a predicted beat exactly when one is crossed.
    late = seed.grid_at(180.0 + 0.25, 180.0)
    assert late is not None and late.locked
    assert abs(late.period_s - 0.5) < 1e-6
    assert late.time_to_next_beat >= 0.0
    # Querying across a beat fires predicted_beat once.
    b = seed.beats[400]
    g = seed.grid_at(float(b) + 0.001, float(b) - 0.01)
    assert g is not None and g.predicted_beat


def test_downbeat_fold_is_preserved_into_the_extrapolation():
    preview = _preview(start=1.1, downbeat=2)  # k = 2 beats before beat 0
    seed = extrapolate_beat_map(preview, 120.0)
    assert seed is not None
    k = int(np.floor(preview.beats[0] / 0.5))
    assert k == 2
    for i in (0, 1, 7):
        new_idx = k + i
        assert (new_idx - seed.downbeat) % 4 == (i - preview.downbeat) % 4


def test_rejects_untrustworthy_or_unnecessary_seeds():
    # Low preview confidence: grid_usable is false, nothing to extend.
    assert extrapolate_beat_map(_preview(confidence=0.1), 240.0) is None
    # The preview already covers the track.
    assert extrapolate_beat_map(_preview(), 30.0) is None
    # No duration.
    assert extrapolate_beat_map(_preview(), 0.0) is None
    assert extrapolate_beat_map(None, 240.0) is None
    # Unusable tempo (far outside any musical range).
    fast = _preview(period=0.1, n=200)
    assert extrapolate_beat_map(fast, 240.0) is None


def test_capped_confidence_never_below_grid_threshold():
    # Preview confidence 0.4 → still usable; cap does not drop it below 0.30.
    seed = extrapolate_beat_map(_preview(confidence=0.4), 120.0)
    assert seed is not None
    assert 0.30 <= seed.confidence <= EXTRAPOLATION_CONFIDENCE_CAP


def test_track_mapper_adopts_a_seeded_map_under_the_track_id():
    from hue_music_sync.audio.trackmap import TrackMapper

    seed = extrapolate_beat_map(_preview(), 240.0)
    assert seed is not None
    mapper = TrackMapper("ffmpeg")
    assert mapper.get("apple_music://track/1") is None
    mapper.put("apple_music://track/1", seed)
    assert mapper.get("apple_music://track/1") is seed
