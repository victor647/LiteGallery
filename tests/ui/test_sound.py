from __future__ import annotations

import array
import wave
from pathlib import Path

from photo_manager import sound


def read_wav(path: Path) -> tuple[int, int, int, array.array]:
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    samples = array.array("h")
    samples.frombytes(frames)
    return channels, width, rate, samples


def test_chime_is_rendered_once_and_repaired(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(sound, "app_data_dir", lambda: tmp_path)

    first = sound.chime_path()
    assert first == tmp_path / "sounds" / sound.CHIME_FILE_NAME
    assert first.is_file()
    payload = first.read_bytes()
    assert len(payload) > 1_000
    assert sound.chime_path() == first
    assert first.read_bytes() == payload

    first.write_bytes(b"")
    repaired = sound.chime_path()
    assert repaired == first
    assert repaired.stat().st_size > 1_000


def test_chime_wav_is_mono_pcm_with_a_decaying_signal(tmp_path: Path) -> None:
    path = tmp_path / "chime.wav"
    sound._write_chime(path)

    channels, width, rate, samples = read_wav(path)
    assert channels == 1
    assert width == 2
    assert rate == sound.SAMPLE_RATE
    assert 0.5 <= len(samples) / rate <= 1.0
    assert samples[0] == 0

    peak = max(abs(value) for value in samples)
    ceiling = int(sound.PEAK_AMPLITUDE * 32767)
    assert 0 < peak <= ceiling + 1
    assert peak >= ceiling // 2
    assert abs(samples[-1]) < 200


def test_play_handles_missing_backends_and_clamps_volume(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(sound, "QSoundEffect", None)
    monkeypatch.setattr(sound, "_effect", None)
    assert sound.play_export_complete_sound() is False
    assert sound._effect is None

    def broken_effect():
        raise RuntimeError("没有可用的音频设备")

    monkeypatch.setattr(sound, "QSoundEffect", broken_effect)
    monkeypatch.setattr(sound, "_effect", None)
    assert sound.play_export_complete_sound() is False
    assert sound._effect is None

    calls: list[object] = []

    class FakeEffect:
        def __init__(self) -> None:
            calls.append("init")

        def setSource(self, url) -> None:
            calls.append(("source", Path(url.toLocalFile()).name))

        def setVolume(self, volume: float) -> None:
            calls.append(("volume", volume))

        def play(self) -> None:
            calls.append("play")

    monkeypatch.setattr(sound, "QSoundEffect", FakeEffect)
    monkeypatch.setattr(sound, "_effect", None)
    monkeypatch.setattr(sound, "app_data_dir", lambda: tmp_path)

    assert sound.play_export_complete_sound() is True
    assert sound.play_export_complete_sound(volume=4.0) is True
    assert sound.play_export_complete_sound(volume=-1.0) is True

    assert calls.count("init") == 1
    assert calls.count("play") == 3
    assert ("source", sound.CHIME_FILE_NAME) in calls
    assert ("volume", sound.DEFAULT_VOLUME) in calls
    assert ("volume", 1.0) in calls
    assert ("volume", 0.0) in calls
    assert (tmp_path / "sounds" / sound.CHIME_FILE_NAME).is_file()
