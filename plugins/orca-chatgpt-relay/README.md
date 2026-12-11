# ChatGPT 闭环 · Orca 插件

在 Mac 的 Orca 内置浏览器打开要接收通知的 ChatGPT 对话，确认能选择 GPT Bridge。点击底部的 **ChatGPT 闭环**，也可以在插件面板点 **绑定当前对话**。初次绑定需要一个带永久网址的对话。绑定会记住 SSH 主机、工作区和浏览器身份；默认主机为 `82`，可在插件设置中更改新绑定使用的别名。

请在该 ChatGPT 对话里用 GPT Bridge 启动实验，使用 `experiment_start` 的 `review_backend="chatgpt_chrome"` 和该对话的永久网址。每轮服务器 Codex 完成后，插件从 SSH 事件流收到通知，使用 Mac Bridge 生成的原文在绑定的对话里选择 GPT Bridge 并发送。ChatGPT 回读结果，按下一轮难度选择模型和推理强度，通过 `experiment_dispatch` 继续、暂停或结束。已绑定对话可以重复用于新实验。

Orca 启用插件后自动加载绑定。打开 Orca、Mac 保持唤醒且能连接 SSH 时可无人值守；恢复网络或重启 Orca 后会重新订阅仍有效的通知。插件等待服务器事件，空闲时没有模型调用。面板显示监听和投递状态。解除绑定会停止该对话的 Mac 端监听；要停止服务器实验，可在 ChatGPT 中暂停或结束它。

### 安装

Mac 需要 Orca 1.4.305 或以上、已安装的 Bridge CLI（默认 `~/.local/bin/codex-chatgpt-bridge`），以及可以免交互连接实验服务器的 SSH 别名。远端 Bridge 需要提供 `chrome-events` 与闭环实验接口。可在插件设置里指定两个 CLI 的绝对路径。从 Bridge 项目根目录运行 `orca plugin install ./plugins/orca-chatgpt-relay`，再按 Orca 显示的指纹批准这个版本。Orca 以当前 Mac 用户身份运行插件。停用和卸载都可以在 Orca 的插件设置中完成。

### 遇到待核对

若浏览器有草稿或正在生成回复，等输入框空闲后会自动重试。页面需要登录时，在原浏览器身份中登录。发现发送结果不确定时，插件只查找同时含任务号和回执的用户消息。若对话很长，请加载相关时段的历史。只有亲自确认通知确实缺失时，才在插件面板对相应任务点 **重试投递** 并确认。ChatGPT 提示工具授权时，请在原对话处理。
