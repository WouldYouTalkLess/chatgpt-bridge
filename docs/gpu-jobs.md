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

项目、环境和可选依赖均使用真实绝对路径。所有 GPU 项目共用默认解释器和依赖清单。当前项目与依赖目录不能互相包含。清空 `gpu_projects` 可撤销授权，运行中的作业也会重新核验。

## 跨项目读取和多个环境

0.12.0 增加了 `gpu_shared_reads`，默认关闭。启用时需要 `trust_mode = "restricted"` 和 `global_read = true`。后者还会扩大 Bridge 直接文件工具的读取范围。下面的配置让 vision 项目可以读取 simulation 项目和多个 Conda 环境。

```toml
global_read = true
gpu_shared_reads = true
gpu_projects = ["/srv/projects/vision"]
gpu_runtime = "/opt/conda/envs/vision"
gpu_read_paths = ["/opt/conda/envs", "/srv/models", "/srv/datasets"]
global_read_exclude = ["/srv/datasets/private"]

[[grants]]
path = "/srv/projects/vision"
read = true
write = true
execute = true

[[grants]]
path = "/srv/projects/simulation"
read = true
```

- 只有显式列入 `gpu_projects` 且已有相应授权的项目能启动 GPU 作业。其他可读目录授权自动以只读方式挂载，即使原授权可写。
- `gpu_read_paths` 挂载完整的可信目录或文件。新模型、数据集和环境自动可读，无需逐项登记。默认 `python` 使用 `gpu_runtime`。传 `argv=["/opt/conda/envs/other/bin/python", "train.py"]` 可运行另一个环境的解释器。这不会执行 Conda 激活脚本，依赖 `PATH` 或 `CONDA_PREFIX` 的程序应自行设置相应变量。
- 保留 `global_read_exclude`、禁止读取的子授权、已登记 Conda 环境的令牌及状态排除项，并保护其他只读项目根部的 Git 和凭据目录。共享树内的显式排除项应指向实际存在的路径。无法安全挂载时作业失败。
- 程序可读到共享目录中的其他内容，包含嵌套文件和新增文件。服务不递归扫描或识别凭据。只共享可信目录，私密内容和服务套接字应放在共享范围之外。
- 共享挂载或排除项变化时，受影响的运行中作业会停止。普通命令和显卡选择方式保持不变。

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

显式 GPU 模式是独立的本地执行策略。经授权的客户端可以执行指定项目中的任意程序。从 0.13.0 起，可写作业可以写入当前项目的 `.git` 目录。其他项目的 Git 元数据和当前项目的 `.codex`、`.agents` 等仍受保护。只读作业不会获得 Git 写权限。作业默认使用宿主网络，可访问外部和本机服务，能将挂载的数据发送到网络。程序使用临时 HOME 和独立的进程、IPC 命名空间，只读挂载系统 DNS 配置、公共 CA 证书和驱动信息。不会自动继承宿主的代理变量、Git 身份或 SSH 密钥。将需要保留的输出写到项目内。

策略控制设备节点和挂载范围，不提供 GPU 算力配额或对不可信多租户的硬件隔离。缺少授权、指定显卡或隔离支持时，作业会失败。Bridge 不会自动改用普通宿主命令。仅调用 `gpu_status` 可以查询主机状态，无法证明某个任务能访问显卡。
