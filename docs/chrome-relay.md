# 用网页 ChatGPT 接续实验

实验主机运行本分支的 Bridge。Chrome 所在主机也要安装本分支的 CLI，并登录能使用该 Bridge 应用的 ChatGPT 账号。两者可在同一台电脑上。跨机时使用已有的 SSH 别名，远端 CLI 从 PATH 或 ~/.local/bin 查找。远端使用 Bridge 默认配置路径；自定义配置的服务可在 SSH 的 PATH 中配置同名启动器，将 --config 指向服务实际使用的配置。

## 开始一项实验

1. 在 Chrome 的正常 ChatGPT 对话中选择 GPT Bridge 应用，确定每个阶段的任务和验收标准。复制地址栏中带有 /c/ 和会话编号的永久地址。若尚在新聊天首页，先完成一轮对话以取得地址。
2. 在同一网页要求 ChatGPT 调用 experiment_start。提供项目绝对路径、阶段、稳定的 idempotency_key、review_backend 为 chatgpt_chrome，并把上述地址作为 conversation_url。记录返回的 experiment_id。可选的 executor_model、max_reworks 和 deadline_at 沿用现有语义，网页审查模型在 ChatGPT 的模型选择器内选择。
3. 在 **Chrome 所在电脑**启动接续。此机有 Chrome 权限的 Codex 负责收发，服务器负责执行实验。

例如，可以告诉网页 ChatGPT：

> 用 GPT Bridge 在我指定的项目启动“ChatGPT 网页接续”实验，绑定我贴出的当前对话地址。第一阶段运行三组基线，验收时核对三份结果文件里的种子和指标。第二阶段计算均值，验收时从三个原始值复算。每阶段允许返工一次。请返回实验号。

### 使用桌面 Codex

在 Mac 的 Codex Desktop 打开一个能访问已登录 Chrome 的专用会话。复制该 Codex 会话的线程 UUID（与 ChatGPT 网页地址中的 UUID 不同）。在 Mac 终端运行以下命令，将四个占位符换成实际值。同机运行 Bridge 时省略 `--ssh`。

```bash
codex-chatgpt-bridge chrome-relay --ssh '<SSH 别名>' \
  --experiment '<实验号>' --conversation 'https://chatgpt.com/c/<对话 UUID>' \
  --desktop-thread '<Codex Desktop 线程 UUID>'
```

Mac 只需安装这条 CLI，无需在 Mac 启动 Bridge 服务。保持接收程序、Codex Desktop 和已登录的 Chrome 打开，Mac 保持唤醒。桌面会话可以空闲。服务器在账本变化时通过 SSH 通知接收程序。程序用 `codex queue` 把事件投给指定的桌面会话。请使用支持 `codex queue --thread … --message …` 的 Codex 版本。

每次事件只处理一次浏览器交接。若网页仍在生成回复，服务器在下次允许检查的时间通知 Mac。等待执行器、后台作业或网页回复期间，桌面 Codex 可以结束当前轮次。实验完成、暂停或停止时，指定实验号的接收程序退出。

SSH 断开时接收程序自动重连。若接收程序退出，使用相同的命令重启；服务器从账本恢复，已确认入队的事件保留给原桌面线程。处理单个通知的说明见 [桌面 skill](../.agents/skills/bridge-chrome-relay/SKILL.md)，安装包中可用 `codex-chatgpt-bridge chrome-skill-path` 定位。

### 使用有 Chrome 工具权限的独立 CLI

如果本机单独启动的 codex exec 能访问 Chrome，可以在终端运行以下命令。将占位符替换为实际值，同机运行时省略 --ssh。

```bash
codex-chatgpt-bridge chrome-relay --conversation 'https://chatgpt.com/c/<UUID>' --experiment '<实验号>' --ssh '<主机别名>'
```

该命令也使用事件通知，有工作时才启动独立 CLI 操作 Chrome。若独立 CLI 缺少浏览器权限，使用上面的桌面线程入口。两种入口读取同一份实验记录。

## 收发与恢复

第一条消息要求网页 ChatGPT 调用 experiment_status 并回传本轮回执。Bridge 核对成功后才启动第一阶段。阶段验收会等执行回合和本轮登记的后台作业结束。网页 ChatGPT 通过 Bridge 读取执行报告、作业结果、日志和获准读取的产物，返回 pass、rework 或 blocked。状态卡片显示当前在等待后台作业、Chrome 发送还是网页答复。遇到需要人工批准的操作，仍在原卡片处理。

网络中断后，接续程序优先在同一对话查找带任务号的原消息。发送结果不明确时只观察，避免重复发信。若确认原消息确实没有发出，卡片中可取得当前交接任务号，在原命令后加上 `--retry-unsent '<交接任务号>'` 执行一次，再继续接续。已停止、已过期的回合或旧网页回复无法放行下一阶段。

网页答复必须对应当前交接任务号和回执。网页中需要实际检查的文件应能通过该项目现有的读取授权打开。桌面收发端只传实验标识和回信，授权和执行设置由现有 Bridge 管理。
