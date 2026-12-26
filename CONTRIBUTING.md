# 贡献指南

本文说明“万智牌白龙助手”的开发、验证和发布流程。简洁使用教程与模型推荐见 [README](README.md)。

## 本地验证

安装 uv 后在仓库根目录运行以下命令。默认测试使用合成事件，部分卡牌测试在缺少游戏卡库时自动跳过。

```powershell
uv sync --locked
uvx ruff@0.17.8 check
uvx ruff@0.17.8 format --check
uv run --locked python -X utf8 -m unittest discover -s tests -v
uv run --locked python -X utf8 scripts/check_mcp.py
```

在 Windows 上，运行中的 MCP 启动器可能被锁定。可使用 `uv run --isolated --locked python -X utf8 -m unittest discover -s tests` 在临时环境执行测试。

本机安装了对应版本的 MTGA 卡库且能访问 17Lands 时，可启用额外集成测试。测试数据依赖 TRK 系列的可用性。

```powershell
$env:MTGA_INTEGRATION = "1"
try {
    uv run --isolated --locked python -X utf8 -m unittest discover -s tests -v
} finally {
    Remove-Item Env:MTGA_INTEGRATION
}
```

## 代码结构

- `log_parser.py`、`state_store.py` 和 `draft_store.py` 负责增量日志、对局与轮抓恢复。
- `engine/combat.py` 和 `live_combat.py` 负责战斗模拟与 GRE 约束，`formatter.py` 输出快照。
- `mcp_server.py` 注册工具并管理运行状态。`instructions.py` 保存初始化说明，`overlay.py` 管理桌宠消息、偏好和本机通信。
- `overlay_ui.py` 使用 Qt 提供透明对话窗、历史记录及外观设置。`pet_avatar.py` 用 Pillow 预采样立绘，并使用 Qt 直接绘制 Alpha 图像。界面依赖位于 `overlay` 可选项，MCP 核心不会加载 Qt。
- `obs_source.py` 提供独立的只读画面，`assets/obs/` 存放浏览器页面。`pet_states.py` 让 Qt 和 OBS 共用表情映射。不要从 HTTP 工作线程读取 Qt 控件或出队旁聊消息。
- `assets/gpt_niang/` 保存高分辨率形象图片和第三方许可。
- `card_db.py`、`seventeen_lands.py` 和 `storage.py` 负责只读查卡、统计缓存和 JSON 存档。
- `playbook.py` 管理战术笔记和通用类别覆盖统计，`rulings.py` 读取可选的本地单卡注释。新增牌张知识请使用外部文件，避免在运行代码和全局提示词中按具体牌名分支。

## 重新生成桌宠素材

从 [gpt-niang](https://github.com/suhong11300/gpt-niang) 获取源码目录。当前素材使用上游提交 `254cbd0afb267f9b755a0294185a1575909e9821` 的 MIT 美术资源。生成脚本按模型坐标合成 660×840 的 RGBA 立绘，运行时根据显示大小和屏幕缩放重新采样。

```powershell
uv run --no-project --with pillow python scripts/build_pet_assets.py --source C:/projects/gpt-niang
```

提交生成的 PNG 时同时保留 `LICENSE.txt` 和 `NOTICE.txt`，并核对站姿、表情及透明背景。上游完整动作包需要其宿主环境，本项目使用独立的轻量动画实现。

## 桌宠界面验证

安装可选依赖后运行界面回归测试。测试使用离屏渲染，不会打开测试窗口，覆盖 Alpha 边缘、精确设置、角色固定位置、长对白、长旁聊、输入草稿与选区、阅读位置、突发消息，以及拖动与刷新同时发生的情况。

```powershell
uv sync --extra overlay --locked
uv run --no-sync python -X utf8 -m unittest discover -s tests -p test_overlay_ui.py -v
```

实际桌面验收还需检查深色和浅色背景、50%～200% 缩放、显示器缩放、右键展开或收起、中文旁聊，以及新建议是否自动展开。

## 提交前

为修复添加使用合成事件的回归测试。用临时目录或 `persist_path=None` 隔离存档。报告问题时请给出操作步骤、期望结果、实际结果和版本。请隐去账号、玩家名、路径、牌表与私人消息，不要上传完整日志、数据库或访问令牌。

## 发布前检查

1. 核对 `pyproject.toml` 与 `src/mtga_coach/__init__.py` 的版本，检查许可和第三方内容的分发条件。
2. 执行 `uv lock --check`、静态检查、测试和 `uv build`。用 `uv run --no-project python scripts/check_dist.py` 核对归档。默认检查 `dist/` 中唯一的一对源码包和 wheel。
3. 从 wheel 安装进全新环境，运行 `scripts/check_mcp.py`，确认工具、提示词和中文输出。
4. 发布前检查 `git status --short --untracked-files=all`。请勿附上本地缓存、游戏资源和玩家对局数据。公开发布和创建版本标签需要维护者明确决定。
