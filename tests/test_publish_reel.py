# -*- coding: utf-8 -*-
"""Mocked tests for Instagram upload paths and YouTube skip-on-retry."""
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import publish_reel


TOKEN = "test-token"
REPO_RAW = "https://raw.githubusercontent.com/listosha/listosh_reels/main"
RELEASE_URL = (
    "https://github.com/listosha/listosh_reels/releases/download/"
    "reels-4k-2026-12/mify-911-antifriz.mp4"
)
PROCESSING_FAILED = (
    '{"debug_info":{"retriable":false,"type":"ProcessingFailedError",'
    '"message":"Request processing failed"}}'
)


class FakeResponse:
    def __init__(self, payload=None, status_code=200, text=None, url=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        if text is not None:
            self.text = text
        elif isinstance(payload, (dict, list)):
            self.text = json.dumps(payload)
        else:
            self.text = str(payload or "")
        self.ok = 200 <= status_code < 300
        self.url = url

    def json(self):
        if isinstance(self._payload, (dict, list)):
            return self._payload
        return json.loads(self.text)

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _write_video(path: Path, size: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", TOKEN)
    monkeypatch.setattr(publish_reel, "GRAPH", "https://graph.facebook.com/v21.0")
    monkeypatch.setattr(publish_reel, "IG_USER_ID", "17841403939108726")
    monkeypatch.setattr(publish_reel, "REPO_RAW", REPO_RAW)
    monkeypatch.setattr(publish_reel, "PLATFORMS", ["ig", "yt"])
    monkeypatch.setattr(publish_reel.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        publish_reel.requests, "head",
        lambda url, allow_redirects=True, timeout=None: FakeResponse({}, url=url),
    )
    (tmp_path / "thumbs").mkdir()
    (tmp_path / "thumbs" / "clip.jpg").write_bytes(b"jpeg")
    (tmp_path / "thumbs" / "mify-911-antifriz.jpg").write_bytes(b"jpeg")
    return tmp_path


def test_git_hosted_reel_still_uses_video_url(workdir):
    _write_video(workdir / "videos" / "clip.mp4", 1024)
    posts = []

    def fake_post(url, params=None, headers=None, data=None, timeout=None):
        posts.append({"url": url, "params": params or {}, "headers": headers})
        if str(url).endswith("/media"):
            return FakeResponse({"id": "cid-small"})
        if str(url).endswith("/media_publish"):
            return FakeResponse({"id": "media-small"})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, params=None, timeout=None):
        if params and "status_code" in (params.get("fields") or ""):
            return FakeResponse({"status_code": "FINISHED"})
        return FakeResponse({"permalink": "https://www.instagram.com/reel/small/"})

    with patch.object(publish_reel.requests, "post", side_effect=fake_post), \
            patch.object(publish_reel.requests, "get", side_effect=fake_get):
        link = publish_reel.publish_ig("clip", "caption", {"slug": "clip"})

    assert link.endswith("/small/")
    media = [p for p in posts if str(p["url"]).endswith("/media")]
    assert len(media) == 1
    assert media[0]["params"]["video_url"] == f"{REPO_RAW}/videos/clip.mp4"
    assert "upload_type" not in media[0]["params"]
    assert not any("rupload.facebook.com" in str(p["url"]) for p in posts)


def test_release_video_url_over_100mb_uses_instagram_video_url(workdir):
    """A 113 MB GitHub Release reel must go through video_url, not rupload."""
    _write_video(workdir / "videos" / "mify-911-antifriz.mp4", 113 * 1024 * 1024)
    entry = {"slug": "mify-911-antifriz", "video_url": RELEASE_URL}
    posts = []

    def fake_post(url, params=None, headers=None, data=None, timeout=None):
        posts.append({"url": url, "params": params or {}})
        if str(url).endswith("/media"):
            return FakeResponse({"id": "cid-911"})
        if str(url).endswith("/media_publish"):
            return FakeResponse({"id": "media-911"})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, params=None, timeout=None):
        if params and "status_code" in (params.get("fields") or ""):
            return FakeResponse({"status_code": "FINISHED"})
        return FakeResponse({"permalink": "https://www.instagram.com/reel/antifriz/"})

    with patch.object(publish_reel.requests, "post", side_effect=fake_post), \
            patch.object(publish_reel.requests, "get", side_effect=fake_get):
        link = publish_reel.publish_ig("mify-911-antifriz", "caption", entry)

    assert "antifriz" in link
    media = [p for p in posts if str(p["url"]).endswith("/media")]
    assert len(media) == 1
    assert media[0]["params"]["video_url"] == RELEASE_URL
    assert media[0]["params"].get("upload_type") != "resumable"
    assert not any("rupload.facebook.com" in str(p["url"]) for p in posts)


def test_rupload_processing_failed_polls_until_finished(workdir):
    """False ProcessingFailedError on rupload should poll the container, not abort."""
    # No public URL: GitHub raw cannot host this >100 MB file, so resumable is used.
    _write_video(workdir / "videos" / "local-only.mp4", 113 * 1024 * 1024)
    (workdir / "thumbs" / "local-only.jpg").write_bytes(b"jpeg")
    status_reads = {"n": 0}

    def fake_post(url, params=None, headers=None, data=None, timeout=None):
        if str(url).endswith("/media"):
            assert params.get("upload_type") == "resumable"
            return FakeResponse({
                "id": "cid-resume",
                "uri": "https://rupload.facebook.com/ig-api-upload/v21.0/cid-resume",
            })
        if "rupload.facebook.com" in str(url):
            return FakeResponse(status_code=400, text=PROCESSING_FAILED, payload={})
        if str(url).endswith("/media_publish"):
            return FakeResponse({"id": "media-resume"})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, params=None, timeout=None):
        if params and "status_code" in (params.get("fields") or ""):
            status_reads["n"] += 1
            if status_reads["n"] < 3:
                return FakeResponse({"status_code": "IN_PROGRESS"})
            return FakeResponse({"status_code": "FINISHED"})
        return FakeResponse({"permalink": "https://www.instagram.com/reel/resumed/"})

    with patch.object(publish_reel, "REPO_RAW", ""), \
            patch.object(publish_reel.requests, "post", side_effect=fake_post), \
            patch.object(publish_reel.requests, "get", side_effect=fake_get):
        link = publish_reel.publish_ig("local-only", "caption", {"slug": "local-only"})

    assert link.endswith("/resumed/")
    assert status_reads["n"] >= 3


def test_rupload_processing_failed_raises_when_container_errors(workdir):
    _write_video(workdir / "videos" / "local-only.mp4", 113 * 1024 * 1024)
    (workdir / "thumbs" / "local-only.jpg").write_bytes(b"jpeg")
    status_reads = {"n": 0}

    def fake_post(url, params=None, headers=None, data=None, timeout=None):
        if str(url).endswith("/media"):
            return FakeResponse({
                "id": "cid-bad",
                "uri": "https://rupload.facebook.com/ig-api-upload/v21.0/cid-bad",
            })
        if "rupload.facebook.com" in str(url):
            return FakeResponse(status_code=400, text=PROCESSING_FAILED, payload={})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, params=None, timeout=None):
        status_reads["n"] += 1
        return FakeResponse({"status_code": "ERROR", "status": "broken"})

    with patch.object(publish_reel, "REPO_RAW", ""), \
            patch.object(publish_reel.requests, "post", side_effect=fake_post), \
            patch.object(publish_reel.requests, "get", side_effect=fake_get):
        with pytest.raises(RuntimeError, match="IG processing ERROR"):
            publish_reel.publish_ig("local-only", "caption", {"slug": "local-only"})
    assert status_reads["n"] >= 1


def test_video_url_failure_falls_back_to_resumable(workdir):
    _write_video(workdir / "videos" / "mify-911-antifriz.mp4", 113 * 1024 * 1024)
    entry = {"slug": "mify-911-antifriz", "video_url": RELEASE_URL}
    paths = []

    def fake_post(url, params=None, headers=None, data=None, timeout=None):
        params = params or {}
        if str(url).endswith("/media") and params.get("video_url"):
            paths.append("video_url")
            return FakeResponse({"error": {"message": "media download failed"}})
        if str(url).endswith("/media") and params.get("upload_type") == "resumable":
            paths.append("resumable")
            return FakeResponse({
                "id": "cid-fallback",
                "uri": "https://rupload.facebook.com/ig-api-upload/v21.0/cid-fallback",
            })
        if "rupload.facebook.com" in str(url):
            paths.append("rupload")
            return FakeResponse({"success": True, "message": "Upload successful."})
        if str(url).endswith("/media_publish"):
            paths.append("publish")
            return FakeResponse({"id": "media-fallback"})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, params=None, timeout=None):
        if params and "status_code" in (params.get("fields") or ""):
            return FakeResponse({"status_code": "FINISHED"})
        return FakeResponse({"permalink": "https://www.instagram.com/reel/fallback/"})

    with patch.object(publish_reel.requests, "post", side_effect=fake_post), \
            patch.object(publish_reel.requests, "get", side_effect=fake_get):
        link = publish_reel.publish_ig("mify-911-antifriz", "caption", entry)

    assert link.endswith("/fallback/")
    assert paths == ["video_url", "resumable", "rupload", "publish"]


def test_successful_publish_is_not_retried_when_permalink_lookup_fails(workdir):
    _write_video(workdir / "videos" / "mify-911-antifriz.mp4", 113 * 1024 * 1024)
    entry = {"slug": "mify-911-antifriz", "video_url": RELEASE_URL}
    posts = []

    def fake_post(url, params=None, headers=None, data=None, timeout=None):
        posts.append(str(url))
        if str(url).endswith("/media"):
            return FakeResponse({"id": "cid-published"})
        if str(url).endswith("/media_publish"):
            return FakeResponse({"id": "media-published"})
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, params=None, timeout=None):
        if params and "status_code" in (params.get("fields") or ""):
            return FakeResponse({"status_code": "FINISHED"})
        raise RuntimeError("permalink timeout")

    with patch.object(publish_reel.requests, "post", side_effect=fake_post), \
            patch.object(publish_reel.requests, "get", side_effect=fake_get):
        link = publish_reel.publish_ig("mify-911-antifriz", "caption", entry)

    assert link.endswith("media-published")
    assert sum(1 for url in posts if url.endswith("/media_publish")) == 1
    assert not any("rupload.facebook.com" in url for url in posts)
    assert sum(1 for url in posts if url.endswith("/media")) == 1


def test_retry_publishes_instagram_without_reuploading_youtube(workdir, monkeypatch):
    _write_video(workdir / "videos" / "mify-911-antifriz.mp4", 2048)
    schedule = [{
        "slug": "mify-911-antifriz",
        "date": "2020-01-01",
        "time": "19:00",
        "status": "pending",
        "title": "Разбор 9-1-1",
        "caption": "caption",
        "tags": ["печень"],
        "video_url": RELEASE_URL,
        "branch": "A",
        "yt_video_id": "phyF1ufgAWo",
        "yt_url": "https://youtu.be/phyF1ufgAWo",
    }, {
        "slug": "mify-01-chay-moloko",
        "date": "2026-12-27",
        "time": "19:00",
        "status": "pending",
        "title": "Чай",
        "caption": "caption",
    }]
    (workdir / "schedule.json").write_text(
        json.dumps(schedule, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(publish_reel, "SCHEDULE_FILE", "schedule.json")

    yt = Mock(side_effect=AssertionError("YouTube must not be uploaded again"))
    ig = Mock(return_value="https://www.instagram.com/reel/antifriz/")

    with patch.object(publish_reel, "publish_yt", yt), \
            patch.object(publish_reel, "publish_ig", ig), \
            patch.object(publish_reel, "ensure_video", return_value="videos/mify-911-antifriz.mp4"):
        rc = publish_reel.main()

    assert rc == 0
    yt.assert_not_called()
    ig.assert_called_once()
    saved = json.loads((workdir / "schedule.json").read_text(encoding="utf-8"))
    first, second = saved
    assert first["status"] == "published"
    assert first["results"]["instagram"].endswith("/antifriz/")
    assert first["results"]["youtube"] == "https://youtu.be/phyF1ufgAWo"
    assert second["status"] == "pending"
    assert second["slug"] == "mify-01-chay-moloko"
