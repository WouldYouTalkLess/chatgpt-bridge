# GPT Bridge 持久任务与会话

## 旧版故障证据

基线为本地提交 `f3b145e`。2026 年 11 月 25 日上海时间 15:49:09 至 15:56:21，Codex 本机索引记录了 8 个工作目录为 `/home/zhouhao/sionna_sim`、带旧委托前缀的会话。8 次声明的权限都是只读。按完整初始正文分组，有两组各 4 次。通过原生 `thread/items/list` 检查，8 个会话均含助手消息与命令事件，均未见 `fileChange` 事件。工作区是否被其他程序更改，不能仅凭此事件判断。

| 旧调用链（行号来自基线） | 可验证的行为 |
| --- | --- |
| `mcp.py:call_tool` → `gateway.py:329 codex_delegate` → `codex_session_start` 或 `codex_session_continue` | 请求协程直接等待子进程。新请求没有先查验的幂等标识。一次调用内部的启动路径只创建一次子进程。 |
| `gateway.py:618 _finish_codex_session_run` → `:672 _run_codex_command` | 从 `codex exec --json` 或 `exec resume` 收集整个 stdout，进程结束后读临时最终消息文件。到达 bridge 执行期限会 kill 直接子进程并抛错。 |
| `gateway.py:509 codex_task_run` | 另一条直接等待路径，结束后返回输出，整个过程不登记持久会话或任务。 |
| `gateway.py:640` 附近 → `codex_sessions.py:extract_codex_session_id`、`CodexSessionStore.upsert` | 从完整输出中搜索 UUID，然后生成 bridge ID，最后读改写整个 JSON 文件。提前超时或取消会跳过登记。并发覆盖及误选输出中的其他 UUID 也是代码允许的故障。 |
| `codex_session_list/status` 与 `history.py:CodexHistory` | 前两者只看 bridge JSON，历史工具直接查询 Codex App Server 的索引。本次现场没有旧 registry 文件。 |
| 旧超时设置 | `task_run` 默认 120 秒，工具 schema 上限 600 秒。持久委托默认 600 秒，schema 上限 1,200 秒。Uvicorn 的 5 秒 keep-alive 用于空闲连接。本机隧道的 30 秒启动等待用于服务就绪。旧任务没有持久请求 ID，旧 bridge 与隧道当日日志中无对应超时、断连或重放编号。 |

隔离复现通过真实旧 gateway 调用模拟 CLI。两次相同委托各设 0.25 秒执行期限，得到 2 次超时、2 个进程、0 条会话记录。代码证实了超时漏登记和重复提交会重复执行。8 个原生 ID 证实现场确实多次启动。现有证据不足以把现场的首次超时或后续重发归因给某个上游组件。对于已经送达的请求，旧 handler 没有监测 HTTP 断连，也没有捕获协程取消后清理进程组。客户端离开后进程可能继续执行，缺少关联记录时无法从 bridge 判断其结果。

## 架构图

**旧版**

```mermaid
flowchart LR
  C[ChatGPT] --> T[隧道 / HTTP MCP]
  T --> G[LocalGateway 请求协程]
  G --> P[codex exec 或 resume]
  P --> H[原生 Codex 历史]
  P -->|等到退出| G
  G -->|成功走到登记步骤| J[JSON 会话表]
  G -->|整份结果| C
```

**新版**

```mermaid
flowchart LR
  C[ChatGPT] --> M[MCP 认证 / 项目授权]
  M -->|单一事务查重并登记| D[(SQLite 会话、任务、尝试、事件、结果)]
  D -->|事务提交后返回标识| C
  D -->|按会话和项目领取| W[独立于请求的调度器]
  W --> P[每次尝试一个本机 Codex App Server]
  P -->|原生 thread ID、turn ID、公开事件| D
  P --> H[Codex 原生历史]
  C -->|查询、取消或核对| M
  M -->|分页| D
```

服务使用同一个 bridge 进程中的后台调度器。每个数据库只有一个持有本机文件锁的调度器，HTTP 可以由多个进程受理。后台任务不依赖提交请求的协程。SQLite 的 `BEGIN IMMEDIATE`、唯一约束和提交事务分别保护幂等绑定、会话映射和执行权。数据库位于配置旁的 `codex_sessions.sqlite3`，模式为 `0600`。旧 JSON 保留，首次启动会事务性迁入其会话和还能恢复的最后结果。迁入的历史记录可按原授权查看。

## 生命周期与并发

- **Bridge Session** 在提交之前或与首个任务一起建立，保存规范化的项目目录。任务结束后仍可续接。
- **Codex Session** 首次使用时通过 `thread/start` 返回原生 UUID。续接前先读取已登记 UUID 的原始 cwd，再用 `thread/resume` 连接。取到 ID 后立即持久化，随后才提交模型轮次。
- **Task** 表示一次用户意图。`accepted` 和 `queued` 两个事件在一个事务内登记。领取后进入 `starting`，收到原生轮次 ID 后标为 `running`。成功、确定失败和显式取消分别为 `succeeded`、`failed`、`cancelled`。
- **Execution Attempt** 在启动子进程前产生独立 ID，保存 PID、可得的进程身份、首次输出时间、原生轮次及结束状态。每个 Task 至多自动领取一次。相同会话串行，父子目录或同一目录内只要有写任务也会串行。原生委托统一按可能写入的任务调度。
- **Event** 有顺序游标，仅发布状态、工具类型与公开的助手输出。终端总览从事件中读取每条可见任务的最近公开进展和工具活动时间。要求人工确认的事件提供脱敏请求摘要。最终文字按字符分页。运行日志只写关联编号、时间与事件类别，幂等键和客户端 JSON-RPC ID 在日志中以摘要表示。
- **执行设置** 由本机 Codex 在登记的目录解析。Bridge 记录 Codex 返回的权限配置标识、审核策略和审核方，启动及续接时校验工作目录和原生会话标识。

## MCP 接口与兼容

| 接口 | 用法 |
| --- | --- |
| `codex_session_start(cwd, prompt?, idempotency_key?)` | 可先建空会话，也可同时排队首个任务。 |
| `codex_task_submit(bridge_session_id, prompt, idempotency_key)` | 指定会话并提交工作。保存回执中的 `task_id`。 |
| `codex_task_status(task_id)` | 返回状态、尝试 ID、原生会话及轮次 ID、开始/首次输出/结束时间。 |
| `codex_task_events(task_id, cursor?, limit?)` | 按事件增量读取。保留最后的 `next_cursor`，即使当前没有更多事件也可用它轮询。每次最多 50 个事件。 |
| `codex_task_result(task_id, cursor?, limit?)` | 未完成时立即返回状态。成功后每次最多取 16,000 字符，直到 `next_cursor=null`。 |
| `codex_task_cancel(task_id)` | 排队任务可直接取消。执行中先返回 `cancelling`，待 worker 进程组终止才报告取消。若任务抢先完成，以实际终态为准。 |
| `codex_session_continue(bridge_session_id, prompt, idempotency_key)` | 向原生上下文排队一个新任务。兼容 `latest`，新客户端应保存并使用明确 ID。 |
| `codex_session_list`、`codex_session_status` | 返回获准会话、最近任务 ID 和状态。可按已登记的原生 ID 找回 bridge 会话。 |
| `codex_session_import(cwd, codex_session_id, idempotency_key)` | 显式导入。必须有该项目的原生历史授权，验证 cwd 和分支来源。不会扫描并自动接管历史会话。 |
| `codex_task_reconcile(task_id)` | 对中断任务检查旧 worker、原生会话及精确轮次。只有能证明终态时才写入结果并释放锁。 |
| `codex_delegate`、`codex_task_run` | 旧入口仍可使用。`task` 与旧的 `prompt` 别名均可用于委托。执行接口返回回执，需通过 result 取最终文字。 |

同一身份、同一显式键、同一请求返回原标识。更改内容、项目、权限或执行期限后复用键会返回冲突。临时的 HTTP 等待参数不影响幂等判断。未传键的旧提交使用该组完整参数的持久兼容记录，有意重新执行须提供新键。重新连接后优先重发**原参数和原键**，或查询保存的任务号。不要用改写后的提示词反复创建会话。

执行时限 `execution_timeout_s` 默认 7,200 秒，最多 86,400 秒。直接文件工具和原生历史查询分别使用文件授权和历史项目列表。

## 一次完整的 ChatGPT 委托

以下是各次 MCP 调用的工具名与参数。在网页版先选择 gpt bridge。示例中的 `S`、`T1`、`T2` 替换为上一步返回的真实 ID。

```text
codex_session_start({"cwd":"/home/zhouhao/sionna_sim","idempotency_key":"channel-review-session-01"})
→ 保存 bridge_session_id 为 S

codex_task_submit({"bridge_session_id":"S","prompt":"阅读现有信道模型，说明假设与测试覆盖。","idempotency_key":"channel-review-01"})
→ 保存 task_id 为 T1

codex_task_status({"task_id":"T1"})
codex_task_events({"task_id":"T1","limit":10})
→ 用返回的 next_cursor 继续查询进度

codex_task_result({"task_id":"T1","limit":8000})
→ 成功后，若有 next_cursor，将它作为 cursor 继续读取

codex_session_continue({"bridge_session_id":"S","prompt":"基于刚才的结论，列出三个可验证的实验。","idempotency_key":"channel-review-02"})
→ 保存新 task_id 为 T2，继续使用 status、events 和 result
```

如果最初的回执丢失，原样重发 `channel-review-01` 可找回 T1。想刻意再做一次相同实验时，另取新键。ChatGPT 网页没有持续轮询的保证，之后的消息可以带上任务号继续查询。

## 崩溃、恢复与运行边界

| 中断点 | 重新启动后 |
| --- | --- |
| 已登记、尚未领取 | 继续从待执行队列领取。 |
| 已领取、尚未取得 PID 或原生 ID | 保留尝试并标记 `interrupted`，禁止自动重派。 |
| 已运行、连接或服务丢失 | 保留已有 ID、事件及项目锁。使用 `codex_task_reconcile` 检查指定原生轮次。 |
| 原生任务已结束、SQLite 尚未保存终态 | 只有精确轮次提供可核对的终态与最终消息时才恢复成功；证据不足继续保留锁。 |
| 结果已提交、HTTP 回执丢失 | 通过相同键或任务号直接读已保存的分页结果。 |

人工释放时，先检查 `codex_task_status`、事件、原生会话以及工作区改动，并确认旧进程已停止。在**本机**运行 `codex-chatgpt-bridge resolve-interrupted TASK_ID --confirm-stopped`。这将任务标记为 `abandoned`，保留未知结果并释放阻塞。不会重放该任务。PID 缺失时需要操作者核查；能够识别旧 worker 仍在运行时命令会拒绝。取消和中断不能撤销已经完成的文件修改。锁只协调使用同一数据库的 bridge worker，不能协调手动运行的 Codex、其他应用、其他安装或从其他路径访问的同一挂载。数据库应放在本机文件系统。任务与事件目前随数据库保留，由安装所有者管理其备份和生命周期。

## 部署与验证

本机使用现有 Python 3.13 虚拟环境、原有 bridge 和隧道两个用户服务。本次扩展不需要额外守护进程。部署前可在 bridge 源码目录运行开发环境下的 `pytest` 和 `ruff check src tests`。当前机器可用以下命令安装本地检出版本：

```bash
/home/zhouhao/.local/share/codex-chatgpt-bridge/venv/bin/python -m pip install --no-deps --force-reinstall /home/zhouhao/codex-chatgpt-bridge
gpt-bridge restart
gpt-bridge status
```

在 ChatGPT 网页的「设置 → 插件（或应用）→ gpt bridge」详情页点击「刷新」，确认已启用 codex_task_status、codex_task_events 和 codex_task_result。新开对话并用 @ 选择 gpt bridge，再用已有任务号查询。已发布的工作区应用由有管理权限的管理员刷新并启用新增操作。[OpenAI 自定义 MCP 使用说明](https://developers.openai.com/api/docs/guides/custom-mcp-server)

在委托的 `native_settings` 事件中可查看本机 Codex 返回的设置。诊断时可在本机按任务 ID 或尝试 ID 查询服务日志。Linux 上，任务持有项目目录的共享文件锁，与旧版挂载点清理协调。原生委托无需 Bridge 创建保护文件。

## 审核与项目外数据

Codex 按本机配置执行命令、补丁、Git、联网和工具调用。新建和续接委托默认将可审核的请求交给 Codex 自动审核。本机显式设置的 `approvals_reviewer` 和管理员要求优先，`approval_policy` 仍取自 Codex。使用 `never` 时不会发起审批。通过 `codex_task_events` 中的 `native_settings` 可以看到实际审核方，`review_started` 和 `review_completed` 记录审核过程及结果。[OpenAI 自动审核文档](https://learn.chatgpt.com/docs/sandboxing/auto-review)

普通 ChatGPT 对话的任务回执及 `codex_task_status` 可显示「实验状态」卡片。卡片打开时会刷新。需要人工确认时，卡片列出完整脱敏操作，可点击「允许一次」或「拒绝」。MCP 表单在卡片中填写 JSON 答复。卡片只处理当前委托的有效请求；本机 CLI 或另一张卡片已经作出的决定同样生效。关闭对话后没有离线推送，重新查询原任务号即可看到最新状态。

卡片分别列出委托和各个后台作业。委托完成可以与实验运行同时发生。每个作业的状态下方显示一句用途摘要，再列出 `job_id` 和作业进程启动时间（本机监督进程领取作业的时间）。缺少摘要的旧作业有日志时显示输出摘录。程序成功完成以终态和退出码为准。

`codex_task_status.pending_approvals` 和 `human_approval_required` 事件也包含请求号和脱敏摘要。对于只支持文字的客户端，可在 Bridge 主机上使用与服务相同的配置：

```bash
codex-chatgpt-bridge --config /path/to/config.toml review APPROVAL_ID
```

查看操作并决定允许一次或拒绝。答复绑定到原任务和尝试。取消、超时、原生请求撤回或服务重启后，过期请求失效。需要额外权限时，以 Codex 本次返回的审核结果为准。

在已认证的 Codex 委托中，读取项目外数据或 Conda 环境、在 `/tmp` 运行测试均沿用本机 Codex 的权限。ChatGPT 直接调用 `read_file` 和 `search_files` 则使用 Bridge 的项目 grant、可选的 `global_read`、`global_read_exclude` 和 `conda_read_prefixes`。切换原生设置时，旧 Bridge 权限会话保留其结果，重新执行需新建委托。

## 长时间实验作业

Linux 上，ChatGPT 可[直接提交命令](direct-tools.md)，通过 `project_job_list` 查询直接作业与委托作业。

Codex 回合也可使用项目作业工具提交长时间实验。独立的 systemd 用户服务调用本机 Codex App Server 的 `command/exec`，使用原项目目录和提交回合确认的权限配置。由 Codex 回合提交的后台命令为非交互式，单次前台审批只对该回合有效。需要人工放行的步骤应在前台 Codex 回合执行。作业监督进程负责日志、截止时间和退出码。主机需要提供 systemd 用户管理器。监督进程继承 Bridge 的 Codex 配置目录、程序搜索路径和临时目录。实验需要的其他自定义环境变量应在用户服务环境或实验启动命令中配置。

Worker 可以使用 `project_job_status`、`project_job_result`、`project_job_logs` 查询本会话的作业。保留 `job_id`，使用 `next_cursor` 增量读取日志，待 `ready=true` 后核对终态和退出码。

提交参数为 `argv`、`summary`、同一 Bridge 会话内稳定的 `idempotency_key`、秒数 `timeout_s` 和可选的带时区绝对截止时间 `deadline_at`。Codex 在 `summary` 中用用户的语言描述这一个作业要做什么，限 200 字。命令应在前台运行，并及时刷新标准输出。不要在参数中放密钥。相同键和执行参数始终返回同一作业及首次登记的摘要。换命令、权限或预算需要新键。截止时间取命令预算、原任务剩余时间和指定绝对截止时间中的最早值。多阶段实验可以共享一个绝对截止时间；单个协调程序内部各阶段的预算由该程序执行。每个冲突项目范围一次只运行一个作业，整套安装最多两个。

ChatGPT 提交委托后，可以从 `codex_task_status.project_job_ids` 或 `codex_task_events` 取回 ID，再直接调用以下 MCP 工具。委托回合完成只代表提交结束，实验是否完成请看作业结果。

| 工具 | 输入和用途 |
| --- | --- |
| `project_job_status` | 传 `job_id` 查询状态、开始时间、截止时间和最近输出时间 |
| `project_job_logs` | 传 `job_id` 和上次的 `next_cursor` 读取下一段。保留最近 65,536 个脱敏字符，旧记录过期会返回 `truncated=true`。进度来自程序实际输出 |
| `project_job_result` | 传 `job_id`，读取 `ready`、终态、真实退出码和最近 4,000 个输出字符 |
| `project_job_cancel` | 传 `job_id` 请求停止；轮询到终态即可核实 |

断开 ChatGPT、结束提交回合和单独重启 Bridge 都允许作业继续。截止、取消或禁用任务会停止执行。主机关机或监督进程失去后，查询会标记 `interrupted`，保留最后的日志。Bridge 不会自动重跑已经登记的作业。网页端刷新 Bridge 应用的工具列表后，在启用该应用的对话中查询。

## 为本次委托选择模型和推理强度

在 `codex_delegate`、带提示词的 `codex_session_start`、`codex_session_continue`、`codex_task_submit` 或 `codex_task_run` 中，可以分别传入 `model` 和 `reasoning_effort`。例如，要用较低推理强度运行一次简短任务：

```json
{
  "cwd": "/home/zhouhao/sionna_sim",
  "task": "只回复 OK",
  "model": "gpt-6.2-sol",
  "reasoning_effort": "low"
}
```

模型和档位须受本机 Codex 及当前账号支持。每个字段只对本次任务生效。省略的字段按任务执行时该工作目录的本机配置解析；续接时也会重新解析。仅创建空会话时，在随后提交提示词的调用中指定这两个字段。修改参数并重新提交时使用新的幂等键。

`codex_task_status` 中的 `requested_model` 和 `requested_reasoning_effort` 是调用者的请求。可以通过 `codex_task_events` 中的 `model_settings` 查看 Codex 在启动推理前确认的设置，通过 `codex_task_result` 查看是否成功。

## 用委托修改项目并复核结果

```json
{
  "cwd": "/srv/projects/my-app",
  "task": "将实验结果按参数分组保存，运行相关测试，并提交修改。",
  "expected_result": "返回变更文件、测试命令及结果、提交号。",
  "idempotency_key": "group-results-01"
}
```

将以上参数传给 `codex_delegate`。收到回执后，用 `codex_task_events` 查看进度与原生审核结果，用 `codex_task_result` 读取最终回复。需要复核差异或继续解决冲突时，用回执中的 `bridge_session_id` 续接，让 Codex 检查工作树与提交。远端操作取决于主机凭据、网络和 Codex 审核结果。

Git 在工作树中直接执行，原生索引锁和引用锁随 Git 一起生效。Bridge 串行调度范围冲突的任务和实验。旧版隔离 Git 事务保留在原位置，升级不会自动发布其候选改动。
