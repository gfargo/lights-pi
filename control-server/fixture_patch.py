"""Adding fixtures to the workspace: the request, the addresses, the XML.

Pure: no Flask, no files, no QLC+. ``POST /api/fixtures`` reads the request
with ``parse_add_request``, works out where each fixture goes with
``place``, and writes them with ``add_to_workspace``. ``PATCH`` renames or
moves one (``parse_edit_request``, ``edit_in_workspace``) and ``DELETE``
takes one out with everything in the workspace that points at it
(``remove_from_workspace``). A request that can't be done raises
``output_patch.PatchError`` with the HTTP status to answer.

Addresses are 1 to 512 here, as people say them; the workspace stores them
from 0, as QLC+ does.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

from output_patch import DEFAULT_UNIVERSES, PatchError, _parse, _serialize, _tag

DMX_CHANNELS = 512
MAX_COUNT = 64          # a request adds at most this many at once
MAX_NAME = 120
_SIBLING = "\n  "     # what goes before an element of the Engine


def _whole(body: dict, key: str, low: int, high: int, default=None) -> int:
    value = body.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise PatchError(f'"{key}" must be a whole number from {low} to {high}')
    return value


def _text(body: dict, key: str, required: bool = True) -> str:
    value = body.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_NAME:
        raise PatchError(f'"{key}" must be text of 1 to {MAX_NAME} characters')
    return value.strip()


def parse_add_request(body) -> dict:
    """{"manufacturer", "model", "mode", "universe" (from 0), "address" (1 to
    512), "count" (default 1), "name" (optional)}. The universe's upper bound
    is checked against the workspace later."""
    if not isinstance(body, dict):
        raise PatchError("Send JSON: {\"manufacturer\", \"model\", \"mode\", \"universe\", \"address\"}")
    return {
        "manufacturer": _text(body, "manufacturer"),
        "model": _text(body, "model"),
        "mode": _text(body, "mode"),
        "universe": _whole(body, "universe", 0, 63),
        "address": _whole(body, "address", 1, DMX_CHANNELS),
        "count": _whole(body, "count", 1, MAX_COUNT, default=1),
        "name": _text(body, "name", required=False),
    }


def _overlap(fixtures: list, universe: int, first: int, channels: int) -> dict | None:
    """The first fixture already in *universe* using any of the 0-based
    channels first .. first+channels-1."""
    for fixture in fixtures:
        if fixture["universe"] != universe:
            continue
        start, width = fixture["address"], max(1, fixture["channels"])
        if first < start + width and start < first + channels:
            return fixture
    return None


def place(existing: list, wanted: dict, channels: int, universes: int = DEFAULT_UNIVERSES) -> list[dict]:
    """The new fixtures, each a dict like ``get_workspace_fixtures`` gives
    (address from 0), placed one after another from *wanted*'s address.

    Refused when the universe isn't there, the last one would run past
    channel 512, or one would share a channel with a fixture already patched.
    *existing* is the workspace's fixtures."""
    universe, count = wanted["universe"], wanted["count"]
    if universe >= universes:
        raise PatchError(f"There are universes 1 to {universes}", 404)
    first = wanted["address"] - 1
    last = first + channels * count
    if last > DMX_CHANNELS:
        fits = (DMX_CHANNELS - first) // channels
        raise PatchError(f"{count} × {channels} channels from address {wanted['address']} runs past 512"
                         + (f"; {fits} fit from there" if fits else ""), 409)
    next_id = max((f["id"] for f in existing), default=-1) + 1
    base = wanted["name"] or wanted["model"]
    added = []
    for n in range(count):
        address = first + n * channels
        clash = _overlap(existing, universe, address, channels)
        if clash:
            raise PatchError(f"Address {address + 1} overlaps {clash['name'] or 'fixture ' + str(clash['id'])}, "
                             f"which uses {clash['address'] + 1} to {clash['address'] + clash['channels']}", 409)
        name = base if count == 1 else f"{base} {n + 1}"
        added.append({"id": next_id + n, "name": name, "universe": universe, "address": address,
                      "channels": channels, "manufacturer": wanted["manufacturer"],
                      "model": wanted["model"], "mode": wanted["mode"]})
    return added


def next_free_address(existing: list, universe: int, channels: int, count: int = 1) -> int | None:
    """The lowest address (1 to 512) where *count* fixtures of *channels*
    fit in a row in *universe* without overlapping anything, or None."""
    need = channels * count
    for first in range(0, DMX_CHANNELS - need + 1):
        if _overlap(existing, universe, first, need) is None:
            return first + 1
    return None


def add_to_workspace(workspace: bytes, fixtures: list) -> bytes:
    """*workspace* with *fixtures* (from ``place``) added after the ones it
    has, where QLC+ writes them: after the InputOutputMap, before functions."""
    root, engine = _parse(workspace)
    if engine is None:
        raise PatchError("The workspace can't be read, so the fixtures can't be saved", 409)
    children = list(engine)
    olds = [i for i, child in enumerate(children) if child.tag == _tag("Fixture")]
    iomap = [i for i, child in enumerate(children) if child.tag == _tag("InputOutputMap")]
    at = olds[-1] + 1 if olds else (iomap[0] + 1 if iomap else 0)
    # Indent only what is new: the rest of the file stays as it was.
    for offset, fixture in enumerate(fixtures):
        element = ET.Element(_tag("Fixture"))
        for tag, value in (("Manufacturer", fixture["manufacturer"]), ("Model", fixture["model"]),
                           ("Mode", fixture["mode"]), ("ID", fixture["id"]), ("Name", fixture["name"]),
                           ("Universe", fixture["universe"]), ("Address", fixture["address"]),
                           ("Channels", fixture["channels"])):
            ET.SubElement(element, _tag(tag)).text = str(value)
        ET.indent(element, space=" ", level=2)
        index = at + offset
        if index:
            element.tail, engine[index - 1].tail = engine[index - 1].tail, _SIBLING
        else:
            element.tail, engine.text = engine.text, _SIBLING
        engine.insert(index, element)
    return _serialize(root)


def parse_edit_request(body) -> dict:
    """Any of {"name", "universe" (from 0), "address" (1 to 512)}, at least
    one. The mode stays: changing it would leave the scenes' levels on the
    wrong channels, so that is a remove and an add."""
    if not isinstance(body, dict):
        raise PatchError('Send JSON with any of "name", "universe", "address"')
    changes = {}
    if "name" in body:
        changes["name"] = _text(body, "name")
    if "universe" in body:
        changes["universe"] = _whole(body, "universe", 0, 63)
    if "address" in body:
        changes["address"] = _whole(body, "address", 1, DMX_CHANNELS)
    if not changes:
        raise PatchError('Send any of "name", "universe", "address"')
    return changes


def _fixture_element(engine, fixture_id: int):
    for child in engine:
        if child.tag == _tag("Fixture") and (child.findtext(_tag("ID")) or "").strip() == str(fixture_id):
            return child
    return None


def edit_in_workspace(workspace: bytes, existing: list, fixture_id: int, changes: dict,
                      universes: int = DEFAULT_UNIVERSES) -> tuple[bytes, dict]:
    """*workspace* with fixture *fixture_id* renamed or moved, and the
    fixture as it is now (address from 0). Refused like ``place`` when the
    new address overlaps another fixture or runs past 512. *existing* is the
    workspace's fixtures, as ``get_workspace_fixtures`` gives them."""
    fixture = next((f for f in existing if f["id"] == fixture_id), None)
    root, engine = _parse(workspace)
    element = _fixture_element(engine, fixture_id) if engine is not None else None
    if fixture is None or element is None:
        raise PatchError(f"There is no fixture {fixture_id}", 404)
    updated = {**fixture, **{k: v for k, v in changes.items() if k != "address"}}
    if "address" in changes:
        updated["address"] = changes["address"] - 1
    channels = max(1, fixture["channels"])
    if updated["universe"] >= universes:
        raise PatchError(f"There are universes 1 to {universes}", 404)
    if updated["address"] + channels > DMX_CHANNELS:
        raise PatchError(f"{channels} channels from address {updated['address'] + 1} runs past 512", 409)
    others = [f for f in existing if f["id"] != fixture_id]
    clash = _overlap(others, updated["universe"], updated["address"], channels)
    if clash:
        raise PatchError(f"Address {updated['address'] + 1} overlaps {clash['name'] or 'fixture ' + str(clash['id'])}, "
                         f"which uses {clash['address'] + 1} to {clash['address'] + clash['channels']}", 409)
    for tag in ("Name", "Universe", "Address"):
        child = element.find(_tag(tag))
        if child is None:
            child = ET.SubElement(element, _tag(tag))
        child.text = str(updated[tag.lower()])
    return _serialize(root), updated


def _drop(parent, child) -> None:
    """Take *child* out of *parent* and keep the indentation around it."""
    children = list(parent)
    i = children.index(child)
    if i == len(children) - 1:          # the last one: what followed it closes the parent
        if i:
            children[i - 1].tail = child.tail
        else:
            parent.text = child.tail
    parent.remove(child)


def remove_from_workspace(workspace: bytes, fixture_id: int) -> tuple[bytes, dict]:
    """*workspace* without fixture *fixture_id*, and how many places that
    pointed at it went too: its levels in scenes, its place in an EFX, a
    fixture group or a channel group, and Virtual Console sliders aimed at
    its channels. A later fixture can be given the same id, and these would
    otherwise reach it."""
    root, engine = _parse(workspace)
    if engine is None:
        raise PatchError("The workspace can't be read, so the fixture can't be removed", 409)
    element = _fixture_element(engine, fixture_id)
    if element is None:
        raise PatchError(f"There is no fixture {fixture_id}", 404)
    _drop(engine, element)
    fid = str(fixture_id)
    removed = {"scenes": 0, "effects": 0, "groups": 0, "channel_groups": 0, "sliders": 0}
    scenes = set()
    for parent in list(root.iter()):
        for child in list(parent):
            tag = child.tag.rsplit("}", 1)[-1] if isinstance(child.tag, str) else ""
            if tag == "FixtureVal" and child.get("ID") == fid:
                scenes.add(id(parent))
                _drop(parent, child)
            elif tag == "Head" and child.get("Fixture") == fid:
                removed["groups"] += 1
                _drop(parent, child)
            elif tag == "ChannelValue" and child.get("Fixture") == fid:
                removed["sliders"] += 1
                _drop(parent, child)
            elif tag == "Fixture" and parent.get("Type") == "EFX" and (child.findtext(_tag("ID")) or "").strip() == fid:
                removed["effects"] += 1
                _drop(parent, child)
            elif tag == "ChannelsGroup" and child.text:
                pairs = [p.strip() for p in child.text.split(",")]
                kept = [pairs[i:i + 2] for i in range(0, len(pairs) - 1, 2) if pairs[i] != fid]
                if len(kept) * 2 != len(pairs) - len(pairs) % 2:
                    removed["channel_groups"] += 1
                    child.text = ",".join(",".join(pair) for pair in kept)
    removed["scenes"] = len(scenes)
    return _serialize(root), removed
