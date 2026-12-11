"""Waveforms computed on the Pi, for songs attached over MCP (#224).

The timeline editor decodes a song in the browser and sends only its peaks.
An MCP agent has no browser, so ``POST /api/cue_lists/<id>/audio/attach``
decodes the song here and makes the same ``[peak, rms]`` buckets.

Two passes keep memory flat for long tracks: the samples are first folded
into 10 ms buckets as they stream in (a 20-minute track is 120,000 of them),
then, once the duration is known, merged into the final resolution chosen by
the browser's rule (``resolution_ms``). Only the bucketing is pure; the two
decoders read a file and call ``pause()`` between chunks so the eventlet hub
keeps serving other requests while a long song decodes. The bucketing (and
the WAV decoder's reads) go through ``offload(fn, *args)``: the server passes
its thread pool runner, so that CPU work runs off the hub altogether.

Decoders:
  * ffmpeg, when it is installed: any format, mono, 8 kHz, piped as float32.
  * the stdlib ``wave`` module otherwise: PCM WAV only (8, 16 or 32-bit).
"""
from __future__ import annotations

import array
import math
import operator
import subprocess
import time
import wave
from pathlib import Path

FINE_MS = 10                 # first-pass bucket width
TARGET_BUCKETS = 15000       # the browser's TL.WAVE_MAX_BUCKETS
MIN_RESOLUTION_MS = 50       # the browser never goes finer than this
FFMPEG_RATE = 8000           # Hz; plenty for 10 ms buckets, cheap on a Pi 3
WAV_TARGET_RATE = 8000       # WAV samples are strided down to about this rate
CHUNK_BYTES = 16 * 1024         # Pi 3: p99 25 ms of bucketing between yields


class DecodeError(Exception):
    """The song couldn't be decoded into a waveform."""


def resolution_for(duration_ms: int) -> int:
    """The waveform step for a song this long.

    The browser's rule (index.html, timelineAttachAudio): at least 50 ms, and
    coarse enough for at most 15,000 buckets. Rounded up to a whole number of
    10 ms first-pass buckets, so a 20-minute song gets 80 ms steps.
    """
    duration_ms = max(0, int(duration_ms))
    step = max(MIN_RESOLUTION_MS, math.ceil(duration_ms / TARGET_BUCKETS))
    return int(math.ceil(step / FINE_MS) * FINE_MS)


class Envelope:
    """Folds streamed samples into FINE_MS buckets of (peak, sum of squares, count).

    ``feed`` takes one sequence per channel, all at ``rate`` samples a second
    and of equal length. Bucket edges are placed from the running sample
    count, so a rate that isn't a multiple of 100 doesn't drift. ``scale``
    turns integer samples into -1..1.
    """

    def __init__(self, rate: float, scale: float = 1.0):
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = float(rate)
        self.scale = float(scale)
        self.peaks = array.array("d")
        self.sumsq = array.array("d")
        self.counts = array.array("l")
        self._pending: list[list] = []
        self._consumed = 0          # samples (per channel) already bucketed

    def _edge(self, bucket: int) -> int:
        """Sample index where the given fine bucket ends."""
        return int(round((bucket + 1) * self.rate * FINE_MS / 1000))

    def feed(self, channels) -> None:
        if not channels:
            return
        if not self._pending:
            self._pending = [[] for _ in channels]
        for buf, data in zip(self._pending, channels, strict=True):
            buf.extend(data)
        self._drain(final=False)

    def finish(self) -> None:
        self._drain(final=True)

    @property
    def samples(self) -> int:
        """Samples per channel seen so far (bucketed or pending)."""
        pending = len(self._pending[0]) if self._pending else 0
        return self._consumed + pending

    @property
    def duration_ms(self) -> int:
        return int(self.samples * 1000 / self.rate)

    def _drain(self, final: bool) -> None:
        if not self._pending:
            return
        avail = len(self._pending[0])
        base = self._consumed
        start = 0
        while start < avail:
            edge = self._edge(len(self.peaks)) - base
            if edge > avail:
                if not final:
                    break
                edge = avail
            peak, sq, n = 0.0, 0.0, 0
            for buf in self._pending:
                seg = buf[start:edge]
                if seg:
                    peak = max(peak, max(seg), -min(seg))
                    sq += math.fsum(map(operator.mul, seg, seg))
                    n += len(seg)
            self.peaks.append(peak / self.scale)
            self.sumsq.append(sq / (self.scale * self.scale))
            self.counts.append(n)
            start = edge
        if start:
            self._consumed = base + start
            for i, buf in enumerate(self._pending):
                self._pending[i] = buf[start:]

    def buckets(self, resolution_ms: int) -> list[list[float]]:
        """Merge the fine buckets into ``[peak, rms]`` pairs of resolution_ms."""
        factor = max(1, int(resolution_ms) // FINE_MS)
        out = []
        for i in range(0, len(self.peaks), factor):
            n = sum(self.counts[i:i + factor])
            peak = max(self.peaks[i:i + factor])
            rms = math.sqrt(sum(self.sumsq[i:i + factor]) / n) if n else 0.0
            out.append([round(min(1.0, peak), 4), round(min(1.0, rms), 4)])
        return out


def waveform_from_envelope(env: Envelope) -> dict:
    """The stored waveform for a finished envelope (without the file name)."""
    duration = env.duration_ms
    if duration <= 0 or not len(env.peaks):
        raise DecodeError("The song has no audio in it")
    resolution = resolution_for(duration)
    return {"resolution_ms": resolution, "audio_duration_ms": duration, "peaks": env.buckets(resolution)}


def _noop() -> None:
    return None


def _direct(fn, *args):
    return fn(*args)


def _feed_f32(env: Envelope, raw: bytes) -> None:
    samples = array.array("f")
    samples.frombytes(raw)
    env.feed([samples])


def _finish(env: Envelope) -> dict:
    env.finish()
    return waveform_from_envelope(env)


def decode_ffmpeg(path: Path, ffmpeg: str, pause=_noop, timeout_s: float = 600, offload=_direct) -> dict:
    """Decode any format ffmpeg reads. ``pause`` runs between chunks; the
    bucketing runs through ``offload``. The process and its pipes stay with
    the caller, so a green (eventlet) caller keeps green pipes."""
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-i", str(path),
           "-vn", "-ac", "1", "-ar", str(FFMPEG_RATE), "-f", "f32le", "-"]
    env = Envelope(FFMPEG_RATE)
    deadline = time.monotonic() + timeout_s
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except OSError as e:
        raise DecodeError(f"Couldn't run ffmpeg: {e}") from e
    leftover = b""
    try:
        while True:
            chunk = proc.stdout.read(CHUNK_BYTES)
            if not chunk:
                break
            chunk = leftover + chunk
            cut = len(chunk) - (len(chunk) % 4)
            leftover = chunk[cut:]
            offload(_feed_f32, env, chunk[:cut])
            if time.monotonic() > deadline:
                raise DecodeError(f"Decoding took longer than {int(timeout_s)} s")
            pause()
        err = proc.stderr.read().decode("utf-8", "replace").strip()
        code = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if code != 0:
        raise DecodeError(f"ffmpeg couldn't decode the song: {err.splitlines()[-1] if err else f'exit {code}'}")
    return offload(_finish, env)


_WAV_TYPES = {1: ("B", 128.0), 2: ("h", 32768.0), 4: ("i", 2147483648.0)}


def _wav_chunk(wf, env: Envelope, frames: int, code: str, width: int, channels: int, step: int) -> bool:
    """Read, convert and bucket one chunk of a WAV. False at the end."""
    raw = wf.readframes(frames)
    if not raw:
        return False
    raw = raw[: len(raw) - (len(raw) % (width * channels))]
    samples = array.array(code)
    samples.frombytes(raw)
    if width == 1:      # 8-bit WAV is unsigned
        samples = array.array("d", (s - 128 for s in samples))
    stride = channels * step
    parts = [samples[c::stride] for c in range(channels)]
    n = min(len(part) for part in parts)
    env.feed([part[:n] for part in parts])
    return True


def decode_wav(path: Path, pause=_noop, offload=_direct) -> dict:
    """Decode a PCM WAV with the stdlib, striding down to about 8 kHz. Each
    chunk is read and bucketed through ``offload``; ``pause`` runs between."""
    try:
        wf = wave.open(str(path), "rb")
    except (wave.Error, EOFError) as e:
        raise DecodeError(f"Not a WAV file the Pi can read without ffmpeg ({e})") from e
    with wf:
        channels, width, rate = wf.getnchannels(), wf.getsampwidth(), wf.getframerate()
        if width not in _WAV_TYPES or channels < 1 or rate <= 0:
            raise DecodeError(f"{8 * width}-bit WAV needs ffmpeg on the Pi")
        code, full = _WAV_TYPES[width]
        step = max(1, rate // WAV_TARGET_RATE)
        env = Envelope(rate / step, scale=full)
        frames_per_read = step * max(1, CHUNK_BYTES // (width * channels * step))
        while offload(_wav_chunk, wf, env, frames_per_read, code, width, channels, step):
            pause()
    return offload(_finish, env)
