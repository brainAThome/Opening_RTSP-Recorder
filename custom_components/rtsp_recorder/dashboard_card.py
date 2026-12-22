"""Installs the dashboard card and registers it as a Lovelace resource."""

import asyncio
import logging

from homeassistant.components.frontend import add_extra_js_url

_LOGGER = logging.getLogger(__name__)


async def _install_dashboard_card(hass) -> bool:
    """Install the dashboard card JS file to /config/www/ and register it.

    This ensures the card is automatically available after HACS installation
    without requiring manual file copying.
    """
    import shutil
    import hashlib
    from pathlib import Path

    # Source: JS file bundled with the integration
    source_file = Path(__file__).parent / "rtsp-recorder-card.js"

    # Destination: /config/www/rtsp-recorder-card.js
    www_dir = Path(hass.config.path("www"))
    dest_file = www_dir / "rtsp-recorder-card.js"

    def _get_file_hash(filepath: Path) -> str:
        """Calculate MD5 hash of a file."""
        hash_md5 = hashlib.md5(usedforsecurity=False)
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                hash_md5.update(chunk)
        return hash_md5.hexdigest()

    try:
        # Create www directory if it doesn't exist
        www_dir.mkdir(parents=True, exist_ok=True)

        # Check if source exists
        if not source_file.exists():
            _LOGGER.warning(f"Dashboard card source not found: {source_file}")
            return False

        # Always check if update is needed by comparing file hashes
        needs_copy = True

        if dest_file.exists():
            # Compare file hashes to detect any changes (including version updates)
            def _compare_hashes():
                source_hash = _get_file_hash(source_file)
                dest_hash = _get_file_hash(dest_file)
                return source_hash != dest_hash

            loop = asyncio.get_event_loop()
            needs_copy = await loop.run_in_executor(None, _compare_hashes)

            if not needs_copy:
                _LOGGER.debug("Dashboard card already up-to-date (same hash)")

        if needs_copy:
            # Run file copy in executor to avoid blocking
            def _do_copy():
                shutil.copy2(source_file, dest_file)

            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, _do_copy)
            _LOGGER.info(f"Dashboard card installed/updated to {dest_file}")

        # Register as Lovelace resource (idempotent - won't duplicate)
        resource_url = "/local/rtsp-recorder-card.js"

        # Use add_extra_js_url for automatic registration
        # This is the simplest approach - HA handles deduplication
        add_extra_js_url(hass, resource_url)
        _LOGGER.debug(f"Dashboard card registered as frontend resource: {resource_url}")

        return True

    except Exception as e:
        _LOGGER.error(f"Failed to install dashboard card: {e}")
        return False
