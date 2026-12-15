# 用网页 ChatGPT 接续实验

实验主机运行本分支的 Bridge。浏览器中需要登录能使用该 Bridge 应用的 ChatGPT 账号。使用 Orca 插件时，Mac 通过系统 SSH 直连实验主机。使用外置 Chrome 和桌面 Codex 时，Chrome 所在主机也需要安装 Bridge CLI。跨机时使用已有的 SSH 别名，远端 CLI 从 PATH 或 ~/.local/bin 查找。远端使用 Bridge 默认配置路径；自定义配置的服务可在 SSH 的 PATH 中配置同名启动器，将 --config 指向服务实际使用的配置。

## 开始实验

在已登录的 ChatGPT 对话里选择 GPT Bridge 应用，说明实验目标、约束和要先执行的任务。提供当前对话的永久地址和服务器项目路径，让 ChatGPT 调用 `experiment_start`。参数包括 `cwd`、`review_backend="chatgpt_chrome"`、`conversation_url`、`first_task` 和稳定的 `idempotency_key`。Bridge 立即派发第一条任务，返回实验号和任务号。可选的 `executor_model` 和 `deadline_at` 适用于本次实验。

例如：“先在项目中运行三组基线。每条任务结束时请核对实际结果，再决定需要补跑哪组、计算汇总，或结束实验。遇到必须由我决定的问题时暂停。”

### 使用 Mac Orca 的内置浏览器

在 Orca 打开接收通知的 ChatGPT 对话，点击状态栏的「ChatGPT 闭环」绑定。插件会记住这个对话，通过 SSH 接收服务器的完成事件，并在原对话投递 Bridge 的通知。ChatGPT 通过同一组实验接口读取结果和派发下一轮。详见[安装与绑定说明](../plugins/orca-chatgpt-relay/README.md)。

对于通过 SSH 接入的投递程序，`chrome-exchange` 的 `take-notice` 在返回 `send` 或 `observe` 时会附带 `message`，内容是要在绑定对话中发送或核对的完整正文。`observe` 只允许核对已有消息。`chrome-relay --take-notice` 也会返回这份正文，并继续提供 Orca 1.1.0 使用的 `instructions`。

### 使用桌面 Codex

在 Mac 的 Codex Desktop 打开一个能访问已登录 Chrome 的专用会话。复制该 Codex 会话的线程 UUID（与 ChatGPT 网页地址中的 UUID 不同）。在 Mac 终端运行以下命令，将四个占位符换成实际值。同机运行 Bridge 时省略 `--ssh`。

```bash
codex-chatgpt-bridge chrome-relay --ssh '<SSH 别名>' \
  --experiment '<实验号>' --conversation 'https://chatgpt.com/c/<对话 UUID>' \
  --desktop-thread '<Codex Desktop 线程 UUID>'
```

Mac 只需安装这条 CLI，无需在 Mac 启动 Bridge 服务。保持接收程序、Codex Desktop 和已登录的 Chrome 打开，Mac 保持唤醒。桌面会话可以空闲。服务器在账本变化时通过 SSH 通知接收程序。程序用 `codex queue` 把事件投给指定的桌面会话。请使用支持 `codex queue --thread … --message …` 的 Codex 版本。

Mac 确认通知已送达就结束本轮。网页 ChatGPT 通过 Bridge 读取结果并派单。指定实验号的接收程序在实验完成、暂停或停止时退出。

SSH 断开时接收程序自动重连。若接收程序退出，使用相同的命令重启；服务器从账本恢复，已确认入队的事件保留给原桌面线程。处理单个通知的说明见 [桌面 skill](../.agents/skills/bridge-chrome-relay/SKILL.md)，安装包中可用 `codex-chatgpt-bridge chrome-skill-path` 定位。

### 使用有 Chrome 工具权限的独立 CLI

如果本机单独启动的 codex exec 能访问 Chrome，可以在终端运行以下命令。将占位符替换为实际值，同机运行时省略 --ssh。

```bash
codex-chatgpt-bridge chrome-relay --conversation 'https://chatgpt.com/c/<UUID>' --experiment '<实验号>' --ssh '<主机别名>'
```

该命令也使用事件通知，有工作时才启动独立 CLI 操作 Chrome。若独立 CLI 缺少浏览器权限，使用上面的桌面线程入口。两种入口读取同一份实验记录。

## 派发下一条任务

网页 ChatGPT 可按每条任务的难度独立选择服务器 Codex 的 `model` 和 `reasoning_effort`。首轮在 `experiment_start` 中传，后续在 `experiment_dispatch(action="continue")` 中传，暂停后恢复时在 `experiment_resume` 中传。两个字段都可单独省略，所选值仅对新派发的这一轮生效。省略 `model` 时使用实验启动时指定的 `executor_model`，若也未指定则使用服务器项目默认模型。省略 `reasoning_effort` 时使用服务器的有效默认强度。

服务器等待本轮 Codex 和它登记的后台作业结束，再通知 Mac。网页 ChatGPT 用 `codex_task_result` 读取本轮结果，可结合 `experiment_status`、作业日志和已授权的产物作出决定。每个通知含实验号、刚结束的任务号和本轮回执。

网页 ChatGPT 调用 `experiment_dispatch`，传入 `experiment_id`、`after_task_id`、`receipt` 和本轮 `conclusion`，并选择一个动作。

| action | Bridge 的行为 |
|---|---|
| `continue` | 同时传入具体的 `next_task`。Bridge 在同一笔事务中记录结论，在原 Codex 会话排入这条任务并返回新任务号。 |
| `pause` | 保存结论并暂停。用户给出新指示后，用 `experiment_resume` 传入当前任务号和具体指令，重新启动 Mac 接收程序。 |
| `complete` | 保存最终结论，结束实验。 |

相同参数重试返回原来的任务号或终态。已经处理过的任务不能再派出另一条后续任务。等待网页决定时，Mac 可以空闲。若执行器或作业的实际退出情况无法确认，Bridge 暂停，保留现场供核对。

## 恢复

若通知是否发出无法确认，Mac 只检查原对话中的任务标记。核实确实未发出后，可在原接收命令中用 `--retry-unsent '<任务号>'` 替换 `--desktop-thread …`，执行一次后恢复原命令。

从旧 Chrome 模式升级时，先停止旧接收程序，更新服务器 Bridge 和 Mac CLI，再使用原实验号和网页地址恢复。已经执行或排队的工作保留，未派发的旧计划不再自动执行。正在等待旧网页评审的实验会通知原对话查看最后一条执行任务；从未确认首次绑定的实验会暂停，等用户明确给出任务后恢复。
