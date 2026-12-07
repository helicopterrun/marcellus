

def test_prune_stale_devices_drops_only_registrations_with_no_sign_of_life(
    sidecar_db_path,
) -> None:
    """A registration ages out only with neither a recent re-registration
    nor a recent delivery receipt."""
    import time as _time

    from marcellus import db as _db
    from marcellus.push import store as _store

    conn = _db.open_sidecar(sidecar_db_path)
    try:
        now = _time.time()
        for token in ("old", "old-but-receiving", "fresh"):
            _store.upsert_device(
                conn, apns_token=token, bundle_id="com.example.Elsinore", environment="sandbox",
            )
        conn.execute(
            "UPDATE push_devices SET updated_at = '2026-01-01T00:00:00+00:00' "
            "WHERE apns_token != 'fresh'"
        )
        # A phone nobody has opened the app on still acknowledges pushes.
        conn.execute(
            "INSERT INTO push_receipts (apns_token, card_key, mutation, state_since_ts, "
            "received_at, source, created_at) VALUES ('old-but-receiving', 'k', 'create', "
            "0, ?, 'nse', ?)",
            (now - 3600, now - 3600),
        )
        conn.commit()
        removed = _store.prune_stale_devices(conn, older_than=30 * 86400.0, now=now)
        assert removed == 1
        assert sorted(d.apns_token for d in _store.list_devices(conn)) == [
            "fresh", "old-but-receiving",
        ]
    finally:
        conn.close()


def test_counters_persist_and_accumulate(sidecar_db_path) -> None:
    from marcellus import db as _db
    from marcellus.push import store as _store

    conn = _db.open_sidecar(sidecar_db_path)
    _store.bump_counter(conn, "encounter_merge.shadow", now=100.0)
    _store.bump_counter(conn, "encounter_merge.shadow", now=200.0)
    conn.close()
    # A new connection is what a restart looks like.
    conn = _db.open_sidecar(sidecar_db_path)
    try:
        assert _store.counters(conn) == {
            "encounter_merge.shadow": {"count": 2, "first_at": 100.0, "updated_at": 200.0},
        }
    finally:
        conn.close()
