"""Extend a short preview analysis into a full-track beat schedule.

Music Assistant 2.10+ no longer exposes a queue's stream URL to clients (the
session id is server-internal), and a streaming provider's mapping URL is a
web page rather than audio. For those tracks *no* audio can be decoded by an
external integration, so the offline track map has nothing to analyse.

Music Assistant does expose a 30-second preview of the playing track
(``music/tracks/preview``); when that preview is served from the start of the
track (Music Assistant's own ``/preview`` endpoint, not a provider's
chorus clip) it is real audio from position 0. Analysing it gives the song's
tempo, beat phase and downbeat fold. This module turns that analysis into a
full-length beat schedule by extending the measured period across the track.

What this is — and is not:

* It schedules **beats only** (no per-frame spectrum, no sections, no song
  palette). ``TrackMap.features`` is None, so the map cannot claim the
  "full" playback tier; the metadata animation keeps supplying the visuals
  and the seeded grid supplies the rhythm.
* It assumes the tempo stays constant after the preview. That is true for
  almost all produced music and wrong for tempo changes or rubato, which is
  why the confidence is capped below a full-track analysis and the map is
  never written to the disk cache.
* It does not fabricate events: the phase, period, accent pattern and
  downbeat fold are all measured from the preview's audio.
"""

from __future__ import annotations

import numpy as np

from .trackmap import MIN_MAP_CONFIDENCE, TrackMap

# A seeded grid is extrapolated past the analysed audio, so it must never read
# as certain as a full-track analysis even when the preview's confidence is
# high. (Still above MIN_MAP_CONFIDENCE so the grid can schedule the show.)
EXTRAPOLATION_CONFIDENCE_CAP = 0.6

# Plausible musical tempo range; outside it the preview analysis locked onto
# something else (speech, noise) and extrapolating would be fabrication.
_MIN_BPM = 60.0
_MAX_BPM = 200.0


def extrapolate_beat_map(preview: TrackMap | None, duration: float) -> TrackMap | None:
    """Full-length beat-only map from a preview analysis, or None.

    ``preview`` is the :class:`TrackMap` produced by analysing the start of
    the track; ``duration`` is the player's reported track length in seconds.
    Returns None when the preview has no trustworthy grid or there is nothing
    meaningful to extend.
    """
    if preview is None or not preview.grid_usable:
        return None
    duration = float(duration or 0.0)
    beats = np.asarray(preview.beats, dtype=np.float64)
    if beats.size < 4 or duration <= 0.0:
        return None
    if duration <= float(beats[-1]) + 1.0:
        return None  # the preview already covers the track; nothing to extend

    # The tracked interval is the most faithful period (the analyser refines
    # its bpm from these same beats); guard against a spurious median.
    diffs = np.diff(beats)
    period = float(np.median(diffs))
    if period <= 0.0:
        return None
    bpm = 60.0 / period
    if not (_MIN_BPM <= bpm <= _MAX_BPM):
        return None

    # Extend the grid at the measured period from the first analysed beat.
    # ``k`` beats precede it between position 0 and beat 0; mirroring them
    # keeps the schedule anchored to the preview's phase.
    k = max(0, int(np.floor(float(beats[0]) / period)))
    start = float(beats[0]) - k * period
    n = int(np.floor((duration - start) / period)) + 1
    if n < 8:
        return None
    ext_beats = start + np.arange(n, dtype=np.float64) * period

    # Accents: replay the preview's own beat-accent pattern around the loop.
    # The engine uses these only to size anticipatory effects, and repeating
    # the song's opening groove is a better guess than a flat accent.
    acc = np.asarray(preview.accents, dtype=np.float32)
    if acc.size == 0:
        acc = np.ones(1, dtype=np.float32)
    pattern = acc if acc.size == beats.size else np.resize(acc, beats.size)
    idx = (np.arange(n) - k) % beats.size
    ext_accents = pattern[idx]

    # New index of preview.beats[0] is k; keep the same bar fold:
    # (idx - downbeat_new) % 4 == (i - preview.downbeat) % 4 for idx = i + k.
    downbeat = (int(preview.downbeat) + k) % 4

    confidence = min(float(preview.confidence), EXTRAPOLATION_CONFIDENCE_CAP)
    if confidence < MIN_MAP_CONFIDENCE:
        return None

    return TrackMap(
        duration=duration,
        bpm=bpm,
        confidence=confidence,
        beats=ext_beats,
        accents=ext_accents,
        downbeat=downbeat,
        sections=[],
        features=None,
        diag=np.zeros(6, dtype=np.float64),
    )
