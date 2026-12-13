from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PIL import Image

from photo_manager.cancellation import CancellationToken, OperationCancelled
from photo_manager.video import (
    ClipExportSettings,
    FfmpegUnavailable,
    VideoError,
    configure_ffmpeg,
    create_video_thumbnail,
    encoder_label,
    export_clip,
    extract_frame,
    ffmpeg_available,
    find_ffmpeg,
    generate_hover_frames,
    hover_frame_at,
    probe_video,
    require_ffmpeg,
    select_video_encoder,
    verify_clip,
)


@pytest.fixture(scope="module")
def sample_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if not ffmpeg_available():
        pytest.skip("ffmpeg 不可用")
    directory = tmp_path_factory.mktemp("video")
    source = directory / "sample.mp4"
    command = [
        str(find_ffmpeg()),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=640x360:rate=30:duration=3",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=3",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(source),
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, check=False, timeout=120
    )
    if result.returncode != 0:
        pytest.skip(f"无法生成测试视频：{result.stderr[-200:]}")
    return source


def test_probe_video_reads_generated_file_and_rejects_non_video(
    sample_video: Path,
    tmp_path: Path,
) -> None:
    info = probe_video(sample_video)
    assert info.duration_ms is not None
    assert 2_800 <= info.duration_ms <= 3_400
    assert (info.width, info.height) == (640, 360)
    assert info.has_audio is True
    assert info.size_bytes == sample_video.stat().st_size

    garbage = tmp_path / "notes.txt"
    garbage.write_text("hello", encoding="utf-8")
    with pytest.raises(VideoError):
        probe_video(garbage)


def test_find_ffmpeg_prefers_configured_path_and_reports_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = tmp_path / "ffmpeg.exe"
    fake.write_bytes(b"MZ" + b"0" * 32)
    try:
        assert configure_ffmpeg(fake) == fake
        assert find_ffmpeg() == fake
    finally:
        configure_ffmpeg(None)

    import photo_manager.video as module

    monkeypatch.setattr(module, "find_ffmpeg", lambda: None)
    with pytest.raises(FfmpegUnavailable):
        require_ffmpeg()

    if ffmpeg_available():
        assert find_ffmpeg() is not None


def test_create_video_thumbnail_and_extract_frame(
    sample_video: Path,
    tmp_path: Path,
) -> None:
    first = create_video_thumbnail(sample_video, max_edge=160)
    assert first.is_file()
    with Image.open(first) as image:
        assert max(image.size) <= 160
    assert create_video_thumbnail(sample_video, max_edge=160) == first

    target = tmp_path / "still.jpg"
    extract_frame(sample_video, target, at_ms=1_000)
    with Image.open(target) as image:
        assert image.size == (640, 360)


def test_export_clip_cuts_scales_and_never_overwrites(
    sample_video: Path,
    tmp_path: Path,
) -> None:
    target = tmp_path / "clip.mp4"
    info = probe_video(sample_video)
    settings = ClipExportSettings.for_short_edge(180, info, quality="compact")
    progress: list[float] = []
    output = export_clip(
        sample_video,
        target,
        500,
        1_800,
        settings,
        progress=progress.append,
    )
    assert output == target
    assert target.stat().st_size > 0
    assert progress and progress[-1] == pytest.approx(1.0)
    rendered = probe_video(target)
    assert rendered.duration_ms is not None
    assert abs(rendered.duration_ms - 1_300) <= 300
    assert rendered.display_height is not None
    assert rendered.display_height <= 182
    assert rendered.has_audio is True

    existing = tmp_path / "existing.mp4"
    existing.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        export_clip(sample_video, existing, 0, 500, ClipExportSettings())

    token = CancellationToken()
    token.cancel()
    cancelled_target = tmp_path / "cancelled.mp4"
    with pytest.raises(OperationCancelled):
        export_clip(
            sample_video,
            cancelled_target,
            0,
            2_000,
            ClipExportSettings(),
            token=token,
        )
    assert not cancelled_target.exists()
    assert not list(tmp_path.glob(".*.tmp.mp4"))


def test_verify_clip_rejects_wrong_duration(sample_video: Path, tmp_path: Path) -> None:
    target = tmp_path / "short.mp4"
    result = subprocess.run(
        [
            str(find_ffmpeg()),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            "0",
            "-i",
            str(sample_video),
            "-t",
            "0.5",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(target),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0
    with pytest.raises(VideoError):
        verify_clip(target, 5_000)
    assert verify_clip(target, 500).width == 640


def test_generate_hover_frames_and_lookup(sample_video: Path) -> None:
    frames = generate_hover_frames(sample_video)
    assert len(frames) >= 2
    assert all(path.is_file() and path.stat().st_size > 0 for path in frames)
    for path in frames:
        with Image.open(path) as image:
            assert image.width == 240
    assert generate_hover_frames(sample_video) == frames

    assert hover_frame_at(sample_video, 200) == frames[0]
    if len(frames) > 1:
        assert hover_frame_at(sample_video, 1_200) == frames[1]
    assert hover_frame_at(sample_video, 999_000) == frames[-1]
    assert hover_frame_at(sample_video, 0, width=241) is None


def test_export_preserves_capture_time_metadata(tmp_path: Path) -> None:
    if not ffmpeg_available():
        pytest.skip("ffmpeg is not available")
    source = tmp_path / "source.mp4"
    result = subprocess.run(
        [
            str(find_ffmpeg()),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=30:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            "-metadata",
            "creation_time=2024-05-01T10:00:00Z",
            str(source),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if result.returncode != 0:
        pytest.skip("cannot create a source clip with metadata")
    source_info = probe_video(source)
    if source_info.creation_time is None:
        pytest.skip("ffmpeg did not write creation_time")
    settings = ClipExportSettings.for_short_edge(
        None,
        source_info,
        quality="original",
    )
    assert settings.source_creation_time == source_info.creation_time
    output = export_clip(source, tmp_path / "out.mp4", 0, 1_500, settings)
    assert probe_video(output).creation_time == source_info.creation_time


def test_select_video_encoder_returns_known_encoder() -> None:
    if not ffmpeg_available():
        pytest.skip("ffmpeg is not available")
    encoder, hardware_decode = select_video_encoder(find_ffmpeg())
    assert encoder in {
        "h264_nvenc",
        "h264_qsv",
        "h264_amf",
        "h264_mf",
        "libx264",
    }
    if encoder != "libx264":
        assert hardware_decode is True
    assert encoder_label(encoder)
