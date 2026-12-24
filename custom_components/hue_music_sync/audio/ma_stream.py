"""Pure helpers for Music Assistant stream/player logic (no HA imports).

Kept separate from :mod:`source` (which depends on Home Assistant) so the
URL-variant and provider logic can be unit-tested on their own.
"""

from __future__ import annotations

import uuid
from urllib.parse import urlsplit

from .subsonic import is_subsonic_provider, subsonic_stream_url

# A Music Assistant ProviderMapping's ``url`` is documented as the link to the
# provider's *details page*, not audio. Streaming providers point it at a web
# page (music.apple.com, open.spotify.com, ...), which ffmpeg cannot decode;
# a few file/stream providers point it at the real audio instead. Accept a
# mapping URL only when it actually looks like an audio resource, so offline
# analysis never tries to decode a catalogue page.
_AUDIO_URL_SUFFIXES = (
    ".mp3", ".flac", ".m4a", ".mp4", ".aac", ".ogg", ".oga", ".opus", ".wav",
    ".wma", ".aiff", ".aif", ".alac", ".mka", ".mkv", ".webm", ".ape", ".wv",
)
# Providers whose mapping URL is a direct stream endpoint even when it carries
# no file extension (e.g. Jellyfin's /Audio/<id>/universal).
_DIRECT_AUDIO_PROVIDER_DOMAINS = frozenset({"jellyfin", "ibroadcast", "audiobookshelf"})


def is_audio_url(url, provider_domain: str | None = None) -> bool:
    """True when ``url`` plausibly points at playable audio, not a web page.

    Used where a URL would be handed straight to ffmpeg ahead of playback
    (library pre-warm, offline map resolution). A wrong guess there costs a
    decode attempt per track — for an Apple Music library that is thousands of
    failures — so a provider's details-page URL is rejected up front. Deferred
    candidates that are probed at playback time are still validated by
    decoding, so a stream URL missing an extension is only rejected in these
    pre-analysis paths.
    """
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    if provider_domain and str(provider_domain).lower() in _DIRECT_AUDIO_PROVIDER_DOMAINS:
        return True
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False
    return path.endswith(_AUDIO_URL_SUFFIXES)


def iter_http_urls(obj):
    """Yield http(s) URL strings found on an MA object's public attributes.

    Music Assistant exposes the resolved provider stream URL in different fields
    across providers/versions (for OpenSubsonic, for instance, it is not on
    ``streamdetails.path``). Rather than guess the field name, scan the object's
    attributes (and one level of nested dicts) and let the decode-probe in
    ``MusicAssistantSource.open()`` validate which URL is real, decodable audio.
    Pure (operates on any object via ``vars``), so it is unit-tested here.
    """
    if obj is None:
        return
    try:
        attrs = vars(obj)
    except TypeError:
        return
    for key, val in attrs.items():
        if key.startswith("_"):
            continue
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            yield val
        elif isinstance(val, dict):
            for vv in val.values():
                if isinstance(vv, str) and vv.startswith(("http://", "https://")):
                    yield vv


def mapping_stream_urls(media_item) -> list[str]:
    """Stream URLs a media item's provider mappings carry in ``details``.

    Saved TuneIn radio stations reach the client with ``streamdetails.path``
    unset; the station's stream URL is only on its provider mapping's
    ``details``. (``url`` there is the provider's web page, so it is skipped.)
    """
    mappings = getattr(media_item, "provider_mappings", None) or []
    return [
        d for pm in mappings
        if isinstance(d := getattr(pm, "details", None), str)
        and d.startswith(("http://", "https://"))
    ]


def radiobrowser_uuid(streamdetails, media_item) -> str | None:
    """The Radio Browser station UUID of the playing item, or None.

    Music Assistant resolves Radio Browser stream URLs server side only, so the
    client sees just this id. Validated as a UUID because it goes into a URL.
    """
    item_id = None
    if str(getattr(streamdetails, "provider", None) or "").startswith("radiobrowser"):
        item_id = getattr(streamdetails, "item_id", None)
    if not item_id:
        for pm in getattr(media_item, "provider_mappings", None) or []:
            if getattr(pm, "provider_domain", None) == "radiobrowser":
                item_id = getattr(pm, "item_id", None)
                break
    try:
        return str(uuid.UUID(str(item_id))) if item_id else None
    except ValueError:
        return None


def radiobrowser_stream_urls(stations) -> list[str]:
    """``url_resolved`` then ``url`` of a Radio Browser ``byuuid`` reply."""
    if not isinstance(stations, list) or not stations or not isinstance(stations[0], dict):
        return []
    urls: list[str] = []
    for key in ("url_resolved", "url"):
        u = stations[0].get(key)
        if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in urls:
            urls.append(u)
    return urls


def library_track_url(track, subsonic) -> str | None:
    """A decodable URL for an MA library Track (for offline pre-analysis).

    Prefers an (Open)Subsonic provider mapping built into a ``/rest/stream`` URL
    (the reliable path for a Navidrome library), then any direct-audio URL the
    track's provider mappings expose. A provider mapping whose ``url`` is a
    details web page (Apple Music, Spotify, ...) is skipped: ffmpeg cannot
    decode it, and passing it to the pre-warm produced a failure for every
    track in a streaming library. ``subsonic`` is ``(url, user, password)`` or
    None. Pure, so it is unit-tested.
    """
    mappings = getattr(track, "provider_mappings", None) or []
    for pm in mappings:
        prov = getattr(pm, "provider_domain", None) or getattr(pm, "provider_instance", None)
        if subsonic and is_subsonic_provider(prov):
            url = subsonic_stream_url(*subsonic, getattr(pm, "item_id", None))
            if url:
                return url
        u = getattr(pm, "url", None)
        if is_audio_url(u, prov):
            return u
    for u in iter_http_urls(track):
        if is_audio_url(u):
            return u
    return None


def as_track_list(result) -> list:
    """Coerce an MA library response (a list, or a paged object) into a list."""
    if result is None:
        return []
    if isinstance(result, list):
        return result
    for attr in ("items", "tracks", "data"):
        val = getattr(result, attr, None)
        if isinstance(val, list):
            return val
    try:
        return list(result)
    except TypeError:
        return []


def attr_summary(obj) -> dict:
    """Compact ``{attr: short-repr}`` of an object's public attributes (for logs)."""
    if obj is None:
        return {}
    try:
        attrs = vars(obj)
    except TypeError:
        return {}
    out: dict[str, str] = {}
    for k, v in attrs.items():
        if k.startswith("_"):
            continue
        r = repr(v)
        out[k] = r if len(r) <= 160 else r[:160] + "..."
    return out


def is_snapcast_backed(provider: str | None) -> bool:
    """Whether the snapcast tap may be used for a player of this MA provider.

    The snapserver's stream resolver has a deliberate fallback to "the playing
    stream" (MA's snapcast stream ids don't always contain the player uid), so
    pointing it at a non-snapcast player (Sendspin, squeezelite, AirPlay...)
    while *any* snapcast stream is live would sync the lights to the wrong
    room's audio. Unknown providers stay eligible so exotic MA versions where
    the lookup fails keep the legacy behaviour.
    """
    return provider is None or "snap" in provider.lower()


def ma_stream_variants(
    base_url: str | None,
    session_id: str | None,
    queue_id: str | None,
    queue_item_id: str | None,
    player_id: str | None,
    *,
    flow_mode: bool,
    codec: str,
    prefer: tuple[str, str] | None = None,
) -> list[tuple[str, str, str]]:
    """Ordered ``(kind, codec, url)`` MA stream variants to try, best first.

    Mirrors the server's ``resolve_stream_url``::

        {base}/{flow|single}/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{codec}

    The flow-vs-single choice is the *player's* flow mode (squeezelite and other
    gapless-incapable players stream the whole queue as one flow), and the
    extension is the player's configured output codec — not always flac. We emit
    a small ordered set (player's best guess, then the other kind, each in the
    player's codec then flac) and let the first that decodes win. ``prefer`` puts
    a previously-working ``(kind, codec)`` first so a resync reuses it.
    """
    if not (base_url and session_id and queue_id and queue_item_id and player_id):
        return []
    primary = "flow" if flow_mode else "single"
    other = "single" if flow_mode else "flow"

    pairs: list[tuple[str, str]] = []
    if prefer is not None:
        pairs.append(prefer)
    for kind in (primary, other):
        for fmt in (codec, "flac"):
            if (kind, fmt) not in pairs:
                pairs.append((kind, fmt))

    base = base_url.rstrip("/")
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for kind, fmt in pairs:
        url = f"{base}/{kind}/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}"
        if url not in seen:
            seen.add(url)
            out.append((kind, fmt, url))
    return out
