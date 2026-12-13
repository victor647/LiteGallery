from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

PHOTO_KIND = "photo"
VIDEO_KIND = "video"


@dataclass(frozen=True)
class PhotoEdit:
    """Non-destructive photo adjustments stored in the catalog.

    The orientation is "mirror first, then rotate clockwise by ``rotation``
    quarter turns".  The crop rectangle uses normalized coordinates of the
    oriented image, so rotating or mirroring the photo can carry the crop area
    along with it.
    """

    rotation: int = 0
    mirrored: bool = False
    crop_left: float = 0.0
    crop_top: float = 0.0
    crop_right: float = 1.0
    crop_bottom: float = 1.0
    temperature: float = 0.0
    tint: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "rotation", int(self.rotation) % 4)
        object.__setattr__(self, "mirrored", bool(self.mirrored))
        left = _clamp(float(self.crop_left), 0.0, 1.0)
        top = _clamp(float(self.crop_top), 0.0, 1.0)
        right = _clamp(float(self.crop_right), 0.0, 1.0)
        bottom = _clamp(float(self.crop_bottom), 0.0, 1.0)
        if right - left < 0.001 or bottom - top < 0.001:
            left, top, right, bottom = 0.0, 0.0, 1.0, 1.0
        object.__setattr__(self, "crop_left", left)
        object.__setattr__(self, "crop_top", top)
        object.__setattr__(self, "crop_right", right)
        object.__setattr__(self, "crop_bottom", bottom)
        temperature = _clamp(float(self.temperature), -100.0, 100.0)
        tint = _clamp(float(self.tint), -100.0, 100.0)
        object.__setattr__(self, "temperature", 0.0 if abs(temperature) < 1e-6 else temperature)
        object.__setattr__(self, "tint", 0.0 if abs(tint) < 1e-6 else tint)

    @property
    def crop_rect(self) -> tuple[float, float, float, float]:
        return (
            self.crop_left,
            self.crop_top,
            self.crop_right,
            self.crop_bottom,
        )

    @property
    def is_identity(self) -> bool:
        return (
            self.rotation == 0
            and not self.mirrored
            and self.crop_left <= 1e-6
            and self.crop_top <= 1e-6
            and self.crop_right >= 1 - 1e-6
            and self.crop_bottom >= 1 - 1e-6
            and self.temperature == 0.0
            and self.tint == 0.0
        )

    def fingerprint(self) -> str:
        """Stable cache key fragment for rendered previews."""

        if self.is_identity:
            return ""
        return "|".join(
            (
                str(self.rotation),
                "1" if self.mirrored else "0",
                f"{self.crop_left:.5f}",
                f"{self.crop_top:.5f}",
                f"{self.crop_right:.5f}",
                f"{self.crop_bottom:.5f}",
                f"{self.temperature:.2f}",
                f"{self.tint:.2f}",
            )
        )


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


@dataclass(frozen=True)
class RatingExportLimit:
    """The optional long-edge and file-size limits for one rating."""

    max_edge: int | None = None
    max_bytes: int | None = None

    @property
    def has_limits(self) -> bool:
        return self.max_edge is not None or self.max_bytes is not None


@dataclass(frozen=True)
class ExportPreset:
    name: str
    max_edge: int | None
    quality: int
    max_bytes: int | None = None

    def validate(self) -> None:
        if not self.name.strip():
            raise ValueError("预设名称不能为空。")
        if self.max_edge is not None and self.max_edge < 64:
            raise ValueError("最长边至少为 64 像素。")
        if not 1 <= self.quality <= 100:
            raise ValueError("JPEG 质量必须介于 1 到 100。")
        if self.max_bytes is not None and self.max_bytes < 1024:
            raise ValueError("文件大小上限至少为 1 KB。")


@dataclass(frozen=True)
class PhotoRecord:
    path: Path
    root: Path
    extension: str
    size_bytes: int
    modified_ns: int
    captured_at: datetime | None = None
    importance: str = "unrated"
    lr_sync_state: str = "not_sent"
    rating: int = 0
    collection_state: str = "retained"
    rendered_path: Path | None = None
    exposure_issue: str | None = None
    media_kind: str = PHOTO_KIND
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None
    edit: PhotoEdit | None = None

    @property
    def is_video(self) -> bool:
        return self.media_kind == VIDEO_KIND

    @property
    def is_photo(self) -> bool:
        return not self.is_video


@dataclass(frozen=True)
class VideoSegment:
    """One highlight excerpt of a video, stored as millisecond boundaries."""

    start_ms: int
    end_ms: int
    label: str = ""
    segment_id: int | None = None
    output_path: Path | None = None

    def __post_init__(self) -> None:
        if self.start_ms < 0:
            raise ValueError("片段起点不能为负数。")
        if self.end_ms <= self.start_ms:
            raise ValueError("片段终点必须晚于起点。")

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


@dataclass(frozen=True)
class VideoExport:
    """A rendered clip produced from one video segment."""

    source: Path
    output_path: Path
    start_ms: int
    end_ms: int
    width: int | None = None
    height: int | None = None
    created_at: datetime | None = None
    export_id: int | None = None

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


@dataclass(frozen=True)
class FolderStats:
    photo_count: int = 0
    total_bytes: int = 0
    video_count: int = 0


@dataclass(frozen=True)
class ScanResult:
    root: Path
    records: tuple[PhotoRecord, ...]
    errors: tuple[str, ...]
    directories: tuple[Path, ...] = ()
    folder_stats: dict[Path, FolderStats] = field(default_factory=dict)
    root_stats: FolderStats = field(default_factory=FolderStats)
    computed_folder_stats: dict[Path, FolderStats] = field(default_factory=dict)
    direct_video_count: int = 0
    tree_total_bytes: int | None = None  # All regular files; None when not calculated.
    direct_total_bytes: int = 0  # All regular files directly in root.

    @property
    def total_bytes(self) -> int:
        return sum(record.size_bytes for record in self.records)
