# KidTube

Kid-focused YouTube frontend. Curated channels, no Shorts, simple UI. Uses Invidious for the catalog and all video playback. Videos play in Invidious's SABR embed player, which fetches them in the browser and needs no Invidious companion or PO token. YouTube blocks videos marked "made for kids" in that player, so KidTube checks each video when you open it and plays blocked ones in Invidious's DASH player, which needs the companion. Live cams are the one exception: Invidious cannot serve live streams yet (iv-org/invidious-companion#7), so kidtube finds their HLS playlists with yt-dlp and proxies them.

![KidTube screenshot](screenshots/image.png)

## Requirements

- Docker & Docker Compose
- Invidious instance URL, version 2026.12.14 or later (the first with the SABR player), with [Invidious companion](https://github.com/iv-org/invidious-companion) set up for "made for kids" videos

## Setup

1. Copy `config.yaml.example` to `config.yaml`
2. Edit `config.yaml`: set `invidious_url`, `kid_name`, and your `channels`
3. Run: `docker compose up -d`

App listens on port 8080. Use Caddy or nginx in front for TLS if needed.

## Config

- `invidious_url` – Your Invidious instance (e.g. `https://invidious.example`)
- `kid_name` – Used in the logo/title (e.g. YournameTube) and welcome message
- `channels` – List of channels or playlists. Use `id` for channel (UC... or @handle), or `playlists` for multiple playlists with optional `max_duration_seconds`
- `max_duration_seconds` - Can be used to filter out hours-long compilation videos, no one needs those
- `min_duration_seconds` – Filters out Shorts (default 60)
- `videos_per_channel` – Max videos shown per channel (default 120)

## Music (Spotify sync)

Once a day, KidTube reads a Spotify playlist (private playlists work too), looks up each song's **official music video** on Invidious, and keeps an unlisted Invidious playlist in sync with it. That playlist appears as a "Music" pill. Songs without an official video are skipped and searched for again after `retry_missing_days`. Removing a song on Spotify removes its video too, and anything added to the Invidious playlist by hand is removed on the next sync.

1. Create an app at https://developer.spotify.com/dashboard. Add `http://127.0.0.1:8888/callback` as a redirect URI and tick "Web API". If the playlist belongs to a different Spotify account than the app's, add that account under *User Management*. Development-mode apps need the app owner to have Spotify Premium, and Spotify only lets them read playlists the authorized user owns or collaborates on.
2. Log in to your Invidious instance and copy the value of the `SID` cookie (browser dev tools → Storage → Cookies).
3. Fill in the `music:` section of `config.yaml` (see `config.yaml.example`).
4. Authorize Spotify once, as the account that owns the playlist:
   `docker compose run --rm kidtube python music_sync.py auth`
5. Run the first sync now (or wait for the background sync):
   `docker compose exec kidtube python music_sync.py`

To keep something out of the Music pill, add it to `blocked_videos` (a video ID; the sync looks for another video), `blocked_channels`, or `blocked_tracks` (a Spotify song link or song title; the song is skipped entirely). The next sync applies the change.

State (refresh token, song → video matches, playlist ID) lives in `./data/music_state.json`.

## AI use
This was built with AI assistance (Cursor and Composer 1.5)

## Run the tests

The tests replace YouTube and Invidious with fakes, so they need no network or config:

```bash
docker run --rm -v "$PWD:/src:ro" -w /src python:3.13-slim sh -c 'pip install -q -r requirements-dev.txt && pytest -q -p no:cacheprovider'
```
