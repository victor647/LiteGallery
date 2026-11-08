from __future__ import annotations

import math
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import rawpy
from PIL import Image

from .cancellation import CancellationToken
from .converter import RAW_EXTENSIONS
from .models import PhotoRecord
from .previews import create_preview

DEFAULT_MAX_CAPTURE_GAP_SECONDS = 120
SEQUENCE_WINDOW = 5
MAX_CAPTURE_NEIGHBORS = 32
COLOR_DISTANCE_LIMIT = 120
BRACKET_EV_DIFFERENCE = 0.25
DEFAULT_SIMILARITY_THRESHOLD = 81
FINGERPRINT_EDGE = 320
SEQUENCE_PATTERN = re.compile(r"^(.*)(\d+)(\D*)$")


@dataclass(frozen=True)
class SimilarPhotoGroup:
    records: tuple[PhotoRecord, ...]


class PairDecision(Enum):
    KEEP_LEFT = "keep_left"
    KEEP_RIGHT = "keep_right"
    KEEP_BOTH = "keep_both"
    DELETE_BOTH = "delete_both"


@dataclass(frozen=True)
class SimilarPhotoPair:
    group_number: int
    group_count: int
    left: PhotoRecord
    right: PhotoRecord


class PairwiseReview:
    def __init__(self, groups: tuple[SimilarPhotoGroup, ...]) -> None:
        self.groups = groups
        self.group_index = 0
        self.cursor = 0
        self.champion: PhotoRecord | None = None
        self._deleted_paths: set[Path] = set()

    @property
    def deleted_paths(self) -> tuple[Path, ...]:
        return tuple(sorted(self._deleted_paths, key=lambda path: str(path).casefold()))

    def current_pair(self) -> SimilarPhotoPair | None:
        while self.group_index < len(self.groups):
            records = self.groups[self.group_index].records
            if self.champion is not None:
                if self.cursor < len(records):
                    return SimilarPhotoPair(
                        self.group_index + 1,
                        len(self.groups),
                        self.champion,
                        records[self.cursor],
                    )
            elif self.cursor + 1 < len(records):
                return SimilarPhotoPair(
                    self.group_index + 1,
                    len(self.groups),
                    records[self.cursor],
                    records[self.cursor + 1],
                )
            self.group_index += 1
            self.cursor = 0
            self.champion = None
        return None

    def decide(self, decision: PairDecision) -> None:
        pair = self.current_pair()
        if pair is None:
            raise ValueError("没有待复核的相似照片。")
        has_champion = self.champion is not None

        if decision is PairDecision.KEEP_LEFT:
            self._deleted_paths.add(pair.right.path)
            self.champion = pair.left
        elif decision is PairDecision.KEEP_RIGHT:
            self._deleted_paths.add(pair.left.path)
            self.champion = pair.right
        elif decision is PairDecision.KEEP_BOTH:
            self.champion = pair.right
        elif decision is PairDecision.DELETE_BOTH:
            self._deleted_paths.add(pair.left.path)
            self._deleted_paths.add(pair.right.path)
            self.champion = None
        else:
            raise ValueError(f"无效的相似照片决策：{decision}")
        self.cursor += 1 if has_champion else 2


@dataclass(frozen=True)
class SimilarityResult:
    groups: tuple[SimilarPhotoGroup, ...]
    fingerprints: dict[Path, str]
    failed_count: int
    compared_count: int


def _sequence_parts(record: PhotoRecord) -> tuple[str, str, int] | None:
    match = SEQUENCE_PATTERN.match(record.path.stem)
    if match is None:
        return None
    prefix, number, suffix = match.groups()
    return prefix.casefold(), suffix.casefold(), int(number)


def _pair(left: int, right: int) -> tuple[int, int]:
    return (left, right) if left < right else (right, left)


def candidate_pairs(
    records: list[PhotoRecord],
    token: CancellationToken | None = None,
    max_capture_gap_seconds: int = DEFAULT_MAX_CAPTURE_GAP_SECONDS,
) -> set[tuple[int, int]]:
    pairs: set[tuple[int, int]] = set()
    if token is not None:
        token.check()

    capture_timestamps = [
        record.captured_at.timestamp() if record.captured_at is not None else None
        for record in records
    ]
    timed_records = sorted(
        (
            (captured_at, index)
            for index, captured_at in enumerate(capture_timestamps)
            if captured_at is not None
        ),
        key=lambda value: value[0],
    )
    sequences = [_sequence_parts(record) for record in records]
    for position, (captured_at, index) in enumerate(timed_records):
        if token is not None:
            token.check()
        neighbors = 0
        search_end = min(
            len(timed_records),
            position + 1 + MAX_CAPTURE_NEIGHBORS * 4,
        )
        for next_time, next_index in timed_records[position + 1 : search_end]:
            if next_time - captured_at > max_capture_gap_seconds:
                break
            if neighbors >= MAX_CAPTURE_NEIGHBORS:
                break
            left_sequence = sequences[index]
            right_sequence = sequences[next_index]
            if (
                left_sequence is not None
                and right_sequence is not None
                and left_sequence[:2] == right_sequence[:2]
                and abs(left_sequence[2] - right_sequence[2]) > 50
            ):
                continue
            pairs.add(_pair(index, next_index))
            neighbors += 1

    sequence_groups: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for index, sequence in enumerate(sequences):
        if sequence is not None:
            prefix, suffix, number = sequence
            sequence_groups[(prefix, suffix)].append((number, index))

    for values in sequence_groups.values():
        if token is not None:
            token.check()
        values.sort()
        numbers = [number for number, _index in values]
        for number, index in values:
            start = bisect_left(numbers, number - SEQUENCE_WINDOW)
            end = bisect_right(numbers, number + SEQUENCE_WINDOW)
            for _neighbor_number, neighbor_index in values[start:end]:
                if neighbor_index != index:
                    left_time = capture_timestamps[index]
                    right_time = capture_timestamps[neighbor_index]
                    if (
                        left_time is not None
                        and right_time is not None
                        and abs(left_time - right_time) > max_capture_gap_seconds
                    ):
                        continue
                    pairs.add(_pair(index, neighbor_index))
    return pairs


def _raw_exposure_value(path: Path) -> float | None:
    try:
        with rawpy.imread(str(path)) as raw:
            metadata = getattr(raw, "other", None)
            if metadata is None:
                metadata = getattr(raw, "metadata", None)
            if metadata is None:
                return None
            iso_speed = float(getattr(metadata, "iso_speed", 0))
            shutter_speed = float(
                getattr(
                    metadata,
                    "shutter_speed",
                    getattr(metadata, "shutter", 0),
                )
            )
            aperture = float(getattr(metadata, "aperture", 0))
    except (OSError, ValueError, RuntimeError, TypeError, rawpy.LibRawError):
        return None
    if (
        not math.isfinite(iso_speed)
        or not math.isfinite(shutter_speed)
        or not math.isfinite(aperture)
        or iso_speed <= 0
        or shutter_speed <= 0
        or aperture <= 0
    ):
        return None
    return math.log2(iso_speed * shutter_speed / (aperture**2))


def _fingerprint(record: PhotoRecord) -> str:
    exposure_value = (
        _raw_exposure_value(record.path)
        if record.path.suffix.lower() in RAW_EXTENSIONS
        else None
    )
    preview = create_preview(record.path, FINGERPRINT_EDGE)
    with Image.open(preview) as source:
        image = source.convert("RGB").resize((9, 8), Image.Resampling.LANCZOS)
        pixel_bytes = image.tobytes()
        pixels = list(zip(pixel_bytes[0::3], pixel_bytes[1::3], pixel_bytes[2::3]))

    grayscale = [
        (red * 299 + green * 587 + blue * 114) // 1000 for red, green, blue in pixels
    ]
    difference_hash = 0
    for row in range(8):
        for column in range(8):
            left = grayscale[row * 9 + column]
            right = grayscale[row * 9 + column + 1]
            difference_hash = (difference_hash << 1) | int(left > right)

    means = tuple(
        sum(pixel[channel] for pixel in pixels) // len(pixels) for channel in range(3)
    )
    exposure_text = f"{exposure_value:.6f}" if exposure_value is not None else "-"
    return f"{difference_hash:016x}:{means[0]},{means[1]},{means[2]}:{exposure_text}"


def _decode_fingerprint(
    value: str,
) -> tuple[int, tuple[int, int, int], float | None]:
    parts = value.split(":")
    if len(parts) not in {2, 3}:
        raise ValueError("无效的照片相似度指纹。")
    encoded_hash, encoded_means = parts[:2]
    red, green, blue = (int(channel) for channel in encoded_means.split(","))
    exposure_value = float(parts[2]) if len(parts) == 3 and parts[2] != "-" else None
    return int(encoded_hash, 16), (red, green, blue), exposure_value


def _is_visually_similar(
    left: str,
    right: str,
    similarity_threshold: int = DEFAULT_SIMILARITY_THRESHOLD,
) -> bool:
    left_hash, left_means, _left_exposure = _decode_fingerprint(left)
    right_hash, right_means, _right_exposure = _decode_fingerprint(right)
    hash_distance = (left_hash ^ right_hash).bit_count()
    color_distance = (
        sum(
            (left_channel - right_channel) ** 2
            for left_channel, right_channel in zip(left_means, right_means)
        )
        ** 0.5
    )
    similarity_score = (64 - hash_distance) * 100 / 64
    return (
        similarity_score >= similarity_threshold
        and color_distance <= COLOR_DISTANCE_LIMIT
    )


def _is_bracketed_raw_pair(
    left: PhotoRecord,
    right: PhotoRecord,
    left_fingerprint: str,
    right_fingerprint: str,
) -> bool:
    if (
        left.path.suffix.lower() not in RAW_EXTENSIONS
        or right.path.suffix.lower() not in RAW_EXTENSIONS
    ):
        return False
    _left_hash, _left_color, left_exposure = _decode_fingerprint(left_fingerprint)
    _right_hash, _right_color, right_exposure = _decode_fingerprint(right_fingerprint)
    return (
        left_exposure is not None
        and right_exposure is not None
        and abs(left_exposure - right_exposure) >= BRACKET_EV_DIFFERENCE
    )


def _record_sort_key(record: PhotoRecord) -> tuple[float, str]:
    return (
        record.captured_at.timestamp() if record.captured_at else float("inf"),
        record.path.name.casefold(),
    )


def analyze_similar_photos(
    records: list[PhotoRecord],
    cached_fingerprints: Mapping[Path, str] | None = None,
    progress: Callable[[int, int], None] | None = None,
    token: CancellationToken | None = None,
    similarity_threshold: int = DEFAULT_SIMILARITY_THRESHOLD,
    max_capture_gap_seconds: int = DEFAULT_MAX_CAPTURE_GAP_SECONDS,
) -> SimilarityResult:
    if not 0 <= similarity_threshold <= 100:
        raise ValueError("相似度阈值必须在 0 到 100 之间。")
    if max_capture_gap_seconds < 0:
        raise ValueError("最大拍摄时间间隔不能小于 0 秒。")
    pairs = candidate_pairs(
        records,
        token=token,
        max_capture_gap_seconds=max_capture_gap_seconds,
    )
    candidate_indices = sorted({index for pair in pairs for index in pair})
    cached = {
        str(path).casefold(): fingerprint
        for path, fingerprint in (cached_fingerprints or {}).items()
    }
    fingerprints: dict[Path, str] = {}
    failed_count = 0
    total = len(candidate_indices)

    for completed, index in enumerate(candidate_indices, start=1):
        if token is not None:
            token.check()
        record = records[index]
        fingerprint = cached.get(str(record.path).casefold())
        if (
            fingerprint is not None
            and record.path.suffix.lower() in RAW_EXTENSIONS
            and fingerprint.count(":") < 2
        ):
            fingerprint = None
        if fingerprint is None:
            try:
                fingerprint = _fingerprint(record)
            except (
                OSError,
                ValueError,
                RuntimeError,
                TypeError,
                rawpy.LibRawError,
                Image.DecompressionBombError,
            ):
                failed_count += 1
        if fingerprint is not None:
            fingerprints[record.path] = fingerprint
        if progress is not None:
            progress(completed, total)

    matching_pairs: list[tuple[int, int]] = []
    for left, right in sorted(pairs):
        if token is not None:
            token.check()
        left_fingerprint = fingerprints.get(records[left].path)
        right_fingerprint = fingerprints.get(records[right].path)
        if (
            left_fingerprint is not None
            and right_fingerprint is not None
            and not _is_bracketed_raw_pair(
                records[left],
                records[right],
                left_fingerprint,
                right_fingerprint,
            )
            and _is_visually_similar(
                left_fingerprint,
                right_fingerprint,
                similarity_threshold,
            )
        ):
            matching_pairs.append((left, right))

    capture_timestamps = [
        record.captured_at.timestamp() if record.captured_at is not None else None
        for record in records
    ]
    parents = list(range(len(records)))
    component_sizes = [1] * len(records)
    minimum_times = capture_timestamps.copy()
    maximum_times = capture_timestamps.copy()

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    accepted_pairs: list[tuple[int, int]] = []
    for left, right in matching_pairs:
        left_root = find(left)
        right_root = find(right)
        if left_root == right_root:
            accepted_pairs.append((left, right))
            continue
        known_times = [
            value
            for value in (
                minimum_times[left_root],
                maximum_times[left_root],
                minimum_times[right_root],
                maximum_times[right_root],
            )
            if value is not None
        ]
        if (
            known_times
            and max(known_times) - min(known_times) > max_capture_gap_seconds
        ):
            continue
        if component_sizes[left_root] < component_sizes[right_root]:
            left_root, right_root = right_root, left_root
        parents[right_root] = left_root
        component_sizes[left_root] += component_sizes[right_root]
        minimum_times[left_root] = min(known_times) if known_times else None
        maximum_times[left_root] = max(known_times) if known_times else None
        accepted_pairs.append((left, right))

    components: dict[int, set[int]] = defaultdict(set)
    for left, right in accepted_pairs:
        root = find(left)
        components[root].update((left, right))

    groups = [
        SimilarPhotoGroup(
            tuple(
                sorted(
                    (records[index] for index in members),
                    key=_record_sort_key,
                )
            )
        )
        for members in components.values()
        if len(members) > 1
    ]

    groups.sort(key=lambda group: _record_sort_key(group.records[0]))
    return SimilarityResult(
        groups=tuple(groups),
        fingerprints=fingerprints,
        failed_count=failed_count,
        compared_count=total,
    )
