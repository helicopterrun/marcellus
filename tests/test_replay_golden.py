"""Golden decision sequences and row budgets for every replay scenario.

Each scenario in `push/replay_scenarios/` runs through the real card pipeline
(the dry run) on a fake clock, and what it sent -- per step: collapse id,
mutation, level, title, body, thread id, interruption level, sound -- is
compared with `fixtures/replay/golden_sequences.json`. A change to routing,
copy, dedup or grouping shows up here as a diff to bless on purpose:

    REPLAY_GOLDEN_REGEN=1 pytest tests/test_replay_golden.py

The row budget is the count that matters to the person holding the phone:
distinct Notification Center rows a scenario leaves behind.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from marcellus.push import delivery, policy_settings, replay

GOLDEN = Path(__file__).resolve().parent.parent / "fixtures" / "replay" / "golden_sequences.json"
REGEN = os.environ.get("REPLAY_GOLDEN_REGEN", "") not in ("", "0", "false", "False")
SCENARIOS = sorted(p.stem for p in replay.SCENARIOS_DIR.glob("*.json"))

#: Most rows each scenario may leave in Notification Center on the one
#: replay device (a Live-Activity-capable phone). One visit is one row; a
#: walk across several cameras is still one visit.
ROW_BUDGET = {
    # No push at all: a parked car the detector picked up again.
    "cap-parked-car-redetected": 0,
    # One row while the car is in view; kept, closed with "tracked for".
    "card-car-arrives-and-parks": 1,
    # Created when it moves, gone from view seconds later: the brief-visit
    # rule removes the row with the resolve.
    "card-parked-car-drives-off": 0,
    "card-escalate-urgent": 1,
    "card-la-package": 0,
    "card-la-person-60s": 0,
    "card-la-person-doors": 1,
    "card-la-person-restricted": 1,
    "card-notify-resolve": 0,
    "card-quiet-resolve": 1,
    "card-quiet-reentry": 1,
    "card-ignore-street": 0,
    "card-charger-brush-past": 1,
    "card-two-camera-urgent-flip": 1,
    # The visit owns the row: four cameras, `push.encounter_merge` on.
    "card-visit-four-cameras": 1,
    # One person, two cameras: one row per camera today. Becomes 1 when the
    # visit owns the row (`push.encounter_merge`).
    "cap-charger-person-two-cams": 2,
    "cap-front-door-arrival-four-cams": 0,
}

#: Most alerting pushes (a time-sensitive card push or a Live Activity
#: alert at Urgent) a scenario may send: one Urgent banner per visit.
BANNER_BUDGET = {
    "card-charger-brush-past": 1,
    "card-two-camera-urgent-flip": 1,
}


@pytest.fixture(autouse=True)
def _default_policy():
    policy_settings.reset_for_tests()
    yield
    delivery.cancel_deferred()
    policy_settings.reset_for_tests()


#: The captures were recorded on a site whose zones are classed this way;
#: under the default guesses they route to Glance and send no card at all.
CAPTURE_ZONE_CLASSES = {
    "sidewalk": "street", "parking_area": "yard", "back_walkway": "yard",
    "garden": "yard", "front_door": "yard", "charger": "off_limits",
}


async def _run(name: str, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """One deterministic dry run: `time.time` reads a fake clock that only
    the scenario's own delays advance."""
    clock = [1_796_000_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        clock[0] += delay
        await real_sleep(0)

    scenario = replay.load_scenario(replay.resolve_scenario_path(name))
    messages = replay.build_messages(scenario, run_id="golden")
    policy = scenario.get("policy")
    if name.startswith("cap-"):
        policy = {"zone_classes": dict(CAPTURE_ZONE_CLASSES)}
    return await replay.dry_run_scenario(
        messages, sleep=sleep, policy=policy,
        push=scenario.get("push"), encounter=scenario.get("encounter"),
    )


def _sequence(decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The steps that sent a card push, reduced to what the phone sees."""
    return [
        {
            "step": d["step"], "type": d["type"], "sends": d["sends"],
            **({"la": d["la_action"], "la_alert": d.get("la_alert", False)}
               if d.get("la_action") not in (None, "(none)") else {}),
        }
        for d in decisions
        if d["sends"] or d.get("la_action") not in (None, "(none)")
    ]


def _banners(decisions: list[dict[str, Any]]) -> int:
    """Alerting pushes at Urgent: a time-sensitive card push, or a Live
    Activity alert on a step whose story is Urgent."""
    count = 0
    for d in decisions:
        card = any(s["interruption_level"] == "time-sensitive" for s in d["sends"])
        la = bool(d.get("la_alert")) and d.get("level") == "urgent"
        count += 1 if (card or la) else 0
    return count


def _rows(decisions: list[dict[str, Any]]) -> list[str]:
    """Collapse ids that end as a Notification Center row: a card push
    created or updated the row, and no ephemeral resolve removed it."""
    present: dict[str, bool] = {}
    for d in decisions:
        for s in d["sends"]:
            if s["mutation"] == "resolve":
                if s.get("ephemeral") is True:
                    present.pop(s["collapse_id"], None)
            else:
                present[s["collapse_id"]] = True
    return sorted(present)


def test_every_scenario_has_a_budget() -> None:
    assert set(ROW_BUDGET) == set(SCENARIOS)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", SCENARIOS)
async def test_golden_sequence_and_row_budget(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    decisions = await _run(name, monkeypatch)
    got = {"sequence": _sequence(decisions), "rows": _rows(decisions)}
    if name in BANNER_BUDGET:
        assert _banners(decisions) <= BANNER_BUDGET[name], (name, _banners(decisions))
    over = len(got["rows"]) > ROW_BUDGET[name]

    golden = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
    if REGEN:
        golden[name] = got
        GOLDEN.write_text(json.dumps(golden, indent=2, sort_keys=True) + "\n")
    assert not over, (name, got["rows"])
    if REGEN:
        return
    assert name in golden, f"no golden for {name}: run with REPLAY_GOLDEN_REGEN=1"
    assert got == golden[name]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["card-la-person-restricted", "cap-charger-person-two-cams"])
async def test_a_dry_run_is_deterministic(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    first = await _run(name, monkeypatch)
    delivery.cancel_deferred()
    policy_settings.reset_for_tests()
    second = await _run(name, monkeypatch)
    assert first == second
