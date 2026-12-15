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
    (env / "conda-meta").mkdir(parents=True)
    (env / "conda-meta/history").touch()
    (env / "etc").mkdir()
    (env / "etc/account").write_text("fixture")
    libs = env / "lib"
    libs.mkdir()
    (libs / "package.txt").write_text("package 1.2.3")
    cfg = BridgeConfig(
        conda_read_prefixes=[env],
        enable_codex_tasks=True,
        grants=[BridgeGrant(path=project, read=True, write=True, execute=True)],
    )
    save_config(cfg, config)
    return LocalGateway(load_config(config), config_path=config), project, libs


async def test_read_and_search_outside_keep_write_and_execution_local(site):
    g, project, env = site
    assert (await g.read_file(path=str(env / "package.txt")))["text"] == "package 1.2.3"
    assert (await g.search_files(query="package", root=str(env)))["matches"][0]["path"] == str(
        env / "package.txt"
    )
    assert (await g.search_files(query="package", root=str(env.parent)))["matches"]
    assert not (await g.search_files(query="package"))["matches"]
    (env / "outside-link").symlink_to(env.parent / "etc/account")
    for p in [env.parent / "etc/account", env / "outside-link", env.parent / "conda-meta/history"]:
        with pytest.raises(BridgeError):
            await g.read_file(path=str(p))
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
    cfg.grants.append(BridgeGrant(path=custom, read=False))
    save_config(cfg, g._config_path)
    for p in (marker, env / "alias", custom / "ordinary.txt", g._config_path):
        with pytest.raises(BridgeError):
            await g.read_file(path=str(p))
    assert not (await g.search_files(root=str(env), query="blocked-fixture"))["matches"]
    scope = orca_scope(str(project))
    p = g.check_scope(scope, inspect=True)
    assert p[str(blocked)] == p[str(custom)] == "deny"


def test_conda_reads_do_not_add_write_targets(site):
    g, project, env = site
    sub = project / "src"
    sub.mkdir()
    scope = {"cwd": str(project), "permission_level": "native"}
    assert g.check_scope(scope) == {}
    assert g.check_scope({"cwd": str(env), "permission_level": "native"}) == {}
