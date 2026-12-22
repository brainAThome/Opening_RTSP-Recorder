"""RTSP Recorder Integration.

This is the main integration file that handles:
- Home Assistant setup and configuration
- Motion listener registration
- Scheduled cleanup and auto-analysis
- WebSocket and Service registration (via imported modules)

HIGH-001 Fix: Modularized from 1619 lines to ~450 lines.
WebSocket handlers moved to websocket_handlers.py
Service handlers moved to services.py
"""

import logging
import os
import re
import traceback
import asyncio
import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.components.frontend import add_extra_js_url, async_remove_panel
from homeassistant.components.http import StaticPathConfig
from homeassistant.components import panel_custom
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.event import async_track_state_change_event

# Internal modules
from .retention import cleanup_recordings, cleanup_analysis_data
from .analysis import detect_available_devices
from . import camera_settings as _cam_settings

# Modularized Imports
from .const import (
    DOMAIN,
    DEFAULT_MAX_CONCURRENT_ANALYSES,
    DEFAULT_STORAGE_PATH,
    DEFAULT_SNAPSHOT_PATH,
)
from .helpers import (
    log_to_file,
    _validate_person_name,
    _parse_hhmm,
    _set_analysis_semaphore_limit,
    get_system_stats,
)
from .people_db import (
    _load_people_db,
    enable_sqlite_backend,
    log_recognition_event,  # v1.1.0: Movement profile
)
from .analysis_helpers import _find_analysis_for_video

# NEW: Modularized handlers (HIGH-001 Fix)
from .websocket_handlers import (
    register_websocket_handlers,
    register_people_websocket_handlers,
)
from .media_views import ThumbnailView, VideoStreamView
from .services import register_services
from .rate_limiter import RateLimiter, RateLimitConfig

_LOGGER = logging.getLogger(__name__)


async def _install_dashboard_card(hass) -> bool:
    """Install the dashboard card JS file and register it as Lovelace resource.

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


async def async_setup(hass, config) -> bool:
    """Set up the RTSP Recorder component."""
    return True


async def async_setup_entry(hass, entry: ConfigEntry) -> bool:
    """Set up RTSP Recorder from a config entry."""
    log_to_file(f"START: Setting up RTSP Recorder entry {entry.entry_id}")

    # v1.2.5: Auto-install dashboard card
    await _install_dashboard_card(hass)

    # Merge data and options
    config_data = {**entry.data, **entry.options}

    # Extract configuration values (v1.2.3: use constants for consistent defaults)
    storage_path = config_data.get("storage_path", DEFAULT_STORAGE_PATH)
    snapshot_path_base = config_data.get("snapshot_path", DEFAULT_SNAPSHOT_PATH)
    retention_days = config_data.get("retention_days", 7)
    snapshot_retention_days = config_data.get("snapshot_retention_days", 7)
    retention_hours = config_data.get("retention_hours", 0)
    cleanup_interval_hours = int(config_data.get("cleanup_interval_hours", 24))
    analysis_enabled = config_data.get("analysis_enabled", True)
    analysis_device = config_data.get("analysis_device", "cpu")
    analysis_objects = config_data.get("analysis_objects", ["person"])
    analysis_output_path = config_data.get(
        "analysis_output_path", os.path.join(storage_path, "_analysis")
    )
    analysis_frame_interval = int(config_data.get("analysis_frame_interval", 2))
    analysis_max_concurrent = int(
        config_data.get("analysis_max_concurrent", DEFAULT_MAX_CONCURRENT_ANALYSES)
    )
    analysis_detector_url = config_data.get("analysis_detector_url", "")
    analysis_detector_confidence = float(
        config_data.get("analysis_detector_confidence", 0.4)
    )
    analysis_face_enabled = bool(config_data.get("analysis_face_enabled", False))
    analysis_face_confidence = float(config_data.get("analysis_face_confidence", 0.2))
    analysis_face_match_threshold = float(
        config_data.get("analysis_face_match_threshold", 0.35)
    )
    analysis_face_multiscale = bool(config_data.get("analysis_face_multiscale", True))
    analysis_overlay_smoothing = bool(
        config_data.get("analysis_overlay_smoothing", False)
    )
    analysis_overlay_smoothing_alpha = float(
        config_data.get("analysis_overlay_smoothing_alpha", 0.35)
    )
    analysis_face_store_embeddings = bool(
        config_data.get("analysis_face_store_embeddings", True)
    )
    analysis_auto_enabled = config_data.get("analysis_auto_enabled", False)
    analysis_auto_mode = config_data.get("analysis_auto_mode", "daily")
    analysis_auto_time = config_data.get("analysis_auto_time", "03:00")
    analysis_auto_interval_hours = int(
        config_data.get("analysis_auto_interval_hours", 24)
    )
    analysis_auto_since_days = int(config_data.get("analysis_auto_since_days", 1))
    analysis_auto_limit = int(config_data.get("analysis_auto_limit", 50))
    analysis_auto_skip_existing = bool(
        config_data.get("analysis_auto_skip_existing", True)
    )
    analysis_auto_new = bool(config_data.get("analysis_auto_new", False))
    analysis_auto_force_coral = bool(
        config_data.get("analysis_auto_force_coral", False)
    )
    person_entities_enabled = bool(config_data.get("person_entities_enabled", False))
    analysis_perf_cpu_entity = config_data.get("analysis_perf_cpu_entity")
    analysis_perf_igpu_entity = config_data.get("analysis_perf_igpu_entity")
    analysis_perf_coral_entity = config_data.get("analysis_perf_coral_entity")

    # Apply max concurrent analyses limit
    _set_analysis_semaphore_limit(analysis_max_concurrent)

    # Build override map for per-camera retention
    known_settings = [
        "storage_path",
        "snapshot_path",
        "retention_days",
        "snapshot_retention_days",
        "retention_hours",
        "camera_filter",
        "analysis_enabled",
        "analysis_device",
        "analysis_objects",
        "analysis_output_path",
        "analysis_frame_interval",
        "analysis_max_concurrent",
        "analysis_detector_url",
        "analysis_detector_confidence",
        "analysis_face_enabled",
        "analysis_face_confidence",
        "analysis_face_match_threshold",
        "analysis_overlay_smoothing",
        "analysis_overlay_smoothing_alpha",
        "analysis_face_store_embeddings",
        "analysis_auto_enabled",
        "analysis_auto_mode",
        "analysis_auto_time",
        "analysis_auto_interval_hours",
        "analysis_auto_since_days",
        "analysis_auto_limit",
        "analysis_auto_skip_existing",
        "analysis_auto_new",
        "analysis_auto_force_coral",
        "person_entities_enabled",
        "analysis_perf_cpu_entity",
        "analysis_perf_igpu_entity",
        "analysis_perf_coral_entity",
    ]

    override_map = {}
    for key, value in config_data.items():
        if key in known_settings:
            continue
        if key.startswith("retention_hours_"):
            camera_name = key.replace("retention_hours_", "")
            if isinstance(value, (int, float)) and value > 0:
                override_map[camera_name] = value

    log_to_file(
        f"Config: Path={storage_path}, Video={retention_days}d, "
        f"Snap={snapshot_retention_days}d"
    )
    if override_map:
        log_to_file(f"Active Overrides: {override_map}")

    try:
        # Register dashboard resource
        add_extra_js_url(hass, "/local/rtsp-recorder-card.js")

        # 1. Ensure base folders exist
        if not os.path.exists(storage_path):
            os.makedirs(storage_path, exist_ok=True)
        if not os.path.exists(snapshot_path_base):
            os.makedirs(snapshot_path_base, exist_ok=True)
        if not os.path.exists(analysis_output_path):
            os.makedirs(analysis_output_path, exist_ok=True)

        # 2. Store snapshot_path in hass.data for dynamic access by ThumbnailView
        hass.data.setdefault(DOMAIN, {})["snapshot_path"] = snapshot_path_base
        log_to_file(f"Snapshot path stored in hass.data: {snapshot_path_base}")

        # 2b. Register HTTP endpoint for thumbnails (v1.0.9+)
        # This allows thumbnails to be served from any configured path
        # v1.2.3: Only register once - view reads path dynamically from hass.data
        if not hass.data[DOMAIN].get("thumbnail_view_registered"):
            hass.http.register_view(ThumbnailView(hass))
            hass.data[DOMAIN]["thumbnail_view_registered"] = True
            log_to_file("Registered thumbnail endpoint: /api/rtsp_recorder/thumbnail/")
        else:
            log_to_file(
                "Thumbnail endpoint already registered, path updated dynamically"
            )

        # 2c. Register HTTP endpoint for video streaming with Range support (v1.3.3)
        # Mobile browsers need Range requests for progressive MP4 playback
        if not hass.data[DOMAIN].get("video_view_registered"):
            hass.http.register_view(VideoStreamView(hass))
            hass.data[DOMAIN]["video_view_registered"] = True
            hass.data[DOMAIN]["storage_path"] = storage_path
            log_to_file("Registered video stream endpoint: /api/rtsp_recorder/video/")
        else:
            hass.data[DOMAIN]["storage_path"] = storage_path
            log_to_file(
                "Video stream endpoint already registered, path updated dynamically"
            )

        # 3. Initialize SQLite database backend (v1.1.0j: SQLite-only)
        log_to_file("Enabling SQLite backend for people database...")
        if enable_sqlite_backend("/config"):
            log_to_file("SQLite backend enabled successfully")
        else:
            log_to_file("ERROR: SQLite backend initialization failed!")

        # Load people database from SQLite
        await _load_people_db()

        # ===== Helper functions needed by services =====

        def _sensor_snapshot() -> dict[str, Any]:
            """Get sensor values snapshot for analysis."""

            def _get_value(entity_id: str | None) -> dict[str, Any] | None:
                if not entity_id:
                    return None
                state = hass.states.get(entity_id)
                if not state:
                    return {"entity_id": entity_id, "state": None, "unit": None}
                return {
                    "entity_id": entity_id,
                    "state": state.state,
                    "unit": state.attributes.get("unit_of_measurement"),
                }

            return {
                "cpu": _get_value(analysis_perf_cpu_entity),
                "igpu": _get_value(analysis_perf_igpu_entity),
                "coral": _get_value(analysis_perf_coral_entity),
                "ts": datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y%m%d_%H%M%S"
                ),
            }

        async def _fetch_remote_devices(url: str) -> list[str]:
            """Fetch available devices from detector service."""
            if not url:
                return []
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        f"{url.rstrip('/')}/info", timeout=5
                    ) as resp:
                        if resp.status != 200:
                            return []
                        data = await resp.json()
                        return data.get("devices", [])
            except Exception:
                return []

        async def _resolve_auto_device() -> str:
            """Resolve device for auto-analysis (prefer Coral if configured)."""
            if not analysis_auto_force_coral:
                return analysis_device
            devices = []
            if analysis_detector_url:
                devices = await _fetch_remote_devices(analysis_detector_url)
            if not devices:
                devices = await hass.async_add_executor_job(detect_available_devices)
            return "coral_usb" if "coral_usb" in devices else analysis_device

        # ===== Person entity helpers =====

        def _person_entity_id(name: str) -> str:
            """Generate entity ID for person."""
            slug = re.sub(r"[^a-z0-9_]+", "_", name.strip().lower())
            slug = re.sub(r"_+", "_", slug).strip("_")
            return f"binary_sensor.rtsp_recorder_person_{slug or 'unknown'}"

        def _extract_camera_from_path(video_path: str | None) -> str | None:
            """Extract camera name from video path (for person entity attributes)."""
            if not video_path:
                return None
            parts = video_path.replace("\\", "/").split("/")
            if len(parts) >= 2:
                camera = parts[-2] if parts[-2] else parts[-1]
                return camera.replace("_", " ") if camera else None
            return None

        def _set_person_entity(
            name: str,
            similarity: float | None,
            video_path: str | None,
            camera: str | None,
        ):
            """Set person entity state."""
            if not person_entities_enabled:
                return
            entity_id = _person_entity_id(name)
            attrs = {
                "friendly_name": f"RTSP Person {name}"
                + (f" ({camera})" if camera else ""),  # v1.1.0: Show camera in history
                "person_name": name,
                "similarity": similarity,
                "camera": camera,
                "video_path": video_path,
                "last_seen": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            hass.states.async_set(entity_id, "on", attrs)

            # v1.1.0k: Log to recognition_history for movement profile
            try:
                hass.async_create_task(
                    log_recognition_event(
                        camera_name=camera or "Unknown",
                        person_name=name,
                        confidence=similarity,
                        recording_path=video_path,
                        metadata={"source": "person_entity"},
                    )
                )
                log_to_file(f"Logged recognition event: {name} at {camera}")
            except Exception as e:
                log_to_file(f"Failed to log recognition event: {e}")

            timers = hass.data.setdefault(DOMAIN, {}).setdefault(
                "person_entity_timers", {}
            )
            if entity_id in timers:
                try:
                    timers[entity_id].cancel()
                except Exception as e:
                    _LOGGER.debug("Failed to cancel timer for %s: %s", entity_id, e)
            timers[entity_id] = hass.loop.call_later(
                10, lambda: hass.states.async_set(entity_id, "off", attrs)
            )  # v1.1.0: Reduced from 30s

        def _extract_person_matches(result: dict) -> dict[str, dict[str, Any]]:
            """Extract person matches from analysis result."""
            matches: dict[str, dict[str, Any]] = {}

            def _add_match(name: str, similarity: float | None):
                if not name:
                    return
                prev = matches.get(name)
                if prev is None:
                    matches[name] = {"similarity": similarity}
                else:
                    prev_sim = prev.get("similarity")
                    if similarity is not None and (
                        prev_sim is None or similarity > prev_sim
                    ):
                        matches[name]["similarity"] = similarity

            detections = result.get("detections") or []
            for det in detections:
                for face in det.get("faces") or []:
                    match = face.get("match") or {}
                    name = (
                        match.get("name") or face.get("name") or face.get("person_name")
                    )
                    similarity = (
                        match.get("similarity") if match else face.get("similarity")
                    )
                    _add_match(name, similarity)

            for face in result.get("faces") or []:
                match = face.get("match") or {}
                name = match.get("name") or face.get("name") or face.get("person_name")
                similarity = (
                    match.get("similarity") if match else face.get("similarity")
                )
                _add_match(name, similarity)

            return matches

        def _update_person_entities_from_result(result: dict) -> bool:
            """Update person entities, including camera info, from analysis result."""
            if not person_entities_enabled:
                return False
            matches = _extract_person_matches(result)
            if not matches:
                return False
            video_path = result.get("video_path")
            camera = _extract_camera_from_path(video_path)
            for name, info in matches.items():
                _set_person_entity(name, info.get("similarity"), video_path, camera)
            return True

        async def _update_person_entities_for_video(video_path: str | None):
            """Update person entities for a video."""
            if not person_entities_enabled or not video_path:
                return
            try:
                result = await hass.async_add_executor_job(
                    _find_analysis_for_video, analysis_output_path, video_path
                )
                if result:
                    _update_person_entities_from_result(result)
            except Exception as e:
                _LOGGER.debug("Failed to update person entities for video: %s", e)

        # ===== Register Services (from services.py) =====

        service_handlers = register_services(
            hass=hass,
            entry=entry,
            config_data=config_data,
            storage_path=storage_path,
            snapshot_path_base=snapshot_path_base,
            analysis_output_path=analysis_output_path,
            analysis_detector_url=analysis_detector_url,
            analysis_frame_interval=analysis_frame_interval,
            analysis_objects=analysis_objects,
            analysis_device=analysis_device,
            analysis_enabled=analysis_enabled,
            analysis_auto_new=analysis_auto_new,
            analysis_detector_confidence=analysis_detector_confidence,
            analysis_face_enabled=analysis_face_enabled,
            analysis_face_confidence=analysis_face_confidence,
            analysis_face_match_threshold=analysis_face_match_threshold,
            analysis_face_multiscale=analysis_face_multiscale,
            analysis_overlay_smoothing=analysis_overlay_smoothing,
            analysis_overlay_smoothing_alpha=analysis_overlay_smoothing_alpha,
            analysis_face_store_embeddings=analysis_face_store_embeddings,
            person_entities_enabled=person_entities_enabled,
            get_sensor_snapshot_func=_sensor_snapshot,
            resolve_auto_device_func=_resolve_auto_device,
            update_person_entities_func=_update_person_entities_from_result,
            update_person_entities_for_video_func=_update_person_entities_for_video,
        )

        # Get handle_save_recording for motion handlers
        handle_save_recording = service_handlers["handle_save_recording"]
        _analyze_batch = service_handlers["analyze_batch"]

        # ===== Register Motion Listeners (Auto-Record) =====

        def _create_motion_handler(cam_name, record_duration, snap_delay):
            """Create closure for motion handler."""

            async def _motion_changed(event):
                new_state = event.data.get("new_state")
                old_state = event.data.get("old_state")
                old_state_val = old_state.state if old_state else "None"
                new_state_val = new_state.state if new_state else "None"
                log_to_file(
                    f"Motion state change: {event.data['entity_id']} "
                    f"[{old_state_val} -> {new_state_val}]"
                )
                if (
                    new_state
                    and new_state.state == "on"
                    and old_state
                    and old_state.state != "on"
                ):
                    log_to_file(
                        f"Motion detected on {event.data['entity_id']} "
                        f"-> Triggering {cam_name}"
                    )
                    await handle_save_recording(
                        camera_name=cam_name,
                        duration=record_duration,
                        snapshot_delay=snap_delay,
                    )

            return _motion_changed

        for key, value in config_data.items():
            try:
                # v1.2.0: Support new multi-sensor format (sensors_) and
                # legacy single sensor (sensor_)
                if key.startswith("sensors_"):
                    # New format: value is a list of entity IDs
                    camera_target = key.replace("sensors_", "")
                    if not _cam_settings.is_camera_enabled_suffix(
                        config_data, camera_target
                    ):
                        log_to_file(
                            f"Auto-Record uebersprungen: {camera_target} "
                            "ist deaktiviert"
                        )
                        continue
                    motion_entities = value if isinstance(value, list) else [value]

                    duration_key = f"duration_{camera_target}"
                    record_duration = config_data.get(duration_key, 120)

                    delay_key = f"snapshot_delay_{camera_target}"
                    snap_delay = config_data.get(delay_key, 0)

                    for motion_entity in motion_entities:
                        log_to_file(
                            f"Setup Auto-Record: {motion_entity} -> {camera_target} "
                            f"({record_duration}s, delay {snap_delay}s)"
                        )

                        unsub = async_track_state_change_event(
                            hass,
                            [motion_entity],
                            _create_motion_handler(
                                camera_target, record_duration, snap_delay
                            ),
                        )
                        entry.async_on_unload(unsub)

                elif key.startswith("sensor_"):
                    # Legacy format: value is a single entity ID string
                    camera_target = key.replace("sensor_", "")
                    # Skip if new format already exists for this camera
                    if f"sensors_{camera_target}" in config_data:
                        continue
                    if not _cam_settings.is_camera_enabled_suffix(
                        config_data, camera_target
                    ):
                        log_to_file(
                            f"Auto-Record uebersprungen (legacy): {camera_target} "
                            "ist deaktiviert"
                        )
                        continue

                    motion_entity = value

                    duration_key = f"duration_{camera_target}"
                    record_duration = config_data.get(duration_key, 120)

                    delay_key = f"snapshot_delay_{camera_target}"
                    snap_delay = config_data.get(delay_key, 0)

                    log_to_file(
                        f"Setup Auto-Record (legacy): {motion_entity} -> "
                        f"{camera_target} ({record_duration}s, delay {snap_delay}s)"
                    )

                    unsub = async_track_state_change_event(
                        hass,
                        [motion_entity],
                        _create_motion_handler(
                            camera_target, record_duration, snap_delay
                        ),
                    )
                    entry.async_on_unload(unsub)
            except Exception as e:
                log_to_file(f"Error setting up auto-record for {key}: {e}")
                _LOGGER.error(f"Error setting up auto-record: {e}")

        # ===== Schedule Retention Cleanup =====

        async def run_cleanup(now=None):
            """Run scheduled retention cleanup."""
            log_to_file("Running scheduled retention cleanup...")

            # Cleanup old recordings
            await hass.async_add_executor_job(
                cleanup_recordings,
                storage_path,
                retention_days,
                retention_hours,
                override_map,
            )

            # Cleanup old snapshots
            await hass.async_add_executor_job(
                cleanup_recordings,
                snapshot_path_base,
                snapshot_retention_days,
                0,
                override_map,
            )

            # v1.1.0k: Cleanup old analysis data (same retention as videos)
            await hass.async_add_executor_job(
                cleanup_analysis_data,
                storage_path,
                retention_days,
                retention_hours,
            )

        # Run once on startup (after 30s delay)
        hass.loop.call_later(30, lambda: hass.async_create_task(run_cleanup()))

        # v1.1.0k: Configurable cleanup interval
        # (default: 24h, min: 1h for short retentions)
        log_to_file(f"Cleanup interval: {cleanup_interval_hours}h")
        unsub_cleanup = async_track_time_interval(
            hass, run_cleanup, timedelta(hours=cleanup_interval_hours)
        )
        entry.async_on_unload(unsub_cleanup)

        # ===== Auto Analysis Scheduler =====

        async def run_auto_analysis(now=None):
            """Run scheduled auto-analysis."""
            if not analysis_enabled or not analysis_auto_enabled:
                return
            try:
                auto_device = await _resolve_auto_device()
                processed = await _analyze_batch(
                    device=auto_device,
                    objects=analysis_objects,
                    since_days=analysis_auto_since_days,
                    limit=analysis_auto_limit,
                    skip_existing=analysis_auto_skip_existing,
                )
                log_to_file(f"Auto analysis run done: {processed} files")
            except Exception as e:
                log_to_file(f"Auto analysis failed: {e}")

        if analysis_enabled and analysis_auto_enabled:
            if analysis_auto_mode == "interval":
                interval_hours = max(1, int(analysis_auto_interval_hours or 24))
                unsub_analysis = async_track_time_interval(
                    hass, run_auto_analysis, timedelta(hours=interval_hours)
                )
                entry.async_on_unload(unsub_analysis)
            else:
                hhmm = _parse_hhmm(analysis_auto_time) or (3, 0)
                unsub_analysis = async_track_time_change(
                    hass, run_auto_analysis, hour=hhmm[0], minute=hhmm[1], second=0
                )
                entry.async_on_unload(unsub_analysis)

        # Register update listener
        entry.async_on_unload(entry.add_update_listener(update_listener))

        # ===== Camera Health Watchdog =====

        # Track last recording time per camera
        camera_last_recording: dict[str, datetime.datetime] = {}
        camera_expected_activity: dict[
            str, bool
        ] = {}  # Track if camera should be recording

        def _get_newest_recording(cam_folder: str) -> str | None:
            """Get newest recording file from camera folder (runs in executor)."""
            if not os.path.exists(cam_folder):
                return None
            try:
                files = [f for f in os.listdir(cam_folder) if f.endswith(".mp4")]
                if files:
                    files.sort(reverse=True)
                    return files[0]
            except OSError:
                pass
            return None

        async def check_camera_health(now=None):
            """Check if cameras are recording as expected."""
            try:
                loop = asyncio.get_event_loop()

                # v1.2.0: Get all configured cameras from motion sensors (both formats)
                cameras_to_check = {}  # camera_name -> list of motion entities

                for key, value in config_data.items():
                    if key.startswith("sensors_"):
                        # New format: list of entities
                        camera_name = key.replace("sensors_", "")
                        motion_entities = value if isinstance(value, list) else [value]
                        cameras_to_check[camera_name] = motion_entities
                    elif key.startswith("sensor_"):
                        # Legacy format: single entity
                        camera_name = key.replace("sensor_", "")
                        if (
                            camera_name not in cameras_to_check
                        ):  # Don't override new format
                            cameras_to_check[camera_name] = [value]

                for camera_name, motion_entities in cameras_to_check.items():
                    cam_folder = os.path.join(storage_path, camera_name)

                    # Find newest recording (run in executor to avoid blocking)
                    try:
                        newest = await loop.run_in_executor(
                            None, _get_newest_recording, cam_folder
                        )
                        if newest:
                            # Parse timestamp from filename:
                            # CameraName_YYYYMMDD_HHMMSS.mp4
                            parts = newest.replace(".mp4", "").split("_")
                            if len(parts) >= 3:
                                date_str = parts[-2]
                                time_str = parts[-1]
                                try:
                                    last_rec = datetime.datetime.strptime(
                                        f"{date_str}_{time_str}", "%Y%m%d_%H%M%S"
                                    )
                                    camera_last_recording[camera_name] = last_rec
                                except ValueError:
                                    pass
                    except Exception as e:
                        log_to_file(f"Watchdog: Error checking {camera_name}: {e}")

                    # Check if any motion sensor is active
                    camera_has_motion = False
                    for motion_entity in motion_entities:
                        state = hass.states.get(motion_entity)
                        if state and state.state == "on":
                            camera_has_motion = True
                            break
                    camera_expected_activity[camera_name] = camera_has_motion

                # Log health status
                now_dt = datetime.datetime.now()
                stale_cameras = []
                for cam_name, last_rec in camera_last_recording.items():
                    age_minutes = (now_dt - last_rec).total_seconds() / 60
                    # If camera has motion but no recording in 30+ minutes, flag it
                    if (
                        camera_expected_activity.get(cam_name, False)
                        and age_minutes > 30
                    ):
                        stale_cameras.append(f"{cam_name} ({age_minutes:.0f}min)")

                if stale_cameras:
                    log_to_file(
                        "⚠️ WATCHDOG: Stale cameras (motion active but old "
                        f"recordings): {', '.join(stale_cameras)}"
                    )
                    _LOGGER.warning(
                        "RTSP Recorder Watchdog: Cameras may have issues: "
                        f"{stale_cameras}"
                    )

            except Exception as e:
                log_to_file(f"Watchdog error: {e}")

        # Run watchdog every 15 minutes
        unsub_watchdog = async_track_time_interval(
            hass, check_camera_health, timedelta(minutes=15)
        )
        entry.async_on_unload(unsub_watchdog)

        # Run initial check after 60 seconds
        hass.loop.call_later(60, lambda: hass.async_create_task(check_camera_health()))

        # ===== v1.2.3: Detector Stats Push (statt Polling) =====

        async def _fetch_detector_stats_for_push() -> dict:
            """Fetch stats from detector service for push updates."""
            if not analysis_detector_url:
                return {"available": False, "error": "no_detector_url"}
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        f"{analysis_detector_url.rstrip('/')}/stats", timeout=5
                    ) as resp:
                        if resp.status != 200:
                            return {"available": False, "error": f"http_{resp.status}"}
                        data = await resp.json()
                        data["available"] = True
                        return data
            except asyncio.TimeoutError:
                return {"available": False, "error": "timeout"}
            except Exception as e:
                return {"available": False, "error": str(e)}

        async def push_detector_stats(now=None):
            """Fetch detector stats and push to frontend via event."""
            try:
                stats = await _fetch_detector_stats_for_push()
                # v1.2.3: Use direct /proc/stat reading for real-time CPU updates
                # (every second).
                # HA sensors only update every 5 minutes, so we read /proc/stat directly
                system_stats = await hass.async_add_executor_job(get_system_stats)
                stats["system_stats_ha"] = {
                    "cpu": system_stats.get("cpu_percent", 0),
                    "memory": system_stats.get("memory_percent", 0),
                }
                stats["timestamp"] = datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat()

                # Fire event for frontend subscription
                hass.bus.async_fire("rtsp_recorder_stats_update", stats)
            except Exception as e:
                log_to_file(f"Stats push error: {e}")

        # Push stats every 1 second for responsive TPU load display
        unsub_stats_push = async_track_time_interval(
            hass, push_detector_stats, timedelta(seconds=1)
        )
        entry.async_on_unload(unsub_stats_push)

        # Initial push after 5 seconds
        hass.loop.call_later(5, lambda: hass.async_create_task(push_detector_stats()))

        # ===== Register WebSocket Handlers (from websocket_handlers.py) =====

        # Rate limiter (HIGH-001): ONE process-stable instance in hass.data
        # (get-or-create). On reload we only reconfigure() so token state + shadow
        # profile survive the reloads that write-handlers trigger via async_reload.
        # Default mode 'off' => fully inert; operators opt in via global settings.
        def _rl_int(key, default, lo):
            try:
                return max(lo, int(config_data.get(key, default)))
            except (TypeError, ValueError):
                return default

        _rl_mode = config_data.get("rate_limit_mode", "off")
        if _rl_mode not in ("off", "monitor", "enforce"):
            _rl_mode = "off"
        _rl_cfg = RateLimitConfig(
            mode=_rl_mode,
            requests_per_window=_rl_int("rate_limit_requests_per_window", 120, 1),
            window_seconds=60,
            burst_size=_rl_int("rate_limit_burst_size", 60, 0),
        )
        _rl_store = hass.data.setdefault(DOMAIN, {})
        if _rl_store.get("rate_limiter") is None:
            _rl_store["rate_limiter"] = RateLimiter(_rl_cfg)
        else:
            _rl_store["rate_limiter"].reconfigure(_rl_cfg)
        _LOGGER.info(
            "rtsp_recorder rate limiter mode=%s (requests/60s=%s, burst=%s)",
            _rl_cfg.mode,
            _rl_cfg.requests_per_window,
            _rl_cfg.burst_size,
        )

        register_websocket_handlers(
            hass=hass,
            entry=entry,
            config_data=config_data,
            analysis_output_path=analysis_output_path,
            analysis_detector_url=analysis_detector_url,
            analysis_face_match_threshold=analysis_face_match_threshold,
            analysis_perf_cpu_entity=analysis_perf_cpu_entity,
            analysis_perf_igpu_entity=analysis_perf_igpu_entity,
            analysis_perf_coral_entity=analysis_perf_coral_entity,
        )

        register_people_websocket_handlers(
            hass=hass,
            analysis_output_path=analysis_output_path,
            analysis_face_match_threshold=analysis_face_match_threshold,
            validate_person_name_func=_validate_person_name,
        )

        log_to_file("Setup Success.")

        # v1.4.0: Register dedicated config panel + sidebar entry.
        # Static path is registered ONCE per HA process (aiohttp routes cannot be
        # safely re-added); the panel itself is removed on unload and re-registered
        # on reload to avoid "Overwriting panel" ValueError (see async_unload_entry).
        try:
            merged_cfg = {**entry.data, **(entry.options or {})}
            panel_enabled = merged_cfg.get("sidebar_panel_enabled", True)
            panel_dir = str(Path(__file__).parent / "panel")
            if panel_enabled and not hass.data[DOMAIN].get("panel_static_registered"):
                await hass.http.async_register_static_paths(
                    [StaticPathConfig("/rtsp_recorder_panel", panel_dir, False)]
                )
                hass.data[DOMAIN]["panel_static_registered"] = True
                log_to_file("Registered panel static path: /rtsp_recorder_panel")
            if panel_enabled and not hass.data[DOMAIN].get("panel_registered"):
                await panel_custom.async_register_panel(
                    hass,
                    frontend_url_path="rtsp_recorder",
                    webcomponent_name="rtsp-recorder-panel",
                    module_url="/rtsp_recorder_panel/rtsp-recorder-panel.js",
                    sidebar_title="RTSP Recorder",
                    sidebar_icon="mdi:cctv",
                    require_admin=False,
                    embed_iframe=False,
                    config_panel_domain="rtsp_recorder",
                )
                hass.data[DOMAIN]["panel_registered"] = True
                log_to_file("Registered sidebar panel: /rtsp_recorder")
            elif not panel_enabled and hass.data[DOMAIN].get("panel_registered"):
                # User turned the sidebar panel off -> remove it on this reload.
                async_remove_panel(hass, "rtsp_recorder", warn_if_unknown=False)
                hass.data[DOMAIN]["panel_registered"] = False
                log_to_file(
                    "Sidebar panel disabled via setting (sidebar_panel_enabled=False)"
                )
        except Exception as panel_err:
            # Non-fatal: a panel problem must never break recording/analysis.
            log_to_file(f"Panel registration failed (non-fatal): {panel_err}")

    except Exception as e:
        log_to_file(f"CRITICAL SETUP ERROR: {e}\n{traceback.format_exc()}")
        raise e

    return True


async def async_unload_entry(hass, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # v1.4.0: Remove the sidebar panel so the next setup (e.g. options-flow reload
    # via update_listener) can re-register it without an "Overwriting panel"
    # ValueError. The static path stays registered for the HA process lifetime
    # (aiohttp routes cannot be safely removed/re-added).
    try:
        if hass.data.get(DOMAIN, {}).get("panel_registered"):
            async_remove_panel(hass, "rtsp_recorder", warn_if_unknown=False)
            hass.data[DOMAIN]["panel_registered"] = False
            log_to_file("Removed sidebar panel during unload")
    except Exception as e:
        log_to_file(f"Panel removal during unload failed (non-fatal): {e}")
    return True


async def update_listener(hass, entry: ConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)
