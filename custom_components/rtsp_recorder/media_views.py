"""HTTP views that serve thumbnails and recorded videos."""

import asyncio
import logging
import os

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


class ThumbnailView(HomeAssistantView):
    """HTTP View to serve thumbnails from any configured path."""

    url = "/api/rtsp_recorder/thumbnail/{camera}/{filename}"
    name = "api:rtsp_recorder:thumbnail"
    requires_auth = False  # Thumbnails are not sensitive

    def __init__(self, hass):
        """Initialize with hass instance to read path dynamically."""
        self._hass = hass

    def _get_snapshot_path(self) -> str:
        """Get current snapshot path from config (dynamic lookup)."""
        # v1.2.3: Read path dynamically so config changes take effect without restart
        try:
            domain_data = self._hass.data.get(DOMAIN, {})
            return domain_data.get("snapshot_path", "/config/www/thumbnails")
        except Exception:
            return "/config/www/thumbnails"

    async def get(
        self, request: web.Request, camera: str, filename: str
    ) -> web.Response:
        """Handle thumbnail request."""
        # Security: Prevent path traversal
        if ".." in camera or ".." in filename or "/" in filename or "\\" in filename:
            return web.Response(status=403, text="Forbidden")

        # Build full path - use dynamic path lookup
        snapshot_path = self._get_snapshot_path()
        file_path = os.path.join(snapshot_path, camera, filename)

        # Read file in executor to avoid blocking the event loop
        def _read_file():
            if not os.path.isfile(file_path):
                return None
            with open(file_path, "rb") as f:
                return f.read()

        # Determine content type
        content_type = "image/jpeg"
        if filename.lower().endswith(".png"):
            content_type = "image/png"
        elif filename.lower().endswith(".webp"):
            content_type = "image/webp"

        try:
            loop = asyncio.get_event_loop()
            data = await loop.run_in_executor(None, _read_file)
            if data is None:
                return web.Response(status=404, text="Not found")
            return web.Response(body=data, content_type=content_type)
        except Exception as e:
            _LOGGER.error(f"Error reading thumbnail {file_path}: {e}")
            return web.Response(status=500, text="Internal error")


class VideoStreamView(HomeAssistantView):
    """v1.3.3: HTTP View to serve video files with Range request support.

    Mobile browsers require HTTP Range requests (partial content / byte-range)
    for smooth progressive video playback. HA's built-in media_source may not
    always serve Range headers correctly, especially for fragmented MP4 files.

    This endpoint serves videos directly with proper:
    - Accept-Ranges: bytes header
    - HTTP 206 Partial Content for Range requests
    - Content-Range header for byte range responses
    - Correct Content-Type: video/mp4
    """

    url = "/api/rtsp_recorder/video/{camera}/{filename}"
    name = "api:rtsp_recorder:video"
    requires_auth = True  # Videos require authentication

    def __init__(self, hass):
        self._hass = hass

    def _get_storage_path(self) -> str:
        """Get current storage path from config."""
        try:
            domain_data = self._hass.data.get(DOMAIN, {})
            return domain_data.get(
                "storage_path", "/media/rtsp_recorder/ring_recordings"
            )
        except Exception:
            return "/media/rtsp_recorder/ring_recordings"

    async def get(
        self, request: web.Request, camera: str, filename: str
    ) -> web.StreamResponse:
        """Handle video request with Range support for progressive playback."""
        # Security: Prevent path traversal
        if ".." in camera or ".." in filename or "/" in filename or "\\" in filename:
            return web.Response(status=403, text="Forbidden")

        if not filename.lower().endswith(".mp4"):
            return web.Response(status=400, text="Only MP4 supported")

        storage_path = self._get_storage_path()
        file_path = os.path.join(storage_path, camera, filename)

        # Check file exists
        if not os.path.isfile(file_path):
            return web.Response(status=404, text="Not found")

        file_size = os.path.getsize(file_path)

        # Parse Range header
        range_header = request.headers.get("Range")

        if range_header:
            # Parse "bytes=START-END"
            try:
                range_spec = range_header.replace("bytes=", "")
                parts = range_spec.split("-")
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if parts[1] else file_size - 1

                # Clamp to file size
                end = min(end, file_size - 1)
                length = end - start + 1

                response = web.StreamResponse(
                    status=206,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(length),
                        "Content-Range": f"bytes {start}-{end}/{file_size}",
                        "Accept-Ranges": "bytes",
                        "Cache-Control": "public, max-age=3600",
                    },
                )
                await response.prepare(request)

                # Stream the requested byte range
                def _read_range():
                    with open(file_path, "rb") as f:
                        f.seek(start)
                        return f.read(length)

                loop = asyncio.get_event_loop()
                data = await loop.run_in_executor(None, _read_range)
                await response.write(data)
                return response

            except (ValueError, IndexError):
                return web.Response(status=416, text="Invalid Range")
        else:
            # No Range header - serve full file with Accept-Ranges
            response = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Length": str(file_size),
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "public, max-age=3600",
                },
            )
            await response.prepare(request)

            # Stream in 256KB chunks to avoid memory issues
            CHUNK_SIZE = 256 * 1024

            def _read_chunks():
                chunks = []
                with open(file_path, "rb") as f:
                    while True:
                        chunk = f.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        chunks.append(chunk)
                return chunks

            loop = asyncio.get_event_loop()
            chunks = await loop.run_in_executor(None, _read_chunks)
            for chunk in chunks:
                await response.write(chunk)
            return response
