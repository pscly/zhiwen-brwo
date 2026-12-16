"""导入和拉取的故障只作用于临时环境。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from zw_core import config, db
from zw_core.services import bundle, manager as mgr, sync


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("ZW_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("ZW_HUB_URL", "")
    monkeypatch.setenv("ZW_ENGINE_AUTO_INSTALL", "false")
    monkeypatch.setenv("ZW_OPEN_DETECT_ON_START", "false")
    config.reset_settings()
    db.reset_db()
    yield tmp_path
    db.reset_db()
    config.reset_settings()


PW = "test-import-fixture"


def snapshot(root: Path, pid: str, seed=212121, meta=None, *, with_session=False):
    temp = root / "export"
    temp.mkdir(exist_ok=True)
    (temp / "Default").mkdir(exist_ok=True)
    (temp / "Default" / "Bookmarks").write_text("new")
    return bundle.pack(temp, profile_id=pid, name="远端环境", revision=4, password=PW,
                       source_node="test", engine_version="test", fingerprint={"seed": seed},
                       cookies=[], storage={"https://example.test": {"k": "v"}} if with_session else {},
                       extensions=[], profile_meta=meta or {})[0]


def old_profile():
    p = mgr.create_profile({"name": "本地名称", "note": "我的备注", "tags": ["local"],
                            "group_name": "组", "sync_enabled": False, "fp_seed": 212121})
    mgr._update(p["id"], sync_revision=9, sync_key_fp="keep", sync_state="clean")
    (mgr.udd_path(p["id"]) / "marker").write_text("old")
    return mgr.get_profile(p["id"])


def test_local_import_honors_local_identity_and_baseline(local):
    p = old_profile()
    result = mgr.import_profile(snapshot(local, p["id"], meta={"tags": [], "group_name": ""}), PW)
    after = result["profile"]
    for key in ("id", "name", "note", "created_at", "fp_seed", "sync_enabled", "sync_revision", "sync_key_fp"):
        assert after[key] == p[key], key
    assert after["tags"] == [] and after["group_name"] == "" and after["sync_state"] == "dirty"
    assert (mgr.udd_path(p["id"]) / "Default" / "Bookmarks").read_text() == "new"
    assert (Path(result["backup"]) / "marker").read_text() == "old"


@pytest.mark.parametrize("new", [False, True])
def test_restore_failure_rolls_back_directory_and_metadata(local, monkeypatch, new):
    old = None if new else old_profile()
    pid = "newprofile123" if new else old["id"]
    blob = snapshot(local, pid, meta={"group_name": "overwritten"}, with_session=True)
    monkeypatch.setattr(mgr, "start", lambda _: None)
    monkeypatch.setattr(mgr, "stop", lambda _: None)
    monkeypatch.setattr(mgr, "local_ws", lambda _: None)
    with pytest.raises(mgr.ProfileError) as err:
        mgr.import_profile(blob, PW)
    assert err.value.code == "SYNC_RESTORE_FAILED"
    if new:
        assert mgr.list_profiles() == []
        assert not mgr.udd_path(pid).exists()
    else:
        current = mgr.get_profile(pid)
        assert (mgr.udd_path(pid) / "marker").read_text() == "old"
        for field in ("name", "note", "group_name", "tags", "sync_revision", "sync_state", "sync_key_fp", "fp_seed"):
            assert current[field] == old[field]


def test_local_import_detects_seed_mismatch_before_swap(local):
    p = old_profile()
    with pytest.raises(mgr.ProfileError) as err:
        mgr.import_profile(snapshot(local, p["id"], seed=111111), PW)
    assert err.value.code == "SEED_IMMUTABLE"
    assert mgr.get_profile(p["id"])["fp_seed"] == p["fp_seed"]
    assert (mgr.udd_path(p["id"]) / "marker").read_text() == "old"


def test_import_does_not_use_foreign_numeric_proxy_id(local):
    from zw_core.services import proxylib as lib

    spec, _ = lib.parse_line("http://example.test:8180")
    target, _ = lib._upsert(spec)
    blob = snapshot(local, "foreignprofile", meta={"proxy_id": int(target["id"]), "proxy": ""})
    with pytest.raises(mgr.ProfileError) as err:
        mgr.import_profile(blob, PW)
    assert err.value.code == "PROXY_NOT_FOUND"
    assert not mgr.list_profiles()


def test_proxy_identity_matches_even_when_local_number_differs(local):
    from zw_core.services import proxylib as lib

    spec, _ = lib.parse_line("http://someone:fixture@first.test:8180")
    target, _ = lib._upsert(spec)
    other, _ = lib._upsert(lib.parse_line("http://second.test:8181")[0])
    meta = mgr.portable_fields({"proxy_id": target["id"], "proxy": ""})
    assert "fixture" not in json.dumps(meta)
    meta["proxy_id"] = other["id"]
    result = mgr.import_profile(snapshot(local, "remappedproxy", meta=meta), PW)
    assert result["profile"]["proxy_id"] == target["id"]


def test_existing_id_is_not_an_upsert(local):
    p = old_profile()
    with pytest.raises(mgr.ProfileError):
        mgr.create_profile({"name": "不应替换"}, profile_id=p["id"])
    assert mgr.get_profile(p["id"])["name"] == p["name"]


def test_manual_backups_are_never_pruned(local):
    for name in ("udd.bak.manual", "udd.bak.import.100", "udd.bak.1.1000", "udd.bak.1.2000", "udd.bak.2.3000"):
        (local / name).mkdir()
    sync._prune_backups(local, keep=1)
    assert (local / "udd.bak.manual").exists()
    assert (local / "udd.bak.import.100").exists()
    assert len(list(local.glob("udd.bak.[0-9]*"))) == 1


def test_create_rolls_back_on_unwritable_directory(local, monkeypatch):
    mgr.list_profiles()
    mkdir = Path.mkdir

    def denied(path, *args, **kwargs):
        if path.name == "udd":
            raise PermissionError("测试模拟只读文件夹")
        return mkdir(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", denied)
        with pytest.raises((PermissionError, mgr.ProfileError)):
            mgr.create_profile({"name": "无目录测试"})
    assert not mgr.list_profiles()
    assert mgr.create_profile({"name": "无目录测试"})["name"] == "无目录测试"
