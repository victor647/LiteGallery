from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

PHOTO_KIND = "photo"
VIDEO_KIND = "video"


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

    @property
    def total_bytes(self) -> int:
        return sum(record.size_bytes for record in self.records)
