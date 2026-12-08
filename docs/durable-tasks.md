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

服务使用同一个 bridge 进程中的后台调度器。每个数据库只有一个持有本机文件锁的调度器，HTTP 可以由多个进程受理。后台任务不依赖提交请求的协程。SQLite 的 `BEGIN IMMEDIATE`、唯一约束和提交事务分别保护幂等绑定、会话映射和执行权。数据库位于配置旁的 `codex_sessions.sqlite3`，模式为 `0600`。旧 JSON 保留，首次启动会事务性迁入其会话和还能恢复的最后结果。旧数据没有权限记录，迁入会话的权限上限为只读。

## 生命周期与并发

- **Bridge Session** 在提交之前或与首个任务一起建立，拥有不可隐式提升的项目权限上限。任务结束后仍可续接。
- **Codex Session** 首次使用时通过 `thread/start` 返回原生 UUID。续接前先读取已登记 UUID 的原始 cwd，再用 `thread/resume` 连接。取到 ID 后立即持久化，随后才提交模型轮次。
- **Task** 表示一次用户意图。`accepted` 和 `queued` 两个事件在一个事务内登记。领取后进入 `starting`，收到原生轮次 ID 后标为 `running`。成功、确定失败和显式取消分别为 `succeeded`、`failed`、`cancelled`。
- **Execution Attempt** 在启动子进程前产生独立 ID，保存 PID、可得的进程身份、首次输出时间、原生轮次及结束状态。每个 Task 至多自动领取一次。相同会话串行，父子目录或同一目录内只要有写任务也会串行。纯只读任务最多同时运行两个。
- **Event** 有顺序游标，仅发布状态、工具类型与公开的助手输出。终端总览从事件中读取每条可见任务的最近公开进展和工具活动时间。原始工具参数、命令输出及推理内容不进入事件流。最终文字按字符分页。运行日志只写关联编号、时间与事件类别，幂等键和客户端 JSON-RPC ID 在日志中以摘要表示。
- **权限** 在登记、启动、原生轮次提交前再次检查，执行中也定期复核。每个 worker 有独立的 Codex 文件系统权限配置，按项目和 `target_paths` 提供读或写权限。可执行程序与必要系统运行时获得只读权限。续接只允许沿用或收窄范围。两个认证入口代表同一套配置的同一个本机账户。多人相互隔离需要各自的配置、认证和数据库。

## MCP 接口与兼容

| 接口 | 用法 |
| --- | --- |
| `codex_session_start(cwd, permission_level, target_paths?, prompt?, idempotency_key?)` | 可先建空会话，也可同时排队首个任务。 |
| `codex_task_submit(bridge_session_id, prompt, idempotency_key)` | 指定会话并提交工作。保存回执中的 `task_id`。 |
| `codex_task_status(task_id)` | 返回状态、尝试 ID、原生会话及轮次 ID、开始/首次输出/结束时间。 |
| `codex_task_events(task_id, cursor?, limit?)` | 按事件增量读取。保留最后的 `next_cursor`，即使当前没有更多事件也可用它轮询。每次最多 50 个事件。 |
| `codex_task_result(task_id, cursor?, limit?)` | 未完成时立即返回状态。成功后每次最多取 16,000 字符，直到 `next_cursor=null`。 |
| `codex_task_cancel(task_id)` | 排队任务可直接取消。执行中先返回 `cancelling`，待 worker 进程组终止才报告取消。若任务抢先完成，以实际终态为准。 |
| `codex_session_continue(bridge_session_id, prompt, idempotency_key)` | 向原生上下文排队一个新任务。兼容 `latest`，新客户端应保存并使用明确 ID。 |
| `codex_session_list`、`codex_session_status` | 返回获准会话、最近任务 ID 和状态。可按已登记的原生 ID 找回 bridge 会话。 |
| `codex_session_import(cwd, codex_session_id, idempotency_key)` | 显式导入。必须同时有项目执行授权与原生历史项目授权，验证 cwd 和分支来源。不会扫描并自动接管历史会话。 |
| `codex_task_reconcile(task_id)` | 对中断任务检查旧 worker、原生会话及精确轮次。只有能证明终态时才写入结果并释放锁。 |
| `codex_delegate`、`codex_task_run` | 旧入口仍可使用。`task` 与旧的 `prompt` 别名均可用于委托。执行接口返回回执，需通过 result 取最终文字。 |

同一身份、同一显式键、同一请求返回原标识。更改内容、项目、权限或执行期限后复用键会返回冲突。临时的 HTTP 等待参数不影响幂等判断。未传键的旧提交使用该组完整参数的持久兼容记录，有意重新执行须提供新键。重新连接后优先重发**原参数和原键**，或查询保存的任务号。不要用改写后的提示词反复创建会话。

托管任务支持 `read_only`、`local_file_write`、`repo_edit`、`shell_command`。后者可运行项目命令和测试。原版无沙箱及全机 GUI 参数无法约束目标路径，托管接口会拒绝此类参数。旧 `wait_timeout_s` 仍可传，提交立即返回。独立的 `execution_timeout_s` 默认 7,200 秒，最多 86,400 秒。文件工具和只读历史接口继续使用原先的授权和认证方式。

## 一次完整的 ChatGPT 委托

以下是各次 MCP 调用的工具名与参数。在网页版先选择 gpt bridge。示例中的 `S`、`T1`、`T2` 替换为上一步返回的真实 ID。

```text
codex_session_start({"cwd":"/home/zhouhao/sionna_sim","permission_level":"read_only","idempotency_key":"channel-review-session-01"})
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

Linux 上的可写任务会按照实际权限策略，动态为每个存在的可写根目录（包括项目子目录）准备缺失的受保护挂载点。`.git` 显式保护为只读，`.agents`、`.codex` 等受保护目录和文件保持拒绝访问；已有更严格的拒绝规则不会被放宽。交互任务、后台作业和短命令均管理实际作用域内的占位。正常结束或取消后，只清理自己创建且仍可安全移除的占位；并行持有同一可写根目录、路径被替换、已有内容或非空时保留。主机断电、进程被强制杀死或并行作业仍持有目录时，部分空占位可能留下。Git 审批预检仅将已验证为空的普通非挂载 `.git` 目录（Git 仍识别外层工作树）视为占位；文件指针、非空目录、符号链接、挂载点及无法验证的状态继续阻止跨嵌套仓库操作。预检不会删除历史占位。

可先查询会话列表，再用上面的只读示例验收。诊断期间可在本机用 `journalctl --user -u codex-chatgpt-bridge.service --since today` 按任务 ID、尝试 ID 或请求 ID 查时间线。只有 ASGI 服务实际观察到的断连才会记入日志，上游自己的等待期限需查对应客户端日志。

本机核对了 Codex CLI 0.166.0 的 `exec --json`、`exec resume` 和 App Server 的结构化协议。实现采用有类型的 `thread/start`、`thread/resume`、`turn/start`、`item/completed` 和 `turn/completed`。worker 确认返回的命名权限配置和工作目录后才提交轮次。该权限配置用到实验性接口，其他 Codex 版本需要验证兼容性。[OpenAI App Server 协议](https://learn.chatgpt.com/docs/app-server) · [Codex 权限配置](https://learn.chatgpt.com/docs/permissions)

### 本机验收记录

- 自动化测试使用临时配置与模拟 App Server 子进程。真实回环 HTTP 超时测试在事务提交后丢弃回执，随后并发重发八次，核对了一个实际进程、一条任务记录、可见的会话、增量事件、多页完整结果及第二轮原生续接。
- 故障注入覆盖了领取后尚未取得 PID、运行中重启、写锁保留、精确轮次核对、取消、排队与运行中撤权、跨任务游标、旧 registry 迁移、两个调度器争用以及日志与公开输出脱敏。
- 真实 Codex 0.166.0 在临时只读项目读出合成文件内容，第二项任务仅凭同一原生会话的上下文复述了该值。另以原生沙箱检查了两个临时目录，授权目录可写，相邻目录的读写均被拒绝。

## 可选的 Codex Auto-review

Linux 上，项目所有者可以在本机 Bridge 配置的对应 `[[grants]]` 段配置默认审核方式和可审核的目录。该项目需要已有 read、write、execute 授权，并使用 restricted 模式。

```toml
review_write_paths = [".git/worktrees"]
default_approval_mode = "auto_review"
```

也可在重新设置完整授权时使用 `codex-chatgpt-bridge grant /home/zhouhao/sionna_sim --write --execute --review-write-path .git/worktrees --default-approval-mode auto_review`。路径相对项目根目录，参数可以重复。普通目录需要预先存在。Git 登记目录可在第一次正式获批时创建。空列表关闭该项目的功能。

在新会话的 `codex_delegate` 或 `codex_session_start` 请求中一起传入：

```json
{
  "cwd": "/home/zhouhao/sionna_sim",
  "permission_level": "repo_edit",
  "sandbox_mode": "workspace_write",
  "target_paths": ["/home/zhouhao/sionna_sim"]
}
```

另加任务描述和稳定的幂等键。省略 `approval_mode` 时，获准项目的新 `repo_edit / workspace_write` 会话使用项目默认值。目标范围与可审核目录完全无交集时沿用 `never`。新开会话时可显式传 `"approval_mode": "never"` 关闭自动审核。未配置项目默认值时仍为 `never`。同一会话续接会沿用审批模式。已有普通会话、导入的会话以及只读任务不能升级。ChatGPT 应用刷新工具定义后才能传入新字段。

Codex CLI 0.166.0 的 App Server 在会话创建、续接及回合启动时接收 `approvalPolicy: "on-request"`、`approvalsReviewer: "auto_review"`。Bridge 在发送模型输入前核对原生回执。项目沙箱使用原有命名权限配置，Codex 的 `permissions` 和旧式 `sandbox` 不能在同一请求中同时传入。

审核回合关闭本机通用执行环境，通过两个专用项目工具工作。普通命令在当前任务的项目沙箱内运行。额外写入由官方 Reviewer 审核 MCP 调用，Bridge 核对同一原生回合中的工具调用、完整参数、审核 ID 和 agent 来源。获批后，它重新检查本机授权，只为这一条命令在另一个 Codex 命名沙箱中开放指定目录，沿用本机的任务网络设置和其余文件规则。普通命令和原始宿主 shell 都不能消费这条授权。

在主检出目录中，使用绝对的 `write_path=<cwd>/.git/worktrees` 提交以下形式的命令。目标可以是项目内新的绝对路径或嵌套相对路径。任务和本机授权须覆盖目标、登记目录，以及新分支涉及的引用。起点支持 `HEAD` 和完整的提交 SHA。

```bash
git worktree add --detach --no-checkout artifacts/worktrees/inspection HEAD
git worktree add -b codex/development artifacts/worktrees/development 2047e52db758c39142f9d64854a3e64911cb2f7c
```

`--detach` 与 `-b 新分支名` 二选一。默认检出文件。Bridge 在审核前校验参数和路径，在取得对应命令的一次性回执后重新校验。存在的目标、受保护的路径、符号链接、强制覆盖分支及越界路径均会被拒绝。

获批后，原生 Git 在临时仓库创建工作树。Bridge 比较登记文件、引用和检出内容，核对起点提交与检出索引。发布器将已验证的登记和检出目录分别准备在目标文件系统内，以排他重命名安装，在指定 `-b` 时一并创建新分支。安装失败会撤回本次已经安装的目录。

`failure_stage` 的取值为 `preflight`（命令参数、路径或权限校验）、`review`（官方审核拒绝、超时或中断）、`execution`（Git 或运行环境错误）。Git 返回非零时还记录子命令阶段、退出码和经过脱敏的错误。

在 `codex_task_events` 中用 review_id 对照 `review_started`、`review_completed` 和 `project_command`。前两项带有动作摘要哈希，可用来核对两次事件是否针对相同参数。最后一项记录命令执行结果。来源 `agent` 表示 Codex 的正式裁决，来源 `bridge` 表示本地截止、取消、故障或服务恢复时补记的未完成审核。拒绝、超时、回执不匹配都不会授予额外权限，服务重启也不会重放命令。中断期间的工作区副作用需要本机核对后再释放任务锁。

[OpenAI 关于 Auto-review 的说明](https://learn.chatgpt.com/docs/sandboxing/auto-review) · [Codex MCP 工具审批设置](https://learn.chatgpt.com/docs/extend/mcp)


## 读取项目外的 Conda 环境

本机配置的顶层 `conda_read_prefixes` 可以列出已安装 Conda 环境的绝对路径。Bridge 向 MCP 的读取、显式指定目录的搜索、以及已授权项目启动的任务开放这些环境的 `bin`、`lib`、`include`、`share`、`libexec` 和 `compiler_compat` 目录。任务可以使用环境中 Python 的绝对路径。该设置不授予写入环境、改变任务工作目录或启动新项目的权限。搜索省略目录时仍只搜索项目授权。Conda 的账号配置、环境变量状态和包缓存位于运行目录之外。新安装的默认列表为空。

## 全局读取与项目写入

在本机 TOML 顶层启用 `global_read = true` 并保留 `trust_mode = "restricted"`。MCP 的 `read_file`、指定搜索目录的 `search_files` 以及项目委托任务均可读取账号有权访问的普通文件。省略搜索目录时仍从项目开始。写入由现有项目 grant 和任务的目标路径决定，只读任务继续全程只读。该模式下，授权与信任级别只通过本机配置修改。Git 工作树的额外写入继续经过官方审核。

Bridge 和 Codex 的私有状态、常见登录凭据目录和主机控制接口受保护。可以在顶层的 `global_read_exclude` 列表加入其他私有文件或目录的绝对路径。普通文件即使名称看起来无害，也可能包含私密内容，读取时可随工具结果返回。若 Codex 安装在被屏蔽的账号目录，请将 `codex_executable` 设为该目录以外的可信 CLI 程序路径。更新配置后重启 Bridge。

在 Auto-review 会话中，普通补丁使用 `bridge_project.project_exec`，传入 `["apply_patch", "<完整的 Codex 补丁>"]`。相对路径以任务的 `cwd` 为准，也支持工作树内的绝对路径。Bridge 在与普通命令相同的权限配置下运行当前 Codex 版本的补丁程序。项目内已授权的修改无需另行申请 `write_path`。

### 项目外单次文件审核

本机配置的顶层选项 `global_file_review = true` 需要同时启用 `global_read = true` 和 `trust_mode = "restricted"`。新建的 `repo_edit / workspace_write / auto_review` 会话记录这一能力，续接时继承。旧会话维持原范围。授权项目可以使用更窄的工作树目标，普通命令的写入仍受项目 grant 与任务目标约束。

项目外使用内部工具 `bridge_project.reviewed_file_change`。每次提交一个绝对路径、操作和理由。创建和替换文件需提供实际 UTF-8 内容，每次上限为 256 KiB，同时遵守本地写入长度限制。替换或删除要求给出原文件的 SHA-256。该工具也可以创建一个目录。Codex 官方 Reviewer 审核完整参数；批准回执仅可使用一次。Bridge 在实际修改前再次核对任务、配置和文件。任务事件包含审核结果、操作类型、路径摘要和回执编号。项目目录及 Git 元数据继续使用原有接口。

私有目录的普通文档也可以提交官方审核，普通命令对这些目录仍受原有读取限制。比如可以为 `~/.codex/research/note.md` 申请创建文件（父目录须已存在）。Codex 私有目录的顶层接受 txt、md、csv、tsv、rst 文件，自建数据子目录也可存放 JSON 等 UTF-8 文件。其他受保护的账号存储可审核顶层普通文档或 `notes/` 中的数据文件。凭据、Codex 控制文件、Bridge 运行环境和本机显式排除的路径继续受保护。此工具不会把外部目录挂载成可写，也不会执行安装脚本或外部命令。

本机配置的顶层字段 `task_network_access = true` 允许委托任务通过 Codex 代理访问公网。每次启动或续接任务时读取该设置，普通命令和经审核的项目命令共用。设置为 `false` 可关闭任务联网；未配置该字段的安装默认关闭。

需要访问私网或本机回环服务时，在同一配置中设置 `task_private_network_access = true`。该选项在 `task_network_access = true` 时生效。普通任务和 Auto-review 项目命令都会沿用 Codex 托管代理；新任务及续接任务会读取当前配置。将私网选项设为 `false` 可恢复仅公网访问。

## 长时间实验作业

Linux 上的本机托管 `workspace_write` 委托回合（`local_file_write`、`repo_edit` 或 `shell_command`）可以用私有工具 `bridge_project.project_job_start` 启动一个前台命令。适合长时间实验，例如超过 Auto-review 普通项目命令 115 秒上限的运行。需要安装的 Bridge Python 环境和可用的 systemd 用户管理器。每个作业有单独的临时 systemd 服务，沿用该回合普通命令的 Codex 文件及网络权限。无需启用 Auto-review，也无需扩大 `target_paths`。普通回合注册启动和三个只读查询工具，仍使用原来的前台执行环境；Auto-review 回合继续提供原有审核工具，额外路径的单次审核只覆盖原命令，不可用于后台作业。只读回合仅提供三个查询工具；Orca 工作流不提供本机 Project Job 工具。

例如，只允许写入项目中的实验结果目录，可用 `permission_level=local_file_write`、`sandbox_mode=workspace_write`、`target_paths=["/path/to/project/results"]` 提交委托，无需额外的审核 grant。Worker 可直接使用 `bridge_project.project_job_status`、`bridge_project.project_job_result`、`bridge_project.project_job_logs` 轮询当前作业：保留 `job_id`，日志用 `next_cursor` 增量读取，等待 `ready=true` 并核对终态和退出码，再启动下一串行作业。查询绑定当前有效运行回合与其 Bridge 会话，允许已获准的同会话历史作业（包括续接的只读回合）；其他会话或不存在的 ID 均返回相同的不可用错误。每次重新验证当前任务与原作业的本机授权，Worker 不提供作业取消接口。

提交参数为 `argv`、同一 Bridge 会话内稳定的 `idempotency_key`、秒数 `timeout_s` 和可选的带时区绝对截止时间 `deadline_at`。命令应在前台运行，并及时刷新标准输出。不要在参数中放密钥。相同键和参数始终返回同一作业；换命令、权限或预算需要新键。截止时间取命令预算、原任务剩余时间和指定绝对截止时间中的最早值。多阶段实验可以共享一个绝对截止时间；单个协调程序内部各阶段的预算由该程序执行。每个冲突项目范围一次只运行一个作业，整套安装最多两个。

ChatGPT 提交委托后，可以从 `codex_task_status.project_job_ids` 或 `codex_task_events` 取回 ID，再直接调用以下 MCP 工具。委托回合完成只代表提交结束，实验是否完成请看作业结果。

| 工具 | 输入和用途 |
| --- | --- |
| `project_job_status` | 传 `job_id` 查询状态、开始时间、截止时间和最近输出时间 |
| `project_job_logs` | 传 `job_id` 和上次的 `next_cursor` 读取下一段。保留最近 65,536 个脱敏字符，旧记录过期会返回 `truncated=true`。进度来自程序实际输出 |
| `project_job_result` | 传 `job_id`，读取 `ready`、终态、真实退出码和最近 4,000 个输出字符 |
| `project_job_cancel` | 传 `job_id` 请求停止；轮询到终态即可核实 |

断开 ChatGPT、结束提交回合和单独重启 Bridge 都允许作业继续。截止、取消或授权范围变更会停止执行。主机关机或监督进程失去后，查询会标记 `interrupted`，保留最后的日志。Bridge 不会自动重跑已经登记的作业。网页端刷新 Bridge 应用的工具列表后，在启用该应用的对话中查询。

## 为本次委托选择模型和推理强度

在 `codex_delegate`、带提示词的 `codex_session_start`、`codex_session_continue`、`codex_task_submit` 或 `codex_task_run` 中，可以分别传入 `model` 和 `reasoning_effort`。例如，要用较低推理强度运行一次只读任务：

```json
{
  "cwd": "/home/zhouhao/sionna_sim",
  "task": "只回复 OK",
  "permission_level": "read_only",
  "model": "gpt-6.2-sol",
  "reasoning_effort": "low"
}
```

模型和档位须受本机 Codex 及当前账号支持。每个字段只对本次任务生效。省略的字段按任务执行时该工作目录的本机配置解析；续接时也会重新解析。仅创建空会话时，在随后提交提示词的调用中指定这两个字段。修改参数并重新提交时使用新的幂等键。

`codex_task_status` 中的 `requested_model` 和 `requested_reasoning_effort` 是调用者的请求。可以通过 `codex_task_events` 中的 `model_settings` 查看 Codex 在启动推理前确认的设置，通过 `codex_task_result` 查看是否成功。

## 在获授权的工作树暂存和提交

在主仓库的 `[[grants]]` 设置 `review_git_changes = true`，同时授予读、写、执行和 Auto-review。可在 ChatGPT 通过 `grant_directory` 显式传入 `review_git_changes: true`（主仓库或待初始化目录必须位于 Grant Root 内），也可在本机设置完整 grant 时传入 `--review-git-changes`。ChatGPT 的授权不改变审批默认值，Git 修改需使用 `repo_edit / workspace_write / auto_review` 会话。已绑定的 Auto-review 会话在下一回合读取该设置。主检出目录和该授权目录下双向登记的 linked worktree 均可使用。操作需要已检出的本地分支。新初始化的主检出目录也支持尚未创建首个提交的分支；其他 Git 事务仍要求已有 HEAD 提交。

普通 Git 查询通过 `bridge_project.project_exec` 直接执行，例如 `git status`、`git diff` 和 `git log`。直接 Git 查询使用只读文件系统并关闭网络。`bridge_project.reviewed_git` 接收一条写入或远端命令，每次调用单独送官方 Auto-review。参数包括绝对 `worktree`、当前本地 `branch`、完整 `expected_head`、`argv` 和 `justification`。事件中的 `review_id` 可以关联审核决定与实际执行结果。

Git 写操作共用事务执行器。独立的 `git_init` 会为指定目录和初始分支提交专用 Auto-review 任务。快速完成时返回 `initialized: true`，审批进行中返回 `task_id`，可用 `codex_task_status` 查询执行回执。审批中或发布结果待确认时，`initialized` 为 `null`，收到成功执行回执后为 `true`。它在隔离执行前后获取状态快照，按已审批的范围校验差异，复核授权，再调用对应的发布器。暂存和提交使用独立索引和对象目录，Git 可只读访问工作区输入。检出、配置和工作树注册各自准备所需的仓库状态。联网使用单独的传输权限。

- 默认使用 Git 兼容模式（`syntax_mode: "compatible"`，可按次选择 `"strict"` 保留原语法限制）。`git commit` 支持重复 `-m`、`--message`、`--message=...` 等提交信息形式，仍须用 `staged_paths` 精确声明完整暂存集合。`git add -- FILE ...` 仍推荐；选择 `-A`、`--all`、`-u`、`--update`、目录或 `.` 时，必须提供精确 `affected_paths`。Bridge 在实际写入前用只读 Git 计算选择范围，确认与声明完全相同后，只暂存这些已授权文件，并在发布前再次核对实际效果。拒绝强制暂存、任意 pathspec 表达式或无法验证的参数。
- 主检出目录、整个工作树已获授权时，兼容模式允许 `git branch NAME [HEAD|FULL_SHA]` 与 `git tag NAME [HEAD|FULL_SHA]` 创建一个新的本地分支或轻量标签；绑定目标提交、确保 ref 尚不存在并原子创建，保留已有 ref、HEAD 和 index。另支持 `git config [--local] [--replace-all] user.name VALUE` 或 `user.email VALUE` 针对仓库本地提交身份的单项修改，审核前捕获配置摘要，并只发布已验证的单键变更。全局配置、hooks、aliases、任意配置键、其他不可校验的管理操作仍不属于兼容事务；兼容模式不是不受约束的原生 Git 执行器。
- 在主仓库可以直接提交原生 Git 参数，并用 `config_keys` 声明这次允许修改的仓库配置键。例如，`git remote add origin https://host/project.git` 声明 `["remote.origin.url", "remote.origin.fetch"]`，`git remote set-url origin https://host/new.git` 只需声明 `["remote.origin.url"]`。支持远端的 HTTPS URL、pushurl 和该远端的标准 fetch 映射，以及本地 user.name 和 user.email。原生命令离线执行；Bridge 比较配置、引用和其他元数据，复核后用 Git 配置锁一次写回。涉及删除远端跟踪引用、改变分支上游配置等额外效果时，整个操作失败。独立的 `create_ref: {"name":"refs/heads/topic","target":"完整提交号"}` 允许原生命令创建一个指向指定提交的本地分支或轻量标签。
- 空仓库的主检出目录使用 `expected_head: null`（必须显式传入），分别审批上述暂存、首次提交及必要的本地身份设置。首次提交无父提交，暂存集合须完全匹配；若分支已存在或审核期间被创建，拒绝发布。首次提交完成后，后续操作恢复使用完整 HEAD SHA。
- 使用 `git merge --ff-only FULL_SHA` 快进当前分支。暂存区须为空，可保留与传入路径无关的未提交文件。路径冲突、非快进、分支状态变化和越出任务范围的改动会停止执行。
- 其他本地命令在一次性检出目录中执行。Bridge 根据 Git 生成的提交树、索引树和工作树逐项验证普通文件变更。提供 `affected_paths` 时，清单必须与实际变更完全一致，无文件变更时对应空清单。检出前会检查原工作树和目标索引的文件属性，依赖本机过滤器时停止发布。支持索引格式版本变化。依赖 `assume-unchanged`、`skip-worktree` 或 split index 的操作需要在本地执行。例如，干净工作树支持 `cherry-pick`、`revert` 和可无冲突完成的 `rebase`。`git switch NAME` 或 `git checkout NAME` 可切换到未被其他工作树使用的已有本地分支，需额外提供完整 `target_head` 并授权整个工作树。
- 远端命令需要任务网络授权，使用无凭据的 HTTPS 仓库 URL 和完整远端 ref，例如 `git fetch https://host/repo.git refs/heads/main`。fetch 返回可用于快进的本地提交 SHA。`ls-remote` 使用相同格式。`push` 的 ref 参数形如 `HEAD:refs/heads/topic`。push 在临时仓库预演原生推送，核对目标引用和快进关系，使用观察到的远端旧值进行条件更新。回读确认后才报告成功；无法核实时，回执记录 `publication_outcome=unconfirmed` 和 `retry_safe=false`。
- `git pull --ff-only https://host/project.git refs/heads/main` 从已审批的地址取回一条分支，然后在离线检出中运行原生 pull。也支持显式 `--no-rebase` 和 `--rebase`，这两种模式要求干净工作树。冲突、超出路径权限、或实际文件集合与可选 `affected_paths` 不符都会阻止发布。发布范围为当前分支、索引和工作树。FETCH_HEAD 和 ORIG_HEAD 仅在临时仓库使用。此版本的 pull 使用显式 URL 和完整分支引用。
- 其他工作树、任意共享引用、hooks、凭据库和仓库配置仍受保护。跨这些边界的操作会说明原因。创建工作树可通过 `reviewed_git` 或原有的 `reviewed_project_exec` 发起，两者共用 `.git/worktrees` 的额外授权和执行器。依赖本机检出或引用更新 hook 的工作树创建需要在本机运行。通过 `reviewed_git` 创建工作树时，可用 `affected_paths` 声明检出的普通文件。路径相对主工作树，例如 `trees/dev/README.md`。使用 `--no-checkout` 时对应空清单。单次事务中发生冲突时临时检出会丢弃。持久事务可保留私有冲突候选并跨回合继续，真实工作树在发布之前保持原状。依赖交互编辑、SSH 凭据、自定义检出过滤器或本地签名的工作流需在本机完成。
- 直接 Git 调用和 Git 后台任务共用查询路由。普通项目子进程默认禁用 Git 传输协议。已获授权的通用程序仍可使用项目网络，这套 Git 工具不提供整台机器的网络流量审计。

Git 锁、预期 HEAD 和审核后的权限复核保护发布阶段。失败的对象导入可能留下不可达对象，后续由仓库正常回收。外层 ChatGPT 的委托入口不变，下一次 Codex 回合会载入新工具定义。

### 跨回合的 Git 集成事务

`reviewed_git` 增加可选的持久事务字段。单次 native Git 调用保持原有行为。需要先保留合并状态、解决冲突再提交的任务，可以选择持久事务。Merge、Rebase 和 Cherry-pick 使用同一个隔离工作区、候选状态校验及最终发布模块。

1. 在 `repo_edit / auto_review` 会话中，用 `transaction_action: "start"`、自选 `transaction_id` 和普通 `worktree`、`branch`、`expected_head`，提交实际原生命令，例如 `argv: ["git", "merge", "--no-ff", "--no-commit", FULL_SHA]`、`["git", "rebase", FULL_SHA]` 或 `["git", "cherry-pick", FULL_SHA]`。初始分支需要已有提交，工作区和索引需干净。集成源固定为完整提交 ID。
2. 回执包含 `state`（`pending` 或 `ready`）、事务 ID、`revision`、候选 HEAD、冲突文件、未完成操作及实际影响路径。原生冲突退出码 1 在成功保存冲突状态时记录为 `native_exit_code: 1`。
3. 调用 `git_transaction_inspect`（事务 ID 和可选工作树相对文件名 `path`）查看最新状态或读取候选 UTF-8 文件。工具通过所属 Bridge 会话授权获取隔离候选，没有真实工作区写入权限。事务可在同一会话后续任务中继续，服务重启后仍保留已接受的候选。
4. 用 `transaction_action: "step"`、上次返回的 `revision`，沿用初始 `worktree`、`branch` 和 `expected_head`。例如 `argv: ["apply_patch", PATCH]` 需要明确的 `affected_paths`；`["git", "add", "--", "src/example.py"]` 暂存解决结果；`["git", "merge", "--continue"]`、`["git", "commit", "-m", MESSAGE]`、`["git", "rebase", "--continue"]`、`["git", "cherry-pick", "--continue"]` 由原生 Git 管理其状态。支持相应的原生 `--abort` 和 `--skip`，以及 `git rm -- FILE`、`git checkout --ours/--theirs -- FILE` 与 `git restore --ours/--theirs -- FILE`。每步单独经过官方 Auto-review；已保存的前一候选可在失败后继续使用。
5. 当状态为 `ready`，审查候选最终的影响清单后，用 `transaction_action: "publish"`、最新 revision、原始分支信息以及完全匹配的 `affected_paths` 再次 Auto-review。此时省略 argv。Bridge 验证原分支、权限、索引和仓库配置未发生变化，并调用共用的 Git 发布器写入最终普通文件、Git 对象、索引和当前分支。Merge 额外验证原始提交与目标提交的双父关系。发布结果为 `published` 才表示真实仓库已更新。
6. 放弃未发布候选时，可用原生 `--abort` 或明确的 `transaction_action: "discard"`（省略 argv）。私有候选被丢弃，真实工作区保持原状。原分支、项目授权或索引改变时，继续及发布被拒绝，可在授权仍有效时丢弃候选。

每一步存储采用私有目录、版本检查、排他锁及原子替换。若在实际发布阶段中断，回执状态为 `publication_unconfirmed` 且 `retry_safe: false`，需要核对真实仓库后再继续；不会自动重复发布。当前持久集成支持非交互式 Git，依赖外部过滤器、本机签名、交互编辑或 Git hooks 的工作流，以及未建模的特殊文件和复杂元数据，须使用本地 Git。
