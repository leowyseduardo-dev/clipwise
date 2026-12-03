"""Pick the loud, reaction-heavy windows of a long stream.

Transcribing ten hours of audio just to find fifteen clips is the slowest part
of the long-source path. This module streams the audio once, scores each second
against its local baseline, and returns a small set of non-overlapping windows
around the peaks. Whisper then only sees those windows.
"""

from __future__ import annotations

import logging
import math
import subprocess
from pathlib import Path
from typing import Callable

import numpy as np

from .config import settings
from .utils import NO_WINDOW

logger = logging.getLogger(__name__)

_SAMPLE_RATE = 16000
_READ_SECONDS = 5.0


def _rolling_mean(values: np.ndarray, radius: int) -> np.ndarray:
    radius = max(1, int(radius))
    padded = np.pad(values, radius, mode="edge")
    kernel = np.ones(radius * 2 + 1, dtype=np.float64) / (radius * 2 + 1)
    return np.convolve(padded, kernel, mode="valid")


def select_windows(
    levels: np.ndarray,
    duration: float,
    *,
    count: int,
    window_seconds: int,
    min_gap_seconds: int,
) -> list[tuple[float, float]]:
    """Return ``(start, length)`` windows around the strongest reactions."""
    duration = max(0.0, float(duration))
    count = max(0, int(count))
    window_seconds = max(5, int(window_seconds))
    if duration <= window_seconds * 2.0 or count == 0:
        return []
    if levels.size == 0:
        return []

    # A stream can be loud the whole time. Score each second against its
    # one-minute local baseline so cheering and yelling beat constant gameplay.
    baseline = _rolling_mean(levels.astype(np.float64), 30)
    score = levels.astype(np.float64) - baseline
    smoothed = _rolling_mean(score, 1)
    floor = max(2.0, float(np.percentile(smoothed, 70)))
    peak_threshold = max(floor, float(np.percentile(smoothed, 88)))

    candidates = np.flatnonzero(smoothed >= peak_threshold)
    ranked = sorted(
        ((float(smoothed[index]), int(index)) for index in candidates),
        reverse=True,
    )
    min_gap = max(window_seconds, int(min_gap_seconds))
    chosen: list[tuple[float, int]] = []
    for value, index in ranked:
        if all(abs(index - other) >= min_gap for _, other in chosen):
            chosen.append((value, index))
        if len(chosen) >= count:
            break

    # Guarantee coverage when a quiet stream has fewer than ``count`` peaks.
    if len(chosen) < count:
        for step in range(count):
            index = int((step + 0.5) * duration / count)
            if index >= levels.size:
                continue
            if all(abs(index - other) >= min_gap for _, other in chosen):
                chosen.append((float(smoothed[index]), index))
            if len(chosen) >= count:
                break

    windows: list[tuple[float, float]] = []
    for _, index in sorted(chosen, key=lambda item: item[1]):
        center = float(index)
        start = max(0.0, min(duration - window_seconds, center - window_seconds / 2.0))
        length = min(float(window_seconds), duration - start)
        if length < 4.0:
            continue
        if windows and start < windows[-1][0] + windows[-1][1]:
            previous_start, previous_length = windows[-1]
            merged_end = max(previous_start + previous_length, start + length)
            windows[-1] = (previous_start, merged_end - previous_start)
        else:
            windows.append((start, length))
    return [(round(start, 3), round(length, 3)) for start, length in windows]


def _decode_levels(
    audio_path: Path,
    duration: float,
    on_progress: Callable[[float], None] | None,
) -> np.ndarray:
    command = [
        settings.ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(audio_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(_SAMPLE_RATE),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
    except OSError:
        logger.warning("No se pudo abrir el audio para buscar reacciones.", exc_info=True)
        return np.asarray([], dtype=np.float32)

    levels: list[float] = []
    read_samples = int(_SAMPLE_RATE * _READ_SECONDS)
    read_bytes = read_samples * 2
    consumed = 0
    try:
        assert process.stdout is not None
        while True:
            raw = process.stdout.read(read_bytes)
            if not raw:
                break
            usable = len(raw) // 2 * 2
            samples = (
                np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32)
                / 32768.0
            )
            if samples.size == 0:
                continue
            blocks = max(1, int(round(samples.size / _SAMPLE_RATE)))
            for block in np.array_split(samples, blocks):
                if block.size == 0:
                    continue
                rms = float(np.sqrt(np.mean(block * block)))
                levels.append(20.0 * math.log10(rms + 1e-9))
            consumed += samples.size
            if on_progress and duration > 0:
                on_progress(min(98.0, consumed / _SAMPLE_RATE / duration * 100.0))
    finally:
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    return np.asarray(levels, dtype=np.float32)


def pick_windows(
    audio_path: Path,
    duration: float,
    *,
    count: int | None = None,
    window_seconds: int | None = None,
    min_gap_seconds: int | None = None,
    minimum_minutes: float | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> list[tuple[float, float]]:
    """Find transcription windows, or ``[]`` when the source is short."""
    duration = max(0.0, float(duration))
    minimum_minutes = (
        float(settings.long_source_window_minutes)
        if minimum_minutes is None
        else float(minimum_minutes)
    )
    if duration < minimum_minutes * 60.0:
        return []
    count = int(settings.long_source_windows if count is None else count)
    window_seconds = int(
        settings.long_source_window_seconds if window_seconds is None else window_seconds
    )
    min_gap_seconds = int(
        settings.long_source_min_gap_seconds
        if min_gap_seconds is None
        else min_gap_seconds
    )
    # Do not ask for more windows than the source can hold without overlap.
    affordable = max(1, int(duration / (max(5, window_seconds) * 1.25)))
    count = min(max(0, count), affordable)
    if count == 0:
        return []
    levels = _decode_levels(audio_path, duration, on_progress)
    windows = select_windows(
        levels,
        duration,
        count=count,
        window_seconds=window_seconds,
        min_gap_seconds=min_gap_seconds,
    )
    if windows:
        covered = sum(length for _, length in windows)
        logger.info(
            "Ventanas de reaccion: %d, %.1f min de audio para transcribir.",
            len(windows),
            covered / 60.0,
        )
    return windows
