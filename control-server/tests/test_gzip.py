"""Gzip hook: the pure decision helpers plus one round trip through Flask."""
import gzip
import os

os.environ.setdefault("MOCK_DMX", "1")

import app as app_module  # noqa: E402
from app import _accepts_gzip, _should_gzip  # noqa: E402


def test_accepts_gzip_variants():
    assert _accepts_gzip("gzip, deflate, br")
    assert _accepts_gzip("br;q=1.0, gzip;q=0.8")
    assert _accepts_gzip("*")
    assert not _accepts_gzip("gzip;q=0")
    assert not _accepts_gzip("br, deflate")
    assert not _accepts_gzip(None)


def test_should_gzip_rules():
    assert _should_gzip(200, "text/html", None, False, 5000)
    assert _should_gzip(200, "application/json", None, False, 2048)
    assert not _should_gzip(200, "text/html", None, False, 100)          # too small
    assert not _should_gzip(200, "text/event-stream", None, True, None)  # SSE
    assert not _should_gzip(200, "font/woff2", None, False, 50000)       # binary
    assert not _should_gzip(200, "text/html", "gzip", False, 5000)       # already encoded
    assert not _should_gzip(304, "text/html", None, False, 5000)
    assert not _should_gzip(200, "text/html", None, True, 5000)          # streamed


def test_index_is_gzipped_when_asked():
    client = app_module.app.test_client()
    plain = client.get("/")
    zipped = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert "Content-Encoding" not in plain.headers
    assert zipped.headers["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in zipped.headers.get("Vary", "")
    assert gzip.decompress(zipped.data) == plain.data
    assert len(zipped.data) < len(plain.data) / 3


def test_index_revalidates_with_an_etag():
    client = app_module.app.test_client()
    first = client.get("/", headers={"Accept-Encoding": "gzip"})
    etag = first.headers["ETag"]
    assert first.headers["Cache-Control"] == "no-cache"
    again = client.get("/", headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
    assert (again.status_code, again.data, again.headers["ETag"]) == (304, b"", etag)
    # The plain and gzipped copies are different representations.
    plain = client.get("/", headers={"If-None-Match": etag})
    assert plain.status_code == 200 and plain.headers["ETag"] != etag


def test_index_is_compressed_once(monkeypatch):
    client = app_module.app.test_client()
    client.get("/", headers={"Accept-Encoding": "gzip"})          # warm
    calls = []
    real = gzip.compress
    monkeypatch.setattr(app_module.gzip, "compress", lambda *a, **k: calls.append(1) or real(*a, **k))
    body = client.get("/", headers={"Accept-Encoding": "gzip"}).data
    assert calls == [] and gzip.decompress(body).startswith(b"<!")


def test_page_etag_follows_the_content():
    assert app_module._page_etag(b"a", True) != app_module._page_etag(b"b", True)
    assert app_module._page_etag(b"a", True) == app_module._page_etag(b"a", True)


def test_pages_are_ready_before_the_first_visitor(monkeypatch):
    """init_runtime calls _warm_pages: the templates are compiled and the
    control page compressed there, so the first GET / after a restart does
    neither on the one worker."""
    monkeypatch.setattr(app_module, "_page_gz_cache", {})
    app_module.app.jinja_env.cache.clear()
    app_module._warm_pages()
    for name in app_module.PAGE_TEMPLATES:
        assert any(key[1] == name for key in app_module.app.jinja_env.cache.keys())
    calls = []
    real = gzip.compress
    monkeypatch.setattr(app_module.gzip, "compress", lambda *a, **k: calls.append(1) or real(*a, **k))
    client = app_module.app.test_client()
    zipped = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert zipped.status_code == 200 and calls == []
    assert gzip.decompress(zipped.data) == client.get("/").data


def test_index_is_the_same_whichever_name_reached_it():
    """The footer's address is set in the browser, so every allowed name
    shares one page, one ETag and one compressed copy."""
    client = app_module.app.test_client()
    pages = [client.get("/", base_url=f"http://{host}/") for host in ("localhost", "127.0.0.1:5000", "lights.local")]
    assert all(p.status_code == 200 for p in pages)
    assert len({p.headers["ETag"] for p in pages}) == 1
    assert b'<footer id="pageHost">lights.local</footer>' in pages[0].data


def test_show_mode_is_compressed_once_and_revalidates(monkeypatch):
    client = app_module.app.test_client()
    first = client.get("/show", headers={"Accept-Encoding": "gzip"})
    assert first.headers["Content-Encoding"] == "gzip" and first.headers["Cache-Control"] == "no-cache"
    assert b"Show mode" in gzip.decompress(first.data)
    calls = []
    real = gzip.compress
    monkeypatch.setattr(app_module.gzip, "compress", lambda *a, **k: calls.append(1) or real(*a, **k))
    again = client.get("/show", headers={"Accept-Encoding": "gzip"})
    assert calls == [] and again.data == first.data
    same = client.get("/show", headers={"Accept-Encoding": "gzip", "If-None-Match": first.headers["ETag"]})
    assert same.status_code == 304
    # Its settings are read for every request: a change is a new page, not the kept one.
    monkeypatch.setattr(app_module, "_show_settings", lambda: {"waveform": False})
    changed = client.get("/show", headers={"Accept-Encoding": "gzip", "If-None-Match": first.headers["ETag"]})
    assert changed.status_code == 200 and b'data-waveform="off"' in gzip.decompress(changed.data)
