// Tests for static/js/show_waveform.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const SW = require(path.join(__dirname, '..', '..', 'static', 'js', 'show_waveform.js'));

const arr = (f32) => Array.from(f32, v => Math.round(v * 1000) / 1000);

test('key: one per timeline and song version', () => {
    assert.equal(SW.key(7, 'abc-12'), '7|abc-12');
    assert.equal(SW.key('7', null), '7|');
    assert.notEqual(SW.key(7, 'a'), SW.key(7, 'b'));
});

test('levels: uses RMS scaled to the loudest bucket', () => {
    const lv = SW.levels([{ peak: 1, rms: 0.1 }, { peak: 1, rms: 0.4 }, { peak: 0.9, rms: 0.2 }]);
    assert.deepEqual(arr(lv), [0.25, 1, 0.5]);
});

test('levels: takes [peak, rms] pairs too', () => {
    assert.deepEqual(arr(SW.levels([[0.5, 0.2], [0.8, 0.1]])), [1, 0.5]);
});

test('levels: falls back to peaks when the song has no RMS', () => {
    assert.deepEqual(arr(SW.levels([{ peak: 0.2, rms: 0 }, { peak: 0.4 }])), [0.5, 1]);
});

test('levels: silence, junk and nothing stay at 0', () => {
    assert.deepEqual(arr(SW.levels([{ peak: 0, rms: 0 }, null, { peak: NaN, rms: 'x' }])), [0, 0, 0]);
    assert.equal(SW.levels(undefined).length, 0);
    assert.equal(SW.levels([]).length, 0);
});

test('columns: one bucket per column maps straight across', () => {
    const lv = Float32Array.from([0.1, 0.2, 0.3, 0.4]);
    const out = SW.columns(lv, { resolutionMs: 50, durationMs: 200, width: 4 });
    assert.deepEqual(arr(out), [0.1, 0.2, 0.3, 0.4]);
});

test('columns: many buckets per column keep the loudest', () => {
    const lv = Float32Array.from([0.1, 0.9, 0.2, 0.3, 0.05, 0.6]);
    const out = SW.columns(lv, { resolutionMs: 50, durationMs: 300, width: 2 });
    assert.deepEqual(arr(out), [0.9, 0.6]);
});

test('columns: fewer buckets than columns repeat each bucket', () => {
    const lv = Float32Array.from([0.2, 0.8]);
    const out = SW.columns(lv, { resolutionMs: 100, durationMs: 200, width: 4 });
    assert.deepEqual(arr(out), [0.2, 0.2, 0.8, 0.8]);
});

test('columns: a song that starts later leaves the lead-in silent', () => {
    // 4 s timeline, song starts at 2 s and lasts 2 s.
    const lv = Float32Array.from([0.5, 1]);
    const out = SW.columns(lv, { resolutionMs: 1000, offsetMs: 2000, durationMs: 4000, width: 4 });
    assert.deepEqual(arr(out), [0, 0, 0.5, 1]);
});

test('columns: a timeline longer than its song is silent after the song ends', () => {
    const lv = Float32Array.from([0.5, 1]);
    const out = SW.columns(lv, { resolutionMs: 1000, durationMs: 4000, width: 4 });
    assert.deepEqual(arr(out), [0.5, 1, 0, 0]);
});

test('columns: a song longer than the timeline is cut at the end', () => {
    const lv = Float32Array.from([0.1, 0.2, 0.3, 0.4]);
    const out = SW.columns(lv, { resolutionMs: 1000, durationMs: 2000, width: 2 });
    assert.deepEqual(arr(out), [0.1, 0.2]);
});

test('columns: an offset that falls inside a column still finds the song', () => {
    // Song starts at 1.5 s: column 1 (1–2 s) covers its first bucket.
    const lv = Float32Array.from([0.7, 0.3]);
    const out = SW.columns(lv, { resolutionMs: 1000, offsetMs: 1500, durationMs: 4000, width: 4 });
    assert.deepEqual(arr(out), [0, 0.7, 0.7, 0.3]);
});

test('columns: no width, duration, resolution or levels draws nothing', () => {
    const lv = Float32Array.from([1]);
    assert.equal(SW.columns(lv, { resolutionMs: 50, durationMs: 100, width: 0 }).length, 0);
    assert.deepEqual(arr(SW.columns(lv, { resolutionMs: 50, durationMs: 0, width: 2 })), [0, 0]);
    assert.deepEqual(arr(SW.columns(lv, { resolutionMs: 0, durationMs: 100, width: 2 })), [0, 0]);
    assert.deepEqual(arr(SW.columns(new Float32Array(0), { resolutionMs: 50, durationMs: 100, width: 2 })), [0, 0]);
    assert.equal(SW.columns(null).length, 0);
});

test('columns: an 11:40 song at 50 ms across 1000 px is fast and full', () => {
    const n = 14000;
    const lv = new Float32Array(n).map((_, i) => (i % 100) / 100);
    const t = process.hrtime.bigint();
    const out = SW.columns(lv, { resolutionMs: 50, durationMs: n * 50, width: 1000 });
    const ms = Number(process.hrtime.bigint() - t) / 1e6;
    assert.equal(out.length, 1000);
    assert.ok(out.every(v => v > 0));
    assert.ok(ms < 50, `took ${ms} ms`);
});

test('cueXs: cue positions in pixels, edges and doubles left out', () => {
    const cues = [{ at_ms: 0 }, { at_ms: 2500 }, { at_ms: 2501 }, { at_ms: 5000 }, { at_ms: 9000 }, { at_ms: 10000 }, { at_ms: 12000 }];
    assert.deepEqual(SW.cueXs(cues, 10000, 100), [25, 50, 90, 99]);
    assert.deepEqual(SW.cueXs(cues, 0, 100), []);
    assert.deepEqual(SW.cueXs(null, 10000, 100), []);
});

test('flag: where the next cue stands, flipped near the right edge', () => {
    assert.deepEqual(SW.flag(2500, 10000), { pct: 25, flip: false });
    assert.deepEqual(SW.flag(9000, 10000), { pct: 90, flip: true });
    assert.deepEqual(SW.flag(10000, 10000), { pct: 100, flip: true });
    assert.equal(SW.flag(0, 10000), null);
    assert.equal(SW.flag(12000, 10000), null);
    assert.equal(SW.flag(2500, 0), null);
    assert.equal(SW.flag(null, 10000), null);
});

test('flag: flips only when the label would not fit on the right', () => {
    // 80% across 300 px: 240 + 7 + 78 = 325 > 300, so it flips; on 1000 px it fits.
    assert.equal(SW.flag(8000, 10000, { widthPx: 300, labelPx: 78 }).flip, true);
    assert.equal(SW.flag(8000, 10000, { widthPx: 1000, labelPx: 78 }).flip, false);
    assert.equal(SW.flag(2000, 10000, { widthPx: 300, labelPx: 78 }).flip, false);
});
