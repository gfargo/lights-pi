"""song_library: names, who uses a song, what may be deleted, the music
folder's path rules and an exported show's members (#489)."""
import os

import pytest
import song_library as sl

A = "a" * 64
B = "b" * 64


class TestNames:
    @pytest.mark.parametrize("name,ok", [
        (f"song_{A}.mp3", True), ("cue_list_3.song.wav", True), (f"song_{A}.exe", False),
        ("song_abc.mp3", False), (f"../song_{A}.mp3", False), ("cue_list_x.song.mp3", False),
        ("library.json", False), ("cue_list_3.peaks.json", False), (None, False), (f"song_{A.upper()}.mp3", False),
    ])
    def test_stored_names(self, name, ok):
        assert sl.is_stored_name(name) is ok

    def test_content_names_carry_their_hash(self):
        assert sl.name_sha(sl.stored_name(A, "flac")) == A
        assert sl.name_sha("cue_list_3.song.wav") is None
        assert sl.name_ext("cue_list_3.song.wav") == "wav"

    @pytest.mark.parametrize("sha,ext", [("abc", "mp3"), (A, "exe"), ("", "mp3")])
    def test_bad_store_names_are_refused(self, sha, ext):
        with pytest.raises(ValueError):
            sl.stored_name(sha, ext)


def lists():
    return [{"id": 1, "name": "Opening", "audio_stored": f"song_{A}.mp3", "audio_file": "Intro.mp3"},
            {"id": 2, "name": "Encore", "audio_stored": f"song_{A}.mp3", "audio_file": "Intro (encore).mp3"},
            {"id": 3, "name": "Silent"}]


FILES = [{"file": f"song_{A}.mp3", "bytes": 100, "sha256": A},
         {"file": f"song_{B}.wav", "bytes": 50, "sha256": B},
         {"file": "cue_list_9.song.ogg", "bytes": 7, "sha256": "c" * 64}]
SNAPS = [{"name": "Opening night", "songs": {"9": {"file": f"song_{B}.wav", "sha256": B}}},
         {"name": "Dress", "songs": {"1": {"sha256": B}, "2": {"sha256": "not a hash"}}}]


class TestLibrary:
    def test_rows_say_who_uses_each_song(self):
        rows = {r["file"]: r for r in sl.library(FILES, lists(), SNAPS, {}, {"1": 183000})}
        shared = rows[f"song_{A}.mp3"]
        assert shared["state"] == "in_use" and shared["title"] == "Intro.mp3"
        assert [t["id"] for t in shared["timelines"]] == [1, 2]
        assert shared["duration_ms"] == 183000 and shared["format"] == "mp3"
        kept = rows[f"song_{B}.wav"]
        assert kept["state"] == "kept" and kept["snapshots"] == ["Opening night", "Dress"]
        assert rows["cue_list_9.song.ogg"]["state"] == "unused"
        assert rows["cue_list_9.song.ogg"]["title"] == "cue_list_9.song.ogg"

    def test_the_library_remembers_titles_and_lengths(self):
        meta = {f"song_{B}.wav": {"title": "Rain", "duration_ms": 9000, "keep": True}}
        row = next(r for r in sl.library(FILES, [], [], meta, {}) if r["file"] == f"song_{B}.wav")
        assert (row["title"], row["duration_ms"], row["keep"]) == ("Rain", 9000, True)

    def test_sorted_by_title(self):
        rows = sl.library(FILES, lists(), [], {f"song_{B}.wav": {"title": "aardvark"}}, {})
        assert [r["title"] for r in rows] == ["aardvark", "cue_list_9.song.ogg", "Intro.mp3"]

    def test_disk_use(self):
        rows = sl.library(FILES, lists(), SNAPS, {}, {})
        assert sl.disk_use(rows, 1000, 5000) == {
            "songs_bytes": 157, "in_use_bytes": 100, "kept_bytes": 50, "unused_bytes": 7,
            "unused_count": 1, "free_bytes": 1000, "total_bytes": 5000}


class TestReleasable:
    def sha(self, name):
        return {f"song_{A}.mp3": A, f"song_{B}.wav": B, "cue_list_9.song.ogg": "c" * 64}.get(name)

    def test_only_what_nothing_uses(self):
        names = [f"song_{A}.mp3", f"song_{B}.wav", "cue_list_9.song.ogg", "library.json", None]
        assert sl.releasable(names, lists(), {B}, {}, set(), self.sha) == ["cue_list_9.song.ogg"]

    def test_kept_on_purpose_or_being_written_stays(self):
        names = ["cue_list_9.song.ogg", f"song_{B}.wav"]
        assert sl.releasable(names, [], set(), {"cue_list_9.song.ogg": {"keep": True}}, {f"song_{B}.wav"},
                             self.sha) == []

    def test_unreadable_stays(self):
        assert sl.releasable(["cue_list_9.song.ogg"], [], set(), {}, set(), lambda n: None) == []

    def test_snapshot_hashes_ignore_junk(self):
        assert sl.snapshot_hashes(SNAPS) == {B: ["Opening night", "Dress"]}


class TestDeleteRefusal:
    def test_a_timeline_blocks_it(self):
        row = {"timelines": [{"id": 1, "name": "Opening"}], "snapshots": []}
        assert "“Opening” uses this song" in sl.delete_refusal(row, True)

    def test_a_snapshot_blocks_it_until_confirmed(self):
        row = {"timelines": [], "snapshots": ["Dress"]}
        assert "1 saved snapshot recorded" in sl.delete_refusal(row, False)
        assert sl.delete_refusal(row, True) is None


class TestRelinks:
    def test_missing_or_different_songs_come_back_when_stored(self):
        cls = [{"id": 1, "audio_stored": "cue_list_1.song.mp3"}, {"id": 2, "audio_stored": f"song_{A}.mp3"},
               {"id": 3, "audio_stored": "x"}, {"id": 4}]
        recorded = {"1": {"sha256": B}, "2": {"sha256": A}, "3": {"sha256": "d" * 64}}
        on_disk = {"2": {"sha256": A}}
        assert sl.relinks(cls, recorded, on_disk, {B: f"song_{B}.wav", A: f"song_{A}.mp3"}) == {"1": f"song_{B}.wav"}

    def test_without_a_record_nothing_moves(self):
        assert sl.relinks([{"id": 1, "audio_stored": "x"}], None, {}, {A: "y"}) == {}


class TestSongLine:
    def test_none_without_stored_songs(self):
        assert sl.song_line([{"id": 1}], {}, None, None) is None

    def test_all_there(self):
        line = sl.song_line(lists(), {"1": {"sha256": A}, "2": {"sha256": A}}, {"1": {"sha256": A}}, "Dress")
        assert line == {"status": "ok", "detail": "2 timelines have their song, as saved in “Dress”"}

    def test_missing_and_different(self):
        line = sl.song_line(lists(), {"2": {"sha256": B}}, {"2": {"sha256": A}}, "Dress")
        assert line["status"] == "warn"
        assert line["detail"] == ("The song for “Opening” isn't on this device; "
                                  "“Encore” has a different song than the one in snapshot “Dress”.")


class TestMusicFolder:
    @pytest.mark.parametrize("rel", ["../x", "a/../../x", "/etc/passwd", "~/x", "a\\b", "a\x00b", ".hidden",
                                     "a/.git/x", 5])
    def test_paths_that_could_leave_are_refused(self, rel):
        assert sl.clean_relative(rel) is None

    @pytest.mark.parametrize("rel,parts", [("", ()), (None, ()), ("Album/", ("Album",)), ("./a//b.mp3", ("a", "b.mp3"))])
    def test_clean_paths(self, rel, parts):
        assert sl.clean_relative(rel).parts == parts

    def test_symlinks_out_of_the_folder_are_refused(self, tmp_path):
        root, outside = tmp_path / "music", tmp_path / "secret"
        root.mkdir()
        outside.mkdir()
        (outside / "x.mp3").write_bytes(b"x")
        (root / "in.mp3").write_bytes(b"x")
        os.symlink(outside, root / "escape")
        os.symlink(outside / "x.mp3", root / "link.mp3")
        assert sl.resolve_in(root, "in.mp3") == (root / "in.mp3").resolve()
        assert sl.resolve_in(root, "escape/x.mp3") is None
        assert sl.resolve_in(root, "link.mp3") is None
        assert sl.resolve_in(root, "missing.mp3") is None
        assert sl.resolve_in(root, "") == root.resolve()

    def test_the_folder_must_be_under_an_allowed_root(self, tmp_path):
        (tmp_path / "ok" / "music").mkdir(parents=True)
        (tmp_path / "file.mp3").write_bytes(b"")
        roots = (tmp_path / "ok",)
        assert sl.folder_allowed(tmp_path / "ok" / "music", roots)
        assert not sl.folder_allowed(tmp_path, roots)
        assert not sl.folder_allowed(tmp_path / "file.mp3", (tmp_path,))
        assert not sl.folder_allowed(tmp_path / "nope", (tmp_path,))
        assert not sl.folder_allowed("relative/music", (tmp_path,))

    def test_listing_shows_folders_then_songs(self):
        out = sl.listing([{"name": "b.MP3", "dir": False, "bytes": 3}, {"name": "notes.txt", "dir": False},
                          {"name": "Album", "dir": True}, {"name": ".Trash", "dir": True},
                          {"name": "._a.mp3", "dir": False}, {"name": "a.opus", "dir": False, "bytes": 1}])
        assert out == {"entries": [{"name": "Album", "dir": True}, {"name": "a.opus", "dir": False, "bytes": 1},
                                   {"name": "b.MP3", "dir": False, "bytes": 3}], "truncated": False}

    def test_listing_is_capped(self):
        out = sl.listing([{"name": f"{i}.mp3", "dir": False} for i in range(5)], max_entries=3)
        assert len(out["entries"]) == 3 and out["truncated"]


class TestBundle:
    def test_members(self):
        assert sl.bundle_song(sl.bundle_song_member(A, "mp3")) == (A, "mp3")
        assert sl.bundle_song(f"songs/{A}.exe") is None
        assert sl.bundle_song(f"songs/../{A}.mp3") is None

    @pytest.mark.parametrize("names,error", [
        (["snapshot.zip", "bundle.json", f"songs/{A}.mp3"], None),
        (["snapshot.zip", "songs/"], None),
        (["bundle.json"], "no snapshot.zip"),
        (["snapshot.zip", "../evil"], "Unexpected file"),
        (["snapshot.zip", f"songs/{A}.mp3", f"songs/{A}.mp3"], "twice"),
    ])
    def test_errors(self, names, error):
        got = sl.bundle_error(names)
        assert (got is None) if error is None else (error in got)
