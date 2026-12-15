# Bridge 直接接口源码审计

2026-12-14。以 `a555ac8` 为基线，检查本轮新增的 12 个 MCP 接口、作业调度与终端展示。审计依据为本次需求、[个人科研版架构](bridge-simplification.md)和[接口说明](direct-tools.md)。检查范围包括源码、临时项目集成测试和本机 systemd 用户作业，未改动线上服务。

**升级后最重要的变化**是默认 `full` 模式下，持有有效连接凭据的客户端可以在已有目录发起本机 Codex 命令。即使 Bridge 文件授权为空，命令仍可能读写文件或访问网络。旧项目名单不再限制命令。需要保留委托并关闭直接命令时，使用 `tool_profile = "delegate"`。需要关闭两者时，使用 `enable_codex_tasks = false`。

## 仓库约定与维护性

| 原实现的问题 | 修复和检查位置 |
| --- | --- |
| 直接命令使用临时 HOME、独立权限配置和强制断网，偏离本机 Codex 项目设置。 | [进程启动](../src/codex_chatgpt_bridge/project_command.py)沿用原目录和服务环境。直接作业省略权限覆盖，委托作业保留原回合确认的配置。 |
| 监控查询要求作业有父任务，导致直接作业占用名额却不显示。 | [只读监控](../src/codex_chatgpt_bridge/monitor.py)合并两类作业，按实际作业数计数。[终端](../terminal/console.go)独立显示无父任务的作业，不虚构 Codex 会话。 |
| 两种作业重复校验命令，摘要规则不同。 | [作业服务](../src/codex_chatgpt_bridge/project_jobs.py)共用参数、摘要、键和时限校验。 |
| 同步和后台提交逐层传递多项位置参数。 | [提交入口](../src/codex_chatgpt_bridge/direct_commands.py)复用 MCP 的两个命令输入模型。 |

## 接口行为与验证

| 接口 | 检查结果 |
| --- | --- |
| `command_run` | 去掉单独启用条件。修复同键并发重试提前返回，以及无尾换行的输出被追加换行的问题。验证原生只读和可写范围、项目外测试文件、非零退出码、超时和日志脱敏。 |
| `command_start` | 不要求文件授权。验证同键只启动一次、不同参数冲突、父子目录互斥、取消及 systemd 独立执行。 |
| `command_stdin` | 输入限于仍在运行且输入通道就绪的交互式直接作业。验证中文输入、EOF、结束后拒绝继续写入。管道不提供 PTY，发送未确认时应先检查日志。 |
| `project_job_list` | 验证分页、活动过滤、直接作业无父任务、全局关闭后的访问限制，以及旧数据库的回执迁移。 |
| `list_directory`、`file_stat`、`artifact_list` | 按文件读取策略过滤条目。验证分页、元数据、文件名模式、拒读目录和链接。目录枚举跳过不能编码为 UTF-8 的文件名，避免整页 JSON 失败。 |
| `apply_patch` | 修复读取 CRLF 文件后无法按原文匹配的情况，拒绝写入 NUL。验证多处匹配、未命中和多硬链接均拒绝写入。 |
| `git_status`、`git_diff` | 测试暂存、未暂存、未跟踪文件及路径过滤。文件替换为同名目录时，Git 可能连同子路径返回差异。现在从同一次 Git 调用核对实际路径，出现额外路径就拒绝返回该批差异。 |
| `system_status`、`gpu_status` | 检查本机系统资源返回值。用模拟的 NVIDIA 查询结果和找不到工具两种场景验证 GPU 接口，未验收实际显卡指标。 |

## 验证范围与限制

最终回归中，Python 179 项通过、3 项跳过。跳过项涉及真实模型委托、双角色实验及原生自动审核。Go 终端测试、Ruff 和格式检查均通过。HTTP 测试验证未认证调用返回 401，已认证的 Bearer 请求和连接器请求在无文件授权时可按同一键取得同一次执行结果。

- [命令测试](../tests/test_direct_commands.py)、[本机工具测试](../tests/test_local_tools.py)、[终端测试](../terminal/console_test.go)覆盖本次修改。完整 Python 回归使用 `BRIDGE_TEST_SYSTEMD=1 .venv/bin/pytest -q -rs`，终端在 `terminal/` 下执行 `go test ./...`。
- 直接调用走 Codex App Server 的 `command/exec`。文件和网络限制由本机 Codex、管理员配置和服务账号决定。命令没有独立的模型或人工审批回合，未借用其他任务的临时批准。未使用真实模型发起委托或自动审核。
- 直接命令和委托作业共用本机 SQLite 作业库，参数会持久化。日志脱敏无法识别所有秘密。应把连接凭据、作业库和可访问的数据纳入同一个服务账号的权限管理。
