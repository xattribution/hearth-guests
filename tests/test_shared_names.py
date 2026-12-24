"""Guests read the same names as the owner's apps, by the cases both apps are held to."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hearth_guests.scope import NAME_WORDS, DeviceLabel, EntityLabel, guest_name

SHARED = (
    Path(__file__).resolve().parents[2] / "hearth/app/src/test/resources/shared/names.json"
)
# The file is the apps' own, so a copy of this folder by itself doesn't have it.
TYPED = json.loads(SHARED.read_text("utf-8"))["typed"] if SHARED.exists() else {}
HOMES = TYPED.get("homes", [])


@pytest.mark.skipif(not HOMES, reason="the apps' shared cases aren't here")
def test_the_cases_are_read() -> None:
    """An empty list would pass every test below."""
    assert sum(len(home["tiles"]) for home in HOMES) >= 50


@pytest.mark.skipif(not HOMES, reason="the apps' shared cases aren't here")
def test_the_words_that_say_too_little() -> None:
    """Every app goes by the same lists."""
    assert {name: set(words) for name, words in TYPED["words"].items()} == NAME_WORDS


@pytest.mark.parametrize("home", HOMES, ids=[home["name"] for home in HOMES])
def test_guests_read_the_names_the_apps_show(home: dict[str, Any]) -> None:
    """Whatever someone typed, on every version of Home Assistant."""
    devices = {device["id"]: device for device in home["devices"]}
    states = {state["entity_id"]: state for state in home["states"]}
    labels: dict[str, tuple[str | None, EntityLabel]] = {}
    for entity in home["entities"]:
        entity_id, device = entity["entity_id"], devices[entity["device_id"]]
        labels[entity_id] = (
            entity["area_id"] or device["area_id"],
            EntityLabel(
                states[entity_id]["attributes"]["friendly_name"],
                entity["name"],
                DeviceLabel(
                    device["name"], device["name_by_user"], device["manufacturer"], device["model"]
                ),
                entity["original_name"],
            ),
        )
    shown = {
        entity_id: guest_name(
            label,
            (other for other_id, (room, other) in labels.items() if room == area and other_id != entity_id),
        )
        for entity_id, (area, label) in labels.items()
    }
    assert {entity_id: shown[entity_id] for entity_id in home["tiles"]} == home["tiles"]
