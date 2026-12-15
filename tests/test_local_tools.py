import os
import subprocess

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, save_config
from codex_chatgpt_bridge.gateway import BridgeError, LocalGateway
from codex_chatgpt_bridge.mcp import call_tool, tool_definitions
from codex_chatgpt_bridge.task_tools import COMMAND_TOOLS, LOCAL_TOOLS


@pytest.fixture
def local(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    cfg = BridgeConfig(
        grants=[
            BridgeGrant(path=root, write=True, execute=True),
            BridgeGrant(path=root / "hidden", read=False),
        ]
    )
    path = tmp_path / "state/config.toml"
    save_config(cfg, path)
    return LocalGateway(cfg, config_path=path), root


async def test_local_registry_and_validation(local):
    g, root = local
    names = set((await g.bridge_status())["tools"])
    assert names == {
        t["name"] for t in tool_definitions(True) if t["_meta"]["openai/visibility"] == "public"
    }
    assert LOCAL_TOOLS.keys() | COMMAND_TOOLS.keys() <= names
    assert "project_job_list" in names
    tools = {t["name"]: t for t in tool_definitions(True)}
    for name in COMMAND_TOOLS.keys() | {"apply_patch"}:
        assert tools[name]["annotations"]["destructiveHint"]
    with pytest.raises(ValueError, match="Invalid arguments"):
        await call_tool(g, {"name": "command_run", "arguments": {"cwd": str(root), "argv": "ls"}})
    for kwargs in [
        {"enable_codex_tasks": False},
        {"enable_codex_tasks": True, "tool_profile": "delegate"},
    ]:
        assert not COMMAND_TOOLS.keys() & {t["name"] for t in tool_definitions(**kwargs)}
        limited = LocalGateway(BridgeConfig(**kwargs))
        for name in COMMAND_TOOLS:
            with pytest.raises(ValueError, match="unknown tool"):
                await call_tool(limited, {"name": name, "arguments": {}})


async def test_listing_and_patch(local):
    g, root = local
    (root / "hidden").mkdir()
    (root / "hidden/metrics.csv").touch()
    (root / ".env").touch()
    (root / "shortcut").symlink_to(g._config_path)
    (root / "data").mkdir()
    (root / "data/a.csv").write_text("ok")
    (root / os.fsdecode(b"invalid-\xff.csv")).touch()
    file = root / "main.txt"
    file.write_bytes(b"aaaa\r\nend")
    params = {"path": str(root), "limit": 1}
    page = (await call_tool(g, {"name": "list_directory", "arguments": params}))[
        "structuredContent"
    ]
    assert page["next_offset"] == 1 and page["entries"][0]["name"] == "data"
    page = await g.list_directory(**params, offset=1)
    assert page["next_offset"] is None and page["entries"][0]["name"] == "main.txt"
    artifacts = await g.artifact_list(path=str(root), pattern="*.csv")
    assert [e["name"] for e in artifacts["entries"]] == ["a.csv"]
    assert (await g.file_stat(path=str(file)))["size_bytes"] == 9
    for item in ["hidden", "shortcut", ".env"]:
        with pytest.raises(BridgeError):
            await g.file_stat(path=str(root / item))
    for old in ["aaa", "missing"]:
        with pytest.raises(BridgeError):
            await g.apply_patch(path=str(file), old_text=old, new_text="x")
        assert file.read_bytes() == b"aaaa\r\nend"
    with pytest.raises(BridgeError):
        await g.apply_patch(path=str(file), old_text="end", new_text="\0")
    original = (await g.read_file(path=str(file)))["text"]
    assert original == "aaaa\r\nend"
    await g.apply_patch(path=str(file), old_text=original, new_text=original.replace("end", "完"))
    assert file.read_bytes() == "aaaa\r\n完".encode()
    os.link(file, root / "duplicate")
    with pytest.raises(BridgeError):
        await g.apply_patch(path=str(file), old_text="完", new_text="new")


async def test_git_views(local):
    g, root = local

    def git(*args):
        subprocess.run(["git", "-C", root, *args], check=True, capture_output=True)

    git("init")
    for name in ["a b.txt", ".env", "hidden"]:
        (root / name).write_text("base\n")
    git("add", ".")
    git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "base")
    for name in ["a b.txt", ".env", "hidden"]:
        (root / name).write_text("staged " + name + "\n")
    git("add", ".")
    (root / "a b.txt").write_text("worktree\n")
    (root / "other").touch()
    git("config", "core.fsmonitor", "touch unsafe")
    assert (await g.git_status(cwd=str(root)))["changes"] == [
        {"path": "a b.txt", "status": "MM"},
        {"path": "other", "status": "??"},
    ]
    assert not (root / "unsafe").exists()
    staged = (await g.git_diff(cwd=str(root), staged=True))["diff"]
    assert "+staged a b.txt" in staged and ".env" not in staged and "hidden" not in staged
    page = await g.git_diff(cwd=str(root), limit=5)
    assert page["next_cursor"] == 5
    assert "+worktree" in (await g.git_diff(cwd=str(root), path="a b.txt", cursor=5))["diff"]
    for path in ["../outside", ".env", "hidden"]:
        with pytest.raises(BridgeError):
            await g.git_diff(cwd=str(root), path=path)

    # A tracked file becomes a directory. Requesting the original path must
    # not expand the diff to include a nested file excluded by the read policy.
    git("config", "--unset", "core.fsmonitor")
    (root / "a b.txt").unlink()
    (root / "a b.txt").mkdir()
    (root / "a b.txt/.env").write_text("excluded")
    git("add", "-A")
    with pytest.raises(BridgeError, match="additional paths"):
        await g.git_diff(cwd=str(root), path="a b.txt", staged=True)


async def test_resource_queries(local, monkeypatch):
    g, _ = local
    assert (await g.system_status())["disk_total_bytes"] > 0
    monkeypatch.setenv("PATH", "")
    assert not (await g.gpu_status())["available"]
    monkeypatch.setattr(
        "codex_chatgpt_bridge.local_tools.run_bounded",
        lambda *args: b"0, Example, 50, 123, 456, 40\n",
    )
    assert (await g.gpu_status())["gpus"][0]["name"] == "Example"
