// Tests for static/js/audio_cues.js. Run: node --test control-server/tests/js/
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

test('envelopeFromChannels: one frame per hop, RMS of a constant', () => {
    const x = new Float32Array(SR).fill(0.5);
    const env = AC.envelopeFromChannels([x], SR, 10);
    assert.equal(env.rms.length, 100);
    assert.equal(env.hopMs, 10);
    assert.ok(Math.abs(env.rms[50] - 0.5) < 1e-6);
    assert.ok(env.hp[50] < 1e-6, 'a constant has no high-pass energy');
});

test('envelopeFromChannels: averages channels to mono', () => {
    const a = new Float32Array(800).fill(1), b = new Float32Array(800).fill(-1);
    const env = AC.envelopeFromChannels([a, b], SR, 10);
    assert.ok(env.rms[3] < 1e-6, 'opposite channels cancel');
});

test('envelopeFromPeaks: accepts objects and pairs, no high-pass band', () => {
    const a = AC.envelopeFromPeaks([{ peak: 0.9, rms: 0.4 }, { peak: 0.2, rms: 0.1 }], 50);
    const b = AC.envelopeFromPeaks([[0.9, 0.4], [0.2, 0.1]], 50);
    assert.deepEqual(Array.from(a.rms).map(v => +v.toFixed(3)), [0.4, 0.1]);
    assert.deepEqual(Array.from(b.rms).map(v => +v.toFixed(3)), [0.4, 0.1]);
    assert.equal(a.hp, null);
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
    assert.ok(loudIn.every(ms => ms > 12000 && ms < 34500), 'only the build/drop part is loud');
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
    assert.deepEqual(drop.cues, [{ at_ms: 20000, action: 'activate_scene', parameters: { scene: 'Full' } }]);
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
    const stop = AC.cuesFor({ type: 'stop_effect', value: '' }, 1000, null);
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
