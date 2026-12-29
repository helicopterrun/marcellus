"""Golden contract fixtures vendored by the iOS app (Elsinore/FrigateKit).

Each file under `fixtures/contract/` is the exact JSON one of the live
builders or HTTP routes produces for a fixed, canned input -- deterministic
timestamps, fixed handles/ids/config, so the file on disk never changes
unless the wire contract does. The app repo copies this directory verbatim
(`Elsinore/tools/sync-contract-fixtures.sh`) and decodes every file with its
real Codable types, so a shape change here is a loud diff in both repos
instead of a phone that silently stops decoding.

`MANIFEST.json` carries a sha256 per fixture; both CIs verify it
independently (here: `test_contract_manifest_matches_files`; app: a Swift
test), so hand-edits/corruption on either side fail loudly.

Set `CONTRACT_GOLDEN_REGEN=1` to rewrite the fixtures + MANIFEST.json after
reviewing that a contract change is intentional.
"""

from __future__ import annotations

import datetime as _dt
import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml
from fastapi.testclient import TestClient

from marcellus import db
from marcellus.config import (
    ChangeSection,
    FaceEnrichSection,
    FrigateSection,
    PushSection,
    ScrubSection,
    Settings,
    SidecarSection,
    TriageSection,
    WildlifeCamera,
    WildlifeSection,
)
from marcellus.push import decision_trace, live_activities, policy_settings
from marcellus.push.cards import CREATE, ESCALATE, RESOLVE, Card
from marcellus.push.delivery import build_card_payload
from marcellus.push.library import sound_file
from marcellus.server import create_app
from marcellus.triage import plusmeta
from tests.conftest import FRIGATE_EVENT_SCHEMA
from tests.test_scrub import FULL_EVENT_SCHEMA, RECORDINGS_SCHEMA, REVIEWSEGMENT_SCHEMA

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "contract"

#: Same key the APNS goldens carry, so LA fixtures double as `simctl push`
#: replay input.
SIMULATOR_TARGET_BUNDLE = "com.houseofpaimon.Elsinore"

#: Fixed inputs. Never `time.time()` -- a golden fixture has to be the same
#: file every run, not just the same shape.
SENT_AT = 1_785_952_622.704
HANDLE = "h_9f3a1c2d3e4f5061"
SERVER_ID = "s_a1b2c3"
CAMERA = "doorbell"
TRACK_ID = "t_1755550001-abc123"
CARD_KEY = "doorbell:package:t_1755550001-abc123"
EVENT_ID = "1755550001.123456-abc123"


@pytest.fixture(autouse=True)
def _isolated_globals() -> Iterator[None]:
    """These builders touch the process-wide active policy; leave none of it
    behind for other tests. `decision_trace` state now lives in each
    builder's own sidecar DB (durable, sqlite-backed) rather than a
    process-wide ring buffer, so there's nothing here to reset for it."""
    policy_settings.reset_for_tests()
    yield
    policy_settings.reset_for_tests()


# ---------------------------------------------------------------------------
# TestClient plumbing (mirrors tests/test_push_settings_routes.py)
# ---------------------------------------------------------------------------


class _FakeSources:
    """Stands in for ExternalSourceService so the capabilities golden carries
    a populated, enabled `external_sources` block (the test client does not
    run the lifespan, so no real service would start)."""

    def capabilities(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "sources": [
                {
                    "id": "bernardo",
                    "kind": "bernardo",
                    "name": "Wildlife camera",
                    "enabled": True,
                    "healthy": True,
                    "subjects": ["animal", "person", "vehicle", "none", "unknown"],
                    "media": ["poster", "stills", "clip", "audio"],
                }
            ],
        }


def _make_client(tmp: Path, *, with_sources: bool = False) -> TestClient:
    """A fresh app over a canned Frigate config + empty DBs, fully inside
    `tmp` so two consecutive builds share nothing."""
    frigate_db = tmp / "frigate.db"
    conn = sqlite3.connect(frigate_db)
    conn.executescript(FRIGATE_EVENT_SCHEMA)
    conn.commit()
    conn.close()

    fake_config = tmp / "frigate-config.yml"
    fake_config.write_text(
        yaml.safe_dump(
            {
                "cameras": {
                    "doorbell": {
                        "zones": {"front_door": {"coordinates": "0,0,1,0,1,1,0,1"}},
                    },
                    "street": {
                        "zones": {
                            "nw_49th_st": {"coordinates": "0,0,1,0,1,1,0,1"},
                            "sidewalk": {"coordinates": "0,0,1,0,1,1,0,1"},
                        },
                    },
                    "backyard": {
                        "zones": {"garage": {"coordinates": "0,0,1,0,1,1,0,1"}},
                    },
                }
            }
        )
    )
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000",
            config_path=fake_config,
            db_path=frigate_db,
        ),
        sidecar=SidecarSection(
            db_path=tmp / "marcellus.db",
            bind_port=5001,
            require_frigate_auth=False,
        ),
        push=PushSection(
            enabled=False,
            push_settings_path=str(tmp / "push_settings.json"),
        ),
        # On, so the capabilities golden carries a populated `people` block.
        face_enrich=FaceEnrichSection(enabled=True),
    )
    if with_sources:
        from marcellus.config import BernardoSourceConfig, ExternalSourcesSection

        settings.external_sources = ExternalSourcesSection(
            enabled=True,
            sources=[BernardoSourceConfig(id="bernardo", base_url="http://bernardo.invalid:8000")],
        )
    app = create_app(settings)
    if with_sources:
        app.state.external_sources = _FakeSources()
    return TestClient(app)


# ---------------------------------------------------------------------------
# Canned builder inputs
# ---------------------------------------------------------------------------


def _content_state_full() -> dict[str, Any]:
    return live_activities.build_content_state(
        level="urgent",
        mutation=ESCALATE,
        glyph="shippingbox.fill",
        primary="Package at the front door",
        secondary="Courier left a box on the porch",
        elapsed_seconds=42,
        card_key=CARD_KEY,
        thumbnail_handle=HANDLE,
        thumbnail_revision=2,
        state_since_ts=SENT_AT - 42.0,
        story_started_ts=SENT_AT - 300.0,
        # Shapes as _build_motion / the zones-ladder builder in
        # delivery_wire.py actually emit them — the app's ContentState
        # requires motion.heading and zones.ladder/current_index.
        motion={"heading": "approaching", "speed_label": "walking"},
        zones={"ladder": ["Yard", "Front door"], "current_index": 1},
        path={
            "points": live_activities.downsample_path(
                [[0.1, 0.9], [0.2, 0.8], [0.35, 0.62], [0.5, 0.5], [0.62, 0.41]]
            )
        },
    )


def _content_state_minimal() -> dict[str, Any]:
    return live_activities.build_content_state(
        level="quiet",
        mutation=CREATE,
        glyph="figure.walk",
        primary="Person at the doorbell",
        secondary="",
        elapsed_seconds=0,
        card_key=CARD_KEY,
        thumbnail_handle=None,
        thumbnail_revision=0,
    )


def _content_state_resolved() -> dict[str, Any]:
    return live_activities.build_content_state(
        level="urgent",
        mutation=RESOLVE,
        glyph="checkmark.circle.fill",
        primary="Package delivered",
        secondary="Box picked up from the porch",
        elapsed_seconds=95,
        card_key=CARD_KEY,
        thumbnail_handle=HANDLE,
        thumbnail_revision=3,
        state_since_ts=SENT_AT - 95.0,
    )


def _with_bundle(payload: dict[str, Any]) -> dict[str, Any]:
    return {**payload, "Simulator Target Bundle": SIMULATOR_TARGET_BUNDLE}


def _build_la_content_state() -> dict[str, Any]:
    return _content_state_full()


def _build_la_content_state_minimal() -> dict[str, Any]:
    return _content_state_minimal()


def _build_la_start() -> dict[str, Any]:
    return _with_bundle(
        live_activities.build_la_start_payload(
            content_state=_content_state_minimal(),
            family=live_activities.PACKAGE,
            camera=CAMERA,
            track_id=TRACK_ID,
            card_key=CARD_KEY,
            now=SENT_AT,
            sound=sound_file("package-delivery"),
        )
    )


def _build_la_update() -> dict[str, Any]:
    return _with_bundle(
        live_activities.build_la_update_payload(
            content_state=_content_state_full(),
            now=SENT_AT,
        )
    )


def _build_la_escalation() -> dict[str, Any]:
    return _with_bundle(
        live_activities.build_la_update_payload(
            content_state=_content_state_full(),
            now=SENT_AT,
            alert=True,
            alert_title="Package at the front door",
            alert_body="Still on the porch after 42s",
            sound=sound_file("package-delivery"),
            interruption_level="time-sensitive",
        )
    )


def _build_la_end() -> dict[str, Any]:
    return _with_bundle(
        live_activities.build_la_end_payload(
            content_state=_content_state_resolved(),
            now=SENT_AT,
        )
    )


def _canonical_put_body() -> dict[str, Any]:
    """The canonical PUT document (ladder v3): the full 7-subject `ladder`
    with a handful of non-default cells -- one of each level -- so the derived
    legacy `outcomes`/`routing_table_v2` views are visible, plus a Quiet zone
    override and `hold_urgent` quiet hours."""
    doc = policy_settings.default_settings()
    doc["zone_classes"]["front_door"] = "doors"
    doc["zone_classes"]["garage"] = "off_limits"
    doc["zone_overrides"] = {"sidewalk": {"person": "silent"}}
    doc["ladder"]["package"]["doors"] = "silent"
    doc["ladder"]["opening"]["yard"] = "ignore"
    doc["ladder"]["thing"]["yard"] = "urgent"
    doc["quiet_hours"] = {"start": "22:00", "end": "07:00", "mode": "hold_urgent"}
    doc["camera_neighbors"] = {"doorbell": ["street"]}
    return policy_settings.normalize_settings(doc)


def _build_push_settings_put() -> dict[str, Any]:
    return _canonical_put_body()


def _build_push_settings_get() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        policy_settings.reset_for_tests()
        client = _make_client(Path(td))
        assert client.put("/v1/push/settings", json=_canonical_put_body()).status_code == 200
        resp = client.get("/v1/push/settings")
        assert resp.status_code == 200
        body: dict[str, Any] = resp.json()
        return body


SECOND_EVENT_ID = "1755550002.654321-def456"
THIRD_EVENT_ID = "1755550003.111111-ghi789"


def _build_push_decisions() -> dict[str, Any]:
    from marcellus import db as db_mod

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        client = _make_client(tmp)
        conn = db_mod.open_sidecar(tmp / "marcellus.db")
        try:
            decision_trace.reset_for_tests(conn)
            # Ladder v3 levels: a Quiet (`silent`) card -- passive, no sound,
            # no Live Activity -- and a suppressed Ignore cell (`off`).
            decision_trace.append(
                conn,
                camera=CAMERA,
                label="package",
                subject="package",
                zones=["front_door"],
                place="doors",
                level="silent",
                reasons=["routing_table"],
                event_id=EVENT_ID,
                stage="table",
                modifiers=("nudge_up",),
                card_key=CARD_KEY,
                mutation="create",
                zone="front_door",
                sound=False,
                sent=1,
            )
            decision_trace.annotate(
                conn,
                EVENT_ID,
                la_started=False,
                la_reason="cell_below_glance",
                sent=1,
                sound=False,
                # What was sent (round 4): copy, and whether it had a picture.
                delivery={
                    "title": "Package at the Front Door",
                    "body": "Seen from the Doorbell camera",
                    "collapse_id": CARD_KEY,
                    "thread_id": CAMERA,
                },
                picture=True,
            )
            decision_trace.append(
                conn,
                camera="street",
                label="car",
                subject="vehicle",
                zones=["nw_49th_st"],
                place="street",
                level="off",
                reasons=["routing_table", "suppressed"],
                event_id=SECOND_EVENT_ID,
                stage="off_cell",
                modifiers=(),
                card_key="street:vehicle:1755550002.654321-def456",
                mutation="suppressed",
                zone="nw_49th_st",
                sound=False,
                sent=0,
            )
            # A Glance (`quiet`) person story: the person family's Live
            # Activity, no card push.
            decision_trace.append(
                conn,
                camera=CAMERA,
                label="person",
                subject="person",
                zones=["front_door"],
                place="doors",
                level="quiet",
                reasons=["routing_table"],
                event_id=THIRD_EVENT_ID,
                stage="table",
                modifiers=(),
                card_key=f"{CAMERA}:person:{THIRD_EVENT_ID}",
                mutation="create",
                zone="front_door",
                sound=False,
                sent=0,
            )
            decision_trace.annotate(
                conn,
                THIRD_EVENT_ID,
                family=live_activities.PERSON,
                la_started=True,
                la_reason="started",
                # The Live Activity's own text (round 4), and a later rise
                # that would have said the same again was not sent.
                la_title="Person at the Front Door",
                la_body="Walking to the door · 15 s",
                picture=False,
                add_reason="identical_skipped",
            )
            # A silence on the first card's zone/subject, to exercise the
            # `silenced` field surfaced by `recent()` at read time.
            conn.execute(
                "INSERT INTO push_silences (ts, card_key, kind, zone, subject, place, "
                "previous, applied) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "2026-08-19T20:36:00Z",
                    CARD_KEY,
                    "zone_override",
                    "front_door",
                    "package",
                    "doors",
                    None,
                    "silent",
                ),
            )
            conn.commit()
        finally:
            conn.close()

        resp = client.get("/v1/push/decisions")
        assert resp.status_code == 200
        body: dict[str, Any] = resp.json()
        # `append` stamps wall-clock `ts`; pin to fixed values for the golden
        # file (decisions are newest-first, so [0] is the second insert).
        pinned_ts = {
            SECOND_EVENT_ID: "2026-08-19T20:37:41Z",
            THIRD_EVENT_ID: "2026-08-19T20:38:05Z",
        }
        for entry in body["decisions"]:
            entry["ts"] = pinned_ts.get(entry["event_id"], "2026-08-19T20:37:02Z")
        return body


def _build_push_status() -> dict[str, Any]:
    from marcellus import db as db_mod

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        client = _make_client(tmp)
        conn = db_mod.open_sidecar(tmp / "marcellus.db")
        try:
            decision_trace.reset_for_tests(conn)
            decision_trace.append(
                conn,
                camera=CAMERA,
                label="package",
                subject="package",
                zones=["front_door"],
                place="doors",
                level="urgent",
                reasons=["routing_table"],
                event_id=EVENT_ID,
                stage="table",
                modifiers=(),
                card_key=CARD_KEY,
                mutation="create",
                zone="front_door",
                sound=True,
                sent=2,
            )
            conn.commit()
        finally:
            conn.close()

        class _FakeSubscriber:
            connected = True
            frigate_online = True
            last_review_at = SENT_AT - 30.0

        client.app.state.push_subscriber = _FakeSubscriber()

        fixed_utc = _dt.datetime(2026, 9, 17, 17, 58, 41, tzinfo=_dt.timezone.utc)
        fixed_local = _dt.datetime(2026, 9, 17, 10, 58, 41)

        class _FixedDatetime(_dt.datetime):
            @classmethod
            def now(cls, tz: Any = None) -> _dt.datetime:  # type: ignore[override]
                return fixed_utc if tz is not None else fixed_local

        from marcellus.push.transport import RELAY_HEALTH, reset_relay_health_for_tests

        reset_relay_health_for_tests()
        RELAY_HEALTH.last_ok_at = SENT_AT - 12.0
        RELAY_HEALTH.last_error = None
        RELAY_HEALTH.last_error_at = None
        RELAY_HEALTH.last_status_code = 200
        try:
            with mock.patch("marcellus.routes.push._datetime.datetime", _FixedDatetime):
                resp = client.get("/v1/push/status")
        finally:
            reset_relay_health_for_tests()
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        # `decision_trace.append` stamps real wall-clock `ts`, not covered by
        # the `_datetime` patch above (it's a different module) -- pin to a
        # fixed value for the golden file.
        body["last_decision_at"] = "2026-09-17T17:55:00Z"
        body["last_sent_at"] = "2026-09-17T17:55:00Z"
        return body


def _build_push_receipts() -> dict[str, Any]:
    """`POST /v1/push/receipts` (alerts-slice2 §A): request + response, so
    the app can vendor both the shape it sends and what it gets back."""
    from marcellus import db as db_mod
    from marcellus.push import store as push_store

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        client = _make_client(tmp)
        conn = db_mod.open_sidecar(tmp / "marcellus.db")
        try:
            push_store.record_card_send(
                conn, apns_token="apnstoken1234567890", card_key=CARD_KEY,
                mutation="create", sent_at=SENT_AT,
            )
        finally:
            conn.close()

        request_body = {
            "receipts": [
                {
                    "apns_token": "apnstoken1234567890",
                    "card_key": CARD_KEY,
                    "mutation": "create",
                    "state_since_ts": SENT_AT - 42.0,
                    "received_ts": SENT_AT + 1.2,
                    "media_attached": True,
                    "source": "nse",
                }
            ]
        }
        resp = client.post("/v1/push/receipts", json=request_body)
        assert resp.status_code == 200, resp.text
        return {"request": request_body, "response": resp.json()}


def _build_push_device_detail() -> dict[str, Any]:
    """`GET /v1/push/devices/{token}` (alerts-slice2 §B)."""
    from marcellus import db as db_mod
    from marcellus.push import store as push_store

    token = "apnstoken1234567890"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        client = _make_client(tmp)
        conn = db_mod.open_sidecar(tmp / "marcellus.db")
        try:
            push_store.upsert_device(
                conn, apns_token=token, bundle_id="com.pondhouse.Elsinore",
                environment="prod", app_version="1.0 (309)", cameras=[], min_severity="alert",
            )
            conn.execute(
                "UPDATE push_devices SET registered_at = ?, updated_at = ? WHERE apns_token = ?",
                ("2026-09-01T00:00:00Z", "2026-09-17T17:00:00Z", token),
            )
            conn.commit()
            for i in range(3):
                push_store.record_card_send(
                    conn, apns_token=token, card_key=CARD_KEY, mutation="create",
                    sent_at=SENT_AT - 3600.0 * i,
                )
            from marcellus.push import receipts as receipts_store

            receipts_store.record(
                conn,
                [
                    {
                        "apns_token": token, "card_key": CARD_KEY, "mutation": "create",
                        "state_since_ts": SENT_AT - 42.0, "received_ts": SENT_AT + 1.6,
                        "media_attached": True, "source": "nse",
                    }
                ],
            )
        finally:
            conn.close()

        # `store.device_stats` windows off `time.time()` when no `now` is
        # given (the route doesn't accept one), and `SENT_AT` is a fixed
        # historical epoch -- pin the clock so the golden file stays
        # deterministic regardless of how long it goes unregenerated.
        with mock.patch(
            "marcellus.push.store.time.time", return_value=SENT_AT + 100.0
        ):
            resp = client.get(f"/v1/push/devices/{token}")
        assert resp.status_code == 200, resp.text
        return resp.json()


def _build_card_push_silent() -> dict[str, Any]:
    """A Quiet (`silent`) card create (ladder v3 §5.1): passive, never a
    sound, `card.silent` -- also exactly what a device that can't show a Live
    Activity receives for a Glance story (§5.3)."""
    card = Card(
        card_key=CARD_KEY,
        level="silent",
        created_at=SENT_AT,
        updated_at=SENT_AT,
        state_since_at=SENT_AT,
        peak_level="silent",
    )
    return build_card_payload(
        card,
        "create",
        sound=False,
        subject_kind="package",
        place_class="doors",
        label="package",
        camera=CAMERA,
        zone_name="front_door",
        glyph="shippingbox.fill",
        primary="Package at the Front Door",
        secondary="Seen from the Doorbell camera \u00b7 42 s",
        event_ts=SENT_AT,
        media=HANDLE,
        deep_link=f"elsinore://camera/{CAMERA}",
        # The card's own track: the card key's tail on a create.
        event_id=TRACK_ID,
        event_label="package",
    )


def _build_card_push_resolve() -> dict[str, Any]:
    """The resolve of a kept Quiet row (ladder v3 §5.2): it replaces the row
    in place, so it carries the same title, zone, label and thread as the
    create, the event's final snapshot, a real duration in the body and in
    `duration_s`/`started_ts`/`ended_ts`, and an explicit `ephemeral`."""
    started, ended = SENT_AT - 40.0, SENT_AT
    card = Card(
        card_key=CARD_KEY,
        level="silent",
        created_at=started,
        updated_at=ended,
        state_since_at=started,
        peak_level="silent",
        resolved=True,
        closed=True,
        kept_row=True,
    )
    payload = build_card_payload(
        card,
        "resolve",
        sound=False,
        subject_kind="package",
        place_class="doors",
        label="package",
        camera=CAMERA,
        zone_name="front_door",
        glyph="shippingbox.fill",
        primary="Package at the Front Door",
        secondary="No longer seen after 40 s",
        event_ts=ended,
        media=HANDLE,
        event_id=TRACK_ID,
        event_label="package",
        first_event_id=TRACK_ID,
        duration_s=ended - started,
        started_ts=started,
        ended_ts=ended,
    )
    # What `send_card_mutation` adds to every resolve.
    payload["aps"]["interruption-level"] = "passive"
    payload["ephemeral"] = False
    return payload


def _build_card_push_resolve_encounter() -> dict[str, Any]:
    """The resolve of a story that was linked to an encounter and reopened by
    a re-entry: `encounter_id` (the app clears the visit's sibling rows by
    it) with the encounter as `thread-id`, the camera path, and `event_id`
    (the track that ended) differing from `first_event_id` (the track the
    visit began with, at `started_ts`).

    A resolve carries `encounter_id` whenever any earlier mutation of the
    same card knew it: the card stores it, and the resolve is built from the
    stored card."""
    started, ended = SENT_AT - 95.0, SENT_AT
    encounter = "e_4c1d9a7b2f0e4a6c8d3b5f7a9c1e2d4f"
    card = Card(
        card_key="alley:person:1785952527.704-first1",
        level="silent",
        created_at=started,
        updated_at=ended,
        state_since_at=started,
        peak_level="silent",
        resolved=True,
        closed=True,
        kept_row=True,
    )
    payload = build_card_payload(
        card,
        "resolve",
        sound=False,
        subject_kind="person",
        place_class="yard",
        label="person",
        camera="alley",
        zone_name="parking_area",
        glyph="figure.walk",
        primary="Person \u00b7 Alley to Parking Area",
        subtitle="Alley \u2192 Parking Area",
        secondary="Left after 1 min \u00b7 2 cameras",
        event_ts=ended,
        media=HANDLE,
        encounter_id=encounter,
        cameras_path=["alley", "stairway"],
        thread_by_encounter=True,
        event_id="1785952590.101-again2",
        event_label="person",
        first_event_id="1785952527.704-first1",
        duration_s=ended - started,
        started_ts=started,
        ended_ts=ended,
    )
    payload["aps"]["interruption-level"] = "passive"
    payload["ephemeral"] = False
    return payload


def _build_card_push_test() -> dict[str, Any]:
    """The round-trip test push payload (alerts-slice2 §D), `card_push.json`'s
    sibling -- `mutation: "test"` rather than a real card mutation."""
    card = Card(
        card_key="test:apnstoke:1785952622",
        level="notify",
        created_at=SENT_AT,
        updated_at=SENT_AT,
        state_since_at=SENT_AT,
        peak_level="notify",
    )
    return build_card_payload(
        card,
        "test",
        sound=True,
        subject_kind="",
        place_class="",
        label="",
        camera="elsinore",
        zone_name="",
        glyph="checkmark.seal",
        primary="Test alert",
        secondary="Round trip from your server",
        event_ts=SENT_AT,
        deep_link="elsinore://doctor",
    )


def _build_push_silence() -> dict[str, Any]:
    from marcellus import db as db_mod
    from marcellus.push.card_store import upsert_card
    from marcellus.push.cards import Card

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # Start from the default ladder every build: `previous` reads the
        # live policy, which the silence itself changes.
        policy_settings.reset_for_tests()
        client = _make_client(tmp)
        conn = db_mod.open_sidecar(tmp / "marcellus.db")
        try:
            # No `zone_name` -- this card routed through the ladder table,
            # not a zone override, so the silence scope is `outcome_cell`
            # (the `zone` key absent entirely from the response).
            upsert_card(
                conn,
                Card(
                    card_key=CARD_KEY,
                    level="urgent",
                    created_at=SENT_AT - 60.0,
                    updated_at=SENT_AT,
                    state_since_at=SENT_AT - 60.0,
                    peak_level="urgent",
                ),
                subject_kind="package",
                place_class="doors",
                camera=CAMERA,
                zone_name="",
                label="package",
            )
        finally:
            conn.close()

        resp = client.post("/v1/push/silence", json={"card_key": CARD_KEY})
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_capabilities() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        client = _make_client(Path(td), with_sources=True)
        resp = client.get("/v1/capabilities")
        assert resp.status_code == 200
        body: dict[str, Any] = resp.json()
        return body


def _build_card_push() -> dict[str, Any]:
    card = Card(
        card_key=CARD_KEY,
        level="urgent",
        created_at=SENT_AT - 42.0,
        updated_at=SENT_AT,
        state_since_at=SENT_AT - 42.0,
        peak_level="urgent",
        sound_count=1,
        last_sound_at=SENT_AT - 42.0,
    )
    return build_card_payload(
        card,
        ESCALATE,
        sound=True,
        subject_kind="package",
        place_class="doors",
        label="package",
        camera=CAMERA,
        zone_name="front_door",
        glyph="shippingbox.fill",
        primary="Package at the Front Door",
        secondary="Seen from the Doorbell camera \u00b7 42 s",
        event_ts=SENT_AT - 42.0,
        media=HANDLE,
        deep_link=f"elsinore://camera/{CAMERA}",
        event_id=TRACK_ID,
        event_label="package",
        first_event_id=TRACK_ID,
        started_ts=SENT_AT - 42.0,
    )


# One Notification Center row per visit (`push.encounter_merge`): the four
# pushes of a visit that crosses cameras. Every one is under the first
# camera's ordinary card key, which is also the collapse id.
VISIT_KEY = "alley:person:1785952527.704-first1"
VISIT_FIRST = "1785952527.704-first1"
VISIT_ENCOUNTER = "e_4c1d9a7b2f0e4a6c8d3b5f7a9c1e2d4f"
VISIT_START = SENT_AT - 95.0


def _visit_payload(
    mutation: str, *, at: float, title: str, body: str, **extra: Any
) -> dict[str, Any]:
    closed = mutation == "resolve"
    card = Card(
        card_key=extra.pop("card_key", VISIT_KEY), level="silent",
        created_at=VISIT_START, updated_at=at, state_since_at=VISIT_START,
        peak_level="silent", resolved=closed, closed=closed, kept_row=True,
    )
    payload = build_card_payload(
        card, mutation, sound=False, subject_kind="person", place_class="yard",
        label="person", camera=extra.pop("camera", "alley"),
        zone_name=extra.pop("zone_name", "alley"), glyph="figure.walk",
        primary=title, secondary=body, event_ts=at, media=HANDLE,
        encounter_id=VISIT_ENCOUNTER, thread_by_encounter=True,
        started_ts=VISIT_START, **extra,
    )
    if closed:
        payload["aps"]["interruption-level"] = "passive"
    return payload


def _build_card_push_visit_create() -> dict[str, Any]:
    """The first camera sees the visitor: an ordinary create. Nothing in it
    says "visit" yet except `encounter_id`."""
    return _visit_payload(
        "create", at=VISIT_START + 1.0, title="Person in the Alley", body="Just showed up",
        event_id=VISIT_FIRST, event_label="person", first_event_id=VISIT_FIRST,
    )


def _build_card_push_visit_update() -> dict[str, Any]:
    """A second camera picks the visitor up: a passive enrich of the SAME
    row. `camera` stays the first camera; `event_id` is the second camera's
    track and `event_camera` says so; the title names where the visitor is
    now, the subtitle the path so far (wording round 4)."""
    return _visit_payload(
        "enrich", at=VISIT_START + 20.0, title="Person in the Parking Area",
        subtitle="Alley \u2192 Parking Area", body="Walking toward the house \u00b7 20 s",
        cameras_path=["alley", "stairway"],
        event_id="1785952545.332-second", event_label="person", event_camera="stairway",
        first_event_id=VISIT_FIRST,
    )


def _build_card_push_visit_fold() -> dict[str, Any]:
    """Late link: the second camera opened a row of its own before the
    encounter was known. This resolve removes that row (`ephemeral: true`)
    and `merged_into` names the row that carries the visit from here on. The
    update of that row (`card_push_visit_update.json`) follows it."""
    second = "1785952545.332-second"
    payload = _visit_payload(
        "resolve", at=VISIT_START + 22.0, title="Person in the Parking Area",
        body="Still around", card_key=f"stairway:person:{second}", camera="stairway",
        zone_name="parking_area", event_id=second, event_label="person",
        first_event_id=second, merged_into=VISIT_KEY,
    )
    payload["ephemeral"] = True
    return payload


def _build_card_push_visit_close() -> dict[str, Any]:
    """The last track of the visit ended: the resolve is the visit's close.
    Full camera and zone paths, duration, the ending track with its camera,
    and the track the visit began with. No later push follows."""
    payload = _visit_payload(
        "resolve", at=SENT_AT, title="Person \u00b7 Alley to Back Walkway",
        subtitle="Alley \u2192 Parking Area \u2192 Back Walkway",
        body="Left after 1 min \u00b7 3 cameras", cameras_path=["alley", "stairway", "shed"],
        zones_path=["alley", "parking_area", "back_walkway"], cameras_count=3,
        event_id="1785952590.101-third3", event_label="person", event_camera="shed",
        first_event_id=VISIT_FIRST, duration_s=95.0, ended_ts=SENT_AT,
    )
    payload["ephemeral"] = False
    return payload


# ---------------------------------------------------------------------------
# /v1 route goldens (Wave 6A-1) -- each builder spins up its own tiny
# TestClient over a canned Frigate/sidecar DB so the fixture is fully
# self-contained and never touches wall-clock time.
# ---------------------------------------------------------------------------


def _v1_client(
    tmp: Path, *, frigate_db: Path, sidecar_db: Path | None = None, change_enabled: bool = False
) -> TestClient:
    fake_config = tmp / "frigate-config.yml"
    fake_config.write_text("cameras: {}\n")
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000",
            config_path=fake_config,
            db_path=frigate_db,
        ),
        sidecar=SidecarSection(
            db_path=sidecar_db or (tmp / "marcellus.db"),
            bind_port=5001,
            require_frigate_auth=False,
        ),
        scrub=ScrubSection(enabled=False, retention_days=4, cache_dir=tmp / "scrub"),
        push=PushSection(enabled=False, push_settings_path=str(tmp / "push_settings.json")),
        face_enrich=FaceEnrichSection(enabled=True),
        change=ChangeSection(enabled=change_enabled),
    )
    return TestClient(create_app(settings))


def _build_v1_coverage() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(RECORDINGS_SCHEMA)
        conn.execute(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
            "segment_size) VALUES ('s0', 'doorbell', '/x/0.mp4', ?, ?, 10.0, 5.0)",
            (SENT_AT - 360, SENT_AT - 350),
        )
        conn.execute(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
            "segment_size) VALUES ('s1', 'doorbell', '/x/1.mp4', ?, ?, 10.0, 5.0)",
            (SENT_AT - 350, SENT_AT - 340),
        )
        conn.commit()
        conn.close()
        client = _v1_client(tmp, frigate_db=frigate_db)
        with mock.patch("time.time", return_value=SENT_AT):
            resp = client.get(
                "/v1/coverage/doorbell",
                params={"start": SENT_AT - 400, "end": SENT_AT},
            )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_encounters() -> dict[str, Any]:
    """`GET /v1/encounters` over four canned encounters: a multi-camera alert
    (person + dog, a merged stop and a return visit), a single-camera detection
    that falls back to the camera name, a sealed single-zone delivery identified as Amazon,
    and a brief passer-by on the sidewalk (the one stamped `background` row).
    Newest first; every row carries its computed `title` and its notability stamp."""
    from marcellus import db as db_mod
    from marcellus.encounters import notability
    from marcellus.encounters.linker import Atom, LinkDecision
    from marcellus.encounters.observations import Direction
    from marcellus.encounters.store import upsert_atom

    # A fixed location and zone map (not the host's clock or live policy) so
    # the "night" rule and place classes are the same file on every machine.
    def _stamper(members: list[dict[str, Any]]) -> notability.Stamp:
        return notability.stamp(
            members, zone_classes={}, linger_s=60.0, latitude=47.6, longitude=-122.3
        )

    def _atom(
        atom_id: str,
        camera: str,
        start: float,
        *,
        labels: tuple[str, ...],
        zones: tuple[str, ...] = (),
        sub_labels: tuple[str, ...] = (),
        severity: str,
    ) -> Atom:
        return Atom(
            atom_id=atom_id,
            camera=camera,
            start_time=start,
            end_time=start + 12.0,
            labels=labels,
            zones=zones,
            event_ids=(f"{start}-{atom_id}",),
            sub_labels=sub_labels,
            severity=severity,
        )

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        sqlite3.connect(frigate_db).close()
        sidecar_db = tmp / "marcellus.db"
        sconn = db_mod.open_sidecar(sidecar_db)
        try:
            base = SENT_AT - 7200.0
            # (encounter id, link reason, atom). The first atom of an encounter
            # founds it ("new"); later ones join ("adjacent").
            plan = [
                (
                    "enc_walk", "new",
                    _atom("r1", "street-cam", base, labels=("person",),
                          zones=("sidewalk",), severity="detection"),
                ),
                (
                    "enc_walk", "adjacent",
                    _atom("r2", "yard-cam", base + 30, labels=("dog", "person"),
                          zones=("front_garden",), severity="detection"),
                ),
                # Back-to-back on one camera: merges into one stop.
                (
                    "enc_walk", "adjacent",
                    _atom("r2b", "yard-cam", base + 45, labels=("person",),
                          zones=("front_garden",), severity="detection"),
                ),
                (
                    "enc_walk", "adjacent",
                    _atom("r3", "porch-cam", base + 60, labels=("person",),
                          zones=("front_door",), severity="alert"),
                ),
                # Return to an earlier camera: its own stop.
                (
                    "enc_walk", "adjacent",
                    _atom("r6", "street-cam", base + 90, labels=("person",),
                          zones=("sidewalk",), severity="detection"),
                ),
                # Single-camera detection, no zone: camera fallback.
                (
                    "enc_raccoon", "new",
                    _atom("r4", "gate-face", base + 1800, labels=("raccoon",),
                          severity="detection"),
                ),
                # A brief walk past on the sidewalk: background.
                (
                    "enc_passerby", "new",
                    _atom("r7", "street-cam", base + 5400, labels=("person",),
                          zones=("sidewalk",), severity="detection"),
                ),
                # Sealed delivery, recognised brand, one zone.
                (
                    "enc_delivery", "new",
                    _atom("r5", "porch-cam", base + 3600, labels=("package", "person"),
                          zones=("front_door",), sub_labels=("amazon",), severity="alert"),
                ),
            ]
            # Stops carry their lead event's `event_id`/`label`. The label is
            # the one read at link time when recorded (r2's two-label review
            # names its first detection a dog), else the review's only label;
            # the two-label delivery review (r5) with none recorded stays null.
            lead_labels = {"r2": "dog"}
            for encounter_id, reason, atom in plan:
                decision = LinkDecision(encounter_id, reason, 1.0 if reason == "new" else 0.9)
                lead = lead_labels.get(atom.atom_id)
                direction = (
                    Direction("", "", "", None, "none", lead_label=lead) if lead else None
                )
                upsert_atom(
                    sconn, atom, decision, atom.start_time, stamper=_stamper, direction=direction
                )
            sconn.execute(
                "UPDATE encounters SET sealed_at = ? WHERE id IN ('enc_walk', 'enc_delivery')",
                (SENT_AT - 600.0,),
            )
            # Faces: a named regular on the walk (r1, r3) and an unnamed new
            # person on the yard camera (r2), so `people` is populated.
            from marcellus.faces import enrich as enrich_mod

            for cid, name, vec in ((1, "Horatio", [1.0, 0.0]), (2, None, [0.0, 1.0])):
                sconn.execute(
                    "INSERT INTO face_clusters (cluster_id, name, centroid, observation_count, "
                    "created_at, last_seen_at) VALUES (?, ?, ?, 1, '', ?)",
                    (cid, name, enrich_mod.pack_embedding(vec), base),
                )
            faces = [
                (f"{base}-r1", 1, base),
                (f"{base + 60}-r3", 1, base + 60),
                (f"{base - 86400.0}-old", 1, base - 86400.0),
                (f"{base + 30}-r2", 2, base + 30),
            ]
            for eid, cid, ts in faces:
                sconn.execute(
                    "INSERT INTO face_enrichments (event_id, camera, event_start_ts, cluster_id, "
                    "status, processed_at) VALUES (?, 'street-cam', ?, ?, 'enriched', '')",
                    (eid, ts, cid),
                )
            sconn.commit()
        finally:
            sconn.close()

        client = _v1_client(tmp, frigate_db=frigate_db, sidecar_db=sidecar_db)
        with mock.patch("time.time", return_value=SENT_AT):
            resp = client.get("/v1/encounters")
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_scrub_sheets() -> dict[str, Any]:
    from marcellus import db as db_mod

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(RECORDINGS_SCHEMA)
        conn.execute(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
            "segment_size) VALUES ('s0', 'doorbell', '/x/0.mp4', ?, ?, 10.0, 5.0)",
            (SENT_AT - 40, SENT_AT - 30),
        )
        conn.commit()
        conn.close()

        sidecar_db = tmp / "marcellus.db"
        sconn = db_mod.open_sidecar(sidecar_db)
        try:
            start = 1_785_380_400.0
            db_mod.upsert_scrub_sheet(
                sconn,
                camera="doorbell",
                start_ts=start,
                interval_s=1.0,
                cols=12,
                rows=8,
                cell_w=320,
                cell_h=180,
                count=24,
                path="doorbell/1.0/x.jpg",
                complete=False,
            )
            sconn.commit()
        finally:
            sconn.close()

        client = _v1_client(tmp, frigate_db=frigate_db, sidecar_db=sidecar_db)
        resp = client.get(
            "/v1/scrub/doorbell/sheets",
            params={"start": start, "end": start + 200},
        )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


#: SpeciesNet's second opinion on a night "raccoon" that was a rat, as
#: wildlife/events.py stores it.
_RAT_SPECIES = {
    "verdict": "animal", "label": "rodent", "score": 0.8312,
    "common_name": "brown rat", "common_score": 0.6104,
    "candidates": [{"label": "rodent", "score": 0.8312},
                   {"label": "raccoon", "score": 0.0911},
                   {"label": "animal", "score": 0.0402}],
    "top_classes": [{"name": "brown rat", "score": 0.6104},
                    {"name": "rodent", "score": 0.2208},
                    {"name": "northern raccoon", "score": 0.0911}],
    "model": "speciesnet-v4.0.3a-crop",
}
#: And on a dog it called a cat: kept, but never names the event.
_DOG_CAT_SPECIES = {
    "verdict": "animal", "label": "cat", "score": 0.9502,
    "common_name": "domestic cat", "common_score": 0.95,
    "candidates": [{"label": "cat", "score": 0.9502},
                   {"label": "dog", "score": 0.024},
                   {"label": "canid", "score": 0.013}],
    "top_classes": [{"name": "domestic cat", "score": 0.95},
                    {"name": "domestic dog", "score": 0.024},
                    {"name": "canis species", "score": 0.013}],
    "model": "speciesnet-v4.0.3a-crop",
}


def _seed_event_species(
    sidecar_db: Path, event_id: str, camera: str, frigate_label: str, start: float,
    species: dict[str, Any],
) -> None:
    from marcellus.wildlife import events

    sp = events.opinion(species, frigate_label, keep_labels=["dog"])
    conn = db.open_sidecar(sidecar_db)
    conn.execute(
        "INSERT INTO event_species (event_id, camera, frigate_label, start_time, status, "
        "species_json, named_label, classified_at) VALUES (?, ?, ?, ?, 'done', ?, ?, ?)",
        (event_id, camera, frigate_label, start, json.dumps(sp),
         sp["label"] if sp["named"] else None, SENT_AT),
    )
    conn.commit()
    conn.close()


def _build_v1_reel() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(RECORDINGS_SCHEMA)
        conn.executescript(FULL_EVENT_SCHEMA)
        conn.executescript(REVIEWSEGMENT_SCHEMA)
        conn.execute(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
            "segment_size) VALUES ('s0', 'doorbell', '/x/0.mp4', ?, ?, 10.0, 5.0)",
            (SENT_AT - 200, SENT_AT - 190),
        )
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('e1', 'doorbell', 'package', ?, "
            "?, 0.91, '[\"front_door\"]', 'amazon', 1, 1, ?)",
            (
                SENT_AT - 150,
                SENT_AT - 140,
                json.dumps({"top_score": 0.91, "box": [0.4125, 0.55, 0.1, 0.1875]}),
            ),
        )
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot) VALUES ('e2', 'doorbell', 'person', ?, NULL, "
            "0.5, '[]', NULL, 0, 1)",
            (SENT_AT - 50,),
        )
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('e3', 'doorbell', 'raccoon', ?, "
            "?, 0.66, '[]', NULL, 1, 1, ?)",
            (SENT_AT - 120, SENT_AT - 100, json.dumps({"top_score": 0.66})),
        )
        conn.execute(
            "INSERT INTO reviewsegment (id, camera, start_time, end_time, severity, data) "
            "VALUES ('r1', 'doorbell', ?, ?, 'alert', ?)",
            (
                SENT_AT - 152,
                SENT_AT - 138,
                json.dumps({"objects": ["package"], "zones": ["front_door"], "detections": ["e1"]}),
            ),
        )
        conn.commit()
        conn.close()
        _seed_event_species(
            tmp / "marcellus.db", "e3", "doorbell", "raccoon", SENT_AT - 120, _RAT_SPECIES
        )

        client = _v1_client(tmp, frigate_db=frigate_db)

        async def _fixed_motion(
            request: object, camera: str, start: float, end: float, scale: float
        ) -> tuple[list[float], bool]:
            n = int((end - start) / scale)
            return [0.0] * n, False

        from marcellus.routes import scrub as scrub_routes

        with (
            mock.patch("time.time", return_value=SENT_AT),
            mock.patch.object(scrub_routes, "_fetch_and_aggregate_motion", _fixed_motion),
        ):
            resp = client.get(
                "/v1/reel/doorbell",
                params={"start": SENT_AT - 300, "end": SENT_AT, "motion_scale": 10},
            )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_motion() -> dict[str, Any]:
    """`/v1/motion` with the absolute series: six 60 s buckets holding a
    segment straddling the window start and a bucket edge, a recording gap,
    a zero-duration row (skipped), a NULL-motion row and an overlapping
    segment, over two hours of history for `rate_reference`."""
    camera = "yard"
    w = SENT_AT - 360
    rows: list[tuple[float, float, int | None]] = [
        (SENT_AT - 7200 + 60 * i, 60.0, (0, 30, 60, 120, 600)[i % 5]) for i in range(110)
    ]
    rows += [
        (w - 5, 60.0, 120),
        (w + 55, 60.0, 0),
        # no recordings for [w + 115, w + 190)
        (w + 190, 60.0, 600),
        (w + 250, 0.0, 999),
        (w + 250, 60.0, None),
        (w + 300, 30.0, 90),
    ]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(RECORDINGS_SCHEMA)
        conn.executemany(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
            "motion, segment_size) VALUES (?, ?, ?, ?, ?, ?, ?, 5.0)",
            [
                (f"m{i}", camera, f"/x/m{i}.mp4", start, start + duration, duration, motion)
                for i, (start, duration, motion) in enumerate(rows)
            ],
        )
        conn.commit()
        conn.close()

        client = _v1_client(tmp, frigate_db=frigate_db)

        async def _fixed_motion(
            request: object, camera: str, start: float, end: float, scale: float
        ) -> tuple[list[float], bool]:
            # Frigate's own 0-100, normalised to this window's peak.
            return [18.3, 0.0, 0.0, 100.0, 16.7, 22.5], False

        from marcellus.routes import scrub as scrub_routes

        with (
            mock.patch("time.time", return_value=SENT_AT),
            mock.patch.object(scrub_routes, "_fetch_and_aggregate_motion", _fixed_motion),
        ):
            resp = client.get(
                f"/v1/motion/{camera}",
                params={"start": w, "end": SENT_AT, "scale": 60},
            )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        assert "rate_reference" in body, body  # the fixture must show every field
        return body


def _build_v1_highlights() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(RECORDINGS_SCHEMA)
        conn.executescript(FULL_EVENT_SCHEMA)
        conn.execute(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
            "segment_size) VALUES ('s0', 'doorbell', '/x/0.mp4', ?, ?, 10.0, 5.0)",
            (SENT_AT - 400, SENT_AT - 390),
        )
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('h0', 'doorbell', 'person', ?, "
            "?, NULL, '[]', NULL, 1, 1, ?)",
            (
                SENT_AT - 300,
                SENT_AT - 295,
                json.dumps({"top_score": 0.91, "max_severity": "alert"}),
            ),
        )
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('h1', 'doorbell', 'car', ?, "
            "?, NULL, '[]', NULL, 1, 0, ?)",
            (SENT_AT - 200, SENT_AT - 195, json.dumps({"top_score": 0.62})),
        )
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('h2', 'doorbell', 'person', ?, "
            "NULL, NULL, '[]', NULL, 0, 0, ?)",
            (SENT_AT - 20, json.dumps({"top_score": 0.7, "max_severity": "detection"})),
        )
        conn.commit()
        conn.close()

        client = _v1_client(tmp, frigate_db=frigate_db)
        resp = client.get(
            "/v1/highlights/doorbell",
            params={"before": SENT_AT, "limit": 50},
        )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_events_search() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(FULL_EVENT_SCHEMA)
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('se1', 'doorbell', 'person', ?, "
            "?, NULL, '[\"front_door\"]', 'amazon', 1, 1, ?)",
            (SENT_AT - 300, SENT_AT - 295, json.dumps({"score": 0.91})),
        )
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('se2', 'doorbell', 'raccoon', ?, "
            "?, NULL, '[]', NULL, 1, 1, ?)",
            (SENT_AT - 200, SENT_AT - 180, json.dumps({"score": 0.66})),
        )
        conn.commit()
        conn.close()
        _seed_event_species(
            tmp / "marcellus.db", "se2", "doorbell", "raccoon", SENT_AT - 200, _RAT_SPECIES
        )

        client = _v1_client(tmp, frigate_db=frigate_db)
        resp = client.get(
            "/v1/events/search",
            params={"cameras": "doorbell", "labels": "person,raccoon", "limit": 10},
        )
        assert resp.status_code == 200, resp.text
        body: list[Any] = resp.json()
        return {"results": body}


def _build_v1_events_species() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(FULL_EVENT_SCHEMA)
        conn.close()
        _seed_event_species(
            tmp / "marcellus.db", "ev-rat", "garden", "raccoon", SENT_AT - 600, _RAT_SPECIES
        )
        _seed_event_species(
            tmp / "marcellus.db", "ev-dog", "gate", "dog", SENT_AT - 300, _DOG_CAT_SPECIES
        )
        client = _v1_client(tmp, frigate_db=frigate_db)
        resp = client.get(
            "/v1/events/species", params={"ids": "ev-rat,ev-dog,ev-unclassified"}
        )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_events_related() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(FULL_EVENT_SCHEMA)
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('re1', 'doorbell', 'person', ?, "
            "?, NULL, '[]', NULL, 1, 1, ?)",
            (SENT_AT - 300, SENT_AT - 290, json.dumps({"score": 0.91})),
        )
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "sub_label, has_clip, has_snapshot, data) VALUES ('re2', 'street', 'person', ?, "
            "?, NULL, '[]', NULL, 1, 1, ?)",
            (SENT_AT - 298, SENT_AT - 288, json.dumps({"score": 0.75})),
        )
        conn.commit()
        conn.close()

        client = _v1_client(tmp, frigate_db=frigate_db)
        resp = client.get("/v1/events/re1/related")
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_push_map_live() -> dict[str, Any]:
    from marcellus.push.situations import TrackStore

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(FRIGATE_EVENT_SCHEMA)
        conn.commit()
        conn.close()

        client = _v1_client(tmp, frigate_db=frigate_db)
        policy_settings.reset_for_tests()
        active = dict(policy_settings.get_active())
        active.update(
            {
                "camera_optics": {"doorbell": {"hfov": 90.0, "mount_ft": 10.0, "tilt_deg": 12.0}},
                "camera_layout": {"doorbell": {"x": 0.5, "y": 0.5, "azimuth": 0.0, "fov": 90.0}},
                "map_scale_ft": 200.0,
            }
        )
        policy_settings.apply_settings(active)

        class _Engine:
            tracks = TrackStore()

        engine = _Engine()
        engine.tracks.observe_object(
            "doorbell",
            "t1",
            (),
            now=SENT_AT,
            path_data=((0.5, 0.7, SENT_AT),),
            label="person",
        )
        client.app.state.push_engine = engine

        with mock.patch("time.time", return_value=SENT_AT):
            resp = client.get("/v1/push/map/live", params={"debug": 1})
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body



def _site_api_client(tmp: Path, *, with_pack: bool) -> TestClient:
    """The standard test app plus a synthetic site model dir (and pack)."""
    from marcellus.config import SiteModelSection
    from marcellus.push import site_pack
    from tests.site_api_support import VERSION, write_model_dir
    from tests.synth_site_pack import build_pack_dict

    client = _make_client(tmp)
    model_dir = write_model_dir(tmp / "site-model", glb=True, mtime=SENT_AT)
    pack = tmp / "pack.json"
    pack.write_text(json.dumps({**build_pack_dict(), "model_version": VERSION}))
    client.app.state.settings.site_model = SiteModelSection(
        enabled=with_pack, pack_path=str(pack) if with_pack else "", model_dir=str(model_dir),
    )
    site_pack.configure(with_pack, str(pack) if with_pack else "")
    return client


def _build_v1_capabilities_site() -> dict[str, Any]:
    from marcellus.push import site_pack
    from marcellus.push.objects import ObjectTracker

    with tempfile.TemporaryDirectory() as td:
        try:
            client = _site_api_client(Path(td), with_pack=True)
            client.app.state.object_tracker = ObjectTracker()
            resp = client.get("/v1/capabilities")
            assert resp.status_code == 200, resp.text
            body: dict[str, Any] = resp.json()
            return body
        finally:
            site_pack.reset_for_tests()


def _build_v1_site_model() -> dict[str, Any]:
    from marcellus.config import SiteGeoSection
    from marcellus.push import site_pack

    with tempfile.TemporaryDirectory() as td:
        try:
            client = _site_api_client(Path(td), with_pack=True)
            # Synthetic location (never a real one) so the fixture shows `geo`.
            client.app.state.settings.site_model.geo = SiteGeoSection(
                latitude=45.00004, longitude=-120.0, north_offset_deg=12.5
            )
            resp = client.get("/v1/site/model")
            assert resp.status_code == 200, resp.text
            body: dict[str, Any] = resp.json()
            return body
        finally:
            site_pack.reset_for_tests()


def _build_v1_site_objects_live() -> dict[str, Any]:
    from marcellus.push import site_pack
    from marcellus.push.objects import ObjectTracker
    from tests.site_api_support import drive

    with tempfile.TemporaryDirectory() as td:
        try:
            client = _site_api_client(Path(td), with_pack=True)
            tracker = ObjectTracker()
            client.app.state.object_tracker = tracker
            drive(client.app, tracker, SENT_AT)
            with mock.patch("time.time", return_value=SENT_AT + 0.25):
                resp = client.get("/v1/site/objects/live")
            assert resp.status_code == 200, resp.text
            body: dict[str, Any] = resp.json()
            return body
        finally:
            site_pack.reset_for_tests()


def _build_v1_push_map_track() -> dict[str, Any]:
    from marcellus.push.situations import TrackStore

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(FRIGATE_EVENT_SCHEMA)
        conn.commit()
        conn.close()

        client = _v1_client(tmp, frigate_db=frigate_db)
        policy_settings.reset_for_tests()
        active = dict(policy_settings.get_active())
        active.update(
            {
                "camera_optics": {"doorbell": {"hfov": 90.0, "mount_ft": 10.0, "tilt_deg": 12.0}},
                "camera_layout": {"doorbell": {"x": 0.5, "y": 0.5, "azimuth": 0.0, "fov": 90.0}},
                "map_scale_ft": 200.0,
                "secure_area": {"x0": 0.4, "y0": 0.4, "x1": 0.6, "y1": 0.6},
            }
        )
        policy_settings.apply_settings(active)

        class _Engine:
            tracks = TrackStore()

        engine = _Engine()
        path = tuple((0.5, 0.6 + 0.05 * i, SENT_AT - (2 - i)) for i in range(3))
        engine.tracks.observe_object(
            "doorbell",
            "ev1",
            (),
            now=SENT_AT,
            path_data=path,
            label="person",
        )
        client.app.state.push_engine = engine

        resp = client.get(
            "/v1/push/map/track",
            params={"camera": "doorbell", "event_id": "ev1"},
        )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


#: Real Bernardo `/api/events` rows (animal, person, empty) captured
#: 2026-10-15 -- the external-sources goldens are built from these through
#: the same adapter + builders the routes use.
_BERNARDO_ROWS = (
    Path(__file__).resolve().parent / "fixtures" / "external" / "bernardo" / "api_events_list.json"
)


def _bernardo_sightings() -> list[Any]:
    import dataclasses

    from marcellus.config import BernardoSourceConfig
    from marcellus.external.bernardo import BernardoSource

    rows = json.loads(_BERNARDO_ROWS.read_text())
    # A clock long past every row: settled regardless of classification.
    source = BernardoSource(
        BernardoSourceConfig(id="bernardo", base_url="http://bernardo.invalid:8000"),
        clock=lambda: SENT_AT,
    )
    parsed = [source.parse_row(r) for r in rows]
    # The animal row as marcellus's SpeciesNet pass leaves it (wildlife/sightings.py).
    return [
        dataclasses.replace(s, species={
            "verdict": "animal", "label": "raccoon", "score": 0.9942,
            "common_name": "northern raccoon", "common_score": 0.994,
            "candidates": [{"label": "raccoon", "score": 0.9942},
                           {"label": "possum", "score": 0.0021},
                           {"label": "cat", "score": 0.0009}],
            "top_classes": [{"name": "northern raccoon", "score": 0.994},
                            {"name": "blank", "score": 0.0031},
                            {"name": "virginia opossum", "score": 0.0021}],
            "model": "speciesnet-v4.0.3a-crop",
            "boxes": [{"index": 0, "verdict": "animal", "label": "raccoon", "score": 0.9942,
                       "common_name": "northern raccoon", "common_score": 0.994,
                       "candidates": [{"label": "raccoon", "score": 0.9942},
                                      {"label": "possum", "score": 0.0021},
                                      {"label": "cat", "score": 0.0009}],
                       "top_classes": [{"name": "northern raccoon", "score": 0.994},
                                       {"name": "blank", "score": 0.0031},
                                       {"name": "virginia opossum", "score": 0.0021}]}],
        }) if s.subject == "animal" else s
        for s in parsed
    ]


def _build_v1_sightings() -> dict[str, Any]:
    from marcellus.models.wire import SightingsResponse
    from marcellus.routes.sources import sighting_summary

    sightings = _bernardo_sightings()
    body = {
        "sightings": [sighting_summary(s, "Wildlife camera") for s in sightings],
        "next_before": None,
    }
    out: dict[str, Any] = SightingsResponse.model_validate(body).model_dump(mode="json")
    return out


def _build_v1_sighting_detail() -> dict[str, Any]:
    from marcellus.models.wire import SightingDetail
    from marcellus.routes.sources import sighting_detail

    animal = _bernardo_sightings()[0]
    body = sighting_detail(animal, "Wildlife camera")
    out: dict[str, Any] = SightingDetail.model_validate(body).model_dump(mode="json")
    return out


_GOLDEN_CHAIN: list[dict[str, Any]] = [
    {
        "start_ts": 1_785_900_000.0,
        "end_ts": 1_786_000_000.0,
        "chain": "legacy",
        "codec": "flac",
        "bit_depth": 16,
        "highpass_hz": 80.0,
        "digital_gain_db": 12.0,
        "limiter": True,
        "gain_db": 20.0,
    },
    {
        "start_ts": 1_786_000_000.0,
        "end_ts": 1_786_072_800.0,
        "chain": "raw",
        "codec": "flac",
        "bit_depth": 24,
        "highpass_hz": None,
        "digital_gain_db": 0.0,
        "limiter": False,
        "gain_db": 11.0,
    },
]
_GOLDEN_CHANGES: list[dict[str, Any]] = [
    {"ts": 1_786_000_000.0, "from": "legacy", "to": "raw", "level_offset_db": -9.0}
]


def _build_v1_source_audio() -> dict[str, Any]:
    from marcellus.external.bernardo import _parse_chain, _parse_changes
    from marcellus.external.types import AudioCoverage, HumLine
    from marcellus.models.wire import SourceAudioResponse
    from marcellus.routes.sources import _history_info

    cov = AudioCoverage(
        start=1_785_900_000.0,
        end=1_786_072_800.0,
        ranges=((1_785_900_000.0, 1_786_000_000.0), (1_786_000_040.0, 1_786_072_800.0)),
        max_s=600.0,
        bit_depth=24,
        chain=_parse_chain(_GOLDEN_CHAIN),
        changes=_parse_changes(_GOLDEN_CHANGES),
    )
    body = {
        "source": "bernardo",
        "source_name": "Wildlife camera",
        "history": _history_info(None, cov, True, True),
        "hum": [{"hz": h.hz, "width_hz": h.width_hz} for h in (HumLine(27.1, 4.2),)],
    }
    out: dict[str, Any] = SourceAudioResponse.model_validate(body).model_dump(
        mode="json", by_alias=True
    )
    return out


def _build_v1_source_audio_activity() -> dict[str, Any]:
    from marcellus.external.bernardo import _parse_activity
    from marcellus.models.wire import AudioActivityResponse
    from marcellus.routes.sources import activity_wire

    bands = [
        {"name": "low", "lo_hz": 100, "hi_hz": 1000},
        {"name": "mid", "lo_hz": 1000, "hi_hz": 4000},
        {"name": "high", "lo_hz": 4000, "hi_hz": 10000},
        {"name": "all", "lo_hz": 100, "hi_hz": 20000},
    ]
    level = {
        "low": [-61.2, -58.0, None, -40.3],
        "mid": [-70.0, -66.4, None, -55.5],
        "high": [-80.1, -79.9, None, -75.0],
        "all": [-60.0, -57.6, None, -39.9],
    }
    peak = {
        "low": [-48.0, -45.2, None, -30.1],
        "mid": [-60.0, -52.3, None, -45.5],
        "high": [-70.1, -69.0, None, -65.0],
        "all": [-47.0, -44.9, None, -29.9],
    }
    got = _parse_activity(
        {
            "start_ts": 1_785_999_960.0,
            "step_s": 60,
            "bands": bands,
            "level": level,
            "peak": peak,
            "pending": 2,
            "server_ts": 1_786_000_200.5,
            "chain": _GOLDEN_CHAIN,
            "changes": _GOLDEN_CHANGES,
        }
    )
    out: dict[str, Any] = AudioActivityResponse.model_validate(activity_wire(got)).model_dump(
        mode="json", by_alias=True
    )
    return out


def _build_v1_source_audio_quality() -> dict[str, Any]:
    from marcellus.external.bernardo import _parse_quality
    from marcellus.models.wire import AudioQualityResponse
    from marcellus.routes.sources import quality_wire

    got = _parse_quality(
        {
            "segments": [
                {
                    "start_ts": 1_785_999_000.0,
                    "seconds": 300.0,
                    "samples": 14_400_000,
                    "bit_depth": 24,
                    "clipped": 0,
                    "peak_dbfs": -12.5,
                    "lost_s": 0.0,
                    "overruns": 0,
                    "gain_db": 11.0,
                    "clock_offset_ms": 3.5,
                    "clock_synced": True,
                },
                {
                    "start_ts": 1_785_999_300.0,
                    "seconds": 300.0,
                    "samples": 14_400_000,
                    "bit_depth": 16,
                    "clipped": None,
                    "peak_dbfs": -3.0,
                    "lost_s": 0.25,
                    "overruns": 1,
                    "gain_db": 20.0,
                    "clock_offset_ms": None,
                    "clock_synced": None,
                },
            ],
            "clock_ppm": 1.5,
            "totals": {"clipped": 0, "lost_s": 0.25, "overruns": 1},
            "server_ts": 1_786_000_200.5,
        }
    )
    out: dict[str, Any] = AudioQualityResponse.model_validate(quality_wire(got)).model_dump(
        mode="json"
    )
    return out


def _build_v1_source_audio_quality_hourly() -> dict[str, Any]:
    from marcellus.external.bernardo import _parse_quality_hourly
    from marcellus.models.wire import AudioQualityHourlyResponse
    from marcellus.routes.sources import quality_hourly_wire

    got = _parse_quality_hourly(
        {
            "hours": [
                {
                    "hour_ts": 1_785_996_000.0,
                    "segments": 12,
                    "clipped": 0,
                    "clipped_segments": 0,
                    "peak_dbfs": -10.0,
                    "lost_s": 0.0,
                    "overruns": 0,
                    "gain_db": 11.0,
                    "clock_ppm": 1.5,
                },
                {
                    "hour_ts": 1_785_999_600.0,
                    "segments": 12,
                    "clipped": 3,
                    "clipped_segments": 1,
                    "peak_dbfs": -0.1,
                    "lost_s": 0.25,
                    "overruns": 1,
                    "gain_db": 20.0,
                    "clock_ppm": None,
                },
            ]
        }
    )
    out: dict[str, Any] = AudioQualityHourlyResponse.model_validate(
        quality_hourly_wire(got)
    ).model_dump(mode="json")
    return out


def _build_people_client(tmp: Path) -> TestClient:
    """A `/v1/people` app over four canned clusters (fixed times, days counted in Los Angeles):
    a named, followed, noted regular (3 days, one sighting excluded and so
    invisible); an unnamed regular close to a fourth cluster; a single-day
    unnamed `new`; and a near-duplicate of the second (the merge suggestion)."""
    from marcellus import db as db_mod
    from marcellus.faces import enrich

    frigate_db = tmp / "frigate.db"
    sqlite3.connect(frigate_db).close()
    sidecar_db = tmp / "marcellus.db"
    conn = db_mod.open_sidecar(sidecar_db)
    try:
        day = 86400.0
        base = 1_785_900_000.0  # 2026-08-05 03:20 UTC; local days differ from UTC ones
        vecs = {1: [1.0, 0.0], 2: [0.0, 1.0], 3: [-1.0, 0.0], 4: [0.05, 1.0]}
        names = {1: "Horatio"}
        for cid, vec in vecs.items():
            conn.execute(
                "INSERT INTO face_clusters (cluster_id, name, centroid, observation_count, "
                "created_at, last_seen_at, followed_at, note) VALUES (?, ?, ?, 1, '', ?, ?, ?)",
                (
                    cid,
                    names.get(cid),
                    enrich.pack_embedding(vec),
                    base,
                    base - 3600.0 if cid == 1 else None,
                    "the neighbour" if cid == 1 else None,
                ),
            )
        # (event, cluster, camera, start, quality, excluded, has crop)
        plan = [
            ("e1a", 1, "gate-face", base, 0.9, False, True),
            ("e1b", 1, "alley-wide", base + day, 0.7, False, True),
            ("e1c", 1, "gate-face", base + 2 * day + 7200.0, 0.8, False, True),
            ("e1x", 1, "gate-face", base + 3 * day, 0.5, True, True),
            ("e2a", 2, "shed", base + 3600.0, 0.6, False, True),
            ("e2b", 2, "shed", base + day + 3600.0, 0.5, False, False),
            ("e3a", 3, "street", base + 7200.0, 0.4, False, False),
            ("e4a", 4, "doorbell", base + 600.0, 0.3, False, True),
        ]
        for eid, cid, cam, start, q, excluded, crop in plan:
            conn.execute(
                "INSERT INTO face_enrichments (event_id, camera, event_start_ts, cluster_id, "
                "distance, best_quality, best_frame_ts, status, processed_at, excluded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'enriched', '', ?)",
                (eid, cam, start, cid, 0.31, q, start + 4.5, "x" if excluded else None),
            )
            if crop:
                conn.execute(
                    "INSERT INTO face_crops (event_id, rank, quality, frame_ts, bbox, used, "
                    "crop_path) VALUES (?, 0, ?, ?, '[0,0,1,1]', 1, ?)",
                    (eid, q, start + 4.5, f"{eid}/0.jpg"),
                )
        conn.commit()
    finally:
        conn.close()
    return _v1_client(tmp, frigate_db=frigate_db, sidecar_db=sidecar_db)


_PEOPLE_TZ = "America/Los_Angeles"


def _get_people(path: str, **params: Any) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        client = _build_people_client(Path(td))
        with mock.patch("time.time", return_value=SENT_AT):
            resp = client.get(path, params={"tz": _PEOPLE_TZ, **params})
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_people() -> dict[str, Any]:
    return _get_people("/v1/people")


def _build_v1_person() -> dict[str, Any]:
    return _get_people("/v1/people/1")


def _build_v1_person_sightings() -> dict[str, Any]:
    return _get_people("/v1/people/1/sightings")


def _build_v1_people_by_events() -> dict[str, Any]:
    return _get_people("/v1/people/by-events", ids="e1b,nope")


def _build_v1_people_merge_suggestions() -> dict[str, Any]:
    return _get_people("/v1/people/merge-suggestions")


def _build_v1_people_merge_suggestions_dismiss() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        client = _build_people_client(Path(td))
        resp = client.post("/v1/people/merge-suggestions/dismiss", json={"ids": [4, 2]})
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _not_face_call(method: str, path: str, *, mark_first: bool = False) -> dict[str, Any]:
    """Cluster 2 (two shed sightings) as the junk identity: give its sightings
    embeddings so they become examples, then call `path`."""
    from marcellus import db as db_mod
    from marcellus.faces import enrich

    with tempfile.TemporaryDirectory() as td:
        client = _build_people_client(Path(td))
        conn = db_mod.open_sidecar(Path(td) / "marcellus.db")
        try:
            for eid, vec in (("e2a", [0.0, 1.0]), ("e2b", [0.1, 1.0])):
                conn.execute(
                    "UPDATE face_enrichments SET embedding = ? WHERE event_id = ?",
                    (enrich.pack_embedding(vec), eid),
                )
            conn.commit()
        finally:
            conn.close()
        with mock.patch("time.time", return_value=SENT_AT):
            if mark_first:
                assert client.post("/v1/people/2/not-face").status_code == 200
            resp = client.request(method, path)
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_people_not_face_preview() -> dict[str, Any]:
    return _not_face_call("GET", "/v1/people/2/not-face")


def _build_v1_people_not_face_mark() -> dict[str, Any]:
    return _not_face_call("POST", "/v1/people/2/not-face")


def _build_v1_people_not_face_list() -> dict[str, Any]:
    return _not_face_call("GET", "/v1/people/not-face", mark_first=True)


#: Change-grid fixtures: blobs are written directly (no JPEG decode) so the
#: golden files cannot move with the Pillow version.
_CHG_START = 1_785_380_400.0
_CHG_GW, _CHG_GH = 48, 27


def _change_fixture_env(tmp: Path) -> TestClient:
    from array import array

    from marcellus import db as db_mod
    from marcellus.scrub import change as change_mod
    from marcellus.scrub import change_pass

    frigate_db = tmp / "frigate.db"
    conn = sqlite3.connect(frigate_db)
    conn.executescript(RECORDINGS_SCHEMA)
    conn.execute(
        "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
        "segment_size) VALUES ('s0', 'doorbell', '/x/0.mp4', ?, ?, 10.0, 5.0)",
        (_CHG_START, _CHG_START + 10),
    )
    conn.commit()
    conn.close()

    n = _CHG_GW * _CHG_GH
    # 24 frames: no basis, 9 static, a person crossing cells 600..603 for 3
    # frames, then static; a whole-frame jump at frame 20.
    records = []
    for i in range(24):
        if i == 0:
            records.append(change_mod.Record(change_mod.STATUS_NO_BASIS, False, b""))
        elif i == 20:
            records.append(change_mod.Record(change_mod.STATUS_GLOBAL_CHANGE, False, b""))
        elif 10 <= i <= 12:
            cells = bytearray(n)
            for c in range(600 + i - 10, 603 + i - 10):
                cells[c] = 3
            records.append(change_mod.Record(change_mod.STATUS_OK, False, bytes(cells)))
        else:
            records.append(change_mod.Record(change_mod.STATUS_OK, False, bytes(n)))
    blob = change_mod.encode(records, _CHG_GW, _CHG_GH, 3)
    rel = change_pass.change_rel_path("doorbell", 1.0, _CHG_START)
    path = tmp / "scrub" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(blob, mtime=0))

    sidecar_db = tmp / "marcellus.db"
    sconn = db_mod.open_sidecar(sidecar_db)
    try:
        db_mod.upsert_scrub_sheet(
            sconn, camera="doorbell", start_ts=_CHG_START, interval_s=1.0, cols=12, rows=8,
            cell_w=480, cell_h=270, count=30, path="doorbell/1.0/x.jpg", complete=False,
        )
        sconn.execute(
            "INSERT INTO change_sheets VALUES (?, ?, 1.0, 24, ?, ?, ?, ?)",
            ("doorbell", _CHG_START, _CHG_GW, _CHG_GH, rel, SENT_AT),
        )
        counts = array("H", [0] * (3 * n))
        for lv in range(3):
            counts[lv * n + 0] = 1500  # cell 0 is a "tree": changes in most frames
            counts[lv * n + 601] = 3
        sconn.execute(
            "INSERT INTO change_rollup VALUES (?, ?, 1.0, 'day', ?, ?, 3, 3000, 2, 4, ?)",
            ("doorbell", _CHG_START - _CHG_START % 3600, _CHG_GW, _CHG_GH,
             change_pass._le(counts)),
        )
        sconn.commit()
    finally:
        sconn.close()
    return _v1_client(tmp, frigate_db=frigate_db, sidecar_db=sidecar_db, change_enabled=True)


def _build_v1_scrub_change() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        client = _change_fixture_env(Path(td))
        resp = client.get(
            "/v1/scrub/doorbell/change", params={"start": _CHG_START, "end": _CHG_START + 200}
        )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_condensed() -> dict[str, Any]:
    from marcellus.routes import change as change_routes

    change_routes._noise_cache.clear()
    with tempfile.TemporaryDirectory() as td:
        client = _change_fixture_env(Path(td))
        with mock.patch("time.time", return_value=_CHG_START + 100):
            resp = client.get(
                "/v1/condensed/doorbell",
                params={"start": _CHG_START, "end": _CHG_START + 30, "pad_s": 1},
            )
        change_routes._noise_cache.clear()
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _store_suggestion(client: TestClient) -> None:
    """A ready suggestion as the change pass stores it (scrub/suggest.py):
    a noisy camera where 3/4 keeps the fewest frames without losing arrivals."""
    from marcellus import db as db_mod
    from marcellus.scrub import suggest

    trials = [
        (2, 2, 0.4322, 1.0), (2, 4, 0.3701, 1.0), (3, 2, 0.3545, 1.0), (2, 8, 0.3075, 1.0),
        (3, 4, 0.2962, 1.0), (3, 8, 0.2313, 0.9524), (3, 16, 0.1650, 0.8571),
    ]
    conn = db_mod.open_sidecar(client.app.state.settings.sidecar.db_path)
    suggest.store(conn, "doorbell", {
        "computed_at": _CHG_START + 60, "window_h": 48.0, "interval": 1.0,
        "history_d": 9.5, "events": 21, "status": suggest.READY,
        "reason": suggest.FEWEST_KEPT, "level": 3, "min_cells": 4,
        "kept_share": 0.2962, "event_recall": 1.0,
        "trials": [
            {"level": lv, "min_cells": mc, "kept_share": k, "event_recall": r}
            for lv, mc, k, r in trials
        ],
    })
    conn.close()


def _build_v1_motion_noise() -> dict[str, Any]:
    from marcellus.routes import change as change_routes

    change_routes._noise_cache.clear()
    with tempfile.TemporaryDirectory() as td:
        client = _change_fixture_env(Path(td))
        _store_suggestion(client)
        with mock.patch("time.time", return_value=_CHG_START + 100):
            resp = client.get("/v1/motion/doorbell/noise", params={"level": 2})
        change_routes._noise_cache.clear()
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body



def _build_v1_motion_heatmap() -> dict[str, Any]:
    from marcellus.scrub import heatmap as heatmap_mod

    heatmap_mod._support_cache.clear()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        frigate_db = tmp / "frigate.db"
        conn = sqlite3.connect(frigate_db)
        conn.executescript(RECORDINGS_SCHEMA)
        conn.execute("ALTER TABLE recordings ADD COLUMN motion_heatmap TEXT NULL")
        for rid, offset, hm in (
            ("s0", 0.0, '{"37": 4, "38": 2}'),
            ("s1", 10.0, None),
            ("s2", 20.0, '{"38": 1, "54": 7}'),
            ("s3", 70.0, '{"200": 3}'),
        ):
            conn.execute(
                "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
                "segment_size, motion_heatmap) VALUES (?, 'doorbell', '/x', ?, ?, 10.0, 1.0, ?)",
                (rid, _CHG_START + offset, _CHG_START + offset + 10, hm),
            )
        conn.commit()
        conn.close()
        client = _v1_client(tmp, frigate_db=frigate_db)
        resp = client.get(
            "/v1/motion/doorbell/heatmap",
            params={"start": _CHG_START, "end": _CHG_START + 120, "scale": 60},
        )
        heatmap_mod._support_cache.clear()
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_change_blob() -> dict[str, Any]:
    """The `.chg` binary format, byte for byte (motion spec §3.3).

    A deliberately tiny 5x3 grid: 15 cells pack into 4 grid bytes with the
    last byte only three-quarters used, which is where a 2-bit decoder's
    off-by-one would show. Records cover no basis, an ok day frame with every
    level in every bit position, a global change at night, an ok night frame
    whose only change is the very last cell, and an all-zero ok frame.
    `decoded.records[i].grid_hex` is that record's raw grid bytes.
    """
    import base64

    from marcellus.scrub import change as change_mod

    gw, gh = 5, 3
    cells_day = bytes([0, 1, 2, 3, 3, 2, 1, 0, 1, 1, 0, 0, 2, 0, 3])
    cells_last = bytes([0] * 14 + [3])
    records = [
        change_mod.Record(change_mod.STATUS_NO_BASIS, False, b""),
        change_mod.Record(change_mod.STATUS_OK, False, cells_day),
        change_mod.Record(change_mod.STATUS_GLOBAL_CHANGE, True, b""),
        change_mod.Record(change_mod.STATUS_OK, True, cells_last),
        change_mod.Record(change_mod.STATUS_OK, False, bytes(gw * gh)),
    ]
    blob = change_mod.encode(records, gw, gh, 3)
    assert change_mod.decode(blob).records == records
    size = change_mod.record_size(gw, gh)
    names = {0: "ok", 1: "no_basis", 2: "global_change"}
    decoded = []
    for i, r in enumerate(records):
        off = change_mod.HEADER_SIZE + i * size
        decoded.append({
            "status_byte": blob[off],
            "status": r.status,
            "status_name": names[r.status],
            "night": r.night,
            "score": r.score,
            "hot": r.hot,
            "grid_hex": blob[off + change_mod.RECORD_HEAD_SIZE : off + size].hex(),
            "cells": list(r.cells) if r.status == change_mod.STATUS_OK else None,
        })
    return {
        "description": (
            "Motion-visibility change-grid blob (.chg), raw (the HTTP response is this, "
            "optionally gzip transfer-encoded). Little-endian. Header 16 bytes: magic 'MCHG', "
            "version u8, grid_w u8, grid_h u8, levels u8, count u16, flags u16, reserved u32. "
            "Then count records of 4 + ceil(grid_w*grid_h/4) bytes: status u8 (bits 0-1 "
            "status, bit 7 night), score u8, hot u16, then 2 bits per cell row-major: "
            "level(i) = (grid[i >> 2] >> ((i & 3) * 2)) & 3. Grid bytes are zero and "
            "meaningless unless status is ok (0)."
        ),
        "blob_base64": base64.b64encode(blob).decode(),
        "blob_length": len(blob),
        "record_size": size,
        "decoded": {
            "magic": "MCHG",
            "version": 1,
            "grid_w": gw,
            "grid_h": gh,
            "levels": 3,
            "count": len(records),
            "flags": 0,
            "records": decoded,
        },
    }


def _build_v1_scrub_activity() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        client = _change_fixture_env(Path(td))
        resp = client.get(
            "/v1/scrub/doorbell/activity",
            params={"start": _CHG_START, "end": _CHG_START + 30},
        )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body


def _build_v1_scrub_sheets_with_change() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        client = _change_fixture_env(Path(td))
        resp = client.get(
            "/v1/scrub/doorbell/sheets",
            params={"start": _CHG_START, "end": _CHG_START + 200},
        )
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body

# ---------------------------------------------------------------------------
# /v1 review inbox, event labels and missed detections (routes/review_v1.py)
# ---------------------------------------------------------------------------

#: Off-centre and far from square, so a client that flips a box or reads
#: corners as [x, y, w, h] draws it visibly wrong.
_REVIEW_CORNERS = (0.62, 0.08, 0.9, 0.23)
_REVIEW_EVENT_BOX = [0.55, 0.12, 0.2, 0.44]


class _FixedRecorderDatetime(_dt.datetime):
    @classmethod
    def now(cls, tz: Any = None) -> _dt.datetime:  # type: ignore[override]
        return _dt.datetime.fromtimestamp(SENT_AT, tz=tz or _dt.timezone.utc)


def _review_meta() -> plusmeta.PlusMeta:
    return plusmeta.PlusMeta(
        ok=True,
        default_thresholds={"person": 0.7, "raccoon": 0.7},
        cameras=["doorbell", "garden"],
        model_name="yolov9s",
        train_date="2026-01-01T00:00:00Z",
        labels={"person", "raccoon"},
        verified_images={"doorbell": 500, "garden": 500},
    )


def _review_seed_events(frigate_db: Path) -> None:
    conn = sqlite3.connect(frigate_db)
    conn.executescript(FRIGATE_EVENT_SCHEMA)
    for eid, cam, label, dt, top in (
        ("rv-borderline", "doorbell", "person", -3000, 0.72),
        ("rv-labeled", "garden", "raccoon", -2000, 0.95),
    ):
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, top_score, zones, "
            "has_clip, has_snapshot, data) VALUES (?, ?, ?, ?, ?, ?, '[]', 1, 1, ?)",
            (eid, cam, label, SENT_AT + dt, SENT_AT + dt + 25, top,
             json.dumps({"top_score": top, "box": _REVIEW_EVENT_BOX, "type": "object"})),
        )
    conn.commit()
    conn.close()


def _review_seed_visit(
    sidecar_db: Path, *, start: float, suggestion: str | None, review: str = "pending",
    reviewed_at: str | None = None, n: int = 2,
) -> None:
    conn = db.open_sidecar(sidecar_db)
    try:
        vid = int(conn.execute(
            "INSERT INTO wildlife_visits (camera, start_ts, end_ts, hits, review, reviewed_at, "
            "created_at) VALUES ('garden', ?, ?, ?, ?, ?, 'x')",
            (start, start + 18.5, n, review, reviewed_at),
        ).lastrowid or 0)
        for i in range(n):
            conn.execute(
                "INSERT INTO wildlife_boxes (camera, segment_ts, frame_ts, x1, y1, x2, y2, "
                "det_score, verdict, reject_score, suggestion, suggestion_score, top_class, "
                "top_score, visit_id, crop_path, frame_path, plus_status, created_at) "
                "VALUES ('garden', ?, ?, ?, ?, ?, ?, ?, 'animal', 0.04, ?, ?, ?, ?, ?, "
                "'d/c.jpg', 'd/f.jpg', ?, 'x')",
                (start, start + 6.0 * i, *_REVIEW_CORNERS, (0.81, 0.61)[i], suggestion,
                 (0.93, 0.83)[i] if suggestion else None,
                 "northern raccoon" if suggestion else None,
                 (0.88, 0.78)[i] if suggestion else None, vid,
                 "sent" if review == "kept" and i == 0 else None),
            )
        conn.commit()
    finally:
        conn.close()


def _review_client(tmp: Path) -> TestClient:
    frigate_db = tmp / "frigate.db"
    _review_seed_events(frigate_db)
    settings = Settings(
        frigate=FrigateSection(base_url="http://frigate.test:5000", db_path=frigate_db,
                               config_path=tmp / "frigate-config.yml"),
        sidecar=SidecarSection(db_path=tmp / "marcellus.db", bind_port=5001,
                               require_frigate_auth=False),
        scrub=ScrubSection(enabled=False, cache_dir=tmp / "scrub"),
        push=PushSection(enabled=False, push_settings_path=str(tmp / "push_settings.json")),
        triage=TriageSection(plus_delay_s=60.0, timezone="UTC"),
        wildlife=WildlifeSection(enabled=False, cameras={"garden": WildlifeCamera()},
                                 output_dir=tmp / "wildlife"),
    )
    (tmp / "frigate-config.yml").write_text("cameras: {}\n")
    app = create_app(settings)
    client = TestClient(app)
    app.state.plus_enabled = True
    db.open_sidecar(settings.sidecar.db_path).close()
    return client


def _review_build(fn: Callable[[TestClient, Path], dict[str, Any]]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        with (
            mock.patch("time.time", return_value=SENT_AT),
            mock.patch.object(plusmeta, "get", lambda s, refresh=False: _review_meta()),
            mock.patch("marcellus.triage.recorder.datetime", _FixedRecorderDatetime),
        ):
            return fn(_review_client(tmp), tmp)


def _ok(resp: Any) -> dict[str, Any]:
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _mark_sent(tmp: Path) -> None:
    conn = db.open_sidecar(tmp / "marcellus.db")
    try:
        conn.execute("UPDATE plus_outbox SET status = 'sent', sent_at = ?", (SENT_AT,))
        conn.commit()
    finally:
        conn.close()


def _build_v1_inbox() -> dict[str, Any]:
    def build(client: TestClient, tmp: Path) -> dict[str, Any]:
        _review_seed_visit(tmp / "marcellus.db", start=SENT_AT - 1500, suggestion="raccoon")
        return _ok(client.get("/v1/inbox"))

    return _review_build(build)


def _build_v1_inbox_verdict() -> dict[str, Any]:
    def build(client: TestClient, tmp: Path) -> dict[str, Any]:
        return _ok(client.post(
            "/v1/inbox/verdict", json={"key": "event:rv-borderline", "verdict": "tp"}
        ))

    return _review_build(build)


def _build_v1_inbox_undo() -> dict[str, Any]:
    def build(client: TestClient, tmp: Path) -> dict[str, Any]:
        _ok(client.post("/v1/inbox/verdict", json={"key": "event:rv-borderline", "verdict": "tp"}))
        _mark_sent(tmp)
        return _ok(client.post("/v1/inbox/undo", json={"key": "event:rv-borderline"}))

    return _review_build(build)


def _build_v1_event_label() -> dict[str, Any]:
    def build(client: TestClient, tmp: Path) -> dict[str, Any]:
        return _ok(client.put(
            "/v1/events/rv-labeled/label",
            json={"label": "fp", "correct_label": "cat", "submit_plus": True},
        ))

    return _review_build(build)


def _build_v1_labels() -> dict[str, Any]:
    def build(client: TestClient, tmp: Path) -> dict[str, Any]:
        _ok(client.post("/v1/inbox/verdict", json={"key": "event:rv-borderline", "verdict": "tp"}))
        _mark_sent(tmp)
        _ok(client.put("/v1/events/rv-labeled/label", json={"label": "skip"}))
        return _ok(client.get(
            "/v1/labels", params={"event_ids": "rv-borderline,rv-labeled,rv-unlabeled"}
        ))

    return _review_build(build)


def _build_v1_missed() -> dict[str, Any]:
    def build(client: TestClient, tmp: Path) -> dict[str, Any]:
        _review_seed_visit(tmp / "marcellus.db", start=SENT_AT - 1500, suggestion="raccoon")
        _review_seed_visit(
            tmp / "marcellus.db", start=SENT_AT - 4000, suggestion=None, review="kept",
            reviewed_at="2026-08-05T17:00:00+00:00", n=1,
        )
        return _ok(client.get("/v1/missed", params={"review": "all"}))

    return _review_build(build)


def _build_v1_missed_summary() -> dict[str, Any]:
    def build(client: TestClient, tmp: Path) -> dict[str, Any]:
        _review_seed_visit(tmp / "marcellus.db", start=SENT_AT - 1500, suggestion="raccoon")
        _review_seed_visit(
            tmp / "marcellus.db", start=SENT_AT - 4000, suggestion=None, review="kept",
            reviewed_at="2026-08-05T17:00:00+00:00", n=1,
        )
        return _ok(client.get("/v1/missed/summary"))

    return _review_build(build)



#: fixture filename -> zero-arg builder. MANIFEST.json is derived, not built.
FIXTURE_BUILDERS: dict[str, Callable[[], dict[str, Any]]] = {
    "v1_capabilities_site.json": _build_v1_capabilities_site,
    "v1_site_model.json": _build_v1_site_model,
    "v1_site_objects_live.json": _build_v1_site_objects_live,
    "la_content_state.json": _build_la_content_state,
    "la_content_state_minimal.json": _build_la_content_state_minimal,
    "la_start.json": _build_la_start,
    "la_update.json": _build_la_update,
    "la_escalation.json": _build_la_escalation,
    "la_end.json": _build_la_end,
    "push_settings_get.json": _build_push_settings_get,
    "push_settings_put.json": _build_push_settings_put,
    "push_decisions.json": _build_push_decisions,
    "push_status.json": _build_push_status,
    "push_silence.json": _build_push_silence,
    "capabilities.json": _build_capabilities,
    "card_push.json": _build_card_push,
    "card_push_silent.json": _build_card_push_silent,
    "card_push_resolve.json": _build_card_push_resolve,
    "card_push_resolve_encounter.json": _build_card_push_resolve_encounter,
    "card_push_visit_create.json": _build_card_push_visit_create,
    "card_push_visit_update.json": _build_card_push_visit_update,
    "card_push_visit_fold.json": _build_card_push_visit_fold,
    "card_push_visit_close.json": _build_card_push_visit_close,
    "card_push_test.json": _build_card_push_test,
    "push_receipts.json": _build_push_receipts,
    "push_device_detail.json": _build_push_device_detail,
    "v1_coverage.json": _build_v1_coverage,
    "v1_encounters.json": _build_v1_encounters,
    "v1_scrub_sheets.json": _build_v1_scrub_sheets,
    "v1_reel.json": _build_v1_reel,
    "v1_motion.json": _build_v1_motion,
    "v1_scrub_change.json": _build_v1_scrub_change,
    "v1_condensed.json": _build_v1_condensed,
    "v1_motion_noise.json": _build_v1_motion_noise,
    "v1_motion_heatmap.json": _build_v1_motion_heatmap,
    "v1_change_blob.json": _build_v1_change_blob,
    "v1_scrub_activity.json": _build_v1_scrub_activity,
    "v1_scrub_sheets_with_change.json": _build_v1_scrub_sheets_with_change,
    "v1_highlights.json": _build_v1_highlights,
    "v1_events_search.json": _build_v1_events_search,
    "v1_events_related.json": _build_v1_events_related,
    "v1_events_species.json": _build_v1_events_species,
    "v1_inbox.json": _build_v1_inbox,
    "v1_inbox_verdict.json": _build_v1_inbox_verdict,
    "v1_inbox_undo.json": _build_v1_inbox_undo,
    "v1_event_label.json": _build_v1_event_label,
    "v1_labels.json": _build_v1_labels,
    "v1_missed.json": _build_v1_missed,
    "v1_missed_summary.json": _build_v1_missed_summary,
    "v1_push_map_live.json": _build_v1_push_map_live,
    "v1_push_map_track.json": _build_v1_push_map_track,
    "v1_people.json": _build_v1_people,
    "v1_person.json": _build_v1_person,
    "v1_person_sightings.json": _build_v1_person_sightings,
    "v1_people_by_events.json": _build_v1_people_by_events,
    "v1_people_merge_suggestions.json": _build_v1_people_merge_suggestions,
    "v1_people_merge_suggestions_dismiss.json": _build_v1_people_merge_suggestions_dismiss,
    "v1_people_not_face_preview.json": _build_v1_people_not_face_preview,
    "v1_people_not_face_mark.json": _build_v1_people_not_face_mark,
    "v1_people_not_face_list.json": _build_v1_people_not_face_list,
    "v1_sightings.json": _build_v1_sightings,
    "v1_sighting_detail.json": _build_v1_sighting_detail,
    "v1_source_audio.json": _build_v1_source_audio,
    "v1_source_audio_activity.json": _build_v1_source_audio_activity,
    "v1_source_audio_quality.json": _build_v1_source_audio_quality,
    "v1_source_audio_quality_hourly.json": _build_v1_source_audio_quality_hourly,
}

MANIFEST_NAME = "MANIFEST.json"

#: GET-response fields the PUT body never carries: server-derived, read-only
#: wrapper keys (plus `rev`, which the server assigns on save).
SERVER_DERIVED_GET_FIELDS = (
    "rev",
    "available_cameras",
    "available_zones",
    "available_openings",
    "derived_headings",
    "placement_deployments",
    "recognition_available",
)


def _render(doc: dict[str, Any]) -> str:
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _regen_requested() -> bool:
    return os.environ.get("CONTRACT_GOLDEN_REGEN", "") not in ("", "0", "false", "False")


@pytest.mark.parametrize("filename", sorted(FIXTURE_BUILDERS))
def test_contract_fixture_matches_builder(filename: str) -> None:
    builder = FIXTURE_BUILDERS[filename]
    path = FIXTURES_DIR / filename
    rendered = _render(builder())

    if _regen_requested() or not path.exists():
        # Determinism gate: nothing wall-clock may leak into a golden file.
        assert _render(builder()) == rendered, (
            f"{filename}: two consecutive builds differ -- a non-fixed input leaked in"
        )
        FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered)
        return

    on_disk = path.read_text()
    if on_disk != rendered:
        pytest.fail(
            f"{path} no longer matches what the contract builders produce.\n\n"
            "If this change is intentional, review the diff below, re-bless with\n\n"
            f"    CONTRACT_GOLDEN_REGEN=1 pytest {Path(__file__).name}\n\n"
            "and re-run Elsinore/tools/sync-contract-fixtures.sh in the app repo.\n\n"
            f"--- fixture on disk ({path}) ---\n{on_disk}\n"
            f"--- current builder output ---\n{rendered}"
        )


def test_contract_manifest_matches_files() -> None:
    manifest_path = FIXTURES_DIR / MANIFEST_NAME
    current = {
        "version": 1,
        "files": {name: _sha256(FIXTURES_DIR / name) for name in sorted(FIXTURE_BUILDERS)},
    }

    if _regen_requested() or not manifest_path.exists():
        manifest_path.write_text(_render(current))
        return

    manifest = json.loads(manifest_path.read_text())
    assert manifest == current, (
        f"{manifest_path} out of date -- re-bless with CONTRACT_GOLDEN_REGEN=1"
    )
    # No orphan .json files sitting in the directory unaccounted for.
    on_disk = {p.name for p in FIXTURES_DIR.glob("*.json")} - {MANIFEST_NAME}
    assert on_disk == set(FIXTURE_BUILDERS)


def test_put_settings_roundtrip_matches_get_fixture(tmp_path: Path) -> None:
    """PUT the canonical put-fixture into a fresh server; GET must equal the
    stored get-fixture, modulo the explicitly server-derived wrapper fields
    (compared for presence, not value)."""
    put_doc = json.loads((FIXTURES_DIR / "push_settings_put.json").read_text())
    get_fixture = json.loads((FIXTURES_DIR / "push_settings_get.json").read_text())

    client = _make_client(tmp_path)
    assert client.put("/v1/push/settings", json=put_doc).status_code == 200
    live = client.get("/v1/push/settings").json()

    for field in SERVER_DERIVED_GET_FIELDS:
        assert field in live and field in get_fixture
    strip = set(SERVER_DERIVED_GET_FIELDS)
    live_cmp = {k: v for k, v in live.items() if k not in strip}
    fixture_cmp = {k: v for k, v in get_fixture.items() if k not in strip}
    assert live_cmp == fixture_cmp
