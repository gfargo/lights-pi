// Tests for static/js/music_sync.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const MS = require(path.join(__dirname, '..', '..', 'static', 'js', 'music_sync.js'));

const state = (extra = {}) => ({
    enabled: true, lightsMs: 10000, lightsPaused: false,
    audioMs: 10000, audioPaused: false, seeking: false, ready: true,
    durationMs: 60000, rate: 1, sinceSeekMs: Infinity, other: false, ...extra,
});

test('startAt: offset in seconds, null past the end or when negative', () => {
    assert.equal(MS.startAt(0, 60000), 0);
    assert.equal(MS.startAt(309104, 396005), 309.104);
    assert.equal(MS.startAt(60000, 60000), null);
    assert.equal(MS.startAt(70000, 60000), null);
    assert.equal(MS.startAt(-5, 60000), null);
    assert.equal(MS.startAt(5000, NaN), 5);             // duration unknown yet
    assert.equal(MS.startAt(null, 60000), null);
});

test('plan: starts the song at the lights position when they run', () => {
    assert.deepEqual(MS.plan(state({ audioPaused: true, audioMs: 0, lightsMs: 309104, durationMs: 396005 })),
        { action: 'play', at: 309.104, rate: 1 });
});

test('plan: waits for metadata before doing anything', () => {
    assert.deepEqual(MS.plan(state({ ready: false, audioPaused: true })), { action: 'none' });
});

test('plan: pauses when the lights stop, pause, or the toggle goes off', () => {
    assert.deepEqual(MS.plan(state({ lightsMs: null })), { action: 'pause' });
    assert.deepEqual(MS.plan(state({ lightsPaused: true })), { action: 'pause' });
    assert.deepEqual(MS.plan(state({ enabled: false })), { action: 'pause' });
    // Already paused: nothing to do.
    assert.deepEqual(MS.plan(state({ lightsMs: null, audioPaused: true })), { action: 'none' });
});

test('plan: past the end of the song it stops and does not restart', () => {
    assert.deepEqual(MS.plan(state({ lightsMs: 61000, audioMs: 60000 })), { action: 'pause' });
    assert.deepEqual(MS.plan(state({ lightsMs: 61000, audioPaused: true })), { action: 'none' });
});

test('plan: in step within the dead band', () => {
    assert.deepEqual(MS.plan(state({ audioMs: 10030 })), { action: 'none' });
    assert.deepEqual(MS.plan(state({ audioMs: 9965 })), { action: 'none' });
});

test('plan: small drift nudges the rate, toward the lights', () => {
    const ahead = MS.plan(state({ audioMs: 10100 }));          // song ahead → slow down
    assert.equal(ahead.action, 'rate');
    assert.ok(ahead.rate < 1 && ahead.rate >= 1 - MS.MAX_NUDGE);
    const behind = MS.plan(state({ audioMs: 9800 }));          // song behind → speed up
    assert.equal(behind.action, 'rate');
    assert.ok(behind.rate > 1 && behind.rate <= 1 + MS.MAX_NUDGE);
    // Same rate already set: nothing to do.
    assert.deepEqual(MS.plan(state({ audioMs: 10100, rate: ahead.rate })), { action: 'none' });
    // Back in the dead band: return to normal speed.
    assert.deepEqual(MS.plan(state({ audioMs: 10010, rate: 0.97 })), { action: 'rate', rate: 1 });
});

test('plan: big drift (a jump on the lights) seeks, then lets it settle', () => {
    assert.deepEqual(MS.plan(state({ audioMs: 10000, lightsMs: 25000 })), { action: 'seek', at: 25, rate: 1 });
    assert.deepEqual(MS.plan(state({ audioMs: 10000, lightsMs: 25000, sinceSeekMs: 200 })), { action: 'none' });
    assert.deepEqual(MS.plan(state({ audioMs: 10000, lightsMs: 25000, seeking: true })), { action: 'none' });
});

test('plan: leaves the song alone while the virtual rig plays it', () => {
    assert.deepEqual(MS.plan(state({ other: true, lightsMs: null })), { action: 'none' });
    assert.deepEqual(MS.plan(state({ other: true, audioMs: 0 })), { action: 'none' });
});

test('nudgeRate: clamped and symmetric', () => {
    assert.equal(MS.nudgeRate(0), 1);
    assert.equal(MS.nudgeRate(MS.DEAD_MS), 1);
    assert.equal(MS.nudgeRate(5000), 1 - MS.MAX_NUDGE);
    assert.equal(MS.nudgeRate(-5000), 1 + MS.MAX_NUDGE);
    assert.equal(MS.nudgeRate(100), 0.95);     // 100 ms / 2000 = 0.05, the cap
    assert.equal(MS.nudgeRate(-60), 1.03);
});
