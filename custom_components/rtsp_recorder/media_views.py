"""HTTP view that serves thumbnails."""

import asyncio
import logging

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import DOMAIN
from .safe_paths import IMAGE_SUFFIXES, resolve_media_file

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

        # Read file in executor to avoid blocking the event loop
        def _read_file():
            # Security: only images below the snapshot folder, see safe_paths.py
            target = resolve_media_file(
                self._get_snapshot_path(), camera, filename, IMAGE_SUFFIXES
            )
            return target.read_bytes() if target else None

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
            _LOGGER.error("Error reading thumbnail: %s", e)
            return web.Response(status=500, text="Internal error")
