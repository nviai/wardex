# SPDX-License-Identifier: Apache-2.0
"""Folders and caches written under the earlier names (oMLX, nMLX) still load."""

import hashlib
import importlib
import json

from wardex.oqh import format as oqh_format
from wardex.utils.legacy_keys import legacy_get, legacy_has, upgrade_legacy_keys


def test_reads_legacy_config_keys():
    old = {"omlx_deepseek_v41": {"version": 1}, "omlx_gguf": {"parts": []}}
    assert legacy_has(old, "wardex_deepseek_v41")
    assert legacy_get(old, "wardex_deepseek_v41") == {"version": 1}
    assert legacy_get(old, "wardex_gguf") == {"parts": []}
    assert legacy_get(old, "wardex_oqh", {}) == {}
    assert not legacy_has(None, "wardex_gguf")


def test_new_key_wins_over_legacy():
    both = {"wardex_gguf": "new", "omlx_gguf": "old"}
    assert legacy_get(both, "wardex_gguf") == "new"


def test_upgrade_in_place():
    cfg = {"omlx_deepseek_v41": {"version": 1}, "model_type": "deepseek_v41"}
    upgrade_legacy_keys(cfg)
    assert cfg == {"wardex_deepseek_v41": {"version": 1}, "model_type": "deepseek_v41"}


def test_oqh_checkpoint_written_by_omlx(tmp_path):
    config = {"omlx_oqh": {"version": oqh_format.FORMAT_VERSION, "tensors": {"a": {"bits": 4}}}}
    (tmp_path / "config.json").write_text(json.dumps(config))
    assert oqh_format.is_oqh_config(config)
    assert oqh_format.oqh_paths(config) == {"a": {"bits": 4}}
    assert oqh_format.checkpoint_version(tmp_path) == oqh_format.FORMAT_VERSION


def test_cluster_ssh_key_keeps_legacy_identity(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "omlx_cluster").write_text("key")
    from wardex.cluster import ssh_keys

    reloaded = importlib.reload(ssh_keys)
    try:
        assert reloaded._SSH_KEY_PATH.name == "omlx_cluster"
    finally:
        monkeypatch.undo()
        importlib.reload(ssh_keys)


def test_format_constants_unchanged():
    # Hash inputs that existing caches, paired clusters and staged models depend on.
    from wardex.cluster import control_plane, pairing
    from wardex.engine.splash import splash_repo_id

    assert pairing._WRAP_TAG_DOMAIN == b"omlx-cluster-key-v1"
    assert control_plane._BARRIER_AUTH_DOMAIN == b"omlx-rank-control-barrier-v1"
    digest = hashlib.sha1(b"a/b").hexdigest()[:8]
    assert splash_repo_id("a/b") == f"omlx/a-b-{digest}"


def test_reads_nmlx_config_keys():
    old = {"nmlx_gguf": {"parts": [1]}, "omlx_gguf": {"parts": [0]}}
    assert legacy_get(old, "wardex_gguf") == {"parts": [1]}
    cfg = {"nmlx_oqh": {"version": 1}}
    upgrade_legacy_keys(cfg)
    assert cfg == {"wardex_oqh": {"version": 1}}
    assert oqh_format.is_oqh_config({"nmlx_oqh": {}})


def test_nmlx_env_applies_as_wardex():
    from wardex.utils.legacy_home import apply_legacy_env

    env = {"NMLX_PORT": "8010", "NMLX_API_KEY": "old", "WARDEX_API_KEY": "new"}
    apply_legacy_env(env)
    assert env["WARDEX_PORT"] == "8010"
    assert env["WARDEX_API_KEY"] == "new"


def test_nmlx_home_moves_and_leaves_a_link(tmp_path):
    from wardex.utils.legacy_home import migrate_legacy_dirs

    old = tmp_path / ".nmlx"
    (old / "models").mkdir(parents=True)
    (old / "settings.json").write_text("{}")
    moved = migrate_legacy_dirs(tmp_path)
    new = tmp_path / ".wardex"
    assert moved == [(old, new)]
    assert (new / "settings.json").read_text() == "{}"
    assert old.is_symlink() and (old / "models").is_dir()
    # Second run: nothing left to move.
    assert migrate_legacy_dirs(tmp_path) == []


def test_existing_wardex_home_is_left_alone(tmp_path):
    from wardex.utils.legacy_home import migrate_legacy_dirs

    (tmp_path / ".nmlx").mkdir()
    (tmp_path / ".wardex").mkdir()
    assert migrate_legacy_dirs(tmp_path) == []
    assert not (tmp_path / ".nmlx").is_symlink()
