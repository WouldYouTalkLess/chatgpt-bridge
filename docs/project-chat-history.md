# 在 ChatGPT 中按项目查阅 Codex 历史对话

这项扩展为现有 bridge 新增三个只读 MCP 工具。比如，要回顾某个信道模型的选型，可以先搜关键词，再用命中的会话 ID 和轮次 ID 读取当时的提问与回答。数据来自运行 bridge 的这台机器上、同一系统用户的 Codex 历史。

## 实施步骤

1. **确定哪些项目可以查询。** 在 bridge 配置增加 `history_projects`，默认是空列表。管理员在本机设置项目目录。每次列举、搜索、读取和翻页都按规范化后的绝对工作目录鉴权。子目录需要单独授权。对于分支会话，bridge 会核对其上游会话也属于同一项目。文件授权、命令执行权限及委派模式各自沿用原配置。
2. **接入本机的 Codex App Server。** 每个 MCP 请求通过标准输入输出连接一个短时的 `codex app-server`。先用 `thread/list` 和不带正文的 `thread/read` 核对元数据，再用 `thread/items/list` 读取分页历史。旧格式优先使用 `thread/turns/list`，必要时通过单次大小受限的 `thread/read` 兼容。连接关闭后子进程退出。允许调用的方法仅包括初始化和上述查询。[Codex App Server 协议](https://learn.chatgpt.com/docs/app-server)
3. **筛选和遮盖文本。** 仅输出用户输入的文字与助手回复；过滤独立的推理记录、工具调用、命令输出、附件内容和已识别的自动注入上下文。桥接认证值、常见 API 密钥、Bearer 凭据、私钥块等会先替换为 `[REDACTED]`，再检索、截取摘要或拆分长消息。普通正文里未标记的机密文字仍可能被读到。
4. **让查询可以接续。** 三个工具共享项目检查和游标逻辑。每页最多 20 条。长消息每段至多 4,000 个字符，每次读取最多 16,000 个正文字符。全项目搜索在本机分批扫描脱敏正文，一次至多扫描 12 批。游标仅保存在 bridge 内存中，绑定项目、会话、轮次、排序及搜索条件，有效期 10 分钟。重启或过期后从第一页重新查询。
5. **验证后部署。** 用独立的测试配置检查默认关闭、按项目授权、归档、跨项目 ID 拒绝、同项目轮次定位、搜索续页、旧格式及密钥遮盖。在现有 bridge 虚拟环境里安装这个版本，启用项目并重启原有服务。随后通过实际 MCP 入口验证工具发现、正文检索与读取。

## 配置和使用

在已经部署本扩展且使用 `gpt-bridge` 管理服务的机器上运行以下命令。第一条命令会替换完整的历史项目列表。可在同一条命令中列出多个目录；省略所有目录可关闭历史接口。

```bash
codex-chatgpt-bridge set-history-projects /home/zhouhao/sionna_sim
gpt-bridge restart
```

在 ChatGPT 的应用设置中刷新已连接 bridge 的工具列表，然后在对话中选择该应用。只有一个授权项目时可以省略 `project`。授权多个项目时传项目的绝对路径。

| 工具 | 输入 | 结果 |
| --- | --- | --- |
| `codex_history_list` | 可选 `project`、`archived`、`order`、`limit`、`cursor` | 会话 ID、脱敏标题、创建与更新时间 |
| `codex_history_search` | 必填 `query`，可选 `session_id` 及列表工具的各个参数 | 每条命中消息的第一个匹配片段、角色、会话 ID、轮次 ID 和消息 ID |
| `codex_history_read` | 必填 `session_id`，可选 `turn_id`、`project`、`order`、`limit`、`cursor` | 用户或助手的消息文字、角色、轮次与消息 ID、字符偏移量及后续分段标志 |

- 要回看某次讨论，可让 ChatGPT “在这个项目的 Codex 历史里搜索‘信道模型’，读取命中的轮次，总结当时的选择和依据”。
- 先搜普通会话。要在归档中查同一个词，另调一次搜索并指定 `archived=true`。指定 `session_id` 时直接读取或检索该会话，普通与归档会话均支持。
- 搜索按字面匹配，英文忽略大小写。搜索结果中的 `session_id` 与 `turn_id` 可直接传给读取工具。要从头阅读全文，使用 `order="asc"` 并沿 `next_cursor` 翻页。
- 一页结果为空而 `next_cursor` 仍有值时，使用相同筛选条件继续查询。末页的 `next_cursor` 为 `null`。
