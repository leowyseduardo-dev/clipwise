"""Disk hygiene for finished job workspaces.

The render pipeline used to keep every source file it ever touched on disk:
audio extracts, remuxed copies, full source videos and the per-clip PCM audio.
A finished 10-hour job left its whole source behind, and nothing ever swept the
workspaces again, so repeated generations slowly became many GB on the volume.

This module owns the reclaim rules:

- scratch audio/intermediates are dropped the moment a job finishes,
- sources with a re-downloadable URL are dropped as soon as the job is ready,
- uploaded sources are kept only for ``SOURCE_RETENTION_HOURS`` before going back
  to the bench,
- terminals workspaces older than ``WORKSPACE_RETENTION_DAYS`` are removed,
- orphan workspaces and stale download debris are swept.
"""

from __future__ import annotations

import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import db
from .config import settings

logger = logging.getLogger(__name__)

_SCRATCH_NAMES = ("audio.flac", "audio.wav", "source_fixed.mp4")


def job_dir(job_id: str) -> Path:
    return settings.jobs_dir / job_id


def _tree_bytes(root: Path) -> int:
    total = 0
    if not root.is_dir():
        return 0
    for path in root.rglob("*"):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def workspace_bytes() -> tuple[int, int]:
    """Return (bytes used by job workspaces, number of workspaces)."""
    if not settings.jobs_dir.is_dir():
        return 0, 0
    total = 0
    count = 0
    for child in sorted(settings.jobs_dir.iterdir()):
        if not child.is_dir():
            continue
        total += _tree_bytes(child)
        count += 1
    return total, count


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_stamp(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _age_seconds(job: dict[str, Any], *, now: datetime | None = None) -> float:
    moment = _utc_now() if now is None else now
    created = _parse_stamp(job.get("created_at"))
    updated = _parse_stamp(job.get("updated_at")) or created
    if updated is None:
        return 0.0
    return max(0.0, (moment - updated).total_seconds())


def _is_scratch(name: str) -> bool:
    if name in _SCRATCH_NAMES:
        return True
    if name.startswith("source_audio") or name.startswith("source_audio."):
        return True
    if not name.startswith("source"):
        return False
    if name.endswith((".part", ".ytdl", ".temp")) or re.search(r"\.f\d+\.", name):
        return False
    return True


def prune_job_sources(job_id: str, job: dict[str, Any]) -> int:
    """Drop audio scratch files and reclaim the source once the job is done.

    Returns the number of bytes freed. Link-based jobs are released immediately
    (clip windows can be downloaded again); uploads keep their file for the
    configured retention window so edits stay possible for a while.
    """
    workdir = job_dir(job_id)
    if not workdir.is_dir():
        return 0
    source_file = str(job.get("source_file") or "")
    keep = {source_file} if source_file else set()
    url_job = bool(job.get("source_url"))
    is_upload = str(job.get("source_type") or "") == "upload"
    should_reclaim = url_job or (
        is_upload
        and not settings.keep_working_copy
        and _age_seconds(job) > settings.source_retention_hours * 3600
    )

    freed = 0

    def drop(path: Path) -> None:
        nonlocal freed
        try:
            freed += path.stat().st_size
        except OSError:
            return
        try:
            path.unlink()
        except OSError:
            logger.debug("No se pudo liberar el archivo %s", path)

    for path in sorted(workdir.rglob("*")):
        if not path.is_file():
            continue
        name = path.name
        if not _is_scratch(name):
            continue
        if is_upload and not should_reclaim and name in keep:
            continue
        if name in _SCRATCH_NAMES or should_reclaim:
            drop(path)
    return freed


def cleanup_workspaces(
    *,
    retention_days: int | None = None,
    source_hours: float | None = None,
    budget_gb: float | None = None,
    exclude_job: str | None = None,
) -> dict[str, Any]:
    """Sweep finished job workspaces, sources and stale downloads."""
    days = retention_days if retention_days is not None else settings.workspace_retention_days
    hours = source_hours if source_hours is not None else settings.source_retention_hours
    budget = budget_gb if budget_gb is not None else settings.workspace_budget_gb

    deleted: list[str] = []
    freed = 0
    if not settings.jobs_dir.is_dir():
        return {"deleted": [], "freed_bytes": 0}

    deletable: list[tuple[float, str]] = []
    for child in sorted(settings.jobs_dir.iterdir()):
        if not child.is_dir():
            continue
        job_id = child.name
        if job_id == exclude_job:
            continue
        job = None
        try:
            job = db.get_job(job_id)
        except Exception:
            job = None
        status = str((job or {}).get("status") or "")
        if status in {"queued", "processing"}:
            continue
        if not job or _age_seconds(job) > days * 86400:
            folder_bytes = _tree_bytes(child)
            freed += folder_bytes
            deleted.append(job_id)
            db.delete_job(job_id)
            shutil.rmtree(child, ignore_errors=True)
            continue
        if status in {"ready", "failed", "cancelled"}:
            if _age_seconds(job) > hours * 3600 and (
                job.get("source_url") or not settings.keep_working_copy
            ):
                freed += prune_job_sources(job_id, job)

    if budget > 0:
        total_bytes = sum(_tree_bytes(child) for child in settings.jobs_dir.iterdir() if child.is_dir())
        if total_bytes > budget * (1024**3):
            candidates: list[tuple[float, str]] = []
            for child in sorted(settings.jobs_dir.iterdir()):
                if not child.is_dir():
                    continue
                job_id = child.name
                if job_id == exclude_job:
                    continue
                job = None
                try:
                    job = db.get_job(job_id)
                except Exception:
                    job = None
                status = str((job or {}).get("status") or "")
                if status in {"queued", "processing"} or not job:
                    continue
                if status in {"ready", "failed", "cancelled"}:
                    candidates.append((_age_seconds(job), job_id))
            candidates.sort()
            for _, job_id in candidates:
                if total_bytes <= budget * (1024**3):
                    break
                child_dir = settings.jobs_dir / job_id
                freed += _tree_bytes(child_dir)
                deleted.append(job_id)
                db.delete_job(job_id)
                shutil.rmtree(child_dir, ignore_errors=True)

    return {"deleted": deleted, "freed_bytes": freed}


def sweep_stale_downloads(jobs_dir: Path | None = None) -> int:
    """Remove partial downloads and temporary fragment debris."""
    root = jobs_dir if jobs_dir is not None else settings.jobs_dir
    freed = 0
    if not root.is_dir():
        return 0
    for job in sorted(root.iterdir()):
        if not job.is_dir():
            continue
        for path in sorted(job.iterdir()):
            if not path.is_file():
                continue
            name = path.name
            if not (name.endswith((".part", ".ytdl", ".temp")) or re.search(r"\.f\d+\.", name)):
                continue
            try:
                freed += path.stat().st_size
                path.unlink()
            except OSError:
                continue
    return freed
