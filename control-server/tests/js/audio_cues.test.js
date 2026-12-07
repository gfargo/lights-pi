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

test('proposeCues: a strobe hit with no target goes to every light (no groups)', () => {
    const { suggestions } = AC.proposeCues(fake, { hit: { layers: [{ type: 'strobe', rate: 12, length_ms: 150 }], sensitivity: 'high' } });
    const first = suggestions.find(s => s.kind === 'hit');
    assert.ok(first.cues.every(c => !('groups' in c)), 'untargeted: the server strobes the whole rig');
});

test('proposeCues: a strobe hit aimed at a group sends both cues to that group', () => {
    const { suggestions } = AC.proposeCues(fake, {
        hit: { layers: [{ type: 'strobe', rate: 10, length_ms: 200, target: 'Pars Only' }], sensitivity: 'high' },
    });
    const first = suggestions.find(s => s.kind === 'hit');
    assert.deepEqual(first.cues, [
        { at_ms: 5000, action: 'strobe', parameters: { rate: 10 }, groups: ['Pars Only'] },
        { at_ms: 5200, action: 'strobe', parameters: { rate: 'off' }, groups: ['Pars Only'] },
    ]);
});

test('cuesForLayer: target applies to strobe and intensity only; blank means every light', () => {
    const strobe = AC.cuesForLayer({ type: 'strobe', rate: 8, length_ms: 100, target: '  56s ' }, 1000, null);
    assert.deepEqual(strobe.map(c => c.groups), [['56s'], ['56s']]);
    const level = AC.cuesForLayer({ type: 'intensity', level: 50, fade_ms: 0, target: 'Left Side' }, 1000, null);
    assert.deepEqual(level[0].groups, ['Left Side']);
    const blank = AC.cuesForLayer({ type: 'strobe', rate: 8, target: '' }, 1000, null);
    assert.ok(blank.every(c => !('groups' in c)));
    const scene = AC.cuesForLayer({ type: 'scene', value: 'Red', target: 'Left Side' }, 1000, null);
    assert.ok(!('groups' in scene[0]), 'scenes set their own fixtures');
    const strobeBuild = AC.cuesForLayer({ type: 'strobe', rate: 6, target: 'All Lights' }, 12000, 7900);
    assert.deepEqual(strobeBuild.map(c => [c.at_ms, c.groups[0]]), [[12000, 'All Lights'], [19900, 'All Lights']]);
});

test('normalizeMapping keeps a layer target', () => {
    const m = AC.normalizeMapping({ hit: { layers: [{ type: 'strobe', rate: 12, target: 'Pars Only' }] } });
    assert.equal(m.hit.layers[0].target, 'Pars Only');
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

/* ── section changes, tempo per section, bursts, endings, snapping (#227) ── */

// A bed of tones at a steady level, with a click every beat. `parts` is
// [{ until, hz: [..], bpm, amp }]: each part's tones and tempo up to `until` s.
function partsTrack(parts, { sr = SR, click = 0.3, fadeFrom = null } = {}) {
    const seconds = parts[parts.length - 1].until;
    const n = Math.round(seconds * sr), x = new Float32Array(n);
    const r = rng(5);
    let start = 0, nextBeat = 0;
    for (const p of parts) {
        const amp = (p.amp != null ? p.amp : 0.2) / Math.sqrt(p.hz.length);
        for (let i = Math.round(start * sr); i < Math.min(n, Math.round(p.until * sr)); i++) {
            const t = i / sr;
            let v = 0;
            for (const hz of p.hz) v += amp * Math.sin(2 * Math.PI * hz * t);
            x[i] = v + 0.01 * r();
        }
        for (nextBeat = Math.max(nextBeat, start); nextBeat < p.until; nextBeat += 60 / p.bpm) {
            const s0 = Math.round(nextBeat * sr);
            for (let k = 0; k < 300 && s0 + k < n; k++) x[s0 + k] += click * Math.exp(-k / 40) * r();
        }
        start = p.until;
    }
    if (fadeFrom != null) for (let i = Math.round(fadeFrom * sr); i < n; i++) x[i] *= Math.max(0, 1 - (i / sr - fadeFrom) / 2);
    return x;
}
const analyseX = (x, sr = SR) => AC.analyse(AC.envelopeFromChannels([x], sr));

test('changes: the sound brightening at a steady level is a change, said as brighter, with no drop or pull-back', () => {
    const a = analyseX(partsTrack([{ until: 30, hz: [110, 220], bpm: 100 }, { until: 60, hz: [1760, 2640], bpm: 100 }]));
    const near = a.changes.filter(c => Math.abs(c.ms - 30000) <= 1500);
    assert.equal(near.length, 1, JSON.stringify(a.changes));
    assert.match(near[0].what, /brighter/);
    assert.ok(near[0].changes.some(c => c.what === 'brighter' && c.amount > 1), JSON.stringify(near[0]));
    assert.equal(a.drops.length + a.pullbacks.length, 0, JSON.stringify({ d: a.drops, p: a.pullbacks }));
    assert.deepEqual(AC.pickChanges(a, 'medium').map(c => c.ms), [near[0].ms]);
});

test('changes: a steady track has none', () => {
    const a = analyseX(partsTrack([{ until: 60, hz: [220, 330], bpm: 100 }]));
    assert.equal(AC.pickChanges(a, 'high').length, 0, JSON.stringify(a.changes));
});

test('changes: sensitivity sets the score needed and caps the count per minute', () => {
    const fakeA = { durationMs: 120000, changes: [{ ms: 10000, score: 2 }, { ms: 30000, score: 1.2 }, { ms: 50000, score: 0.9 }, { ms: 70000, score: 1.5 }] };
    assert.deepEqual(AC.pickChanges(fakeA, 'low').map(c => c.ms), [10000, 70000]);
    assert.deepEqual(AC.pickChanges(fakeA, 'medium').map(c => c.ms), [10000, 30000, 70000]);
    assert.deepEqual(AC.pickChanges(fakeA, 'high').map(c => c.ms), [10000, 30000, 50000, 70000]);
    // Two minutes at Few allows two; with three strong ones the weakest goes.
    const many = { ...fakeA, changes: fakeA.changes.concat([{ ms: 90000, score: 1.8 }]) };
    assert.deepEqual(AC.pickChanges(many, 'low').map(c => c.ms), [10000, 90000]);
});

test('sweeps: brightening by octaves over 20 s at a steady level is a build', () => {
    const sr = 16000, n = sr * 50, x = new Float32Array(n), r = rng(3);
    let ph = 0;
    for (let i = 0; i < n; i++) {
        const t = i / sr;
        const hz = t < 15 ? 150 : t < 35 ? 150 * Math.pow(2, 4 * (t - 15) / 20) : 2400;
        ph += 2 * Math.PI * hz / sr;
        x[i] = 0.2 * Math.sin(ph) + 0.01 * r();
    }
    const a = analyseX(x, sr);
    const sweep = a.builds.find(b => b.sweep);
    assert.ok(sweep, JSON.stringify(a.builds));
    assert.ok(sweep.startMs >= 12000 && sweep.startMs <= 21000 && sweep.endMs >= 30000 && sweep.endMs <= 37000, JSON.stringify(sweep));
});

test('tempo per section: 120 BPM then 90 BPM, each section its own tempo and beats', () => {
    const a = analyseX(partsTrack([{ until: 50, hz: [110, 220], bpm: 120 }, { until: 100, hz: [1760, 2640], bpm: 90 }]));
    const steady = a.tempoSections.filter(s => s.bpm);
    assert.equal(steady.length, 2, JSON.stringify(a.tempoSections));
    assert.ok(Math.abs(steady[0].bpm - 120) <= 2 && Math.abs(steady[1].bpm - 90) <= 2, JSON.stringify(steady));
    assert.ok(Math.abs(steady[1].startMs - 50000) <= 2000, JSON.stringify(steady));
    assert.ok(steady.every(s => s.confidence > 0.3));
    assert.ok(Math.abs(AC.tempoAt(a, 20000) - 120) <= 2 && Math.abs(AC.tempoAt(a, 80000) - 90) <= 2);
    assert.deepEqual(AC.tempoMap(a).map(m => m.at_ms), [0, steady[1].startMs]);
    // Beats follow each section's period.
    const gaps = (from, to) => { const b = a.beats.filter(x => x.ms > from && x.ms < to).map(x => x.ms); return AC._median(b.slice(1).map((v, i) => v - b[i])); };
    assert.ok(Math.abs(gaps(5000, 45000) - 500) <= 20 && Math.abs(gaps(55000, 95000) - 667) <= 20);
});

test('tempo per section: the same tempo throughout stays one section', () => {
    const a = analyseX(partsTrack([{ until: 50, hz: [110, 220], bpm: 120 }, { until: 100, hz: [1760, 2640], bpm: 120 }]));
    assert.equal(a.tempoSections.length, 1, JSON.stringify(a.tempoSections));
    assert.equal(AC.tempoMap(a).length, 1);
});

test('tempo per section: the half/double-time check names the octave alternatives', () => {
    const x = partsTrack([{ until: 40, hz: [220], bpm: 120 }]);
    const env = AC.envelopeFromChannels([x], SR);
    const t = AC._sectionTempo(AC.onsetNovelty(env), env.hopMs);
    assert.ok(Math.abs(t.bpm - 120) <= 2, JSON.stringify(t));
    assert.deepEqual(t.alternatives.map(x => Math.round(x.bpm)), [60, 240]);
    // Equal clicks on every beat: nothing between them, no beat weaker.
    assert.ok(t.alternatives.every(x => !x.likely) && !t.octaveUnsure, JSON.stringify(t.alternatives));
    // Clicks with an equal one halfway between: maybe double time.
    const offBeats = partsTrack([{ until: 40, hz: [220], bpm: 120 }]);
    for (let k = 0; k < 80; k++) {
        const s0 = Math.round((k * 0.5 + 0.25) * SR);
        for (let i = 0; i < 300 && s0 + i < offBeats.length; i++) offBeats[s0 + i] += 0.3 * Math.exp(-i / 40) * (((i * 7919) % 13) / 6.5 - 1);
    }
    const env2 = AC.envelopeFromChannels([offBeats], SR);
    const t2 = AC._sectionTempo(AC.onsetNovelty(env2), env2.hopMs);
    const other = Math.abs(t2.bpm - 120) <= 2 ? t2.alternatives.find(x => x.bpm > 200) : t2.alternatives.find(x => x.bpm < 150);
    assert.ok(other && other.likely && t2.octaveUnsure, JSON.stringify(t2));
});

test('bursts: a choppy passage of drops and pull-backs collapses into its biggest', () => {
    const parts = [{ until: 20, hz: [220, 330], bpm: 100, amp: 0.3 }];
    for (let k = 0; k < 6; k++) parts.push({ until: 30 + k * 10, hz: [220, 330], bpm: 100, amp: k % 2 ? 0.45 : 0.06 });
    parts.push({ until: 100, hz: [220, 330], bpm: 100, amp: 0.3 });
    const a = analyseX(partsTrack(parts));
    const inside = a.drops.concat(a.pullbacks).filter(e => e.ms > 15000 && e.ms < 85000);
    assert.equal(inside.length, 1, JSON.stringify({ d: a.drops, p: a.pullbacks }));
    assert.ok(inside[0].burst && inside[0].burst.count >= 3, JSON.stringify(inside[0]));
});

test('bursts: overlapping builds keep the bigger, a build resuming after a short dip continues', () => {
    const s = AC._mergeBursts({
        drops: [], pullbacks: [],
        builds: [{ startMs: 0, endMs: 10000, db: 8 }, { startMs: 9000, endMs: 14000, db: 12 }, { startMs: 16000, endMs: 20000, db: 7 }, { startMs: 40000, endMs: 46000, db: 6 }],
    });
    assert.deepEqual(s.builds.map(b => [b.startMs, b.endMs]), [[9000, 20000], [40000, 46000]]);
    assert.equal(s.builds[0].db, 12);
    const kept = AC._mergeBursts({ drops: [{ ms: 15000, db: 9 }], pullbacks: [], builds: [{ startMs: 9000, endMs: 14000, db: 12 }, { startMs: 16000, endMs: 20000, db: 7 }] });
    assert.equal(kept.builds.length, 2, 'a drop between them keeps two builds');
});

test('ending: the fade at the end is the ending, not a pull-back, and is not suggested', () => {
    const a = analyseX(partsTrack([{ until: 60, hz: [220, 330], bpm: 100, amp: 0.3 }], { fadeFrom: 52 }));
    assert.ok(a.ending && Math.abs(a.ending.ms - 53000) <= 2500, JSON.stringify(a.ending));
    assert.equal(a.pullbacks.length, 0, JSON.stringify(a.pullbacks));
    assert.ok(!a.changes.some(c => c.ms > 49000), JSON.stringify(a.changes));
    const { suggestions } = AC.proposeCues(a, { pullback: { layers: [{ type: 'blackout' }] }, change: { layers: [{ type: 'blackout' }] } });
    assert.ok(!suggestions.some(s => s.at_ms > 49000), JSON.stringify(suggestions));
});

test('ending: a pull-back late in a short track that does not fall silent stays a pull-back', () => {
    const a = analyseX(partsTrack([{ until: 30, hz: [220, 330], bpm: 100, amp: 0.3 }, { until: 45, hz: [220, 330], bpm: 100, amp: 0.05 }]));
    assert.equal(a.ending, null);
    assert.ok(a.pullbacks.some(p => Math.abs(p.ms - 30000) <= 1500), JSON.stringify(a.pullbacks));
});

test('snapToHint: the strongest moment near a rough time, else a smaller change or a hit, else nothing', () => {
    const a = analyseX(partsTrack([{ until: 30, hz: [110, 220], bpm: 100 }, { until: 60, hz: [1760, 2640], bpm: 100 }]));
    const s = AC.snapToHint(a, 27000);
    assert.equal(s.kind, 'change');
    assert.ok(Math.abs(s.ms - 30000) <= 1500 && s.distanceMs === s.ms - 27000, JSON.stringify(s));
    assert.match(s.what, /brighter/);
    assert.equal(AC.snapToHint({ drops: [{ ms: 5000, db: 9 }] }, 20000), null, 'nothing within 6 s');
    const fakeA = {
        drops: [{ ms: 10000, db: 7, what: 'louder' }], pullbacks: [], builds: [],
        changes: [{ ms: 13000, score: 3, what: 'bass in' }], onsets: [{ ms: 30200, strength: 0.9 }],
        novelty: { blockMs: 100, values: Float32Array.from({ length: 300 }, (_, i) => (i === 215 ? 0.8 : 0.1)) },
    };
    assert.equal(AC.snapToHint(fakeA, 11000).kind, 'change', 'a much bigger change 2 s away beats a drop 1 s away');
    assert.equal(AC.snapToHint(fakeA, 10000, { windowMs: 2000 }).kind, 'drop');
    assert.deepEqual(AC.snapToHint(fakeA, 23000), { ms: 21500, kind: 'novelty', what: '', distanceMs: -1500 });
    // A slope running out of the window is no bump.
    const slope = { ...fakeA, novelty: { blockMs: 100, values: Float32Array.from({ length: 400 }, (_, i) => i / 300) } };
    assert.equal(AC.snapToHint(slope, 23000), null);
    assert.equal(AC.snapToHint({ ...fakeA, novelty: null }, 30000).kind, 'hit');
});

test('proposeCues: changes get their own kind; one on top of a drop gives way', () => {
    const fakeA = {
        durationMs: 120000, tempo: { bpm: null, confidence: 0 }, tempoSections: [], beats: [], onsets: [],
        drops: [{ ms: 20000, db: 9 }], pullbacks: [], builds: [],
        changes: [{ ms: 20500, score: 2, what: 'brighter' }, { ms: 60000, score: 1.5, what: 'bass in' }, { ms: 90000, score: 0.9, what: 'darker' }],
    };
    const mapping = { drop: { layers: [{ type: 'blackout' }] }, change: { layers: [{ type: 'scene', value: 'Strings', fade_ms: 500 }] } };
    const { suggestions, counts } = AC.proposeCues(fakeA, mapping);
    assert.equal(counts.change, 2, 'medium: score 1.1 and up');
    assert.deepEqual(suggestions.map(s => [s.kind, s.at_ms]), [['drop', 20000], ['change', 60000]]);
    assert.deepEqual(suggestions[1].cues, [{ at_ms: 60000, action: 'activate_scene', parameters: { scene: 'Strings', fade_ms: 500 } }]);
    assert.equal(AC.proposeCues(fakeA, { ...mapping, change: { ...mapping.change, sensitivity: 'high' } }).counts.change, 3);
    assert.deepEqual(AC.defaultMapping().change, { layers: [{ type: 'scene', value: '', fade_ms: 1000 }], sensitivity: 'medium', land: 'hit' });
});

// A verse, cut to near silence for `gap` s, then a louder, brighter part from `at`.
function dipTrack({ at = 30, gap = 3, seconds = 60 } = {}) {
    return partsTrack([
        { until: at - gap, hz: [220, 330], bpm: 100, amp: 0.12 },
        { until: at, hz: [220], bpm: 100, amp: 0.002 },
        { until: seconds, hz: [1760, 2640], bpm: 100, amp: 0.5 },
    ], { click: 0.05 });
}

test('dip: the music cutting out for a breath before a drop is found, and where it starts', () => {
    const a = analyseX(dipTrack());
    const moment = a.drops.concat(a.changes).find(e => Math.abs(e.ms - 30000) <= 1000);
    assert.ok(moment, JSON.stringify({ d: a.drops, c: a.changes, p: a.pullbacks }));
    assert.ok(moment.dip, JSON.stringify(moment));
    assert.ok(Math.abs(moment.dip.startMs - 27000) <= 600 && moment.dip.db <= -8, JSON.stringify(moment.dip));
});

test('dip: a long quiet passage before a moment is no dip', () => {
    const level = new Float32Array(400).fill(-10);
    for (let i = 150; i < 300; i++) level[i] = -40;   // 15 s quiet, then back
    assert.equal(AC._dipBefore(level, 100, 30000), null);
    for (let i = 150; i < 280; i++) level[i] = -10;   // now only 2 s quiet
    assert.deepEqual(AC._dipBefore(level, 100, 30000), { startMs: 28000, db: -30 });
});

test('dip: offered as a place to land and to snap to', () => {
    const fakeA = {
        durationMs: 120000, tempo: { bpm: null, confidence: 0 }, tempoSections: [], beats: [], onsets: [],
        drops: [{ ms: 33700, db: 12, dip: { startMs: 32300, db: -15 } }], pullbacks: [], builds: [],
        changes: [{ ms: 60000, score: 1.5, what: 'bass in', dip: { startMs: 58200, db: -12 } }, { ms: 90000, score: 1.5, what: 'darker' }],
    };
    const layers = [{ type: 'blackout' }];
    const hit = AC.proposeCues(fakeA, { drop: { layers }, change: { layers } }).suggestions.map(s => s.at_ms);
    assert.deepEqual(hit, [33700, 60000, 90000]);
    const dip = AC.proposeCues(fakeA, { drop: { layers, land: 'dip' }, change: { layers, land: 'dip' } }).suggestions;
    assert.deepEqual(dip.map(s => s.at_ms), [32300, 58200, 90000], 'a change with no dip keeps its hit');
    assert.equal(dip[0].info.ms, 33700, 'the hover still knows the hit');
    const s = AC.snapToHint(fakeA, 31500);
    assert.equal(s.kind, 'dip');
    assert.equal(s.ms, 32300);
    assert.equal(AC.snapToHint(fakeA, 34500).kind, 'drop');
});

/* ── beats, bars and phrases ── */

// A novelty curve (10 ms hops) with an impulse on each beat time (ms).
function impulses(beatsMs, ms) {
    const n = Math.round(ms / 10), o = new Float32Array(n);
    for (const b of beatsMs) { const i = Math.round(b / 10); if (i < n) { o[i] = 1; if (i + 1 < n) o[i + 1] = 0.4; } }
    return o;
}

test('trackSectionBeats: one chain through a tempo push, no stutter at the seam', () => {
    // 120 BPM for 20 s, then 132 BPM (10% faster) for 20 s.
    const beats = [];
    for (let t = 250; t < 20000; t += 500) beats.push(t);
    for (let t = beats[beats.length - 1] + 60000 / 132; t < 40000; t += 60000 / 132) beats.push(Math.round(t));
    const curve = impulses(beats, 40000);
    const secs = [{ startMs: 0, endMs: 20000, periodMs: 500 }, { startMs: 20000, endMs: 40000, periodMs: 60000 / 132 }];
    const out = AC.trackSectionBeats(curve, 10, secs);
    const onBeat = out.filter(b => beats.some(x => Math.abs(x - b.ms) <= 20)).length;
    assert.ok(onBeat >= out.length - 1, `${onBeat}/${out.length} on the beats`);
    const ibi = out.slice(1).map((b, i) => b.ms - out[i].ms);
    assert.ok(ibi.every(v => v > 400 && v < 560), JSON.stringify(ibi.filter(v => v <= 400 || v >= 560)));
    assert.deepEqual([...new Set(out.map(b => b.section))], [0, 1]);
});

test('trackSectionBeats: a big tempo change starts afresh without a doubled beat', () => {
    const beats = [];
    for (let t = 100; t < 20000; t += 500) beats.push(t);
    for (let t = 20300; t < 40000; t += 750) beats.push(t);                 // 120 → 80 BPM
    const out = AC.trackSectionBeats(impulses(beats, 40000), 10,
        [{ startMs: 0, endMs: 20000, periodMs: 500 }, { startMs: 20000, endMs: 40000, periodMs: 750 }]);
    const ibi = out.slice(1).map((b, i) => b.ms - out[i].ms);
    assert.ok(ibi.every(v => v >= 250), 'no two beats closer than half a beat');
    assert.ok(out.filter(b => beats.some(x => Math.abs(x - b.ms) <= 20)).length >= out.length - 2);
});

test('trackBeats: a stretch with nothing in it does not cut the beats before it loose', () => {
    // Clicks for 10 s, 4 s of silence, clicks again: the first stretch's
    // beats still sit on its clicks (not on a grid counted back from later).
    const beats = [];
    for (let t = 130; t < 10000; t += 500) beats.push(t);
    for (let t = 14130 + 170; t < 30000; t += 500) beats.push(t);             // the phase moves by 170 ms
    const out = AC.trackBeats(impulses(beats, 30000), 10, 500);
    const early = out.filter(ms => ms < 9800);
    const on = early.filter(ms => beats.some(x => Math.abs(x - ms) <= 20)).length;
    assert.ok(on >= early.length - 1, `${on}/${early.length} early beats on the clicks`);
});

test('barPhase: the beat of four with the most low-band hits and colour change starts the bar', () => {
    const n = 32;
    const low = Array.from({ length: n }, (_, k) => (k % 4 === 1 || k % 4 === 3 ? 1 : 0.2));   // kick on 1 and 3 ...
    const change = Array.from({ length: n }, (_, k) => (k % 4 === 1 ? 1 : 0.1));             // ... the chord moves on 1
    assert.deepEqual(AC.barPhase({ low, change }, 0, n).phase, 1);
    assert.deepEqual(AC.barPhase({ low, change }, 0, n, { change: 0 }).phase % 2, 1, 'kick alone: 1 or 3');
});

test('analyse: bars start where the kick lands and the chord changes, not on the pickup', () => {
    // 120 BPM, a pickup beat at 0 s, bars from 0.5 s. Kick (60 Hz) on beats
    // 1 and 3, a hat (a noise burst) on 2 and 4, and a pad that changes chord (low
    // and high) at each bar.
    const sr = 16000, secs = 40, n = secs * sr, x = new Float32Array(n), r = rng(3);
    const barMs = (k) => 500 + 2000 * k;
    for (let i = 0; i < n; i++) {
        const t = i / sr, bar = Math.floor((t - 0.5) / 2);
        const pad = bar < 0 || bar % 2 === 0 ? [220, 277] : [880, 1109];
        x[i] = 0.05 * (Math.sin(2 * Math.PI * pad[0] * t) + Math.sin(2 * Math.PI * pad[1] * t)) + 0.005 * r();
    }
    for (let k = 0; k * 0.5 < secs - 0.3; k++) {
        const s0 = Math.round(k * 0.5 * sr), kick = (k - 1) % 2 === 0 || k === 0;
        for (let j = 0; j < 2400 && s0 + j < n; j++) {
            const tt = j / sr;
            x[s0 + j] += kick ? 0.6 * Math.exp(-tt * 18) * Math.sin(2 * Math.PI * 60 * tt) : 0.3 * Math.exp(-tt * 60) * r();
        }
    }
    const a = analyseX(x, sr);
    assert.ok(a.beats.length > 60, `${a.beats.length} beats`);
    const bars = [];
    for (let k = 0; barMs(k) < secs * 1000 - 1000; k++) bars.push(barMs(k));
    const inner = a.downbeats.filter(ms => ms > 3000 && ms < secs * 1000 - 3000);
    const onBar = inner.filter(ms => bars.some(b => Math.abs(b - ms) <= 40)).length;
    assert.ok(onBar >= inner.length * 0.9, `${onBar}/${inner.length} downbeats on the bars: ${inner.slice(0, 6)}`);
    // Phrases are four bars.
    const p = a.phrases.filter(ph => ph.bars === 4);
    assert.ok(p.length >= 3, JSON.stringify(a.phrases));
    assert.ok(Math.abs(p[1].startMs - p[0].startMs - 8000) <= 60);
});

// Beats with a bar phase given by low-band spikes (no timbre), for bars and phrases.
function meterFixture(nBeats, phase, periodMs = 500) {
    const beats = Array.from({ length: nBeats }, (_, k) => ({ ms: 200 + k * periodMs, index: k, section: 0 }));
    const n = Math.round((200 + nBeats * periodMs) / 10) + 10;
    const low = new Float32Array(n);
    beats.forEach((b, k) => { low[Math.round(b.ms / 10)] = k % 4 === phase ? 1 : 0.2; });
    const env = { hopMs: 10, rms: new Float32Array(n), flux: { low, mid: low, high: low }, timbre: null };
    return { beats, env, secs: [{ startMs: 0, endMs: n * 10, periodMs }] };
}

test('barsAndPhrases: bars from the accents, phrases of four bars, numbered', () => {
    const { beats, env, secs } = meterFixture(40, 2);
    const m = AC.barsAndPhrases(beats, env, secs);
    assert.deepEqual(beats.slice(0, 7).map(b => b.beatInBar), [2, 3, 0, 1, 2, 3, 0]);
    assert.equal(m.downbeats[0], beats[2].ms);
    assert.deepEqual(m.phrases.map(p => p.bars), [4, 4, 2]);
    assert.equal(m.phrases[1].startMs, beats[18].ms);
    assert.ok(beats[18].phraseStart && !beats[22].phraseStart);
    assert.equal(beats[26].barInPhrase, 2);
});

test('barsAndPhrases: a section moment on a beat starts a bar and a phrase there', () => {
    const { beats, env, secs } = meterFixture(40, 0);
    const m = AC.barsAndPhrases(beats, env, secs, { restartAt: [beats[10].ms + 30] });
    assert.ok(beats[10].downbeat && beats[10].phraseStart, 'the moment is a one');
    assert.ok(beats[8].downbeat && beats[14].downbeat && !beats[12].downbeat, 'bars count on from it');
    assert.equal(m.phrases[0].bars, 3);
    assert.equal(m.phrases[1].startMs, beats[10].ms);
});

test('beatMap and onLevel: beats, downbeats and phrase starts', () => {
    const { beats, env, secs } = meterFixture(40, 0);
    AC.barsAndPhrases(beats, env, secs);
    const map = AC.beatMap({ beats });
    assert.equal(map.beats.length, 40);
    assert.deepEqual(map.downbeats.slice(0, 3), [beats[0].ms, beats[4].ms, beats[8].ms]);
    assert.deepEqual(map.phrases.slice(0, 2), [beats[0].ms, beats[16].ms]);
    const at = (every) => beats.filter(b => AC.onLevel(b, every)).map(b => b.index);
    assert.deepEqual(at(2).slice(0, 4), [0, 2, 4, 6]);
    assert.deepEqual(at(4).slice(0, 3), [0, 4, 8]);
    assert.deepEqual(at(8).slice(0, 3), [0, 8, 16]);
    assert.deepEqual(at(16).slice(0, 2), [0, 16]);
    // Older analyses without bar numbers count by index.
    assert.ok(AC.onLevel({ index: 6 }, 2) && !AC.onLevel({ index: 6, downbeat: false }, 4));
});

test('tempoMap: each stretch at the tempo its beats run', () => {
    const a = analyseX(partsTrack([{ until: 60, hz: [110, 220], bpm: 123 }]));
    const m = AC.tempoMap(a);
    assert.equal(m.length, 1);
    assert.ok(Math.abs(m[0].bpm - 123) <= 0.3, JSON.stringify(m));
});

test('songContextAt: tempo, where the moment sits, and nearby moments nearest first', () => {
    const analysis = {
        durationMs: 120000,
        tempoSections: [{ startMs: 0, endMs: 60000, bpm: 77 }, { startMs: 60000, endMs: 120000, bpm: 128 }],
        drops: [{ ms: 31800, db: 13, what: 'strings come in' }, { ms: 90000, db: 9, what: 'bass' }],
        pullbacks: [{ ms: 50000, db: -8, what: 'drums drop out' }],
        changes: [{ ms: 20000, score: 1, what: 'the sound brightens' }],
        builds: [{ startMs: 25000, endMs: 31700, db: 6, what: 'rising' }],
        ending: { ms: 115000, db: -20 },
    };
    const atDrop = AC.songContextAt(analysis, 32500);
    assert.equal(atDrop.tempo_bpm, 77);
    assert.equal(atDrop.duration_ms, 120000);
    assert.equal(atDrop.section, 'just after a drop');
    assert.deepEqual(atDrop.moments.map(m => m.kind), ['drop', 'build', 'change', 'pullback']);
    assert.deepEqual(atDrop.moments[0], { kind: 'drop', at_ms: 31800, what: 'strings come in', db: 13 });
    assert.equal(atDrop.moments[1].end_ms, 31700);

    assert.equal(AC.songContextAt(analysis, 28000).section, 'inside a build');
    assert.equal(AC.songContextAt(analysis, 28000).moments[0].kind, 'build');
    assert.equal(AC.songContextAt(analysis, 89000).section, 'just before a drop');
    assert.equal(AC.songContextAt(analysis, 116000).section, 'the ending');
    assert.equal(AC.songContextAt(analysis, 70000).section, undefined);
    assert.equal(AC.songContextAt(analysis, 70000).tempo_bpm, 128);
    assert.equal(AC.songContextAt(analysis, 32500, { max: 2 }).moments.length, 2);
    assert.deepEqual(AC.songContextAt({}, 1000), { tempo_bpm: null, duration_ms: null, moments: [] });
});

/* ── a song that starts later than the timeline ── */

test('shiftAnalysis: every moment moves by the offset; spans and the original stay', () => {
    const a = riserDropTrack();
    const before = JSON.stringify(a);
    const s = AC.shiftAnalysis(a, 10000);
    assert.equal(JSON.stringify(a), before, 'the analysis itself is not changed');
    assert.equal(s.durationMs, a.durationMs + 10000);
    assert.equal(s.offsetMs, 10000);
    assert.equal(s.hopMs, a.hopMs);
    assert.deepEqual(s.drops.map(d => d.ms), a.drops.map(d => d.ms + 10000));
    assert.deepEqual(s.builds.map(b => [b.startMs, b.endMs]), a.builds.map(b => [b.startMs + 10000, b.endMs + 10000]));
    assert.deepEqual(s.beats.map(b => b.ms), a.beats.map(b => b.ms + 10000));
    assert.deepEqual(s.onsets.map(o => o.ms), a.onsets.map(o => o.ms + 10000));
    assert.deepEqual(s.downbeats, a.downbeats.map(ms => ms + 10000));
    assert.deepEqual(s.tempoSections.map(x => [x.startMs, x.endMs, x.bpm]), a.tempoSections.map(x => [x.startMs + 10000, x.endMs + 10000, x.bpm]));
    assert.equal(s.novelty.startMs, 10000);
    assert.equal(s.novelty.blockMs, a.novelty.blockMs);
    assert.equal(s.novelty.values, a.novelty.values, 'the curve is shared, not copied');
    // Offset 0 (or none) is the analysis itself.
    assert.equal(AC.shiftAnalysis(a, 0), a);
    assert.equal(AC.shiftAnalysis(null, 5000), null);
});

test('shiftAnalysis: suggestions, snapping, context and beat maps come out in timeline time', () => {
    const a = riserDropTrack();
    const s = AC.shiftAnalysis(a, 10000);
    const atMs = (r) => r.suggestions.map(x => [x.kind, x.at_ms]);
    assert.deepEqual(atMs(AC.proposeCues(s, AC.defaultMapping())),
        atMs(AC.proposeCues(a, AC.defaultMapping())).map(([k, ms]) => [k, ms + 10000]));
    const hit = AC.snapToHint(a, 19000), hitS = AC.snapToHint(s, 29000);
    assert.ok(hit, 'the drop snaps');
    assert.deepEqual(hitS, { ...hit, ms: hit.ms + 10000 });
    assert.deepEqual(AC.beatMap(s).beats, AC.beatMap(a).beats.map(ms => ms + 10000));
    assert.deepEqual(AC.tempoMap(s), AC.tempoMap(a).map(x => ({ ...x, at_ms: x.at_ms + 10000 })));
    assert.equal(AC.tempoAt(s, 25000), AC.tempoAt(a, 15000));
    const ctx = AC.songContextAt(s, 30000), ctxA = AC.songContextAt(a, 20000);
    assert.deepEqual(ctx.moments.map(m => m.at_ms ?? m.ms), ctxA.moments.map(m => (m.at_ms ?? m.ms) + 10000));
});

test('snapToHint: the novelty fallback honours where the curve starts', () => {
    const values = new Float32Array(200);
    values[50] = 1;                                     // a bump 5 s into the song
    const base = { drops: [], pullbacks: [], builds: [], changes: [], onsets: [], novelty: { blockMs: 100, values } };
    assert.equal(AC.snapToHint(base, 5200).ms, 5000);
    assert.equal(AC.snapToHint(AC.shiftAnalysis({ ...base, durationMs: 20000, beats: [], downbeats: [] }, 8000), 13200).ms, 13000);
});
