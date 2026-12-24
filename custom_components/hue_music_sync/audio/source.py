"""Acquire Music Assistant audio and feed it to the analyzer in real time.

Strategy (per the approved plan): resolve a decodable URL for what the followed
player is currently playing, decode it with HA's bundled ffmpeg to mono PCM, and
*position-lock* the read to the player's reported playback position so pauses,
seeks and track changes stay aligned. Reading is paced to wall-clock so feature
frames line up with what the listener hears (offset by ``latency_ms``).

The Music-Assistant-specific bits (finding the player and a tappable URL) live in
:meth:`MusicAssistantSource._resolve` and are intentionally isolated and
defensive — the exact client attributes are confirmed by ``scripts/spike_ma.py``.
"""

from __future__ import annotations

import asyncio
import logging

import aiohttp
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import numpy as np

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..const import ANALYSIS_HOP, ANALYSIS_SAMPLE_RATE, DOMAIN, FFMPEG_PROTOCOL_ARGS
from ..util import redact_url
from .analyzer import AnalysisFrame, Analyzer
from .library_match import LibraryEntry, TrackQuery, best_match, build_index, query_key
from .ma_stream import (
    as_track_list,
    attr_summary,
    iter_http_urls,
    library_track_url,
    ma_stream_variants,
    mapping_stream_urls,
    radiobrowser_stream_urls,
    radiobrowser_uuid,
)
from .subsonic import is_subsonic_provider, subsonic_stream_url

# (url, username, password) for an OpenSubsonic/Navidrome library, or None.
SubsonicCfg = tuple[str, str, str] | None

_LOGGER = logging.getLogger(__name__)

# Resync if our decoded position drifts from the player by more than this.
_DRIFT_RESYNC_S = 0.5
_RESYNC_POLL_S = 1.0
# Drift-only restarts (an ffmpeg re-open + seek each time) are cooled down:
# base gap, exponential escalation cap, and how long a quiet stretch must be
# before the escalation resets.
_DRIFT_COOLDOWN_S = 3.0
_DRIFT_COOLDOWN_MAX_S = 30.0
_DRIFT_STREAK_RESET_S = 60.0
_HOP_BYTES = ANALYSIS_HOP * 2  # s16le mono

# The shared library index (see :class:`MaLibraryIndex`) lives in hass.data.
DATA_LIBRARY_INDEX = "library_index"
# Rebuild the index at most this often, and only when a song misses it (a new
# song can be added to the library at any time; a hit must never pay for that).
_INDEX_TTL_S = 1800.0
# Remember "this song is not in the library" this long. Mandatory: the lookup is
# driven from the ~2 Hz metadata poll, so without it an unmatchable track would
# re-scan the whole library forever.
_MISS_TTL_S = 600.0

_MISS = object()  # cached negative result, distinct from "not looked up yet"

# Ceiling on the memoised hit/miss maps. Hits are LRU-evicted, misses pruned of
# expired entries — a long-lived HA process with a huge play history must not
# grow these without bound.
_MEMO_MAX = 512

# Radio Browser stations: Music Assistant resolves their stream URL server side
# only, so as a last resort ask the public Radio Browser API by station UUID.
# Module level so the per-probe sources share it: uuid -> (expires, urls).
_RB_API = "https://all.api.radio-browser.info/json/stations/byuuid/"
_RB_HIT_TTL_S = 1800.0
_RB_MISS_TTL_S = 60.0
_RB_CACHE: dict[str, tuple[float, list[str]]] = {}
_RB_INFLIGHT: set[str] = set()


async def _radiobrowser_lookup(hass: HomeAssistant, station: str) -> None:
    """Fill ``_RB_CACHE`` for ``station`` (a validated UUID); never raises.

    A failed refresh keeps the last good URLs (retried after the miss TTL), so
    an API outage can't knock a station that is already playing off live audio.
    """
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    if station in _RB_INFLIGHT:
        return
    _RB_INFLIGHT.add(station)
    urls: list[str] = []
    try:
        async with async_get_clientsession(hass).get(
            _RB_API + station,
            headers={"User-Agent": "HueSynco"},
            timeout=aiohttp.ClientTimeout(total=5),
        ) as resp:
            resp.raise_for_status()
            urls = radiobrowser_stream_urls(await resp.json(content_type=None))
    except Exception as err:  # noqa: BLE001 - a failed lookup just means metadata sync
        _LOGGER.debug("Radio Browser lookup for %s failed: %s", station, err)
    finally:
        _RB_INFLIGHT.discard(station)
    now = time.monotonic()
    old = _RB_CACHE.get(station)
    for k in [k for k, (exp, _u) in _RB_CACHE.items() if exp + _RB_HIT_TTL_S < now]:
        del _RB_CACHE[k]  # long dead; a stale entry is still served while refreshing
    if urls:
        _RB_CACHE[station] = (now + _RB_HIT_TTL_S, urls)
    else:
        _RB_CACHE[station] = (now + _RB_MISS_TTL_S, old[1] if old else [])
    _LOGGER.debug("Radio Browser %s -> %s", station, [redact_url(u) for u in urls])


@dataclass(slots=True)
class TrackInfo:
    """What the followed player is currently playing."""

    stream_url: str
    position: float  # seconds into the track
    track_id: str  # stream identity: changes only when the decodable URL changes
    # Song identity for the *display* layer (album-art colours, tempo reset). Folds
    # in title+artist so it changes every song even when track_id (the stream URL)
    # stays constant across a continuous MA flow stream.
    song_id: str
    album_art_url: str | None
    is_live: bool  # True for non-seekable live streams (radio)
    # Alternate stream URLs to try if the primary won't decode (covers
    # flow-vs-single and output-codec differences between MA player types).
    alt_urls: list[str] = field(default_factory=list)


def _find_mass_client(hass: HomeAssistant):
    """Best-effort lookup of the Music Assistant client object."""
    for entry in hass.config_entries.async_entries("music_assistant"):
        runtime = getattr(entry, "runtime_data", None)
        mass = getattr(runtime, "mass", None) or runtime
        if mass is not None and hasattr(mass, "players"):
            return mass
    data = hass.data.get("music_assistant")
    if data and hasattr(data, "players"):
        return data
    return None


# Public alias: the coordinator needs the MA server host to find the Sendspin
# server, which runs alongside Music Assistant on its own port.
find_mass_client = _find_mass_client


def ma_server_base_url(hass: HomeAssistant) -> str | None:
    """Music Assistant's own base URL, or None when MA is not reachable."""
    mass = _find_mass_client(hass)
    return getattr(getattr(mass, "server_info", None), "base_url", None)


def ma_client_base_url(hass: HomeAssistant) -> str | None:
    """The Music Assistant URL this Home Assistant connects to (else advertised).

    The configured entry URL is the address that is known to be reachable from
    this host — which matters when the server is behind a NAT/ingress address
    and the advertised ``base_url`` is not. Used for relative URLs the MA API
    hands out (e.g. a preview stream path).
    """
    for entry in hass.config_entries.async_entries("music_assistant"):
        data = getattr(entry, "data", None) or {}
        url = data.get("url") if hasattr(data, "get") else None
        if isinstance(url, str) and url:
            return url
    return ma_server_base_url(hass)


def ma_player_provider(hass: HomeAssistant, entity_id: str) -> str | None:
    """The Music Assistant provider backing this player (e.g. ``snapcast``,
    ``sendspin``, ``slimproto``), or None when it cannot be determined."""
    try:
        mass = _find_mass_client(hass)
        entry = er.async_get(hass).async_get(entity_id)
        player_id = entry.unique_id if entry else None
        if mass is None or player_id is None:
            return None
        player = mass.players.get(player_id)
        provider = getattr(player, "provider", None)
        return str(provider) if provider else None
    except Exception as err:  # noqa: BLE001 - defensive across MA versions
        _LOGGER.debug("[%s] provider lookup failed: %s", entity_id, err)
        return None


def _subsonic_candidate(sd, subsonic: SubsonicCfg) -> str | None:
    """Build a Subsonic stream URL for the current item, if applicable.

    When the queue item's provider is (Open)Subsonic and the user configured a
    library URL + login, build the ``/rest/stream`` URL from the provider track
    id (``streamdetails.item_id``) — the reliable way to get library audio that
    Music Assistant won't expose a tappable URL for (e.g. Sendspin playback).
    """
    if not subsonic or sd is None:
        return None
    url, user, password = subsonic
    if not url:
        return None
    if is_subsonic_provider(getattr(sd, "provider", None)):
        item_id = getattr(sd, "item_id", None)
        built = subsonic_stream_url(url, user, password, item_id)
        if built is None:
            # A Subsonic track we *should* be able to stream, but a required
            # field is missing — surface it so a misconfigured library/login or
            # an item with no id doesn't just silently fall through to metadata.
            _LOGGER.warning(
                "Subsonic track has no streamable URL (item_id=%r, user set=%s, "
                "password set=%s); check the OpenSubsonic library URL/login option",
                item_id, bool(user), bool(password),
            )
        return built
    return None


def resolve_map_url(
    hass: HomeAssistant, entity_id: str, subsonic: SubsonicCfg = None
) -> str | None:
    """A per-track URL suitable for *offline* analysis of the current track.

    Prefers the queue item's provider stream path (a plain file/HTTP stream that
    decodes faster than realtime), then a configured OpenSubsonic library URL,
    then an http ``current_media.uri`` / any discoverable URL. Returns None when
    the player exposes nothing analysable per-track (radio, flow streams).
    """
    try:
        mass = _find_mass_client(hass)
        entry = er.async_get(hass).async_get(entity_id)
        player_id = entry.unique_id if entry else None
        if mass is None or player_id is None:
            return None
        player = mass.players.get(player_id)
        media = getattr(player, "current_media", None) if player else None
        item = sd = None
        if player is not None:
            src = getattr(player, "active_source", None)
            queue = mass.player_queues.get(src) if src else None
            item = getattr(queue, "current_item", None)
            sd = getattr(item, "streamdetails", None)
            path = getattr(sd, "path", None)
            if isinstance(path, str) and path.startswith(("http://", "https://")):
                return path
            # OpenSubsonic/Navidrome library track: build the stream URL ourselves.
            sub = _subsonic_candidate(sd, subsonic)
            if sub:
                return sub
        uri = getattr(media, "uri", None) if media else None
        if isinstance(uri, str) and uri.startswith(("http://", "https://")):
            return uri
        # The queue item's library media item carries the provider mappings —
        # the same data the library pre-warm builds its URLs from. This covers
        # sessions whose streamdetails expose neither a path nor a provider
        # item id (some player/session types resolve the stream provider-side),
        # which otherwise silently land every track on the metadata animation.
        media_item = getattr(item, "media_item", None) if item is not None else None
        lib = library_track_url(media_item, subsonic)
        if lib:
            return lib
        # Auto-discover a decodable URL MA exposes elsewhere (provider stream
        # URL not on .path, e.g. OpenSubsonic). Skip the album-art image url.
        art = getattr(media, "image_url", None) if media else None
        for obj in (sd, item, media):
            for u in iter_http_urls(obj):
                if u != art:
                    return u
    except Exception as err:  # noqa: BLE001 - defensive across MA versions
        _LOGGER.debug("[%s] map URL lookup failed: %s", entity_id, err)
    return None


def track_signature(content_id, artist, title) -> str | None:
    """The per-track key used to cache a track map.

    ``media_content_id`` alone can stay constant on flow streams, so the artist
    and title are folded in. Must be computed identically everywhere a track is
    identified (live attributes here, the upcoming queue item in
    :func:`resolve_next_map`) or a prefetched map won't be found.
    """
    sig = "|".join(str(v) for v in (content_id, artist, title) if v)
    return sig or None


def _media_item_artist(media_item) -> str | None:
    """Best-effort artist string for an MA media item (matches HA media_artist)."""
    if media_item is None:
        return None
    for attr in ("artist_str", "artists"):
        val = getattr(media_item, attr, None)
        if not val:
            continue
        if isinstance(val, str):
            return val
        try:
            names = [getattr(a, "name", None) or str(a) for a in val]
            names = [n for n in names if n]
            if names:
                return ", ".join(names)
        except TypeError:
            return str(val)
    return None


def resolve_next_map(
    hass: HomeAssistant, entity_id: str, subsonic: SubsonicCfg = None
) -> tuple[str, str, str] | None:
    """``(next_uri, next_signature, url)`` for the upcoming queue item, or None.

    Lets the coordinator pre-analyse the next track so a gapless transition lands
    on an already-ready map instead of a placeholder gap. Mirrors
    :func:`resolve_map_url` but reads ``queue.next_item``, and returns both key
    schemes so the caller can match whichever the active source uses (the live
    tap keys its map by the track uri, the offline track-map by the signature).
    Returns None when there is no next item or nothing analysable per-track.
    """
    try:
        mass = _find_mass_client(hass)
        entry = er.async_get(hass).async_get(entity_id)
        player_id = entry.unique_id if entry else None
        if mass is None or player_id is None:
            return None
        player = mass.players.get(player_id)
        src = getattr(player, "active_source", None) if player else None
        queue = mass.player_queues.get(src) if src else None
        nxt = getattr(queue, "next_item", None)
        if nxt is None:
            return None
        sd = getattr(nxt, "streamdetails", None)
        media_item = getattr(nxt, "media_item", None)
        uri = getattr(media_item, "uri", None) or getattr(nxt, "uri", None)
        if not uri:
            return None
        url = None
        path = getattr(sd, "path", None)
        if isinstance(path, str) and path.startswith(("http://", "https://")):
            url = path
        if url is None:
            url = _subsonic_candidate(sd, subsonic)
        if url is None and isinstance(uri, str) and uri.startswith(("http://", "https://")):
            url = uri
        if url is None:
            # Same library-mapping fallback as resolve_map_url, so the
            # next-track prefetch works on sessions without streamdetails too.
            url = library_track_url(media_item, subsonic)
        if url is None:
            return None
        signature = track_signature(
            uri, _media_item_artist(media_item), getattr(media_item, "name", None)
        ) or str(uri)
        return str(uri), signature, url
    except Exception as err:  # noqa: BLE001 - defensive across MA versions
        _LOGGER.debug("[%s] next-track lookup failed: %s", entity_id, err)
        return None


async def _iter_library_tracks(music, page: int = 500):
    """Yield Music Assistant library Track objects, paginated, defensively.

    Tries the paged ``get_library_tracks(limit=, offset=)`` shape first and falls
    back to a no-argument call, tolerating client-version differences. Stops on
    the first error so a pre-warm can never spin against an unexpected API.
    """
    offset = 0
    while True:
        try:
            result = await music.get_library_tracks(limit=page, offset=offset)
        except TypeError:
            try:
                result = await music.get_library_tracks()
            except Exception as err:  # noqa: BLE001 - defensive across MA versions
                _LOGGER.warning("Library pre-warm: cannot list tracks: %s", err)
                return
            for t in as_track_list(result):
                yield t
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Library pre-warm: cannot list tracks: %s", err)
            return
        items = as_track_list(result)
        if not items:
            return
        for t in items:
            yield t
        if len(items) < page:
            return
        offset += len(items)


def track_label(artist: str | None, title: str | None) -> str:
    """A human "Artist - Title" label for failure reports and diagnostics."""
    if artist and title:
        return f"{artist} - {title}"
    return title or artist or "?"


async def library_prewarm_items(
    hass: HomeAssistant, subsonic: SubsonicCfg = None
) -> list[tuple[str, str, str]]:
    """``(track_signature, url, label)`` for every analysable MA library track.

    Keyed by the SAME :func:`track_signature` the live player reports at
    playback (uri | artist | title), so a pre-warmed map is found when the track
    is later played — exactly as the next-track prefetch already relies on. The
    label ("Artist - Title") names the track in failure records, so the user
    can finally see WHICH songs failed the analysis instead of a bare URL.
    """
    mass = _find_mass_client(hass)
    music = getattr(mass, "music", None) if mass is not None else None
    if music is None or not hasattr(music, "get_library_tracks"):
        _LOGGER.warning(
            "Library pre-warm: Music Assistant library is not available "
            "(no music controller); nothing to pre-analyse"
        )
        return []
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    async for track in _iter_library_tracks(music):
        try:
            artist = _media_item_artist(track)
            title = getattr(track, "name", None)
            sig = track_signature(getattr(track, "uri", None), artist, title)
            if not sig or sig in seen:
                continue
            url = library_track_url(track, subsonic)
            if not url:
                continue
            seen.add(sig)
            out.append((sig, url, track_label(artist, title)))
        except Exception:  # noqa: BLE001 - skip any malformed item
            _LOGGER.debug("Library pre-warm: skipping a malformed track", exc_info=True)
    return out


def _media_item_album(media_item) -> str | None:
    """Best-effort album name for an MA media item (matches HA media_album_name)."""
    album = getattr(media_item, "album", None)
    if album is None:
        return None
    if isinstance(album, str):
        return album
    name = getattr(album, "name", None)
    return str(name) if name else None


def ha_track_query(hass: HomeAssistant, entity_id: str) -> TrackQuery:
    """What a Home Assistant player says it is playing, ready for a library match."""
    state = hass.states.get(entity_id)
    if state is None:
        return TrackQuery(None)
    attrs = state.attributes
    return TrackQuery(
        title=attrs.get("media_title"),
        artist=attrs.get("media_artist") or attrs.get("media_album_artist"),
        album=attrs.get("media_album_name"),
        duration=attrs.get("media_duration"),
    )


class MaLibraryIndex:
    """Find the Music Assistant library track a player is playing, by metadata.

    Everything else here resolves audio through Music Assistant's *player*
    objects, which is empty for a player MA does not own — a Subsonic radio
    hitting the same Navidrome server, for instance. Such a player still reports
    a title/artist/album/duration, so we match that against the MA library and
    recover the two things that matter:

    * the pre-warm's :func:`track_signature` for the track, so a map the
      "Analyse library" pass already cached is an immediate hit, and
    * :func:`library_track_url`, so an un-analysed track can still be analysed.

    The index is built lazily (nothing pays for it until a song actually misses
    the Music-Assistant-native path), shared per HA instance, and memoises both
    hits and misses — see the TTLs above.
    """

    def __init__(self, hass: HomeAssistant, subsonic: SubsonicCfg = None) -> None:
        self._hass = hass
        self._subsonic = subsonic
        self._index: dict[str, list[LibraryEntry]] | None = None
        self._built_at = 0.0
        self._lock = asyncio.Lock()
        # LRU-bounded: one entry per unique song ever matched would otherwise
        # grow for the lifetime of the HA process.
        self._hits: OrderedDict[str, LibraryEntry] = OrderedDict()
        self._misses: dict[str, float] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    @property
    def subsonic(self) -> SubsonicCfg:
        return self._subsonic

    def lookup_soon(self, query: TrackQuery) -> LibraryEntry | None:
        """The memoised match, starting a background lookup when we don't have one.

        Sync, and never blocks. Sources are opened *inline on the render loop* —
        the same loop that keeps the Hue stream alive between songs — so the first
        library enumeration (potentially thousands of tracks over the MA API) must
        not be awaited there. Until the match lands, the song plays on the metadata
        animation and the coordinator's upgrade probe swaps in track-map playback
        as soon as it does. The task is owned by the index, not the caller, so a
        source closing mid-build can't cancel the enumeration everyone is waiting
        on.
        """
        cached = self.cached(query)
        if cached is not None:
            return None if cached is _MISS else cached
        if not query.title:
            return None
        key = query_key(query)
        task = self._tasks.get(key)
        if task is None or task.done():
            self._tasks[key] = self._hass.async_create_task(self._lookup_task(key, query))
        return None

    async def _lookup_task(self, key: str, query: TrackQuery) -> None:
        try:
            await self.async_lookup(query)
        finally:
            self._tasks.pop(key, None)

    def cached(self, query: TrackQuery):
        """The memoised result: an entry, ``_MISS``, or None for "not looked up".

        Sync and allocation-cheap, so the ~2 Hz metadata poll can call it.
        """
        key = query_key(query)
        hit = self._hits.get(key)
        if hit is not None:
            self._hits.move_to_end(key)  # LRU touch
            return hit
        expires = self._misses.get(key)
        if expires is not None and time.monotonic() < expires:
            return _MISS
        return None

    async def async_lookup(self, query: TrackQuery) -> LibraryEntry | None:
        """Match a playing song to a library track (building the index if needed)."""
        if not query.title:
            return None
        cached = self.cached(query)
        if cached is not None:
            return None if cached is _MISS else cached
        async with self._lock:
            # Another caller may have resolved this song while we waited.
            cached = self.cached(query)
            if cached is not None:
                return None if cached is _MISS else cached
            if self._index is None or time.monotonic() - self._built_at > _INDEX_TTL_S:
                await self._build()
            entry = best_match(query, self._index or {})
            key = query_key(query)
            if entry is None:
                self._misses[key] = time.monotonic() + _MISS_TTL_S
                if len(self._misses) > _MEMO_MAX:
                    now = time.monotonic()
                    self._misses = {
                        k: exp for k, exp in self._misses.items() if exp > now
                    }
                _LOGGER.debug(
                    "No Music Assistant library track matches %r by %r (%ss)",
                    query.title, query.artist, query.duration,
                )
                return None
            self._hits[key] = entry
            self._hits.move_to_end(key)
            while len(self._hits) > _MEMO_MAX:
                self._hits.popitem(last=False)
            _LOGGER.info(
                "Matched %r by %r to the library track %s",
                query.title, query.artist, entry.signature,
            )
            return entry

    async def _build(self) -> None:
        """(Re)enumerate the MA library. Runs under the lock, at most per TTL."""
        mass = _find_mass_client(self._hass)
        music = getattr(mass, "music", None) if mass is not None else None
        if music is None or not hasattr(music, "get_library_tracks"):
            _LOGGER.debug("Library index: Music Assistant library is not available")
            self._index = self._index or {}
            self._built_at = time.monotonic()
            return
        entries: list[LibraryEntry] = []
        async for track in _iter_library_tracks(music):
            try:
                artist = _media_item_artist(track)
                # The SAME signature library_prewarm_items() stores its maps
                # under — that parity is the whole point of the match.
                signature = track_signature(
                    getattr(track, "uri", None), artist, getattr(track, "name", None)
                )
                if not signature:
                    continue
                entries.append(
                    LibraryEntry(
                        signature=signature,
                        title=getattr(track, "name", None),
                        artist=artist,
                        album=_media_item_album(track),
                        duration=getattr(track, "duration", None),
                        # May be None: the signature alone can still hit a map
                        # cached on disk from a Music Assistant playback.
                        url=library_track_url(track, self._subsonic),
                    )
                )
            except Exception:  # noqa: BLE001 - skip any malformed item
                _LOGGER.debug("Library index: skipping a malformed track", exc_info=True)
        self._index = build_index(entries)
        self._misses.clear()  # a rebuild may well have added the missing songs
        self._built_at = time.monotonic()
        _LOGGER.info("Indexed %d Music Assistant library tracks for metadata matching", len(entries))


def library_index(hass: HomeAssistant, subsonic: SubsonicCfg = None) -> MaLibraryIndex:
    """The shared library index, rebuilt if the library credentials changed."""
    store = hass.data.setdefault(DOMAIN, {})
    index = store.get(DATA_LIBRARY_INDEX)
    if index is None or index.subsonic != subsonic:
        index = MaLibraryIndex(hass, subsonic)
        store[DATA_LIBRARY_INDEX] = index
    return index


def _ma_player_codec(player) -> str:
    """The output codec a Music Assistant player is configured to stream.

    Defaults to flac (MA's default). Strips any PCM parameter suffix and falls
    back gracefully across MA versions / config shapes.
    """
    try:
        config = getattr(player, "config", None)
        if config is not None and hasattr(config, "get_value"):
            codec = config.get_value("output_codec", default="flac")
            if codec:
                return str(codec).split(";", 1)[0].strip() or "flac"
    except Exception:  # noqa: BLE001 - defensive across MA versions
        pass
    return "flac"


class PcmDecoder:
    """Wraps an ffmpeg subprocess decoding a URL to s16le PCM.

    ``channels=1`` is the classic mono tap. ``channels=2`` decodes stereo for
    the pan feature; :meth:`read_hop` still returns the mono mid — identical
    to what ``-ac 1`` produced — so every downstream consumer is unchanged,
    and :meth:`read_hop_pair` exposes the (L, R) pair. Mono material decoded
    at 2 channels duplicates L=R, so pan degrades safely to zero.
    """

    def __init__(
        self,
        ffmpeg_bin: str,
        sample_rate: int = ANALYSIS_SAMPLE_RATE,
        channels: int = 1,
    ) -> None:
        self._ffmpeg = ffmpeg_bin
        self._sr = sample_rate
        self._channels = max(1, min(2, channels))
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task | None = None
        self._last_err = ""

    async def start(self, url: str, offset: float = 0.0) -> None:
        await self.stop()
        self._last_err = ""
        args = [self._ffmpeg, "-nostdin", "-loglevel", "error", *FFMPEG_PROTOCOL_ARGS]
        if offset > 0.05:
            args += ["-ss", f"{offset:.3f}"]
        args += [
            "-i", url,
            "-vn", "-ac", str(self._channels), "-ar", str(self._sr),
            "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
        ]
        _LOGGER.debug(
            "ffmpeg decode: %s -i %s (ss=%.2f)", self._ffmpeg, redact_url(url), offset
        )
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            _LOGGER.error("ffmpeg binary %r not found; cannot decode audio", self._ffmpeg)
            self._proc = None
            return
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Keep stderr flowing (a damaged stream logs a line per bad frame, and a
        full pipe would stall the decode) and remember the last line."""
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(4096):
            lines = chunk.decode(errors="replace").strip().splitlines()
            if lines:
                self._last_err = lines[-1]

    async def _log_stderr_if_failed(self) -> None:
        """If ffmpeg exited immediately, surface its error output."""
        proc = self._proc
        if proc is None or proc.returncode is None:
            return
        if self._stderr_task is not None:
            await self._stderr_task  # ffmpeg exited, so stderr hits EOF promptly
        if self._last_err:
            _LOGGER.warning("ffmpeg could not open the stream: %s", self._last_err)

    async def read_hop(self) -> np.ndarray | None:
        """Read one hop of mono float32 samples (-1..1), or None at stream end.

        A stereo decoder returns the mid (L+R)/2 — the same signal ``-ac 1``
        would have produced — preserving the mono-parity invariant.
        """
        pair = await self.read_hop_pair()
        if pair is None:
            return None
        l, r = pair
        if l is r:  # mono decoder: no copy, no arithmetic
            return l
        return 0.5 * (l + r)

    async def read_hop_pair(self) -> tuple[np.ndarray, np.ndarray] | None:
        """Read one hop as an (L, R) pair (mono decoders return L is R)."""
        if self._proc is None or self._proc.stdout is None:
            return None
        need = _HOP_BYTES * self._channels
        try:
            raw = await self._proc.stdout.readexactly(need)
        except asyncio.IncompleteReadError as err:
            raw = err.partial
            if len(raw) < need:
                await self._log_stderr_if_failed()
                return None
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        if self._channels == 1:
            return samples, samples
        return samples[0::2], samples[1::2]

    async def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        except ProcessLookupError:
            pass


class MusicAssistantSource:
    """Position-locked audio tap for a Music Assistant-backed media player."""

    def __init__(
        self,
        hass: HomeAssistant,
        entity_id: str,
        ffmpeg_bin: str,
        latency_ms: int = 0,
    ) -> None:
        self._hass = hass
        self._entity_id = entity_id
        self._latency = latency_ms / 1000.0
        # Stereo decode: pan (L/R spatial mapping) rides alongside the mono
        # mid analysis; costs ~44 KB/s extra pipe bandwidth, nothing else.
        self._decoder = PcmDecoder(ffmpeg_bin, channels=2)
        self._frame_period = ANALYSIS_HOP / ANALYSIS_SAMPLE_RATE

        self._track_id: str | None = None  # stream identity (drives decoder resync)
        self._song_id: str | None = None  # display identity (album-art / tempo reset)
        self._meta_ts = 0.0  # last periodic metadata refresh (monotonic)
        self._album_art_url: str | None = None
        self._is_live = False
        self._decode_start_pos = 0.0  # track position at decoder start
        self._frames_emitted = 0
        self._wall0 = 0.0
        self._last_resync_check = 0.0
        self._last_drift_resync = 0.0
        self._drift_streak = 0
        self._mass_cache = None
        self._mass_cache_ts = 0.0
        self._analyzer = Analyzer()
        # Remember the MA stream variant (flow/single + codec) that decoded, so a
        # resync on the next track rebuilds the same working URL shape.
        self._ma_kind: str | None = None
        self._ma_fmt: str | None = None
        self._cand_meta: dict[str, tuple[str, str]] = {}
        # A Radio Browser station _resolve() wants looked up (it can't await).
        self._rb_wanted: str | None = None

    @property
    def entity_id(self) -> str:
        return self._entity_id

    @property
    def album_art_url(self) -> str | None:
        return self._album_art_url

    @property
    def track_id(self) -> str | None:
        # The coordinator uses this to detect song changes (album-art re-extract,
        # tempo reset). Report the per-song id, not the constant flow-stream URL.
        return self._song_id or self._track_id

    @property
    def playback_lead_ms(self) -> int:
        """How far the decoded analysis runs ahead of the audible sound.

        The decoder is started at ``info.position + latency`` and paced from
        ``_wall0``, so the analyser leads the speakers by exactly ``latency``.
        Reporting it lets the coordinator hold frames for (lead - light
        pipeline) instead of falling back to the generic buffer — which, for
        this source, was a systematic ~150 ms late bias that auto timing could
        not see, because it measured the deviation from a lead the delay path
        was not actually using.
        """
        return int(round(self._latency * 1000.0))

    @property
    def decoded_position(self) -> float | None:
        """Song position (s) the analyser has decoded to, or None before a track.

        This is the analyser's own playhead (decoder start + paced frames), used
        by the timing calibrator against the player's reported audible position
        to estimate the startup offset. Distinct from ``analysis_position`` on
        the map source; the live tap has no such property, so callers fall back.
        """
        if self._track_id is None:
            return None
        return self._decode_start_pos + self._frames_emitted * self._frame_period

    async def read_frame(self) -> AnalysisFrame | None:
        """Read the next paced hop and turn it into analysis features."""
        pair = await self.read_hop_pair()
        if pair is None:
            return None
        # Keep the display metadata (song id + album art) current so colours follow
        # track changes even within a continuous flow stream, where the decoder
        # never resyncs. Throttled; the decode path stays hot.
        now = time.monotonic()
        if now - self._meta_ts > 1.0:
            self._meta_ts = now
            self._refresh_meta()
        return self._analyzer.push_stereo(*pair)

    def _refresh_meta(self) -> None:
        """Update the per-song id and album art from the player's live state."""
        state = self._hass.states.get(self._entity_id)
        if state is None:
            return
        attrs = state.attributes
        self._song_id = self._song_signature(attrs) or self._song_id
        art = self._current_image_url(attrs)
        if art:
            self._album_art_url = art

    def _current_image_url(self, attrs) -> str | None:
        """Current album-art URL: MA's image_url if available, else entity_picture."""
        mass = self._mass_client()
        player_id = self._mass_player_id()
        if mass is not None and player_id is not None:
            try:
                player = mass.players.get(player_id)
                media = getattr(player, "current_media", None)
                img = getattr(media, "image_url", None) if media else None
                if img:
                    return img
            except Exception:  # noqa: BLE001 - defensive across MA versions
                pass
        pic = attrs.get("entity_picture")
        return self._absolute_url(pic) if pic else None

    def _mass_player_id(self) -> str | None:
        """The MA player id is the HA entity's unique id."""
        entry = er.async_get(self._hass).async_get(self._entity_id)
        return entry.unique_id if entry else None

    def _mass_client(self):
        """Best-effort lookup of the Music Assistant client (cached ~30s)."""
        now = time.monotonic()
        if self._mass_cache is not None and now - self._mass_cache_ts < 30.0:
            return self._mass_cache
        self._mass_cache = _find_mass_client(self._hass)
        self._mass_cache_ts = now
        return self._mass_cache

    def _ha_position(self) -> tuple[float, bool]:
        """Return (estimated position seconds, is_playing) from HA state."""
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state not in ("playing", "paused"):
            return 0.0, False
        pos = state.attributes.get("media_position")
        if pos is None:
            return 0.0, state.state == "playing"
        updated = state.attributes.get("media_position_updated_at")
        extra = 0.0
        if state.state == "playing" and updated is not None:
            extra = (dt_util.utcnow() - updated).total_seconds()
        return float(pos) + max(0.0, extra), state.state == "playing"

    def _resolve(self) -> TrackInfo | None:
        """Resolve the current track's tappable stream URL + position.

        Preference order for a decodable HTTP URL:
          1. ``player.current_media.uri`` (MA's re-encoded stream — universal).
          2. the active queue item's ``streamdetails.path`` (works for local /
             URL / radio providers).
          3. the HA ``media_content_id`` if it happens to be HTTP.
        """
        self._rb_wanted = None
        position, playing = self._ha_position()
        if not playing:
            _LOGGER.debug("[%s] not playing; no audio source", self._entity_id)
            return None

        state = self._hass.states.get(self._entity_id)
        attrs = state.attributes if state else {}
        is_live = attrs.get("media_duration") in (None, 0)

        stream_url: str | None = None
        alt_urls: list[str] = []
        source_desc = "none"
        album_art: str | None = None
        track_id: str | None = attrs.get("media_content_id")

        mass = self._mass_client()
        player_id = self._mass_player_id()
        # Captured for the failure WARNING so a single log line shows exactly
        # what Music Assistant exposed (no need to enable debug logging).
        diag: dict[str, object] = {"mass": mass is not None, "player_id": player_id}
        _LOGGER.debug(
            "[%s] resolve: mass_client=%s player_id=%s",
            self._entity_id, "found" if mass else "MISSING", player_id,
        )
        if mass is not None and player_id is not None:
            try:
                player = mass.players.get(player_id)
                media = getattr(player, "current_media", None)
                uri = getattr(media, "uri", None) if media else None
                base_url = getattr(getattr(mass, "server_info", None), "base_url", None)
                custom = getattr(media, "custom_data", None) if media else None
                diag.update(
                    base_url=bool(base_url),
                    uri=uri,
                    source_id=getattr(media, "source_id", None) if media else None,
                    queue_item_id=getattr(media, "queue_item_id", None) if media else None,
                    custom_keys=sorted((custom or {}).keys()) if custom else None,
                    active_source=getattr(player, "active_source", None) if player else None,
                )
                _LOGGER.debug(
                    "[%s] player=%s server=%s current_media: uri=%r media_type=%r "
                    "source_id=%r queue_item_id=%r custom_data=%r",
                    self._entity_id, "found" if player else "None", base_url, uri,
                    getattr(media, "media_type", None) if media else None,
                    getattr(media, "source_id", None) if media else None,
                    getattr(media, "queue_item_id", None) if media else None,
                    getattr(media, "custom_data", None) if media else None,
                )
                candidates: list[str] = []
                if media is not None:
                    album_art = getattr(media, "image_url", None)
                    track_id = uri or track_id
                    if uri and uri.startswith(("http://", "https://")):
                        # FLOW_STREAM/announcement media already carry the http URL.
                        candidates.append(uri)
                    # MA's own stream URL(s) — covers snapcast/pipe/squeezelite and
                    # any player whose current_media.uri is a provider URI.
                    candidates += self._ma_stream_candidates(media, player, base_url, player_id)
                # Fallback: the queue item's provider stream path.
                if player is not None:
                    src = getattr(player, "active_source", None)
                    queue = mass.player_queues.get(src) if src else None
                    item = getattr(queue, "current_item", None)
                    sd = getattr(item, "streamdetails", None)
                    path = getattr(sd, "path", None)
                    diag.update(
                        sd_path=path,
                        sd_provider=getattr(sd, "provider", None) if sd else None,
                        sd_item_id=getattr(sd, "item_id", None) if sd else None,
                        candidates=len(candidates),
                    )
                    _LOGGER.debug("[%s] queue streamdetails.path=%r", self._entity_id, path)
                    if isinstance(path, str) and path.startswith(("http://", "https://")):
                        candidates.append(path)
                    # Auto-discover any decodable HTTP URL MA exposes elsewhere
                    # (the resolved provider stream URL isn't always on .path,
                    # e.g. OpenSubsonic). open() validates each by decoding, so a
                    # non-audio URL is simply skipped. Album art is excluded.
                    for obj in (sd, item, media):
                        for u in iter_http_urls(obj):
                            if u != album_art and u not in candidates:
                                candidates.append(u)
                    for u in mapping_stream_urls(getattr(item, "media_item", None)):
                        if u not in candidates:
                            candidates.append(u)
                    rb = None if candidates else radiobrowser_uuid(
                        sd, getattr(item, "media_item", None)
                    )
                    if rb:
                        hit = _RB_CACHE.get(rb)
                        if hit is None or hit[0] < time.monotonic():
                            self._rb_wanted = rb  # _resolve_async looks it up
                        if hit is not None:
                            candidates += hit[1]  # stale is fine while it refreshes
                    if not candidates:
                        # Nothing usable: capture the full object shapes so the
                        # failure WARNING reveals where a URL/session id lives.
                        diag["sd_attrs"] = attr_summary(sd)
                        diag["item_attrs"] = attr_summary(item)
                        diag["media_attrs"] = attr_summary(media)
                        diag["queue_attrs"] = attr_summary(queue)
                if candidates:
                    seen: set[str] = set()
                    candidates = [u for u in candidates if not (u in seen or seen.add(u))]
                    stream_url = candidates[0]
                    alt_urls = candidates[1:]
                    source_desc = "ma-stream"
            except Exception as err:  # noqa: BLE001 - defensive across MA versions
                _LOGGER.debug("[%s] MA client lookup failed: %s", self._entity_id, err)

        if album_art is None and attrs.get("entity_picture"):
            album_art = self._absolute_url(attrs["entity_picture"])
        if stream_url is None:
            content = attrs.get("media_content_id")
            if content and content.startswith(("http://", "https://")):
                stream_url, source_desc = content, "media_content_id"

        if not stream_url:
            if self._rb_wanted:
                return None  # _resolve_async looks the station up and asks again
            # Expected for providers/players that don't expose a tappable stream
            # (Music Assistant 2.10+ keeps the queue session id server-internal,
            # and some players rebuild current_media from the device): the
            # offline track-map takes over, or the metadata animation does. This
            # runs on every background upgrade probe, so keep it at DEBUG — the
            # coordinator logs the user-facing explanation once per track.
            _LOGGER.debug(
                "[%s] no live audio tap for %r; using the offline track-map "
                "(or a generic animation if the track isn't analysable)",
                self._entity_id, attrs.get("media_content_id"),
            )
            _LOGGER.debug("[%s] Music Assistant exposed: %s", self._entity_id, diag)
            return None

        _LOGGER.debug(
            "[%s] resolved stream via %s: %s (+%d alt) (pos=%.1fs live=%s)",
            self._entity_id, source_desc, stream_url, len(alt_urls), position, is_live,
        )
        return TrackInfo(
            stream_url=stream_url,
            position=position,
            track_id=track_id or stream_url,
            song_id=self._song_signature(attrs) or track_id or stream_url,
            album_art_url=album_art,
            is_live=bool(is_live),
            alt_urls=alt_urls,
        )

    async def _resolve_async(self) -> TrackInfo | None:
        """``_resolve`` plus the one lookup it cannot do itself (Radio Browser)."""
        info = self._resolve()
        if self._rb_wanted and self._rb_wanted not in _RB_INFLIGHT:
            if info is None:
                await _radiobrowser_lookup(self._hass, self._rb_wanted)
                info = self._resolve()  # now served from _RB_CACHE
            else:  # playing on a stale URL: refresh without stalling the show
                self._hass.async_create_background_task(
                    _radiobrowser_lookup(self._hass, self._rb_wanted),
                    "hue_music_sync_radiobrowser",
                )
        return info

    @staticmethod
    def _song_signature(attrs) -> str:
        """A per-song id that changes even across a continuous flow stream.

        Music Assistant serves a single continuous flow-stream URL whose uri /
        media_content_id stays constant across tracks, so keying track changes on
        the stream URL alone freezes the album-art colours (and tempo reset) on
        the first song. Folding in title+artist gives an id that changes every
        song — the same trick the Snapcast source uses.
        """
        return "|".join(
            str(attrs[k])
            for k in ("media_content_id", "media_artist", "media_title")
            if attrs.get(k)
        )

    def _ma_stream_candidates(self, media, player, base_url, player_id) -> list[str]:
        """Build MA stream URLs to try, best-guess first.

        Mirrors the server's ``resolve_stream_url``:
        ``{base}/{flow|single}/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{codec}``

        The flow-vs-single choice is the *player's* flow mode (squeezelite and
        other gapless-incapable players stream the whole queue as one flow), and
        the extension is the player's configured output codec — not always flac.
        Because we can't always read those exactly across MA versions, we emit a
        small ordered set of variants and let the first one that decodes win.
        """
        if not base_url:
            return []
        custom = getattr(media, "custom_data", None) or {}
        session_id = custom.get("session_id")
        queue_id = getattr(media, "source_id", None)
        queue_item_id = getattr(media, "queue_item_id", None)
        if not (session_id and queue_id and queue_item_id):
            return []

        prefer = (self._ma_kind, self._ma_fmt) if self._ma_kind and self._ma_fmt else None
        variants = ma_stream_variants(
            base_url, session_id, queue_id, queue_item_id, player_id,
            flow_mode=bool(getattr(player, "flow_mode", False)),
            codec=_ma_player_codec(player),
            prefer=prefer,
        )
        self._cand_meta = {url: (kind, fmt) for kind, fmt, url in variants}
        urls = [url for _kind, _fmt, url in variants]
        _LOGGER.debug(
            "[%s] MA stream candidates: %s",
            self._entity_id, [redact_url(u) for u in urls],
        )
        return urls

    def _absolute_url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        try:
            base = self._hass.config.internal_url or self._hass.config.external_url or ""
        except Exception:  # noqa: BLE001
            base = ""
        return f"{base.rstrip('/')}{path}" if base else path

    async def open(self) -> bool:
        """Resolve, start decoding, and confirm real audio actually flows.

        Returning False (no URL, or the URL won't decode) lets the coordinator
        fall back to the metadata source.
        """
        info = await self._resolve_async()
        if info is None:
            return False
        # Try the primary URL then each alternate until one actually decodes
        # (handles flow-vs-single and output-codec differences between players).
        for url in [info.stream_url, *info.alt_urls]:
            await self._begin(info, url)
            try:
                first = await asyncio.wait_for(self._decoder.read_hop(), timeout=5.0)
            except asyncio.TimeoutError:
                first = None
            if first is not None:
                meta = self._cand_meta.get(url)
                if meta is not None:
                    self._ma_kind, self._ma_fmt = meta  # reuse this variant on resync
                if url != info.stream_url:
                    _LOGGER.info(
                        "[%s] using alternate stream variant %s",
                        self._entity_id, redact_url(url),
                    )
                self._analyzer.push(first)
                self._frames_emitted += 1
                return True
            await self._decoder.stop()
        _LOGGER.warning(
            "[%s] resolved stream(s) but none decoded; falling back", self._entity_id
        )
        return False

    async def _begin(self, info: TrackInfo, url: str | None = None) -> None:
        url = url or info.stream_url
        self._track_id = info.track_id
        self._song_id = info.song_id
        self._album_art_url = info.album_art_url
        self._is_live = info.is_live
        start = 0.0 if info.is_live else max(0.0, info.position + self._latency)
        self._decode_start_pos = start
        self._frames_emitted = 0
        self._wall0 = time.monotonic()
        self._last_resync_check = self._wall0
        self._analyzer.reset()
        await self._decoder.start(url, start)
        _LOGGER.info(
            "Music sync tapping %s audio: %s (from %.1fs)",
            self._entity_id, redact_url(url), start,
        )

    async def read_hop(self) -> np.ndarray | None:
        """Return the next paced mono hop (mid of the stereo pair)."""
        pair = await self.read_hop_pair()
        if pair is None:
            return None
        left, right = pair
        return left if left is right else 0.5 * (left + right)

    async def read_hop_pair(self) -> tuple[np.ndarray, np.ndarray] | None:
        """Return the next paced (L, R) hop, resyncing on drift/track-change.

        Returns None when playback has stopped (caller should idle).
        """
        now = time.monotonic()
        if now - self._last_resync_check >= _RESYNC_POLL_S:
            self._last_resync_check = now
            if not await self._maybe_resync():
                return None

        pair = await self._decoder.read_hop_pair()
        if pair is None:
            # Stream ended (track boundary); try to pick up the next track.
            if await self._maybe_resync(force=True):
                pair = await self._decoder.read_hop_pair()
            if pair is None:
                return None

        # Pace to wall clock so we don't outrun real playback.
        self._frames_emitted += 1
        target = self._wall0 + self._frames_emitted * self._frame_period
        delay = target - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        return pair

    async def _maybe_resync(self, force: bool = False) -> bool:
        """Restart the decoder if the track changed or position drifted.

        Returns False if nothing is playing. Drift-only restarts are rate
        limited with a growing cooldown: a player that reports a jumpy
        ``media_position`` (some MA providers) would otherwise restart ffmpeg
        on every poll, muting the tap far more than the drift itself would.
        Track changes and end-of-stream restarts are never delayed.
        """
        info = await self._resolve_async()
        if info is None:
            return False
        decoded_pos = self._decode_start_pos + self._frames_emitted * self._frame_period
        track_changed = info.track_id != self._track_id
        drift = abs(info.position + self._latency - decoded_pos)
        if force or track_changed or (not self._is_live and drift > _DRIFT_RESYNC_S):
            if not force and not track_changed:
                now = time.monotonic()
                since = now - self._last_drift_resync
                gap = min(
                    _DRIFT_COOLDOWN_MAX_S,
                    _DRIFT_COOLDOWN_S * (2 ** self._drift_streak),
                )
                if since < gap:
                    return True  # keep playing; re-evaluate after the cooldown
                # Back-to-back drift restarts escalate the cooldown; a quiet
                # stretch resets it.
                self._drift_streak = (
                    min(self._drift_streak + 1, 4)
                    if since < _DRIFT_STREAK_RESET_S
                    else 0
                )
                self._last_drift_resync = now
            else:
                self._drift_streak = 0
            _LOGGER.debug(
                "Resync %s (changed=%s drift=%.2fs)", self._entity_id, track_changed, drift
            )
            await self._begin(info)
        return True

    async def close(self) -> None:
        await self._decoder.stop()
