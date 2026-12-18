# Codex ChatGPT Bridge

**Codex ChatGPT Bridge** is a local MCP bridge that lets ChatGPT web sessions connect to your real machine, inspect user-approved local files, and delegate local work to Codex.

It is for people who want the ChatGPT web experience to act as the researcher, planner, reviewer, or project lead, while Codex remains the local executor with access to the real working tree.

This is an unofficial local-first bridge. It is not an OpenAI API wrapper, and it does not move your project into a remote sandbox.

> The default full profile enables authenticated Codex delegation and direct commands on Linux. Both use local Codex permissions. The empty initial file grant list applies to file tools only.

## What It Can Do

- Let ChatGPT web read and search approved local project folders through MCP tools.
- Use `write_file` and `apply_patch` inside writable grants in restricted mode.
- Let ChatGPT web ask local Codex to run project-scoped edits, shell commands, and tests.
- Let users choose between a safer restricted mode and a powerful full delegate mode.
- Help installers detect broken tunnels, stale ChatGPT app URLs, and unstable quick tunnels without printing secrets.
- Monitor Codex tasks and background jobs over SSH on macOS. [Terminal client](terminal/README.md)

## Core Idea

ChatGPT web is often the better discussion surface for deep research, product thinking, planning, and review. Codex is often the better local executor because it can inspect and modify the actual files on your machine.

This bridge connects those two roles:

```text
ChatGPT web model
  -> MCP App / connector
  -> stable HTTPS tunnel or local endpoint
  -> Codex ChatGPT Bridge
  -> local files and local Codex
```

## One-Line Install With Codex

Ask Codex:

```text
Install https://github.com/WouldYouTalkLess/chatgpt-bridge on this computer.
```

That should be enough. Codex should read this README and `docs/agent-install.md`, install the bridge, create a local config, start the service, ask which folders ChatGPT may access, and help create the ChatGPT MCP app/connector.

After installation, Codex should not stop at "installed." It should verify that ChatGPT can call the bridge with `bridge_status` or `list_grants`. If browser automation is unavailable, it should give the exact manual remaining step.

## Install Manually

Use an isolated tool install:

```bash
uv tool install git+https://github.com/WouldYouTalkLess/chatgpt-bridge.git
```

Or clone for local development:

```bash
git clone https://github.com/WouldYouTalkLess/chatgpt-bridge.git
cd chatgpt-bridge
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Create config and start the bridge:

```bash
codex-chatgpt-bridge init
codex-chatgpt-bridge run
```

Check local health:

```bash
curl http://127.0.0.1:8766/healthz
```

## ChatGPT Setup

The local MCP endpoint is:

```text
http://127.0.0.1:8766/mcp
```

If ChatGPT web cannot reach local `127.0.0.1`, expose the local bridge through a stable HTTPS tunnel and use the HTTPS URL in ChatGPT's Developer Mode app or MCP connector.

A stable tunnel is part of a successful install. A random `trycloudflare.com` quick tunnel is useful for a short smoke test, but it should not be treated as a long-term connector URL.

Recommended tunnel order:

1. OpenAI Secure MCP Tunnel, when available.
2. A named Cloudflare Tunnel or another stable, access-controlled HTTPS endpoint.
3. A temporary `trycloudflare.com` quick tunnel only for smoke tests.

The bridge supports two connector URLs:

- Bearer-protected URL: `/mcp`
- ChatGPT no-auth secret URL: `/mcp/<connector-secret>`

Use the no-auth secret URL when ChatGPT's app setup only offers OAuth, unauthenticated, or mixed auth. Treat the full secret URL as a credential.

Print setup instructions without secrets:

```bash
codex-chatgpt-bridge print-chatgpt-setup
```

Display the local bearer token and secret connector URL on your own machine:

```bash
codex-chatgpt-bridge print-chatgpt-setup --show-token
```

Diagnose a connector URL or tunnel log without printing the connector secret:

```bash
codex-chatgpt-bridge tunnel-doctor --url <connector-url> --log <tunnel-log>
```

When using ChatGPT web, type `@` and select the bridge app from the menu so it becomes a real app chip. Plain text such as `@Codex ChatGPT Bridge` is not enough.

## Typical Use Cases

Ask ChatGPT web to read local project context:

```text
@Codex ChatGPT Bridge read the README, package config, and src tree for this project.
Explain what this repo does and where the main extension points are.
```

Ask ChatGPT web to review local code and delegate fixes:

```text
@Codex ChatGPT Bridge inspect the current repo, identify the failing test, and ask local Codex to implement the smallest fix. Run the focused tests before reporting back.
```

Ask ChatGPT web to use Codex as a local device agent:

```text
@Codex ChatGPT Bridge call codex_delegate with cwd set to my project directory.
Task: update the CLI help text, add tests, and run the test suite.
Expected result: tests pass and the diff contains only the requested change.
```

For long jobs, save the task and session IDs returned by the submission. Poll task status and read paginated events or results. [Task lifecycle and examples](docs/durable-tasks.md)

### Optional Orca dispatch

On the Bridge host, run Orca with orchestration enabled and register the Git
project in Orca. The Bridge connects directly to modern Orca through its CLI.
Set the executable in the Bridge TOML configuration:

```toml
enable_codex_tasks = true
orca_cli_command = "/absolute/path/to/orca-ide"
```

In restricted mode, grant the project root read, write, and execute access.
Refresh the MCP tool list in ChatGPT and explicitly use Orca for the task:

1. Call `orca_task_submit` with the authorized Git root as `cwd`, a
   `prompt`, and a stable `idempotency_key`. Save the returned task ID.
2. Watch the worker in Orca, or use `codex_task_status`, `codex_task_events`,
   and `orca_task_output`. Orca supplies a bounded transcript or terminal capture.
3. Read `codex_task_result`, then call `codex_task_diff` without a path for the
   changed-file list. Pass a relative path and the returned `snapshot_id` to page
   a diff or read the same frozen source with `codex_task_read_file`.

`codex_delegate` continues to select the built-in Codex executor. Orca dispatch
starts a new worktree at the current Git HEAD. The worker uses Orca's permission
settings. Snapshots report omitted, sensitive, oversized, or unreadable files
and keep text within bounded pages. Set `orca_accept_tasks = false` to pause new
Orca submissions while keeping task evidence readable. Run the Bridge CLI calls
under the same Orca profile as the daemon. For a custom profile, pass the same
`ORCA_USER_DATA_PATH` to both processes. A restarted Bridge can reconnect using
its recorded Orca run and coordinator while that profile is available.

Existing deployments can use the legacy stdio transport through
`orca_mcp_command`. New submissions use `orca_cli_command` when both are configured.
Keep the old transport available while legacy tasks are still running.

## Delegation and file access

An authenticated `codex_delegate` call takes the existing project's absolute `cwd` and a `task`. Supply `expected_result` for review criteria and a stable `idempotency_key` for retries. The service starts the configured local Codex executable in that directory. Bridge defaults to workspace writes, network access and write access to the current project's `.git` directory. Explicit local sandbox settings and managed restrictions take precedence. Git uses the actual working tree and its native locks. A new Bridge installation enables delegation. An explicit `enable_codex_tasks = false` disables it.

New and resumed delegations default to Codex Auto-review for eligible approval requests. Explicit local reviewer settings and administrator requirements take precedence. The experiment card on the task receipt refreshes while open. It shows the delegation and each background job separately. When Codex requests a human decision, inspect the operation in the card and click allow once or deny. Reopen it using `codex_task_status` and the task ID. On clients without card support, the host CLI accepts `codex-chatgpt-bridge review APPROVAL_ID`. The task waits for that decision within its execution deadline. Sessions created with a retired Bridge permission profile retain their recorded results. Start a fresh delegation to use the native settings.

### Direct MCP file tools

With the default `restricted` mode, grant access when ChatGPT needs to use `read_file`, `search_files` or `write_file` directly:

```bash
codex-chatgpt-bridge grant ~/Projects/my-app --name my-app --write
```

`grant_path` manages a file or directory entry. Set `directory_grant_roots = ["/srv/projects"]` to expose `grant_directory` for existing directories within those roots. Directory grants add read access and may add write or execute. Orca uses execute grants. `global_read`, `global_read_exclude` and `conda_read_prefixes` control direct reads. Grant changes apply to subsequent calls. Setting `trust_mode = "full_delegate"` gives direct file tools broad access under the service account. Setting `tool_profile = "delegate"` presents the task-oriented tools to ChatGPT. History and Orca each have their own optional configuration. [Architecture and locking](docs/bridge-simplification.md)

### Direct project tools

The full profile includes `list_directory`, `file_stat`, `artifact_list`, `apply_patch`, `git_status`, `git_diff`, `system_status` and `gpu_status`. Use `project_job_list` to find direct and delegated jobs.

On Linux, authenticated clients with the default full profile and Codex tasks enabled can run commands in any existing absolute working directory accepted by local Codex. No project registration or Bridge file grant is required. By default commands can use the network and write the current project's `.git` directory. Local sandbox overrides and managed restrictions still apply. Switching to `tool_profile = "delegate"` hides the direct command and file tools. Setting `enable_codex_tasks = false` disables both direct commands and delegation. Arguments are stored locally. Keep credentials out of commands and input.

Use `command_run` for a short argv invocation or `command_start` with a stable retry key for a systemd background job. For interactive jobs, set `interactive=true`, wait for `project_job_status.stdin_ready`, then send text or EOF via `command_stdin`. [Configuration and examples in Chinese](docs/direct-tools.md)

For explicitly enabled Linux projects, pass `execution_mode="gpu"` and `gpu_ids=[2]` to run a job with network access on a selected NVIDIA GPU. This optional runner uses bubblewrap and a local project grant. Existing jobs default to Codex. With `gpu_shared_reads`, GPU jobs can read other granted projects and mount whole Conda, dataset and model directories read-only. [GPU setup](docs/gpu-jobs.md)

## Tools

Set `enable_status_cards = false` to receive status updates in chat. For human approvals, run `codex-chatgpt-bridge review APPROVAL_ID` on the execution host.

- `bridge_status`: check bridge health and available capabilities.
- `set_bridge_mode`: switch between restricted grants and full delegate mode.
- `grant_path`: set a grant for a file or directory. The default replaces the exact grant. With `update_mode: "merge"`, omitted permissions are preserved.
- `grant_directory`: add a persistent grant for an existing directory within locally configured grant roots.
- `revoke_grant`: remove a persisted grant from ChatGPT.
- `list_grants`: show approved directories and permissions.
- `search_files`: search readable grants with ripgrep.
- `read_file`: read a UTF-8 text file inside a readable grant.
- `write_file`: write text inside a writable grant.
- `codex_task_run`: submit a prompt in the specified local project with the project’s native Codex settings.
- `codex_delegate`: submit a project task and return its durable receipt.
- `experiment_start`: explicitly opt into a local executor/reviewer workflow. Supply an absolute `cwd`, ordered `stages` with a `task` and `acceptance` for each, and a stable `idempotency_key`. The default permits one automatic rework per stage. Optionally set `max_reworks` and a timezone-qualified `deadline_at`. Set `executor_model` or `reviewer_model` to select a Codex model for that role throughout the experiment. Each omitted role uses the effective project default for its turn.
- For ChatGPT-directed experiments, call `experiment_start` with `review_backend="chatgpt_chrome"`, `conversation_url` and `first_task`. After the Mac relay reports completion, ChatGPT can use `experiment_dispatch` to continue, pause or finish. [Relay setup](docs/chrome-relay.md)
- `experiment_status` and `experiment_stop`: use the returned `experiment_id` to inspect the workflow or stop future rounds. A running turn or job can finish. After a decision pause, `experiment_resume` accepts the displayed `current_task_id` as `after_task_id` and the user's instruction for one additional execution round.
- `codex_session_start`: start a persistent local Codex session for project work.
- `codex_session_continue`: continue a recorded local Codex session.
- `codex_session_list`: list recorded local Codex sessions.
- `codex_session_status`: inspect one recorded local Codex session.

Use `codex_task_submit/status/events/result/cancel/reconcile` for durable work and `codex_session_import` to link an authorized historical session. [Task API](docs/durable-tasks.md)

You can also enable three read-only tools for prior local Codex conversations, including archived sessions. [Project history setup and tool reference](docs/project-chat-history.md)

The default tool profile is `full`, which exposes low-level file, grant, and Codex session tools. For ChatGPT web as the planning brain and local Codex as the device agent, use the `delegate` profile. It exposes the session, task and recovery operations.

## ChatGPT Host Limits

Developer Mode and MCP app availability are account and rollout dependent. Treat the current account UI and an actual `bridge_status` tool call as the source of truth.

ChatGPT web may still block destructive custom MCP calls before they reach this bridge. If ChatGPT replies with `blocked_by_openai_safety_check` or says the tool call was blocked by OpenAI's safety check, the local bridge did not receive that request and no local Codex session was started.

## macOS Service

```bash
codex-chatgpt-bridge install-launch-agent --load
```

Logs are written to:

```text
~/Library/Logs/codex-chatgpt-bridge/
```

## Security Notes

- Do not expose this bridge to the public internet without authentication or a tunnel policy you understand.
- Do not publish the bearer token, connector secret URL, tunnel runtime key, `.env` contents, cookies, or private local paths.
- Prefer project-level grants over full-home or full-disk grants.
- Do not grant write or execute access to large directories unless you are comfortable with that risk.
- Review ChatGPT tool calls before allowing broad write or execute behavior.
- Treat `full_delegate` as device-agent mode: it is powerful enough to modify local files and run Codex on your machine.

## Development

The [Orca plugin](plugins/orca-chatgpt-relay/README.md) runs on the Mac. Task monitoring requires a compatible remote Bridge monitor endpoint. The ChatGPT relay also requires the remote commands `chrome-events`, `chrome-relay --take-notice` and `chrome-exchange`.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

---

# Codex ChatGPT Bridge（中文）

**Codex ChatGPT Bridge** 是一个本地 MCP 桥，用来让 ChatGPT 网页端连接到你的真实本机，读取用户授权的本地文件，并把本地任务交给 Codex 执行。

它适合这样的工作方式：ChatGPT 网页端负责研究、规划、讨论、审查和验收；Codex 负责面对真实项目文件，执行本地修改、项目命令和测试。

这是一个非官方的 local-first 桥。它不是 OpenAI API 包装器，也不会把你的项目搬到远程沙盒里。

> 在 Linux 上，默认的 `full` 模式允许已认证客户端委托 Codex 和直接执行命令。两者沿用本机 Codex 权限。文件工具初始授权列表为空，命令不受该列表限制。

## 它能做什么

- 让 ChatGPT 网页端通过 MCP 工具读取和搜索你授权的本地项目目录。
- 在 restricted 模式下，用 `write_file` 和 `apply_patch` 修改已授权写入的文件。
- 让 ChatGPT 网页端把项目修改、命令或测试任务交给本地 Codex。
- 让用户在安全的 restricted 模式和强力的 full delegate 模式之间选择。
- 帮安装者诊断坏掉的 tunnel、ChatGPT app 旧 URL、以及不稳定 quick tunnel，同时不打印 secret。
- 在 macOS 上通过 SSH 查看 Codex 任务和后台作业。 [终端客户端](terminal/README.md)

## 核心思路

ChatGPT 网页端往往更适合做深度研究、产品思考、规划和验收；Codex 往往更适合做本地执行，因为它能看到并修改机器上的真实工作区。

这个桥把两者接起来：

```text
ChatGPT 网页端模型
  -> MCP App / connector
  -> 稳定 HTTPS tunnel 或本地 endpoint
  -> Codex ChatGPT Bridge
  -> 本地文件和本地 Codex
```

## 用 Codex 一句话安装

你可以直接对 Codex 说：

```text
安装 https://github.com/WouldYouTalkLess/chatgpt-bridge 到这台电脑。
```

这一句话就应该够了。Codex 应该自己读取本 README 和 `docs/agent-install.md`，安装 bridge，创建本地配置，启动服务，询问哪些文件夹可以开放给 ChatGPT，并帮你创建 ChatGPT MCP app/connector。

安装完成后，Codex 不应该只说“装好了”就结束。它应该继续验证 ChatGPT 能调用 `bridge_status` 或 `list_grants`。如果当前环境不能自动操作浏览器，它应该给出精确的剩余手动步骤。

## 手动安装

用独立工具安装：

```bash
uv tool install git+https://github.com/WouldYouTalkLess/chatgpt-bridge.git
```

或者克隆下来做本地开发：

```bash
git clone https://github.com/WouldYouTalkLess/chatgpt-bridge.git
cd chatgpt-bridge
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

创建配置并启动：

```bash
codex-chatgpt-bridge init
codex-chatgpt-bridge run
```

检查本地服务：

```bash
curl http://127.0.0.1:8766/healthz
```

## 接入 ChatGPT

本地 MCP 地址是：

```text
http://127.0.0.1:8766/mcp
```

如果 ChatGPT 网页端不能直接访问本机 `127.0.0.1`，你需要用稳定的 HTTPS tunnel 暴露本地 bridge，然后在 ChatGPT Developer Mode app 或 MCP connector 里填写 HTTPS 地址。

稳定 tunnel 是安装成功条件。随机 `trycloudflare.com` quick tunnel 可以做短暂冒烟测试，但不应该当作长期 connector URL。

推荐 tunnel 顺序：

1. OpenAI Secure MCP Tunnel，如果当前账号和环境可用。
2. named Cloudflare Tunnel，或其它稳定、带访问控制的 HTTPS endpoint。
3. 临时 `trycloudflare.com` quick tunnel，只用于冒烟测试。

bridge 支持两类连接地址：

- Bearer 保护地址：`/mcp`
- ChatGPT 无认证 secret 地址：`/mcp/<connector-secret>`

如果 ChatGPT 创建 app 时只提供 OAuth、未授权或混合认证，就使用无认证 secret 地址。这个完整 URL 本身就是连接凭证，不能公开分享。

打印不含 secret 的设置说明：

```bash
codex-chatgpt-bridge print-chatgpt-setup
```

在你自己的机器上显示 bearer token 和 secret connector URL：

```bash
codex-chatgpt-bridge print-chatgpt-setup --show-token
```

诊断 connector URL 或 tunnel 日志，同时隐藏 connector secret：

```bash
codex-chatgpt-bridge tunnel-doctor --url <connector-url> --log <tunnel-log>
```

在 ChatGPT 网页端使用时，要输入 `@` 并从菜单里选中 bridge app，让它变成真正的 app chip。只打一段普通文本 `@Codex ChatGPT Bridge` 不会挂上工具。

## 典型用例

让 ChatGPT 网页端读取本地项目上下文：

```text
@Codex ChatGPT Bridge 读取这个项目的 README、包配置和 src 目录。
解释这个仓库是做什么的，以及主要扩展点在哪里。
```

让 ChatGPT 网页端审查本地代码并委托 Codex 修复：

```text
@Codex ChatGPT Bridge 检查当前 repo，找出失败测试，然后让本地 Codex 做最小修复。汇报前先运行相关测试。
```

让 ChatGPT 网页端把 Codex 当成本地设备 agent：

```text
@Codex ChatGPT Bridge 调用 codex_delegate，cwd 填项目的绝对路径。
任务：更新 CLI help 文案、补测试、运行测试套件。
预期结果：测试通过，diff 只包含这个请求相关的改动。
```

长任务提交后，保存会话和任务 ID。之后可以按任务 ID 查状态、进度和最终结果，在原会话中继续提交下一项工作。[持久任务和完整调用示例](docs/durable-tasks.md)

## Codex 委托与文件访问

已认证的 ChatGPT 调用 `codex_delegate` 时只需传已有项目的绝对目录 `cwd` 和任务 `task`。可用 `expected_result` 指定如何验收，用 `idempotency_key` 在断线后找回同一次提交。Bridge 在该目录启动本机 Codex。项目外数据、`/tmp`、联网、工具、Git 和触发审批的条件都使用服务账号在该目录的 Codex 设置。Git 直接操作工作树并管理自己的索引和引用锁。新配置默认启用 Codex 委托，已有配置中显式设置的 `enable_codex_tasks = false` 继续生效。

新建和续接委托默认使用 Codex 自动审核。本机显式指定的审核方和管理员要求优先。任务回执附带「实验状态」卡片，打开时会刷新委托、待审请求和后台作业。Codex 要求本人确认时，可在卡片查看操作，点击「允许一次」或「拒绝」。之后在原对话按任务号调用 `codex_task_status` 即可重新打开卡片。客户端不支持卡片时，也可在主机运行 `codex-chatgpt-bridge review APPROVAL_ID`。任务在原执行期限内等待。旧 Bridge 权限会话保留记录，切换到原生设置需新建委托。

### ChatGPT 直接使用文件工具

默认 `restricted` 模式下，ChatGPT 直接使用 `read_file`、`search_files` 或 `write_file` 时按文件授权访问。例如：

```bash
codex-chatgpt-bridge grant ~/Projects/my-app --name my-app --write
```

`grant_path` 管理单个文件或目录条目。`directory_grant_roots = ["/srv/projects"]` 允许对话通过 `grant_directory` 给指定范围内已存在的目录追加授权，默认可读，可追加写入或执行。Orca 使用执行授权。`global_read`、`global_read_exclude` 与 `conda_read_prefixes` 调整直接读取范围。修改授权后，后续文件调用读取最新配置。`trust_mode = "full_delegate"` 可让文件工具使用服务账号的广泛访问权限。`tool_profile = "delegate"` 让 ChatGPT 使用面向任务的工具列表。历史查询与 Orca 各自按需启用。[架构与并发机制](docs/bridge-simplification.md)

### 直接调用本机工具

在 `full` 模式下可使用 `list_directory`、`file_stat`、`artifact_list`、`apply_patch`、`git_status`、`git_diff`、`system_status` 和 `gpu_status`。用 `project_job_list` 查找直接作业和委托作业。

`command_run` 同步执行短命令，`command_start` 启动后台作业，`command_stdin` 向交互式作业发送输入。在 Linux 上，默认配置下只需提供已有目录的绝对路径和命令参数，无需登记项目或授予文件读写、执行权限。普通任务和 GPU 作业默认可联网并能写入当前项目的 `.git` 目录。普通任务尊重显式的 Codex 沙箱配置与管理策略。需要隐藏直接命令工具时可切换到 `delegate` 模式。[调用示例、权限和使用限制](docs/direct-tools.md)

Linux 可按项目启用 [GPU 作业](docs/gpu-jobs.md)。传入 `execution_mode="gpu"` 和 `gpu_ids=[2]`，即可在隔离环境中使用指定的 NVIDIA 显卡。省略这两个参数时继续使用原有 Codex 执行环境。启用 `gpu_shared_reads` 后，可只读访问其他已授权项目，整目录挂载 Conda 环境、数据集和模型。

## 可用工具

设置 `enable_status_cards = false` 后仍可在对话中查看任务和实验进度。需要本人审批时，在执行主机使用 `codex-chatgpt-bridge review APPROVAL_ID`。

- `bridge_status`：查看 bridge 健康状态和可用能力。
- `set_bridge_mode`：在 restricted 和 full delegate 之间切换。
- `grant_path`：给文件或目录设置授权。默认替换该路径的精确条目。传 `update_mode: "merge"` 可只修改指定的权限字段。
- `grant_directory`：在本地配置允许的范围内，给已存在的普通文件夹或 Git 仓库添加持久化授权。
- `revoke_grant`：从 ChatGPT 删除持久化授权。
- `list_grants`：查看已授权目录和权限。
- `search_files`：用 ripgrep 搜索可读授权目录。
- `read_file`：读取可读授权目录内的 UTF-8 文本文件。
- `write_file`：写入可写授权目录内的文本文件。
- `codex_task_run`：让本机 Codex 按项目的原生设置处理提示词。
- `codex_delegate`：提交项目工作并返回可查询的持久回执。
- `experiment_start` 用于明确要求按阶段推进的实验。默认由两个 Codex 分别执行和审查。提供项目绝对路径、依次执行的阶段、每阶段的任务和验收标准，以及用于提交重试的稳定键。默认每阶段可自动返工一次，可指定次数和带时区的截止时间。用 `executor_model` 指定执行模型，用 `reviewer_model` 指定审查模型。只提供其中一个时，另一个角色在每一轮读取项目默认配置。例如，只传 `reviewer_model="gpt-6.2-astra"` 就能让 Astra 审查，执行模型仍由项目配置决定。
- 若要由网页 ChatGPT 根据结果逐条派单，调用 `experiment_start` 时传入 `review_backend="chatgpt_chrome"`、`conversation_url` 和 `first_task`。Mac 投递任务结束通知后，ChatGPT 读取结果并用 `experiment_dispatch` 派发下一条任务、暂停或结束实验。[网页接续使用说明](docs/chrome-relay.md)
- `experiment_status` 和 `experiment_stop` 接受实验编号，可查看进度或停止后续轮次。已经开始的回合和作业可以跑完。需要你决定时，在对话中给出指示，ChatGPT 可用 `experiment_resume` 和当前暂停的任务编号授权再执行一轮。
- `codex_session_start`：启动一个可持续的本地 Codex session。
- `codex_session_continue`：继续一个已记录的本地 Codex session。
- `codex_session_list`：列出已记录的本地 Codex session。
- `codex_session_status`：查看某个本地 Codex session 状态。

长任务可按 ID 提交、查询、读取进度与结果、取消及核对中断状态。[任务工具表](docs/durable-tasks.md)

例如，可以在普通 ChatGPT 对话中说「在这个项目开启双 Agent 实验。先运行基线，验收标准是三个种子的指标都已写入结果文件；通过后计算均值，由另一个 Codex 从原始指标独立复算。每阶段最多返工一次。」实验编号和状态卡片跟踪整份计划。关闭对话后，由运行中的本机 Bridge 继续交接。长命令通过 `project_job_start` 登记，执行回合和本轮作业都结束后才开始审查。服务重启会接续已登记的工作；运行结果无法核实时会暂停，供你检查。

在本机指定项目后，ChatGPT 还可以列出该项目的 Codex 会话、搜索消息正文，并读取命中的讨论轮次。普通会话和归档会话均可查询。[项目历史接口的实施步骤与用法](docs/project-chat-history.md)

默认 tool profile 是 `full`，会暴露底层文件、授权和 Codex session 工具。如果想让 ChatGPT 网页端做总控大脑、本地 Codex 做设备 agent，使用 `delegate` profile。它提供会话、任务与恢复接口。

## ChatGPT 宿主限制

Developer Mode 和 MCP app 可用性会受账号和灰度影响。最终以当前账号 UI 和一次真实 `bridge_status` 工具调用为准。

ChatGPT 网页端仍可能在请求到达 bridge 之前拦截破坏性 custom MCP 调用。如果 ChatGPT 回复 `blocked_by_openai_safety_check`，或说工具调用被 OpenAI safety check 拦截，说明本地 bridge 没收到这个请求，也没有启动本地 Codex session。

## macOS 常驻服务

```bash
codex-chatgpt-bridge install-launch-agent --load
```

日志位置：

```text
~/Library/Logs/codex-chatgpt-bridge/
```

## 安全说明

- 不要在没有认证或可信 tunnel 策略的情况下，把 bridge 直接暴露到公网。
- 不要公开 bearer token、connector secret URL、tunnel runtime key、`.env` 内容、cookies 或私人本地路径。
- 优先给单个项目目录授权，而不是给整个 home 或全盘授权。
- 不要轻易给大目录开启写入或执行权限。
- 在开启大范围写入或执行权限前，认真审查 ChatGPT 的工具调用。
- 把 `full_delegate` 当作设备 agent 模式：它足够强，可以修改本地文件，并在你的机器上运行 Codex。

## 开发

Mac 上的 [Orca 插件](plugins/orca-chatgpt-relay/README.md)可监控任务，并向绑定的 ChatGPT 对话投递实验通知。任务监控需要远端 Bridge 提供兼容的监控接口，对话闭环还需要远端提供 `chrome-events`、`chrome-relay --take-notice` 和 `chrome-exchange`。

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```
