# 直接调用本机工具

Linux 上使用默认配置即可调用 `command_run`、`command_start` 和 `command_stdin`。更新 Bridge 服务后刷新客户端的工具列表，用 `bridge_status` 确认三个接口都已出现。[12 个接口的源码审计和验证范围](direct-tools-audit.md)

需要指定显卡时，请参阅 [GPU 作业](gpu-jobs.md)。下面的权限说明适用于默认的 `execution_mode="codex"`。

## 执行权限

已认证的客户端传入已存在目录的绝对路径 `cwd` 和参数数组 `argv`。Bridge 在该目录启动本机 Codex App Server，通过 `command/exec` 执行命令。直接作业不创建会话或启动模型。自 0.13.0 起，普通命令和执行委托默认使用可联网的 Codex 工作区沙箱，允许写入当前项目根部已有的 `.git` 目录。显式的本机 Codex 沙箱、权限配置及管理限制优先。评审委托不追加这些权限。后台作业沿用服务的 Codex 配置目录和 PATH，其他运行环境来自 systemd 用户服务，可能与登录终端不同。

- 需要操作 Git 时，请将 `cwd` 指向仓库根目录。允许创建 Git 锁、更新索引和引用、修改仓库配置和钩子。不会跟随 `.git` 链接或指针文件追加对外部 Git 目录的写权限。私有仓库仍需有效认证。
- 联网的任务可以将其可读的数据发送到外部，也可以访问服务账号能够连接的本地服务。请仅向可信客户端授权。普通命令沿用本机 Codex 的其余路径保护。
- 直接命令不需要项目名单或 Bridge 的读、写、执行授权。即便文件工具的授权列表为空，命令也能访问本机 Codex 允许的数据。升级前设置的直接命令项目名单不再限制访问范围。
- `full` 模式下默认提供直接命令。切换到 `tool_profile = "delegate"` 可隐藏直接命令与文件工具，保留 Codex 委托。设置 `enable_codex_tasks = false` 会同时关闭委托和直接命令。
- 直接命令没有人工审批回合，也不会复用其他任务的临时批准。需要审批的操作请使用 `codex_delegate`。Bridge 的文件、Git 和产物查询工具仍遵循各自的文件授权。
- 持有连接凭据的客户端可以请求运行解释器和项目脚本。只将凭据交给可信客户端。参数数组会保存在本机作业库中。不要在参数、摘要或标准输入里放密钥。输出按行脱敏，无法保证识别所有敏感内容。

## 运行命令

### 短命令

用 `command_run` 传入以下参数。默认超时 15 秒，最长 60 秒。

```json
{
  "cwd": "/srv/projects/demo",
  "argv": ["/usr/bin/wc", "-l", "metrics.csv"],
  "timeout_s": 10,
  "idempotency_key": "count-metrics-1"
}
```

读取 `status`、`exit_code` 和 `output`。标准输出和错误合并，保留末尾 65536 个字符，超长单行会省略。返回 `job_id` 方便找回结果。重复请求沿用同一键，会等待原作业完成。主动重跑换新键。同步调用省略键会新建一次执行。

### 后台和交互命令

`command_start` 需要 systemd 用户服务、已保存的配置和稳定的 `idempotency_key`。默认超时一小时，最长一天。示例程序会回显收到的内容。

```json
{
  "cwd": "/srv/projects/demo",
  "argv": ["/bin/cat"],
  "interactive": true,
  "timeout_s": 120,
  "idempotency_key": "echo-1",
  "summary": "验证标准输入"
}
```

取回执中的 `job_id`，用 `project_job_status` 等到 `stdin_ready` 为真，再调用 `command_stdin`。

```json
{"job_id":"替换为实际编号","text":"hello\n","close":true}
```

输入为 UTF-8 管道，每次最多 8192 字符，换行需自行提供。可多次发送，最后用 `close` 关闭输入。仅适用于交互式直接作业，不提供 PTY。发送结果不确定时先检查日志，避免重复输入。

- `project_job_list` 按创建时间倒序分页，可传 `cwd`、`active_only`、`offset` 和 `limit`。页面给出 `next_offset`。直接作业的会话和任务编号为空，在新版终端客户端中单独列出。
- `project_job_logs` 用 `cursor` 读取增量日志。`project_job_result` 返回 `ready`、退出码和末尾输出。`project_job_cancel` 请求停止作业。
- 直接作业与委托作业共用两个作业名额。项目或父子目录冲突时，直接提交会被拒绝。系统不会为直接作业创建 Codex 会话。

## 文件、Git 和资源

| 工具 | 调用方式 |
| --- | --- |
| `list_directory` | 给出 `path`，按名称列出一层可读条目。用 `offset`、`limit` 翻页。 |
| `file_stat` | 给出 `path`，读取类型、字节数和修改时间。 |
| `artifact_list` | 给出结果目录 `path`，可传文件名模式 `pattern`，如 `*.csv`。递归返回可读文件的元数据，分页方式同上。 |
| `apply_patch` | 传入 `path`、`old_text`、`new_text`。在文件锁内替换唯一精确匹配，要求文件可读可写、UTF-8、单硬链接。保留原换行符，多行匹配可直接复制 `read_file` 的返回值。可用空字符串删除选中片段。 |
| `git_status` | `cwd` 指向带独立 `.git` 目录的工作区根目录。返回最多 500 条可读变更，状态两列对应暂存区与工作区。 |
| `git_diff` | 传 `cwd`，可选单个相对文件 `path`。默认比较工作区与索引，`staged=true` 比较索引与 HEAD。使用 `next_cursor` 翻页。 |
| `system_status` | 无参数，查看 CPU 数量、负载均值、内存和根分区空间。 |
| `gpu_status` | 无参数，通过 `nvidia-smi` 查看 NVIDIA GPU 利用率、显存和温度。工具或设备不可用时返回 `available=false`。 |

目录枚举跳过符号链接，递归查询跳过 `.git`、`.venv`、`node_modules` 和 `__pycache__`，单次扫描最多 50000 个条目。Git 查询使用独立的临时配置，忽略子模块和自定义过滤器。重命名显示为删除和新增。此版本不支持使用 `.git` 指针文件的关联工作树。
