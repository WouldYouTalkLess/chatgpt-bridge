"""Opt-in Linux GPU runner. Keep host paths and device mounts under local policy."""

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

from .security import SENSITIVE_NAMES, SENSITIVE_SEGMENTS, private_global_path, read_exclusions
from .task_store import TaskError

BWRAP = "/usr/bin/bwrap"
SMI = "/usr/bin/nvidia-smi"
PROTECTED = SENSITIVE_NAMES | SENSITIVE_SEGMENTS | {".git", ".codex", ".agents", ".config"}
SYSTEM = (
    "/usr",
    "/bin",
    "/lib",
    "/lib64",
    "/sbin",
    "/sys/devices",
    "/sys/bus/pci",
    "/sys/class/drm",
    "/sys/module",
    "/sys/dev/char",
    "/sys/bus/cpu",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/etc/nsswitch.conf",
    "/etc/ssl/certs",
    "/etc/ld.so.cache",
    "/etc/alternatives",
    "/etc/glvnd",
    "/etc/nvidia",
    "/etc/fonts",
    "/etc/localtime",
    "/etc/OpenCL",
    "/etc/vulkan",
)


def _outermost(paths):
    """Deduplicate mounts, e.g. the default Python environment inside envs/."""
    return sorted(str(path) for path in paths if paths.isdisjoint(path.parents))


def _shared_reads(cfg, root):
    """Reuse readable project grants without sharing their write permissions."""
    if not cfg.global_read or cfg.trust_mode != "restricted":
        raise TaskError("Shared GPU reads require restricted global_read")
    denied = {g.resolved_path for g in cfg.grants if not g.read}
    blocked = read_exclusions(cfg) | denied
    if private_global_path(root, blocked) or any(p.is_relative_to(root) for p in blocked):
        raise TaskError("GPU project overlaps an excluded location")

    inputs = {cfg.gpu_runtime, *cfg.gpu_read_paths}
    for grant in cfg.grants:
        path = grant.resolved_path
        if not grant.read or path.is_relative_to(root) or not path.is_dir():
            continue
        if grant.path.expanduser() != path:
            raise TaskError("Shared GPU project grants must be canonical")
        if not private_global_path(path, blocked):
            inputs.add(path)

    for path in inputs:
        if private_global_path(path, blocked):
            raise TaskError("GPU mount overlaps an excluded location")

    # Mask existing local denials under a trusted tree. No recursive scanning.
    hidden = {p for p in blocked if not inputs.isdisjoint(p.parents)}
    if any(not p.exists() for p in hidden & (denied | set(cfg.global_read_exclude))):
        raise TaskError("Cannot mask a missing exclusion inside a shared GPU mount")
    for base in inputs:
        if base.is_dir():
            hidden.update(
                base / name for name in PROTECTED | {".codex-chatgpt-bridge"} if "/" not in name
            )
    return inputs, _outermost({p for p in hidden if p.exists()})


def gpu_policy(cfg, cwd, ids, *, read_only=False):
    """Re-evaluate the local opt-in on admission and during supervision."""
    root = Path(cwd)
    if sys.platform != "linux" or root not in cfg.gpu_projects:
        raise TaskError("GPU mode requires an explicitly enabled Linux project root")
    grant = cfg.grant_for(root)
    if not (
        grant
        and grant.resolved_path == root
        and grant.read
        and grant.execute
        and (read_only or grant.write)
    ):
        raise TaskError("GPU project grant must allow reading, execution and requested writes")
    if any(
        g.resolved_path != root
        and g.resolved_path.is_relative_to(root)
        and (not g.read or not g.execute or not (read_only or g.write))
        for g in cfg.grants
    ):
        raise TaskError("GPU project contains a restricted subdirectory")
    runtime = cfg.gpu_runtime
    if not runtime or not (runtime / "bin/python").is_file():
        raise TaskError("GPU Python runtime unavailable")
    inputs = {runtime, *cfg.gpu_read_paths}
    if cfg.gpu_shared_reads:
        inputs, hidden = _shared_reads(cfg, root)
    for path in (root, *inputs):
        if (
            not path.is_absolute()
            or path == Path("/")
            or path != path.resolve()
            or not (path.is_dir() or path.is_file())
            or Path.home().is_relative_to(path)
            or path in {Path("/tmp"), Path("/var"), Path("/opt"), Path("/srv")}
            or path.is_relative_to("/tmp/home")
            or any(
                path.is_relative_to(p) for p in ("/proc", "/sys", "/dev", "/etc", "/usr", "/run")
            )
            or any(p in PROTECTED or p == ".codex-chatgpt-bridge" for p in path.parts)
        ):
            raise TaskError("GPU mounts require canonical, non-sensitive local paths")
        if not cfg.gpu_shared_reads and any(
            path.is_relative_to(x) or x.is_relative_to(path) for x in cfg.global_read_exclude
        ):
            raise TaskError("GPU mount overlaps an excluded location")
        if path != root and (path.is_relative_to(root) or root.is_relative_to(path)):
            raise TaskError("GPU dependencies must be outside the project")
    if root in inputs or not root.is_dir() or not os.access(BWRAP, os.X_OK):
        raise TaskError("GPU project or bubblewrap unavailable")
    policy = {
        "gpu_ids": ids,
        "runtime": str(runtime),
        "read_paths": list(map(str, cfg.gpu_read_paths)),
        "read_only": read_only,
    }
    if cfg.gpu_shared_reads:
        policy.update(mounts=_outermost(inputs), hidden=hidden)
    return policy


def device_info(ids):
    """nvidia-smi indices, kernel minor numbers and CUDA ordinals need not agree."""
    try:
        data = subprocess.check_output(
            [SMI, "--query-gpu=index,uuid,pci.bus_id", "--format=csv,noheader"],
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"},
        )
        found = {}
        for line in data.splitlines():
            index, uuid, bus = (s.strip() for s in line.split(","))
            if int(index) not in ids:
                continue
            if not re.fullmatch(r"GPU-[a-fA-F0-9-]{36}", uuid) or not re.fullmatch(
                r"[a-fA-F0-9]{4,8}:[a-fA-F0-9]{2}:[a-fA-F0-9]{2}\.[0-7]", bus
            ):
                raise ValueError
            pci = bus[-12:].lower()
            info = Path("/proc/driver/nvidia/gpus", pci, "information").read_text()
            record = dict(line.split(":", 1) for line in info.splitlines() if ":" in line)
            if record["GPU UUID"].strip() != uuid:
                raise ValueError
            minor = int(record["Device Minor"])
            found[int(index)] = (uuid, minor, pci)
        return [found[i] for i in ids]
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise TaskError("Requested GPU unavailable or NVIDIA device mapping failed") from exc


def _bind(args, option, path):
    args.extend([option, str(path), str(path)])


def _devices(args, devices):
    nodes = [Path("/dev/nvidiactl"), Path("/dev/nvidia-uvm")]
    if Path("/dev/nvidia-modeset").is_char_device():
        nodes.append(Path("/dev/nvidia-modeset"))
    for _, minor, pci in devices:
        nodes.append(Path(f"/dev/nvidia{minor}"))
        for suffix in ("render", "card"):
            link = Path("/dev/dri/by-path", f"pci-{pci}-{suffix}")
            if link.exists():
                node = link.resolve(strict=True)
                if re.fullmatch(r"/dev/dri/(card|renderD)\d+", str(node)):
                    nodes.append(node)
    for node in nodes:
        if not node.is_char_device() or node.is_symlink():
            raise TaskError("GPU device missing")
        _bind(args, "--dev-bind", node)


def _mount(args, stack, path, option):
    # bwrap consumes and closes --bind-fd descriptors before starting the job.
    # Passing /proc/self/fd/N as a regular source would leak the original FD.
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    source = f"/proc/self/fd/{fd}"
    mode = os.fstat(fd).st_mode
    if os.readlink(source) != str(path) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
        raise TaskError("GPU mount changed before launch")
    args.extend([option + "-fd", str(fd), str(path)])
    return fd


def build_command(root, argv, policy, devices, stack):
    runtime = policy["runtime"]
    env = {
        "PATH": f"{runtime}/bin:/usr/bin:/bin",
        "CONDA_PREFIX": runtime,
        "HOME": "/tmp/home",
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "CUDA_VISIBLE_DEVICES": ",".join(uuid for uuid, _, _ in devices),
    }
    args = [
        BWRAP,
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/tmp/home",
    ]
    for name in SYSTEM:
        if Path(name).exists():
            _bind(args, "--ro-bind", name)
    _devices(args, devices)
    paths = policy.get("mounts", (runtime, *policy["read_paths"]))
    fds = [_mount(args, stack, path, "--ro-bind") for path in paths]
    fds.append(_mount(args, stack, root, "--ro-bind" if policy["read_only"] else "--bind"))
    protected = [root / name for name in sorted(PROTECTED) if "/" not in name]
    protected.extend(map(Path, policy.get("hidden", ())))
    for target in protected:
        if target.is_symlink() or (target.exists() and target.resolve() != target):
            raise TaskError("GPU protected mount must not follow a symlink")
        if target == root / ".git" and target.is_dir() and not policy["read_only"]:
            continue
        if target.is_dir():
            args += ["--tmpfs", str(target), "--remount-ro", str(target)]
        elif target.is_file():
            args += ["--ro-bind", "/dev/null", str(target)]
        elif target.exists() or target.parent != root:
            raise TaskError("Missing or unsupported GPU protected mount")
    args.extend(["--chdir", str(root), "--", *argv])
    return args, env, fds


async def spawn_gpu_command(root, argv, policy, resources, *, input_socket=None):
    devices = await asyncio.to_thread(device_info, policy["gpu_ids"])
    with ExitStack() as stack:
        args, env, fds = build_command(root, argv, policy, devices, stack)
        proc = await asyncio.create_subprocess_exec(
            *args,
            env=env,
            pass_fds=fds,
            stdin=asyncio.subprocess.PIPE if input_socket else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    if input_socket:
        lock = asyncio.Lock()

        async def send(reader, writer):
            try:
                async with asyncio.timeout(5), lock:
                    text, close = json.loads(await reader.readline())
                    if not proc.stdin.is_closing():
                        proc.stdin.write(text.encode())
                        await proc.stdin.drain()
                        if close:
                            proc.stdin.close()
                            Path(input_socket).unlink(missing_ok=True)
                        writer.write(b"ok\n")
                        await writer.drain()
            except (OSError, ValueError, TimeoutError):
                pass
            finally:
                writer.close()

        try:
            server = await asyncio.start_unix_server(send, input_socket, limit=128000)
            resources.callback(server.close)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
    return proc
