"""Tests for the pages, with YouTube and Invidious replaced by a fake transport."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import app as kidtube

CONFIG = {
    "kid_name": "Test",
    "invidious_url": "https://invidious.test",
    "min_duration_seconds": 60,
    "channels": [
        {"name": "Uploads", "id": "UC" + "a" * 22},
        {"name": "Seasons", "playlists": [{"name": "One", "id": "PL1"}, {"name": "Two", "id": "PL2"}]},
    ],
    "live_cams": [{"name": "Eagles", "video_id": "eagle_cam_1"}],
}


def video(video_id, seconds=300):
    return {"videoId": video_id, "title": video_id, "lengthSeconds": seconds, "published": 1}


class Upstream:
    """What the fake YouTube and Invidious answer."""

    def __init__(self):
        self.status = {}  # video ID -> playability status, "OK" if missing
        self.live = set()
        self.youtube_up = True
        self.invidious_up = True
        self.visitor_ids = []

    def handle(self, request):
        path = request.url.path
        if request.url.host == "www.youtube.com":
            if not self.youtube_up:
                raise httpx.ConnectError("down", request=request)
            if path.endswith("/visitor_id"):
                return httpx.Response(200, json={"responseContext": {"visitorData": "visitor"}})
            self.visitor_ids.append(request.headers.get("x-goog-visitor-id"))
            video_id = json.loads(request.content)["videoId"]
            return httpx.Response(200, json={
                "playabilityStatus": {"status": self.status.get(video_id, "OK")},
                "videoDetails": {"isLive": True} if video_id in self.live else {},
            })
        assert request.url.host == "invidious.test", request.url
        if not self.invidious_up:
            return httpx.Response(500, text="broken")
        if path.startswith("/api/v1/channels/"):
            return httpx.Response(200, json={"videos": [video("regular_vid"), video("short_video", 20)]})
        if path == "/api/v1/playlists/PL2":
            return httpx.Response(200, json={"videos": [video("season2_vid")]})
        if path.startswith("/api/v1/playlists/"):
            return httpx.Response(200, json={"videos": []})
        if path.startswith("/api/v1/videos/"):
            return httpx.Response(200, json={"liveNow": path.rsplit("/", 1)[1] in self.live})
        return httpx.Response(404)


@pytest.fixture
def upstream(monkeypatch):
    fake = Upstream()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        kidtube.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(fake.handle), **kwargs),
    )
    monkeypatch.setattr(kidtube, "load_config", lambda: CONFIG)
    monkeypatch.setattr(kidtube, "_listed_ids", set())
    return fake


@pytest.fixture
def client(upstream):
    # Not used as a context manager, so the Spotify sync doesn't start.
    return TestClient(kidtube.app, follow_redirects=False)


def test_channel_page_lists_videos_without_shorts(client):
    page = client.get("/?channel=Uploads").text
    assert "/watch/regular_vid" in page
    assert "short_video" not in page


def test_channel_page_says_when_invidious_fails(client, upstream):
    upstream.invidious_up = False
    r = client.get("/?channel=Uploads")
    assert r.status_code == 200
    assert "These videos couldn't be loaded" in r.text


def test_video_plays_in_sabr_by_default(client, upstream):
    page = client.get("/watch/regular_vid?channel=Uploads").text
    assert "/embed/regular_vid?quality=sabr" in page
    assert upstream.visitor_ids == ["visitor"]


def test_video_blocked_in_sabr_plays_in_dash(client, upstream):
    upstream.status["regular_vid"] = "UNPLAYABLE"
    assert "quality=dash" in client.get("/watch/regular_vid?channel=Uploads").text


def test_bot_check_answer_keeps_sabr(client, upstream):
    upstream.status["regular_vid"] = "LOGIN_REQUIRED"
    assert "quality=sabr" in client.get("/watch/regular_vid?channel=Uploads").text


def test_sabr_when_youtube_is_unreachable(client, upstream):
    upstream.youtube_up = False
    assert "quality=sabr" in client.get("/watch/regular_vid?channel=Uploads").text


@pytest.mark.parametrize("youtube_up", [True, False])
def test_live_video_uses_the_hls_player(client, upstream, youtube_up):
    upstream.youtube_up = youtube_up
    upstream.live.add("regular_vid")
    page = client.get("/watch/regular_vid?channel=Uploads").text
    assert 'data-hls-url="/live-hls/regular_vid"' in page
    assert "/embed/" not in page


def test_configured_cam_plays_without_a_channel(client):
    assert 'data-hls-url="/live-hls/eagle_cam_1"' in client.get("/watch/eagle_cam_1").text


@pytest.mark.parametrize("url", ["/watch/unlisted_id", "/watch/unlisted_id?channel=Uploads",
                                 "/watch/unlisted_id?channel=Nope", "/watch/short_video?channel=Uploads"])
def test_unlisted_video_goes_home(client, url):
    r = client.get(url)
    assert (r.status_code, r.headers["location"]) == (302, "/")


def test_unlisted_live_stream_is_refused(client, upstream):
    upstream.live.add("unlisted_id")
    assert client.get("/live-hls/unlisted_id").status_code == 404


def test_listed_video_plays_without_a_channel(client):
    client.get("/?channel=Uploads")
    assert "/embed/regular_vid" in client.get("/watch/regular_vid").text


def test_link_from_before_a_restart_finds_any_season(client):
    assert "/embed/season2_vid" in client.get("/watch/season2_vid?channel=Seasons").text


def test_watch_page_says_when_invidious_fails(client, upstream):
    upstream.invidious_up = False
    r = client.get("/watch/regular_vid?channel=Uploads")
    assert r.status_code == 200
    assert "This video couldn't be loaded" in r.text


def test_random_picks_a_playable_video(client):
    r = client.get("/random?channel=Uploads")
    assert r.headers["location"] == "/watch/regular_vid?channel=Uploads"
    assert "/embed/regular_vid" in client.get(r.headers["location"]).text
