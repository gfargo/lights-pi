"""Snapshots carry rehearsal marks and waveforms, and a restore says which
timelines no longer have the song they were saved with (#475)."""
import json

import pytest
import show_snapshot


@pytest.fixture
def show(flask_client):
    import app as app_module
    client, _ = flask_client
    audio = app_module.CUE_AUDIO_DIR
    audio.mkdir(parents=True, exist_ok=True)

    def cue_lists(*lists):
        app_module.CUE_LISTS_FILE.write_text(json.dumps({"next_id": 9, "cue_lists": list(lists)}))

    cue_lists({"id": 1, "name": "Opening", "cues": [], "audio_file": "a.mp3", "audio_stored": "cue_list_1.song.mp3"},
              {"id": 2, "name": "Water", "cues": [], "audio_file": "w.wav", "audio_stored": "cue_list_2.song.wav"})
    (audio / "cue_list_1.song.mp3").write_bytes(b"song A")
    (audio / "cue_list_2.song.wav").write_bytes(b"water")
    (audio / "cue_list_1.peaks.json").write_text('{"peaks": [1, 2]}')
    app_module.REHEARSAL_MARKS_FILE.write_text('{"next_id": 2, "by_list": {"1": [{"id": 1, "at_ms": 5}]}}')
    return client, app_module, audio, cue_lists


def save(client, name="Opening night"):
    body = client.post("/api/snapshots", json={"name": name}).get_json()
    assert body["success"], body
    return body["snapshot"]["file"]


def restore(client, file):
    body = client.post(f"/api/snapshots/{file}/restore", json={"confirm": True}).get_json()
    assert body["success"], body
    return body


def test_a_snapshot_holds_marks_and_waveforms_and_records_the_songs(show):
    client, app_module, audio, _ = show
    file = save(client)
    manifest, files, err = show_snapshot.unpack((app_module.SNAPSHOT_DIR / file).read_bytes())
    assert err is None
    assert files["audio/cue_list_1.peaks.json"] == b'{"peaks": [1, 2]}'
    assert json.loads(files["rehearsal_marks.json"])["by_list"]["1"][0]["at_ms"] == 5
    assert not any("song" in member for member in files)
    songs = show_snapshot.recorded_songs(manifest)
    assert songs["1"]["file"] == "cue_list_1.song.mp3" and songs["1"]["bytes"] == 6
    assert len(songs["1"]["sha256"]) == 64 and songs["1"]["sha256"] != songs["2"]["sha256"]


def test_a_restore_puts_marks_and_waveforms_back(show):
    client, app_module, audio, _ = show
    file = save(client)
    app_module.REHEARSAL_MARKS_FILE.write_text('{"next_id": 1, "by_list": {}}')
    (audio / "cue_list_1.peaks.json").write_text('{"peaks": [9]}')
    (audio / "cue_list_7.peaks.json").write_text('{"peaks": [7]}')     # from another show

    body = restore(client, file)
    assert body["songs"] == [] and body["songs_note"] == ""
    assert (audio / "cue_list_1.peaks.json").read_text() == '{"peaks": [1, 2]}'
    assert not (audio / "cue_list_7.peaks.json").exists()
    assert json.loads(app_module.REHEARSAL_MARKS_FILE.read_text())["by_list"]["1"][0]["at_ms"] == 5
    assert app_module._rehearsal_marks_view()["by_list"]["1"][0]["at_ms"] == 5
    # The copy taken before the restore has what was there, so it can be undone.
    before = show_snapshot.unpack((app_module.SNAPSHOT_DIR / body["before"]["file"]).read_bytes())[1]
    assert before["audio/cue_list_7.peaks.json"] == b'{"peaks": [7]}'
    assert (audio / "cue_list_1.song.mp3").read_bytes() == b"song A"    # songs are never touched


def test_a_restore_names_a_replaced_and_a_deleted_song(show):
    client, app_module, audio, _ = show
    file = save(client)
    (audio / "cue_list_1.song.mp3").write_bytes(b"song B, another cut")
    (audio / "cue_list_2.song.wav").unlink()

    body = restore(client, file)
    assert [(s["name"], s["problem"]) for s in body["songs"]] == [("Opening", "different"), ("Water", "missing")]
    assert "“Opening” now has a different song" in body["songs_note"]
    assert "the song for “Water” isn't on this device" in body["songs_note"]


def test_a_snapshot_from_before_this_leaves_marks_and_waveforms_alone(show):
    client, app_module, audio, _ = show
    current = app_module._snapshot_collect()
    old_files = {k: v for k, v in current.items()
                 if k != "rehearsal_marks.json" and not k.startswith("audio/")}
    data = show_snapshot.pack("Old", old_files, created=1_700_000_000, workspace_name="default")
    # As an older lights-pi wrote it: no "covers", no "songs".
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as dst:
        for info in src.infolist():
            content = src.read(info)
            if info.filename == show_snapshot.MANIFEST:
                manifest = json.loads(content)
                manifest.pop("covers"), manifest.pop("songs")
                content = json.dumps(manifest).encode()
            dst.writestr(info.filename, content)
    app_module.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    file = show_snapshot.file_name("Old", 1_700_000_000)
    (app_module.SNAPSHOT_DIR / file).write_bytes(buf.getvalue())

    # The show still counts as saved in it: what it couldn't hold isn't a change.
    assert app_module._snapshot_check()["matched"]["file"] == file

    (audio / "cue_list_2.song.wav").unlink()
    body = restore(client, file)
    assert (audio / "cue_list_1.peaks.json").exists()
    assert json.loads(app_module.REHEARSAL_MARKS_FILE.read_text())["by_list"]["1"]
    assert [(s["name"], s["problem"]) for s in body["songs"]] == [("Water", "missing")]


def test_a_new_mark_does_not_make_the_show_unsaved(show):
    client, app_module, audio, _ = show
    file = save(client)
    assert app_module._snapshot_check()["matched"]["file"] == file
    app_module.REHEARSAL_MARKS_FILE.write_text('{"next_id": 3, "by_list": {"1": [{"id": 2, "at_ms": 99}]}}')
    assert app_module._snapshot_check()["matched"]["file"] == file
    (audio / "cue_list_1.peaks.json").write_text('{"peaks": [3]}')
    check = app_module._snapshot_check()
    assert check["matched"] is None and check["changed"] == ["Waveforms"]


def test_a_song_is_hashed_once_per_version_of_the_file(show, monkeypatch):
    client, app_module, audio, _ = show
    path = audio / "cue_list_1.song.mp3"
    first = app_module._song_identity(path)
    monkeypatch.setattr(app_module.hashlib, "sha256", lambda: pytest.fail("hashed again"))
    assert app_module._song_identity(path) == first
    monkeypatch.undo()
    path.write_bytes(b"another song")
    assert app_module._song_identity(path)["sha256"] != first["sha256"]
    assert app_module._song_identity(audio / "nope.mp3") is None
