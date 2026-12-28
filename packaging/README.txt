Coding Agent v1.3.2 Windows 便携版
==================================

启动方式
--------
双击 “Coding Agent.exe”。

首次启动
--------
首次启动会自动打开设置窗口。请填写：

1. LLM API Key（默认使用 DeepSeek）
2. Embedding API Key（默认使用 DashScope 文本向量模型）
3. 工作区目录（可使用默认目录）

API Key 不会写入安装包，只保存在当前用户的应用程序数据目录中。

数据位置
--------
Electron 用户数据目录，通常位于：

%APPDATA%\Coding Agent

其中包含：

- .env              配置和 API Key
- data\              业务 SQLite 数据库与独立 Checkpoint 数据库
- workspace\         默认代码工作区
- logs\backend.log   后端运行日志
- logs\agent-events.jsonl  结构化工具、审批和指标事件

内置运行时
----------
安装包包含 Python 和 Git Bash，不要求目标电脑预装 Python 或 Git。

任务计划与审批
--------------
- Agent 会先创建 todo_list，并按依赖关系推进。
- 文件修改、测试和构建统一通过持久 Git Bash 执行。
- 会话使用独立 worktree；任务完成后自动同步无冲突文件到原工作区，也可点击“同步到工作区”。
- 可在 Settings 切换执行权限模式：严格审批、工作区信任或全部自动。
- 严格模式对高风险操作逐条审批；工作区信任模式会自动批准工作区内的测试、构建和脚本执行。
- 提权、磁盘和系统关机等命令始终拒绝。

桌面快捷方式
------------
右键 “Install-Coding-Agent.ps1”，选择“使用 PowerShell 运行”，
即可在桌面创建 Coding Agent 快捷方式。

注意事项
--------
- Windows SmartScreen 可能提示“未知发布者”，这是因为便携版没有购买代码签名证书。
- 本应用是便携版，请保留整个文件夹，不要只移动 exe 文件。
