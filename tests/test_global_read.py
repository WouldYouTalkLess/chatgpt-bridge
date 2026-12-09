import os

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant, load_config, save_config
from codex_chatgpt_bridge.gateway import BridgeError, LocalGateway
from codex_chatgpt_bridge.task_policy import orca_scope


@pytest.fixture
def site(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    config = tmp_path / "service" / "config.toml"
    env = tmp_path / "conda" / "envs" / "example"
    env.mkdir(parents=True)
    (env / "package.txt").write_text("package 1.2.3")
    cfg = BridgeConfig(
        global_read=True,
        enable_codex_tasks=True,
        grants=[BridgeGrant(path=project, read=True, write=True, execute=True)],
    )
    save_config(cfg, config)
    return LocalGateway(load_config(config), config_path=config), project, env


async def test_read_and_search_outside_keep_write_and_execution_local(site):
    g, project, env = site
    assert (await g.read_file(path=str(env / "package.txt")))["text"] == "package 1.2.3"
    assert (await g.search_files(query="package", root=str(env)))["matches"][0]["path"] == str(
        env / "package.txt"
    )
    assert not (await g.search_files(query="package"))["matches"]
    with pytest.raises(BridgeError):
        await g.write_file(path=str(env / "marker"), content="x")
    assert not (env / "marker").exists()
    await g.write_file(path=str(project / "ok"), content="ok")
    assert (await g.codex_session_start(cwd=str(env)))["permission_level"] == "native"


async def test_exclusions_and_read_false_apply_to_search_and_symlinks(site):
    g, project, env = site
    blocked = env / "blocked"
    blocked.mkdir()
    marker = blocked / "ordinary.txt"
    marker.write_text("blocked-fixture")
    (env / "alias").symlink_to(marker)
    custom = env / "private"
    custom.mkdir()
    (custom / "ordinary.txt").write_text("blocked-fixture")
    cfg = g.config
    cfg.grants.append(BridgeGrant(path=blocked, read=False))
    cfg.global_read_exclude.append(custom)
    save_config(cfg, g._config_path)
    for p in (marker, env / "alias", custom / "ordinary.txt", g._config_path):
        with pytest.raises(BridgeError):
            await g.read_file(path=str(p))
    assert not (await g.search_files(root=str(env), query="blocked-fixture"))["matches"]
    scope = orca_scope(str(project))
    p = g.check_scope(scope, inspect=True)
    assert p[str(blocked)] == p[str(custom)] == p[str(g._config_path)] == "deny"


async def test_exact_file_grant_can_write_without_granting_parent(site):
    g, _, env = site
    script = env / "package.txt"
    g.config.grants.append(BridgeGrant(path=script, write=True))
    save_config(g.config, g._config_path)
    await g.write_file(path=str(script), content="updated")
    assert script.read_text() == "updated"
    with pytest.raises(BridgeError):
        await g.write_file(path=str(script.with_name("other.txt")), content="other")


def test_global_reads_do_not_add_write_targets(site):
    g, project, env = site
    sub = project / "src"
    sub.mkdir()
    scope = {"cwd": str(project), "permission_level": "native"}
    assert g.check_scope(scope) == {}
    assert g.check_scope({"cwd": str(env), "permission_level": "native"}) == {}


async def test_public_api_cannot_expand_write_scope(site):
    from pydantic import ValidationError

    from codex_chatgpt_bridge.mcp import call_tool, tool_definitions

    gateway, project, env = site
    admin = {"set_bridge_mode", "grant_path", "revoke_grant"}
    assert admin.isdisjoint((await gateway.bridge_status())["tools"])
    assert admin.isdisjoint(t["name"] for t in tool_definitions(True, local_grant_admin=True))
    with pytest.raises(ValueError, match="unknown tool"):
        await call_tool(
            gateway, {"name": "grant_path", "arguments": {"path": str(env), "write": True}}
        )
    with pytest.raises(BridgeError, match="managed locally"):
        await gateway.set_bridge_mode(mode="full_delegate")
    with pytest.raises(ValidationError):
        BridgeConfig(global_read=True, trust_mode="full_delegate")
    original = env / "package.txt"
    alias = project / "linked"
    os.link(original, alias)
    with pytest.raises(BridgeError, match="single link"):
        await gateway.write_file(path=str(alias), content="x")
    assert original.read_text() == "package 1.2.3"
    nested = project / "a/b/out"
    await gateway.write_file(path=str(nested), content="123", create_parents=True)
    await gateway.write_file(path=str(nested), content="4")
    assert nested.read_text() == "4"


def test_protected_state_directory_needs_one_native_mount(site):
    gateway, project, _ = site
    gateway.config.global_read_exclude.append(gateway._config_path.parent)
    save_config(gateway.config, gateway._config_path)
    scope = orca_scope(str(project))
    policy = gateway.check_scope(scope, inspect=True)
    assert policy[str(gateway._config_path.parent)] == "deny"
    assert all(str(path) not in policy for path in gateway.private_state_paths())
