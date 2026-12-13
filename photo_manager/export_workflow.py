from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from PySide6.QtWidgets import QMessageBox

from .cancellation import CancellationToken, OperationCancelled
from .converter import RAW_EXTENSIONS, export_to_jpeg, image_dimensions
from .exposure import analyze_exposure
from .models import ExportPreset, PhotoRecord, RatingExportLimit
from .workers import Worker


@dataclass(frozen=True)
class ExportPlan:
    record: PhotoRecord
    source: Path
    destination: Path
    preset: ExportPreset
    max_edge: int | None
    max_bytes: int | None
    recycle_source: bool


@dataclass
class ExportBatch:
    plans: list[ExportPlan]
    token: CancellationToken
    total: int
    skipped: list[tuple[str, str]]
    completed: int = 0
    exported: int = 0
    blocked: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


def _describe_limits(max_edge: int | None, max_bytes: int | None) -> str:
    parts: list[str] = []
    if max_edge is not None:
        parts.append(f"长边 {max_edge} 像素")
    if max_bytes is not None:
        parts.append(f"文件不超过 {max_bytes / (1024 * 1024):.1f} MB")
    return "、".join(parts) if parts else "原始尺寸和画质"


class ExportWorkflowMixin:
    def export_selected(self, zone: str | None = None) -> None:
        if getattr(self, "_export_batch", None) is not None:
            self.status.setText("已有导出任务正在进行，请等待完成。")
            return
        records = self.selected_records(zone)
        if not records:
            self.status.setText("请先选择照片。")
            return
        plans: list[ExportPlan] = []
        skipped: list[tuple[str, str]] = []
        for record in records:
            plan, reason = self._build_export_plan(record)
            if plan is None:
                skipped.append((record.path.name, reason or "无法导出"))
            else:
                plans.append(plan)
        if not plans:
            self._show_skipped_exports(skipped)
            return

        recycle_count = sum(plan.recycle_source for plan in plans)
        if len(plans) == 1:
            plan = plans[0]
            prompt = (
                f"{plan.record.path.name}\n"
                f"将按 {_describe_limits(plan.max_edge, plan.max_bytes)} 导出 JPG："
                f"{plan.destination.name}"
            )
            if plan.recycle_source:
                prompt += "\n\n导出验证成功后，原始 RAW/JPG 将移入回收站。"
            if skipped:
                prompt += f"\n\n另有 {len(skipped)} 张照片不符合导出条件，将跳过。"
            prompt += "\n\n继续？"
            title = "导出照片"
        else:
            prompt = (
                f"将按各评分档的尺寸/大小限制顺序导出选中的 "
                f"{len(plans)} 张照片。"
            )
            if recycle_count:
                prompt += (
                    f"\n\n其中 {recycle_count} 张评分低于 5 分的照片"
                    "会在 JPG 验证成功后回收原件。"
                )
            if skipped:
                prompt += f"\n\n{len(skipped)} 张照片不符合导出条件，将跳过。"
            prompt += "\n\n继续？"
            title = "批量导出照片"
        if (
            QMessageBox.question(self, title, prompt)
            != QMessageBox.StandardButton.Yes
        ):
            return

        self._export_batch = ExportBatch(
            plans=plans,
            token=self.background_token,
            total=len(plans),
            skipped=skipped,
        )
        self._start_next_export()

    def _build_export_plan(
        self,
        record: PhotoRecord,
    ) -> tuple[ExportPlan | None, str | None]:
        if record.is_video:
            return None, "视频请用“提取精彩片段”导出。"
        if self.is_busy(record.path):
            return None, "照片正在处理。"
        if record.rating not in range(1, 6):
            return None, "尚未评分。"
        if record.collection_state == "pending_delete":
            return None, "照片在待删除区，请先恢复。"
        if (
            record.collection_state == "pending_processing"
            and (
                record.rendered_path is None
                or not record.rendered_path.is_file()
            )
        ):
            return None, "尚未取得 Lightroom 编辑版。"
        source = (
            record.rendered_path
            if record.rendered_path and record.rendered_path.is_file()
            else record.path
        )
        if record.rating < 5 and record.lr_sync_state in {
            "pending_import",
            "pending_remove",
            "error",
        }:
            return None, "Lightroom Catalog 同步尚未完成。"

        limits = self.catalog.rating_export_limits()
        limit = limits.get(record.rating, RatingExportLimit())
        max_edge = limit.max_edge
        max_bytes = limit.max_bytes
        quality = int(self.settings.value("jpeg_quality", 85))
        preset = ExportPreset(
            f"{record.rating} 分",
            max_edge,
            quality,
            max_bytes,
        )
        edited = record.edit is not None and not record.edit.is_identity
        uses_render = source != record.path
        dimensions: tuple[int, int] | None = None
        if (
            not uses_render
            and not edited
            and record.extension in {".jpg", ".jpeg"}
        ):
            try:
                dimensions = image_dimensions(record.path, record.edit)
            except OSError as error:
                return None, f"无法读取 JPG 尺寸：{error}"
            if max_edge is None and max_bytes is None:
                return None, "这张 JPG 已是原始尺寸，无需重复导出。"
            edge_ok = max_edge is None or max(dimensions) <= max_edge
            size_ok = max_bytes is None or record.size_bytes <= max_bytes
            if edge_ok and size_ok:
                return None, "这张 JPG 已符合该评分档的尺寸和大小限制。"

        destination = record.path.with_name(
            f"{record.path.stem}_score{record.rating}.jpg"
        )
        if destination.exists():
            return None, f"目标文件已存在：{destination.name}"
        resized_jpg = (
            dimensions is not None
            and max_edge is not None
            and max(dimensions) > max_edge
        )
        recompressed_jpg = (
            dimensions is not None
            and max_bytes is not None
            and record.size_bytes > max_bytes
        )
        recycle_source = record.rating < 5 and (
            record.extension in RAW_EXTENSIONS
            or (
                record.extension in {".jpg", ".jpeg"}
                and (resized_jpg or recompressed_jpg)
            )
        )
        if edited:
            # The non-destructive recipe lives in the catalog; keep the
            # original so the photo can still be re-edited after export.
            recycle_source = False
        return (
            ExportPlan(
                record=record,
                source=source,
                destination=destination,
                preset=preset,
                max_edge=max_edge,
                max_bytes=max_bytes,
                recycle_source=recycle_source,
            ),
            None,
        )

    def _show_skipped_exports(
        self,
        skipped: list[tuple[str, str]],
    ) -> None:
        details = "\n".join(
            f"• {name}：{reason}" for name, reason in skipped[:8]
        )
        if len(skipped) > 8:
            details += f"\n……另有 {len(skipped) - 8} 张"
        QMessageBox.information(self, "无法导出", details)

    def _start_next_export(self) -> None:
        batch = getattr(self, "_export_batch", None)
        if batch is None:
            return
        if (
            batch.token is not self.background_token
            or batch.token.is_cancelled
        ):
            self._export_batch = None
            return

        plan: ExportPlan | None = None
        while batch.plans:
            candidate = batch.plans.pop(0)
            current = self.catalog.photo(candidate.record.path)
            if (
                current is None
                or current.rating != candidate.record.rating
                or current.collection_state == "pending_delete"
            ):
                batch.completed += 1
                batch.failed += 1
                batch.errors.append(
                    f"{candidate.record.path.name}：状态已变化，未导出。"
                )
                continue
            plan = replace(candidate, record=current)
            break
        if plan is None:
            self._finish_export_batch()
            return

        if plan.record.rating == 4:
            self.busy_paths.add(self.path_key(plan.record.path))
            self.status.setText(
                f"正在检查曝光直方图 "
                f"{batch.completed + 1}/{batch.total}：{plan.record.path.name}"
            )
            token = batch.token

            def analyze() -> object:
                token.check()
                result = analyze_exposure(plan.source)
                token.check()
                return result

            worker = Worker(analyze)
            worker.signals.finished.connect(
                lambda result, plan=plan, token=token: (
                    self._batch_exposure_checked(plan, result, token)
                )
            )
            worker.signals.failed.connect(
                lambda message, plan=plan, token=token: (
                    self._batch_export_failed(plan, message, token)
                )
            )
            worker.signals.cancelled.connect(
                lambda plan=plan, token=token: self._batch_export_cancelled(
                    plan,
                    token,
                )
            )
            self.start_background_worker(worker)
            return
        self._start_plan_export(plan, batch.token)

    def _batch_exposure_checked(
        self,
        plan: ExportPlan,
        check,
        token: CancellationToken,
    ) -> None:
        batch = getattr(self, "_export_batch", None)
        key = self.path_key(plan.record.path)
        if (
            batch is None
            or batch.token is not token
            or token is not self.background_token
            or token.is_cancelled
        ):
            self.busy_paths.discard(key)
            return
        current = self.catalog.photo(plan.record.path)
        if (
            current is None
            or current.rating != plan.record.rating
            or current.collection_state == "pending_delete"
        ):
            self.busy_paths.discard(key)
            batch.completed += 1
            batch.failed += 1
            batch.errors.append(
                f"{plan.record.path.name}：曝光检查期间状态发生变化。"
            )
            self._start_next_export()
            return
        if check.issue:
            self.busy_paths.discard(key)
            self.catalog.set_collection_state(
                plan.record.path,
                "pending_processing",
            )
            self.catalog.set_exposure_issue(plan.record.path, check.issue)
            batch.completed += 1
            batch.blocked += 1
            self._start_next_export()
            return
        self.catalog.set_exposure_issue(plan.record.path, None)
        self._start_plan_export(
            replace(plan, record=replace(current, exposure_issue=None)),
            token,
        )

    def _start_plan_export(
        self,
        plan: ExportPlan,
        token: CancellationToken,
    ) -> None:
        batch = getattr(self, "_export_batch", None)
        key = self.path_key(plan.record.path)
        if (
            batch is None
            or batch.token is not token
            or token is not self.background_token
            or token.is_cancelled
        ):
            self.busy_paths.discard(key)
            self._export_batch = None
            return
        exiftool = str(self.settings.value("exiftool_path", "")).strip() or None
        self.busy_paths.add(key)
        self.status.setText(
            f"正在导出 {batch.completed + 1}/{batch.total}："
            f"{plan.record.path.name}"
        )

        def export() -> Path:
            token.check()
            try:
                output = export_to_jpeg(
                    plan.source,
                    plan.destination,
                    plan.preset,
                    exiftool,
                    metadata_source=plan.record.path,
                    edit=plan.record.edit,
                )
                token.check()
                return output
            except OperationCancelled:
                try:
                    plan.destination.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

        worker = Worker(export)
        worker.signals.finished.connect(
            lambda output, plan=plan, token=token: (
                self._batch_export_succeeded(plan, output, token)
            )
        )
        worker.signals.failed.connect(
            lambda message, plan=plan, token=token: (
                self._batch_export_failed(plan, message, token)
            )
        )
        worker.signals.cancelled.connect(
            lambda plan=plan, token=token: self._batch_export_cancelled(
                plan,
                token,
            )
        )
        self.start_background_worker(worker)

    def _apply_export_result(
        self,
        plan: ExportPlan,
        output: Path,
    ) -> None:
        current = self.catalog.photo(plan.record.path)
        if (
            current is None
            or current.rating != plan.record.rating
            or current.collection_state == "pending_delete"
        ):
            raise RuntimeError("导出期间照片状态发生变化，原件未删除。")

        output_record = self.record_for(
            output,
            plan.record.root,
            plan.record.captured_at,
            rating=plan.record.rating,
        )
        self.catalog.upsert_record(output_record)
        self._cleanup_rendered(plan.record.rendered_path)
        if plan.record.rendered_path:
            self.catalog.set_rendered_path(plan.record.path, None)

        if plan.recycle_source and current.lr_sync_state == "synced":
            self.queue_operation(
                "remove",
                plan.record.path,
                followup="trash_export",
                output_path=output,
            )
        elif plan.recycle_source:
            if plan.record.path.exists():
                from send2trash import send2trash

                send2trash(str(plan.record.path))
            self.catalog.remove_photo(plan.record.path)
        else:
            if plan.record.collection_state == "pending_processing":
                self.catalog.set_collection_state(
                    plan.record.path,
                    "retained",
                )
            self.catalog.set_exposure_issue(plan.record.path, None)

    def _batch_export_succeeded(
        self,
        plan: ExportPlan,
        output: Path,
        token: CancellationToken,
    ) -> None:
        batch = getattr(self, "_export_batch", None)
        key = self.path_key(plan.record.path)
        if (
            batch is None
            or batch.token is not token
            or token is not self.background_token
            or token.is_cancelled
        ):
            self.busy_paths.discard(key)
            return
        try:
            self._apply_export_result(plan, output)
        except Exception as error:
            batch.failed += 1
            batch.errors.append(f"{plan.record.path.name}：{error}")
        else:
            batch.exported += 1
        finally:
            batch.completed += 1
            self.busy_paths.discard(key)
        self._start_next_export()

    def _batch_export_failed(
        self,
        plan: ExportPlan,
        message: str,
        token: CancellationToken,
    ) -> None:
        batch = getattr(self, "_export_batch", None)
        key = self.path_key(plan.record.path)
        self.busy_paths.discard(key)
        if (
            batch is None
            or batch.token is not token
            or token is not self.background_token
            or token.is_cancelled
        ):
            return
        batch.failed += 1
        batch.completed += 1
        batch.errors.append(f"{plan.record.path.name}：{message}")
        self._start_next_export()

    def _batch_export_cancelled(
        self,
        plan: ExportPlan,
        token: CancellationToken,
    ) -> None:
        self.busy_paths.discard(self.path_key(plan.record.path))
        batch = getattr(self, "_export_batch", None)
        if batch is not None and batch.token is token:
            self._export_batch = None

    def _finish_export_batch(self) -> None:
        batch = getattr(self, "_export_batch", None)
        if batch is None:
            return
        self._export_batch = None
        self.reload_gallery()
        summary = (
            f"导出完成：成功 {batch.exported} 张"
            f"，待处理 {batch.blocked} 张"
            f"，失败 {batch.failed} 张"
        )
        if batch.skipped:
            summary += f"，跳过 {len(batch.skipped)} 张"
        summary += "。"
        self.status.setText(summary)
        if batch.errors:
            details = "\n".join(batch.errors[:8])
            if len(batch.errors) > 8:
                details += f"\n……另有 {len(batch.errors) - 8} 张"
            QMessageBox.warning(
                self,
                "部分照片导出失败",
                f"{summary}\n\n{details}",
            )
