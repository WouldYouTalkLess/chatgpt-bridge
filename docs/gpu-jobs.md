# Linux GPU 作业

Bridge 0.11.0 在 `command_run`、`command_start` 和 Codex 会话内的 `project_job_start` 增加了可选参数。省略参数时仍走 Codex App Server。原生 Codex 的普通终端命令和其他项目不会自动得到 GPU。

## 本机配置

服务账号需要可用的 NVIDIA Linux 驱动、`/usr/bin/nvidia-smi`、可创建用户命名空间的 `/usr/bin/bwrap`（支持 `--bind-fd`、`--ro-bind-fd`）、systemd 用户服务及已安装依赖的 Python 环境。使用 `full` 工具配置并启用 Codex 任务。仅在服务端将以下顶层配置放在第一个 TOML 表之前。已有同路径 grant 时直接调整该条，避免重复。

```toml
gpu_projects = ["/srv/projects/vision"]
gpu_runtime = "/opt/envs/vision"
gpu_read_paths = ["/srv/data/scenes", "/srv/models/detector.pt"]

[[grants]]
path = "/srv/projects/vision"
read = true
write = true
execute = true
```

项目、环境和可选依赖均使用真实绝对路径。只启用可信项目。所有 GPU 项目共享同一运行环境和依赖清单。清单中的目录连同子目录都可读，避免包含凭据和服务套接字。根目录和依赖不能互相包含。清空 `gpu_projects` 可撤销授权，运行中的作业也会重新核验。部署后刷新客户端工具定义，确认两个命令的参数已更新。

## 在 ChatGPT 中使用

先用 `gpu_status` 查看主机上的显卡与负载。选定有使用权、显存和负载合适的物理卡，再调用 `command_run`。例如在物理卡 2 上验证 CUDA。

```json
{
  "cwd": "/srv/projects/vision",
  "argv": ["python", "-c", "import torch; print(torch.cuda.device_count(), torch.cuda.get_device_name(0))"],
  "execution_mode": "gpu",
  "gpu_ids": [2],
  "timeout_s": 45,
  "idempotency_key": "vision-gpu-check-1"
}
```

- `gpu_ids` 使用主机编号，必填且不可重复。Bridge 核对 UUID 和设备节点，按请求顺序设置 CUDA 可见设备。单卡程序使用 `cuda:0`，不要在脚本内再次设置物理索引。
- 长任务改用 `command_start` 并指定独立的重试键。交互、输出、查询、停止与[普通命令](direct-tools.md)相同。更换卡、启动新实验或有意重跑时换键。作业记录会显示所选编号。
- 委托 Codex 时明确要求用 `project_job_start` 并传同样的两个参数。此工具沿用会话目录和原有任务时限，支持 `:workspace`、`:read-only` 和未指定的原生配置。只读会话只读挂载项目。评审会话仍不能启动作业。
- 相同账本中，同一张卡不能被两个活动 GPU 作业同时预订。Bridge 不调度主机外部进程，不保证独占物理显卡或显存。GPU 初始化不成功时先检查任务日志、驱动、权限和空闲显存。

## 执行范围

显式 GPU 模式是独立的本地执行策略。经授权的客户端可以执行指定项目中的任意程序。直接命令的项目目录可写，项目根部的 Git 和 Codex 等配置目录受保护。任务使用临时 HOME 和独立网络、进程、IPC 命名空间，仅读取所选运行环境、系统库、驱动信息和配置的依赖。不会继承宿主的令牌、代理或整个用户目录。将需要保留的输出写到项目内。程序如需其他权重或数据，请先在主机准备好，再单独配置只读路径。

策略控制设备节点和挂载范围，不提供 GPU 算力配额或对不可信多租户的硬件隔离。缺少授权、指定显卡或隔离支持时，作业会失败。Bridge 不会自动改用普通宿主命令。仅调用 `gpu_status` 可以查询主机状态，无法证明某个任务能访问显卡。
