from __future__ import annotations

import math
import wave
from pathlib import Path

import numpy as np
import pytest

from app import highlights


def _levels(duration: int, peaks: list[int]) -> np.ndarray:
    values = np.full(duration, -42.0, dtype=np.float32)
    for peak in peaks:
        values[max(0, peak - 1) : peak + 2] = -8.0
    return values


def test_select_windows_centers_on_reaction_peaks() -> None:
    levels = _levels(300, [50, 150, 260])
    windows = highlights.select_windows(
        levels,
        300.0,
        count=3,
        window_seconds=20,
        min_gap_seconds=40,
    )

    assert len(windows) == 3
    for peak, (start, length) in zip([50, 150, 260], windows):
        assert start <= peak <= start + length
        assert length == pytest.approx(20.0)
    assert windows == sorted(windows)


def test_select_windows_returns_empty_when_source_is_short() -> None:
    levels = _levels(20, [5])
    assert (
        highlights.select_windows(
            levels,
            20.0,
            count=4,
            window_seconds=10,
            min_gap_seconds=12,
        )
        == []
    )


def test_select_windows_does_not_duplicate_a_single_reaction() -> None:
    levels = _levels(120, [30])
    windows = highlights.select_windows(
        levels,
        120.0,
        count=1,
        window_seconds=20,
        min_gap_seconds=5,
    )

    assert len(windows) == 1
    assert windows[0][0] <= 30 <= windows[0][0] + windows[0][1]


def _write_burst_wav(path: Path, duration: int = 120, peaks: list[int] | None = None) -> None:
    rate = 16000
    samples = np.full(rate * duration, 120, dtype=np.int16)
    for peak in peaks or [20, 60, 100]:
        start = (peak - 1) * rate
        end = (peak + 1) * rate
        tone = np.sin(
            2 * math.pi * 440 * np.arange(end - start, dtype=np.float32) / rate
        )
        samples[start:end] = (tone * 12000).astype(np.int16)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())


def test_pick_windows_reads_audio_and_finds_bursts(tmp_path, monkeypatch) -> None:
    audio = tmp_path / "stream.wav"
    _write_burst_wav(audio, peaks=[20, 60, 100])

    monkeypatch.setattr(highlights.settings, "long_source_windows", 3)
    monkeypatch.setattr(highlights.settings, "long_source_window_seconds", 10)
    monkeypatch.setattr(highlights.settings, "long_source_min_gap_seconds", 15)
    monkeypatch.setattr(highlights.settings, "long_source_window_minutes", 0.0)

    windows = highlights.pick_windows(audio, 120.0)

    assert len(windows) == 3
    for peak, (start, length) in zip([20, 60, 100], windows):
        assert start <= peak <= start + length
    assert all(length >= 9.0 for _, length in windows)


def test_pick_windows_skips_short_sources(tmp_path) -> None:
    audio = tmp_path / "short.wav"
    _write_burst_wav(audio, duration=30, peaks=[10])
    assert highlights.pick_windows(audio, 30.0, minimum_minutes=20.0) == []
