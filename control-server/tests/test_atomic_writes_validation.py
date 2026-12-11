"""Store writes that reach the disk before they replace the old file, and
older routes that answer bad input with a 400 instead of a 500."""
import os

import app as app_module
import extensions
import fixture_profiles
import pytest


@pytest.fixture
def fsyncs(monkeypatch):
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd) or real(fd))
    return calls


class TestAtomicWrites:
    def test_snapshot_profile_extension_and_history_writes_sync(self, tmp_path, fsyncs, monkeypatch):
        monkeypatch.setattr(app_module, "_note_show_write", lambda path: None)
        app_module._write_file_atomic(tmp_path / "sub" / "snap.zip", b"z")
        fixture_profiles._replace(tmp_path / "p.qxf", b"<x/>")
        extensions.write_json_atomic(tmp_path / "ext" / "s.json", {"a": 1})
        app_module._append_bounded_jsonl(tmp_path / "h.jsonl", {"n": 1}, 2)
        app_module._append_bounded_jsonl(tmp_path / "h.jsonl", {"n": 2}, 2)
        app_module._append_bounded_jsonl(tmp_path / "h.jsonl", {"n": 3}, 2)
        assert len(fsyncs) >= 6          # each file, and its directory where the helper does that
        assert (tmp_path / "h.jsonl").read_text() == '{"n":2}\n{"n":3}\n'
        assert not [p for p in tmp_path.rglob("*.tmp")]


SCENE = '<Function Type="Scene" Name="x"><Speed FadeIn="0" FadeOut="0" Duration="0"/><FixtureVal ID="1">0,255,1,10</FixtureVal></Function>'


class TestSceneXml:
    @pytest.mark.parametrize("xml", [
        SCENE,
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE Function>\n' + SCENE,
        '<Function ID="7" Type="Scene" Name="x" Path="AI"><FixtureVal ID="0"></FixtureVal></Function>',
        '<Function xmlns="http://www.qlcplus.org/Workspace" Type="Scene" Name="x"><ChannelGroupsVal>0,1</ChannelGroupsVal></Function>',
    ])
    def test_scenes_pass(self, xml):
        assert app_module.scene_xml_error(xml) is None

    @pytest.mark.parametrize("xml", [
        "not xml",
        '<Function Type="Script" Name="x"><Command>systemcommand:rm</Command></Function>',
        '<Function Type="Scene"><FixtureVal ID="1">0,1</FixtureVal></Function>',
        '<Fixture><ID>1</ID></Fixture>',
        '<Function Type="Scene" Name="x"><Function Type="Script" Name="y"/></Function>',
        '<Function Type="Scene" Name="x"><FixtureVal ID="1"><Fixture/></FixtureVal></Function>',
        '<Function Type="Scene" Name="x"><FixtureVal ID="one">0,1</FixtureVal></Function>',
        '<Function Type="Scene" Name="x"><FixtureVal ID="1">0,300</FixtureVal></Function>',
        '<Function Type="Scene" Name="x"><FixtureVal ID="1">0,1,2</FixtureVal></Function>',
        '<Function Type="Scene" Name="x"><FixtureVal ID="1">a,b</FixtureVal></Function>',
        SCENE + SCENE,
    ])
    def test_anything_else_is_refused(self, xml):
        assert app_module.scene_xml_error(xml)

    @pytest.mark.parametrize("body", [
        None, [], "x", {"name": 5}, {"name": "x", "scene_xml": {"a": 1}}, {"name": "x", "path": 3, "snapshot": True},
        {"name": "x", "scene_xml": '<Function Type="Script" Name="x"/>'},
    ])
    def test_the_route_answers_400_and_writes_nothing(self, body, monkeypatch):
        monkeypatch.setattr(app_module, "_inject_scene_into_workspace",
                            lambda *a: pytest.fail("must not reach the workspace"))
        r = app_module.app.test_client().post("/api/scenes/save", json=body)
        assert r.status_code == 400 and r.get_json()["success"] is False


class TestChannelRequest:
    @pytest.mark.parametrize("body,want", [
        ({"fixture_id": 1, "channel": 2, "value": 128}, (1, 2, 128)),
        ({"fixture_id": "3", "value": "255"}, (3, 0, 255)),
        ({"fixture_id": 0, "channel": 0, "value": 12.0}, (0, 0, 12)),
    ])
    def test_good(self, body, want):
        assert app_module.channel_request(body) == (want, None)

    @pytest.mark.parametrize("body", [
        None, [1], {"value": 1}, {"fixture_id": 1},
        {"fixture_id": "1'] | //x['", "value": 1}, {"fixture_id": True, "value": 1}, {"fixture_id": -1, "value": 1},
        {"fixture_id": 1, "value": 256}, {"fixture_id": 1, "value": -1}, {"fixture_id": 1, "value": 1.5},
        {"fixture_id": 1, "value": "bright"}, {"fixture_id": 1, "value": [1]}, {"fixture_id": 1, "value": float("nan")},
        {"fixture_id": 1, "channel": 512, "value": 1}, {"fixture_id": 1, "channel": None, "value": 1},
    ])
    def test_bad(self, body):
        parsed, err = app_module.channel_request(body)
        assert parsed is None and err

    @pytest.mark.parametrize("body", [None, {"fixture_id": 1, "value": "bright"}, {"fixture_id": [1], "value": 1}])
    def test_the_route_answers_400_without_writing(self, body, monkeypatch):
        monkeypatch.setattr(app_module, "set_channel_value", lambda *a: pytest.fail("must not write"))
        assert app_module.app.test_client().post("/api/channel", json=body).status_code == 400
