import asyncio
import random
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, quote, urljoin, urlparse

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import music_sync

CONFIG_PATH = Path(__file__).parent / "config.yaml"

INVIDIOUS_TIMEOUT = 60.0  # Large channels can be slow
# IDs of every video and cam shown so far. /watch and /live-hls play only these.
_listed_ids: set[str] = set()
_ytdlp_hls_cache: dict[str, tuple[str, float]] = {}
# One lookup per live video at a time: viewers who arrive together share its result.
_ytdlp_hls_locks: dict[str, asyncio.Lock] = {}
# Each yt-dlp run is a Python process of about 100 MB; cap how many run at once.
YTDLP_TIMEOUT = 15.0
_ytdlp_slots = asyncio.Semaphore(3)


class InvidiousError(Exception):
    """Invidious could not be reached or answered with an error."""


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


def live_cams_channel_name(cfg: dict) -> str | None:
    """Display name for the live cams pill, if any cams are configured."""
    if not cfg.get("live_cams"):
        return None
    return cfg.get("live_cams_channel_name", "Live Cams")


def get_channels(cfg: dict) -> list[dict]:
    """Configured channels, plus the synced Spotify music playlist once it exists."""
    channels = list(cfg.get("channels", []))
    music = cfg.get("music") or {}
    playlist_id = music_sync.music_playlist_id(cfg) if music.get("enabled", True) and music else None
    if playlist_id:
        channels.append({
            "name": music.get("name", "Music"),
            "playlist": playlist_id,
            "min_duration_seconds": music.get("min_duration_seconds", 0),
        })
    return channels


def _normalize_video_id(value: str | None) -> str | None:
    """Extract a YouTube video ID from a bare ID or full URL."""
    if not value:
        return None
    value = value.strip()
    if "://" not in value and "/" not in value and "?" not in value:
        return value

    parsed = urlparse(value)
    if parsed.query:
        video_ids = parse_qs(parsed.query).get("v")
        if video_ids:
            return video_ids[0]

    path_parts = [part for part in parsed.path.split("/") if part]
    if path_parts and path_parts[0] in {"embed", "live", "shorts", "v"} and len(path_parts) > 1:
        return path_parts[1]
    if path_parts and "youtu.be" in parsed.netloc:
        return path_parts[0]

    return value


@asynccontextmanager
async def lifespan(app: FastAPI):
    sync_task = asyncio.create_task(music_sync.run_forever(load_config))
    yield
    sync_task.cancel()


app = FastAPI(lifespan=lifespan)

app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


async def _run_ytdlp(args: list[str]) -> str | None:
    """Run yt-dlp and return its first output line if it is a URL.

    A run that outlives YTDLP_TIMEOUT is killed: wait_for alone only stops waiting, and the
    process would keep running in the background.
    """
    async with _ytdlp_slots:
        try:
            proc = await asyncio.create_subprocess_exec(
                "yt-dlp",
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return None
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=YTDLP_TIMEOUT)
        except asyncio.TimeoutError:
            return None
        finally:  # also runs when the request is cancelled
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    lines = stdout.decode(errors="replace").strip().splitlines()
    url = lines[0].strip() if lines else ""
    return url if url.startswith("http") else None


async def _get_ytdlp_live_master_url(video_id: str) -> str | None:
    """Return the HLS master playlist of a live stream.

    yt-dlp is used for live streams only: Invidious cannot serve them (its companion drops
    YouTube's hlsManifestUrl; iv-org/invidious-companion#7). Everything else plays through
    Invidious.

    YouTube serves live streams as separate video-only and audio-only HLS tracks, so there is
    no single format with both and `-f best` fails. The master playlist (yt-dlp's
    manifest_url) lists every video variant and links each to its audio track.
    """
    return await _run_ytdlp([
        "-q", "--no-warnings",
        "-f", "bestvideo/best",
        "--print", "manifest_url",
        f"https://www.youtube.com/watch?v={video_id}",
    ])


async def _get_ytdlp_hls_url(video_id: str, *, force_refresh: bool = False) -> str | None:
    """Get a fresh HLS playlist URL for a live stream, with short-lived cache.

    Requests for the same video wait on one yt-dlp run. A forced refresh that finds the cache
    renewed while it waited uses that new URL instead of running yt-dlp again.
    """
    started = time.monotonic()
    lock = _ytdlp_hls_locks.setdefault(video_id, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        cached = _ytdlp_hls_cache.get(video_id)
        if cached and cached[1] > now and (not force_refresh or cached[1] - 45 > started):
            return cached[0]
        url = await _get_ytdlp_live_master_url(video_id)
        if url:
            _ytdlp_hls_cache[video_id] = (url, time.monotonic() + 45)
        return url


_HLS_URI_ATTR = re.compile(r'URI="([^"]+)"')


def _rewrite_hls_playlist(body: str, playlist_url: str, proxy_base: str) -> str:
    """Rewrite HLS playlist URLs to go through our proxy (avoids CORS and broken Invidious proxy).

    Covers URL lines (variants, segments) and URI="..." attributes in tags, which a master
    playlist uses for its audio tracks (#EXT-X-MEDIA) and a media playlist for its init
    segment (#EXT-X-MAP).
    """
    def proxied(url: str) -> str:
        absolute = url if url.startswith("http") else urljoin(playlist_url, url)
        return f"{proxy_base}?url={quote(absolute, safe='')}"

    lines: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            lines.append(line)
        elif stripped.startswith("#"):
            lines.append(_HLS_URI_ATTR.sub(lambda m: f'URI="{proxied(m.group(1))}"', line))
        else:
            lines.append(proxied(stripped))
    return "\n".join(lines) + "\n"


def _is_hls_playlist(content_type: str, body: str, url: str) -> bool:
    return (
        "mpegurl" in content_type
        or url.endswith(".m3u8")
        or body.lstrip().startswith("#EXTM3U")
    )


def _is_configured_live_cam(cfg: dict, video_id: str) -> bool:
    for cam in cfg.get("live_cams", []):
        if _normalize_video_id(cam.get("video_id")) == video_id:
            return True
    return False



def _is_live_stream_url(url: str) -> bool:
    """True for URLs the live proxy may fetch: YouTube's HLS playlist and segment hosts."""
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").endswith(".googlevideo.com")


async def _get_live_stream(client: httpx.AsyncClient, url: str) -> httpx.Response | None:
    """GET a live playlist or segment, following redirects only to allowed hosts."""
    for _ in range(5):
        if not _is_live_stream_url(url):
            return None
        try:
            r = await client.get(url)
        except httpx.HTTPError:
            return None
        if not r.is_redirect:
            return r
        url = urljoin(url, r.headers.get("location", ""))
    return None


# The YouTube client that Invidious's SABR player uses (PLAYER_CLIENT in its sabr_player.js).
_SABR_CLIENT = {"clientName": "VISIONOS", "clientVersion": "1.02", "hl": "en", "gl": "US"}
_SABR_CLIENT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/26.0 Safari/605.1.15"
    ),
    "X-YouTube-Client-Name": "101",
    "X-YouTube-Client-Version": "1.02",
}


class VideoCheck(NamedTuple):
    is_live: bool
    blocked_in_sabr: bool


async def _check_video(video_id: str) -> VideoCheck:
    """Ask YouTube whether a video is live, and whether it refuses it to the SABR player.

    YouTube answers UNPLAYABLE ("This video is not available") to the SABR player's client for
    videos marked "made for kids". The embed is on another origin, so the watch page can't
    see its error; ask YouTube the same question before choosing a player. If the check
    fails, Invidious says whether the video is live, and SABR stays the player.
    """
    api = "https://www.youtube.com/youtubei/v1"
    params = {"prettyPrint": "false"}
    try:
        async with httpx.AsyncClient(timeout=5, headers=_SABR_CLIENT_HEADERS) as client:
            # Without a visitor ID, YouTube asks playable videos to "confirm you're not a bot".
            r = await client.post(
                f"{api}/visitor_id", params=params, json={"context": {"client": _SABR_CLIENT}}
            )
            r.raise_for_status()
            visitor = r.json()["responseContext"]["visitorData"]
            r = await client.post(
                f"{api}/player",
                params=params,
                headers={"X-Goog-Visitor-Id": visitor},
                json={
                    "context": {"client": {**_SABR_CLIENT, "visitorData": visitor}},
                    "videoId": video_id,
                    "contentCheckOk": True,
                    "racyCheckOk": True,
                },
            )
            r.raise_for_status()
            data = r.json()
            status = data["playabilityStatus"]["status"]
            if status not in {"OK", "UNPLAYABLE"}:  # these leave out whether it is live
                raise ValueError(f"YouTube answered {status}")
            return VideoCheck(
                is_live=bool(data["videoDetails"].get("isLive")),
                blocked_in_sabr=status == "UNPLAYABLE",
            )
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        print(f"YouTube check failed for {video_id}, asking Invidious: {e!r}", flush=True)

    invidious_url = load_config().get("invidious_url", "").rstrip("/")
    info = None
    if invidious_url:
        async with httpx.AsyncClient(timeout=10) as client:
            info = await _fetch_video_info(client, invidious_url, video_id)
    return VideoCheck(is_live=bool(info and info.get("liveNow")), blocked_in_sabr=False)


async def _is_live_video(video_id: str) -> bool:
    """True for a configured live cam, or a video that is live now."""
    if _is_configured_live_cam(load_config(), video_id):
        return True
    return (await _check_video(video_id)).is_live


async def _is_listed(cfg: dict, video_id: str, channel: str | None = None) -> bool:
    """True if the video is on one of KidTube's pages, so only curated videos play.

    _listed_ids is empty after a restart. For an open page or a bookmark from before it,
    read the lists of the channel in the link again. Raises InvidiousError if that fails.
    """
    if video_id in _listed_ids or _is_configured_live_cam(cfg, video_id):
        return True
    invidious_url = cfg.get("invidious_url", "").rstrip("/")
    if not channel or not invidious_url:
        return False
    if channel == live_cams_channel_name(cfg):
        await fetch_live_cams(invidious_url, cfg.get("live_cams", []))
    elif ch := next((c for c in get_channels(cfg) if c["name"] == channel), None):
        count, min_dur = _list_limits(cfg, ch)
        playlist_ids = [p["id"] for p in ch.get("playlists", [])] or [None]
        await asyncio.gather(*(
            fetch_channel_videos(ch, invidious_url, count, min_dur, playlist_id=playlist_id)
            for playlist_id in playlist_ids
        ))
    return video_id in _listed_ids


@app.get("/live-hls/{video_id}")
async def live_hls_proxy(request: Request, video_id: str, url: str | None = None):
    """Proxy live HLS playlists and segments, found by yt-dlp (Invidious can't serve live)."""
    video_id = _normalize_video_id(video_id) or video_id
    # Relative to the site root: request.base_url is http:// behind Caddy (uvicorn ignores
    # X-Forwarded-Proto from non-local proxies), which is mixed content on the https page.
    proxy_base = f"/live-hls/{quote(video_id, safe='')}"
    if url is not None and not _is_live_stream_url(url):
        return JSONResponse({"error": "Not a live stream URL"}, status_code=400)
    if url is None and not (await _is_listed(load_config(), video_id) and await _is_live_video(video_id)):
        return JSONResponse({"error": "Not a live stream"}, status_code=404)
    fetch_url = url or await _get_ytdlp_hls_url(video_id)
    if not fetch_url:
        return JSONResponse({"error": "Could not extract live stream"}, status_code=502)

    async with httpx.AsyncClient(follow_redirects=False, timeout=30) as client:
        r = await _get_live_stream(client, fetch_url)
        if r is not None and r.status_code in {403, 410} and not url:
            fetch_url = await _get_ytdlp_hls_url(video_id, force_refresh=True)
            if not fetch_url:
                return JSONResponse({"error": "Live stream expired"}, status_code=502)
            r = await _get_live_stream(client, fetch_url)
        if r is None or r.status_code >= 400:
            return JSONResponse({"error": "Upstream stream unavailable"}, status_code=502)

        content_type = r.headers.get("content-type", "")
        data = r.content

    text = data.decode(errors="ignore")
    if _is_hls_playlist(content_type, text, str(r.url)):
        return Response(
            _rewrite_hls_playlist(text, str(r.url), proxy_base),
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-cache"},
        )

    return Response(
        data,
        media_type=content_type or "video/mp2t",
        headers={"Cache-Control": "no-cache"},
    )


def _format_duration(seconds: float) -> str:
    """Format seconds as M:SS or H:MM:SS."""
    s = int(seconds)
    if s >= 3600:
        return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


def _format_published_display(pub: int, published_text: str = "") -> str:
    """Format a human-readable publish age, ignoring bogus Invidious listing text."""
    if published_text and "0 second" not in published_text.lower():
        return published_text
    if not pub:
        return ""
    age = max(0, int(time.time()) - pub)
    if age < 60:
        return ""
    units = (
        (31536000, "year"),
        (2592000, "month"),
        (604800, "week"),
        (86400, "day"),
        (3600, "hour"),
        (60, "minute"),
    )
    for seconds, name in units:
        if age >= seconds:
            count = age // seconds
            suffix = "s" if count != 1 else ""
            return f"{count} {name}{suffix} ago"
    return ""


def _publish_date_suspicious(pub: int, published_text: str) -> bool:
    """Channel listings sometimes stamp every video with the current time."""
    if published_text and "0 second" in published_text.lower():
        return True
    if not pub:
        return False
    return abs(time.time() - pub) < 120


async def _enrich_suspicious_publish_dates(
    client: httpx.AsyncClient,
    base_url: str,
    videos: list[dict],
) -> None:
    """Fix bogus publish dates from channel listings via the video detail API."""
    for card in videos:
        if not _publish_date_suspicious(card.get("published_ts", 0), card.get("published", "")):
            continue
        info = await _fetch_video_info(client, base_url, card["id"])
        if not info:
            continue
        pub = info.get("published") or 0
        card["published_ts"] = pub
        card["published"] = _format_published_display(pub, info.get("publishedText", ""))


def _pick_thumbnail(thumbnails: list[dict], base_url: str) -> str:
    """Pick best thumbnail and make absolute URL."""
    for q in ("high", "medium", "sddefault", "maxresdefault", "default"):
        for t in thumbnails:
            if t.get("quality") == q:
                url = t.get("url", "")
                if url.startswith("/"):
                    return base_url.rstrip("/") + url
                return url
    return thumbnails[0]["url"] if thumbnails else ""


def _video_to_card(v: dict, channel_name: str, base_url: str) -> dict:
    """Convert Invidious video object to our card format."""
    pub = v.get("published")
    published_display = _format_published_display(pub or 0, v.get("publishedText", ""))
    video_id = v.get("videoId") or (
        v.get("playlistId") if v.get("type") == "playlist" else ""
    )
    return {
        "id": video_id,
        "title": v.get("title", ""),
        "thumbnail": _pick_thumbnail(v.get("videoThumbnails", []), base_url),
        "channel": channel_name,
        "published": published_display,
        "published_ts": pub or 0,
        "duration": _format_duration(v.get("lengthSeconds", 0)),
    }


def _is_channel_id(identifier: str) -> bool:
    """True if this looks like a YouTube channel ID (UC...)."""
    return identifier.startswith("UC") and len(identifier) == 24


def _uploads_playlist_id(channel_id: str) -> str:
    """Channel uploads playlist ID (UU + same suffix as UC channel id)."""
    if _is_channel_id(channel_id):
        return "UU" + channel_id[2:]
    return channel_id


def _channel_videos_are_mislabeled(items: list[dict]) -> bool:
    """Invidious sometimes returns uploads as type playlist with video IDs in playlistId."""
    if not items:
        return False
    sample = items[0]
    return (
        sample.get("type") == "playlist"
        and not sample.get("videoId")
        and bool(sample.get("playlistId"))
    )


async def _get_json(client: httpx.AsyncClient, url: str, params: dict) -> dict:
    """GET JSON from Invidious. Raises InvidiousError on any failure."""
    try:
        r = await client.get(url, params=params)
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError) as e:  # ValueError: the body isn't JSON
        raise InvidiousError(f"{url}: {e!r}") from e


async def _resolve_channel_id(client: httpx.AsyncClient, base_url: str, identifier: str) -> str | None:
    """Resolve handle (@peppapigtales) or channel ID via Invidious. Returns ucid or None."""
    identifier = identifier.strip()
    if identifier.startswith("@"):
        identifier = identifier[1:]
    if _is_channel_id(identifier):
        return identifier
    data = await _get_json(
        client,
        f"{base_url.rstrip('/')}/api/v1/resolveurl",
        {"url": f"https://www.youtube.com/@{identifier}"},
    )
    return data.get("ucid")


async def _fetch_playlist_invidious(
    client: httpx.AsyncClient,
    base_url: str,
    channel_name: str,
    playlist_id: str,
    count: int,
    min_duration: int,
    max_duration: int | None = None,
) -> list[dict]:
    """Fetch playlist videos from Invidious, sorted by index (episode order)."""
    videos: list[dict] = []
    page = 1
    try:
        while len(videos) < count:
            data = await _get_json(
                client, f"{base_url.rstrip('/')}/api/v1/playlists/{playlist_id}", {"page": page}
            )
            pl_videos = data.get("videos", [])
            if not pl_videos:
                break
            for v in pl_videos:
                if len(videos) >= count:
                    break
                length = v.get("lengthSeconds", 0)
                if length < min_duration:
                    continue
                if max_duration is not None and length > max_duration:
                    continue
                videos.append(_video_to_card(v, channel_name, base_url))
            if len(pl_videos) < 100:  # Invidious typically returns up to 100 per page
                break
            page += 1
    except InvidiousError:
        if not videos:
            raise
        # A later page failed: show the videos from the earlier ones.
    return videos


async def _fetch_channel_videos_invidious(
    client: httpx.AsyncClient,
    base_url: str,
    channel_name: str,
    channel_id: str,
    count: int,
    min_duration: int,
) -> list[dict]:
    """Fetch channel uploads from Invidious, filter by duration (excludes Shorts)."""
    videos: list[dict] = []
    continuation = None
    try:
        while len(videos) < count:
            url = f"{base_url.rstrip('/')}/api/v1/channels/{channel_id}/videos"
            params = {"sort_by": "newest"}
            if continuation:
                params["continuation"] = continuation
            data = await _get_json(client, url, params)
            ch_videos = data.get("videos", [])
            if not ch_videos:
                break
            if _channel_videos_are_mislabeled(ch_videos):
                return await _fetch_playlist_invidious(
                    client,
                    base_url,
                    channel_name,
                    _uploads_playlist_id(channel_id),
                    count,
                    min_duration,
                )
            for v in ch_videos:
                if len(videos) >= count:
                    break
                length = v.get("lengthSeconds", 0)
                if length < min_duration:
                    continue
                videos.append(_video_to_card(v, channel_name, base_url))
            continuation = data.get("continuation")
            if not continuation:
                break
    except InvidiousError:
        if not videos:
            raise
        # A later page failed: show the videos from the earlier ones.
    return videos


async def _fetch_video_info(
    client: httpx.AsyncClient,
    base_url: str,
    video_id: str,
) -> dict | None:
    """Fetch video metadata from Invidious.

    local=true makes Invidious return its own /videoplayback URLs instead of direct
    googlevideo.com ones, so playback goes through Invidious, never straight to YouTube.
    """
    try:
        r = await client.get(
            f"{base_url.rstrip('/')}/api/v1/videos/{video_id}",
            params={"local": "true"},
        )
        if r.status_code != 200:
            return None
        return r.json()
    except (httpx.HTTPError, ValueError):  # any network or protocol error, or a non-JSON body
        return None


async def _fetch_channel_live_video(
    client: httpx.AsyncClient,
    base_url: str,
    channel_id: str,
) -> dict | None:
    """Return the channel's current live stream, if any."""
    base = base_url.rstrip("/")
    try:
        r = await client.get(
            f"{base}/api/v1/channels/{channel_id}/streams",
            params={"sort_by": "newest"},
        )
        if r.status_code == 200:
            for v in r.json().get("videos", []):
                if v.get("liveNow"):
                    return v
        r = await client.get(f"{base}/api/v1/channels/{channel_id}")
        if r.status_code == 200:
            for v in r.json().get("latestVideos", []):
                if v.get("liveNow"):
                    return v
    except (httpx.HTTPError, ValueError):  # any network or protocol error, or a non-JSON body
        pass
    return None


async def _resolve_live_cam(
    client: httpx.AsyncClient,
    base_url: str,
    cam: dict,
) -> dict:
    """Resolve a live cam config entry to a display card."""
    name = cam.get("name", "Live Cam")
    emoji = cam.get("emoji", "🎥")
    video_id = _normalize_video_id(cam.get("video_id"))
    channel_id = cam.get("channel_id")

    if not video_id and channel_id:
        try:
            channel_id = await _resolve_channel_id(client, base_url, channel_id) or channel_id
        except InvidiousError:
            pass  # the lookup below then finds no stream, and the cam shows as offline
        live = await _fetch_channel_live_video(client, base_url, channel_id)
        if live:
            video_id = live.get("videoId")
            info = live
        else:
            info = None
    elif video_id:
        info = await _fetch_video_info(client, base_url, video_id)
    else:
        info = None

    thumbnail = cam.get("thumbnail", "")
    title = name
    live_now = False
    if info:
        title = info.get("title", name)
        live_now = bool(info.get("liveNow"))
        if not thumbnail:
            thumbnail = _pick_thumbnail(info.get("videoThumbnails", []), base_url)

    uses_channel = bool(channel_id) and not cam.get("video_id")

    return {
        "id": video_id,
        "name": name,
        "emoji": emoji,
        "title": title,
        "thumbnail": thumbnail,
        "live": live_now if info else bool(video_id and not uses_channel),
        "offline": uses_channel and not video_id,
    }


async def fetch_live_cams(invidious_url: str, cams: list[dict]) -> list[dict]:
    """Resolve all configured live cams via Invidious."""
    if not invidious_url or not cams:
        return []
    async with httpx.AsyncClient(timeout=INVIDIOUS_TIMEOUT) as client:
        results = await asyncio.gather(
            *(_resolve_live_cam(client, invidious_url, cam) for cam in cams),
            return_exceptions=True,
        )
    _listed_ids.update(
        cam["id"] for cam in results if not isinstance(cam, BaseException) and cam["id"]
    )
    # One cam failing must not blank the page: show it as offline instead.
    return [
        result if not isinstance(result, BaseException) else {
            "id": None,
            "name": cam.get("name", "Live Cam"),
            "emoji": cam.get("emoji", "🎥"),
            "title": cam.get("name", "Live Cam"),
            "thumbnail": cam.get("thumbnail", ""),
            "live": False,
            "offline": True,
        }
        for cam, result in zip(cams, results)
    ]


def _list_limits(cfg: dict, channel: dict) -> tuple[int, int]:
    """How many videos to list for a channel, and their minimum duration in seconds."""
    min_duration = channel.get("min_duration_seconds", cfg.get("min_duration_seconds", 60))
    return cfg.get("videos_per_channel", 12), min_duration


async def fetch_channel_videos(
    channel: dict,
    invidious_url: str,
    count: int,
    min_duration: int,
    playlist_id: str | None = None,
) -> list[dict]:
    """List a channel's or playlist's videos and allow them to play.

    Raises InvidiousError if Invidious can't list them.
    """
    videos = await _fetch_listing(channel, invidious_url, count, min_duration, playlist_id)
    _listed_ids.update(v["id"] for v in videos if v["id"])
    return videos


async def _fetch_listing(
    channel: dict,
    invidious_url: str,
    count: int,
    min_duration: int,
    playlist_id: str | None,
) -> list[dict]:
    """Fetch videos via Invidious. Uses playlist(s) if specified, else channel uploads."""
    async with httpx.AsyncClient(timeout=INVIDIOUS_TIMEOUT) as client:
        if "playlists" in channel and playlist_id:
            pl = next((p for p in channel["playlists"] if p["id"] == playlist_id), None)
            if pl:
                videos = await _fetch_playlist_invidious(
                    client,
                    invidious_url,
                    channel["name"],
                    pl["id"],
                    count,
                    min_duration,
                    max_duration=pl.get("max_duration_seconds"),
                )
                await _enrich_suspicious_publish_dates(client, invidious_url, videos)
                return videos
        if "playlist" in channel:
            videos = await _fetch_playlist_invidious(
                client,
                invidious_url,
                channel["name"],
                channel["playlist"],
                count,
                min_duration,
            )
            await _enrich_suspicious_publish_dates(client, invidious_url, videos)
            return videos

        if not channel.get("id"):
            return []  # a playlists-only channel with no playlist picked (or a bad one)
        channel_id = await _resolve_channel_id(client, invidious_url, channel["id"])
        if not channel_id:
            return []
        videos = await _fetch_channel_videos_invidious(
            client,
            invidious_url,
            channel["name"],
            channel_id,
            count,
            min_duration,
        )
        await _enrich_suspicious_publish_dates(client, invidious_url, videos)
        return videos


@app.get("/", response_class=HTMLResponse)
async def home(request: Request, channel: str | None = None, playlist: str | None = None):
    cfg = load_config()
    invidious_url = cfg.get("invidious_url", "").rstrip("/")
    channels = get_channels(cfg)
    kid_name = cfg.get("kid_name", "Kid")
    cams_channel = live_cams_channel_name(cfg)

    if not invidious_url:
        return templates.TemplateResponse("index.html", {
            "request": request,
            "videos": [],
            "cams": [],
            "channels": channels,
            "live_cams_channel_name": cams_channel,
            "selected_channel": None,
            "selected_playlist": None,
            "selected_playlists": [],
            "is_live_cams": False,
            "kid_name": kid_name,
        })

    videos: list[dict] = []
    cams: list[dict] = []
    selected_playlists: list[dict] = []
    is_live_cams = bool(cams_channel and channel == cams_channel)
    load_failed = False

    if is_live_cams:
        cams = await fetch_live_cams(invidious_url, cfg.get("live_cams", []))
    elif channel:
        ch = next((c for c in channels if c["name"] == channel), None)
        if ch:
            count, min_dur = _list_limits(cfg, ch)
            selected_playlists = ch.get("playlists", [])
            if playlist or not selected_playlists:
                try:
                    videos = await fetch_channel_videos(ch, invidious_url, count, min_dur, playlist_id=playlist)
                except InvidiousError as e:
                    print(f"Could not list {channel}: {e}", flush=True)
                    load_failed = True
            if "playlists" not in ch and "playlist" not in ch:
                videos.sort(key=lambda v: v.get("published_ts", 0), reverse=True)

    return templates.TemplateResponse("index.html", {
        "request": request,
        "videos": videos,
        "cams": cams,
        "channels": channels,
        "live_cams_channel_name": cams_channel,
        "selected_channel": channel,
        "selected_playlist": playlist,
        "selected_playlists": selected_playlists,
        "is_live_cams": is_live_cams,
        "load_failed": load_failed,
        "kid_name": kid_name,
    })


@app.get("/random")
async def random_episode(channel: str, playlist: str | None = None):
    """Pick a random video from a channel (or season) and start playback."""
    cfg = load_config()
    invidious_url = cfg.get("invidious_url", "").rstrip("/")
    if not invidious_url:
        return RedirectResponse("/", status_code=302)

    cams_channel = live_cams_channel_name(cfg)
    if cams_channel and channel == cams_channel:
        return RedirectResponse(f"/?channel={quote(channel)}", status_code=302)

    ch = next((c for c in get_channels(cfg) if c["name"] == channel), None)
    if not ch:
        return RedirectResponse("/", status_code=302)

    count, min_dur = _list_limits(cfg, ch)
    playlist_id = playlist

    if ch.get("playlists") and not playlist_id:
        playlist_id = random.choice(ch["playlists"])["id"]

    try:
        videos = await fetch_channel_videos(ch, invidious_url, count, min_dur, playlist_id=playlist_id)
    except InvidiousError:
        videos = []  # the channel page shows the error

    if not videos:
        back = f"/?channel={quote(channel)}"
        if playlist:
            back += f"&playlist={quote(playlist)}"
        return RedirectResponse(back, status_code=302)

    pick = random.choice(videos)
    return RedirectResponse(
        f"/watch/{pick['id']}?channel={quote(channel)}",
        status_code=302,
    )


@app.get("/cams")
async def live_cams_redirect():
    """Legacy URL — live cams live on the home page as a channel pill."""

    cfg = load_config()
    name = live_cams_channel_name(cfg) or "Live Cams"
    return RedirectResponse(url=f"/?channel={quote(name)}", status_code=302)


@app.get("/watch/{video_id}", response_class=HTMLResponse)
async def watch(request: Request, video_id: str, channel: str | None = None):
    video_id = _normalize_video_id(video_id) or video_id
    cfg = load_config()
    invidious_url: str | None = cfg.get("invidious_url", "").rstrip("/") or None
    hls_url: str | None = None
    invidious_embed_url: str | None = None

    try:
        listed = await _is_listed(cfg, video_id, channel)
    except InvidiousError as e:
        print(f"Could not check that {video_id} is listed: {e}", flush=True)
        invidious_url = None  # the page shows "couldn't be loaded"
    else:
        if not listed:
            return RedirectResponse("/", status_code=302)

    is_live = _is_configured_live_cam(cfg, video_id)
    blocked_in_sabr = False
    if invidious_url and not is_live:
        is_live, blocked_in_sabr = await _check_video(video_id)
    safe_id = quote(video_id, safe="")
    if is_live:
        # Relative URL: request.base_url is http:// behind Caddy (uvicorn ignores
        # X-Forwarded-Proto from non-local proxies), which is mixed content on the https page.
        hls_url = f"/live-hls/{safe_id}"
    elif invidious_url:
        # Invidious's SABR player fetches the video in the browser through Invidious's
        # /proxy route, with no companion or PO token (iv-org/invidious#5814). The DASH
        # player needs the companion, so it only plays what YouTube blocks in SABR.
        quality = "dash" if blocked_in_sabr else "sabr"
        invidious_embed_url = (
            f"{invidious_url}/embed/{safe_id}?quality={quality}&autoplay=1"
            "&related_videos=false&comments=false&continue=false"
        )
    # Otherwise there is no Invidious to play it: the page shows "couldn't be loaded".

    if channel:
        back_href = f"/?channel={quote(channel)}"
        back_label = f"⬅ Back to {channel}"
    else:
        back_href = "/"
        back_label = "⬅ Back to videos"

    return templates.TemplateResponse("watch.html", {
        "request": request,
        "hls_url": hls_url,
        "invidious_embed_url": invidious_embed_url,
        "channels": get_channels(cfg),
        "kid_name": cfg.get("kid_name", "Kid"),
        "back_href": back_href,
        "back_label": back_label,
    })
