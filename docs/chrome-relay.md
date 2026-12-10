# 用网页 ChatGPT 接续实验

实验主机运行本分支的 Bridge。Chrome 所在主机也要安装本分支的 CLI，并登录能使用该 Bridge 应用的 ChatGPT 账号。两者可在同一台电脑上。跨机时使用已有的 SSH 别名，远端 CLI 从 PATH 或 ~/.local/bin 查找。远端使用 Bridge 默认配置路径；自定义配置的服务可在 SSH 的 PATH 中配置同名启动器，将 --config 指向服务实际使用的配置。

## 开始一项实验

1. 在 Chrome 的正常 ChatGPT 对话中选择 GPT Bridge 应用，确定每个阶段的任务和验收标准。复制地址栏中带有 /c/ 和会话编号的永久地址。若尚在新聊天首页，先完成一轮对话以取得地址。
2. 在同一网页要求 ChatGPT 调用 experiment_start。提供项目绝对路径、阶段、稳定的 idempotency_key、review_backend 为 chatgpt_chrome，并把上述地址作为 conversation_url。记录返回的 experiment_id。可选的 executor_model、max_reworks 和 deadline_at 沿用现有语义，网页审查模型在 ChatGPT 的模型选择器内选择。
3. 在 **Chrome 所在电脑**启动接续。此机有 Chrome 权限的 Codex 负责收发，服务器负责执行实验。

例如，可以告诉网页 ChatGPT：

> 用 GPT Bridge 在我指定的项目启动“ChatGPT 网页接续”实验，绑定我贴出的当前对话地址。第一阶段运行三组基线，验收时核对三份结果文件里的种子和指标。第二阶段计算均值，验收时从三个原始值复算。每阶段允许返工一次。请返回实验号。

### 使用桌面 Codex

在这个仓库的工作目录中打开桌面 Codex，通过 @ 菜单选中已连接的 Chrome，并告诉它：

> 用 $bridge-chrome-relay 接续实验。对话地址是 …，实验号是 …，Bridge 的 SSH 别名是 …。请持续到实验完成、停止或需要我决定。

同机实验可省略 SSH 别名。操作说明位于 [.agents/skills/bridge-chrome-relay/SKILL.md](../.agents/skills/bridge-chrome-relay/SKILL.md)。通过 wheel 或 uv tool 安装的用户可以运行 `codex-chatgpt-bridge chrome-skill-path` 找到随包提供的同一文件，让桌面 Codex 读取该路径。保持 Mac 唤醒、Chrome 已登录和桌面对话运行。重新打开桌面对话后，可以用相同的实验号和地址恢复。

### 使用有 Chrome 工具权限的独立 CLI

如果本机单独启动的 codex exec 能访问 Chrome，可以在终端运行以下命令。将占位符替换为实际值，同机运行时省略 --ssh。

```bash
codex-chatgpt-bridge chrome-relay --conversation 'https://chatgpt.com/c/<UUID>' --experiment '<实验号>' --ssh '<主机别名>'
```

CLI 会自动轮询，收到完成、停止或暂停状态后退出。桌面扩展已连接时，独立 CLI 仍可能缺少浏览器权限，此时使用上面的桌面入口。两种入口读取同一份实验记录。

## 收发与恢复

第一条消息要求网页 ChatGPT 调用 experiment_status 并回传本轮回执。Bridge 核对成功后才启动第一阶段。阶段验收会等执行回合和本轮登记的后台作业结束。网页 ChatGPT 通过 Bridge 读取执行报告、作业结果、日志和获准读取的产物，返回 pass、rework 或 blocked。状态卡片显示当前在等待后台作业、Chrome 发送还是网页答复。遇到需要人工批准的操作，仍在原卡片处理。

网络中断后，接续程序优先在同一对话查找带任务号的原消息。发送结果不明确时只观察，避免重复发信。若确认原消息确实没有发出，卡片中可取得当前交接任务号，在原命令后加上 `--retry-unsent '<交接任务号>'` 执行一次，再继续接续。已停止、已过期的回合或旧网页回复无法放行下一阶段。

网页答复必须对应当前交接任务号和回执。网页中需要实际检查的文件应能通过该项目现有的读取授权打开。桌面收发端只传实验标识和回信，授权和执行设置由现有 Bridge 管理。
