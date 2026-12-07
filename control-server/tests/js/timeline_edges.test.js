// Tests for static/js/timeline_edges.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const TE = require(path.join(__dirname, '..', '..', 'static', 'js', 'timeline_edges.js'));

test('toleranceFor: touch gets a bigger target than a mouse', () => {
    assert.equal(TE.toleranceFor('mouse'), 6);
    assert.ok(TE.toleranceFor('touch') > TE.toleranceFor('mouse'));
    assert.equal(TE.toleranceFor(undefined), 6);
});

test('edgeAt: finds the boundary within tolerance, on either side', () => {
    const starts = [20, 120, 300];
    assert.equal(TE.edgeAt(124, starts, 6), 1);   // just inside cue 1
    assert.equal(TE.edgeAt(116, starts, 6), 1);   // just inside cue 0's right edge
    assert.equal(TE.edgeAt(20, starts, 6), 0);
    assert.equal(TE.edgeAt(127, starts, 6), -1);  // too far
    assert.equal(TE.edgeAt(200, starts, 6), -1);  // middle of a block
});

test('edgeAt: nearest boundary wins when two are close', () => {
    assert.equal(TE.edgeAt(104, [100, 110], 6), 0);
    assert.equal(TE.edgeAt(106, [100, 110], 6), 1);
    assert.equal(TE.edgeAt(105, [100, 110], 6), 1);   // tie → later cue
});

test('edgeAt: cues at the same time → the later one', () => {
    assert.equal(TE.edgeAt(50, [50, 50], 6), 1);
});

test('edgeAt: empty lane', () => {
    assert.equal(TE.edgeAt(10, [], 6), -1);
});

test('clampBoundary: stays between neighbours with a gap', () => {
    assert.equal(TE.clampBoundary(5000, 1000, 9000, 10), 5000);
    assert.equal(TE.clampBoundary(500, 1000, 9000, 10), 1010);
    assert.equal(TE.clampBoundary(9500, 1000, 9000, 10), 8990);
});

test('clampBoundary: first cue stops at zero, last cue has no upper limit', () => {
    assert.equal(TE.clampBoundary(-300, null, 4000, 10), 0);
    assert.equal(TE.clampBoundary(99999, 1000, null, 10), 99999);
});

test('clampBoundary: no room between neighbours → null', () => {
    assert.equal(TE.clampBoundary(1005, 1000, 1010, 10), null);
    assert.equal(TE.clampBoundary(1005, 1000, 1020, 10), 1010);   // exactly one spot
});

test('clampFade: never negative, never longer than the cue', () => {
    assert.equal(TE.clampFade(1500, 4000), 1500);
    assert.equal(TE.clampFade(-200, 4000), 0);
    assert.equal(TE.clampFade(9000, 4000), 4000);
});

test('clampFade: the last cue only has the overall cap', () => {
    assert.equal(TE.clampFade(90000, null), 90000);
    assert.equal(TE.clampFade(TE.MAX_FADE_MS + 1, null), TE.MAX_FADE_MS);
});

test('fadeable: scene, palette and effect start and stop cues fade, others do not', () => {
    assert.equal(TE.fadeable('scene'), true);
    assert.equal(TE.fadeable('palette'), true);
    assert.equal(TE.fadeable('effect_start'), true);
    assert.equal(TE.fadeable('effect_stop'), true);
    assert.equal(TE.fadeable('chase'), false);
    assert.equal(TE.fadeable('action'), false);
});
