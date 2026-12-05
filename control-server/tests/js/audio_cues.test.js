// Tests for static/js/audio_cues.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const AC = require(path.join(__dirname, '..', '..', 'static', 'js', 'audio_cues.js'));

const SR = 8000;

// Small deterministic PRNG so the noise is the same on every run.
function rng(seed) {
    let s = seed >>> 0;
    return () => { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296 * 2 - 1; };
}

// Bed of noise at amp(t) plus a decaying click on every beat.
function synth(seconds, { bpm = 120, bed = () => 0.05, click = () => 0.6, offsetMs = 0 } = {}) {
    const n = Math.round(seconds * SR);
    const x = new Float32Array(n);
    const r = rng(7);
    for (let i = 0; i < n; i++) x[i] = bed(i / SR) * r();
    const period = 60 / bpm;
    for (let t = offsetMs / 1000; t < seconds; t += period) {
        const a = click(t);
        const s0 = Math.round(t * SR);
        for (let k = 0; k < 400 && s0 + k < n; k++) x[s0 + k] += a * Math.exp(-k / 60) * r();
    }
    return x;
}

test('fft: a pure tone lands in its bin', () => {
    const N = 64, re = new Float64Array(N), im = new Float64Array(N);
    for (let i = 0; i < N; i++) re[i] = Math.cos(2 * Math.PI * 5 * i / N);
    AC._fft(re, im);
    const mag = Array.from(re, (r, i) => Math.hypot(r, im[i]));
    assert.ok(Math.abs(mag[5] - N / 2) < 1e-9 && Math.abs(mag[59] - N / 2) < 1e-9);
    assert.ok(mag.every((v, i) => i === 5 || i === 59 || v < 1e-9));
});

test('envelopeFromChannels: one frame per hop, RMS of a constant', () => {
    const x = new Float32Array(SR).fill(0.5);
    const env = AC.envelopeFromChannels([x], SR, 10);
    assert.equal(env.rms.length, 100);
    assert.equal(env.hopMs, 10);
    assert.ok(Math.abs(env.rms[50] - 0.5) < 1e-6);
    assert.ok(env.flux.high[50] < 1e-6, 'a constant has no onsets');
});

test('envelopeFromChannels: tones land in their band; 44.1 kHz is decimated', () => {
    const sr = 44100, n = sr;
    const tone = (hz) => Float32Array.from({ length: n }, (_, i) => 0.5 * Math.sin(2 * Math.PI * hz * i / sr));
    const share = (env, f) => { const b = env.bands; const t = b.low[f] + b.mid[f] + b.high[f]; return [b.low[f] / t, b.mid[f] / t, b.high[f] / t]; };
    const low = AC.envelopeFromChannels([tone(80)], sr, 10);
    const mid = AC.envelopeFromChannels([tone(800)], sr, 10);
    const high = AC.envelopeFromChannels([tone(5000)], sr, 10);
    assert.ok(Math.abs(low.hopMs - 10) < 0.1);
    assert.ok(share(low, 50)[0] > 0.9, 'an 80 Hz tone is in the low band');
    assert.ok(share(mid, 50)[1] > 0.9, 'an 800 Hz tone is in the mid band');
    assert.ok(share(high, 50)[2] > 0.9, 'a 5 kHz tone is in the high band');
    assert.ok(Math.abs(high.centroid[50] - 5000) < 200, `centroid ${high.centroid[50]}`);
});

test('band onsets: kicks show in the low band, hats in the high band', () => {
    const sr = 22050, secs = 8, n = sr * secs;
    const x = new Float32Array(n);
    const r = rng(3);
    for (let i = 0; i < n; i++) x[i] = 0.002 * r();
    const kicks = [500, 1500, 2500, 3500, 4500, 5500, 6500];
    const hats = [1000, 2000, 3000, 4000, 5000, 6000, 7000];
    for (const ms of kicks) { const s0 = Math.round(ms / 1000 * sr); for (let k = 0; k < 4000; k++) x[s0 + k] += 0.8 * Math.exp(-k / 1200) * Math.sin(2 * Math.PI * 60 * k / sr); }
    for (const ms of hats) {
        const s0 = Math.round(ms / 1000 * sr);
        let prev = 0;
        for (let k = 0; k < 1500; k++) { const v = r(); x[s0 + k] += 0.3 * Math.exp(-k / 300) * (v - prev); prev = v; }
    }
    const a = AC.analyse(AC.envelopeFromChannels([x], sr, 10));
    const near = (list, targets) => targets.filter(t => list.some(o => Math.abs(o.ms - t) <= 30)).length;
    assert.ok(near(a.bandOnsets.low, kicks) >= 6, `low onsets ${JSON.stringify(a.bandOnsets.low.map(o => o.ms))}`);
    assert.ok(near(a.bandOnsets.high, hats) >= 6, `high onsets ${JSON.stringify(a.bandOnsets.high.map(o => o.ms))}`);
    const strongLow = a.bandOnsets.low.filter(o => o.strength > 0.3).map(o => o.ms);
    assert.ok(near(strongLow.map(ms => ({ ms })), hats) <= 1, 'hats barely register as kicks');
});

test('envelopeFromChannels: averages channels to mono', () => {
    const a = new Float32Array(800).fill(1), b = new Float32Array(800).fill(-1);
    const env = AC.envelopeFromChannels([a, b], SR, 10);
    assert.ok(env.rms[3] < 1e-6, 'opposite channels cancel');
});

test('envelopeFromPeaks: accepts objects and pairs, no spectrum', () => {
    const a = AC.envelopeFromPeaks([{ peak: 0.9, rms: 0.4 }, { peak: 0.2, rms: 0.1 }], 50);
    const b = AC.envelopeFromPeaks([[0.9, 0.4], [0.2, 0.1]], 50);
    assert.deepEqual(Array.from(a.rms).map(v => +v.toFixed(3)), [0.4, 0.1]);
    assert.deepEqual(Array.from(b.rms).map(v => +v.toFixed(3)), [0.4, 0.1]);
    assert.equal(a.flux, null);
    assert.equal(a.bands, null);
    assert.equal(a.hopMs, 50);
});

test('pickOnsets: finds each click, close to its time', () => {
    const x = synth(10, { bpm: 120, offsetMs: 250 });
    const env = AC.envelopeFromChannels([x], SR, 10);
    const onsets = AC.pickOnsets(AC.onsetNovelty(env), env.hopMs);
    // Clicks at 0.25, 0.75, ... 9.75 s: 20 of them.
    assert.ok(onsets.length >= 18 && onsets.length <= 22, `got ${onsets.length} onsets`);
    for (const o of onsets) {
        const off = ((o.ms - 250) % 500 + 500) % 500;
        assert.ok(Math.min(off, 500 - off) <= 30, `onset at ${o.ms} is off the click grid`);
    }
});

test('pickOnsets: silence gives none', () => {
    assert.deepEqual(AC.pickOnsets(new Float32Array(500), 10), []);
});

for (const bpm of [96, 120, 128, 140]) {
    test(`estimateTempo: ${bpm} BPM click track`, () => {
        const x = synth(20, { bpm, offsetMs: 100 });
        const env = AC.envelopeFromChannels([x], SR, 10);
        const t = AC.estimateTempo(AC.onsetNovelty(env), env.hopMs);
        assert.ok(Math.abs(t.bpm - bpm) <= 1.5, `estimated ${t.bpm}`);
        assert.ok(t.confidence > 0.1);
        // Beats line up with the clicks.
        const grid = AC.beatGrid(t, 20000);
        const period = 60000 / bpm;
        const near = grid.filter(ms => {
            const off = ((ms - 100) % period + period) % period;
            return Math.min(off, period - off) <= 40;
        });
        assert.ok(near.length >= grid.length * 0.8, `${near.length}/${grid.length} beats on the clicks`);
    });
}

test('trackBeats: follows a tempo that drifts (a fixed grid would not)', () => {
    // 120 → 128 BPM over 40 s.
    const secs = 40, n = Math.round(secs * SR), x = new Float32Array(n), r = rng(11);
    const clicks = [];
    for (let t = 0.1; t < secs - 0.5;) { clicks.push(t * 1000); t += 60 / (120 + 8 * t / secs); }
    for (let i = 0; i < n; i++) x[i] = 0.02 * r();
    for (const ms of clicks) { const s0 = Math.round(ms / 1000 * SR); for (let k = 0; k < 400 && s0 + k < n; k++) x[s0 + k] += 0.6 * Math.exp(-k / 60) * r(); }
    const a = AC.analyse(AC.envelopeFromChannels([x], SR, 10));
    const onClick = (ms) => clicks.some(c => Math.abs(c - ms) <= 40);
    const tracked = a.beats.map(b => b.ms);
    const grid = AC.beatGrid(a.tempo, a.durationMs);
    const tShare = tracked.filter(onClick).length / tracked.length;
    const gShare = grid.filter(onClick).length / grid.length;
    assert.ok(tShare >= 0.9, `tracked beats on clicks: ${tShare}`);
    assert.ok(tShare > gShare, `tracker ${tShare} should beat the fixed grid ${gShare}`);
});

test('estimateTempo: too short or silent gives no tempo', () => {
    assert.equal(AC.estimateTempo(new Float32Array(100), 10).bpm, null);
    assert.equal(AC.estimateTempo(new Float32Array(3000), 10).bpm, null);
});

// Quiet verse 0–10 s, build 10–20 s (rising ~20 dB), drop at 20 s, loud to 32 s,
// pull-back at 32 s, quiet to 42 s.
function songish() {
    const db = (t) => {
        if (t < 10) return -32;
        if (t < 20) return -32 + (t - 10) * 1.6;   // to -16 dB
        if (t < 32) return -4;
        return -32;
    };
    const amp = (t) => Math.pow(10, db(t) / 20);
    return synth(42, { bpm: 120, bed: amp, click: (t) => amp(t) * 1.5 });
}

test('findSections: build, drop and pull-back in a song-shaped signal', () => {
    const env = AC.envelopeFromChannels([songish()], SR, 10);
    const s = AC.findSections(env);
    assert.equal(s.drops.length, 1, JSON.stringify(s.drops));
    assert.ok(Math.abs(s.drops[0].ms - 20000) <= 600, `drop at ${s.drops[0].ms}`);
    assert.equal(s.pullbacks.length, 1, JSON.stringify(s.pullbacks));
    assert.ok(Math.abs(s.pullbacks[0].ms - 32000) <= 600, `pull-back at ${s.pullbacks[0].ms}`);
    assert.ok(s.pullbacks[0].abrupt);
    assert.equal(s.builds.length, 1, JSON.stringify(s.builds));
    const b = s.builds[0];
    assert.ok(b.startMs >= 8500 && b.startMs <= 12500, `build starts ${b.startMs}`);
    assert.ok(b.endMs >= 18000 && b.endMs <= 20000, `build ends ${b.endMs}`);
    assert.ok(b.endMs <= s.drops[0].ms, 'the build stops where the drop lands');
});

test('findSections: steady level has no sections', () => {
    const env = AC.envelopeFromChannels([synth(30, { bed: () => 0.1 })], SR, 10);
    const s = AC.findSections(env);
    assert.deepEqual([s.drops.length, s.pullbacks.length, s.builds.length], [0, 0, 0]);
});

test('analyse works from stored 50 ms peaks too (coarser, loudness only)', () => {
    const env10 = AC.envelopeFromChannels([songish()], SR, 10);
    // Fold to 50 ms [peak, rms] buckets like the waveform the Pi stores.
    const peaks = [];
    for (let i = 0; i < env10.rms.length; i += 5) {
        let s = 0, c = 0;
        for (let j = i; j < Math.min(env10.rms.length, i + 5); j++) { s += env10.rms[j] ** 2; c++; }
        peaks.push([1, Math.sqrt(s / c)]);
    }
    const a = AC.analyse(AC.envelopeFromPeaks(peaks, 50));
    assert.equal(a.fine, false);
    assert.equal(a.bandOnsets, null);
    assert.equal(a.drops.length, 1);
    assert.ok(Math.abs(a.drops[0].ms - 20000) <= 700);
    assert.ok(Math.abs(a.tempo.bpm - 120) <= 2, `tempo ${a.tempo.bpm}`);
});

test('analyse: duration, tempo, beats flagged loud in the loud part', () => {
    const a = AC.analyse(AC.envelopeFromChannels([songish()], SR, 10));
    assert.ok(Math.abs(a.durationMs - 42000) <= 20);
    assert.ok(Math.abs(a.tempo.bpm - 120) <= 1.5);
    assert.equal(a.drops.length, 1);
    assert.ok(Math.abs(a.drops[0].ms - 20000) <= 40, `drop lands on the 20 s hit, got ${a.drops[0].ms}`);
    const loudIn = a.beats.filter(b => b.loud).map(b => b.ms);
    assert.ok(loudIn.every(ms => ms > 11500 && ms < 34500), 'only the build/drop part is loud');
    assert.ok(a.beats.filter(b => b.downbeat).length >= Math.floor(a.beats.length / 4));
});

/* ── proposeCues ── */

const fake = {
    durationMs: 60000,
    tempo: { bpm: 120, periodMs: 500, phaseMs: 0, confidence: 0.5 },
    beats: Array.from({ length: 120 }, (_, k) => ({ ms: k * 500, index: k, loud: k >= 40, downbeat: k % 4 === 0 })),
    onsets: [
        { ms: 5020, strength: 1 }, { ms: 5400, strength: 0.95 }, { ms: 12000, strength: 0.2 },
        { ms: 20010, strength: 0.99 }, { ms: 33000, strength: 0.97 },
    ],
    drops: [{ ms: 20000, db: 9 }],
    pullbacks: [{ ms: 40000, db: -8, abrupt: true }],
    builds: [{ startMs: 12000, endMs: 19900, db: 10 }],
};

test('proposeCues: scene mapping with no scene picked adds nothing but still counts', () => {
    const { suggestions, counts } = AC.proposeCues(fake, AC.defaultMapping());
    assert.equal(counts.drop, 1);
    assert.equal(counts.build, 1);
    assert.ok(suggestions.every(s => s.kind === 'hit'), 'only the strobe hits (no scene picked yet)');
});

test('proposeCues: strobe hit is a strobe-on/strobe-off pair, snapped to the beat', () => {
    const { suggestions } = AC.proposeCues(fake, { hit: { type: 'strobe', rate: 10, length_ms: 200, sensitivity: 'high' } });
    const first = suggestions.find(s => s.kind === 'hit');
    assert.equal(first.at_ms, 5000, 'snapped 5020 → 5000');
    assert.deepEqual(first.cues, [
        { at_ms: 5000, action: 'strobe', parameters: { rate: 10 } },
        { at_ms: 5200, action: 'strobe', parameters: { rate: 'off' } },
    ]);
});

test('proposeCues: hits keep their spacing and drops win over a hit at the same moment', () => {
    const mapping = {
        drop: { type: 'scene', value: 'Full', fade_ms: 0 },
        hit: { type: 'strobe', rate: 12, length_ms: 150, sensitivity: 'high' },
    };
    const { suggestions } = AC.proposeCues(fake, mapping);
    const hits = suggestions.filter(s => s.kind === 'hit').map(s => s.at_ms);
    assert.ok(!hits.includes(5400) || !hits.includes(5000), 'two hits 400 ms apart: one is dropped (gap 1 s)');
    assert.ok(!hits.some(ms => Math.abs(ms - 20000) < 500), 'the drop takes the 20 s moment');
    const drop = suggestions.find(s => s.kind === 'drop');
    assert.deepEqual(drop.cues, [{ at_ms: 20000, action: 'activate_scene', parameters: { scene: 'Full', fade_ms: 0 } }]);
});

test('proposeCues: build fades over its whole length; strobe build runs to its end', () => {
    let { suggestions } = AC.proposeCues(fake, { build: { type: 'scene', value: 'Rise' }, hit: { type: 'off' } });
    const b = suggestions.find(s => s.kind === 'build');
    assert.equal(b.end_ms, 19900);
    assert.deepEqual(b.cues, [{ at_ms: 12000, action: 'activate_scene', parameters: { scene: 'Rise', fade_ms: 7900 } }]);
    ({ suggestions } = AC.proposeCues(fake, { build: { type: 'strobe', rate: 6 }, hit: { type: 'off' } }));
    const sb = suggestions.find(s => s.kind === 'build');
    assert.deepEqual(sb.cues.map(c => [c.at_ms, c.parameters.rate]), [[12000, 6], [19900, 'off']]);
});

test('proposeCues: palette, effects, blackout and pull-back fade', () => {
    const mapping = {
        drop: { type: 'effect', value: 'Pulse' },
        pullback: { type: 'palette', value: 'Blue wash', fade_ms: 2500 },
        hit: { type: 'blackout' },
    };
    const { suggestions } = AC.proposeCues(fake, mapping);
    assert.deepEqual(suggestions.find(s => s.kind === 'drop').cues[0], { at_ms: 20000, action: 'start_effect', parameters: { effect: 'Pulse' } });
    assert.deepEqual(suggestions.find(s => s.kind === 'pullback').cues[0], { at_ms: 40000, action: 'apply_palette', parameters: { palette: 'Blue wash', fade_ms: 2500 } });
    assert.equal(suggestions.find(s => s.kind === 'hit').cues[0].action, 'blackout');
    const stop = AC.cuesForLayer({ type: 'stop_effect', value: '' }, 1000, null);
    assert.deepEqual(stop, [{ at_ms: 1000, action: 'stop_effect', parameters: {} }]);
});

test('proposeCues: beats every bar, only in the loud part', () => {
    const { suggestions, counts } = AC.proposeCues(fake, { hit: { type: 'off' }, beat: { type: 'palette', value: 'Warm', every: 4 } });
    const beats = suggestions.filter(s => s.kind === 'beat');
    assert.equal(counts.beat, 20, 'beats 40–119, downbeats only');
    assert.ok(beats.every(s => s.at_ms >= 20000 && (s.at_ms / 500) % 4 === 0));
    const every2 = AC.proposeCues(fake, { hit: { type: 'off' }, beat: { type: 'palette', value: 'Warm', every: 2 } });
    assert.equal(every2.counts.beat, 40);
});

test('proposeCues: caps the number of suggestions', () => {
    const { suggestions } = AC.proposeCues(fake, { hit: { type: 'off' }, beat: { type: 'palette', value: 'Warm', every: 1 } }, { maxSuggestions: 10 });
    assert.equal(suggestions.length, 10);
});

test('proposeCues: sorted by time, all accepted, unique ids', () => {
    const { suggestions } = AC.proposeCues(fake, {
        drop: { type: 'scene', value: 'A' }, pullback: { type: 'scene', value: 'B' },
        build: { type: 'scene', value: 'C' }, hit: { type: 'strobe' }, beat: { type: 'scene', value: 'D' },
    });
    for (let i = 1; i < suggestions.length; i++) assert.ok(suggestions[i].at_ms >= suggestions[i - 1].at_ms);
    assert.ok(suggestions.every(s => s.accepted));
    assert.equal(new Set(suggestions.map(s => s.id)).size, suggestions.length);
});

/* ── layers, intensity, timed effects, band kinds ── */

test('normalizeMapping: the first single-action shape becomes one layer; off becomes none', () => {
    const m = AC.normalizeMapping({ drop: { type: 'scene', value: 'Full', fade_ms: 0 }, hit: { type: 'off', sensitivity: 'high' }, beat: { type: 'palette', value: 'W', every: 2 } });
    assert.deepEqual(m.drop.layers, [{ type: 'scene', value: 'Full', fade_ms: 0 }]);
    assert.deepEqual(m.hit.layers, []);
    assert.equal(m.hit.sensitivity, 'high');
    assert.equal(m.beat.every, 2);
    assert.deepEqual(m.low.layers, [], 'band kinds start with nothing');
});

test('layers stack: a drop = scene + effect + strobe, in layer order', () => {
    const mapping = { drop: { layers: [
        { type: 'scene', value: 'Full' },
        { type: 'effect', value: 'Rainbow' },
        { type: 'strobe', rate: 15, length_ms: 400 },
    ] }, hit: { layers: [] } };
    const drop = AC.proposeCues(fake, mapping).suggestions.find(s => s.kind === 'drop');
    assert.deepEqual(drop.cues, [
        { at_ms: 20000, action: 'activate_scene', parameters: { scene: 'Full', fade_ms: 0 } },
        { at_ms: 20000, action: 'start_effect', parameters: { effect: 'Rainbow' } },
        { at_ms: 20000, action: 'strobe', parameters: { rate: 15 } },
        { at_ms: 20400, action: 'strobe', parameters: { rate: 'off' } },
    ]);
});

test('a layer that is not set up yet is skipped, the rest still fire', () => {
    const cues = AC.cuesFor({ layers: [{ type: 'scene', value: '' }, { type: 'blackout' }] }, 500, null);
    assert.deepEqual(cues, [{ at_ms: 500, action: 'blackout', parameters: {} }]);
    assert.equal(AC.cuesFor({ layers: [{ type: 'scene', value: '' }] }, 500, null), null);
});

test('intensity: fade the current look, optionally back after a while', () => {
    assert.deepEqual(AC.cuesForLayer({ type: 'intensity', level: 100, fade_ms: 0 }, 1000, null),
        [{ at_ms: 1000, action: 'fade', parameters: { target: '100%', duration: '0' } }]);
    assert.deepEqual(AC.cuesForLayer({ type: 'intensity', level: 100, fade_ms: 50, back_level: 60, length_ms: 250 }, 1000, null), [
        { at_ms: 1000, action: 'fade', parameters: { target: '100%', duration: '0.05' } },
        { at_ms: 1250, action: 'fade', parameters: { target: '60%', duration: '0.3' } },
    ]);
    // On a build it rises over the whole build and doesn't come back.
    assert.deepEqual(AC.cuesForLayer({ type: 'intensity', level: 100, back_level: 50, length_ms: 200 }, 12000, 7900),
        [{ at_ms: 12000, action: 'fade', parameters: { target: '100%', duration: '7.9' } }]);
});

test('effect layer: runs until stopped, for a set time, or for the build', () => {
    assert.deepEqual(AC.cuesForLayer({ type: 'effect', value: 'Pulse' }, 0, null), [{ at_ms: 0, action: 'start_effect', parameters: { effect: 'Pulse' } }]);
    assert.deepEqual(AC.cuesForLayer({ type: 'effect', value: 'Pulse', length_ms: 2000 }, 1000, null).map(c => [c.at_ms, c.action]), [[1000, 'start_effect'], [3000, 'stop_effect']]);
    assert.deepEqual(AC.cuesForLayer({ type: 'effect', value: 'Pulse' }, 12000, 7900).map(c => [c.at_ms, c.action]), [[12000, 'start_effect'], [19900, 'stop_effect']]);
});

test('band kinds: kicks, mids and hats each get their own moments; kicks snap to the beat', () => {
    const a = { ...fake, bandOnsets: {
        low: [{ ms: 8030, strength: 1 }, { ms: 10010, strength: 1 }],
        mid: [{ ms: 9000, strength: 1 }],
        high: [{ ms: 8270, strength: 1 }, { ms: 20100, strength: 1 }],
    } };
    const mapping = {
        hit: { layers: [] }, drop: { layers: [{ type: 'scene', value: 'Full' }] },
        low: { layers: [{ type: 'intensity', level: 100, fade_ms: 0 }], sensitivity: 'all' },
        mid: { layers: [{ type: 'strobe' }], sensitivity: 'all' },
        high: { layers: [{ type: 'palette', value: 'Ice' }], sensitivity: 'all' },
    };
    const { suggestions, counts } = AC.proposeCues(a, mapping);
    const at = (kind) => suggestions.filter(s => s.kind === kind).map(s => s.at_ms);
    assert.deepEqual(at('low'), [8000, 10000], 'kicks snapped onto the beat');
    assert.deepEqual(at('mid'), [9000]);
    assert.deepEqual(at('high'), [8270], 'the 20.1 s hat gives way to the drop');
    assert.equal(counts.high, 2);
});

test('band kinds need the decoded audio: none from the stored waveform', () => {
    const { counts } = AC.proposeCues({ ...fake, bandOnsets: null }, { low: { layers: [{ type: 'blackout' }] } });
    assert.equal(counts.low, 0);
});

test('findSections: a riser in the highs over a steady level counts as a build', () => {
    const sr = 22050, secs = 30, n = sr * secs, x = new Float32Array(n), r = rng(5);
    // Steady mid-range bed; 8–18 s a high-passed noise riser climbs ~25 dB, cut at 18 s.
    for (let i = 0; i < n; i++) x[i] = 0.2 * Math.sin(2 * Math.PI * 300 * i / sr);
    let prev = 0;
    for (let i = Math.round(8 * sr); i < Math.round(18 * sr); i++) {
        const t = i / sr - 8;
        const v = r(); x[i] += Math.pow(10, (-50 + t * 2.5) / 20) * (v - prev); prev = v;
    }
    const s = AC.findSections(AC.envelopeFromChannels([x], sr, 10));
    const riser = s.builds.find(b => b.riser);
    assert.ok(riser, JSON.stringify(s.builds));
    assert.ok(riser.startMs >= 6000 && riser.startMs <= 12000 && riser.endMs >= 15000 && riser.endMs <= 18500, JSON.stringify(riser));
});

// The classic dance drop: a quiet bed, a noise riser climbing over it, then
// the kick and bass land as the riser stops dead. The riser is about as loud
// overall as the kick section, so the broadband jump is small; the low band
// jump and the riser stopping are what mark it.
function riserDropTrack({ withDrop = true } = {}) {
    const sr = 22050, seconds = 40, n = sr * seconds;
    const x = new Float32Array(n);
    const r = rng(11);
    for (let i = 0; i < n; i++) {
        const t = i / sr;
        if (t < 10) x[i] = 0.05 * Math.sin(2 * Math.PI * 220 * t);
        else if (t < 20 || !withDrop) {
            const amp = t < 20 ? 0.5 * (t - 10) / 10 : 0.5;
            x[i] = 0.05 * Math.sin(2 * Math.PI * 220 * t) + amp * r();
        } else if (t < 32) {
            const beat = (t - 20) % 0.5;  // 120 BPM
            // Kick: a sine swept 150 → 60 Hz, decaying; plus a 55 Hz bass.
            const phase = 2 * Math.PI * (60 * beat + 90 * (1 - Math.exp(-beat * 30)) / 30);
            let v = 0.9 * Math.exp(-18 * beat) * Math.sin(phase) + 0.25 * Math.sin(2 * Math.PI * 55 * t);
            const off = (t - 20 + 0.25) % 0.5;  // off-beat hat
            if (off < 0.03) v += 0.08 * Math.exp(-off * 150) * r();
            x[i] = v;
        } else {
            const beat = (t - 32) % 0.5;
            x[i] = 0.06 * Math.sin(2 * Math.PI * 330 * t) + 0.15 * Math.exp(-18 * beat) * Math.sin(2 * Math.PI * 60 * beat);
        }
    }
    return AC.analyse(AC.envelopeFromChannels([x], sr));
}

test('findSections: the drop after a riser, where the kick and bass land', () => {
    const a = riserDropTrack();
    const build = a.builds.find(b => b.startMs < 15000 && b.endMs > 15000);
    assert.ok(build, JSON.stringify(a.builds));
    assert.equal(a.drops.length, 1, JSON.stringify({ drops: a.drops, builds: a.builds }));
    assert.ok(Math.abs(a.drops[0].ms - 20000) <= 150, JSON.stringify(a.drops));
    assert.ok(a.drops[0].bands.low > 6, JSON.stringify(a.drops[0]));
    assert.ok(build.endMs <= a.drops[0].ms && build.endMs >= a.drops[0].ms - 300, JSON.stringify(build));
    assert.ok(a.pullbacks.some(p => Math.abs(p.ms - 32000) <= 600), JSON.stringify(a.pullbacks));
});

test('findSections: a riser that just levels off, with nothing landing, is no drop', () => {
    const a = riserDropTrack({ withDrop: false });
    assert.ok(a.builds.length >= 1, JSON.stringify(a.builds));
    assert.equal(a.drops.length, 0, JSON.stringify(a.drops));
});

test('cuesForLayer: a 0 s fade is sent as 0, so the scene snaps instead of using its own fade-in', () => {
    const snap = AC.cuesForLayer({ type: 'scene', value: 'Full', fade_ms: 0 }, 20000);
    assert.deepEqual(snap, [{ at_ms: 20000, action: 'activate_scene', parameters: { scene: 'Full', fade_ms: 0 } }]);
    const unset = AC.cuesForLayer({ type: 'palette', value: 'Warm' }, 1000);
    assert.equal(unset[0].parameters.fade_ms, 0);
    const slow = AC.cuesForLayer({ type: 'scene', value: 'Calm', fade_ms: 2000 }, 32000);
    assert.equal(slow[0].parameters.fade_ms, 2000);
});
