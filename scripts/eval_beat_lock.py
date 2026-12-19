#!/usr/bin/env python3
"""Replay songs through the mic's beat tracking and score where the pulses land.

Feeds each file through the same steps as the capture loop
(control-server/audio_engine.py): 512-sample hops, the onset detector, the
low band's flux every other hop, the noise gate, then BeatTracker. Every
time the beat clock passes a whole beat is a pulse. The reference beats come
from librosa's offline beat tracker run on the whole file, which the live
tracker never sees.

    python scripts/eval_beat_lock.py song1.mp3 song2.m4a ...
    python scripts/eval_beat_lock.py --playlist --gap 2 *.mp3   # back to back

Scores, per file and overall, after a warm-up at the start of each song:
  hit     share of pulses within a tenth of a beat of a reference beat
  off     share on the off-beat (0.4-0.5 of a beat out)
  resyncs times lock to track re-synced (lock on only)

Needs ffmpeg, numpy and librosa (librosa only here, not on the Pi).
"""
import argparse
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "control-server"))
from audio_react import band_bins  # noqa: E402
from beat_clock import BeatTracker  # noqa: E402
from onset_detect import OnsetDetector  # noqa: E402

SR, HOP, BUF, FFT = 44100, 512, 1024, 2048


def decode(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR),
                          "-f", "f32le", "-"], check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype="<f4").astype("float32")


def reference_beats(y: np.ndarray) -> np.ndarray:
    import librosa
    _, beats = librosa.beat.beat_track(y=y, sr=SR, units="time")
    return np.asarray(beats, dtype=float)


def replay(y: np.ndarray, *, lock: bool, sensitivity: float = 0.02, on_hop=None, **tracker_args):
    """Pulse times, the tracker, and its state at each second. *on_hop*,
    when given, is called with (tracker, t) before each hop is fed: to tap,
    say."""
    tracker = BeatTracker(HOP / SR, lock=lock, **tracker_args)
    onset = OnsetDetector(BUF, HOP, SR)
    window = np.hanning(FFT).astype("float32")
    ring = np.zeros(FFT, dtype="float32")
    low_a, low_b = band_bins(SR, FFT)["low"]
    scale = FFT / 4
    prev_low, low_flux = None, 0.0
    pulses, states = [], []
    last_pos = None
    for i in range(len(y) // HOP):
        samples = y[i * HOP:(i + 1) * HOP]
        t = (i + 1) * HOP / SR
        rms = float(np.sqrt(np.mean(samples ** 2)))
        gate = rms >= sensitivity
        ring = np.concatenate((ring[HOP:], samples))
        if (i + 1) % 2 == 0:
            if gate:
                spec = np.abs(np.fft.rfft(ring * window))
                cur = np.log1p(100.0 * spec[low_a:low_b] / scale)
                low_flux = float(np.mean(np.maximum(0.0, cur - prev_low))) if prev_low is not None else 0.0
                prev_low = cur
            else:
                prev_low, low_flux = None, 0.0
        _, odf = onset(samples)
        if on_hop is not None:
            on_hop(tracker, t)
        tracker.feed(odf if gate else 0.0, low_flux if gate else 0.0, t)
        pos = tracker.clock.position(t) if tracker.clock.period else None
        if pos is not None and last_pos is not None and int(np.floor(pos)) > int(np.floor(last_pos)):
            # The whole beat it passed, interpolated within the hop.
            k = np.floor(pos)
            pulses.append(t - (pos - k) / (pos - last_pos) * (HOP / SR))
        last_pos = pos
        if i % int(SR / HOP) == 0:
            states.append((t, tracker.state))
    return np.asarray(pulses), tracker, states


def score(pulses, ref, start, end, warmup=10.0):
    """(hit share, off-beat share, pulses scored) for pulses in [start+warmup, end)."""
    ref = ref[(ref >= start) & (ref < end)]
    p = pulses[(pulses >= start + warmup) & (pulses < end)]
    if len(ref) < 4 or not len(p):
        return None
    periods = np.diff(ref)
    errs = []
    for x in p:
        j = int(np.clip(np.searchsorted(ref, x), 1, len(ref) - 1))
        a, b = ref[j - 1], ref[j]
        per = periods[j - 1] if b > a else np.median(periods)
        frac = (x - a) / per
        errs.append(min(abs(frac - round(frac)), 0.5))
    errs = np.asarray(errs)
    return float(np.mean(errs <= 0.1)), float(np.mean(errs >= 0.4)), len(errs)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--playlist", action="store_true", help="play the files back to back as one stream")
    ap.add_argument("--gap", type=float, default=0.0, help="seconds of silence between songs (playlist)")
    ap.add_argument("--seconds", type=float, default=0.0, help="use only this much of each file (0: all)")
    args = ap.parse_args()

    songs = []
    for f in args.files:
        y = decode(f)
        if args.seconds:
            y = y[:int(args.seconds * SR)]
        songs.append((f.name, y, reference_beats(y)))
        print(f"decoded {f.name}: {len(y) / SR:.0f} s, {len(songs[-1][2])} reference beats", file=sys.stderr)

    if args.playlist:
        parts, segs, t = [], [], 0.0
        for name, y, ref in songs:
            segs.append((name, t, t + len(y) / SR, ref + t))
            parts.append(y)
            t += len(y) / SR
            if args.gap:
                parts.append(np.zeros(int(args.gap * SR), dtype="float32"))
                t += args.gap
        y_all = np.concatenate(parts)
        runs = [("playlist", y_all, segs)]
    else:
        runs = [(name, y, [(name, 0.0, len(y) / SR, ref)]) for name, y, ref in songs]

    totals = {False: [], True: []}
    print(f"{'song':28} {'lock':>5} {'hit':>6} {'off':>6} {'pulses':>7} {'resyncs':>8}")
    for _, y, segs in runs:
        for lock in (False, True):
            pulses, tracker, _ = replay(y, lock=lock)
            for name, start, end, ref in segs:
                s = score(pulses, ref, start, end)
                if s is None:
                    continue
                hit, off, n = s
                totals[lock].append((hit, off, n))
                print(f"{name[:28]:28} {'on' if lock else 'off':>5} {hit:6.0%} {off:6.0%} {n:7d} "
                      f"{tracker.resyncs if lock else '':>8}")
    for lock in (False, True):
        rows = totals[lock]
        n = sum(r[2] for r in rows)
        if n:
            hit = sum(r[0] * r[2] for r in rows) / n
            off = sum(r[1] * r[2] for r in rows) / n
            print(f"{'ALL':28} {'on' if lock else 'off':>5} {hit:6.0%} {off:6.0%} {n:7d}")


if __name__ == "__main__":
    main()
