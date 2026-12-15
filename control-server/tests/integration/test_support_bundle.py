"""The support bundle: support_bundle.py and POST /api/diagnostics/support_bundle."""
import io
import json
import xml.etree.ElementTree as ET
import zipfile
from xml.sax.saxutils import quoteattr

import app
import pytest
import redact
import show_snapshot
import support_bundle as sb
from host import MockHost, PiHost

URL = "/api/diagnostics/support_bundle"

# Secrets planted in the environment, a .env file, the logs and the chat. None
# of them may appear in any byte of the bundle.
SECRETS = {
    "password": "open-sesame-9", "api_key": "sk-ant-api03-Zy9xWv8uTs7rQp6o", "psk": "venue wifi phrase",
    "mcp": "mcp-bearer-7Hj2", "cookie": "eyJfcGVybWFuZW50Ijp0cnVlfQ.ZzZz.QqQq", "typed": "correct-horse-77",
    "unknown": "tskey-auth-kFGiAS6CNTRL",
}


def _log_lines():
    events = [
        {"event": "scene_applied", "level": "info", "scene": "Warm wash"},
        {"event": "ai_messages_failed", "level": "warning", "error": f"401 bad key {SECRETS['api_key']}",
         "prompt": "something a user typed"},
    ]
    return "\n".join([
        "2026-12-14T10:00:00+0000 lights gunicorn[9]: " + json.dumps(events[0]),
        "2026-12-14T10:00:01+0000 lights gunicorn[9]: " + json.dumps(events[1]),
        f"2026-12-14T10:00:02+0000 lights gunicorn[9]: Authorization: Bearer {SECRETS['password']}",
        f"2026-12-14T10:00:03+0000 lights gunicorn[9]: connecting with {SECRETS['psk']} to 10.0.0.4",
        f"2026-12-14T10:00:04+0000 lights python[10]: mcp got {SECRETS['mcp']}",
        f"2026-12-14T10:00:05+0000 lights python[10]: GET /x Cookie: session={SECRETS['cookie']}",
        f"2026-12-14T10:00:06+0000 lights tailscale[11]: using {SECRETS['unknown']}",
    ])


class FakePi(PiHost):
    """A Pi whose commands answer from a table and whose files are fixed."""

    def cpu_temp_c(self):
        return 48.5

    def uptime_s(self):
        return 3600.0

    def pi_model(self):
        return "Raspberry Pi 3 Model B Rev 1.2"

    def mounts(self):
        return "/dev/root / ext4 rw,noatime 0 0\n"

    def meminfo(self):
        return {"MemTotal": 900000, "MemAvailable": 500000, "Cached": 1}

    def dmx_tty_devices(self):
        return []

    def wifi_scan(self):
        pytest.fail("the bundle started a Wi-Fi scan")


def _runner(commands, log_output):
    def run(command):
        commands.append(command)
        for prefix, output in [
            ("journalctl -u", log_output),
            ("vcgencmd get_throttled", "throttled=0x50000"),
            ("dpkg-query", "4.14.4-0+lightspi3"),
            ("lsusb", "Bus 001 Device 004: ID 0403:6001 FT232 Serial\nBus 001 Device 002: ID 0424:9514 Hub\n"),
            ("timedatectl show", "NTPSynchronized=yes\nNTP=yes\nTimezone=Europe/London\n"),
        ]:
            if command.startswith(prefix):
                return {"success": True, "output": output, "error": ""}
        return {"success": False, "output": "", "error": ""}
    return run


@pytest.fixture
def rig(flask_client, monkeypatch, tmp_path):
    """The app on a mock host, with secrets in its environment and .env, and
    nothing allowed to talk to QLC+ or write DMX."""
    client, recorded = flask_client
    monkeypatch.setenv("LIGHTS_PASSWORD_FOR_TEST", SECRETS["password"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRETS["api_key"])
    scripts = tmp_path / "repo"
    (scripts / "mcp-server").mkdir(parents=True)
    (scripts / ".env").write_text(f'WIFI1_PSK="{SECRETS["psk"]}"\n')
    (scripts / "mcp-server" / ".env").write_text(f"MCP_BEARER_TOKEN={SECRETS['mcp']}\n")
    monkeypatch.setattr(app, "SCRIPT_DIR", scripts)
    monkeypatch.setattr(app, "HOST", MockHost())
    monkeypatch.setattr(app, "MOCK_DMX", True)
    monkeypatch.setattr(app, "_diag_summary", app._diag_summary_empty())
    monkeypatch.setattr(app, "_preshow_last", {"facts": None, "workspace": None, "checked_at": None})
    monkeypatch.setattr(app, "_execute_command_native", lambda c: {"success": False, "output": "", "error": ""})
    monkeypatch.setattr(app, "_qlc_run", lambda *a, **k: pytest.fail("the bundle talked to QLC+"))
    monkeypatch.setattr(app, "_dmx_readback", lambda *a, **k: pytest.fail("the bundle ran a DMX test"))
    yield client
    assert recorded == []       # nothing written to the lights


@pytest.fixture
def pi(rig, monkeypatch):
    commands: list = []
    monkeypatch.setattr(app, "HOST", FakePi(lambda c: pytest.fail(f"ran {c} through the hub's runner")))
    monkeypatch.setattr(app, "_execute_command_native", _runner(commands, _log_lines()))
    monkeypatch.setattr(app, "MOCK_DMX", False)
    return rig, commands


def _zip(response) -> dict:
    assert response.status_code == 200, response.get_json()
    with zipfile.ZipFile(io.BytesIO(response.data)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _everything(files: dict) -> str:
    """Every member as text, zips inside included."""
    out = []
    for name, data in files.items():
        if name.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                out += [zf.read(inner).decode("utf-8", "replace") for inner in zf.namelist()]
        else:
            out.append(data.decode("utf-8", "replace"))
    return "\n".join(out)


# ── The route ──

def test_on_a_mock_host_it_leaves_out_what_there_is_not(rig):
    response = rig.post(URL, json={})
    files = _zip(response)
    assert response.mimetype == "application/zip" and response.headers["Cache-Control"] == "no-store"
    assert "lights-support-" in response.headers["Content-Disposition"]
    assert sorted(files) == ["README.txt", "fixtures.json", "system.json"]
    readme = files["README.txt"].decode()
    for line in ("Service logs: this machine has none", "Diagnostics summary: no pass has run yet",
                 "Pre-show check result: none has run", "only a Raspberry Pi reports them",
                 "Show snapshot: not ticked", "Chat history: not ticked", ".env files and passwords: never included"):
        assert line in readme, line
    system = json.loads(files["system.json"])
    assert system["host"] == "mock" and "power" not in system and system["packages"]["flask"]
    fixtures = json.loads(files["fixtures.json"])
    assert fixtures["fixtures"] and set(fixtures["fixtures"][0]) == set(sb.FIXTURE_FIELDS)


def test_on_a_pi_it_has_everything_and_no_secret(pi):
    client, commands = pi
    app._diag_summary_refresh(gather=lambda: {
        "health": {"qlc_ws": True, "dmx_device": "usb:0403:6001", "workspace_loaded": True},
        "storage": {"status": "ok", "detail": "Writable", "write_test": {"ok": True, "ms": 12.0}}})
    app._preshow_last.update(workspace=app._active_workspace_name(), checked_at=1800000000.0, facts={
        "health": {}, "fixtures": [{"id": 0, "name": "Par", "stage_label": "SL"}], "addresses": ["10.0.0.4"],
        "integrity": {"status": "warn", "summary": "1 warning", "findings": [
            {"severity": "warn", "area": "Timelines", "item": "Intro", "message": f"token={SECRETS['password']}"}]}})
    response = client.post(URL, json={})
    files = _zip(response)
    assert sorted(files) == ["README.txt", "diagnostics_summary.json", "fixtures.json", "logs/dmx-monitor.log",
                             "logs/lighting-control.log", "logs/lighting-mcp.log", "logs/qlcplus-web.log",
                             "preshow_check.json", "system.json"]
    text = _everything(files)
    for name, secret in SECRETS.items():
        assert secret not in text, name
    assert "something a user typed" not in text
    log = files["logs/lighting-control.log"].decode()
    assert "Warm wash" in log and "10.0.0.4" in log and redact.MARK in log
    assert '"omitted": ["prompt"]' in log
    system = json.loads(files["system.json"])
    assert system["power"]["flags"]["issues"] == ["undervoltage_since_boot", "throttled_since_boot"]
    assert system["sd_card"]["read_only"] is False and system["sd_card"]["last_write_test"]["ms"] == 12.0
    assert system["qlc_package"]["connection_fix"] is True
    assert system["memory_kb"] == {"MemTotal": 900000, "MemAvailable": 500000}
    assert system["usb_dmx"] == ["Bus 001 Device 004: ID 0403:6001 FT232 Serial"]
    preshow = json.loads(files["preshow_check.json"])
    assert preshow["checks"] and set(preshow["checks"][0]) == set(sb.CHECK_FIELDS)
    assert "addresses" not in preshow
    asked = " ; ".join(commands)
    assert "journalctl -u lighting-control.service -n 2000" in asked
    assert "nginx" not in asked and "iw dev" not in asked and "nmcli" not in asked and "sudo" not in asked


def test_a_log_that_cannot_be_read_is_named_and_the_rest_still_comes(pi, monkeypatch):
    client, _ = pi

    def run(command):
        if command.startswith("journalctl -u"):
            return {"success": False, "output": "", "error": f"No permission, password={SECRETS['password']}"}
        return {"success": False, "output": "", "error": ""}
    monkeypatch.setattr(app, "_execute_command_native", run)
    files = _zip(client.post(URL, json={}))
    assert not any(name.startswith("logs/") for name in files)
    readme = files["README.txt"].decode()
    assert "lighting-control log: No permission" in readme and SECRETS["password"] not in readme


def test_a_part_that_fails_is_left_out_not_fatal(rig, monkeypatch):
    monkeypatch.setattr(app, "_workspace_fixtures_readable", lambda: 1 / 0)
    files = _zip(rig.post(URL, json={}))
    assert "fixtures.json" not in files and "system.json" in files
    assert "Fixtures and output patch: couldn't be read (ZeroDivisionError)" in files["README.txt"].decode()


def test_parts_not_started_in_time_are_left_out(rig, monkeypatch):
    monkeypatch.setattr(sb, "TIME_BUDGET_S", -1.0)
    files = _zip(rig.post(URL, json={"snapshot": True, "chat": True}))
    assert list(files) == ["README.txt"]
    assert "Show snapshot: the bundle was taking too long" in files["README.txt"].decode()


def test_the_snapshot_and_chat_come_only_when_ticked(rig):
    conversation = app.chat_store.create_conversation(app.CHAT_DB_PATH, title="Wash ideas")
    app.chat_store.append_messages(app.CHAT_DB_PATH, conversation, [
        {"role": "user", "content": f"the venue wifi password is {SECRETS['typed']}"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "Trying a warm look"},
            {"type": "tool_use", "name": "apply_palette", "input": {"api_key": SECRETS["typed"]}},
            {"type": "image", "source": {"data": "AAAA"}}]},
    ])
    app.CUE_LISTS_FILE.write_text(json.dumps({"cue_lists": [{"id": 1, "name": SECRETS["password"], "cues": []}]}))
    for body in ({}, {"snapshot": "yes", "chat": 1}):       # only a real true counts
        assert not {"show_snapshot.zip", "chat_history.json"} & set(_zip(rig.post(URL, json=body)))
    files = _zip(rig.post(URL, json={"snapshot": True, "chat": True}))
    text = _everything(files)
    assert SECRETS["typed"] not in text and SECRETS["password"] not in text
    chat = json.loads(files["chat_history.json"])
    assert chat["included"] == 1 and chat["conversations"][0]["title"] == "Wash ideas"
    said = chat["conversations"][0]["messages"][1]["text"]
    assert "Trying a warm look" in said and "tool call: apply_palette" in said and "[image not included]" in said
    manifest, members, error = show_snapshot.unpack(files["show_snapshot.zip"])
    assert error is None and "workspace.qxw" in members and manifest["name"] == "Support bundle"


def _add_scene(name, function_id=900):
    """A scene in the test's workspace whose timing is full of round numbers."""
    scene = (f'<Function ID="{function_id}" Type="Scene" Name={quoteattr(name)}>'
             '<Speed FadeIn="1000" FadeOut="0" Duration="21000"/></Function>')
    text = app.WORKSPACE_PATH.read_text()
    assert "</Engine>" in text
    app.WORKSPACE_PATH.write_text(text.replace("</Engine>", scene + "</Engine>"))


def _show(rig) -> tuple:
    """(the bundle's files, the show snapshot's members, which must load)."""
    files = _zip(rig.post(URL, json={"snapshot": True}))
    _manifest, members, error = show_snapshot.unpack(files["show_snapshot.zip"])
    assert error is None
    ET.fromstring(members["workspace.qxw"])
    return files, members


@pytest.mark.parametrize("password", ["1000", "sunflower"])
def test_a_password_that_looks_like_show_data_leaves_the_show_as_it_is(rig, monkeypatch, password):
    monkeypatch.setenv("CONTROL_PASSWORD", password)
    _add_scene(password)
    cue_lists = {"cue_lists": [{"id": 1, "name": password, "cues": [{"at_ms": 0, "hold_ms": 1000}]}]}
    app.CUE_LISTS_FILE.write_text(json.dumps(cue_lists))
    _files, members = _show(rig)
    assert members["workspace.qxw"] == app.WORKSPACE_PATH.read_bytes()
    assert json.loads(members["cue_lists.json"]) == cue_lists


def test_an_api_key_typed_into_a_scene_name_is_struck_and_the_show_still_loads(rig):
    _add_scene(f"key {SECRETS['api_key']} wash")
    app.CUE_LISTS_FILE.write_text(json.dumps(
        {"cue_lists": [{"id": 1, "name": SECRETS["api_key"], "cues": [{"at_ms": 0, "hold_ms": 1000}]}]}))
    files, members = _show(rig)
    assert SECRETS["api_key"] not in _everything(files)
    assert b'Name="key [redacted] wash"' in members["workspace.qxw"]
    assert b'Duration="21000"' in members["workspace.qxw"]
    assert json.loads(members["cue_lists.json"])["cue_lists"][0]["name"] == redact.MARK


def test_a_show_that_cannot_be_struck_safely_is_left_out(rig, monkeypatch):
    monkeypatch.setenv("CONTROL_PASSWORD", "hold_in_ms")      # also a name the cue lists use
    app.CUE_LISTS_FILE.write_text(json.dumps({"cue_lists": [{"id": 1, "cues": [{"hold_in_ms": 5}]}]}))
    files = _zip(rig.post(URL, json={"snapshot": True}))
    assert "show_snapshot.zip" not in files
    readme = files["README.txt"].decode()
    assert "Show snapshot: cue_lists.json holds a password or key that couldn't be struck out" in readme
    assert "hold_in_ms" not in _everything(files)


@pytest.mark.parametrize("name,data", [
    ("workspace.qxw", b'<Workspace><Function Name="Warm"/></Workspace>'),
    ("notes.txt", b'a Name="Warm note'),
])
def test_a_member_that_would_break_is_refused(name, data):
    assert sb.redact_files({name: data}, redact.Redactor(['Name="Warm'])) == (None, name)


def test_untouched_members_and_images_pass_as_they_are():
    files = {"stage_background.png": b"\x89PNG\xff", "cue_lists.json": b'{"a": 1}'}
    assert sb.redact_files(files, redact.Redactor(["rainbow-77"])) == (files, None)


def test_a_show_too_big_for_a_bundle_is_left_out(rig, monkeypatch):
    monkeypatch.setattr(sb, "SNAPSHOT_MAX_BYTES", 10)
    monkeypatch.setattr(app, "_snapshot_collect", lambda: pytest.fail("read the show anyway"))
    files = _zip(rig.post(URL, json={"snapshot": True}))
    assert "show_snapshot.zip" not in files and "too big" in files["README.txt"].decode()


def test_only_one_is_built_at_a_time(rig):
    assert app._support_bundle_lock.acquire(blocking=False)
    try:
        response = rig.post(URL, json={})
        assert response.status_code == 429 and response.headers["Retry-After"] == "10"
    finally:
        app._support_bundle_lock.release()
    assert rig.post(URL, json={}).status_code == 200


def test_a_failure_answers_in_words_and_frees_the_lock(rig, monkeypatch):
    monkeypatch.setattr(app, "_support_bundle_build", lambda *a, **k: 1 / 0)
    response = rig.post(URL, json={})
    assert response.status_code == 500 and "server log" in response.get_json()["error"]
    assert app._support_bundle_lock.acquire(blocking=False)
    app._support_bundle_lock.release()


def test_it_needs_the_password_like_the_logs(rig, monkeypatch):
    monkeypatch.setattr(app, "LIGHTS_PASSWORD", "shared-secret")
    assert rig.get("/api/diagnostics/logs/lighting-control").status_code == 401
    assert rig.post(URL, json={}).status_code == 401
    response = rig.post(URL, json={}, headers={"Authorization": "Bearer shared-secret"})
    assert response.status_code == 200


def test_another_site_cannot_ask_for_one(rig):
    response = rig.post(URL, json={}, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert rig.get(URL).status_code == 405


# ── The pure parts ──

def test_the_size_limit_leaves_a_part_out_and_says_so():
    bundle = sb.Bundle(max_bytes=10)
    assert bundle.add("a.txt", "First", "12345") is True
    assert bundle.add("b.txt", "Second", "123456") is False
    assert bundle.add("c.txt", "Third", "12345") is True
    with zipfile.ZipFile(io.BytesIO(bundle.build(1800000000.0))) as zf:
        assert zf.namelist() == ["README.txt", "a.txt", "c.txt"]
        assert "Second: it would take the bundle over its size limit" in zf.read("README.txt").decode()


def test_a_long_log_keeps_its_newest_whole_lines(monkeypatch):
    monkeypatch.setattr(sb, "LOG_MAX_BYTES", 60)
    out = sb.log_text("password=hunter2 " + "x" * 80 + "\nsecond line\nthird line\n", redact.Redactor())
    assert out == "second line\nthird line\n"                  # no half line, so no half secret
    monkeypatch.setattr(sb, "LOG_MAX_BYTES", 10_000)
    monkeypatch.setattr(sb, "LINE_MAX", 20)
    assert sb.log_text("word " * 20, redact.Redactor()) == "word word word word  [cut]\n"


def test_chat_is_bounded(monkeypatch):
    monkeypatch.setattr(sb, "CHAT_MESSAGES", 2)
    monkeypatch.setattr(sb, "CHAT_TEXT_MAX", 10)
    row = {"title": "t", "started_at": "a", "updated_at": "b", "summary": "not copied"}
    messages = [{"role": "user", "content": f"message {i} " + "word " * 20} for i in range(5)]
    out = sb.chat_part([(row, messages)], redact.Redactor(), total=1)
    conversation = out["conversations"][0]
    assert [m["text"] for m in conversation["messages"]] == ["message 3  [cut]", "message 4  [cut]"]
    assert "summary" not in conversation
    monkeypatch.setattr(sb, "CHAT_MAX_BYTES", 1)
    assert sb.chat_part([(row, messages)], redact.Redactor(), total=1)["conversations"] == []


def test_only_named_fields_of_the_patch_and_extensions_are_copied():
    part = sb.fixtures_part([{"id": 1, "name": "Par", "extra": "no"}], [
        {"universe": 0, "name": "U1", "outputs": [{"plugin": "ArtNet", "line": 0, "name": "10.0.0.9",
                                                   "parameters": {"outputIP": "10.0.0.9", "other": "no"}}]}],
        workspace="default", output_mode="live")
    assert "no" not in json.dumps(part) and part["universes"][0]["outputs"][0]["parameters"] == {"outputIP": "10.0.0.9"}
    assert sb.extensions_part([{"name": "a", "version": "1", "settings": [{"value": "x"}]}]) == \
        [{"name": "a", "version": "1"}]
