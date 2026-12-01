"""Routes that had no test naming them (#178): conversation search, service
logs, RF history / settings, fixture channel info, fixture-definition reload,
the template list and the audio chase list.

All of them run through the real Flask routes against the tmp_path data files
that conftest wires up; nothing here touches ~/.qlcplus or the Pi.
"""
import json

import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class TestConversationSearch:
    def test_finds_the_matching_conversation_and_only_that_one(self, flask_client):
        client, _ = flask_client
        import app as app_module
        import chat_store

        db = app_module.CHAT_DB_PATH
        warm = chat_store.create_conversation(db, title="Warm wash")
        other = chat_store.create_conversation(db, title="Strobe")
        chat_store.append_messages(db, warm, [{"role": "user", "content": "make it a warm amber glow"}])
        chat_store.append_messages(db, other, [{"role": "user", "content": "strobe the whole rig"}])

        hits = _ok(client.get("/api/conversations/search?q=amber"))

        assert [h["conversation_id"] for h in hits] == [warm]
        assert hits[0]["title"] == "Warm wash"
        assert "amber" in json.dumps(hits[0]["snippets"]).lower()

    def test_no_match_and_empty_query_return_empty_lists(self, flask_client):
        client, _ = flask_client
        assert _ok(client.get("/api/conversations/search?q=zzzznomatch")) == []
        assert _ok(client.get("/api/conversations/search?q=%20%20")) == []
        assert _ok(client.get("/api/conversations/search")) == []


class TestDiagnosticsLogs:
    def test_unknown_service_is_rejected_without_running_anything(self, flask_client, monkeypatch):
        client, _ = flask_client
        import app as app_module

        def boom(*a, **k):
            raise AssertionError("must not execute a command for a disallowed service")

        monkeypatch.setattr(app_module, "execute_command", boom)
        body = _ok(client.get("/api/diagnostics/logs/sshd;rm"), status=400)
        assert body["success"] is False and "Unknown service" in body["error"]

    def test_returns_journal_lines_and_clamps_n(self, flask_client, monkeypatch):
        client, _ = flask_client
        import app as app_module

        seen = []

        def fake_exec(cmd, *a, **k):
            seen.append(cmd)
            return {"success": True, "output": "line one\n\nline two\n"}

        monkeypatch.setattr(app_module, "IS_LOCAL", True)
        monkeypatch.setattr(app_module, "execute_command", fake_exec)

        body = _ok(client.get("/api/diagnostics/logs/lighting-control?n=99999"))

        assert body["lines"] == ["line one", "line two"]       # blank lines dropped
        assert body["lines_returned"] == 2
        assert body["lines_requested"] == 500                  # clamped
        assert body["unit"] == "lighting-control.service"
        assert "journalctl -u lighting-control.service -n 500" in seen[0]

    def test_not_on_the_pi_is_a_503(self, flask_client, monkeypatch):
        client, _ = flask_client
        import app as app_module

        monkeypatch.setattr(app_module, "IS_LOCAL", False)
        body = _ok(client.get("/api/diagnostics/logs/nginx"), status=503)
        assert body["is_local"] is False


class TestRfSettingsAndHistory:
    def test_settings_start_empty_then_round_trip(self, flask_client):
        client, _ = flask_client
        assert _ok(client.get("/api/diagnostics/rf_settings"))["transmitter"] is None

        saved = _ok(client.post("/api/diagnostics/rf_settings", json={"mode": "manual", "channel": 7}))
        assert saved["transmitter"] == {"mode": "manual", "channel": 7}
        assert _ok(client.get("/api/diagnostics/rf_settings"))["transmitter"] == {"mode": "manual", "channel": 7}

        # Switching to auto drops the channel.
        _ok(client.post("/api/diagnostics/rf_settings", json={"mode": "auto", "channel": 9}))
        assert _ok(client.get("/api/diagnostics/rf_settings"))["transmitter"] == {"mode": "auto", "channel": None}

    @pytest.mark.parametrize("body", [
        {},
        {"mode": "bogus"},
        {"mode": "manual"},
        {"mode": "manual", "channel": "x"},
        {"mode": "manual", "channel": 0},
        {"mode": "manual", "channel": 17},
    ])
    def test_bad_settings_are_rejected_and_not_saved(self, flask_client, body):
        client, _ = flask_client
        err = _ok(client.post("/api/diagnostics/rf_settings", json=body), status=400)
        assert err["success"] is False
        assert _ok(client.get("/api/diagnostics/rf_settings"))["transmitter"] is None

    def test_history_is_empty_without_a_file(self, flask_client):
        client, _ = flask_client
        body = _ok(client.get("/api/diagnostics/rf_history"))
        assert body["success"] is True and body["entries"] == []

    def test_history_returns_entries_in_order_and_honours_limit(self, flask_client):
        client, _ = flask_client
        import app as app_module

        lines = [json.dumps({"ts": 1000 + i, "recommended_dfi_channel": i}) for i in range(5)]
        app_module.RF_HISTORY_FILE.write_text("\n".join(lines) + "\nnot json\n")

        everything = _ok(client.get("/api/diagnostics/rf_history"))["entries"]
        assert [e["ts"] for e in everything] == [1000, 1001, 1002, 1003, 1004]   # bad line skipped

        newest = _ok(client.get("/api/diagnostics/rf_history?limit=2"))["entries"]
        assert [e["ts"] for e in newest] == [1003, 1004]

        # A non-numeric limit falls back to everything rather than erroring.
        assert len(_ok(client.get("/api/diagnostics/rf_history?limit=abc"))["entries"]) == 5


class TestFixtureChannels:
    def test_known_fixture_reports_its_channels(self, flask_client):
        client, _ = flask_client
        body = _ok(client.get("/api/fixture_channels/2"))

        assert str(body["fixture"]["id"]) == "2"
        assert body["fixture"]["name"] == "Test RGB"
        info = body["channel_info"]
        assert len(info) == 3
        assert [c["offset"] for c in info] == [0, 1, 2]
        assert all(c["name"] for c in info)

    def test_unknown_fixture_is_404(self, flask_client):
        client, _ = flask_client
        err = _ok(client.get("/api/fixture_channels/999"), status=404)
        assert "999" in err["error"]


class TestFixtureDefinitionsReload:
    def test_reload_reports_the_indexed_count(self, flask_client, monkeypatch):
        client, _ = flask_client
        import app as app_module

        monkeypatch.setattr(app_module.fixture_definitions, "reload_definitions", lambda: 42)
        assert _ok(client.post("/api/fixture_definitions/reload")) == {"success": True, "indexed": 42}

    def test_reload_failure_is_a_500_with_the_error(self, flask_client, monkeypatch):
        client, _ = flask_client
        import app as app_module

        def broken():
            raise RuntimeError("disk gone")

        monkeypatch.setattr(app_module.fixture_definitions, "reload_definitions", broken)
        body = _ok(client.post("/api/fixture_definitions/reload"), status=500)
        assert body["success"] is False and "disk gone" in body["error"]


class TestTemplates:
    def test_lists_the_documented_templates(self, flask_client):
        client, _ = flask_client
        templates = _ok(client.get("/api/templates"))["templates"]
        names = [t["name"] for t in templates]
        assert {"youtube-studio", "party", "ambient", "spotlight", "work-light",
                "warm-white", "cool-white"} <= set(names)
        assert all(t["description"] for t in templates)


class TestAudioChases:
    def test_empty_by_default(self, flask_client):
        client, _ = flask_client
        assert _ok(client.get("/api/audio/chases")) == {"audio_chases": []}

    def test_lists_saved_chases_and_marks_the_running_one(self, flask_client, monkeypatch):
        client, _ = flask_client
        import app as app_module

        app_module.AUDIO_CHASES_FILE.write_text(json.dumps({"audio_chases": {
            "1": {"chase_name": "Kick Pulse", "react_to": "bass"},
            "2": {"chase_name": "Anything"},
        }}))
        monkeypatch.setattr(app_module, "_active_audio_chases", {"2": object()})

        chases = {c["chase_id"]: c for c in _ok(client.get("/api/audio/chases"))["audio_chases"]}

        assert chases["1"] == {"chase_id": "1", "chase_name": "Kick Pulse", "react_to": "bass", "running": False}
        assert chases["2"]["react_to"] == "any"      # default
        assert chases["2"]["running"] is True
