## Beta: beat-synced lights for streaming libraries on Music Assistant 2.10+

This beta is a targeted test build for #20 (Apple Music via Music Assistant on a Sonos). **Beta software** — expect rough edges; the released 1.62.x version is unchanged for everyone else.

### What changed

Music Assistant 2.10 no longer exposes a queue's stream session id to clients, so Hue Synco cannot fetch a stream for the playing track from Music Assistant (for any player type). Streaming providers such as Apple Music also point their library entry at a web page rather than an audio file. The result was: no audio by either route, and only the metadata animation ran.

- **Pre-warm no longer tries to decode web pages.** A provider link is treated as audio only when it actually is one (an audio file suffix, or a known direct-audio provider such as Jellyfin / iBroadcast / Audiobookshelf). For an Apple Music library the thousands of per-track failures stop.
- **Beat grid seeded from Music Assistant's preview analysis.** When a track has no decodable audio URL, Hue Synco asks Music Assistant for its 30-second preview of the playing track (`music/tracks/preview`, which starts at position 0), decodes it, measures the tempo and beat phase with the same offline beat tracker used for full track maps, and extends that grid across the whole track. The lights then pulse on the real scheduled beat, while the metadata animation continues to supply colours and motion.
  - Only Music Assistant's own preview is used. A provider-supplied preview (for example Spotify's chorus clip) does not start at the beginning of the track, so its phase cannot be mapped and the seed is skipped.
  - Beat scheduling only: no spectrum track map, sections or song palette for these tracks, and constant tempo is assumed after the preview.
- **No more six-second retry loop.** The repeated "no live audio tap" log line now only appears at debug level, and the background probe that looks for a better audio source backs off to 30 seconds.

### Please test (if you reported #20)

1. In HACS, enable **Show beta versions** for Hue Synco and update to **1.63.0b1**, then restart Home Assistant.
2. Play an Apple Music track on the Sonos.
3. In the log, look for:
   `beat grid seeded from Music Assistant's preview analysis`
   and check that the lights now pulse on the beat.
4. If nothing appears, enable debug logging for `custom_components.hue_music_sync` and attach the log for that track (especially any `MA preview seed` lines).

### Also in this build

- Documentation updated: `docs/players.md` (new streaming-services tier and its limits) and `docs/troubleshooting.md`.
- 1.62.7 remains the current stable release; this beta only adds the 2.10 compatibility work.
