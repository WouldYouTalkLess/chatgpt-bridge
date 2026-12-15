# GPT Bridge Terminal

在 Mac 的终端里查看 GPT Bridge 任务和后台作业。客户端通过 SSH 读取现有 GPT Bridge 服务上的只读总览，显示任务和后台作业名称。任务或后台作业结束时，客户端通过 macOS 的 `osascript` 调用通知中心。

## 在 Mac 上运行

将归档解压到 Mac，然后在解压后的目录中运行。Apple 芯片选 `arm64`，Intel 选 `amd64`。把示例中的 `58` 替换成你在 macOS `~/.ssh/config` 中用于 Bridge 的 SSH 别名。

```bash
./gpt-bridge-terminal-darwin-arm64 --host 58
```

服务器需要 GPT Bridge 0.7.1 或更新版本，运行现有服务，并提供 `~/.local/bin/codex-chatgpt-bridge`。SSH 使用已有的非交互认证，服务器密钥须登记在 Mac 的 known_hosts 中。Bridge 认证令牌留在服务器上。

如果某台服务器仍在用旧版 Bridge，可在该服务器已有 Console 启动器的情况下显式传入 `--launcher gpt-bridge-console-mcp-0.2.0`。

直接命令作业没有父任务，单独显示在主列表中。委托任务下的后台作业默认收起。选中带有 ▸ 的任务，按 `Enter` 或右方向键在任务下方展开作业。用上下键在同一列表中选中作业查看详情，按左方向键回到父任务，再按一次即可收起。选中父任务时也可以用 `Enter` 切换展开和收起。按 `a` 筛选进行中的任务和仍有后台作业运行的父任务。

任务列表的「最近活动」列使用 Bridge 总览返回的时间。选中任务后，详情区会显示最近的公开进展及其时间，以及最后一次记录的工具开始或结束事件。宽窗口的详情在右侧，较窄的窗口会把详情放到列表下方。活动详情需要服务器运行 GPT Bridge 0.7.4 或更新版本。旧版快照仍可显示任务状态和作业。

按 `r` 立即刷新，按 `q` 退出。默认每 5 秒拉取一次，连接中断后自动重试。传入 `--once` 可读取一次并输出文本。

## 验证通知

在已登录 macOS 图形桌面的本机终端运行。

```bash
./gpt-bridge-terminal-darwin-arm64 --test-notification
```

通知是否显示横幅由 macOS 的「系统设置 → 通知」和专注模式决定。客户端运行时会显示完成、失败、取消等状态。首次快照内已结束的条目不会发通知。后台作业单独跟踪，Codex 回合结束后仍在执行的作业会在其自身结束时通知。用 `--no-notify` 可以只保留终端显示。

客户端关闭或 Mac 睡眠时暂停监控。通知基于 Bridge 总览的可见窗口，两个快照之间发生并移出该窗口的任务可能漏报。旧 Console 快照缺少部分完成时间，客户端在该模式下使用最后活动时间判断首次看到的完成记录。

## 从源码构建

安装 Go 1.24 或更新版本，然后从 Bridge 仓库根目录运行以下命令。

```bash
cd terminal
go test ./...
go build -trimpath -o gpt-bridge-terminal .
```
