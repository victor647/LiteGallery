from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

try:  # Imported eagerly: importing it inside a worker thread breaks PySide signals.
    import imageio_ffmpeg as _imageio_ffmpeg
except ImportError:  # pragma: no cover - optional fallback
    _imageio_ffmpeg = None

from .cancellation import CancellationToken, OperationCancelled
from .paths import thumbnail_dir

FFMPEG_ENV_VAR = "LITEGALLERY_FFMPEG"
QUALITY_CRF = {"original": 20, "high": 18, "standard": 23, "compact": 28}
AUDIO_ESTIMATE_BPS = 160_000
QUALITY_TIERS = (
    ("original", "原视频码率", 1.0),
    ("high", "高码率", 0.85),
    ("standard", "标准码率", 0.65),
    ("compact", "紧凑码率", 0.45),
)
QUALITY_BITRATE_RATIO = {
    key: ratio for key, _label, ratio in QUALITY_TIERS
}
QUALITY_LABELS = tuple((key, label) for key, label, _ratio in QUALITY_TIERS)
MIN_VIDEO_BITRATE_KBPS = 50.0
# Bitrate does not scale linearly with pixels; this keeps downscales sensible.
RESOLUTION_BITRATE_EXPONENT = 0.85
CONTAINERS = ("mp4", "mov", "mkv")
RESOLUTION_PRESETS = (
    ("original", "保持原分辨率", None),
    ("2160", "4K（2160p）", 2160),
    ("1440", "2K（1440p）", 1440),
    ("1080", "1080p", 1080),
    ("720", "720p", 720),
    ("480", "480p", 480),
)
MIN_CLIP_MS = 100
_PROGRESS_RE = re.compile(r"^(out_time_us|out_time_ms)=(?:N/A|-?\d+)$")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(r"Stream #\d+:\d+.*?: Video: (\S+)(.*)")
_AUDIO_STREAM_RE = re.compile(r"Stream #\d+:\d+.*?: Audio: ")
_SIZE_RE = re.compile(r"\b(\d{2,5})x(\d{2,5})\b")
_FPS_RE = re.compile(r"([\d.]+)\s+fps\b")
_ROTATION_RE = re.compile(r"rotation of\s+(-?[\d.]+)\s+degrees")
_CREATION_TIME_RE = re.compile(r"creation_time\s*:\s*(\S+)")
_BITRATE_RE = re.compile(r"([\d.]+)\s*kb/s")

_configured_ffmpeg: Path | None = None
_configured_lock = threading.Lock()


class VideoError(RuntimeError):
    """Video probing, decoding or encoding is not possible."""


class FfmpegUnavailable(VideoError):
    """No usable ffmpeg executable was found."""


def configure_ffmpeg(path: Path | str | None) -> Path | None:
    """Remember a user-selected ffmpeg executable for later lookups."""
    global _configured_ffmpeg
    candidate: Path | None = None
    if path is not None and str(path).strip():
        candidate = Path(str(path).strip()).expanduser()
    with _configured_lock:
        _configured_ffmpeg = candidate
        return _configured_ffmpeg


def configured_ffmpeg() -> Path | None:
    with _configured_lock:
        return _configured_ffmpeg


def _executable(path: Path) -> Path | None:
    try:
        if path.is_file() and path.stat().st_size > 0:
            return path
    except OSError:
        return None
    return None


def find_ffmpeg() -> Path | None:
    """Locate ffmpeg: explicit setting, environment, bundled copy, imageio, PATH."""
    configured = configured_ffmpeg()
    if configured is not None and (found := _executable(configured)):
        return found
    environment = os.environ.get(FFMPEG_ENV_VAR, "").strip()
    if environment and (found := _executable(Path(environment))):
        return found
    candidates: list[Path] = []
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.append(Path(bundle_root) / "ffmpeg.exe")
    candidates.append(Path(sys.executable).resolve().parent / "ffmpeg.exe")
    candidates.append(
        Path(__file__).resolve().parent.parent / "vendor" / "ffmpeg" / "ffmpeg.exe"
    )
    for candidate in candidates:
        if (found := _executable(candidate)):
            return found
    if _imageio_ffmpeg is not None:
        try:
            if (found := _executable(Path(_imageio_ffmpeg.get_ffmpeg_exe()))):
                return found
        except (OSError, RuntimeError):
            pass
    if (which := shutil.which("ffmpeg")) and (found := _executable(Path(which))):
        return found
    return None


def require_ffmpeg() -> Path:
    executable = find_ffmpeg()
    if executable is None:
        raise FfmpegUnavailable(
            "找不到 ffmpeg，无法处理视频。请在设置中指定 ffmpeg.exe，"
            "或安装 imageio-ffmpeg 依赖。"
        )
    return executable


def ffmpeg_available() -> bool:
    return find_ffmpeg() is not None


VIDEO_ENCODER_PRIORITY = ("h264_nvenc", "h264_qsv", "h264_amf", "h264_mf")
ENCODER_LABELS = {
    "h264_nvenc": "NVIDIA NVENC",
    "h264_qsv": "Intel Quick Sync",
    "h264_amf": "AMD AMF",
    "h264_mf": "Windows Media Foundation",
    "libx264": "CPU (libx264)",
}
_encoder_cache: dict[str, tuple[str, bool]] = {}
_encoder_lock = threading.Lock()


def select_video_encoder(ffmpeg: Path) -> tuple[str, bool]:
    """Pick the best H.264 encoder and whether hardware decoding should be on."""
    key = str(ffmpeg)
    with _encoder_lock:
        cached = _encoder_cache.get(key)
    if cached is not None:
        return cached
    chosen: tuple[str, bool] = ("libx264", False)
    for encoder in VIDEO_ENCODER_PRIORITY:
        command = [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=30:duration=1",
            "-c:v",
            encoder,
            "-pix_fmt",
            "yuv420p",
            "-f",
            "null",
            "-",
        ]
        try:
            result = _run_ffmpeg(command, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            chosen = (encoder, True)
            break
    with _encoder_lock:
        _encoder_cache[key] = chosen
    return chosen


def encoder_label(name: str) -> str:
    return ENCODER_LABELS.get(name, name)


def format_clock(ms: int | None) -> str:
    """Short clock for cards and labels: 1:23 or 1:02:03."""
    if ms is None:
        return "--:--"
    total = max(0, int(ms)) // 1000
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def format_bytes(size: int | None) -> str:
    if not size or size <= 0:
        return "0 B"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def format_bitrate(kbps: float | None) -> str:
    if not kbps or kbps <= 0:
        return "未知"
    if kbps >= 1000:
        return f"{kbps / 1000:.1f} Mbps"
    return f"{kbps:.0f} kbps"


def format_timecode(ms: int | None) -> str:
    """Precise, editable timecode: 01:23.4 or 1:02:03.5."""
    if ms is None:
        return "00:00.0"
    total_ms = max(0, int(ms))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}.{millis // 100}"
    return f"{minutes:02d}:{seconds:02d}.{millis // 100}"


def format_short_duration(ms: int | None) -> str:
    """Compact duration like 34s, 1m34s, 1m34.5s or 1h02m03s."""
    if ms is None:
        return "--"
    total_tenths = max(0, round(int(ms) / 100))
    hours, remainder = divmod(total_tenths, 36_000)
    minutes, remainder = divmod(remainder, 600)
    seconds, tenths = divmod(remainder, 10)
    if hours:
        seconds_text = (
            f"{seconds:02d}.{tenths}" if tenths else f"{seconds:02d}"
        )
        return f"{hours}h{minutes:02d}m{seconds_text}s"
    seconds_text = f"{seconds}.{tenths}" if tenths else f"{seconds}"
    if minutes:
        return f"{minutes}m{seconds_text}s"
    return f"{seconds_text}s"


_SHORT_DURATION_RE = re.compile(
    r"^\s*(?:(?P<hours>\d+)\s*h)?\s*"
    r"(?:(?P<minutes>\d+)\s*m)?\s*"
    r"(?P<seconds>\d+(?:\.\d+)?)\s*s?\s*$",
    re.IGNORECASE,
)


def parse_short_duration(text: str) -> int:
    """Parse 34s, 1m34s, 94.5, 1h02m03s or 1:02:03 into milliseconds."""
    cleaned = str(text).strip().replace(",", ".").replace("：", ":")
    if not cleaned:
        raise ValueError("时间不能为空。")
    match = _SHORT_DURATION_RE.match(cleaned)
    if match is None:
        return parse_timecode(cleaned)
    total = (
        int(match.group("hours") or 0) * 3600
        + int(match.group("minutes") or 0) * 60
        + float(match.group("seconds"))
    )
    if total < 0:
        raise ValueError(f"无法识别的时间：{text}")
    return round(total * 1000)


def parse_timecode(text: str) -> int:
    """Parse 83, 1:23, 01:23.5, 1:02:03, 1:02:03.500 into milliseconds."""
    cleaned = str(text).strip().replace(",", ".").replace("：", ":")
    if not cleaned:
        raise ValueError("时间不能为空。")
    parts = cleaned.split(":")
    if len(parts) > 3:
        raise ValueError(f"无法识别的时间：{text}")
    try:
        numbers = [float(part) for part in parts]
    except ValueError as error:
        raise ValueError(f"无法识别的时间：{text}") from error
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60 + number
    if seconds < 0:
        raise ValueError("时间不能为负数。")
    return round(seconds * 1000)


def _even(value: float) -> int:
    rounded = round(value)
    return max(2, rounded + (rounded % 2))


@dataclass(frozen=True)
class VideoInfo:
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    codec: str | None = None
    has_audio: bool = False
    rotation: int | None = None
    captured_at: datetime | None = None
    size_bytes: int | None = None
    bitrate_kbps: float | None = None
    video_bitrate_kbps: float | None = None
    audio_bitrate_kbps: float | None = None
    creation_time: str | None = None

    @property
    def swapped(self) -> bool:
        """True when the display matrix rotates the coded frame by 90/270 degrees."""
        return bool(
            self.width and self.height and (self.rotation or 0) % 180 == 90
        )

    @property
    def display_width(self) -> int | None:
        return self.height if self.swapped else self.width

    @property
    def display_height(self) -> int | None:
        return self.width if self.swapped else self.height

    @property
    def portrait(self) -> bool:
        width, height = self.display_width, self.display_height
        return bool(width and height and height > width)

    @property
    def resolution(self) -> tuple[int, int] | None:
        width, height = self.display_width, self.display_height
        if width is None or height is None:
            return None
        return (width, height)


def _run_ffmpeg(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def parse_ffmpeg_info(output: str) -> VideoInfo:
    """Parse `ffmpeg -i <file>` stderr output into VideoInfo."""
    duration_ms = None
    bitrate_kbps = None
    match = _DURATION_RE.search(output)
    if match:
        hours, minutes, seconds = match.groups()
        duration_ms = round(
            int(hours) * 3_600_000
            + int(minutes) * 60_000
            + float(seconds) * 1000
        )
        if duration_ms <= 0:
            duration_ms = None
        duration_line = output[match.start():].splitlines()[0]
        bitrate = _BITRATE_RE.search(duration_line)
        if bitrate:
            try:
                bitrate_kbps = float(bitrate.group(1))
            except ValueError:
                bitrate_kbps = None

    width = height = fps = codec = None
    video_bitrate_kbps = None
    audio_bitrate_kbps = None
    has_audio = bool(_AUDIO_STREAM_RE.search(output))
    for line in output.splitlines():
        if has_audio and _AUDIO_STREAM_RE.search(line):
            audio_bitrate = _BITRATE_RE.search(line)
            if audio_bitrate:
                try:
                    audio_bitrate_kbps = float(audio_bitrate.group(1))
                except ValueError:
                    audio_bitrate_kbps = None
        stream = _VIDEO_STREAM_RE.search(line)
        if stream is None or codec is not None:
            continue
        codec = stream.group(1)
        size = _SIZE_RE.search(line)
        if size:
            width, height = int(size.group(1)), int(size.group(2))
        bitrate = _BITRATE_RE.search(line)
        if bitrate:
            try:
                video_bitrate_kbps = float(bitrate.group(1))
            except ValueError:
                video_bitrate_kbps = None
        rate = _FPS_RE.search(line)
        if rate:
            try:
                fps = float(rate.group(1))
            except ValueError:
                fps = None

    rotation = None
    rotated = _ROTATION_RE.search(output)
    if rotated:
        try:
            rotation = round(float(rotated.group(1)))
        except ValueError:
            rotation = None

    captured_at = None
    creation_time = None
    created = _CREATION_TIME_RE.search(output)
    if created:
        # Some muxers repeat the tag; keep only the first value.
        creation_time = created.group(1).split(";")[0].strip() or None
    if creation_time:
        text = creation_time.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone().replace(tzinfo=None)
            if parsed.year > 1970:
                captured_at = parsed

    return VideoInfo(
        duration_ms=duration_ms,
        width=width,
        height=height,
        fps=fps,
        codec=codec,
        has_audio=has_audio,
        rotation=rotation,
        captured_at=captured_at,
        bitrate_kbps=bitrate_kbps,
        video_bitrate_kbps=video_bitrate_kbps,
        audio_bitrate_kbps=audio_bitrate_kbps,
        creation_time=creation_time,
    )


def probe_video(path: Path) -> VideoInfo:
    """Read duration, resolution, codec and creation time with ffmpeg."""
    source = Path(path)
    if not source.is_file():
        raise VideoError(f"文件不存在：{source}")
    executable = require_ffmpeg()
    try:
        result = _run_ffmpeg(
            [str(executable), "-hide_banner", "-i", str(source)],
            timeout=60,
        )
    except subprocess.TimeoutExpired as error:
        raise VideoError(f"读取视频信息超时：{source.name}") from error
    info = parse_ffmpeg_info(result.stderr or "")
    try:
        info = replace(info, size_bytes=source.stat().st_size)
    except OSError:
        pass
    if info.width is None and info.duration_ms is None:
        message = (result.stderr or "").strip().splitlines()
        detail = message[-1] if message else "无法识别的视频文件。"
        raise VideoError(f"无法读取视频信息：{detail}")
    return info


def resolution_box(width: int | None, height: int | None, short_edge: int) -> tuple[int, int]:
    """Bounding box that keeps the aspect ratio while pinning the short edge."""
    if not width or not height:
        return (short_edge, short_edge)
    if width >= height:
        return (_even(short_edge * width / height), _even(short_edge))
    return (_even(short_edge), _even(short_edge * height / width))


def source_video_bitrate_kbps(
    info: VideoInfo,
    source_size_bytes: int | None = None,
) -> float | None:
    """Best estimate of the source video stream bitrate, in kbps."""
    if info.video_bitrate_kbps and info.video_bitrate_kbps > 0:
        return float(info.video_bitrate_kbps)
    source_bytes = int(source_size_bytes or info.size_bytes or 0)
    duration_ms = info.duration_ms or 0
    if source_bytes > 0 and duration_ms > 0:
        audio_bps = (
            float(info.audio_bitrate_kbps or 128) * 1000.0
            if info.has_audio
            else 0.0
        )
        total_bps = source_bytes * 8.0 / (duration_ms / 1000.0)
        return max(1.0, (total_bps - audio_bps) / 1000.0)
    if info.bitrate_kbps and info.bitrate_kbps > 0:
        return float(info.bitrate_kbps)
    return None


def _pixel_scale(
    info: VideoInfo,
    max_width: int | None,
    max_height: int | None,
) -> float:
    width, height = info.display_width, info.display_height
    if not width or not height:
        return 1.0
    box_width = max_width or width
    box_height = max_height or height
    scale = min(1.0, box_width / width, box_height / height)
    return max(0.02, scale * scale)


def target_video_bitrate_kbps(
    info: VideoInfo,
    quality: str,
    max_width: int | None = None,
    max_height: int | None = None,
    source_size_bytes: int | None = None,
) -> float | None:
    """Export bitrate: a fraction of the source bitrate, never above it."""
    source = source_video_bitrate_kbps(info, source_size_bytes)
    if source is None:
        return None
    ratio = QUALITY_BITRATE_RATIO.get(quality, 1.0)
    scale = _pixel_scale(info, max_width, max_height)
    scaled = ratio * (scale ** RESOLUTION_BITRATE_EXPONENT)
    return max(MIN_VIDEO_BITRATE_KBPS, min(source, source * scaled))


@dataclass(frozen=True)
class ClipExportSettings:
    max_width: int | None = None
    max_height: int | None = None
    quality: str = "original"
    include_audio: bool = True
    copy_streams: bool = False
    container: str = "mp4"
    video_bitrate_kbps: float | None = None
    source_creation_time: str | None = None
    software_encoder: bool = False
    fps: float | None = None

    def validate(self) -> None:
        if self.quality not in QUALITY_BITRATE_RATIO:
            raise ValueError(f"无效的导出质量：{self.quality}")
        if self.container not in CONTAINERS:
            raise ValueError(f"无效的导出格式：{self.container}")
        for edge in (self.max_width, self.max_height):
            if edge is not None and edge < 64:
                raise ValueError("导出分辨率至少为 64 像素。")
        if self.copy_streams and (self.max_width or self.max_height):
            raise ValueError("无损流复制不能同时改变分辨率。")
        if self.copy_streams and self.video_bitrate_kbps:
            raise ValueError("无损流复制不能同时指定目标码率。")
        if self.fps is not None and self.fps <= 0:
            raise ValueError("目标帧率必须大于 0。")
        if self.copy_streams and self.fps is not None:
            raise ValueError("无损流复制不能同时改变帧率。")

    @property
    def crf(self) -> int:
        return QUALITY_CRF[self.quality]

    @property
    def suffix(self) -> str:
        return f".{self.container}"

    @classmethod
    def for_short_edge(
        cls,
        short_edge: int | None,
        info: VideoInfo,
        **options,
    ) -> ClipExportSettings:
        """Build settings whose short edge matches a preset, following orientation."""
        if short_edge is None:
            width = height = None
        else:
            width, height = resolution_box(
                info.display_width,
                info.display_height,
                short_edge,
            )
        quality = str(options.get("quality", "original"))
        source_size_bytes = options.pop("source_size_bytes", None)
        bitrate = target_video_bitrate_kbps(
            info,
            quality,
            width,
            height,
            source_size_bytes,
        )
        fps = options.get("fps")
        if (
            bitrate
            and fps
            and info.fps
            and float(fps) < float(info.fps)
        ):
            # Fewer frames per second need proportionally fewer bits to keep a
            # similar visual quality, so the estimated/actual size drops too.
            bitrate = max(
                MIN_VIDEO_BITRATE_KBPS,
                round(float(bitrate) * float(fps) / float(info.fps)),
            )
        options["video_bitrate_kbps"] = bitrate
        options.setdefault("source_creation_time", info.creation_time)
        return cls(max_width=width, max_height=height, **options)


def estimate_export_bytes(
    info: VideoInfo,
    source_size_bytes: int | None,
    clip_duration_ms: int,
    settings: ClipExportSettings,
) -> int:
    """Rough estimate of the rendered size of the listed clips, in bytes."""
    settings.validate()
    seconds = max(0, int(clip_duration_ms)) / 1000.0
    if seconds <= 0:
        return 0
    source_bytes = int(source_size_bytes or info.size_bytes or 0)
    source_seconds = (info.duration_ms or 0) / 1000.0
    if source_seconds <= 0:
        source_seconds = seconds
    bitrate_kbps = settings.video_bitrate_kbps
    if bitrate_kbps is None:
        bitrate_kbps = target_video_bitrate_kbps(
            info,
            settings.quality,
            settings.max_width,
            settings.max_height,
            source_bytes,
        )
    if bitrate_kbps is None:
        share = seconds / source_seconds
        ratio = QUALITY_BITRATE_RATIO.get(settings.quality, 1.0)
        pixels = _pixel_scale(info, settings.max_width, settings.max_height)
        size = source_bytes * share * pixels * ratio
        if not settings.include_audio and info.has_audio:
            size *= 0.94
        return max(1024, round(size * 1.02))

    video_bytes = bitrate_kbps * 1000.0 / 8.0 * seconds
    audio_bytes = (
        AUDIO_ESTIMATE_BPS / 8.0 * seconds
        if settings.include_audio and info.has_audio
        else 0.0
    )
    return max(1024, round((video_bytes + audio_bytes) * 1.02))


def _fit_filter(max_width: int | None, max_height: int | None) -> str:
    width = max_width or 50000
    height = max_height or 50000
    return (
        f"scale=min(iw\\,{width}):min(ih\\,{height}):"
        "force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )


def _seconds(milliseconds: int) -> str:
    return f"{max(0, milliseconds) / 1000:.3f}"


def build_clip_command(
    ffmpeg: Path,
    source: Path,
    destination: Path,
    start_ms: int,
    end_ms: int,
    settings: ClipExportSettings,
    overwrite: bool = True,
) -> list[str]:
    """Build the ffmpeg command that renders one highlight clip."""
    settings.validate()
    duration_ms = int(end_ms) - int(start_ms)
    if start_ms < 0 or duration_ms < MIN_CLIP_MS:
        raise ValueError("片段太短或起点无效。")
    if settings.copy_streams:
        encoder, hardware_decode = "libx264", False
    elif settings.video_bitrate_kbps is None:
        # Hardware encoders need an explicit target bitrate for predictable size.
        encoder, hardware_decode = "libx264", False
    elif settings.software_encoder:
        encoder, hardware_decode = "libx264", False
    else:
        encoder, hardware_decode = select_video_encoder(ffmpeg)
    cmd = [
        str(ffmpeg),
        "-hide_banner",
        "-y" if overwrite else "-n",
        "-loglevel",
        "error",
        "-nostats",
        "-progress",
        "pipe:1",
        "-ss",
        _seconds(start_ms),
    ]
    if hardware_decode:
        cmd += ["-hwaccel", "d3d11va"]
    cmd += [
        "-i",
        str(source),
        "-t",
        _seconds(duration_ms),
        "-map",
        "0:v:0",
        "-map_metadata",
        "0",
        "-map_chapters",
        "0",
    ]
    if settings.copy_streams:
        cmd += ["-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero"]
    else:
        cmd += ["-vf", _fit_filter(settings.max_width, settings.max_height)]
        if encoder == "h264_nvenc":
            cmd += ["-c:v", "h264_nvenc", "-preset", "p4"]
        elif encoder == "h264_qsv":
            cmd += ["-c:v", "h264_qsv", "-preset", "medium"]
        elif encoder == "h264_amf":
            cmd += ["-c:v", "h264_amf", "-quality", "balanced"]
        elif encoder == "libx264":
            cmd += ["-c:v", "libx264", "-preset", "medium"]
        else:
            cmd += ["-c:v", encoder]
        if settings.video_bitrate_kbps:
            target = max(MIN_VIDEO_BITRATE_KBPS, float(settings.video_bitrate_kbps))
            cmd += [
                "-b:v",
                f"{round(target)}k",
                "-maxrate",
                f"{round(target * 1.5)}k",
                "-bufsize",
                f"{round(target * 2)}k",
            ]
        else:
            cmd += ["-crf", str(settings.crf)]
        cmd += ["-pix_fmt", "yuv420p"]
        if settings.fps is not None:
            cmd += ["-r", f"{settings.fps:g}"]
        if settings.include_audio:
            cmd += [
                "-map",
                "0:a:0?",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ac",
                "2",
            ]
        else:
            cmd += ["-an"]
    if settings.container in {"mp4", "mov"}:
        cmd += ["-movflags", "+faststart+use_metadata_tags"]
    cmd.append(str(destination))
    return cmd


def verify_clip(
    path: Path,
    expected_duration_ms: int,
    settings: ClipExportSettings | None = None,
) -> VideoInfo:
    """Raise VideoError unless the rendered clip looks usable."""
    if not path.is_file() or path.stat().st_size == 0:
        raise VideoError(f"导出的片段为空：{path.name}")
    info = probe_video(path)
    if info.width is None or info.height is None:
        raise VideoError(f"导出的片段没有可用的视频画面：{path.name}")
    actual = info.duration_ms or 0
    if settings is not None and settings.copy_streams:
        # Stream copy snaps to keyframes, so the rendered length may drift.
        tolerance = max(3000, int(expected_duration_ms * 0.5))
    else:
        tolerance = max(1500, int(expected_duration_ms * 0.08))
    if abs(actual - expected_duration_ms) > tolerance:
        raise VideoError(
            f"导出的片段时长不符（期望 "
            f"{format_timecode(expected_duration_ms)}，"
            f"实际 {format_timecode(actual)}）：{path.name}"
        )
    if settings is not None:
        limit_width = settings.max_width or 100_000
        limit_height = settings.max_height or 100_000
        if info.display_width and info.display_width > limit_width + 2:
            raise VideoError(f"导出的片段宽度超出目标分辨率：{path.name}")
        if info.display_height and info.display_height > limit_height + 2:
            raise VideoError(f"导出的片段高度超出目标分辨率：{path.name}")
    return info


def export_clip(
    source: Path,
    destination: Path,
    start_ms: int,
    end_ms: int,
    settings: ClipExportSettings,
    progress: Callable[[float], None] | None = None,
    token: CancellationToken | None = None,
) -> Path:
    """Render start_ms-end_ms of source into destination, atomically."""
    executable = require_ffmpeg()
    settings.validate()
    source = Path(source)
    destination = Path(destination)
    if not source.is_file():
        raise VideoError(f"源视频不存在：{source}")
    if destination.exists():
        raise FileExistsError(f"目标文件已存在，不会覆盖：{destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    duration_ms = int(end_ms) - int(start_ms)

    def render(active_settings: ClipExportSettings) -> Path:
        temporary = destination.with_name(
            f".{destination.stem}.{uuid.uuid4().hex}.tmp{destination.suffix}"
        )
        command = build_clip_command(
            executable,
            source,
            temporary,
            start_ms,
            end_ms,
            active_settings,
            overwrite=True,
        )
        process: subprocess.Popen[str] | None = None
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert process.stdout is not None
            for line in process.stdout:
                if token is not None and token.is_cancelled:
                    raise OperationCancelled()
                match = _PROGRESS_RE.match(line.strip())
                if match is None or progress is None:
                    continue
                try:
                    microseconds = int(line.strip().split("=", 1)[1])
                except (ValueError, IndexError):
                    continue
                progress(
                    min(1.0, microseconds / max(1, duration_ms) / 1000)
                )
            stderr = process.stderr.read() if process.stderr is not None else ""
            return_code = process.wait(timeout=1800)
            if token is not None:
                token.check()
            if return_code != 0:
                detail = stderr.strip().splitlines()
                raise VideoError(
                    "ffmpeg 导出失败："
                    f"{detail[-1] if detail else f'退出码 {return_code}'}"
                )
            if progress is not None:
                progress(1.0)
            verify_clip(temporary, duration_ms, active_settings)
            os.replace(temporary, destination)
            return destination
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=10)

    try:
        return render(settings)
    except OperationCancelled:
        raise
    except VideoError:
        if (
            settings.software_encoder
            or settings.copy_streams
            or settings.video_bitrate_kbps is None
        ):
            raise
        encoder, _hardware = select_video_encoder(executable)
        if encoder == "libx264":
            raise
        # Hardware encoding failed (driver/format): retry once on the CPU.
        return render(replace(settings, software_encoder=True))


def poster_cache_path(source: Path, max_edge: int = 320) -> Path:
    source = Path(source).resolve()
    stat = source.stat()
    identity = f"video:{source}:{stat.st_size}:{stat.st_mtime_ns}:{max_edge}"
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return thumbnail_dir() / f"vid_{key}.jpg"


def create_video_thumbnail(
    source: Path,
    max_edge: int = 320,
    at_ms: int | None = None,
) -> Path:
    """Extract one frame as a cached JPEG poster for the gallery."""
    source = Path(source).resolve()
    target = poster_cache_path(source, max_edge)
    if target.is_file() and target.stat().st_size:
        return target
    executable = require_ffmpeg()
    if at_ms is None:
        try:
            duration = probe_video(source).duration_ms or 0
        except VideoError:
            duration = 0
        at_ms = min(max(0, int(duration * 0.1)), 5000)
    command = [
        str(executable),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        _seconds(at_ms),
        "-i",
        str(source),
        "-frames:v",
        "1",
        "-vf",
        _fit_filter(max_edge, max_edge),
        "-q:v",
        "3",
        str(target),
    ]
    result = _run_ffmpeg(command, timeout=120)
    if (
        result.returncode != 0
        or not target.is_file()
        or target.stat().st_size == 0
    ):
        target.unlink(missing_ok=True)
        detail = (result.stderr or "").strip().splitlines()
        raise VideoError(
            f"无法提取视频缩略图：{detail[-1] if detail else source.name}"
        )
    return target


# One hover frame per second, 240 pixels wide (height follows the aspect ratio).
HOVER_FRAME_BUCKET_MS = 1000
HOVER_FRAME_WIDTH = 240
HOVER_CACHE_LIMIT = 500


def hover_frame_path(
    source: Path,
    at_ms: int,
    width: int = HOVER_FRAME_WIDTH,
) -> Path:
    source = Path(source).resolve()
    stat = source.stat()
    bucket = max(0, int(at_ms)) // HOVER_FRAME_BUCKET_MS
    identity = (
        f"hover:{source}:{stat.st_size}:{stat.st_mtime_ns}:"
        f"{bucket}:{width}"
    )
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return thumbnail_dir() / f"hover_{key}.jpg"


def create_hover_frame(
    source: Path,
    at_ms: int,
    width: int = HOVER_FRAME_WIDTH,
) -> Path:
    """Extract a small frame for the seek-bar hover preview (cached)."""
    source = Path(source).resolve()
    target = hover_frame_path(source, at_ms, width)
    if target.is_file() and target.stat().st_size:
        return target
    executable = require_ffmpeg()
    command = [
        str(executable),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        _seconds(max(0, int(at_ms))),
        "-i",
        str(source),
        "-frames:v",
        "1",
        "-threads",
        "1",
        "-vf",
        f"scale=w=min(iw\\,{max(2, int(width))}):h=-2",
        "-q:v",
        "5",
        str(target),
    ]
    result = _run_ffmpeg(command, timeout=120)
    if (
        result.returncode != 0
        or not target.is_file()
        or target.stat().st_size == 0
    ):
        target.unlink(missing_ok=True)
        detail = (result.stderr or "").strip().splitlines()
        raise VideoError(
            f"无法生成预览帧：{detail[-1] if detail else source.name}"
        )
    return target


def prune_hover_cache(limit: int = HOVER_CACHE_LIMIT) -> None:
    try:
        files = sorted(
            thumbnail_dir().glob("hover_*.jpg"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for old in files[limit:]:
        try:
            old.unlink(missing_ok=True)
        except OSError:
            continue


HOVER_STRIP_LIMIT = 30


def hover_strip_dir(source: Path, width: int = HOVER_FRAME_WIDTH) -> Path:
    source = Path(source).resolve()
    stat = source.stat()
    identity = (
        f"strip:{source}:{stat.st_size}:{stat.st_mtime_ns}:{width}"
    )
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return thumbnail_dir() / f"strip_{key}"


def strip_frames(source: Path, width: int = HOVER_FRAME_WIDTH) -> list[Path]:
    try:
        directory = hover_strip_dir(source, width)
    except OSError:
        return []
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.jpg"))


def hover_frame_at(
    source: Path,
    at_ms: int,
    width: int = HOVER_FRAME_WIDTH,
) -> Path | None:
    """Return the pre-generated frame for this position, if one exists."""
    frames = strip_frames(source, width)
    if frames:
        second = max(0, int(at_ms)) // HOVER_FRAME_BUCKET_MS
        return frames[min(second, len(frames) - 1)]
    legacy = hover_frame_path(source, at_ms, width)
    return legacy if legacy.is_file() else None


def _run_ffmpeg_with_progress(
    command: list[str],
    duration_ms: int,
    progress: Callable[[float], None] | None,
    token: CancellationToken | None,
) -> tuple[int, str]:
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        assert process.stdout is not None
        for line in process.stdout:
            if token is not None and token.is_cancelled:
                process.kill()
                process.wait(timeout=10)
                raise OperationCancelled()
            if progress is None or not line.startswith("out_time"):
                continue
            parts = line.strip().split("=", 1)
            try:
                microseconds = int(parts[1])
            except (IndexError, ValueError):
                continue
            progress(
                min(1.0, microseconds / max(1, duration_ms) / 1000)
            )
        stderr = process.stderr.read() if process.stderr is not None else ""
        code = process.wait(timeout=900)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
    if code == 0 and progress is not None:
        progress(1.0)
    return code, stderr.strip()


def generate_hover_frames(
    source: Path,
    width: int = HOVER_FRAME_WIDTH,
    progress: Callable[[float], None] | None = None,
    token: CancellationToken | None = None,
) -> list[Path]:
    """Pre-generate one 240px-wide hover frame per second of the video."""
    source = Path(source).resolve()
    if not source.is_file():
        raise VideoError(f"源视频不存在：{source}")
    directory = hover_strip_dir(source, width)
    marker = directory / ".done"
    if marker.is_file():
        frames = sorted(directory.glob("*.jpg"))
        if frames:
            return frames
    directory.mkdir(parents=True, exist_ok=True)
    require_ffmpeg()
    try:
        duration_ms = probe_video(source).duration_ms or 0
    except VideoError:
        duration_ms = 0
    frames = _keyframe_strip(
        source,
        directory,
        width,
        duration_ms,
        progress,
        token,
    )
    if not frames:
        frames = _seek_strip(
            source,
            directory,
            width,
            duration_ms,
            progress,
            token,
        )
    if frames:
        marker.write_text("ok", encoding="utf-8")
        prune_hover_strips()
        return frames
    raise VideoError("无法生成悬浮预览：ffmpeg 执行失败")


def _keyframe_strip(
    source: Path,
    directory: Path,
    width: int,
    duration_ms: int,
    progress: Callable[[float], None] | None,
    token: CancellationToken | None,
) -> list[Path]:
    """Fast path: decode only keyframes (works when the GOP is about 1s)."""
    executable = require_ffmpeg()
    expected = max(2, (duration_ms // 1000) // 2)
    for extra in (["-hwaccel", "d3d11va"], []):
        if token is not None:
            token.check()
        for stale in directory.glob("*.jpg"):
            stale.unlink(missing_ok=True)
        command = [
            str(executable),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostats",
            "-progress",
            "pipe:1",
            *extra,
            "-skip_frame",
            "nokey",
            "-i",
            str(source),
            "-vf",
            f"fps=1,scale=w={max(2, int(width))}:h=-2",
            "-pix_fmt",
            "yuvj420p",
            "-q:v",
            "5",
            str(directory / "%05d.jpg"),
        ]
        return_code, error_text = _run_ffmpeg_with_progress(
            command,
            duration_ms,
            progress,
            token,
        )
        frames = sorted(directory.glob("*.jpg"))
        if return_code == 0 and len(frames) >= expected:
            return frames
        if error_text:
            continue
    return []


def _seek_strip(
    source: Path,
    directory: Path,
    width: int,
    duration_ms: int,
    progress: Callable[[float], None] | None,
    token: CancellationToken | None,
) -> list[Path]:
    """Slow fallback: seek to every second and grab one frame."""
    executable = require_ffmpeg()
    for stale in directory.glob("*.jpg"):
        stale.unlink(missing_ok=True)
    total = max(1, (duration_ms + 999) // 1000)
    use_hardware = True
    frames: list[Path] = []
    scale = f"scale=w={max(2, int(width))}:h=-2"
    for index in range(total):
        if token is not None:
            token.check()
        target = directory / f"{index + 1:05d}.jpg"
        common = [
            str(executable),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        command = [
            *common,
            *( ["-hwaccel", "d3d11va"] if use_hardware else [] ),
            "-ss",
            _seconds(index * 1000),
            "-i",
            str(source),
            "-frames:v",
            "1",
            "-vf",
            scale,
            "-pix_fmt",
            "yuvj420p",
            "-q:v",
            "5",
            str(target),
        ]
        result = _run_ffmpeg(command, timeout=180)
        if result.returncode != 0 or not target.is_file():
            target.unlink(missing_ok=True)
            if use_hardware:
                use_hardware = False
                result = _run_ffmpeg(
                    [
                        *common,
                        "-ss",
                        _seconds(index * 1000),
                        "-i",
                        str(source),
                        "-frames:v",
                        "1",
                        "-vf",
                        scale,
                        "-pix_fmt",
                        "yuvj420p",
                        "-q:v",
                        "5",
                        str(target),
                    ],
                    timeout=180,
                )
                if result.returncode != 0 or not target.is_file():
                    target.unlink(missing_ok=True)
                    continue
            else:
                continue
        frames.append(target)
        if progress is not None:
            progress((index + 1) / total)
    if frames and progress is not None:
        progress(1.0)
    return frames


def prune_hover_strips(limit: int = HOVER_STRIP_LIMIT) -> None:
    try:
        directories = sorted(
            (path for path in thumbnail_dir().glob("strip_*") if path.is_dir()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for old in directories[limit:]:
        shutil.rmtree(old, ignore_errors=True)


def extract_frame(source: Path, destination: Path, at_ms: int = 0, max_edge: int = 4096) -> Path:
    """Save a single frame as a JPEG still."""
    executable = require_ffmpeg()
    source = Path(source)
    destination = Path(destination)
    if not source.is_file():
        raise VideoError(f"源视频不存在：{source}")
    if destination.exists():
        raise FileExistsError(f"目标文件已存在，不会覆盖：{destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        str(executable),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        _seconds(at_ms),
        "-i",
        str(source),
        "-frames:v",
        "1",
        "-vf",
        _fit_filter(max_edge, max_edge),
        "-q:v",
        "2",
        str(destination),
    ]
    result = _run_ffmpeg(command, timeout=120)
    if result.returncode != 0 or not destination.is_file():
        destination.unlink(missing_ok=True)
        detail = (result.stderr or "").strip().splitlines()
        raise VideoError(
            f"无法导出画面：{detail[-1] if detail else source.name}"
        )
    return destination


def _filename_timecode(ms: int) -> str:
    total_ms = max(0, int(ms))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}-{minutes:02d}-{seconds:02d}.{millis:03d}"


def clip_output_name(
    source: Path,
    index: int,
    start_ms: int,
    end_ms: int,
    suffix: str = ".mp4",
) -> str:
    """Readable clip filename: <stem>_片段01_00-00-01.000_00-00-04.500.mp4."""
    return (
        f"{Path(source).stem}_片段{index:02d}_"
        f"{_filename_timecode(start_ms)}_{_filename_timecode(end_ms)}{suffix}"
    )


def full_video_output_name(source: Path, suffix: str = ".mp4") -> str:
    """Name for a whole-video compression: <stem>_压缩.mp4."""
    return f"{Path(source).stem}_压缩{suffix}"


def unique_output_path(directory: Path, filename: str) -> Path:
    """Return a free path, appending _2, _3, ... when the name is taken."""
    candidate = Path(directory) / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for counter in range(2, 1000):
        alternative = candidate.with_name(f"{stem}_{counter}{suffix}")
        if not alternative.exists():
            return alternative
    raise VideoError(f"无法为导出文件找到可用的名称：{filename}")


def clip_duration_matches(
    path: Path,
    expected_duration_ms: int,
) -> bool:
    try:
        verify_clip(path, expected_duration_ms)
    except (VideoError, OSError):
        return False
    return True
