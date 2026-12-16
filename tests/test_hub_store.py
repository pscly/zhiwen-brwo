"""hub 存储层：CAS、租约、指针单调。"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from zw_hub.store import HubError, Store


@pytest.fixture()
def store() -> Store:
    root = Path(tempfile.mkdtemp())
    s = Store(root, keep_revisions=3)
    yield s
    shutil.rmtree(root, ignore_errors=True)


def test_cas_blocks_overwrite(store: Store):
    store.put_blob("p001", 1, b"data", key_fp="fp1")
    with pytest.raises(HubError) as exc:
        store.put_blob("p001", 1, b"other", key_fp="fp1")
    assert exc.value.code == "REVISION_EXISTS"
    # 显式关闭 CAS 才允许覆盖
    store.put_blob("p001", 1, b"other", key_fp="fp1", cas=False)
    assert store.get_blob("p001", 1) == b"other"


def test_latest_monotonic(store: Store):
    for r in (1, 2):
        store.put_blob("p001", r, b"x", key_fp="fp")
    store.set_latest("p001", 2)
    with pytest.raises(HubError) as exc:
        store.set_latest("p001", 1)
    assert exc.value.code == "REVISION_NOT_MONOTONIC"
    store.set_latest("p001", 1, force=True)
    assert store.get_latest("p001")["revision"] == 1


def test_lease_conflict_and_expiry(store: Store):
    store.acquire_lease("p001", "owner-a", "sync", ttl=60)
    with pytest.raises(HubError) as exc:
        store.acquire_lease("p001", "owner-b", "run", ttl=60)
    assert exc.value.code == "PROFILE_BUSY"
    # 同 owner 可以重复拿
    store.acquire_lease("p001", "owner-a", "sync", ttl=60)
    # 过期的租约可以被别人接管
    store.acquire_lease("p001", "owner-a", "sync", ttl=1)
    import time

    time.sleep(1.2)
    store.acquire_lease("p001", "owner-c", "sync", ttl=60)
    assert store.get_lease("p001")["owner"] == "owner-c"


def test_prune_keeps_newest(store: Store):
    for r in range(1, 6):
        store.put_blob("p001", r, b"x", key_fp="fp")
    assert store.list_revisions("p001") == [3, 4, 5]


def test_invalid_id_rejected(store: Store):
    with pytest.raises(HubError) as exc:
        store.put_blob("../evil", 1, b"x", key_fp="fp")
    assert exc.value.code == "INVALID_ID"


def test_latest_compares_base_and_keeps_published_blob(store):
    store.keep = 1
    store.put_blob("p001", 1, b"first", key_fp="fp")
    store.set_latest("p001", 1, base_revision=0)
    store.put_blob("p001", 2, b"second", key_fp="fp")
    with pytest.raises(HubError) as exc:
        store.set_latest("p001", 2, base_revision=0)
    assert exc.value.code == "SYNC_BASE_CHANGED"
    assert store.get_blob("p001", store.get_latest("p001")["revision"]) == b"first"
    store.set_latest("p001", 2, base_revision=1)
    assert store.list_revisions("p001") == [2]


def test_concurrent_put_only_one_writer(store):
    from concurrent.futures import ThreadPoolExecutor

    def write(n):
        try:
            store.put_blob("p001", 1, str(n).encode(), key_fp="fp")
            return n
        except HubError as exc:
            assert exc.code == "REVISION_EXISTS"
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        winners = [n for n in pool.map(write, range(16)) if n is not None]
    assert len(winners) == 1
    assert store.get_blob("p001", 1) == str(winners[0]).encode()


def test_incomplete_upload_is_reserved_but_not_offered(store: Store):
    store.put_blob("p001", 1, b"first", "fp")
    store.set_latest("p001", 1)
    store._blob_path("p001", 2).write_bytes(b"interrupted")
    revisions, highest = store.revision_history("p001")
    assert [x.revision for x in revisions] == [1] and highest == 2
    store.put_blob("p001", highest + 1, b"next", "fp")
    assert store.get_blob("p001", 2) == b"interrupted"
    assert store.get_latest("p001")["revision"] == 1
    store._blob_path("p001", 3).unlink()
    assert store.list_revisions("p001") == [1]
    assert store.revision_history("p001")[1] == 3
    with pytest.raises(HubError, match="不存在"):
        store.set_latest("p001", 3)


def test_deleting_published_snapshot_never_promotes_an_unpublished_upload(store: Store):
    store.put_blob("p001", 1, b"first", "fp")
    store.set_latest("p001", 1)
    store.put_blob("p001", 2, b"unpublished", "fp")
    store.delete_blob("p001", 1)
    assert store.list_revisions("p001") == [2]
    with pytest.raises(HubError) as exc:
        store.get_latest("p001")
    assert exc.value.code == "NO_LATEST"
    assert store.get_blob("p001", 2) == b"unpublished"
