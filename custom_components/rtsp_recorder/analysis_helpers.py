"""Analysis helpers for RTSP Recorder Integration.

This module contains utility functions for analysis results:
- Reading and parsing analysis results
- Building analysis index
- Summarizing analysis statistics
- Re-matching faces after people DB updates
"""
import asyncio
import json
import os
from typing import Any

from .face_matching import _match_face_simple


# The newest results that _find_analysis_for_video looks at, and the most
# results _build_analysis_index reads. Both values are unchanged from the
# time these functions went through _read_analysis_results(limit=...).
_FIND_WINDOW = 200
_INDEX_LIMIT = 10000

# Upper bound for the results one call of _read_analysis_results loads and
# returns. Every result carries its detections including face embeddings
# (about 1 MB in memory on average), and limit/per_page come straight from
# the WebSocket client. The card asks for 50 per page.
_MAX_RESULTS_PER_CALL = 200


def _list_job_names(output_dir: str) -> list[str]:
    """Return the names of all analysis_* entries, newest first.

    A job directory is named analysis_<UTC timestamp>, and the same timestamp
    is stored as "created_utc" in its result.json. Sorting the names in
    descending order therefore gives the order that sorting the loaded
    results by "created_utc" gave before, without opening a single file.
    """
    names = [name for name in os.listdir(output_dir) if name.startswith("analysis_")]
    names.sort(reverse=True)
    return names


def _load_result(output_dir: str, name: str) -> dict[str, Any] | None:
    """Load one result.json without its "frames" list.

    Returns None if the job has no result file or the file is unreadable.
    """
    result_path = os.path.join(output_dir, name, "result.json")
    try:
        with open(result_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.pop("frames", None)
    except Exception:
        return None
    return data


def _read_analysis_results(output_dir: str, limit: int = 50, page: int = 1, per_page: int = 0) -> dict[str, Any]:
    """Read analysis results from output directory with pagination support.

    Only the results of the requested page are loaded. Before this change
    every result.json was parsed and kept in memory on each call (the
    "detections" with their face embeddings stay in the result, only
    "frames" is dropped). With several thousand analyses a single call
    needed gigabytes of RAM, and overlapping calls got Home Assistant
    killed by the kernel (2026-12-02).

    limit and per_page are capped at _MAX_RESULTS_PER_CALL; a negative
    limit returns no items.

    A result file that cannot be parsed (for example while an analysis is
    writing it) is skipped: the page is filled from the following results
    and "total" does not count it. Unreadable files on pages that were not
    loaded are not noticed, so "total" can be off by those.

    Args:
        output_dir: Directory containing analysis_* subdirectories
        limit: Maximum number of results to return (legacy, ignored if per_page > 0)
        page: Page number (1-indexed)
        per_page: Results per page (0 = no pagination, use limit)

    Returns:
        Dict with items, total, page, per_page, total_pages keys
    """
    limit = max(0, min(limit, _MAX_RESULTS_PER_CALL))
    per_page = min(per_page, _MAX_RESULTS_PER_CALL)

    if not os.path.exists(output_dir):
        return {"items": [], "total": 0, "page": 1, "per_page": per_page or limit, "total_pages": 0}

    names = [
        name for name in _list_job_names(output_dir)
        if os.path.exists(os.path.join(output_dir, name, "result.json"))
    ]
    total = len(names)

    def _load(start: int, count: int) -> tuple[list[dict[str, Any]], int]:
        """Load up to count results beginning at names[start]; also return how many were unreadable."""
        items: list[dict[str, Any]] = []
        unreadable = 0
        for name in names[start:]:
            if len(items) >= count:
                break
            data = _load_result(output_dir, name)
            if data is None:
                unreadable += 1
                continue
            items.append(data)
        return items, unreadable

    # Pagination mode
    if per_page > 0:
        total_pages = (total + per_page - 1) // per_page
        page = max(1, min(page, total_pages)) if total_pages > 0 else 1
        items, unreadable = _load((page - 1) * per_page, per_page)
        total -= unreadable
        return {
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": max((total + per_page - 1) // per_page, page) if total > 0 else 0
        }

    # Legacy mode (backward compatible)
    items, unreadable = _load(0, limit)
    return {
        "items": items,
        "total": total - unreadable,
        "page": 1,
        "per_page": limit,
        "total_pages": 1
    }


def _read_analysis_results_legacy(output_dir: str, limit: int = 50) -> list[dict[str, Any]]:
    """Legacy function for backward compatibility.

    Args:
        output_dir: Directory containing analysis_* subdirectories
        limit: Maximum number of results to return

    Returns:
        List of analysis result dicts, sorted by date (newest first)
    """
    result = _read_analysis_results(output_dir, limit=limit)
    return result.get("items", [])


def _find_analysis_for_video(output_dir: str, video_path: str) -> dict[str, Any] | None:
    """Find analysis result for a specific video file.

    Looks at the newest _FIND_WINDOW results, newest first, and returns the
    first one for this video. Results are loaded one at a time and the
    search stops at the first hit; right after an analysis that is the
    newest result or one close to it.

    Args:
        output_dir: Directory containing analysis results
        video_path: Path to the video file

    Returns:
        Analysis result dict or None if not found
    """
    if not os.path.exists(output_dir):
        return None
    checked = 0
    for name in _list_job_names(output_dir):
        data = _load_result(output_dir, name)
        if data is None:
            continue
        if data.get("video_path") == video_path:
            return data
        checked += 1
        if checked >= _FIND_WINDOW:
            break
    return None


def _build_analysis_index(output_dir: str) -> set[str]:
    """Build a set of all video paths that have been analyzed.

    Reads the newest _INDEX_LIMIT results one at a time and keeps only the
    video path of each.

    Args:
        output_dir: Directory containing analysis results

    Returns:
        Set of video file paths
    """
    existing: set[str] = set()
    if not os.path.exists(output_dir):
        return existing
    checked = 0
    for name in _list_job_names(output_dir):
        data = _load_result(output_dir, name)
        if data is None:
            continue
        path = data.get("video_path")
        if path:
            existing.add(path)
        checked += 1
        if checked >= _INDEX_LIMIT:
            break
    return existing


def _summarize_analysis(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Create summary statistics from analysis results.
    
    Args:
        items: List of analysis result dicts
        
    Returns:
        Summary dict with totals and averages
    """
    total = len(items)
    by_device: dict[str, int] = {}
    durations = []
    frames = []
    for item in items:
        device = item.get("device", "unknown")
        by_device[device] = by_device.get(device, 0) + 1
        if isinstance(item.get("duration_sec"), (int, float)):
            durations.append(float(item["duration_sec"]))
        if isinstance(item.get("frame_count"), (int, float)):
            frames.append(int(item["frame_count"]))
    avg_duration = round(sum(durations) / len(durations), 2) if durations else 0
    avg_frames = round(sum(frames) / len(frames), 2) if frames else 0
    return {
        "total": total,
        "by_device": by_device,
        "avg_duration_sec": avg_duration,
        "avg_frame_count": avg_frames,
    }


async def _update_all_face_matches(
    output_dir: str, 
    people: list[dict[str, Any]], 
    threshold: float = 0.6,
    max_analyses: int = 100
) -> int:
    """Re-match all faces in existing analysis results against updated people database.
    
    This is called after adding/removing people or embeddings to update
    historical analysis results with correct face matches.
    
    Optimizations:
    - Only processes the most recent N analyses (configurable via max_analyses)
    - Uses parallel file I/O for better performance
    - Skips analyses with no faces
    
    Args:
        output_dir: Directory containing analysis results
        people: Current people database list
        threshold: Minimum similarity threshold for matches
        max_analyses: Maximum number of analysis files to process (newest first)
    
    Returns:
        The number of updated result files
    """
    if not os.path.exists(output_dir):
        return 0
    
    # Collect analysis directories with modification times
    def _get_analysis_dirs():
        dirs = []
        for name in os.listdir(output_dir):
            if not name.startswith("analysis_"):
                continue
            job_dir = os.path.join(output_dir, name)
            result_path = os.path.join(job_dir, "result.json")
            if os.path.exists(result_path):
                try:
                    mtime = os.path.getmtime(result_path)
                    dirs.append((result_path, mtime))
                except OSError:
                    continue
        # Sort by modification time (newest first) and limit
        dirs.sort(key=lambda x: x[1], reverse=True)
        return [d[0] for d in dirs[:max_analyses]]
    
    analysis_files = await asyncio.to_thread(_get_analysis_dirs)
    
    if not analysis_files:
        return 0
    
    updated_count = 0
    
    def _process_single_file(result_path: str) -> bool:
        """Process a single analysis file. Returns True if modified."""
        try:
            with open(result_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            
            modified = False
            detections = data.get("detections", [])
            
            for detection in detections:
                faces = detection.get("faces", [])
                for face in faces:
                    embedding = face.get("embedding")
                    if not embedding or not isinstance(embedding, list):
                        continue
                    try:
                        emb_list = [float(v) for v in embedding]
                    except (TypeError, ValueError):
                        continue
                    
                    # Re-match this face
                    new_match = _match_face_simple(emb_list, people, threshold)
                    old_match = face.get("match")
                    
                    # Update if match changed
                    if new_match != old_match:
                        if new_match:
                            face["match"] = new_match
                        elif "match" in face:
                            del face["match"]
                        modified = True
            
            if modified:
                with open(result_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                return True
            return False
                
        except Exception:
            return False
    
    # Process files (one at a time to avoid disk thrashing)
    for result_path in analysis_files:
        was_modified = await asyncio.to_thread(_process_single_file, result_path)
        if was_modified:
            updated_count += 1
    
    return updated_count
