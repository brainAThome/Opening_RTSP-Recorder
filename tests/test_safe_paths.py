"""File requests must stay below the configured folder (path traversal)."""

import asyncio

import pytest

from safe_paths import IMAGE_SUFFIXES, VIDEO_SUFFIXES, resolve_media_file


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
    """aiohttp hands ``%2F`` decoded to the view, so check the decoded value."""
    web = pytest.importorskip("aiohttp.web")
    from aiohttp import ClientSession
    from yarl import URL

    seen = []

    async def view(request):
        camera, filename = request.match_info["camera"], request.match_info["filename"]
        seen.append(camera)
        target = resolve_media_file(str(media), camera, filename, IMAGE_SUFFIXES)
        return (
            web.Response(body=target.read_bytes())
            if target
            else web.Response(status=404)
        )

    async def run():
        app = web.Application()
        app.router.add_get("/thumbnail/{camera}/{filename}", view)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        encoded = str(media.parent / "secret").replace("/", "%2F")
        try:
            async with ClientSession() as session:
                codes = []
                for path in ("Garten%20hinten/a.JPG", f"{encoded}/private.jpg"):
                    async with session.get(
                        URL(f"http://127.0.0.1:{port}/thumbnail/{path}", encoded=True)
                    ) as answer:
                        codes.append(answer.status)
                return codes
        finally:
            await runner.cleanup()

    assert asyncio.run(run()) == [200, 404]
    assert seen[1].startswith("/")
