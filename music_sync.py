"""Mirror a (private) Spotify playlist into an Invidious playlist of official music videos.

Run once:            python music_sync.py
One-time auth:       python music_sync.py auth
The web app also runs the sync in the background (see `run_forever`).
"""

import asyncio
import json
import logging
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import yaml

CONFIG_PATH = Path(__file__).parent / "config.yaml"
DATA_DIR = Path(__file__).parent / "data"
STATE_PATH = DATA_DIR / "music_state.json"

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API = "https://api.spotify.com/v1"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
SPOTIFY_SCOPES = "playlist-read-private playlist-read-collaborative"

# Words that mark a video as something other than the official music video,
# unless the Spotify track name itself contains them (e.g. a remix or live track).
EXCLUDED_PHRASES = (
    "lyric", "lyrics", "audio", "karaoke", "cover", "reaction", "instrumental",
    "visualizer", "visualiser", "nightcore", "slowed", "sped up", "8d", "remix",
    "live", "teaser", "trailer", "behind the scenes", "dance practice",
    "tutorial", "fan made", "fanmade", "piano", "acapella", "shorts", "reverb",
    "performance", "choreography", "stage", "interview", "making of", "reupload",
    "sign language",
)
LYRIC_PHRASES = ("lyric", "lyrics")
# Dropped from artist names when matching, so "Encanto - Cast" / "Cast of Frozen 2" still match titles.
ARTIST_FILLER_WORDS = {"cast", "of", "the", "from"}
# Bump when matching rules change, so tracks that found no video under older rules
# are searched again on the next sync instead of waiting out retry_missing_days.
MATCHER_VERSION = 2

log = logging.getLogger("uvicorn.error").getChild("music")


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


def load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    tmp.replace(STATE_PATH)


def music_enabled(cfg: dict) -> bool:
    music = cfg.get("music") or {}
    return bool(
        music.get("enabled", True)
        and music.get("spotify_client_id")
        and music.get("spotify_playlist")
    )


def music_playlist_id(cfg: dict) -> str | None:
    """Invidious playlist ID for the Music pill (config override, else auto-created one)."""
    music = cfg.get("music") or {}
    return music.get("invidious_playlist_id") or load_state().get("playlist_id")


def _spotify_id(value: str, kind: str = "playlist") -> str:
    """Accept a bare ID, spotify:<kind>:ID URI, or open.spotify.com/<kind>/ID URL."""
    value = value.strip()
    if value.startswith("spotify:"):
        return value.rsplit(":", 1)[-1]
    if "://" in value:
        parts = [p for p in urlparse(value).path.split("/") if p]
        if kind in parts and parts.index(kind) + 1 < len(parts):
            return parts[parts.index(kind) + 1]
    return value


# --- Spotify ---------------------------------------------------------------


async def _spotify_access_token(client: httpx.AsyncClient, music: dict, state: dict) -> str:
    refresh_token = state.get("spotify_refresh_token") or music.get("spotify_refresh_token")
    if not refresh_token:
        raise RuntimeError("No Spotify refresh token — run `python music_sync.py auth` first")
    r = await client.post(
        SPOTIFY_TOKEN_URL,
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        auth=(music["spotify_client_id"], music["spotify_client_secret"]),
    )
    r.raise_for_status()
    data = r.json()
    # Spotify may rotate the refresh token and revoke the old one. Save the new one now: if a
    # later step of the sync fails, the old token in the state file would no longer work.
    if data.get("refresh_token") and data["refresh_token"] != refresh_token:
        state["spotify_refresh_token"] = data["refresh_token"]
        save_state(state)
    return data["access_token"]


async def fetch_spotify_tracks(client: httpx.AsyncClient, token: str, playlist: str) -> list[dict]:
    """All tracks in a playlist the authorized user owns or collaborates on, in playlist order."""
    url: str | None = f"{SPOTIFY_API}/playlists/{_spotify_id(playlist)}/items"
    params: dict | None = {"limit": 50, "additional_types": "track"}
    tracks: list[dict] = []
    while url:
        r = await client.get(url, params=params, headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        data = r.json()
        for entry in data.get("items", []):
            item = entry.get("item") or entry.get("track")  # `track` is the pre-2026 field name
            if not item or item.get("type") != "track" or item.get("is_local") or not item.get("id"):
                continue
            tracks.append({
                "id": item["id"],
                "name": item.get("name", ""),
                "artists": [a.get("name", "") for a in item.get("artists", []) if a.get("name")],
                "duration_ms": item.get("duration_ms", 0),
            })
        url, params = data.get("next"), None
    return tracks


# --- Matching --------------------------------------------------------------


def _norm(text: str) -> str:
    """Casefold, strip accents and punctuation, collapse whitespace."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def _clean_track_name(name: str) -> str:
    """'How Far I'll Go - From "Moana"' -> 'How Far I'll Go'; drops (feat. …) / [Remastered] etc."""
    cleaned = re.split(r"\s+-\s+", name)[0]
    cleaned = re.sub(r"[\(\[].*?[\)\]]", "", cleaned).strip()
    return cleaned or name


def _has_phrase(haystack: str, phrase: str) -> bool:
    return f" {phrase} " in f" {haystack} "


def _score_candidate(track: dict, video: dict, lyric_video: bool = False) -> int | None:
    """Score a search result as the track's official music video, or None if it doesn't qualify.

    With lyric_video=True, score it as an official lyric video instead — the fallback for
    songs (often soundtrack songs) that never got a music video.
    """
    title = _norm(video.get("title", ""))
    author = _norm(video.get("author", ""))
    title_compact = title.replace(" ", "")
    author_compact = author.replace(" ", "")
    track_name = _norm(track["name"])
    name = _norm(_clean_track_name(track["name"]))
    artists: set[str] = set()
    for artist in track["artists"]:
        artist = _norm(artist)
        stripped = " ".join(w for w in artist.split() if w not in ARTIST_FILLER_WORDS)
        artists.update(a for a in (artist, stripped) if len(a) >= 3)

    if not name or not (_has_phrase(title, name) or name.replace(" ", "") in title_compact):
        return None
    for phrase in EXCLUDED_PHRASES:
        if lyric_video and phrase in LYRIC_PHRASES:
            continue
        if _has_phrase(title, phrase) and not _has_phrase(track_name, phrase):
            return None
    if author.endswith(" topic"):  # auto-generated audio-only "art tracks"
        return None

    # The artist must appear in the title or channel name — stops e.g. a Kidz Bop track
    # matching the original artist's video.
    artist_in_author = any(a.replace(" ", "") in author_compact for a in artists)
    artist_in_title = any(_has_phrase(title, a) or a.replace(" ", "") in title_compact for a in artists)
    if not (artist_in_author or artist_in_title):
        return None

    # The uploader must be the artist or a verified channel (labels, studios) — not a fan re-upload.
    verified = bool(video.get("authorVerified"))
    if not (artist_in_author or verified):
        return None
    is_vevo = verified and author_compact.endswith("vevo")

    if lyric_video:
        # Only lyric videos labelled official, from a verified uploader (artist, label or studio) —
        # not the many verified lyric aggregators (7clouds etc.) that don't say "official".
        is_lyric = any(_has_phrase(title, f"{p} video") for p in LYRIC_PHRASES)
        if not (is_lyric and verified and _has_phrase(title, "official")):
            return None
        is_vevo = False

    official = _has_phrase(title, "official") and (
        _has_phrase(title, "video") or _has_phrase(title, "mv")
    )
    # Kids' artists (Pinkfong, Cocomelon…) rarely label videos "official"; their own verified channel counts.
    # Auto-generated audio "art tracks" are listed under the artist with just the song name as title.
    own_channel = artist_in_author and verified and title != name
    if not (official or is_vevo or own_channel):
        return None

    length = video.get("lengthSeconds") or 0
    track_seconds = (track.get("duration_ms") or 0) / 1000
    if length and track_seconds and not (track_seconds - 20 <= length <= track_seconds + 300):
        return None

    score = 0
    score += 3 if artist_in_author else 0
    score += 2 if is_vevo else 0
    score += 1 if video.get("authorVerified") else 0
    score += 1 if artist_in_title else 0
    score += 2 if official else 0
    score += 1 if _has_phrase(title, "official music video") else 0
    score -= 2 if _has_phrase(title, "sing along") else 0
    return score


def _is_track_blocked(music: dict, track: dict) -> bool:
    """music.blocked_tracks entries are Spotify song links/IDs, or song titles (case-insensitive)."""
    for entry in music.get("blocked_tracks") or []:
        if _spotify_id(entry, "track") == track["id"]:
            return True
        title = _norm(entry)
        if title and title in {_norm(track["name"]), _norm(_clean_track_name(track["name"]))}:
            return True
    return False


def _is_blocked(music: dict, video: dict) -> bool:
    """Parent-maintained blocklist from config: music.blocked_videos / music.blocked_channels."""
    blocked_channels = {_norm(c) for c in music.get("blocked_channels") or []}
    return (
        video.get("videoId") in (music.get("blocked_videos") or [])
        or _norm(video.get("author", "")) in blocked_channels
        or video.get("authorId") in (music.get("blocked_channels") or [])
    )


async def find_music_video(
    client: httpx.AsyncClient,
    base_url: str,
    track: dict,
    music: dict | None = None,
) -> tuple[str, str] | None:
    """Search Invidious for the track's official music video, falling back to an official
    lyric video. Returns (video ID, kind) with kind "music video" or "lyric video", or None."""
    artist = track["artists"][0] if track["artists"] else ""
    name = _clean_track_name(track["name"])
    results: dict[str, list] = {}
    for kind, suffix, lyric in (
        ("music video", "official music video", False),
        ("lyric video", "official lyric video", True),
    ):
        query = f"{artist} {name} {suffix}".strip()
        r = await client.get(f"{base_url}/api/v1/search", params={"q": query, "type": "video"})
        r.raise_for_status()
        results[kind] = r.json()
        # Lyric videos often turn up in the music-video search too; check those results as well.
        candidates = results[kind] if not lyric else results[kind] + results["music video"]
        best: tuple[int, str] | None = None
        for rank, video in enumerate(candidates):
            if video.get("type") != "video" or not video.get("videoId"):
                continue
            if music and _is_blocked(music, video):
                continue
            score = _score_candidate(track, video, lyric_video=lyric)
            if score is None:
                continue
            score = score * 10 - rank  # prefer higher-ranked results on ties
            if best is None or score > best[0]:
                best = (score, video["videoId"])
        if best:
            return best[1], kind
    return None


# --- Invidious playlist ----------------------------------------------------


def _invidious_cookies(music: dict) -> dict:
    sid = music.get("invidious_sid")
    if not sid:
        raise RuntimeError("music.invidious_sid is not set in config.yaml")
    return {"SID": sid}


async def _ensure_invidious_playlist(client: httpx.AsyncClient, base_url: str, music: dict, state: dict) -> str:
    """Return the target playlist ID, creating an unlisted playlist if needed."""
    r = await client.get(f"{base_url}/api/v1/auth/playlists")
    if r.status_code in {401, 403}:
        raise RuntimeError("Invidious rejected music.invidious_sid — log in again and copy a fresh SID cookie")
    r.raise_for_status()
    owned = {p.get("playlistId") for p in r.json()}

    playlist_id = music.get("invidious_playlist_id") or state.get("playlist_id")
    if playlist_id and playlist_id in owned:
        return playlist_id
    if music.get("invidious_playlist_id"):
        raise RuntimeError(f"Invidious playlist {playlist_id} not found for this account")

    r = await client.post(
        f"{base_url}/api/v1/auth/playlists",
        json={"title": music.get("playlist_title", "Music"), "privacy": "unlisted"},
    )
    r.raise_for_status()
    playlist_id = r.json()["playlistId"]
    state["playlist_id"] = playlist_id
    log.info("Created Invidious playlist %s", playlist_id)
    return playlist_id


async def _invidious_playlist_entries(client: httpx.AsyncClient, base_url: str, playlist_id: str) -> dict[str, str]:
    """Current playlist contents as {videoId: indexId}."""
    entries: dict[str, str] = {}
    for page in range(1, 51):
        r = await client.get(f"{base_url}/api/v1/playlists/{playlist_id}", params={"page": page})
        r.raise_for_status()
        new = {
            v["videoId"]: v.get("indexId", "")
            for v in r.json().get("videos", [])
            if v.get("videoId") and v["videoId"] not in entries
        }
        if not new:
            break
        entries.update(new)
    return entries


# --- Sync ------------------------------------------------------------------


async def sync(cfg: dict) -> dict:
    """Run one full sync. Returns a small summary."""
    music = cfg["music"]
    base_url = cfg["invidious_url"].rstrip("/")
    retry_after = float(music.get("retry_missing_days", 7)) * 86400
    state = load_state()
    known: dict = state.get("tracks", {})
    blocked_videos = set(music.get("blocked_videos") or [])
    now = time.time()

    async with httpx.AsyncClient(timeout=30) as client:
        token = await _spotify_access_token(client, music, state)
        tracks = await fetch_spotify_tracks(client, token, music["spotify_playlist"])
    log.info("Spotify playlist has %d tracks", len(tracks))
    if not tracks:
        # Far more likely a Spotify API change or a bad response than a playlist emptied on
        # purpose. Syncing it would delete every video from the Music playlist.
        raise RuntimeError("Spotify returned no tracks; leaving the Music playlist unchanged")
    # Blocked songs are treated as if they weren't on the playlist: never searched, and removed.
    tracks = [t for t in tracks if not _is_track_blocked(music, t)]

    async with httpx.AsyncClient(timeout=60, cookies=_invidious_cookies(music)) as client:
        searched = 0
        for track in tracks:
            entry = known.get(track["id"])
            if entry and entry.get("video_id") in blocked_videos:
                entry = None  # newly blocked: search again for an alternative
            if entry and (
                entry.get("video_id")
                or (
                    entry.get("matcher", 1) >= MATCHER_VERSION
                    and now - entry.get("checked", 0) < retry_after
                )
            ):
                continue
            try:
                match = await find_music_video(client, base_url, track, music)
            except httpx.HTTPError as e:
                log.warning("Search failed for %s: %s", track["name"], e)
                continue
            searched += 1
            video_id, kind = match or (None, None)
            known[track["id"]] = {
                "name": track["name"],
                "artists": track["artists"],
                "video_id": video_id,
                "kind": kind,
                "checked": now,
                "matcher": MATCHER_VERSION,
            }
            result = f"{video_id} ({kind})" if video_id else "no official video"
            log.info("%s – %s -> %s", ", ".join(track["artists"]), track["name"], result)

        # Forget tracks that left the Spotify playlist.
        current_ids = {t["id"] for t in tracks}
        known = {tid: e for tid, e in known.items() if tid in current_ids}
        state["tracks"] = known

        desired: list[str] = []
        for track in tracks:
            video_id = (known.get(track["id"]) or {}).get("video_id")
            if video_id and video_id not in desired:
                desired.append(video_id)

        playlist_id = await _ensure_invidious_playlist(client, base_url, music, state)
        save_state(state)  # persist searches + playlist ID before modifying the playlist
        existing = await _invidious_playlist_entries(client, base_url, playlist_id)

        removed = 0
        for video_id, index_id in existing.items():
            if video_id in desired or not index_id:
                continue
            r = await client.delete(f"{base_url}/api/v1/auth/playlists/{playlist_id}/videos/{index_id}")
            if r.status_code < 400:
                removed += 1
            else:
                log.warning("Could not remove %s from playlist (HTTP %d)", video_id, r.status_code)

        added = 0
        for video_id in desired:
            if video_id in existing:
                continue
            r = await client.post(
                f"{base_url}/api/v1/auth/playlists/{playlist_id}/videos",
                json={"videoId": video_id},
            )
            if r.status_code < 400:
                added += 1
            else:
                log.warning("Could not add %s to playlist (HTTP %d)", video_id, r.status_code)

    state["last_sync"] = time.time()
    save_state(state)
    summary = {
        "tracks": len(tracks),
        "videos": len(desired),
        "searched": searched,
        "added": added,
        "removed": removed,
        "playlist_id": playlist_id,
    }
    log.info("Music sync done: %s", summary)
    return summary


async def run_forever(get_config) -> None:
    """Background loop for the web app: sync when due, re-check config hourly."""
    while True:
        delay = 3600.0
        try:
            cfg = get_config()
            if music_enabled(cfg) and cfg.get("invidious_url"):
                interval = float(cfg["music"].get("sync_interval_hours", 24)) * 3600
                remaining = load_state().get("last_sync", 0) + interval - time.time()
                if remaining <= 0:
                    await sync(cfg)
                    remaining = interval
                delay = min(remaining, 3600.0)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Music sync failed; retrying in an hour")
        await asyncio.sleep(delay)


# --- CLI -------------------------------------------------------------------


def spotify_auth(cfg: dict) -> None:
    """Interactive one-time authorization; stores the refresh token in data/music_state.json."""
    music = cfg.get("music") or {}
    redirect_uri = music.get("spotify_redirect_uri", DEFAULT_REDIRECT_URI)
    url = SPOTIFY_AUTH_URL + "?" + urlencode({
        "client_id": music["spotify_client_id"],
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SPOTIFY_SCOPES,
    })
    print("1. Open this URL while logged in to the Spotify account that owns the playlist:\n")
    print(f"   {url}\n")
    print(f"2. After approving, your browser goes to {redirect_uri}?code=… (the page won't load — that's fine).")
    redirected = input("3. Paste that full URL here: ").strip()
    code = parse_qs(urlparse(redirected).query).get("code", [redirected])[0]

    r = httpx.post(
        SPOTIFY_TOKEN_URL,
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
        auth=(music["spotify_client_id"], music["spotify_client_secret"]),
    )
    r.raise_for_status()
    state = load_state()
    state["spotify_refresh_token"] = r.json()["refresh_token"]
    save_state(state)
    print(f"\nSaved refresh token to {STATE_PATH}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = load_config()
    if len(sys.argv) > 1 and sys.argv[1] == "auth":
        spotify_auth(cfg)
    elif not music_enabled(cfg):
        sys.exit("Configure the `music:` section in config.yaml first")
    else:
        print(asyncio.run(sync(cfg)))


if __name__ == "__main__":
    main()
