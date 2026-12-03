from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app import storage


@pytest.fixture
def bench(monkeypatch, tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    monkeypatch.setattr(
        storage,
        "settings",
        SimpleNamespace(
            jobs_dir=jobs,
            keep_working_copy=False,
            source_retention_hours=24,
            workspace_retention_days=14,
            workspace_budget_gb=30,
        ),
    )
    return jobs


def _write(path: Path, size: int = 1024) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_prune_job_sources_reclaims_a_link_source_after_finish(bench: Path) -> None:
    workdir = bench / "job1"
    source = _write(workdir / "source.mp4", 5 * 1024 * 1024)
    _write(workdir / "audio.flac")
    _write(workdir / "clips" / "clip1" / "video-x.mp4", 40 * 1024 * 1024)
    _write(workdir / "clips" / "clip1" / "audio.wav")

    freed = storage.prune_job_sources(
        "job1",
        {
            "source_url": "https://www.youtube.com/watch?v=abc",
            "source_type": "youtube",
            "source_file": "source.mp4",
            "status": "ready",
        },
    )

    assert not source.exists()
    assert not (workdir / "audio.flac").exists()
    assert (workdir / "clips" / "clip1" / "video-x.mp4").exists()
    assert not (workdir / "clips" / "clip1" / "audio.wav").exists()
    assert freed >= 5 * 1024 * 1024


def test_prune_job_sources_keeps_an_upload_source_inside_retention(bench: Path) -> None:
    workdir = bench / "job2"
    source = _write(workdir / "source.mp4", 3 * 1024 * 1024)

    freed = storage.prune_job_sources(
        "job2",
        {
            "source_type": "upload",
            "source_file": "source.mp4",
            "status": "ready",
        },
    )

    assert source.exists()
    assert freed == 0


def test_prune_job_sources_reclaims_an_upload_source_after_retention(bench: Path) -> None:
    workdir = bench / "job3"
    source = _write(workdir / "source.mp4", 3 * 1024 * 1024)
    import datetime as _dt

    old = (source.stat().st_mtime - 48 * 3600) * 1000
    import os as _os

    _os.utime(source, (old / 1000, old / 1000))

    freed = storage.prune_job_sources(
        "job3",
        {
            "source_type": "upload",
            "source_file": "source.mp4",
            "status": "ready",
            "updated_at": "2026-11-01T10:00:00+00:00",
        },
    )

    assert not source.exists()
    assert freed >= 3 * 1024 * 1024


def test_cleanup_workspaces_drops_old_finished_jobs(bench: Path, monkeypatch) -> None:
    old_job = bench / "oldjob"
    _write(old_job / "source.mp4", 1024 * 1024)
    deleted: list[str] = []
    monkeypatch.setattr(
        storage.db,
        "get_job",
        lambda job_id: {
            "id": job_id,
            "status": "ready",
            "created_at": "2020-01-01T10:00:00+00:00",
            "updated_at": "2020-01-01T10:00:00+00:00",
        }
        if job_id == "oldjob"
        else None,
    )
    monkeypatch.setattr(storage.db, "delete_job", lambda job_id: deleted.append(job_id) or True)

    result = storage.cleanup_workspaces(retention_days=0)

    assert result["deleted"] == ["oldjob"]
    assert not old_job.exists()
    assert deleted == ["oldjob"]


def test_sweep_stale_downloads_removes_debris(bench: Path) -> None:
    _write(bench / "job9" / "source.webm.part", 2048)
    _write(bench / "job9" / "source.f616.mp4", 2048)

    assert storage.sweep_stale_downloads() >= 4096
    assert not (bench / "job9" / "source.webm.part").exists()
    assert not (bench / "job9" / "source.f616.mp4").exists()
