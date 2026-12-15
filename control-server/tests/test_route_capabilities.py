"""Every core route has a capability, and every capability names a route.

Adding a route? Add its method and endpoint to ``ROUTES`` in
``route_capabilities.py``. The module docstring says what each capability
means.
"""
import ast
from pathlib import Path

import app as app_module
import extensions
import pytest
import route_capabilities as rc

APP_SOURCE = ast.parse((Path(__file__).resolve().parent.parent / "app.py").read_text())


def _decorators(name):
    """(function name, decorator call) for each @<x>.<name>(...) in app.py."""
    for fn in ast.walk(APP_SOURCE):
        if isinstance(fn, ast.FunctionDef):
            for dec in fn.decorator_list:
                if isinstance(dec, ast.Call) and getattr(dec.func, "attr", "") == name:
                    yield fn.name, dec


def core_routes() -> set[tuple[str, str]]:
    """Every (method, endpoint) the core serves: the app's URL map, plus the
    routes in the source that only register under a setting (the mock DMX
    page), so the answer doesn't depend on how the suite is started."""
    found = set()
    for rule in app_module.app.url_map.iter_rules():
        if rule.rule.startswith((extensions.URL_PREFIX + "/", extensions.PAGE_PREFIX + "/")):
            continue
        found |= {(m, rule.endpoint) for m in rule.methods - {"HEAD", "OPTIONS"}}
    for name, dec in _decorators("route"):
        methods = next((ast.literal_eval(k.value) for k in dec.keywords if k.arg == "methods"), ["GET"])
        found |= {(m, name) for m in methods}
    return found


def test_every_route_has_a_capability():
    untagged = sorted(core_routes() - set(rc.ROUTES))
    assert not untagged, f"add these to ROUTES in route_capabilities.py: {untagged}"


def test_every_tag_names_a_route():
    stale = sorted(set(rc.ROUTES) - core_routes())
    assert not stale, f"these tags name no route: {stale}"


def test_tags_are_known_capabilities():
    assert set(rc.ROUTES.values()) <= set(rc.CAPABILITIES)
    assert set(rc.SOCKET_EVENTS.values()) <= set(rc.CAPABILITIES)
    assert frozenset().union(*rc.ACTIONS.values()) <= set(rc.CAPABILITIES)
    assert set(rc.ROUTES.values()) == set(rc.CAPABILITIES), "a capability no route uses"


def test_a_write_is_never_just_view():
    """view is for reading. The exceptions store nothing and reach no light."""
    writes = {key for key, tag in rc.ROUTES.items() if tag == rc.VIEW and key[0] != "GET"}
    assert writes == {("POST", "login"), ("POST", "logout"), ("POST", "preview_frames")}


def test_every_socket_event_has_a_capability():
    events = {dec.args[0].value for _fn, dec in _decorators("on")}
    assert events == set(rc.SOCKET_EVENTS)


def test_every_action_has_a_capability():
    """ACTIONS and execute_lighting_action's dispatch list the same actions."""
    dispatch = next(n for n in ast.walk(APP_SOURCE)
                    if isinstance(n, ast.FunctionDef) and n.name == "execute_lighting_action")
    names = set()
    for node in ast.walk(dispatch):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "action":
            value = ast.literal_eval(node.comparators[0])
            names |= {value} if isinstance(value, str) else set(value)
    assert names == set(rc.ACTIONS)


@pytest.mark.parametrize("method,path,tag", [
    ("GET", "/api/scenes", "view"),
    ("HEAD", "/api/scenes", "view"),
    ("GET", "/api/events", "view"),
    ("POST", "/api/preview/frames", "view"),
    ("POST", "/api/cue_stacks/7/go", "show.run"),
    ("POST", "/api/cue_lists/7/seek", "show.run"),
    ("POST", "/api/blackout", "show.run"),
    ("POST", "/api/grand_master", "show.run"),
    ("POST", "/api/show/resume", "show.run"),
    ("GET", "/api/preshow", "show.check"),
    ("POST", "/api/fixtures/3/identify", "show.check"),
    ("POST", "/api/cue_lists/7/marks", "show.check"),
    ("POST", "/api/scenes/Opening/activate", "look.recall"),
    ("POST", "/api/palettes/Warm/apply", "look.recall"),
    ("POST", "/api/effects/Wave/start", "look.recall"),
    ("POST", "/api/chases/4/stop", "look.recall"),
    ("DELETE", "/api/scenes/Opening", "show.edit"),
    ("POST", "/api/channel", "show.edit"),
    ("POST", "/api/snapshots/a.zip/restore", "show.edit"),
    ("POST", "/api/chat", "ai.build"),
    ("POST", "/api/command", "ai.build"),
    ("POST", "/api/cue_lists/7/cues/0/suggest_edit", "ai.build"),
    ("POST", "/api/workspaces/Tour/load", "device.admin"),
    ("PUT", "/api/ai/models", "device.admin"),
    ("GET", "/api/diagnostics/logs/lighting-control", "device.admin"),
    ("POST", "/api/diagnostics/test_dmx", "device.admin"),
    ("PUT", "/api/extensions/hello/settings", "device.admin"),
])
def test_tags_by_url(method, path, tag):
    with app_module.app.test_request_context(path, method=method) as ctx:
        assert rc.capability(ctx.request.endpoint, method) == tag


def test_unknown_routes_are_device_admin():
    assert rc.capability("no_such_endpoint", "GET") == "device.admin"
    assert rc.capability(None, "GET") == "device.admin"
    assert rc.capability("list_scenes", "POST") == "device.admin"
    assert rc.required("no_such_endpoint", "POST", {"action": "adjust_color"}) == {"device.admin"}


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
def test_extension_routes_are_device_admin(method):
    assert rc.capability("ext_hello.hello", method) == "device.admin"


@pytest.mark.parametrize("body,needs", [
    ({"action": "adjust_color"}, {"look.recall"}),
    ({"action": " strobe "}, {"look.recall"}),
    ({"action": "blackout"}, {"show.run"}),
    ({"action": "generate_scene"}, {"ai.build", "look.recall"}),
    ({"action": "format_disk"}, {"device.admin"}),
    ({"action": ["blackout"]}, {"device.admin"}),
    ({}, {"device.admin"}),
    (None, {"device.admin"}),
])
def test_an_action_is_classified_by_what_it_is(body, needs):
    assert rc.required("handle_action", "POST", body) == needs


@pytest.mark.parametrize("steps,needs", [
    ([{"action": "adjust_color"}, {"action": "fade"}], {"look.recall"}),
    ([{"action": "adjust_color"}, {"action": "blackout"}], {"look.recall", "show.run"}),
    ([{"action": "adjust_color"}, {"action": "generate_scene"}], {"look.recall", "ai.build"}),
    ([{"action": "adjust_color"}, {"action": "reboot"}], {"look.recall", "device.admin"}),
    ([{"action": "adjust_color"}, "blackout"], {"look.recall", "device.admin"}),
    ([], {"look.recall"}),
    (None, {"look.recall"}),
])
def test_a_batch_needs_what_every_step_needs(steps, needs):
    assert rc.required("batch_action", "POST", {"actions": steps}) == needs


def test_other_routes_ignore_the_body():
    assert rc.required("set_channel", "POST", {"action": "blackout"}) == {"show.edit"}
