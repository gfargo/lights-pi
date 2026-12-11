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
