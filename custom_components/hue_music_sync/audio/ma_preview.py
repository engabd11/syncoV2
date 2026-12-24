"""Beat-grid seeding from Music Assistant's own preview + analysis.

When Music Assistant 2.10+ won't give a client any audio for the playing track
— a streaming provider (Apple Music, Spotify, ...) whose mapping URL is a web
page, or a player that reports its own ``current_media`` with no stream details
— there is nothing to decode locally. Music Assistant itself, however, can
still produce a 30-second preview of that track, and it already has the decoded
audio in hand.

This module asks Music Assistant for that preview (``music/tracks/preview``),
decodes it with ffmpeg, analyses its rhythm with the same offline tracker the
full-track map uses, and extends the measured beat grid across the whole track
(see :mod:`.beatseed`). The result is a beat-only :class:`TrackMap` that lets
the existing show schedule beats while the metadata animation supplies the
visuals.

Only Music Assistant's own ``/preview`` stream is used: it plays the track from
position 0, so the beat phase maps onto the track timeline. A provider-supplied
preview (e.g. Spotify's chorus clip) starts somewhere in the middle, so it is
skipped — its phase would put every beat in the wrong place.
"""

from __future__ import annotations

import asyncio
import logging

import numpy as np

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..const import ANALYSIS_SAMPLE_RATE
from .beatseed import extrapolate_beat_map
from .source import PcmDecoder, _find_mass_client, ma_client_base_url
from .trackmap import TrackMap, analyze_pcm_diag

_LOGGER = logging.getLogger(__name__)

# Music Assistant's preview is 30 s; allow a little slack for container
# priming/padding, and stop reading long before a misbehaving stream could
# hold the decoder open indefinitely.
_PREVIEW_MAX_S = 35.0
_CMD_TIMEOUT_S = 10.0
_DECODE_TIMEOUT_S = 25.0
_MIN_PREVIEW_S = 8.0


def _media_type_value(value) -> str:
    """``MediaType`` (enum) or string → its lowercase value."""
    return str(getattr(value, "value", value) or "").lower()


def _current_ma_track(hass: HomeAssistant, entity_id: str) -> tuple[str, str] | None:
    """``(provider, item_id)`` of the track Music Assistant is playing, if any."""
    mass = _find_mass_client(hass)
    entry = er.async_get(hass).async_get(entity_id)
    player_id = entry.unique_id if entry else None
    if mass is None or player_id is None:
        return None
    try:
        player = mass.players.get(player_id)
        source = getattr(player, "active_source", None) if player is not None else None
        queue = mass.player_queues.get(source) if source else None
        item = getattr(queue, "current_item", None) if queue is not None else None
        sd = getattr(item, "streamdetails", None)
        provider = getattr(sd, "provider", None)
        item_id = getattr(sd, "item_id", None)
        media_type = _media_type_value(getattr(sd, "media_type", "track"))
        if media_type and media_type != "track":
            return None
        if not provider or not item_id:
            return None
        return str(provider), str(item_id)
    except Exception as err:  # noqa: BLE001 - defensive across MA versions
        _LOGGER.debug("MA preview seed: cannot read the current item: %s", err)
        return None


async def _decode_preview(ffmpeg_bin: str, url: str) -> np.ndarray | None:
    """Decode the preview stream to mono float32 PCM at the analysis rate."""
    dec = PcmDecoder(ffmpeg_bin, channels=1)
    parts: list[np.ndarray] = []
    total = 0
    max_samples = int(ANALYSIS_SAMPLE_RATE * _PREVIEW_MAX_S)
    await dec.start(url, 0.0)
    try:
        while total < max_samples:
            hop = await dec.read_hop()
            if hop is None:
                break
            parts.append(hop)
            total += hop.size
    finally:
        await dec.stop()
    if not parts:
        return None
    return np.concatenate(parts)


async def async_preview_beat_map(
    hass: HomeAssistant,
    entity_id: str,
    ffmpeg_bin: str,
    duration: float | None,
) -> TrackMap | None:
    """A full-track beat-only map seeded from Music Assistant's preview.

    Returns None (silently, at DEBUG) whenever the seed cannot be built
    honestly: not a track, no preview, a provider chorus-clip preview with no
    timeline phase, a preview that will not decode, or a preview analysis that
    did not lock onto a trustworthy beat grid.
    """
    if not duration or float(duration) <= 0.0:
        return None
    mass = _find_mass_client(hass)
    if mass is None or not hasattr(mass, "send_command"):
        return None
    track = _current_ma_track(hass, entity_id)
    if track is None:
        return None
    provider, item_id = track

    try:
        preview_url = await asyncio.wait_for(
            mass.send_command(
                "music/tracks/preview",
                provider_instance_id_or_domain=provider,
                item_id=item_id,
            ),
            timeout=_CMD_TIMEOUT_S,
        )
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - older MA or a provider without previews
        _LOGGER.debug("MA preview seed: preview request failed for %s: %s", item_id, err)
        return None
    if not isinstance(preview_url, str) or not preview_url:
        return None
    # Only MA's own /preview endpoint streams from the start of the track. A
    # provider-supplied preview (absolute URL) is an arbitrary clip, so its
    # beat phase is unrelated to position 0 — no usable phase, no seed.
    if not preview_url.startswith("/"):
        _LOGGER.debug(
            "MA preview seed: %s has a provider-supplied preview; its phase cannot "
            "be mapped to the track start",
            item_id,
        )
        return None
    base_url = ma_client_base_url(hass)
    if not base_url:
        return None
    url = base_url.rstrip("/") + preview_url

    try:
        pcm = await asyncio.wait_for(
            _decode_preview(ffmpeg_bin, url), timeout=_DECODE_TIMEOUT_S
        )
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - a failed preview is just a missed upgrade
        _LOGGER.debug("MA preview seed: preview decode failed for %s: %s", item_id, err)
        return None
    if pcm is None or pcm.size < ANALYSIS_SAMPLE_RATE * _MIN_PREVIEW_S:
        return None

    try:
        preview_map, diag = await hass.async_add_executor_job(analyze_pcm_diag, pcm)
    except Exception as err:  # noqa: BLE001 - analysis must never break playback
        _LOGGER.debug("MA preview seed: preview analysis failed for %s: %s", item_id, err)
        return None
    if preview_map is None:
        _LOGGER.debug(
            "MA preview seed: no usable preview analysis for %s (%s)",
            item_id, getattr(diag, "reason", "") or "no beat structure",
        )
        return None

    seed = extrapolate_beat_map(preview_map, float(duration))
    if seed is None:
        _LOGGER.debug(
            "MA preview seed: preview of %s gave no trustworthy beat grid to extend (%s)",
            item_id, getattr(diag, "reason", "") or f"confidence {preview_map.confidence:.2f}",
        )
        return None
    return seed
