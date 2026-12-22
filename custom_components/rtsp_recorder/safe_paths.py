"""Resolve file requests from HTTP views strictly below their configured folder."""

from __future__ import annotations

from pathlib import Path

IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
VIDEO_SUFFIXES = frozenset({".mp4"})


def resolve_media_file(
    base: str, camera: str, filename: str, suffixes: frozenset[str]
) -> Path | None:
    """Return the existing file below ``base``, or None if it lies anywhere else.

    ``camera`` and ``filename`` come from the URL. aiohttp decodes ``%2F`` only
    after matching the route, so a single segment can hold an absolute path, and
    joining an absolute path silently discards ``base``.
    Blocking: call it from an executor thread.
    """
    for part in (camera, filename):
        if part in ("", ".", "..") or any(char in part for char in "/\\\0"):
            return None
    root = Path(base).resolve()
    target = (root / camera / filename).resolve()
    if target.suffix.lower() not in suffixes or not target.is_relative_to(root):
        return None
    try:
        return target if target.is_file() else None
    except OSError:  # name too long (Python 3.13 raises, 3.14 returns False)
        return None
