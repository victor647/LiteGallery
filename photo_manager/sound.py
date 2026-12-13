"""Short synthesized UI notification sounds played through Qt Multimedia.

The chime is rendered to a small WAV file on first use and cached under the app
data folder, so the packaged app ships no audio assets and needs no extra
PyInstaller data entry. Audio is a nicety: every failure here is swallowed so a
missing sound card (or a read-only profile) can never break a workflow.
"""

from __future__ import annotations

import array
import math
import wave
from pathlib import Path

from .paths import app_data_dir

try:  # pragma: no cover - only missing on platforms without Qt Multimedia
    from PySide6.QtCore import QUrl
    from PySide6.QtMultimedia import QSoundEffect
except ImportError:  # pragma: no cover
    QSoundEffect = None  # type: ignore[assignment]
    QUrl = None  # type: ignore[assignment]


SAMPLE_RATE = 44_100
CHIME_VERSION = "v1"
CHIME_FILE_NAME = f"export-complete-{CHIME_VERSION}.wav"
DEFAULT_VOLUME = 0.7
# Peak amplitude of the rendered chime; keeps headroom so it never clips.
PEAK_AMPLITUDE = 0.45
NOTE_ATTACK_SECONDS = 0.006
NOTE_DECAY_SECONDS = 0.16
NOTE_RELEASE_SECONDS = 0.02
NOTE_TAIL_SECONDS = 0.55
# (start seconds, frequency Hz, gain): an ascending A5 -> D6 "done" chime.
CHIME_NOTES = ((0.0, 880.0, 1.0), (0.14, 1174.66, 0.9))
# (harmonic multiple, weight): gives the tone a soft bell-like timbre.
CHIME_HARMONICS = ((1.0, 1.0), (2.0, 0.32), (3.0, 0.12))

_TWO_PI = 2.0 * math.pi

_effect: QSoundEffect | None = None


def chime_path() -> Path:
    """Return the cached chime WAV, rendering it the first time it is needed."""

    directory = app_data_dir() / "sounds"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / CHIME_FILE_NAME
    if not path.is_file() or path.stat().st_size == 0:
        _write_chime(path)
    return path


def _chime_samples() -> list[float]:
    """Render the two-note chime as normalized mono float samples."""

    tail_start = max(start for start, _frequency, _gain in CHIME_NOTES)
    total = int(SAMPLE_RATE * (tail_start + NOTE_TAIL_SECONDS))
    buffer = [0.0] * total
    for start_s, frequency, gain in CHIME_NOTES:
        _mix_note(buffer, start_s, frequency, gain)
    peak = max((abs(value) for value in buffer), default=0.0)
    if peak > 0.0:
        scale = PEAK_AMPLITUDE / peak
        buffer = [value * scale for value in buffer]
    return buffer


def _mix_note(
    buffer: list[float],
    start_s: float,
    frequency: float,
    gain: float,
) -> None:
    """Add one decaying, harmonically rich note into ``buffer``."""

    start = int(start_s * SAMPLE_RATE)
    length = min(len(buffer) - start, int(SAMPLE_RATE * NOTE_TAIL_SECONDS))
    fade_start = NOTE_TAIL_SECONDS - NOTE_RELEASE_SECONDS
    for index in range(length):
        moment = index / SAMPLE_RATE
        envelope = min(
            1.0, moment / NOTE_ATTACK_SECONDS
        ) * math.exp(-moment / NOTE_DECAY_SECONDS)
        if moment > fade_start:
            envelope *= max(
                0.0, (NOTE_TAIL_SECONDS - moment) / NOTE_RELEASE_SECONDS
            )
        if envelope <= 0.0:
            continue
        tone = 0.0
        for harmonic, weight in CHIME_HARMONICS:
            tone += weight * math.sin(
                _TWO_PI * frequency * harmonic * moment
            )
        buffer[start + index] += gain * envelope * tone


def _write_chime(path: Path) -> None:
    """Write the chime to ``path`` as 16-bit mono PCM, replacing it atomically."""

    samples = _chime_samples()
    frames = array.array(
        "h",
        (
            int(max(-1.0, min(1.0, value)) * 32767)
            for value in samples
        ),
    )
    temporary = path.with_name(f"{path.name}.tmp")
    try:
        with wave.open(str(temporary), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SAMPLE_RATE)
            handle.writeframes(frames.tobytes())
        temporary.replace(path)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:  # pragma: no cover - best effort cleanup
                pass


def play_export_complete_sound(volume: float = DEFAULT_VOLUME) -> bool:
    """Play the export-complete chime; never raises.

    Returns whether playback was started, which keeps the behaviour testable
    without an audio device.
    """

    global _effect
    if QSoundEffect is None:
        return False
    try:
        effect = _effect
        if effect is None:
            effect = QSoundEffect()
            effect.setSource(QUrl.fromLocalFile(str(chime_path())))
            _effect = effect
        effect.setVolume(max(0.0, min(1.0, float(volume))))
        effect.play()
        return True
    except Exception:  # noqa: BLE001 - a missing audio device is not an error
        return False
