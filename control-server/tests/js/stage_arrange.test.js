// Tests for static/js/stage_arrange.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const SA = require(path.join(__dirname, '..', '..', 'static', 'js', 'stage_arrange.js'));

// A wobbly row of PARs along the back, plus one off to the side.
const rig = () => ({
    1: { x: 1.0, y: 0.6, rotation: 0 },
    2: { x: 2.3, y: 0.9 },
    3: { x: 3.4, y: 0.4 },
    4: { x: 6.0, y: 0.7, rotation: 180 },
    9: { x: 8.0, y: 5.0 },
});

test('align left, centre and right share an x from the bounding box', () => {
    const ids = ['1', '2', '3'];
    assert.deepEqual(['1', '2', '3'].map(id => SA.align(rig(), ids, 'left')[id].x), [1, 1, 1]);
    assert.deepEqual(['1', '2', '3'].map(id => SA.align(rig(), ids, 'right')[id].x), [3.4, 3.4, 3.4]);
    assert.deepEqual(['1', '2', '3'].map(id => SA.align(rig(), ids, 'centre')[id].x), [2.2, 2.2, 2.2]);
});

test('align back, middle and front share a y; back is y = 0 side', () => {
    const ids = [1, 2, 3, 4];   // numbers work as ids too
    const back = SA.align(rig(), ids, 'back');
    assert.deepEqual([1, 2, 3, 4].map(id => back[id].y), [0.4, 0.4, 0.4, 0.4]);
    const front = SA.align(rig(), ids, 'front');
    assert.deepEqual([1, 2, 3, 4].map(id => front[id].y), [0.9, 0.9, 0.9, 0.9]);
    const mid = SA.align(rig(), ids, 'middle');
    assert.deepEqual([1, 2, 3, 4].map(id => mid[id].y), [0.65, 0.65, 0.65, 0.65]);
});

test('align keeps the other axis, rotation, and fixtures outside the selection', () => {
    const before = rig();
    const after = SA.align(before, ['1', '4'], 'back');
    assert.deepEqual(after[1], { x: 1, y: 0.6, rotation: 0 });
    assert.deepEqual(after[4], { x: 6, y: 0.6, rotation: 180 });
    assert.equal(after[2], before[2]);
    assert.equal(after[9], before[9]);
    assert.notEqual(after, before);
    assert.deepEqual(before[4], { x: 6.0, y: 0.7, rotation: 180 }, 'input not mutated');
});

test('align needs two placed fixtures; unplaced and duplicate ids are ignored', () => {
    const before = rig();
    assert.deepEqual(SA.align(before, ['1'], 'left'), before);
    assert.deepEqual(SA.align(before, ['1', '77'], 'left'), before);
    assert.deepEqual(SA.align(before, ['1', '1'], 'left'), before);
    assert.throws(() => SA.align(before, ['1', '2'], 'up'), /unknown edge/);
});

test('distribute across keeps the ends and spaces the rest evenly, in order', () => {
    const after = SA.distribute(rig(), ['3', '1', '4', '2'], 'x');
    assert.deepEqual(['1', '2', '3', '4'].map(id => after[id].x), [1, 2.67, 4.33, 6]);
    assert.deepEqual(['1', '2', '3', '4'].map(id => after[id].y), [0.6, 0.9, 0.4, 0.7]);
    assert.equal(after[4].rotation, 180);
});

test('distribute along the depth works the same way', () => {
    const pos = { a: { x: 1, y: 0 }, b: { x: 2, y: 4 }, c: { x: 3, y: 1 }, d: { x: 4, y: 6 } };
    const after = SA.distribute(pos, ['a', 'b', 'c', 'd'], 'y');
    assert.deepEqual(['a', 'c', 'b', 'd'].map(id => after[id].y), [0, 2, 4, 6]);
});

test('distribute: eight PARs hung unevenly end up on an even 1 m pitch', () => {
    const xs = [1, 1.7, 3.4, 3.9, 5.2, 6.1, 7.5, 8];
    const pos = {};
    xs.forEach((x, i) => { pos['L' + (i + 1)] = { x, y: 0.5 }; });
    const after = SA.distribute(pos, Object.keys(pos), 'x');
    assert.deepEqual(Object.keys(pos).map(id => after[id].x), [1, 2, 3, 4, 5, 6, 7, 8]);
});

test('distribute keeps the order of ties by the other axis, then id', () => {
    const pos = { b: { x: 0, y: 1 }, a: { x: 0, y: 1 }, c: { x: 0, y: 0 }, d: { x: 3, y: 0 } };
    const after = SA.distribute(pos, ['a', 'b', 'c', 'd'], 'x');
    assert.deepEqual(['c', 'a', 'b', 'd'].map(id => after[id].x), [0, 1, 2, 3]);
});

test('distribute needs three; a bad axis throws', () => {
    const before = rig();
    assert.deepEqual(SA.distribute(before, ['1', '2'], 'x'), before);
    assert.throws(() => SA.distribute(before, ['1', '2', '3'], 'z'), /unknown axis/);
});

test('countMoved counts only fixtures whose x or y changed', () => {
    const before = rig();
    assert.equal(SA.countMoved(before, SA.align(before, ['1', '2', '3'], 'left')), 2);
    const lined = SA.align(before, ['1', '2', '3'], 'left');
    assert.equal(SA.countMoved(lined, SA.align(lined, ['1', '2', '3'], 'left')), 0);
});

test('EDGES lists the six alignments', () => {
    assert.deepEqual(SA.EDGES, ['left', 'centre', 'right', 'back', 'middle', 'front']);
});

test('snap rounds to the nearest step; 0 or no step leaves it alone', () => {
    assert.equal(SA.snap(1.37, 0.25), 1.25);
    assert.equal(SA.snap(1.38, 0.25), 1.5);
    assert.equal(SA.snap(2.49, 0.5), 2.5);
    assert.equal(SA.snap(0.29, 0.1), 0.3);
    assert.equal(SA.snap(1.37, 0), 1.37);
    assert.equal(SA.snap(1.37, undefined), 1.37);
});

test('snapPoint keeps the point in the room and keeps its aim', () => {
    assert.deepEqual(SA.snapPoint({ x: 10.2, y: 0.12, rotation: 90 }, 0.5, { width: 10.3, height: 6 }),
        { x: 10, y: 0, rotation: 90 });
    assert.deepEqual(SA.snapPoint({ x: 10.28, y: 3 }, 0.5, { width: 10.3, height: 6 }), { x: 10.3, y: 3 });
});

test('setXY moves only the coordinates given, clamped to the room', () => {
    const before = rig();
    const after = SA.setXY(before, ['1', '2', '3'], { y: 0.5 }, { width: 10, height: 6 });
    assert.deepEqual(['1', '2', '3'].map(id => [after[id].x, after[id].y]), [[1, 0.5], [2.3, 0.5], [3.4, 0.5]]);
    assert.equal(after[1].rotation, 0);
    const out = SA.setXY(before, ['4'], { x: 12, y: -1 }, { width: 10, height: 6 });
    assert.deepEqual(out[4], { x: 10, y: 0, rotation: 180 });
    assert.equal(SA.countMoved(before, SA.setXY(before, ['1'], {}, null)), 0);
});

test('shared gives the common x, y and aim, or null when they differ', () => {
    const pos = { a: { x: 1, y: 0.5, rotation: 0 }, b: { x: 2, y: 0.5, rotation: 0 }, c: { x: 2, y: 1 } };
    assert.deepEqual(SA.shared(pos, ['a', 'b']), { count: 2, x: null, y: 0.5, aim: 0, aimed: 2 });
    assert.deepEqual(SA.shared(pos, ['b', 'c']), { count: 2, x: 2, y: null, aim: null, aimed: 1 });
    assert.deepEqual(SA.shared(pos, ['c']), { count: 1, x: 2, y: 1, aim: null, aimed: 0 });
    assert.deepEqual(SA.shared(pos, ['zz']), { count: 0, x: null, y: null, aim: null, aimed: 0 });
});
