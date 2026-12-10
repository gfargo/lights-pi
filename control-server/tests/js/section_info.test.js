// Tests for static/js/section_info.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const SI = require(path.join(__dirname, '..', '..', 'static', 'js', 'section_info.js'));

// The timeline decodes the song at 22.05 kHz.
const SR = 22050;

function rng(seed) {
    let s = seed >>> 0;
    return () => { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296 * 2 - 1; };
}

/* A click track: a noise click on every beat and a kick (a decaying 60 Hz
   sine) under the first beat of each bar, over a quiet noise bed.
   startMs: where the first downbeat falls. gain(t): overall level. */
function clickTrack(seconds, bpm, { startMs = 0, gain = () => 1, bed = 0.01, seed = 3 } = {}) {
    const n = Math.round(seconds * SR);
    const x = new Float32Array(n);
    const r = rng(seed);
    for (let i = 0; i < n; i++) x[i] = bed * r();
    const period = 60 / bpm;
    let k = 0;
    for (let t = startMs / 1000; t < seconds; t += period, k++) {
        const s0 = Math.round(t * SR), g = gain(t);
        for (let j = 0; j < 900 && s0 + j < n; j++) x[s0 + j] += 0.4 * g * Math.exp(-j / 120) * r();
        if (k % 4 === 0) {
            for (let j = 0; j < 4000 && s0 + j < n; j++) x[s0 + j] += 0.7 * g * Math.exp(-j / 1500) * Math.sin(2 * Math.PI * 60 * j / SR);
        }
    }
    return x;
}

// Chords: each a list of MIDI notes, held for `secs` each, with a couple of
// harmonics so it isn't too clean.
function chords(list, secs) {
    const n = Math.round(list.length * secs * SR);
    const x = new Float32Array(n);
    list.forEach((notes, c) => {
        const s0 = Math.round(c * secs * SR), s1 = Math.round((c + 1) * secs * SR);
        for (const m of notes) {
            const f = 440 * Math.pow(2, (m - 69) / 12);
            for (let i = s0; i < s1; i++) {
                const t = i / SR;
                x[i] += 0.12 * (Math.sin(2 * Math.PI * f * t) + 0.4 * Math.sin(4 * Math.PI * f * t) + 0.2 * Math.sin(6 * Math.PI * f * t));
            }
        }
    });
    return x;
}

const near = (a, b, tol) => Math.abs(a - b) <= tol;

test('a 120 BPM click track: tempo, beats and downbeats', () => {
    const info = SI.analyseSection([clickTrack(20, 120)], SR, {});
    assert.ok(near(info.tempo.bpm, 120, 0.5), `bpm ${info.tempo.bpm}`);
    assert.equal(info.tempo.label, 'steady');
    assert.ok(near(info.tempo.barMs, 2000, 10));
    // Beats every 500 ms from 0, within a frame or two.
    assert.ok(info.beats.length >= 38, `${info.beats.length} beats`);
    for (const ms of info.beats) assert.ok(near(ms % 500 > 250 ? ms % 500 - 500 : ms % 500, 0, 25), `beat at ${ms}`);
    // Downbeats on the kicks: every 2 s.
    assert.ok(info.downbeats.length >= 9, `${info.downbeats.length} downbeats`);
    for (const ms of info.downbeats) assert.ok(near(ms % 2000 > 1000 ? ms % 2000 - 2000 : ms % 2000, 0, 25), `downbeat at ${ms}`);
    assert.equal(info.bars.label, 'clear');
});

for (const bpm of [93, 128, 140]) {
    test(`a ${bpm} BPM click track reads as ${bpm} BPM`, () => {
        const info = SI.analyseSection([clickTrack(24, bpm, { startMs: 250 })], SR, {});
        assert.ok(near(info.tempo.bpm, bpm, bpm * 0.01), `bpm ${info.tempo.bpm}`);
        assert.notEqual(info.tempo.label, 'none');
        const period = 60000 / bpm;
        const gaps = info.beats.slice(1).map((ms, i) => ms - info.beats[i]);
        assert.ok(gaps.every(g => near(g, period, 25)), `gaps ${gaps.join(',')}`);
    });
}

test('fast tempos come back at the tempo or with it as the alternative', () => {
    const info = SI.analyseSection([clickTrack(24, 174)], SR, {});
    const all = [info.tempo.bpm, ...info.tempo.alternatives.map(x => x.bpm)];
    assert.ok(all.some(b => near(b, 174, 2)), `got ${all.join(', ')}`);
});

test('a selection inside a longer window: song times, beats only in the selection', () => {
    // The window starts 60 s into the song; the selection is 62–80 s.
    const x = clickTrack(24, 120, { startMs: 100 });
    const info = SI.analyseSection([x, x], SR, { offsetMs: 60000, fromMs: 62000, toMs: 80000 });
    assert.equal(info.fromMs, 62000);
    assert.equal(info.toMs, 80000);
    assert.equal(info.durationMs, 18000);
    assert.ok(near(info.tempo.bpm, 120, 0.5), `bpm ${info.tempo.bpm}`);
    assert.ok(info.beats[0] >= 61999 && info.beats[info.beats.length - 1] <= 80001);
    // Beats land at 60 s + 100 ms + k·500 ms.
    for (const ms of info.beats) assert.ok(near((ms - 60100) % 500 > 250 ? (ms - 60100) % 500 - 500 : (ms - 60100) % 500, 0, 25), `beat at ${ms}`);
    for (const ms of info.downbeats) assert.ok(near((ms - 60100) % 2000 > 1000 ? (ms - 60100) % 2000 - 2000 : (ms - 60100) % 2000, 0, 25), `downbeat at ${ms}`);
});

test('the selection is clipped to the audio it was given', () => {
    const info = SI.analyseSection([clickTrack(10, 120)], SR, { offsetMs: 1000, fromMs: 0, toMs: 99999 });
    assert.equal(info.fromMs, 1000);
    assert.equal(info.toMs, 11000);
});

test('too short for a tempo: loudness only', () => {
    const info = SI.analyseSection([clickTrack(3, 120)], SR, {});
    assert.equal(info.tempo.bpm, null);
    assert.equal(info.tempo.label, 'none');
    assert.deepEqual(info.beats, []);
    assert.ok(Number.isFinite(info.loudness.averageDb));
});

test('silence: no tempo, no key, flagged silent', () => {
    const info = SI.analyseSection([new Float32Array(SR * 8)], SR, {});
    assert.equal(info.silent, true);
    assert.equal(info.tempo.bpm, null);
    assert.equal(info.key, null);
});

test('nothing to analyse: empty', () => {
    assert.equal(SI.analyseSection([], SR, {}).empty, true);
    assert.equal(SI.analyseSection([new Float32Array(100)], SR, {}).empty, true);
});

test('loudness: level, peak and range of a steady tone', () => {
    const n = SR * 6, x = new Float32Array(n);
    for (let i = 0; i < n; i++) x[i] = 0.5 * Math.sin(2 * Math.PI * 220 * i / SR);
    const L = SI.analyseSection([x], SR, {}).loudness;
    assert.ok(near(L.averageDb, -9, 0.5), `average ${L.averageDb}`);   // RMS of 0.5 sine = 0.354
    assert.ok(near(L.peakDb, -6, 0.2), `peak ${L.peakDb}`);
    assert.ok(L.rangeDb < 1, `range ${L.rangeDb}`);
    assert.equal(L.trend, 'steady');
    assert.ok(L.bands.mid > 0.9, `bands ${JSON.stringify(L.bands)}`);
});

test('loudness: builds, falls away, swells', () => {
    const up = SI.analyseSection([clickTrack(16, 120, { gain: t => 0.1 + 0.9 * t / 16 })], SR, {}).loudness;
    assert.equal(up.trend, 'builds');
    assert.ok(up.changeDb >= 6, `change ${up.changeDb}`);
    const down = SI.analyseSection([clickTrack(16, 120, { gain: t => 1 - 0.9 * t / 16 })], SR, {}).loudness;
    assert.equal(down.trend, 'falls away');
    const swell = SI.analyseSection([clickTrack(18, 120, { gain: t => (t > 6 && t < 12 ? 1 : 0.2) })], SR, {}).loudness;
    assert.equal(swell.trend, 'swells in the middle');
    assert.ok(swell.curve.length > 10 && Math.max(...swell.curve) === 1);
    assert.ok(swell.rangeDb > 6);
});

test('bass / mid / treble shares follow the sound', () => {
    const n = SR * 5, lowX = new Float32Array(n), highX = new Float32Array(n);
    for (let i = 0; i < n; i++) {
        lowX[i] = 0.5 * Math.sin(2 * Math.PI * 80 * i / SR);
        highX[i] = 0.5 * Math.sin(2 * Math.PI * 5000 * i / SR);
    }
    const lo = SI.analyseSection([lowX], SR, {}).loudness;
    const hi = SI.analyseSection([highX], SR, {}).loudness;
    assert.ok(lo.bands.low > 0.8, JSON.stringify(lo.bands));
    assert.ok(hi.bands.high > 0.8, JSON.stringify(hi.bands));
    assert.ok(hi.brightnessHz > lo.brightnessHz * 10);
});

test('key: a C major progression', () => {
    // C, F, G, C (with the root an octave down)
    const x = chords([[48, 60, 64, 67], [53, 65, 69, 72], [55, 67, 71, 74], [48, 60, 64, 67]], 2);
    const k = SI.analyseSection([x], SR, {}).key;
    assert.equal(k.name, 'C major');
    assert.equal(k.label, 'likely');
    assert.equal(k.relative, 'A minor');
});

test('key: an A minor progression', () => {
    // Am, Dm, E, Am
    const x = chords([[45, 57, 60, 64], [50, 62, 65, 69], [52, 64, 68, 71], [45, 57, 60, 64]], 2);
    const k = SI.analyseSection([x], SR, {}).key;
    assert.equal(k.name, 'A minor');
});

test('key: noise has no clear key', () => {
    const r = rng(11), x = new Float32Array(SR * 6);
    for (let i = 0; i < x.length; i++) x[i] = 0.3 * r();
    const k = SI.analyseSection([x], SR, {}).key;
    assert.ok(!k || k.label === 'unsure', JSON.stringify(k));
});

test('keyFromChroma: flat chroma gives nothing', () => {
    assert.equal(SI.keyFromChroma(new Array(12).fill(1)), null);
    assert.equal(SI.keyFromChroma(null), null);
});

test('tempoLabel: confidence and jitter', () => {
    assert.equal(SI.tempoLabel(0, 0), 'none');
    assert.equal(SI.tempoLabel(0.5, 0.02), 'steady');
    assert.equal(SI.tempoLabel(0.5, 0.2), 'likely');
    assert.equal(SI.tempoLabel(0.2, null), 'likely');
    assert.equal(SI.tempoLabel(0.1, 0.01), 'unsure');
});

test('fitPeriod: the slope through the beat times', () => {
    assert.equal(SI.fitPeriod([0, 500, 1000]), null);
    assert.ok(near(SI.fitPeriod([0, 469, 937, 1406, 1875, 2344]), 468.75, 0.5));
});

test('songLoudnessRank: share of the song quieter than the selection', () => {
    const peaks = [];
    for (let i = 0; i < 100; i++) peaks.push({ peak: 1, rms: i < 50 ? 0.1 : 0.5 });
    assert.equal(SI.songLoudnessRank(peaks, 100, 6000, 8000), 0.5);    // in the loud half
    assert.equal(SI.songLoudnessRank(peaks, 100, 0, 2000), 0);         // in the quiet half
    assert.equal(SI.songLoudnessRank(peaks.map(p => [p.peak, p.rms]), 100, 6000, 8000), 0.5);
    assert.equal(SI.songLoudnessRank([], 100, 0, 1000), null);
    assert.equal(SI.songLoudnessRank(peaks, 100, 20000, 30000), null);
});

test('cueTimes: every beat, 1 and 3, every bar, from the downbeats', () => {
    const info = { beats: [100, 600, 1100, 1600, 2100, 2600, 3100, 3600, 4100, 4600], downbeats: [1100, 3100] };
    assert.deepEqual(SI.cueTimes(info, 1), info.beats);
    assert.deepEqual(SI.cueTimes(info, 2), [100, 1100, 2100, 3100, 4100]);
    assert.deepEqual(SI.cueTimes(info, 4), [1100, 3100]);
    assert.deepEqual(SI.cueTimes(info, 8), [1100]);
    assert.deepEqual(SI.cueTimes({ beats: [0, 500, 1000, 1500, 2000], downbeats: [] }, 4), [0, 2000]);
    assert.deepEqual(SI.cueTimes(null, 4), []);
});
