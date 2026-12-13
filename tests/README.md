# 测试结构

测试按功能模块分目录组织，每个模块的用例数控制在 50 个以内。
共享的 Qt 配置和 `app` fixture 位于 `tests/conftest.py`。

| 模块 | 目录 | 用例数 | 覆盖范围 |
| --- | --- | ---: | --- |
| 目录与索引 | `tests/catalog/` | 14 | 文件夹扫描、统计缓存、SQLite 目录、评分/标签、视频元数据与片段 |
| 媒体分析 | `tests/media/` | 12 | 相似照片分组、曝光/直方图、JPEG 导出、Lightroom 桥接 |
| 界面 | `tests/ui/` | 38 | 画廊卡片/筛选/排序、预览与缩放、对话框、文件树、提示音、照片编辑器 |
| 视频基础 | `tests/video/` | 26 | ffmpeg 信息解析、时间码、导出参数与命令、缩略图/抽帧/片段导出 |
| 视频播放 | `tests/video_player/` | 15 | 播放器状态、跳转/逐帧、倍速、悬浮预览、片段滑块 |
| 视频剪辑 | `tests/video_editor/` | 37 | 片段标记/编辑/保存、导出批处理、删除策略、设置与提示音 |

合计 142 个用例（2026-12-13）。

新增用例前请先读仓库根目录的 `AGENTS.md`：非必要不新增；每个模块不超过
50 个；任务收尾只跑最相关的测试且不超过 20 个。

## 运行

```powershell
# 全部测试
& $python -m pytest -q

# 只跑某个模块
& $python -m pytest tests/video -q

# 只跑某个文件
& $python -m pytest tests/video/test_video_format.py -q
```

Qt 测试统一使用 `QT_QPA_PLATFORM=offscreen`，由 `tests/conftest.py` 在导入
PySide6 之前设置。依赖 ffmpeg 的用例在缺少 ffmpeg 或当前后端无法解码时会
自动跳过，而不是失败。
