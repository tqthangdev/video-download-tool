"""Download orchestration / progress adapter (flow.md #20, #23, #24, #28).

Wraps YtdlpClient: verifies existing output, converts yt-dlp progress events
into a human-readable status string, and verifies the produced file.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from core.download.ytdlp import DownloadResult, YtdlpClient, ffmpeg_path
from core.errors import OUTPUT_INVALID, OUTPUT_MISSING, app_error
from core.utils import expected_output_path, get_resource_path, resolve_output_file


def _ffprobe_path() -> str | None:
    """Bundled ffprobe first, then the one next to FFmpeg / on PATH."""
    name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    candidates = [get_resource_path(name), get_resource_path(f"vendor/ffmpeg/{name}")]
    ffmpeg = ffmpeg_path()
    if ffmpeg:
        candidates.insert(0, Path(ffmpeg).with_name(name))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


def _media_is_valid(path: Path) -> bool | None:
    """Probe the file; None means ffprobe is unavailable (keep old check)."""
    probe = _ffprobe_path()
    if not probe:
        return None
    try:
        completed = subprocess.run(
            [
                probe,
                "-v",
                "error",
                "-show_entries",
                "format=duration,size,format_name",
                "-show_entries",
                "stream=codec_type,codec_name",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        data = json.loads(completed.stdout or "{}")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return False

    streams = data.get("streams") or []
    if not any(
        stream.get("codec_type") in ("video", "audio")
        and stream.get("codec_name") not in ("ansi", "bintext", None)
        for stream in streams
    ):
        return False

    fmt = data.get("format") or {}
    if fmt.get("format_name") == "tty":
        return False
    try:
        duration = float(fmt.get("duration") or 0)
        size = int(fmt.get("size") or path.stat().st_size)
    except (TypeError, ValueError, OSError):
        return True
    if duration > 0 and size * 8 / duration < 1000:
        # Init-only / empty segments can still carry a long container duration.
        return False
    return True


def verify_output(path) -> bool:
    """A file counts as complete only if it exists and carries real media."""
    if not path:
        return False
    candidate = Path(path)
    try:
        if not candidate.is_file() or candidate.stat().st_size <= 0:
            return False
    except OSError:
        return False
    valid = _media_is_valid(candidate)
    return True if valid is None else valid


def _human_bytes(value) -> str:
    if not value:
        return "0 B"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TiB"


def _human_speed(value) -> str:
    return f"{_human_bytes(value)}/s" if value else ""


def _human_eta(value) -> str:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return ""
    if seconds < 0:
        return ""
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"ETA {hours:d}:{minutes:02d}:{seconds:02d}"
    return f"ETA {minutes:02d}:{seconds:02d}"


def format_progress(event: dict) -> str:
    """Render a progress event as one queue status line (flow.md #23)."""
    status = event.get("status")
    if status == "finished":
        return "Processing..."

    downloaded = event.get("downloaded_bytes") or 0
    total = event.get("total_bytes")
    speed = _human_speed(event.get("speed"))
    eta = _human_eta(event.get("eta"))

    if total:
        percent = int(downloaded / total * 100)
        # The total size stays in the label on the right; this line shows the
        # progress and the bytes downloaded so far.
        text = f"Downloading {percent}%  {_human_bytes(downloaded)}"
    else:
        text = f"Downloading  {_human_bytes(downloaded)}"

    try:
        connections = int(event.get("connections") or 0)
    except (TypeError, ValueError):
        connections = 0

    return "  ".join(
        part
        for part in (
            text,
            speed,
            eta,
            f"{connections} conn" if connections > 1 else "",
        )
        if part
    )


class Downloader:
    """Orchestrates one job's download on top of YtdlpClient."""

    def __init__(self, client: YtdlpClient):
        self.client = client

    def download_job(self, job, progress=None, should_cancel=None) -> DownloadResult:
        fmt = job.selected_format or {}
        output_ext = fmt.get("output_ext") or "mp4"

        final_path = expected_output_path(job.save_path, job.title, output_ext)
        if verify_output(final_path):
            # Already downloaded and valid -> skip (flow.md #28).
            return DownloadResult(True, output_file=str(final_path))

        result = self.client.download(job, on_progress=progress, should_cancel=should_cancel)
        if not result.ok:
            return result

        if verify_output(result.output_file):
            return result

        resolved = resolve_output_file(job.save_path, job.title, output_ext)
        if resolved is not None and verify_output(resolved):
            return DownloadResult(True, output_file=str(resolved))

        invalid_file = resolved
        if invalid_file is None and result.output_file:
            candidate = Path(result.output_file)
            if candidate.is_file():
                invalid_file = candidate

        for invalid in {result.output_file, str(final_path), str(resolved) if resolved else None}:
            if invalid:
                try:
                    Path(invalid).unlink(missing_ok=True)
                except OSError:
                    pass

        code = OUTPUT_INVALID if invalid_file is not None else OUTPUT_MISSING
        return DownloadResult(False, error=app_error(code))
