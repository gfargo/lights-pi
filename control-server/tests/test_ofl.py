"""ofl.py: Open Fixture Library search and export, on recorded replies."""
import json
from pathlib import Path

import ofl
import pytest
import qxf
import requests

RECORDED = Path(__file__).parent / "fixtures" / "ofl"
SEARCH_REPLY = (RECORDED / "search-slimpar-pro.json").read_bytes()
EXPORT = (RECORDED / "chauvet-dj-slimpar-pro-w.qxf").read_bytes()


class FakeSend:
    """Stands in for the HTTP request: records it, answers (status, body)."""

    def __init__(self, status=200, body=b"", error=None):
        self.status, self.body, self.error, self.calls = status, body, error, []

    def __call__(self, method, url, limit, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.error:
            raise ofl.failure_message(self.error)
        return self.status, self.body


def test_search_sends_the_documented_body_and_parses_the_reply():
    send = FakeSend(body=SEARCH_REPLY)
    found = ofl.search("  slimpar   pro ", send=send)
    method, url, kwargs = send.calls[0]
    assert (method, url) == ("POST", "https://open-fixture-library.org/api/v1/get-search-results")
    assert kwargs["json"] == {"searchQuery": "slimpar pro", "manufacturersQuery": [], "categoriesQuery": []}
    assert [f["key"] for f in found] == ["chauvet-dj/slimpar-pro-h-usb", "chauvet-dj/slimpar-pro-qz12",
                                         "chauvet-dj/slimpar-pro-rgba", "chauvet-dj/slimpar-pro-w"]
    assert found[-1] == {"key": "chauvet-dj/slimpar-pro-w", "name": "Chauvet DJ SlimPAR Pro W",
                         "manufacturer_key": "chauvet-dj",
                         "url": "https://open-fixture-library.org/chauvet-dj/slimpar-pro-w"}


def test_parse_search_skips_what_it_cannot_use_and_caps_the_list():
    reply = [{"key": "a/b", "name": " A  B "}, {"key": "../etc/passwd"}, {"key": "UPPER/case"},
             "junk", {"name": "no key"}, {"key": "c/d"}, {"key": "e/f", "name": 3}]
    assert [(f["key"], f["name"]) for f in ofl.parse_search(reply)] == [("a/b", "A B"), ("c/d", "c/d"), ("e/f", "e/f")]
    assert len(ofl.parse_search([{"key": f"m/f{n}"} for n in range(80)])) == ofl.MAX_RESULTS
    assert ofl.parse_search([]) == []
    with pytest.raises(ofl.OflError):
        ofl.parse_search({"error": "nope"})


@pytest.mark.parametrize("status,body,expected", [
    (400, b'{"error": "bad"}', "HTTP 400"),
    (200, b"<html>", "doesn't understand"),
    (200, b'{"not": "a list"}', "doesn't understand"),
])
def test_search_failures(status, body, expected):
    with pytest.raises(ofl.OflError) as caught:
        ofl.search("slimpar", send=FakeSend(status, body))
    assert expected in str(caught.value) and caught.value.status == 502


@pytest.mark.parametrize("query", ["", " ", "a", None])
def test_a_short_query_is_refused_without_a_request(query):
    send = FakeSend(body=b"[]")
    with pytest.raises(ofl.OflError) as caught:
        ofl.search(query, send=send)
    assert caught.value.status == 400 and send.calls == []


def test_a_long_query_is_cut():
    assert len(ofl.search_body("x" * 500)["searchQuery"]) == ofl.MAX_QUERY


def test_download_fetches_the_qlc_export():
    send = FakeSend(body=EXPORT)
    data = ofl.download("chauvet-dj/slimpar-pro-w", send=send)
    assert send.calls[0][:2] == ("GET", "https://open-fixture-library.org/chauvet-dj/slimpar-pro-w.qlcplus_4.12.2")
    profile = qxf.normalize(qxf.parse(data))
    assert (profile["manufacturer"], profile["model"]) == ("Chauvet DJ", "SlimPAR Pro W")


@pytest.mark.parametrize("key", [None, "", "slimpar", "a/b/c", "../x/y", "a/b?c=d", "A/B", "a/b.qxf",
                                 "https://evil.example/a", 7])
def test_download_refuses_a_key_that_isnt_one(key):
    send = FakeSend(body=EXPORT)
    with pytest.raises(ofl.OflError) as caught:
        ofl.download(key, send=send)
    assert caught.value.status == 400 and send.calls == []


@pytest.mark.parametrize("status,expected_status", [(404, 404), (500, 502), (301, 502)])
def test_download_failures(status, expected_status):
    with pytest.raises(ofl.OflError) as caught:
        ofl.download("a/b", send=FakeSend(status, b"<html>"))
    assert caught.value.status == expected_status


@pytest.mark.parametrize("error,status,expected", [
    (requests.ConnectionError("no route"), 502, "internet connection"),
    (requests.ConnectTimeout("slow"), 504, "didn't answer in time"),
    (requests.ReadTimeout("slow"), 504, "didn't answer in time"),
    (requests.TooManyRedirects("loop"), 502, "failed"),
])
def test_failure_messages(error, status, expected):
    failure = ofl.failure_message(error)
    assert failure.status == status and expected in str(failure)


class FakeResponse:
    def __init__(self, status, chunks):
        self.status_code, self.chunks = status, chunks

    def iter_content(self, size):
        yield from self.chunks

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_send_uses_a_generic_agent_short_timeouts_and_no_redirects(monkeypatch):
    seen = {}

    def request(method, url, **kwargs):
        seen.update(kwargs, method=method, url=url)
        return FakeResponse(200, [SEARCH_REPLY])

    monkeypatch.setattr(requests, "request", request)
    assert ofl.search("slimpar pro")[0]["key"] == "chauvet-dj/slimpar-pro-h-usb"
    assert seen["headers"]["User-Agent"] == "lights-pi"
    assert seen["timeout"] == ofl.TIMEOUT and seen["allow_redirects"] is False
    assert json.loads(json.dumps(seen["json"]))["searchQuery"] == "slimpar pro"


def test_send_offline_is_a_clear_error(monkeypatch):
    def request(method, url, **kwargs):
        raise requests.ConnectionError("Name or service not known")

    monkeypatch.setattr(requests, "request", request)
    with pytest.raises(ofl.OflError) as caught:
        ofl.download("a/b")
    assert caught.value.status == 502 and "Couldn't reach the Open Fixture Library" in str(caught.value)


def test_send_stops_reading_an_oversized_reply(monkeypatch):
    monkeypatch.setattr(requests, "request",
                        lambda method, url, **kwargs: FakeResponse(200, [b"x" * 600_000, b"x" * 600_000]))
    with pytest.raises(ofl.OflError) as caught:
        ofl.download("a/b")
    assert "more than expected" in str(caught.value)


def test_a_reply_that_trickles_in_is_cut_off():
    """The read timeout covers one read; a byte every few seconds could keep
    a request going for hours. The whole reply gets TOTAL_S."""
    def endless():
        while True:
            yield b"x"

    now = iter(range(0, 10_000, 5))      # five seconds pass per chunk
    with pytest.raises(ofl.OflError) as e:
        ofl._read(FakeResponse(200, endless()), ofl.MAX_EXPORT_BYTES, clock=lambda: next(now))
    assert e.value.status == 504


def test_an_endless_reply_stops_at_the_size_cap():
    def endless():
        while True:
            yield b"x" * 65536

    with pytest.raises(ofl.OflError) as e:
        ofl._read(FakeResponse(200, endless()), ofl.MAX_EXPORT_BYTES)
    assert e.value.status == 502 and "more than expected" in str(e.value)


def test_a_timeout_part_way_through_says_so():
    def broken():
        yield b"<Fixture"
        raise requests.ConnectionError("Read timed out.")

    with pytest.raises(ofl.OflError) as e:
        ofl._read(FakeResponse(200, broken()), ofl.MAX_EXPORT_BYTES)
    assert e.value.status == 504 and "part-way" in str(e.value)


def test_a_stalled_green_read_is_cut_off_by_the_deadline(monkeypatch):
    """Under eventlet a recv() that never returns has no chunk for the clock
    check to run on; the eventlet timeout interrupts it."""
    eventlet = pytest.importorskip("eventlet")
    from eventlet import patcher

    monkeypatch.setattr(patcher, "is_monkey_patched", lambda name: True)
    monkeypatch.setattr(ofl, "TOTAL_S", 0.1)

    def stalled():
        yield b"<Fixture"
        eventlet.sleep(5)
        yield b"never"

    with pytest.raises(ofl.OflError) as e:
        ofl._read(FakeResponse(200, stalled()), ofl.MAX_EXPORT_BYTES)
    assert e.value.status == 504 and "in time" in str(e.value)


def test_a_declared_length_over_the_cap_is_refused_before_reading():
    resp = FakeResponse(200, [b"x"])
    resp.headers = {"Content-Length": str(ofl.MAX_EXPORT_BYTES + 1)}
    with pytest.raises(ofl.OflError) as e:
        ofl._read(resp, ofl.MAX_EXPORT_BYTES)
    assert e.value.status == 502
