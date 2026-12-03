from __future__ import annotations

from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config
from codex_chatgpt_bridge.gateway import BridgeError, LocalGateway


@pytest.mark.asyncio
async def test_read_file_requires_read_grant(tmp_path: Path) -> None:
    approved = tmp_path / "approved"
    approved.mkdir()
    note = approved / "note.md"
    note.write_text("hello bridge", encoding="utf-8")
    gateway = LocalGateway(
        BridgeConfig(grants=[BridgeGrant(path=approved, read=True, write=False, execute=False)])
    )

    result = await gateway.read_file(path=str(note))

    assert result["text"] == "hello bridge"


@pytest.mark.asyncio
async def test_read_file_denies_outside_grant(tmp_path: Path) -> None:
    gateway = LocalGateway(BridgeConfig(grants=[BridgeGrant(path=tmp_path / "approved")]))

    with pytest.raises(BridgeError, match="not inside an approved grant"):
        await gateway.read_file(path=str(tmp_path / "outside.txt"))


@pytest.mark.asyncio
async def test_write_file_requires_write_grant(tmp_path: Path) -> None:
    approved = tmp_path / "approved"
    approved.mkdir()
    read_only = LocalGateway(
        BridgeConfig(grants=[BridgeGrant(path=approved, read=True, write=False, execute=False)])
    )

    with pytest.raises(BridgeError, match="write is not allowed"):
        await read_only.write_file(path=str(approved / "new.txt"), content="nope")

    writable = LocalGateway(
        BridgeConfig(grants=[BridgeGrant(path=approved, read=True, write=True, execute=False)])
    )
    result = await writable.write_file(path=str(approved / "new.txt"), content="ok")

    assert result["bytes"] == 2
    assert (approved / "new.txt").read_text(encoding="utf-8") == "ok"


@pytest.mark.asyncio
async def test_full_delegate_can_read_and_write_outside_grants(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret_named = outside / ".env"
    secret_named.write_text("full access", encoding="utf-8")
    gateway = LocalGateway(BridgeConfig(trust_mode="full_delegate", grants=[]))

    read_result = await gateway.read_file(path=str(secret_named))
    write_result = await gateway.write_file(path=str(outside / "new.txt"), content="ok")

    assert read_result["text"] == "full access"
    assert write_result["bytes"] == 2
    assert (outside / "new.txt").read_text(encoding="utf-8") == "ok"


@pytest.mark.asyncio
async def test_runtime_mode_and_grant_tools_persist_to_config(tmp_path: Path) -> None:
    config_path = tmp_path / "bridge.toml"
    grant_path = tmp_path / "project"
    grant_path.mkdir()
    gateway = LocalGateway(BridgeConfig(), config_path=config_path)

    mode_result = await gateway.set_bridge_mode(mode="full_delegate")
    grant_result = await gateway.grant_path(
        path=str(grant_path),
        name="project",
        read=True,
        write=True,
        execute=True,
    )
    revoke_result = await gateway.revoke_grant(path=str(grant_path))

    loaded = load_config(config_path)
    assert mode_result["trust_mode"] == "full_delegate"
    assert grant_result["grant"]["write"] is True
    assert revoke_result["removed"] is True
    assert loaded.trust_mode == "full_delegate"
    assert loaded.grants == []


@pytest.mark.asyncio
async def test_grant_path_defaults_to_read_only(tmp_path: Path) -> None:
    grant_path = tmp_path / "project"
    grant_path.mkdir()
    gateway = LocalGateway(BridgeConfig(), config_path=tmp_path / "config.toml")

    result = await gateway.grant_path(path=str(grant_path))

    assert result["grant"]["read"] is True
    assert result["grant"]["write"] is False
    assert result["grant"]["execute"] is False


@pytest.mark.asyncio
async def test_codex_task_run_requires_execute_grant(tmp_path: Path) -> None:
    gateway = LocalGateway(
        BridgeConfig(
            enable_codex_tasks=True,
            grants=[BridgeGrant(path=tmp_path, read=True, write=True, execute=False)],
        ),
        config_path=tmp_path / "config.toml",
    )

    with pytest.raises(BridgeError, match="denies"):
        await gateway.codex_task_run(prompt="say hi", cwd=str(tmp_path))


@pytest.mark.asyncio
async def test_codex_task_run_disabled_by_default(tmp_path: Path) -> None:
    gateway = LocalGateway(
        BridgeConfig(grants=[BridgeGrant(path=tmp_path, read=True, write=True, execute=True)]),
        config_path=tmp_path / "config.toml",
    )

    with pytest.raises(BridgeError, match="disabled"):
        await gateway.codex_task_run(prompt="say hi", cwd=str(tmp_path))


@pytest.mark.asyncio
async def test_session_registration_is_immediate(tmp_path: Path) -> None:
    gateway = LocalGateway(
        BridgeConfig(trust_mode="full_delegate", enable_codex_tasks=True),
        config_path=tmp_path / "config.toml",
    )
    receipt = await gateway.codex_session_start(prompt="inspect repo", cwd=str(tmp_path))
    assert receipt["status"] == "queued" and receipt["codex_session_id"] is None
    sessions = await gateway.codex_session_list()
    assert sessions["sessions"][0]["last_task_id"] == receipt["task_id"]
