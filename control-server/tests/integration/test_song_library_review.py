"""Review probes for PR #512 (each failed on c070601): songs held while a
timeline is switched to them, free space on a show import, and an export
whose song went meanwhile."""
# ruff: noqa: F811  (the lib fixture is imported, then named as an argument)
import hashlib
import io
import zipfile

from tests.integration.test_song_library_routes import MP3, MP3_B, _ok, lib, named  # noqa: F401


def test_a_song_deleted_while_it_is_being_picked_leaves_no_dangling_timeline(lib, monkeypatch):
    """POST /audio/library holds the song while it decodes, so a DELETE (or
    a prune) that runs meanwhile leaves it alone, and the pick never saves a
    timeline naming a missing song."""
    (lib.media / "track.mp3").write_bytes(MP3)
    _ok(lib.client.put("/api/songs/music_folder", json={"path": str(lib.media)}))
    song = _ok(lib.client.post("/api/songs/music_folder/import", json={"path": "track.mp3"}))["song"]
    b = lib.make("Encore")
    meanwhile = {}

    def decode_while_someone_deletes(path, title):
        # Another request runs while the Pi decodes (tpool / ffmpeg yields
        # the hub). Called inline in its own request context: a second
        # thread on the test client breaks the client's context teardown.
        with lib.app.app.test_request_context(f"/api/songs/{song}", method="DELETE", json={"snapshots": True}):
            meanwhile["delete"] = lib.app.app.make_response(lib.app.delete_song(song)).status_code
        with lib.app.app.test_request_context("/api/songs/prune", method="POST", json={"kept": True}):
            meanwhile["pruned"] = lib.app.prune_songs().get_json()["deleted"]
        clean, err = lib.app._validate_waveform(
            {"audio_file": title, "resolution_ms": 50, "audio_duration_ms": 100, "peaks": [[0.5, 0.2]] * 2})
        assert err is None
        return clean

    monkeypatch.setattr(lib.app, "_decode_stored_song", decode_while_someone_deletes)
    r = lib.client.post(f"/api/cue_lists/{b}/audio/library", json={"song": song, "decode": True})
    assert meanwhile == {"delete": 409, "pruned": []}
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert (lib.app.CUE_AUDIO_DIR / lib.stored(b)).is_file()
    assert not lib.app._songs_in_flight                         # every hold let go


def test_holds_are_counted(lib):
    """Two requests holding one name: it stays held until both let go."""
    app = lib.app
    app._hold_song("song_x.mp3")
    app._hold_song("song_x.mp3")
    app._unhold_song("song_x.mp3")
    assert app._songs_in_flight.get("song_x.mp3") == 1
    app._unhold_song("song_x.mp3")
    app._unhold_song("song_x.mp3")                              # one too many: no effect
    assert "song_x.mp3" not in app._songs_in_flight


def _bundle_from_snapshot(snapshot_bytes, songs):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("snapshot.zip", snapshot_bytes)
        for content in songs:
            zf.writestr(f"songs/{hashlib.sha256(content).hexdigest()}.mp3", content)
    return buf.getvalue()


def test_import_checks_free_space_against_the_songs_not_the_compressed_upload(lib, monkeypatch):
    """The free-space check counts the upload's length twice; deflated songs
    inside expand far past that, each up to CUE_AUDIO_MAX_MB, with no check."""
    a = lib.make("Opening")
    lib.upload(a)
    snap = _ok(lib.client.post("/api/snapshots", json={"name": "Tour"}))["snapshot"]["file"]
    snapshot_bytes = (lib.app.SNAPSHOT_DIR / snap).read_bytes()
    (lib.app.SNAPSHOT_DIR / snap).unlink()
    songs = [b"ID3\x04\x00" + bytes([i]) + bytes(4 * 1024 * 1024) for i in range(10)]   # 40 MB of songs
    bundle = _bundle_from_snapshot(snapshot_bytes, songs)
    assert len(bundle) < 1024 * 1024        # well under 1 MB on the wire

    import collections
    Usage = collections.namedtuple("Usage", "total used free")
    real = lib.app.shutil.disk_usage
    free = lib.app.CUE_AUDIO_MIN_FREE_BYTES + 3 * len(bundle) + 8 * 1024 * 1024   # room for ~8 MB more
    monkeypatch.setattr(lib.app.shutil, "disk_usage",
                        lambda p: Usage(real(p).total, 0, free))
    r = lib.client.post("/api/snapshots/import", data=bundle)
    written = sum(p.stat().st_size for p in lib.app.CUE_AUDIO_DIR.iterdir() if p.name.startswith("song_"))
    assert r.status_code == 507 or written <= 8 * 1024 * 1024, \
        f"import {r.status_code}: wrote {written >> 20} MB of songs with ~8 MB free above the reserve"


def test_import_stops_when_the_card_fills_while_it_writes(lib, monkeypatch):
    """A zip's declared sizes can be wrong: the room left is watched while
    each song is written too."""
    a = lib.make("Opening")
    lib.upload(a)
    snap = _ok(lib.client.post("/api/snapshots", json={"name": "Tour"}))["snapshot"]["file"]
    snapshot_bytes = (lib.app.SNAPSHOT_DIR / snap).read_bytes()
    (lib.app.SNAPSHOT_DIR / snap).unlink()
    bundle = _bundle_from_snapshot(snapshot_bytes, [b"ID3\x04\x00" + bytes(2 * 1024 * 1024)])

    import collections
    Usage = collections.namedtuple("Usage", "total used free")
    calls = []

    def usage(path):
        calls.append(path)      # the upload's and the songs' checks pass; then the card is full
        return Usage(1 << 40, 0, (1 << 40) if len(calls) <= 2 else lib.app.CUE_AUDIO_MIN_FREE_BYTES)

    monkeypatch.setattr(lib.app.shutil, "disk_usage", usage)
    monkeypatch.setattr(lib.app, "_FREE_CHECK_EVERY_BYTES", 64 * 1024)
    r = lib.client.post("/api/snapshots/import", data=bundle)
    assert r.status_code == 507, r.get_data(as_text=True)[:300]
    assert not [p for p in lib.app.CUE_AUDIO_DIR.iterdir() if p.name.startswith(("song_", ".import-", ".show-import-"))
                and p.name != named(MP3, "mp3")]
    assert not (lib.app.SNAPSHOT_DIR / snap).exists()


def test_an_export_whose_song_went_meanwhile_still_imports(lib):
    """export_snapshot_with_songs catches OSError per song 'so the rest still
    goes', but zf.open(member) has already written the member: the bundle
    then holds an empty songs/<sha>.mp3 and the whole import is refused."""
    a, b = lib.make("Opening"), lib.make("Encore")
    lib.upload(a)
    lib.upload(b, MP3_B, "Other.mp3")
    snap = _ok(lib.client.post("/api/snapshots", json={"name": "Tour"}))["snapshot"]["file"]
    r = lib.client.get(f"/api/snapshots/{snap}/export", buffered=False)
    gone = sorted([named(MP3, "mp3"), named(MP3_B, "mp3")])[-1]     # streamed last
    it = iter(r.response)
    chunks = [next(it)]                       # manifest + snapshot written; songs not yet
    (lib.app.CUE_AUDIO_DIR / gone).unlink()   # e.g. deleted from the library meanwhile
    chunks.extend(it)
    bundle = b"".join(chunks)

    (lib.app.SNAPSHOT_DIR / snap).unlink()
    for p in lib.app.CUE_AUDIO_DIR.glob("song_*"):
        p.unlink()
    r = lib.client.post("/api/snapshots/import", data=bundle)
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
