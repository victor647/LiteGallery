from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from photo_manager.video import (
    ClipExportSettings,
    VideoInfo,
    build_clip_command,
    clip_output_name,
    estimate_export_bytes,
    format_bitrate,
    format_bytes,
    format_clock,
    format_short_duration,
    format_timecode,
    full_video_output_name,
    parse_ffmpeg_info,
    parse_short_duration,
    parse_timecode,
    resolution_box,
    source_video_bitrate_kbps,
    target_video_bitrate_kbps,
    unique_output_path,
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


@pytest.fixture(autouse=True)
def fixed_encoder(monkeypatch: pytest.MonkeyPatch):
    import photo_manager.video as video_module

    monkeypatch.setattr(
        video_module,
        "select_video_encoder",
        lambda ffmpeg: ("libx264", False),
    )


def test_parse_ffmpeg_info_reads_streams_and_rotation() -> None:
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
    assert (info.display_width, info.display_height) == (1280, 720)

    rotated = parse_ffmpeg_info(
        FFMPEG_ROTATED_SAMPLE
        + "Side data:\n  displaymatrix: rotation of -90.00 degrees\n"
    )
    assert rotated.rotation == -90
    assert rotated.swapped is True
    assert rotated.portrait is True
    assert rotated.resolution == (1080, 1920)

    audio_only = parse_ffmpeg_info(FFMPEG_AUDIO_ONLY)
    assert audio_only.duration_ms == 200_000
    assert audio_only.width is None
    assert audio_only.has_audio is True
    assert audio_only.resolution is None


def test_timecode_clock_and_short_duration_round_trip() -> None:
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

    assert format_short_duration(34_000) == "34s"
    assert format_short_duration(34_500) == "34.5s"
    assert format_short_duration(94_000) == "1m34s"
    assert format_short_duration(94_500) == "1m34.5s"
    assert format_short_duration(3_723_000) == "1h02m03s"
    assert format_short_duration(None) == "--"
    assert parse_short_duration("34s") == 34_000
    assert parse_short_duration("34.5s") == 34_500
    assert parse_short_duration("1m34s") == 94_000
    assert parse_short_duration("1m34.5s") == 94_500
    assert parse_short_duration("1h02m03s") == 3_723_000
    assert parse_short_duration("94.5") == 94_500
    assert parse_short_duration("1:34") == 94_000
    for value in ("", "abc"):
        with pytest.raises(ValueError):
            parse_short_duration(value)


def test_format_units_match_the_ui() -> None:
    assert format_bytes(0) == "0 B"
    assert format_bytes(900) == "900 B"
    assert format_bytes(1536) == "1.5 KB"
    assert format_bytes(1_500_000) == "1.4 MB"
    assert format_bitrate(2838) == "2.8 Mbps"
    assert format_bitrate(750) == "750 kbps"
    assert format_bitrate(None) == "未知"


def test_estimate_export_bytes_scales_with_settings() -> None:
    info = parse_ffmpeg_info(FFMPEG_SAMPLE)
    source_bytes = 2_000_000
    total_ms = 10_000
    base = estimate_export_bytes(info, source_bytes, total_ms, ClipExportSettings())
    assert base > 0
    high = estimate_export_bytes(
        info, source_bytes, total_ms, ClipExportSettings(quality="high")
    )
    compact = estimate_export_bytes(
        info, source_bytes, total_ms, ClipExportSettings(quality="compact")
    )
    assert base > high > compact

    downscaled = estimate_export_bytes(
        info,
        source_bytes,
        total_ms,
        ClipExportSettings(max_width=854, max_height=480),
    )
    muted = estimate_export_bytes(
        info,
        source_bytes,
        total_ms,
        ClipExportSettings(include_audio=False),
    )
    assert downscaled < base
    assert muted < base
    assert (
        estimate_export_bytes(info, source_bytes, total_ms * 2, ClipExportSettings())
        > base
    )
    assert estimate_export_bytes(info, source_bytes, 0, ClipExportSettings()) == 0

    fallback = estimate_export_bytes(
        VideoInfo(duration_ms=60_000, width=1920, height=1080),
        60_000_000,
        15_000,
        ClipExportSettings(max_width=1280, max_height=720),
    )
    assert 1_000_000 < fallback < 12_000_000


def test_resolution_box_keeps_aspect_ratio_and_even_numbers() -> None:
    assert resolution_box(1920, 1080, 1080) == (1920, 1080)
    assert resolution_box(1080, 1920, 1080) == (1080, 1920)
    assert resolution_box(1280, 720, 480) == (854, 480)
    width, height = resolution_box(1000, 333, 200)
    assert width % 2 == 0
    assert height % 2 == 0
    assert resolution_box(None, None, 720) == (720, 720)


def test_clip_export_settings_validate_and_derive_crf() -> None:
    assert ClipExportSettings(quality="high").crf == 18
    assert ClipExportSettings(quality="compact").crf == 28
    assert ClipExportSettings().validate() is None
    invalid = (
        ClipExportSettings(quality="nope"),
        ClipExportSettings(max_width=1920, copy_streams=True),
        ClipExportSettings(container="gif"),
        ClipExportSettings(copy_streams=True, video_bitrate_kbps=2000),
        ClipExportSettings(quality="original", copy_streams=True, fps=30),
    )
    for settings in invalid:
        with pytest.raises(ValueError):
            settings.validate()


def test_build_clip_command_reencodes_scales_and_applies_limits(
    tmp_path: Path,
) -> None:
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

    fps_command = build_clip_command(
        Path("ffmpeg.exe"),
        tmp_path / "source.mp4",
        tmp_path / "clip.mp4",
        0,
        2_000,
        ClipExportSettings(quality="original", video_bitrate_kbps=4000, fps=30),
    )
    assert fps_command[fps_command.index("-r") + 1] == "30"
    assert fps_command[fps_command.index("-b:v") + 1] == "4000k"
    assert fps_command[fps_command.index("-maxrate") + 1] == "6000k"
    assert fps_command[fps_command.index("-bufsize") + 1] == "8000k"
    assert "-crf" not in fps_command


def test_build_clip_command_supports_mute_copy_and_validates_ranges(
    tmp_path: Path,
) -> None:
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

    for start_ms, end_ms in ((1_000, 1_050), (-1, 1_000)):
        with pytest.raises(ValueError):
            build_clip_command(
                Path("ffmpeg.exe"),
                tmp_path / "source.mp4",
                tmp_path / "clip.mp4",
                start_ms,
                end_ms,
                ClipExportSettings(),
            )

    hardware = build_clip_command(
        Path("ffmpeg.exe"),
        tmp_path / "source.mp4",
        tmp_path / "clip.mp4",
        0,
        2_000,
        ClipExportSettings(quality="original", video_bitrate_kbps=4000),
    )
    assert hardware[hardware.index("-c:v") + 1] == "libx264"


def test_output_names_are_readable_and_unique(tmp_path: Path) -> None:
    name = clip_output_name(Path("holiday.MOV"), 1, 1_000, 4_500)
    assert name == "holiday_片段01_00-00-01.000_00-00-04.500.mp4"
    assert ":" not in name
    short = clip_output_name(Path("a.mp4"), 12, 500, 2_000, suffix=".mov")
    assert short.startswith("a_片段12_00-00-00.500_00-00-02.000")
    assert short.endswith(".mov")
    assert full_video_output_name(Path("holiday.MOV")) == "holiday_压缩.mp4"
    assert full_video_output_name(Path("a/b/clip.mp4"), ".mkv") == "clip_压缩.mkv"

    first = tmp_path / "clip.mp4"
    first.write_bytes(b"x")
    second = unique_output_path(tmp_path, "clip.mp4")
    assert second.name == "clip_2.mp4"


def test_bitrate_helpers_follow_quality_and_source() -> None:
    info = parse_ffmpeg_info(FFMPEG_SAMPLE)
    source = source_video_bitrate_kbps(info, 2_000_000)
    assert source == pytest.approx(2758)
    assert target_video_bitrate_kbps(info, "original") == pytest.approx(source)
    high = target_video_bitrate_kbps(info, "high")
    standard = target_video_bitrate_kbps(info, "standard")
    compact = target_video_bitrate_kbps(info, "compact")
    assert source > high > standard > compact
    assert target_video_bitrate_kbps(info, "original", 854, 480) < source
    assert target_video_bitrate_kbps(info, "original", 3840, 2160) == pytest.approx(
        source
    )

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


def test_hardware_encoder_command_uses_nvenc(tmp_path: Path, monkeypatch) -> None:
    import photo_manager.video as video_module

    monkeypatch.setattr(
        video_module,
        "select_video_encoder",
        lambda ffmpeg: ("h264_nvenc", True),
    )
    command = build_clip_command(
        Path("ffmpeg.exe"),
        tmp_path / "source.mp4",
        tmp_path / "clip.mp4",
        0,
        2_000,
        ClipExportSettings(quality="original", video_bitrate_kbps=4000),
    )
    assert command[command.index("-c:v") + 1] == "h264_nvenc"
    assert command[command.index("-hwaccel") + 1] == "d3d11va"
    assert command[command.index("-b:v") + 1] == "4000k"
    assert command[command.index("-map_metadata") + 1] == "0"
    assert any("use_metadata_tags" in item for item in command)


def test_lower_frame_rate_scales_bitrate_and_estimate() -> None:
    info = VideoInfo(
        duration_ms=60_000,
        width=1920,
        height=1080,
        fps=60.0,
        has_audio=False,
        video_bitrate_kbps=6000.0,
        size_bytes=45_000_000,
    )
    original = ClipExportSettings.for_short_edge(None, info, quality="original")
    half_rate = ClipExportSettings.for_short_edge(
        None,
        info,
        quality="original",
        fps=30,
    )
    assert original.video_bitrate_kbps == pytest.approx(6000.0)
    assert half_rate.video_bitrate_kbps == pytest.approx(3000.0)

    original_estimate = estimate_export_bytes(info, 45_000_000, 60_000, original)
    half_estimate = estimate_export_bytes(info, 45_000_000, 60_000, half_rate)
    assert half_estimate < original_estimate / 1.8

    # Frame rates at or above the source rate do not scale the bitrate up.
    above = ClipExportSettings.for_short_edge(
        None,
        info,
        quality="original",
        fps=60,
    )
    assert above.video_bitrate_kbps == pytest.approx(6000.0)
    assert above.fps == 60
