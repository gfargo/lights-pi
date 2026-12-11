"""Waveforms the Pi computes for songs attached over MCP (#224).

Pure bucketing (``waveform.Envelope`` and ``resolution_for``) plus the
stdlib WAV decoder; the ffmpeg decoder runs only where ffmpeg is installed.
The route is exercised in ``integration/test_cue_list_audio_attach.py``.
"""
import array
import math
import shutil
import wave

import pytest
import waveform
from app import WAVEFORM_MAX_BUCKETS, WAVEFORM_MIN_RESOLUTION_MS


def write_wav(path, seconds=1.0, rate=8000, channels=1, width=2, amp=0.5, freq=440):
    full = {1: 127, 2: 32767, 4: 2147483647}[width]
    frames = int(seconds * rate)
    code = {1: "B", 2: "h", 4: "i"}[width]
    data = array.array(code)
    for i in range(frames):
        v = amp * math.sin(2 * math.pi * freq * i / rate)
        for c in range(channels):
            s = int(v * full / (c + 1))
            data.append(s + 128 if width == 1 else s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        wf.writeframes(data.tobytes())
    return path


class TestResolution:
    def test_short_songs_use_the_browser_floor_of_50ms(self):
        assert waveform.resolution_for(0) == 50
        assert waveform.resolution_for(3 * 60_000) == 50
        assert waveform.resolution_for(750_000) == 50          # exactly 15,000 buckets

    def test_long_songs_step_up_in_10ms_steps(self):
        assert waveform.resolution_for(750_001) == 60
        assert waveform.resolution_for(20 * 60_000) == 80      # Shadow World track 5

    def test_always_within_the_stored_limits(self):
        for minutes in (1, 5, 12.5, 20, 45, 90, 240, 600):
            ms = int(minutes * 60_000)
            res = waveform.resolution_for(ms)
            assert res >= WAVEFORM_MIN_RESOLUTION_MS
            assert res % waveform.FINE_MS == 0
            assert math.ceil(ms / res) <= waveform.TARGET_BUCKETS <= WAVEFORM_MAX_BUCKETS


class TestEnvelope:
    def test_peak_and_rms_per_bucket(self):
        env = waveform.Envelope(rate=1000)          # 10 samples per fine bucket
        env.feed([[0.5] * 10 + [-1.0] + [0.0] * 9])
        env.finish()
        assert list(env.peaks) == [0.5, 1.0]
        assert env.buckets(10) == [[0.5, 0.5], [1.0, round(math.sqrt(1 / 10), 4)]]

    def test_merging_takes_the_max_peak_and_pooled_rms(self):
        env = waveform.Envelope(rate=1000)
        env.feed([[0.2] * 10 + [0.6] * 10])
        env.finish()
        assert env.buckets(20) == [[0.6, round(math.sqrt((0.04 + 0.36) / 2), 4)]]

    def test_channels_pool_like_the_browser(self):
        env = waveform.Envelope(rate=1000)
        env.feed([[0.8] * 10, [0.4] * 10])
        env.finish()
        assert env.buckets(10) == [[0.8, round(math.sqrt((0.64 + 0.16) / 2), 4)]]

    def test_chunking_does_not_change_the_result(self):
        samples = [math.sin(i / 7) for i in range(4410)]
        whole = waveform.Envelope(rate=44100)
        whole.feed([samples])
        whole.finish()
        pieces = waveform.Envelope(rate=44100)
        for i in range(0, len(samples), 333):
            pieces.feed([samples[i:i + 333]])
        pieces.finish()
        assert whole.buckets(50) == pieces.buckets(50)

    def test_odd_rates_do_not_drift(self):
        rate = 44100 / 5            # 88.2 samples per 10 ms
        env = waveform.Envelope(rate=rate)
        n = int(rate * 600)         # ten minutes
        env.feed([[0.1] * n])
        env.finish()
        assert len(env.peaks) == 60_000
        assert env.duration_ms == 600_000

    def test_trailing_partial_bucket_is_kept(self):
        env = waveform.Envelope(rate=1000)
        env.feed([[0.3] * 15])
        env.finish()
        assert list(env.counts) == [10, 5]

    def test_scale_maps_integers_to_unit_range(self):
        env = waveform.Envelope(rate=1000, scale=32768)
        env.feed([[16384] * 10])
        env.finish()
        assert env.buckets(10) == [[0.5, 0.5]]

    def test_silence_is_an_error(self):
        env = waveform.Envelope(rate=1000)
        env.finish()
        with pytest.raises(waveform.DecodeError):
            waveform.waveform_from_envelope(env)


class TestDecodeWav:
    @pytest.mark.parametrize("width", [1, 2, 4])
    def test_widths(self, tmp_path, width):
        out = waveform.decode_wav(write_wav(tmp_path / "s.wav", width=width, amp=0.5))
        assert out["resolution_ms"] == 50
        assert out["audio_duration_ms"] == 1000
        assert len(out["peaks"]) == 20
        peak, rms = out["peaks"][5]
        assert peak == pytest.approx(0.5, abs=0.02)
        assert rms == pytest.approx(0.5 / math.sqrt(2), abs=0.02)

    def test_stereo_44k_is_strided_and_pools_channels(self, tmp_path):
        out = waveform.decode_wav(write_wav(tmp_path / "s.wav", rate=44100, channels=2, seconds=2))
        assert out["audio_duration_ms"] == 2000
        assert len(out["peaks"]) == 40
        peak, rms = out["peaks"][10]
        assert peak == pytest.approx(0.5, abs=0.02)          # left channel; right is half
        assert rms == pytest.approx(math.sqrt((0.125 + 0.03125) / 2), abs=0.02)

    def test_pause_runs_between_chunks(self, tmp_path):
        calls = []
        waveform.decode_wav(write_wav(tmp_path / "s.wav", seconds=20), pause=lambda: calls.append(1))
        assert len(calls) > 1

    def test_every_chunk_is_read_and_bucketed_through_offload(self, tmp_path):
        """The server passes its thread pool runner, so the hub never does
        the CPU work."""
        offloaded = []

        def offload(fn, *args):
            offloaded.append(fn.__name__)
            return fn(*args)

        plain = waveform.decode_wav(write_wav(tmp_path / "s.wav", seconds=20))
        out = waveform.decode_wav(write_wav(tmp_path / "s.wav", seconds=20), offload=offload)
        assert out == plain
        assert offloaded.count("_wav_chunk") > 1 and offloaded[-1] == "_finish"
        assert set(offloaded) == {"_wav_chunk", "_finish"}

    def test_not_a_wav(self, tmp_path):
        bad = tmp_path / "x.wav"
        bad.write_bytes(b"ID3 not really")
        with pytest.raises(waveform.DecodeError):
            waveform.decode_wav(bad)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
class TestDecodeFfmpeg:
    def test_decodes_and_buckets(self, tmp_path):
        calls = []
        out = waveform.decode_ffmpeg(write_wav(tmp_path / "s.wav", rate=44100, seconds=3),
                                     shutil.which("ffmpeg"), pause=lambda: calls.append(1))
        assert out["resolution_ms"] == 50
        assert out["audio_duration_ms"] == 3000
        assert len(out["peaks"]) == 60
        assert out["peaks"][10][0] == pytest.approx(0.5, abs=0.03)
        assert calls

    def test_bucketing_runs_through_offload(self, tmp_path):
        offloaded = []

        def offload(fn, *args):
            offloaded.append(fn.__name__)
            return fn(*args)

        song = write_wav(tmp_path / "s.wav", rate=44100, seconds=3)
        out = waveform.decode_ffmpeg(song, shutil.which("ffmpeg"), offload=offload)
        assert out == waveform.decode_ffmpeg(song, shutil.which("ffmpeg"))
        assert offloaded.count("_feed_f32") >= 1 and offloaded[-1] == "_finish"
        assert set(offloaded) == {"_feed_f32", "_finish"}

    def test_garbage_is_a_decode_error(self, tmp_path):
        bad = tmp_path / "x.mp3"
        bad.write_bytes(b"ID3" + b"\x00" * 64)
        with pytest.raises(waveform.DecodeError):
            waveform.decode_ffmpeg(bad, shutil.which("ffmpeg"))
