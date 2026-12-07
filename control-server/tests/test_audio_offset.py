"""'Song starts at': a timeline's song can come in later than its lights, so
there's a lead-in before the music. Stored on the cue list as
audio_offset_ms; song time is timeline time minus it.
"""
import pytest
from app import AUDIO_OFFSET_MAX_MS, _cue_list_audio_offset, _parse_audio_offset_ms


class TestParse:
    @pytest.mark.parametrize("value, ms", [(None, 0), (0, 0), (10000, 10000), (2500.4, 2500), (AUDIO_OFFSET_MAX_MS, AUDIO_OFFSET_MAX_MS),
                                           ("0:10", 10000), ("10s", 10000), ("1500ms", 1500), ("10000", 10000), (" 0:02.5 ", 2500)])
    def test_accepts(self, value, ms):
        assert _parse_audio_offset_ms(value) == (ms, None)

    @pytest.mark.parametrize("value, words", [
        (-1, "negative"), ("-5s", "negative"), (AUDIO_OFFSET_MAX_MS + 1, "at most"), ("11:00", "at most"),
        ("soon", "milliseconds"), ("", "milliseconds"), (True, "milliseconds"), (float("nan"), "milliseconds"), ([1], "milliseconds"),
    ])
    def test_refuses(self, value, words):
        ms, err = _parse_audio_offset_ms(value)
        assert ms is None and words in err


class TestStored:
    @pytest.mark.parametrize("stored, ms", [({}, 0), ({"audio_offset_ms": 4000}, 4000), ({"audio_offset_ms": -5}, 0),
                                            ({"audio_offset_ms": "x"}, 0), ({"audio_offset_ms": True}, 0)])
    def test_reads_what_is_stored(self, stored, ms):
        assert _cue_list_audio_offset(stored) == ms
