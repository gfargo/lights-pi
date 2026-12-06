// Tests for static/js/rehearsal_marks.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const RM = require(path.join(__dirname, '..', '..', 'static', 'js', 'rehearsal_marks.js'));

const MARKS = [
    { id: 3, at_ms: 9000, note: 'late', resolved: false },
    { id: 1, at_ms: 1000, note: '', resolved: true },
    { id: 2, at_ms: 5000, note: 'too blue', resolved: false },
];

test('markTime: the live run wins, then a playing virtual rig, then the cursor', () => {
    assert.deepEqual(RM.markTime({ liveMs: 1234.6, virtualMs: 50, virtualPlaying: true, cursorMs: 9 }), { ms: 1235, source: 'rig' });
    assert.deepEqual(RM.markTime({ liveMs: null, virtualMs: 50, virtualPlaying: true, cursorMs: 9 }), { ms: 50, source: 'virtual' });
    assert.deepEqual(RM.markTime({ liveMs: null, virtualMs: 50, virtualPlaying: false, cursorMs: 9 }), { ms: 9, source: 'cursor' });
    assert.deepEqual(RM.markTime({}), { ms: 0, source: 'cursor' });
    assert.deepEqual(RM.markTime(), { ms: 0, source: 'cursor' });
    assert.deepEqual(RM.markTime({ liveMs: NaN, cursorMs: -4 }), { ms: 0, source: 'cursor' });
});

test('clock: tenths by default, whole seconds on request', () => {
    assert.equal(RM.clock(61250), '1:01.2');
    assert.equal(RM.clock(0), '0:00.0');
    assert.equal(RM.clock(59999), '0:59.9');
    assert.equal(RM.clock(61250, true), '1:01');
    assert.equal(RM.clock(-5), '0:00.0');
    assert.equal(RM.clock(3600000, true), '60:00');
});

test('visible: time order, resolved hidden unless asked', () => {
    assert.deepEqual(RM.visible(MARKS, false).map(m => m.id), [2, 3]);
    assert.deepEqual(RM.visible(MARKS, true).map(m => m.id), [1, 2, 3]);
    assert.deepEqual(RM.visible(null, true), []);
    assert.deepEqual(RM.visible([{ id: 1 }, null], true), []);
});

test('counts and summaryText', () => {
    assert.deepEqual(RM.counts(MARKS), { total: 3, open: 2, resolved: 1 });
    assert.equal(RM.summaryText(MARKS), '2 to look at · 1 done');
    assert.equal(RM.summaryText([]), 'No rehearsal notes yet');
    assert.equal(RM.summaryText([{ id: 1, at_ms: 0, resolved: true }]), 'All looked at');
    assert.equal(RM.summaryText([{ id: 1, at_ms: 0 }]), '1 to look at');
});

test('positions: percent along the bar, clamped, open only by default', () => {
    assert.deepEqual(RM.positions(MARKS, 10000).map(p => [p.id, p.pct]), [[2, 50], [3, 90]]);
    assert.equal(RM.positions(MARKS, 10000, true).length, 3);
    assert.equal(RM.positions([{ id: 9, at_ms: 20000 }], 10000)[0].pct, 100);
    assert.deepEqual(RM.positions(MARKS, 0), []);
});

test('justPassed and nextAfter skip resolved markers', () => {
    assert.equal(RM.justPassed(MARKS, 1500), null);           // id 1 is resolved
    assert.equal(RM.justPassed(MARKS, 7000).id, 2);
    assert.equal(RM.justPassed(MARKS, 16000, 6000), null);    // too long ago
    assert.equal(RM.justPassed(MARKS, 9500).id, 3);
    assert.equal(RM.nextAfter(MARKS, 0).id, 2);
    assert.equal(RM.nextAfter(MARKS, 5000).id, 3);
    assert.equal(RM.nextAfter(MARKS, 9000), null);
});
