"""Checks on the files Home Assistant reads directly."""

from __future__ import annotations

import ast
import json

from hearth_guests.const import FEATURES, VERSION

from .conftest import COMPONENT_DIR


def _class(module: str, name: str) -> ast.ClassDef:
    tree = ast.parse((COMPONENT_DIR / module).read_text("utf-8"))
    return next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)


def test_versions_match() -> None:
    """HACS reads the manifest, clients read hearth_guests/info: they must agree."""
    manifest = json.loads((COMPONENT_DIR / "manifest.json").read_text("utf-8"))
    assert manifest["version"] == VERSION
    assert "network" in manifest["dependencies"]  # views.py reads its adapters


def test_features_are_documented() -> None:
    """API.md lists every feature, in its table and in the info command."""
    api = (COMPONENT_DIR.parent.parent / "API.md").read_text("utf-8")
    assert ", ".join(f'"{f}"' for f in FEATURES) in api
    for feature in FEATURES:
        assert f"| `{feature}` |" in api


def test_guest_names_stay_out_of_the_history_database() -> None:
    """Every attribute of the sensor names guests, so none of them is recorded."""
    sensor = _class("sensor.py", "ActiveGuestsSensor")
    unrecorded = next(
        ast.unparse(n.value)
        for n in sensor.body
        if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "_unrecorded_attributes"
    )
    attributes = next(
        n
        for n in sensor.body
        if isinstance(n, ast.FunctionDef) and n.name == "extra_state_attributes"
    )
    keys = [k.value for n in ast.walk(attributes) if isinstance(n, ast.Dict) for k in n.keys]
    assert keys
    assert all(repr(key) in unrecorded for key in keys)
