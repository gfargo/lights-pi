// Tests for static/js/song_shift.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const SS = require(path.join(__dirname, '..', '..', 'static', 'js', 'song_shift.js'));

const cues = [
    { key: 'a', at_ms: 0, action: 'stop_effect', parameters: {} },
    { key: 'b', at_ms: 5, action: 'activate_scene', parameters: { scene: 'Golden Hour' } },
    { key: 'c', at_ms: 93500, action: 'apply_palette', parameters: { palette: 'SW Party' } },
];

test('shift: every cue moves later by the same amount, nothing else changes', () => {
    const { cues: out, clamped } = SS.shift(cues, 2500);
    assert.deepEqual(out.map(c => c.at_ms), [2500, 2505, 96000]);
    assert.equal(clamped, 0);
    assert.deepEqual(out.map(c => c.key), ['a', 'b', 'c']);
    assert.deepEqual(out[1].parameters, { scene: 'Golden Hour' });
    assert.equal(cues[0].at_ms, 0, 'the input is left alone');
});

test('shift: earlier, and cues that would go before 0:00 land on it', () => {
    const { cues: out, clamped } = SS.shift(cues, -1000);
    assert.deepEqual(out.map(c => c.at_ms), [0, 0, 92500]);
    assert.equal(clamped, 2);
});

test('shift: a cue exactly at the amount lands on 0:00 without counting as clamped', () => {
    const { cues: out, clamped } = SS.shift([{ at_ms: 1000 }], -1000);
    assert.equal(out[0].at_ms, 0);
    assert.equal(clamped, 0);
});

test('shift: rounds to whole milliseconds, and an empty list stays empty', () => {
    assert.equal(SS.shift([{ at_ms: 10 }], 0.6).cues[0].at_ms, 11);
    assert.deepEqual(SS.shift([], 500), { cues: [], clamped: 0 });
    assert.deepEqual(SS.shift(null, 500), { cues: [], clamped: 0 });
});

test('amount: seconds under a minute, m:ss beyond', () => {
    assert.equal(SS.amount(2500), '2.5 s');
    assert.equal(SS.amount(-2500), '2.5 s');
    assert.equal(SS.amount(1000), '1 s');
    assert.equal(SS.amount(250), '0.25 s');
    assert.equal(SS.amount(1234), '1.234 s');
    assert.equal(SS.amount(65000), '1:05');
    assert.equal(SS.amount(65500), '1:05.5');
    assert.equal(SS.amount(125000), '2:05');
});

test('question: later, saved timeline', () => {
    const q = SS.question({ deltaMs: 2500, startsAt: '0:02.500', count: 10 });
    assert.match(q, /The song will start at 0:02\.500, 2\.5 s later than now\./);
    assert.match(q, /Move all 10 cues 2\.5 s later too, so they stay in time with the music\?/);
    assert.match(q, /OK moves them and saves the timeline\. Cancel moves only the song\./);
    assert.doesNotMatch(q, /0:00\./);
});

test('question: earlier, with cues landing on 0:00 and unsaved changes', () => {
    const q = SS.question({ deltaMs: -1500, startsAt: '0:01.000', count: 4, clamped: 2, unsaved: true });
    assert.match(q, /1\.5 s earlier than now/);
    assert.match(q, /Move all 4 cues 1\.5 s earlier too/);
    assert.match(q, /2 cues are less than 1\.5 s in, so they go to 0:00\./);
    assert.match(q, /save to keep them/);
});

test('question: one cue', () => {
    const q = SS.question({ deltaMs: -500, startsAt: '0:00.000', count: 1, clamped: 1 });
    assert.match(q, /Move the cue 0\.5 s earlier too/);
    assert.match(q, /1 cue is less than 0\.5 s in, so it goes to 0:00\./);
});
