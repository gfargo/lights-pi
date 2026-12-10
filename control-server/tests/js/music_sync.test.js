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

test('plan: small drift is left alone, at normal speed', () => {
    // Poll timing and the element's coarse clock wobble by tens of ms; a
    // rate change to chase that would time-stretch (crunch) the music.
    for (const audioMs of [10030, 9965, 10100, 9800, 10000 + MS.SEEK_MS, 10000 - MS.SEEK_MS]) {
        assert.deepEqual(MS.plan(state({ audioMs })), { action: 'none' }, `audioMs ${audioMs}`);
    }
});

test('plan: never changes the speed, and puts a nudged one back to normal', () => {
    assert.deepEqual(MS.plan(state({ audioMs: 10100, rate: 0.97 })), { action: 'rate', rate: 1 });
    assert.deepEqual(MS.plan(state({ audioMs: 10000, rate: 1.03 })), { action: 'rate', rate: 1 });
    for (const audioMs of [9000, 9800, 10000, 10200, 11000]) {
        const r = MS.plan(state({ audioMs }));
        assert.ok(r.rate === undefined || r.rate === 1, `audioMs ${audioMs}: ${JSON.stringify(r)}`);
    }
});

test('plan: a real gap (a jump on the lights, a stall) seeks, then lets it settle', () => {
    assert.deepEqual(MS.plan(state({ audioMs: 10000, lightsMs: 25000 })), { action: 'seek', at: 25, rate: 1 });
    assert.deepEqual(MS.plan(state({ audioMs: 10000, lightsMs: 25000, sinceSeekMs: 200 })), { action: 'none' });
    assert.deepEqual(MS.plan(state({ audioMs: 10000, lightsMs: 25000, seeking: true })), { action: 'none' });
});

test('plan: leaves the song alone while the virtual rig plays it', () => {
    assert.deepEqual(MS.plan(state({ other: true, lightsMs: null })), { action: 'none' });
    assert.deepEqual(MS.plan(state({ other: true, audioMs: 0 })), { action: 'none' });
});

test('plan: while a press waits for the Pi the song is left alone, not started, paused or pulled back', () => {
    assert.deepEqual(MS.plan(state({ held: true, audioPaused: true })), { action: 'none' });          // Go: not yet
    assert.deepEqual(MS.plan(state({ held: true, lightsMs: null })), { action: 'none' });
    assert.deepEqual(MS.plan(state({ held: true, audioMs: 10000, lightsMs: 25000 })), { action: 'none' });   // Jump: old clock
    assert.deepEqual(MS.plan(state({ held: false, audioPaused: true })).action, 'play');
});

test('fromPoll: a poll that agrees with the estimate keeps it', () => {
    assert.equal(MS.fromPoll(10000, 10000, 40), null);
    assert.equal(MS.fromPoll(10040, 10000, 40), null);
    assert.equal(MS.fromPoll(10000 - MS.REANCHOR_MS, 10000, 40), null);
    assert.equal(MS.fromPoll(10000 + 40 + MS.REANCHOR_MS, 10000, 40), null);
});

test('fromPoll: a slow answer does not pull the clock back by its delay', () => {
    // The Pi answered 600 ms after the request: its 10 s is up to 600 ms old.
    assert.equal(MS.fromPoll(10550, 10000, 600), null);
    // Taken as "now" before, it moved the clock (and the song) back 550 ms.
});

test('fromPoll: a real change moves the clock to the middle of the window', () => {
    assert.equal(MS.fromPoll(10000, 25000, 40), 25020);     // jumped from another device
    assert.equal(MS.fromPoll(25000, 10000, 100), 10050);    // jumped back
    assert.equal(MS.fromPoll(null, 10000, 100), 10050);     // nothing to keep
    assert.equal(MS.fromPoll(10000, 11000, undefined), 11000);
    assert.equal(MS.fromPoll(10000, undefined, 40), null);
});

test('pollVerdict: one stray poll never moves the clock; a second one in a row does', () => {
    assert.deepEqual(MS.pollVerdict(10000, 10000, 40, false), { keep: true });
    assert.deepEqual(MS.pollVerdict(10000, 10600, 40, false), { wait: true });
    assert.deepEqual(MS.pollVerdict(10000, 10600, 40, true), { to: 10620 });
});

test('pollVerdict: a big jump (from another device) moves it at once', () => {
    assert.deepEqual(MS.pollVerdict(10000, 25000, 40, false), { to: 25020 });
    assert.deepEqual(MS.pollVerdict(null, 25000, 40, false), { to: 25020 });
});

test('plan: in a lead-in (before the song starts) the song waits, then starts at 0', () => {
    assert.deepEqual(MS.plan(state({ lightsMs: -4000, audioPaused: true, audioMs: 0 })), { action: 'none' });
    assert.deepEqual(MS.plan(state({ lightsMs: -4000, audioMs: 3000 })), { action: 'pause' });   // jumped back into it
    assert.deepEqual(MS.plan(state({ lightsMs: 20, audioPaused: true, audioMs: 0 })), { action: 'play', at: 0.02, rate: 1 });
});

test('closeEnough: a paused song near its spot plays on without a seek', () => {
    assert.equal(MS.closeEnough(61200, 61000), true);
    assert.equal(MS.closeEnough(61000, 61300), true);
    assert.equal(MS.closeEnough(61000, 61301), false);
    assert.equal(MS.closeEnough(0, 5000), false);
    assert.equal(MS.closeEnough(NaN, 0), false);
});

test('plan: a song that ended a moment before the lights is left done, not started over from 0:00', () => {
    // The 9 Dec rehearsal: Angel Mommy's song ended ~150 ms ahead of the
    // lights; plan said play, and play() on an ended element restarts it.
    const ended = { audioPaused: true, ended: true, audioMs: 333251, durationMs: 333251 };
    assert.deepEqual(MS.plan(state({ ...ended, lightsMs: 333100 })), { action: 'none' });
    assert.deepEqual(MS.plan(state({ ...ended, lightsMs: 332951 })), { action: 'none' });   // SEEK_MS from the end
    // Jumped back into the song after it ended: it plays from the lights' place.
    assert.deepEqual(MS.plan(state({ ...ended, lightsMs: 200000 })), { action: 'play', at: 200, rate: 1 });
});

test('every MusicSync function the pages call exists', () => {
    // show.html called MusicSync.keepAnchor for a week after it was removed:
    // each status poll during a running timeline threw, and the page stopped
    // taking in the Pi's state until the timeline ended.
    const fs = require('node:fs');
    const root = path.join(__dirname, '..', '..', 'templates');
    for (const page of ['index.html', 'show.html']) {
        const src = fs.readFileSync(path.join(root, page), 'utf8');
        for (const [, name] of src.matchAll(/MusicSync\.(\w+)/g)) {
            assert.ok(name in MS, `${page} uses MusicSync.${name}, which music_sync.js doesn't export`);
        }
    }
});
