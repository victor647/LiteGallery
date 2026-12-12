from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from photo_manager.cancellation import CancellationToken, OperationCancelled
from photo_manager.video import (
    ClipExportSettings,
    FfmpegUnavailable,
    VideoError,
    VideoInfo,
    build_clip_command,
    clip_output_name,
    create_video_thumbnail,
    estimate_export_bytes,
    export_clip,
    extract_frame,
    ffmpeg_available,
    find_ffmpeg,
    format_bitrate,
    format_bytes,
    format_clock,
    format_timecode,
    full_video_output_name,
    parse_ffmpeg_info,
    parse_timecode,
    probe_video,
    resolution_box,
    source_video_bitrate_kbps,
    target_video_bitrate_kbps,
    unique_output_path,
    verify_clip,
)

FFMPEG_SAMPLE = """ffmpeg version 9.0.2-essentials_build-www.gyan.dev
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'C:\\clips\\holiday.mp4':
  Metadata:
    major_brand     : isom
    creation_time   : 2024-05-01T10:00:00.000000Z
  Duration: 00:01:23.46, start: 0.000000, bitrate: 2838 kb/s
  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(progressive), 1280x720 [SAR 1:1 DAR 16:9], 2758 kb/s, 29.97 fps, 30 tbr, 15360 tbn (default)
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, mono, fltp, 69 kb/s (default)
    Metadata:
      creation_time   : 2020-06-01T08:00:00.000000Z
At least one output file must be specified
"""

FFMPEG_ROTATED_SAMPLE = """ffmpeg version 9.0.2
Input #0, mov,mp4, from 'phone.mov':
  Duration: 00:00:10.00, start: 0.000000, bitrate: 1000 kb/s
  Stream #0:0[0x1](und): Video: hevc (Main) (hvc1), yuv420p(tv, bt709), 1920x1080, 30 fps, 30 tbr (default)
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 48000 Hz, stereo, fltp
  Stream #0:0: Video: hevc (Main)
"""

FFMPEG_AUDIO_ONLY = """ffmpeg version 9.0.2
Input #0, mp3, from 'song.mp3':
  Duration: 00:03:20.00, start: 0.000000, bitrate: 128 kb/s
  Stream #0:0: Audio: mp3, 44100 Hz, stereo, fltp, 128 kb/s
"""


def test_parse_ffmpeg_info_reads_duration_resolution_and_audio() -> None:
    info = parse_ffmpeg_info(FFMPEG_SAMPLE)
    assert info.duration_ms == 83_460
    assert (info.width, info.height) == (1280, 720)
    assert info.codec == "h264"
    assert info.fps == pytest.approx(29.97)
    assert info.has_audio is True
    assert info.bitrate_kbps == pytest.approx(2838)
    assert info.video_bitrate_kbps == pytest.approx(2758)
    assert info.audio_bitrate_kbps == pytest.approx(69)
    # creation_time is UTC and converted to local time (UTC+8 on this host).
    assert info.captured_at == datetime.fromisoformat("2024-05-01T18:00:00")
    assert info.display_width == 1280
    assert info.display_height == 720


def test_parse_ffmpeg_info_rotation_swaps_display_size() -> None:
    rotated = parse_ffmpeg_info(
        FFMPEG_ROTATED_SAMPLE
        + "Side data:\n  displaymatrix: rotation of -90.00 degrees\n"
    )
    assert rotated.rotation == -90
    assert rotated.swapped is True
    assert rotated.portrait is True
    assert rotated.resolution == (1080, 1920)


def test_parse_ffmpeg_info_without_video_stream() -> None:
    info = parse_ffmpeg_info(FFMPEG_AUDIO_ONLY)
    assert info.duration_ms == 200_000
    assert info.width is None
    assert info.has_audio is True
    assert info.resolution is None


def test_format_and_parse_timecodes_round_trip() -> None:
    assert format_clock(83_000) == "1:23"
    assert format_clock(3_723_000) == "1:02:03"
    assert format_clock(None) == "--:--"
    assert format_timecode(83_400) == "01:23.4"
    assert format_timecode(3_723_500) == "1:02:03.5"
    assert parse_timecode("83") == 83_000
    assert parse_timecode("1:23") == 83_000
    assert parse_timecode("01:23.4") == 83_400
    assert parse_timecode("1:02:03.500") == 3_723_500
    assert parse_timecode("1:02:03,5") == 3_723_500
    for value in ("", "abc", "1:2:3:4"):
        with pytest.raises(ValueError):
            parse_timecode(value)


def test_format_bytes_matches_ui_units() -> None:
    assert format_bytes(0) == "0 B"
    assert format_bytes(900) == "900 B"
    assert format_bytes(1536) == "1.5 KB"
    assert format_bytes(1_500_000) == "1.4 MB"


def test_estimate_export_bytes_scales_with_settings() -> None:
    info = parse_ffmpeg_info(FFMPEG_SAMPLE)
    source_bytes = 2_000_000
    total_ms = 10_000
    base = estimate_export_bytes(
        info,
        source_bytes,
        total_ms,
        ClipExportSettings(),
    )
    assert base > 0
    high = estimate_export_bytes(
        info,
        source_bytes,
        total_ms,
        ClipExportSettings(quality="high"),
    )
    compact = estimate_export_bytes(
        info,
        source_bytes,
        total_ms,
        ClipExportSettings(quality="compact"),
    )
    # The default tier keeps the source bitrate; other tiers compress it.
    assert base > high > compact

    downscaled = estimate_export_bytes(
        info,
        source_bytes,
        total_ms,
        ClipExportSettings(max_width=854, max_height=480),
    )
    assert downscaled < base

    muted = estimate_export_bytes(
        info,
        source_bytes,
        total_ms,
        ClipExportSettings(include_audio=False),
    )
    assert muted < base

    doubled = estimate_export_bytes(
        info,
        source_bytes,
        total_ms * 2,
        ClipExportSettings(),
    )
    assert doubled > base
    assert estimate_export_bytes(info, source_bytes, 0, ClipExportSettings()) == 0


def test_estimate_export_bytes_falls_back_without_bitrates() -> None:
    info = VideoInfo(duration_ms=60_000, width=1920, height=1080)
    estimate = estimate_export_bytes(
        info,
        60_000_000,
        15_000,
        ClipExportSettings(max_width=1280, max_height=720),
    )
    # 15 s of 60 s at 720p should be a small fraction of a 60 MB source.
    assert 1_000_000 < estimate < 12_000_000


def test_resolution_box_keeps_aspect_ratio_and_even_numbers() -> None:
    assert resolution_box(1920, 1080, 1080) == (1920, 1080)
    assert resolution_box(1080, 1920, 1080) == (1080, 1920)
    assert resolution_box(1280, 720, 480) == (854, 480)
    # Odd source ratios are rounded to even dimensions for yuv420p.
    width, height = resolution_box(1000, 333, 200)
    assert width % 2 == 0
    assert height % 2 == 0
    assert resolution_box(None, None, 720) == (720, 720)


def test_clip_export_settings_validate_and_derive_crf() -> None:
    assert ClipExportSettings(quality="high").crf == 18
    assert ClipExportSettings(quality="compact").crf == 28
    assert ClipExportSettings().validate() is None
    with pytest.raises(ValueError):
        ClipExportSettings(quality="nope").validate()
    with pytest.raises(ValueError):
        ClipExportSettings(max_width=1920, copy_streams=True).validate()
    with pytest.raises(ValueError):
        ClipExportSettings(container="gif").validate()


def test_build_clip_command_reencodes_precisely_and_scales(tmp_path: Path) -> None:
    command = build_clip_command(
        Path("ffmpeg.exe"),
        tmp_path / "source.mp4",
        tmp_path / "clip.mp4",
        1_500,
        3_500,
        ClipExportSettings(max_width=1280, max_height=720, quality="high"),
    )
    assert command[0] == "ffmpeg.exe"
    assert command[command.index("-ss") + 1] == "1.500"
    assert command[command.index("-t") + 1] == "2.000"
    assert command[command.index("-c:v") + 1] == "libx264"
    assert command[command.index("-crf") + 1] == "18"
    view_filter = command[command.index("-vf") + 1]
    assert "1280" in view_filter and "720" in view_filter
    assert "-c:a" in command
    assert command[-1] == str(tmp_path / "clip.mp4")


def test_build_clip_command_supports_muting_and_stream_copy(tmp_path: Path) -> None:
    muted = build_clip_command(
        Path("ffmpeg.exe"),
        tmp_path / "source.mp4",
        tmp_path / "clip.mp4",
        0,
        1_000,
        ClipExportSettings(include_audio=False),
    )
    assert "-an" in muted
    assert "-c:a" not in muted

    copied = build_clip_command(
        Path("ffmpeg.exe"),
        tmp_path / "source.mp4",
        tmp_path / "clip.mp4",
        0,
        1_000,
        ClipExportSettings(copy_streams=True),
    )
    assert copied[copied.index("-c") + 1] == "copy"
    assert "-vf" not in copied


def test_clip_command_rejects_invalid_ranges(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        build_clip_command(
            Path("ffmpeg.exe"),
            tmp_path / "source.mp4",
            tmp_path / "clip.mp4",
            1_000,
            1_050,
            ClipExportSettings(),
        )
    with pytest.raises(ValueError):
        build_clip_command(
            Path("ffmpeg.exe"),
            tmp_path / "source.mp4",
            tmp_path / "clip.mp4",
            -1,
            1_000,
            ClipExportSettings(),
        )


def test_clip_output_names_are_readable_and_unique(tmp_path: Path) -> None:
    name = clip_output_name(Path("holiday.MOV"), 1, 1_000, 4_500)
    assert name == "holiday_片段01_00-00-01.000_00-00-04.500.mp4"
    assert ":" not in name
    short = clip_output_name(Path("a.mp4"), 12, 500, 2_000, suffix=".mov")
    assert short.startswith("a_片段12_00-00-00.500_00-00-02.000")
    assert short.endswith(".mov")

    first = tmp_path / "clip.mp4"
    first.write_bytes(b"x")
    second = unique_output_path(tmp_path, "clip.mp4")
    assert second.name == "clip_2.mp4"


def test_full_video_output_name() -> None:
    assert full_video_output_name(Path("holiday.MOV")) == "holiday_压缩.mp4"
    assert (
        full_video_output_name(Path("a/b/clip.mp4"), ".mkv")
        == "clip_压缩.mkv"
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


def test_probe_video_reads_generated_file(sample_video: Path) -> None:
    info = probe_video(sample_video)
    assert info.duration_ms is not None
    assert 2_800 <= info.duration_ms <= 3_400
    assert (info.width, info.height) == (640, 360)
    assert info.has_audio is True
    assert info.size_bytes == sample_video.stat().st_size


def test_probe_video_rejects_non_video_file(tmp_path: Path) -> None:
    garbage = tmp_path / "notes.txt"
    garbage.write_text("hello", encoding="utf-8")
    with pytest.raises(VideoError):
        probe_video(garbage)


def test_find_ffmpeg_prefers_configured_path(tmp_path: Path) -> None:
    fake = tmp_path / "ffmpeg.exe"
    fake.write_bytes(b"MZ" + b"0" * 32)
    from photo_manager.video import configure_ffmpeg

    try:
        assert configure_ffmpeg(fake) == fake
        assert find_ffmpeg() == fake
    finally:
        configure_ffmpeg(None)
    if not ffmpeg_available():
        pytest.skip("ffmpeg 不可用")
    assert find_ffmpeg() is not None


def test_create_video_thumbnail_is_cached_and_small(sample_video: Path) -> None:
    first = create_video_thumbnail(sample_video, max_edge=160)
    assert first.is_file()
    with Image.open(first) as image:
        assert max(image.size) <= 160
    second = create_video_thumbnail(sample_video, max_edge=160)
    assert second == first


def test_extract_frame_writes_jpeg(sample_video: Path, tmp_path: Path) -> None:
    target = tmp_path / "still.jpg"
    extract_frame(sample_video, target, at_ms=1_000)
    with Image.open(target) as image:
        assert image.size == (640, 360)


def test_export_clip_cuts_and_scales_precisely(sample_video: Path, tmp_path: Path) -> None:
    target = tmp_path / "clip.mp4"
    info = probe_video(sample_video)
    settings = ClipExportSettings.for_short_edge(
        180, info, quality="compact"
    )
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


def test_export_clip_never_overwrites_and_cancels(
    sample_video: Path,
    tmp_path: Path,
) -> None:
    target = tmp_path / "clip.mp4"
    target.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        export_clip(sample_video, target, 0, 500, ClipExportSettings())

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


def test_ffmpeg_missing_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    import photo_manager.video as module

    monkeypatch.setattr(module, "find_ffmpeg", lambda: None)
    with pytest.raises(FfmpegUnavailable):
        module.require_ffmpeg()

def test_format_bitrate_units() -> None:
    assert format_bitrate(2838) == "2.8 Mbps"
    assert format_bitrate(750) == "750 kbps"
    assert format_bitrate(None) == "未知"


def test_target_bitrate_never_exceeds_source_and_follows_quality() -> None:
    info = parse_ffmpeg_info(FFMPEG_SAMPLE)
    source = source_video_bitrate_kbps(info, 2_000_000)
    assert source == pytest.approx(2758)

    best = target_video_bitrate_kbps(info, "original")
    assert best == pytest.approx(source)
    high = target_video_bitrate_kbps(info, "high")
    standard = target_video_bitrate_kbps(info, "standard")
    compact = target_video_bitrate_kbps(info, "compact")
    assert source > high > standard > compact

    downscaled = target_video_bitrate_kbps(info, "original", 854, 480)
    assert downscaled < best
    upscaled_box = target_video_bitrate_kbps(info, "original", 3840, 2160)
    assert upscaled_box == pytest.approx(source)


def test_for_short_edge_sets_concrete_bitrate() -> None:
    info = parse_ffmpeg_info(FFMPEG_SAMPLE)
    original = ClipExportSettings.for_short_edge(
        None,
        info,
        quality="original",
        source_size_bytes=2_000_000,
    )
    assert original.video_bitrate_kbps == pytest.approx(2758)
    downscaled = ClipExportSettings.for_short_edge(
        480,
        info,
        quality="high",
        source_size_bytes=2_000_000,
    )
    assert downscaled.max_height == 480
    assert downscaled.video_bitrate_kbps < original.video_bitrate_kbps


def test_build_clip_command_uses_concrete_bitrate(tmp_path: Path) -> None:
    command = build_clip_command(
        Path("ffmpeg.exe"),
        tmp_path / "source.mp4",
        tmp_path / "clip.mp4",
        0,
        2_000,
        ClipExportSettings(
            quality="original",
            video_bitrate_kbps=2758,
        ),
    )
    assert command[command.index("-b:v") + 1] == "2758k"
    assert command[command.index("-maxrate") + 1] == "4137k"
    assert command[command.index("-bufsize") + 1] == "5516k"
    assert "-crf" not in command


def test_copy_streams_rejects_concrete_bitrate() -> None:
    with pytest.raises(ValueError):
        ClipExportSettings(
            copy_streams=True,
            video_bitrate_kbps=2000,
        ).validate()
