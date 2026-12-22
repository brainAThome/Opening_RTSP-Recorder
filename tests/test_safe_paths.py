"""File requests must stay below the configured folder (path traversal)."""

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "rtsp_recorder"))

from safe_paths import (  # noqa: E402
    IMAGE_SUFFIXES,
    VIDEO_SUFFIXES,
    resolve_media_file,
)


@pytest.fixture
def media(tmp_path):
    """Folder with one camera next to a file that must never be served."""
    base = tmp_path / "thumbnails"
    (base / "Garten hinten").mkdir(parents=True)
    (base / "Garten hinten" / "a.JPG").write_bytes(b"image")
    (base / "Garten hinten" / "notes.txt").write_text("text")
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "secrets.yaml").write_text("password")
    (secret / "private.jpg").write_bytes(b"private")
    (base / "link").symlink_to(secret, target_is_directory=True)
    return base


def test_serves_image_below_base(media):
    target = resolve_media_file(str(media), "Garten hinten", "a.JPG", IMAGE_SUFFIXES)
    assert target is not None and target.read_bytes() == b"image"


@pytest.mark.parametrize(
    ("camera", "filename"),
    [
        ("/etc", "hostname"),
        ("..", "secret"),
        ("../secret", "private.jpg"),
        ("Garten hinten/../../secret", "private.jpg"),
        ("Garten hinten", "../../secret/private.jpg"),
        ("Garten hinten", "/etc/hostname"),
        ("Garten hinten\\..", "a.JPG"),
        ("Garten hinten", "a.JPG\0.jpg"),
        ("", "a.JPG"),
        (".", "a.JPG"),
        ("link", "private.jpg"),
        ("Garten hinten", "notes.txt"),
        ("Garten hinten", "missing.jpg"),
        ("Garten hinten", "x" * 300 + ".jpg"),
    ],
)
def test_rejects_everything_else(media, camera, filename):
    assert resolve_media_file(str(media), camera, filename, IMAGE_SUFFIXES) is None


def test_rejects_absolute_camera_with_allowed_suffix(media):
    secret = media.parent / "secret"
    assert (
        resolve_media_file(str(media), str(secret), "private.jpg", IMAGE_SUFFIXES)
        is None
    )


def test_video_suffix_only(media):
    assert (
        resolve_media_file(str(media), "Garten hinten", "a.JPG", VIDEO_SUFFIXES) is None
    )


def test_encoded_slash_through_aiohttp(media):
    """aiohttp hands ``%2F`` decoded to the view, so check the decoded value.

    Resolves the route without a server, because the Home Assistant test plugin
    blocks sockets. The loop is our own: asyncio.run() would leave later tests
    without a current event loop.
    """
    web = pytest.importorskip("aiohttp.web")
    from aiohttp.test_utils import make_mocked_request

    app = web.Application()
    app.router.add_get("/thumbnail/{camera}/{filename}", lambda request: None)

    def answer(path):
        loop = asyncio.new_event_loop()
        try:
            request = make_mocked_request("GET", f"/thumbnail/{path}")
            match = loop.run_until_complete(app.router.resolve(request))
        finally:
            loop.close()
        camera, filename = match["camera"], match["filename"]
        return camera, resolve_media_file(str(media), camera, filename, IMAGE_SUFFIXES)

    secret = str(media.parent / "secret")
    camera, target = answer("Garten%20hinten/a.JPG")
    assert camera == "Garten hinten" and target is not None
    camera, target = answer(f"{secret.replace('/', '%2F')}/private.jpg")
    assert camera == secret and target is None
