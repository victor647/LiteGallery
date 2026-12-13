# AGENTS.md

本文件约束在本仓库中工作的自动化 Agent（包括并行运行的多个 Agent）。

## 测试用例：非必要不新增

- **默认不新增测试用例。** 开始前先检查 `tests/<模块>/` 中是否已有覆盖；优先修改、合并或参数化已有用例。
- 只有以下情况可以新增：
  - 新功能或新公开行为；
  - 修复回归缺陷时现有用例无法表达该场景；
  - 现有用例的断言完全无法覆盖的关键边界。
- 一个行为只保留一个用例，不要为等价场景、内部实现细节或提高覆盖率数字堆叠用例。
- 测试按功能模块分目录，每个模块不超过 50 个用例，结构见 `tests/README.md`。
- 新测试必须放进对应模块目录，不要新增根级 `test_*.py` 单文件。
- 不要修改、删除或重命名与当前任务无关的测试；不要覆盖其他 Agent 正在进行的测试改动。

## 任务完成时的验证：只跑最相关的测试，最多 20 个

- 任务收尾时只运行与改动**相关度最高**的测试，**总数控制在 20 个以内**。
- 优先按文件或用例节点精确选择，例如：

  ```powershell
  & .\.venv\Scripts\python.exe -m pytest tests/video/test_video_format.py -q
  & .\.venv\Scripts\python.exe -m pytest "tests/video_editor/test_video_editor.py::test_export_batch_exports_persists_and_emits" -q
  ```

- 相关用例超过 20 个时，只挑最直接受影响的 20 个；不要为了“跑全”而执行整个 `tests/`。
- 全量 `pytest` 只在以下情况执行：用户明确要求、发布前检查、或 CI 任务。
- 纯文档或配置改动可以不跑测试；修改测试辅助代码时，至少跑该模块的代表性用例。
- 测试失败必须先修复再结束，不要用跳过或放宽断言来掩盖失败。
- 提交前对测试代码运行 `ruff check tests`。

## 运行环境

- Windows PowerShell；解释器为 `.venv\Scripts\python.exe`。
- Qt 测试统一使用 `QT_QPA_PLATFORM=offscreen`，由 `tests/conftest.py` 在导入 PySide6 前设置。
- 依赖 ffmpeg 的用例在缺少 ffmpeg 或当前后端无法解码时会自动跳过，不要把它们改成失败。
