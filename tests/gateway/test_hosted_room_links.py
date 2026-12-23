"""Private negotiated RoomLink storage tests."""

from __future__ import annotations

import stat
import pytest
from concurrent.futures import ThreadPoolExecutor

from gateway.hosted_room_links import (
    load_room_links,
    make_stored_link,
    save_room_link,
)
from gateway.hosted_room_peer import GatewayRoomCatalog, catalog_mapping
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle

PLACEMENT = "profile"


def _catalog(installation="install-peer"):
    return GatewayRoomCatalog.from_mapping(
        catalog_mapping(
            target_profile="default",
            installation_id=installation,
            persistent_process=True,
        )
    )


def test_room_link_store_is_private_transactional_and_upserted(tmp_path):
    store = storage_handle(tmp_path)
    first = make_stored_link(
        room_id="room-1",
        member_id="member-1",
        target_url="https://peer.example.test",
        target_profile="reviewer",
        grant="grant.one",
        catalog=_catalog(),
        cancellation_scope_id="cancel-1",
        trace_id="trace-1",
    )
    save_room_link(store, first, placement=PLACEMENT)
    assert load_room_links(store, placement=PLACEMENT) == (first,)

    replacement = make_stored_link(
        room_id="room-1",
        member_id="member-1",
        target_url="https://relay.example.test",
        target_profile="reviewer",
        grant="grant.two",
        catalog=_catalog(),
        cancellation_scope_id="cancel-1",
        trace_id="trace-2",
    )
    save_room_link(store, replacement, placement=PLACEMENT)
    assert load_room_links(store, placement=PLACEMENT) == (replacement,)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("placement", ["profile", "shared"])
def test_room_link_store_has_owner_only_mode(tmp_path, placement):
    home = tmp_path / "profiles" / "default"
    home.mkdir(parents=True)
    path = home / "state.db" if placement == "profile" else tmp_path / "shared-state.db"
    save_room_link(storage_handle(home), make_stored_link(
        room_id="room", member_id="member", target_url="https://peer.example.test",
        target_profile="default", grant="grant", catalog=_catalog(),
        cancellation_scope_id="cancel", trace_id="trace",
    ), placement=placement)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_concurrent_room_link_registrations_do_not_lose_updates(tmp_path):
    handle = storage_handle(tmp_path)

    def store(index):
        save_room_link(
            handle,
            make_stored_link(
                room_id="room-1",
                member_id=f"member-{index}",
                target_url=f"https://member-{index}.example.test",
                target_profile=f"profile-{index}",
                grant=f"grant.{index}",
                catalog=_catalog(f"install-{index}"),
                cancellation_scope_id="cancel-room-1",
                trace_id=f"trace-{index}",
            ),
            placement=PLACEMENT,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(store, range(24)))
    assert len(load_room_links(handle, placement=PLACEMENT)) == 24


def test_room_link_repr_never_contains_grant():
    link = make_stored_link(
        room_id="room-1",
        member_id="member-1",
        target_url="https://peer.example.test",
        target_profile="reviewer",
        grant="top.secret.grant",
        catalog=_catalog(),
        cancellation_scope_id="cancel-1",
        trace_id="trace-1",
    )
    assert "top.secret.grant" not in repr(link)


@pytest.mark.platforms("posix")
def test_room_link_wal_sidecars_held_open_are_owner_only(tmp_path):
    """Prism a43760be5bf9: a reader that outlives the save (the hosted-room worker's WAL
    anchor, t_dd40e9f2) keeps -wal/-shm alive; made while the store was 0644, they kept
    committed grants readable after the database itself became 0600."""
    import os
    import sqlite3
    home = tmp_path / "profiles" / "default"
    home.mkdir(parents=True)
    path = tmp_path / "shared-state.db"  # the hosted-room file no store handle opens (and chmods) first
    old_umask = os.umask(0o022)
    try:
        seed = sqlite3.connect(path)
        seed.execute("PRAGMA journal_mode=WAL")
        seed.execute("CREATE TABLE t(x)")
        seed.commit()
        seed.close()
        anchor = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        anchor.execute("SELECT 1 FROM sqlite_master").fetchall()
        try:
            assert stat.S_IMODE(os.stat(f"{path}-wal").st_mode) == 0o644  # the 0644 sidecar the anchor pins
            save_room_link(storage_handle(home), make_stored_link(
                room_id="room", member_id="member", target_url="https://peer.example.test",
                target_profile="default", grant="grant", catalog=_catalog(),
                cancellation_scope_id="cancel", trace_id="trace",
            ), placement="shared")
            assert os.path.exists(f"{path}-wal")
            for suffix in ("", "-wal", "-shm"):
                assert stat.S_IMODE(os.stat(f"{path}{suffix}").st_mode) == 0o600, suffix
        finally:
            anchor.close()
    finally:
        os.umask(old_umask)
