# Players and libraries

Hue Synco follows a media player in Home Assistant and picks the best audio source it can get for it. Music Assistant players are preferred.

## Player support

**Any Music Assistant player works out of the box.** The integration picks the best audio strategy automatically and upgrades live when a better one becomes available:

| Player type | Audio source |
|---|---|
| **Sendspin** | Position-locked decoding of the track's stream: real live audio, full beat accuracy, and an exact playhead from Sendspin's own synchronised clock |
| **Squeezelite / Slimproto** | Position-locked stream decoding (re-syncs on drift) |
| **AirPlay, Chromecast, Sonos, DLNA, ESPHome, groups** | Pre-analysed track map for full beat accuracy, when the provider exposes a decodable audio URL |
| **Streaming providers (Apple Music, Spotify, …)** | A **beat grid seeded from Music Assistant's preview analysis**: real tempo, beat phase and downbeats, with the metadata animation supplying the visuals (see below) |
| **Any player at all** | Metadata fallback: a gentle animation, upgraded to a real source automatically the moment one becomes tappable |
| Snapcast-backed players *(experimental and legacy)* | Real-time stream tap with automatic buffer alignment, see [legacy sources](#experimental-and-legacy-audio-sources) |

The followed player can be **pinned per area** (from the card's player dropdown or the `set_options` service) or left on auto.

## Streaming services through Music Assistant

Music Assistant 2.10 and newer deliberately keep a queue's stream session id on the server, so an integration outside Music Assistant cannot fetch the audio of the currently playing track — for any player type. A streaming provider's library entry is a catalogue web page rather than an audio file, so there is nothing to decode locally either.

What Hue Synco does in that situation: on a track it has no audio for, it asks Music Assistant for its **30-second preview of that track** (`music/tracks/preview`), decodes it and analyses the rhythm with the same offline beat tracker used for full track maps. That gives the song's tempo, beat phase and bar fold; the beat grid is then extended at the measured tempo across the whole track and the metadata animation keeps supplying the visuals. In the log this appears as *"beat grid seeded from Music Assistant's preview analysis"*.

What this tier is not:

- **No spectrum map, sections or song palette** — only the beats are scheduled. The lights react to the real beat; the colours remain the metadata animation's gentle drift / album art.
- **Constant tempo is assumed** after the preview. That holds for almost all produced music; live recordings and tracks that change tempo will drift.
- **Only Music Assistant's own preview** (played from the start of the track) is used. A provider-supplied preview such as Spotify's chorus clip has no usable phase relative to the track start, so it is skipped.
- If Music Assistant cannot produce a preview for the track, or the preview's rhythm does not lock, the plain metadata animation remains.

For full-spectrum, whole-track sync on a streaming service, either add an OpenSubsonic/Navidrome library or let the provider expose a decodable URL; for local libraries use a path Home Assistant can reach.

## Navidrome and OpenSubsonic libraries

Point Hue Synco at your **Navidrome or any OpenSubsonic** server (library URL and login in the integration options) and it fetches and analyses your library directly.

When Music Assistant offers a player's stream for tapping, Hue Synco uses it. Otherwise it matches the track to your library, decodes it from the server and analyses it into a cached track map. That is how a **Sendspin** player streaming from OpenSubsonic reacts with full beat accuracy.

Run **Analyse library** once to pre-warm the whole catalogue so every song reacts from its first beat (see [Controls](controls.md#library-device) and [Services and options](services-and-options.md)).

## Experimental and legacy audio sources

Hue Synco began life around Snapcast and Squeezelite before focusing on Music Assistant players. These paths still work and stay available for setups that use them. They are optional and see lighter testing:

- **Snapcast tap**: when a Snapcast server host is configured *and* the followed Music Assistant player is Snapcast-backed, the live stream is tapped directly with automatic buffer alignment. It is the most latency-accurate source, and you run snapserver yourself.
- **OpenSubsonic / Navidrome**: when a player's stream URL is out of reach (for example Sendspin with an OpenSubsonic provider), the integration builds the standard `/rest/stream` request itself from your library URL and login and decodes that. The library pre-analysis uses it too.
  - A bare address defaults to **https://**. For a plain HTTP server on your LAN, write `http://` explicitly.
