from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from codex_chatgpt_bridge import config as config_module
from codex_chatgpt_bridge.config import BridgeConfig, add_grant, load_config, save_config


def test_simultaneous_grants_preserve_every_config_update(tmp_path):
    path = tmp_path / "config.toml"
    save_config(BridgeConfig(), path)
    barrier = Barrier(6)

    def grant(i):
        barrier.wait(timeout=10)
        config_module.update_config(
            path,
            lambda cfg: add_grant(
                cfg, path=tmp_path / str(i), name=str(i), read=True, write=True, execute=True
            ),
        )

    with ThreadPoolExecutor(max_workers=6) as clients:
        list(clients.map(grant, range(6)))
    assert {g.name for g in load_config(path).grants} == {str(i) for i in range(6)}


def test_save_and_load_config_roundtrip(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config = add_grant(
        BridgeConfig(),
        path=tmp_path / "project",
        name="project",
        read=True,
        write=True,
        execute=True,
    )

    save_config(config, config_path)
    loaded = load_config(config_path)

    assert len(loaded.grants) == 1
    grant = loaded.grants[0]
    assert grant.name == "project"
    assert grant.read is True
    assert grant.write is True
    assert grant.execute is True
    assert grant.resolved_path == (tmp_path / "project").resolve(strict=False)
    assert loaded.auth_token
    assert loaded.enable_codex_tasks is True
    assert loaded.trust_mode == "restricted"


def test_add_grant_replaces_same_resolved_path(tmp_path: Path) -> None:
    config = BridgeConfig()

    first = add_grant(
        config,
        path=tmp_path,
        name="first",
        read=True,
        write=False,
        execute=False,
    )
    second = add_grant(
        first,
        path=tmp_path,
        name="second",
        read=True,
        write=True,
        execute=False,
    )

    assert len(second.grants) == 1
    assert second.grants[0].name == "second"
    assert second.grants[0].write is True


def test_full_delegate_trust_mode_roundtrip(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config = BridgeConfig(trust_mode="full_delegate", tool_profile="delegate")

    save_config(config, config_path)
    loaded = load_config(config_path)

    assert loaded.trust_mode == "full_delegate"
    assert loaded.tool_profile == "delegate"


def test_legacy_git_repo_grant_roots_migrate_to_directory_grant_roots(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'git_repo_grant_roots = ["{tmp_path}"]\n', encoding="utf-8")
    config = load_config(config_path)
    assert config.directory_grant_roots == [tmp_path]
    save_config(config, config_path)
    persisted = config_path.read_text(encoding="utf-8")
    assert "directory_grant_roots" in persisted
    assert "git_repo_grant_roots" not in persisted
    assert load_config(config_path) == config

    # An explicit new setting wins over a legacy key, including when disabled.
    config_path.write_text(
        f'git_repo_grant_roots = ["{tmp_path}"]\ndirectory_grant_roots = []\n',
        encoding="utf-8",
    )
    assert load_config(config_path).directory_grant_roots == []


def test_failed_config_replace_preserves_current_grants(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "config.toml"
    original = BridgeConfig()
    save_config(original, path)
    updated = add_grant(
        original, path=tmp_path / "project", name="project", read=True, write=True, execute=True
    )

    def fail_replace(staged, destination):
        assert destination == path
        assert load_config(staged) == updated
        assert load_config(destination) == original
        raise OSError("replace failed")

    monkeypatch.setattr(config_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        save_config(updated, path)
    assert load_config(path) == original
