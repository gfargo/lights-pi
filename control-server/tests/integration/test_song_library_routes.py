"""The song library end to end (#489): songs stored once and shared, picking a
stored song, nothing deleted while a timeline or snapshot uses it, the music
folder, a show exported with its songs, and the pre-show Songs line."""
import hashlib
import io
import json
import zipfile

import pytest
import song_library

from tests.test_waveform import write_wav

MP3 = b"ID3\x04\x00" + bytes(300)
MP3_B = b"ID3\x04\x00" + b"\x01" * 300


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


def named(content, ext):
    return f"song_{hashlib.sha256(content).hexdigest()}.{ext}"


@pytest.fixture
def lib(flask_client, tmp_path, monkeypatch):
    import app as app_module
    client, _ = flask_client
    app_module.CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_module, "_ffmpeg_path", lambda: None)
    monkeypatch.setattr(app_module, "CUE_AUDIO_IMPORT_ROOTS", (tmp_path / "media",))
    (tmp_path / "media").mkdir()

    def make(name):
        cues = [{"at_ms": 0, "action": "blackout"}]
        return _ok(client.post("/api/cue_lists", json={"name": name, "cues": cues}))["cue_list"]["id"]

    def upload(cl_id, content=MP3, title="Intro.mp3"):
        _ok(client.patch(f"/api/cue_lists/{cl_id}", json={"audio_file": title}))
        _ok(client.put(f"/api/cue_lists/{cl_id}/audio", data=content,
                       headers={"Content-Type": "application/octet-stream"}))

    def songs():
        return sorted(p.name for p in app_module.CUE_AUDIO_DIR.iterdir() if song_library.is_stored_name(p.name))

    def stored(cl_id):
        return app_module._find_cue_list(cl_id)[1].get("audio_stored")

    def library():
        return {r["file"]: r for r in _ok(client.get("/api/songs"))["songs"]}

    return type("Lib", (), dict(client=client, app=app_module, make=staticmethod(make),
                                upload=staticmethod(upload), songs=staticmethod(songs),
                                stored=staticmethod(stored), library=staticmethod(library),
                                media=tmp_path / "media"))


class TestSharing:
    def test_the_same_song_is_stored_once(self, lib):
        a, b = lib.make("Opening"), lib.make("Encore")
        lib.upload(a)
        lib.upload(b)
        assert lib.songs() == [named(MP3, "mp3")]
        assert lib.stored(a) == lib.stored(b) == named(MP3, "mp3")
        row = lib.library()[named(MP3, "mp3")]
        assert [t["name"] for t in row["timelines"]] == ["Opening", "Encore"]
        assert row["title"] == "Intro.mp3" and row["state"] == "in_use"

    def test_one_timeline_letting_go_keeps_it_for_the_other(self, lib):
        a, b = lib.make("Opening"), lib.make("Encore")
        lib.upload(a)
        lib.upload(b)
        _ok(lib.client.delete(f"/api/cue_lists/{a}/waveform"))
        assert lib.songs() == [named(MP3, "mp3")]
        assert lib.client.get(f"/api/cue_lists/{b}/audio").data == MP3
        _ok(lib.client.delete(f"/api/cue_lists/{b}"))
        assert lib.songs() == []

    def test_replacing_never_writes_over_a_shared_song(self, lib):
        a, b = lib.make("Opening"), lib.make("Encore")
        lib.upload(a)
        lib.upload(b)
        _ok(lib.client.put(f"/api/cue_lists/{a}/audio", data=MP3_B,
                           headers={"Content-Type": "application/octet-stream"}))
        assert lib.client.get(f"/api/cue_lists/{b}/audio").data == MP3
        assert lib.client.get(f"/api/cue_lists/{a}/audio").data == MP3_B
        assert lib.songs() == sorted([named(MP3, "mp3"), named(MP3_B, "mp3")])

    def test_a_song_stored_before_the_library_is_still_served_and_listed(self, lib):
        a = lib.make("Opening")
        (lib.app.CUE_AUDIO_DIR / f"cue_list_{a}.song.mp3").write_bytes(MP3)
        data, cl = lib.app._find_cue_list(a)
        cl.update(audio_stored=f"cue_list_{a}.song.mp3", audio_file="Old.mp3")
        lib.app._save_cue_lists(data)
        assert lib.client.get(f"/api/cue_lists/{a}/audio").data == MP3
        row = lib.library()[f"cue_list_{a}.song.mp3"]
        assert row["sha256"] == hashlib.sha256(MP3).hexdigest() and row["title"] == "Old.mp3"


class TestPick:
    def test_picking_a_stored_song_shares_the_file_and_its_waveform(self, lib):
        a, b = lib.make("Opening"), lib.make("Encore")
        lib.upload(a)
        wave = {"audio_file": "Intro.mp3", "resolution_ms": 50, "audio_duration_ms": 100, "peaks": [[0.5, 0.2]] * 2}
        _ok(lib.client.put(f"/api/cue_lists/{a}/waveform", json=wave))
        r = _ok(lib.client.post(f"/api/cue_lists/{b}/audio/library", json={"song": named(MP3, "mp3")}))
        assert r["needs_waveform"] is False
        assert r["audio"]["name"] == "Intro.mp3" and r["audio"]["on_pi"] == "song_and_waveform"
        assert lib.stored(b) == named(MP3, "mp3") and lib.songs() == [named(MP3, "mp3")]
        assert _ok(lib.client.get(f"/api/cue_lists/{b}/waveform"))["peaks"]

    def test_by_hash_and_without_a_waveform_the_browser_decodes(self, lib):
        a, b = lib.make("Opening"), lib.make("Encore")
        lib.upload(a)
        sha = hashlib.sha256(MP3).hexdigest()
        r = _ok(lib.client.post(f"/api/cue_lists/{b}/audio/library", json={"song": sha, "name": "Mine.mp3"}))
        assert r["needs_waveform"] is True and r["audio"]["name"] == "Mine.mp3"
        # The browser's waveform under the same name keeps the song.
        wave = {"audio_file": "Mine.mp3", "resolution_ms": 50, "peaks": [[0.5, 0.2]]}
        _ok(lib.client.put(f"/api/cue_lists/{b}/waveform", json=wave))
        assert lib.stored(b) == named(MP3, "mp3")

    def test_the_pi_decodes_a_wav_when_asked(self, lib, tmp_path):
        a, b = lib.make("Opening"), lib.make("Encore")
        content = write_wav(tmp_path / "t.wav", seconds=2).read_bytes()
        lib.upload(a, content, "Take.wav")
        _ok(lib.client.delete(f"/api/cue_lists/{a}/waveform"))      # no waveform anywhere
        lib.upload(a, content, "Take.wav")
        r = _ok(lib.client.post(f"/api/cue_lists/{b}/audio/library",
                                json={"song": named(content, "wav"), "decode": True}))
        assert r["needs_waveform"] is False and r["audio"]["duration_ms"] == 2000

    def test_picking_drops_the_old_song_nothing_else_uses(self, lib):
        a, b = lib.make("Opening"), lib.make("Encore")
        lib.upload(a)
        lib.upload(b, MP3_B, "Other.mp3")
        _ok(lib.client.post(f"/api/cue_lists/{b}/audio/library", json={"song": named(MP3, "mp3")}))
        assert lib.songs() == [named(MP3, "mp3")]

    @pytest.mark.parametrize("song", ["../cue_lists.json", "nope", "a" * 64, None])
    def test_unknown_songs(self, lib, song):
        a = lib.make("Opening")
        _ok(lib.client.post(f"/api/cue_lists/{a}/audio/library", json={"song": song}), 404)


class TestSnapshotsKeepSongs:
    def save(self, lib, name="Opening night"):
        return _ok(lib.client.post("/api/snapshots", json={"name": name}))["snapshot"]["file"]

    def test_a_replaced_song_is_kept_and_a_restore_puts_it_back(self, lib):
        a = lib.make("Opening")
        lib.upload(a)
        snap = self.save(lib)
        lib.upload(a, MP3_B, "Remix.mp3")
        assert lib.library()[named(MP3, "mp3")]["state"] == "kept"
        r = _ok(lib.client.post(f"/api/snapshots/{snap}/restore", json={"confirm": True}))
        assert r["songs"] == [] and r["songs_put_back"] == []      # its file was never deleted
        assert lib.client.get(f"/api/cue_lists/{a}/audio").data == MP3

    def test_restoring_an_automatic_snapshot_the_restore_prunes_keeps_its_songs(self, lib, monkeypatch):
        a = lib.make("Opening")
        lib.upload(a)
        auto = lib.app._snapshot_save("Before restoring x", auto=True)["file"]
        lib.upload(a, MP3_B, "Remix.mp3")
        monkeypatch.setattr(lib.app, "SNAPSHOT_KEEP_AUTO", 1)       # saving "before" prunes `auto`
        r = _ok(lib.client.post(f"/api/snapshots/{auto}/restore", json={"confirm": True}))
        assert not (lib.app.SNAPSHOT_DIR / auto).exists()
        assert r["songs"] == [] and lib.client.get(f"/api/cue_lists/{a}/audio").data == MP3

    def test_deleting_the_snapshot_deletes_the_song_it_kept(self, lib):
        a = lib.make("Opening")
        lib.upload(a)
        snap = self.save(lib)
        lib.upload(a, MP3_B, "Remix.mp3")
        r = _ok(lib.client.delete(f"/api/snapshots/{snap}"))
        assert r["songs_deleted"] == [named(MP3, "mp3")]
        assert lib.songs() == [named(MP3_B, "mp3")]

    def test_a_restored_song_that_moved_is_found_by_its_hash(self, lib):
        a = lib.make("Opening")
        old = f"cue_list_{a}.song.mp3"
        (lib.app.CUE_AUDIO_DIR / old).write_bytes(MP3)
        data, cl = lib.app._find_cue_list(a)
        cl.update(audio_stored=old, audio_file="Intro.mp3")
        lib.app._save_cue_lists(data)
        snap = self.save(lib)
        (lib.app.CUE_AUDIO_DIR / old).unlink()
        (lib.app.CUE_AUDIO_DIR / named(MP3, "mp3")).write_bytes(MP3)      # brought in another way
        r = _ok(lib.client.post(f"/api/snapshots/{snap}/restore", json={"confirm": True}))
        assert r["songs"] == [] and lib.stored(a) == named(MP3, "mp3")


class TestDelete:
    def test_refused_while_a_timeline_uses_it(self, lib):
        a = lib.make("Opening")
        lib.upload(a)
        r = _ok(lib.client.delete(f"/api/songs/{named(MP3, 'mp3')}"), 409)
        assert "“Opening” uses this song" in r["error"]
        assert lib.songs() == [named(MP3, "mp3")]

    def test_a_kept_song_needs_saying_so(self, lib):
        a = lib.make("Opening")
        lib.upload(a)
        _ok(lib.client.post("/api/snapshots", json={"name": "Dress"}))
        lib.upload(a, MP3_B, "Remix.mp3")
        song = named(MP3, "mp3")
        assert "snapshot" in _ok(lib.client.delete(f"/api/songs/{song}"), 409)["error"]
        r = _ok(lib.client.delete(f"/api/songs/{song}", json={"snapshots": True}))
        assert r["freed_bytes"] == len(MP3) and song not in lib.songs()

    @pytest.mark.parametrize("name", ["library.json", "..", "cue_list_1.peaks.json"])
    def test_only_songs(self, lib, name):
        (lib.app.CUE_AUDIO_DIR / "library.json").write_text("{}")
        assert lib.client.delete(f"/api/songs/{name}").status_code in (404, 405)
        assert (lib.app.CUE_AUDIO_DIR / "library.json").exists()

    def test_prune_deletes_unused_and_on_request_kept(self, lib):
        a = lib.make("Opening")
        lib.upload(a)
        _ok(lib.client.post("/api/snapshots", json={"name": "Dress"}))
        lib.upload(a, MP3_B, "Remix.mp3")                          # MP3 is kept now
        stray = named(b"ID3" + bytes(10), "mp3")
        (lib.app.CUE_AUDIO_DIR / stray).write_bytes(b"ID3" + bytes(10))
        disk = _ok(lib.client.get("/api/songs"))["disk"]
        assert disk["unused_count"] == 1 and disk["kept_bytes"] == len(MP3)
        assert _ok(lib.client.post("/api/songs/prune", json={}))["deleted"] == [stray]
        assert _ok(lib.client.post("/api/songs/prune", json={"kept": True}))["deleted"] == [named(MP3, "mp3")]
        assert lib.songs() == [named(MP3_B, "mp3")]


class TestMusicFolder:
    def setup_folder(self, lib, tmp_path):
        music = lib.media / "usb"
        (music / "Album").mkdir(parents=True)
        (music / "Album" / "track.mp3").write_bytes(MP3)
        (music / "notes.txt").write_text("x")
        (music / "fake.mp3").write_text("<html>")
        (tmp_path / "secret.mp3").write_bytes(MP3)
        _ok(lib.client.put("/api/songs/music_folder", json={"path": str(music)}))
        return music

    def test_set_only_under_allowed_roots(self, lib, tmp_path):
        r = _ok(lib.client.put("/api/songs/music_folder", json={"path": str(tmp_path)}), 400)
        assert "under one of" in r["error"]
        _ok(lib.client.put("/api/songs/music_folder", json={"path": "relative"}), 400)
        assert _ok(lib.client.get("/api/songs"))["music_folder"]["path"] is None
        assert lib.client.get("/api/songs/music_folder").status_code == 404

    def test_browse(self, lib, tmp_path):
        self.setup_folder(lib, tmp_path)
        top = _ok(lib.client.get("/api/songs/music_folder"))
        assert [e["name"] for e in top["entries"]] == ["Album", "fake.mp3"] and top["parent"] is None
        album = _ok(lib.client.get("/api/songs/music_folder?path=Album"))
        assert album["entries"] == [{"name": "track.mp3", "dir": False, "bytes": len(MP3)}]
        assert album["parent"] == ""

    @pytest.mark.parametrize("rel", ["..", "../secret.mp3", "/etc", "Album/../../secret.mp3", ".x"])
    def test_cannot_leave_the_folder(self, lib, tmp_path, rel):
        self.setup_folder(lib, tmp_path)
        assert lib.client.get("/api/songs/music_folder", query_string={"path": rel}).status_code == 404
        assert lib.client.post("/api/songs/music_folder/import", json={"path": rel}).status_code == 404

    def test_import_copies_and_attaches(self, lib, tmp_path):
        self.setup_folder(lib, tmp_path)
        a = lib.make("Opening")
        r = _ok(lib.client.post("/api/songs/music_folder/import", json={"path": "Album/track.mp3", "cue_list": a}))
        assert r["song"] == named(MP3, "mp3") and r["needs_waveform"] is True
        assert lib.stored(a) == named(MP3, "mp3") and r["audio"]["name"] == "track.mp3"
        _ok(lib.client.delete(f"/api/cue_lists/{a}/waveform"))
        row = lib.library()[named(MP3, "mp3")]                    # added on purpose: it stays
        assert row["state"] == "unused" and row["keep"] and row["title"] == "track.mp3"

    def test_import_checks_content_and_size(self, lib, tmp_path, monkeypatch):
        self.setup_folder(lib, tmp_path)
        _ok(lib.client.post("/api/songs/music_folder/import", json={"path": "fake.mp3"}), 415)
        _ok(lib.client.post("/api/songs/music_folder/import", json={"path": "notes.txt"}), 404)
        monkeypatch.setattr(lib.app, "CUE_AUDIO_MAX_BYTES", 10)
        _ok(lib.client.post("/api/songs/music_folder/import", json={"path": "Album/track.mp3"}), 413)
        assert lib.songs() == []
        assert not list(lib.app.CUE_AUDIO_DIR.glob(".import-*"))


class TestExport:
    def test_export_then_import_on_another_device(self, lib):
        a = lib.make("Opening")
        lib.upload(a)
        snap = _ok(lib.client.post("/api/snapshots", json={"name": "Tour"}))["snapshot"]["file"]
        r = lib.client.get(f"/api/snapshots/{snap}/export")
        assert r.status_code == 200 and "with-songs" in r.headers["Content-Disposition"]
        bundle = r.get_data()
        with zipfile.ZipFile(io.BytesIO(bundle)) as zf:
            sha = hashlib.sha256(MP3).hexdigest()
            assert sorted(zf.namelist()) == ["bundle.json", "snapshot.zip", f"songs/{sha}.mp3"]
            assert zf.read(f"songs/{sha}.mp3") == MP3
            assert json.loads(zf.read("bundle.json"))["missing"] == []

        # "Another device": no snapshot, no song.
        (lib.app.SNAPSHOT_DIR / snap).unlink()
        (lib.app.CUE_AUDIO_DIR / named(MP3, "mp3")).unlink()
        r = _ok(lib.client.post("/api/snapshots/import", data=bundle,
                                headers={"Content-Type": "application/zip"}))
        assert r["songs"] == 1 and r["songs_missing"] == 0 and r["snapshot"]["file"] == snap
        assert lib.songs() == [named(MP3, "mp3")]
        assert lib.library()[named(MP3, "mp3")]["title"] == "Intro.mp3"
        r = _ok(lib.client.post(f"/api/snapshots/{snap}/restore", json={"confirm": True}))
        assert r["songs"] == []
        assert lib.client.get(f"/api/cue_lists/{a}/audio").data == MP3

    def test_import_refuses_a_song_that_isnt_what_its_name_says(self, lib):
        a = lib.make("Opening")
        lib.upload(a)
        snap = _ok(lib.client.post("/api/snapshots", json={"name": "Tour"}))["snapshot"]["file"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("snapshot.zip", (lib.app.SNAPSHOT_DIR / snap).read_bytes())
            zf.writestr(f"songs/{'f' * 64}.mp3", MP3)
        (lib.app.SNAPSHOT_DIR / snap).unlink()
        r = _ok(lib.client.post("/api/snapshots/import", data=buf.getvalue()), 400)
        assert "checksum" in r["error"]
        assert not (lib.app.SNAPSHOT_DIR / snap).exists()
        assert not list(lib.app.CUE_AUDIO_DIR.glob(".*import-*"))

    @pytest.mark.parametrize("members", [{"evil.sh": b"x"}, {"snapshot.zip": b"not a zip"}])
    def test_import_refuses_other_zips(self, lib, members):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, content in members.items():
                zf.writestr(name, content)
        _ok(lib.client.post("/api/snapshots/import", data=buf.getvalue()), 400)
        _ok(lib.client.post("/api/snapshots/import", data=b"plain bytes"), 400)


class TestPreshowLine:
    def test_missing_song(self, lib):
        a = lib.make("Opening")
        lib.upload(a)
        assert lib.app._song_check(None)["status"] == "ok"
        (lib.app.CUE_AUDIO_DIR / named(MP3, "mp3")).unlink()
        line = lib.app._song_check(None)
        assert line["status"] == "warn" and "“Opening” isn't on this device" in line["detail"]

    def test_no_line_without_songs(self, lib):
        lib.make("Opening")
        assert lib.app._song_check(None) is None
