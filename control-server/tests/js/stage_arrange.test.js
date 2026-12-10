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

const ROOM = { width: 10, height: 6 };
const near = (a, b, msg) => assert.ok(Math.abs(a - b) < 0.011, `${msg || ''} ${a} ≈ ${b}`);

test('along orders the selection between its two farthest fixtures, left end first', () => {
    const pos = { r: { x: 8, y: 1 }, m: { x: 4, y: 1.4 }, l: { x: 1, y: 1 }, q: { x: 6, y: 0.8 } };
    const L = SA.along(pos, ['r', 'm', 'l', 'q']);
    assert.deepEqual(L.list.map(([id]) => id), ['l', 'm', 'q', 'r']);
    assert.deepEqual(L.from, { x: 1, y: 1 });
    assert.equal(L.length, 7);
    assert.equal(SA.along(pos, ['r']), null);
    assert.equal(SA.along({ a: { x: 1, y: 1 }, b: { x: 1, y: 1 } }, ['a', 'b']), null);
});

test('line puts the middle fixtures evenly on the straight line between the ends', () => {
    const pos = { a: { x: 1, y: 1 }, b: { x: 2, y: 3 }, c: { x: 6, y: 1.2 }, d: { x: 7, y: 4, rotation: 45 } };
    const out = SA.line(pos, ['a', 'b', 'c', 'd']);
    // ends a (1,1) and d (7,4); b and c at thirds
    assert.deepEqual([out.a.x, out.a.y], [1, 1]);
    assert.deepEqual([out.b.x, out.b.y], [3, 2]);
    assert.deepEqual([out.c.x, out.c.y], [5, 3]);
    assert.deepEqual(out.d, { x: 7, y: 4, rotation: 45 });
    assert.deepEqual(SA.line(pos, ['a', 'b']), pos);
});

test('arc: a semicircle along the back bows toward the room and keeps the ends', () => {
    const pos = {};
    [1, 2, 3, 4, 5].forEach((x, i) => { pos['L' + (i + 1)] = { x: 1 + i * 2, y: 0.5 }; });
    const out = SA.arc(pos, Object.keys(pos), 0.5, ROOM);
    assert.deepEqual([out.L1.x, out.L1.y], [1, 0.5]);
    assert.deepEqual([out.L5.x, out.L5.y], [9, 0.5]);
    // Middle at the apex: 4 m (half of 8 m) toward the front.
    assert.deepEqual([out.L3.x, out.L3.y], [5, 4.5]);
    // All on a circle of radius 4 about (5, 0.5).
    Object.values(out).forEach(p => near(Math.hypot(p.x - 5, p.y - 0.5), 4, 'radius'));
    // Even steps along the arc: equal chords between neighbours.
    const ch = ['L1', 'L2', 'L3', 'L4', 'L5'].map(id => out[id]);
    for (let i = 2; i < ch.length; i++) {
        near(Math.hypot(ch[i].x - ch[i - 1].x, ch[i].y - ch[i - 1].y), Math.hypot(ch[1].x - ch[0].x, ch[1].y - ch[0].y), 'chord');
    }
});

test('arc along the front bows back into the room; a gentle arc is shallower', () => {
    const pos = { a: { x: 2, y: 5.5 }, b: { x: 5, y: 5.5 }, c: { x: 8, y: 5.5 } };
    const out = SA.arc(pos, ['a', 'b', 'c'], 0.25, ROOM);
    assert.deepEqual([out.b.x, out.b.y], [5, 4]);   // 0.25 × 6 m = 1.5 m back from 5.5
});

test('arc stays in the room and needs three fixtures and a depth', () => {
    const pos = { a: { x: 0, y: 5 }, b: { x: 5, y: 5 }, c: { x: 10, y: 5 } };
    const out = SA.arc(pos, ['a', 'b', 'c'], 0.5, ROOM);   // a 5 m bow toward the middle from y=5 would go to y=0
    Object.values(out).forEach(p => { assert.ok(p.y >= 0 && p.y <= 6 && p.x >= 0 && p.x <= 10); });
    assert.deepEqual(SA.arc(pos, ['a', 'b'], 0.5, ROOM), pos);
    assert.deepEqual(SA.arc(pos, ['a', 'b', 'c'], 0, ROOM), pos);
});

test('mirror flips x across the room centre and flips the aim', () => {
    const pos = { a: { x: 1, y: 2, rotation: 90 }, b: { x: 3.25, y: 1 }, c: { x: 5, y: 1, rotation: 0 } };
    const out = SA.mirror(pos, ['a', 'b', 'c'], ROOM);
    assert.deepEqual(out.a, { x: 9, y: 2, rotation: 270 });
    assert.deepEqual(out.b, { x: 6.75, y: 1 });
    assert.equal(out.c, pos.c, 'on the centre line, aimed at the front: unchanged');
    assert.deepEqual(SA.mirror(out, ['a', 'b'], ROOM).a, pos.a, 'twice is back where it was');
});

test('spacing gives neighbour gaps along the line, and the ends\' across and depth', () => {
    const pos = { a: { x: 1, y: 0.5 }, b: { x: 2.5, y: 0.5 }, c: { x: 5, y: 0.5 } };
    assert.deepEqual(SA.spacing(pos, ['c', 'a', 'b']), { gaps: [1.5, 2.5], min: 1.5, max: 2.5, dx: 4, dy: 0 });
    const two = SA.spacing({ a: { x: 1, y: 1 }, b: { x: 4, y: 5 } }, ['a', 'b']);
    assert.deepEqual(two, { gaps: [5], min: 5, max: 5, dx: 3, dy: 4 });
    assert.equal(SA.spacing(pos, ['a']), null);
});

test('setGap keeps the first end and steps the rest along the line', () => {
    const pos = {};
    [1, 1.7, 3.4, 3.9, 5.2, 6.1, 7.5, 8].forEach((x, i) => { pos['L' + (i + 1)] = { x, y: 0.5 }; });
    const r = SA.setGap(pos, Object.keys(pos), 1.2, ROOM);
    assert.equal(r.clamped, false);
    assert.deepEqual(Object.keys(pos).map(id => r.positions[id].x), [1, 2.2, 3.4, 4.6, 5.8, 7, 8.2, 9.4]);
    assert.equal(r.maxGap, 1.28);   // 9 m from x = 1 to the wall, over 7 gaps
    const wide = SA.setGap(pos, Object.keys(pos), 2, ROOM);
    assert.equal(wide.clamped, true);
    assert.equal(wide.positions.L8.x, 10);
    assert.equal(SA.setGap(pos, Object.keys(pos), 1.28, ROOM).clamped, false);
});

test('aimToward follows the rig: 0 to the front, 90 to the left, 270 to the right', () => {
    const o = { x: 5, y: 1 };
    assert.equal(SA.aimToward(o, { x: 5, y: 4 }), 0);
    assert.equal(SA.aimToward(o, { x: 2, y: 1 }), 90);
    assert.equal(SA.aimToward(o, { x: 5, y: 0 }), 180);
    assert.equal(SA.aimToward(o, { x: 8, y: 1 }), 270);
    assert.equal(SA.aimToward(o, { x: 4, y: 2 }), 45);
    assert.equal(SA.aimToward(o, o), null);
    // Round trip with the rig's beam direction (−sin a, cos a).
    const a = SA.aimToward(o, { x: 7, y: 4 }) * Math.PI / 180;
    near(Math.atan2(Math.cos(a), -Math.sin(a)), Math.atan2(3, 2), 'direction');
});

test('aimAt turns every fixture toward one spot; one standing on it keeps its aim', () => {
    const pos = { a: { x: 1, y: 1 }, b: { x: 9, y: 1, rotation: 0 }, c: { x: 5, y: 4, rotation: 30 } };
    const out = SA.aimAt(pos, ['a', 'b', 'c'], { x: 5, y: 4 });
    assert.equal(out.a.rotation, SA.aimToward(pos.a, { x: 5, y: 4 }));
    assert.ok(out.a.rotation > 270 && out.a.rotation < 360, 'a leans right and forward');
    assert.ok(out.b.rotation > 0 && out.b.rotation < 90, 'b leans left and forward');
    assert.equal(out.c, pos.c);
    assert.equal(SA.countMoved(pos, out), 2, 'countMoved counts turns too');
});

test('defaultEdge: a metre in front of the frontmost fixture, leaving room for the audience', () => {
    assert.equal(SA.defaultEdge({ a: { x: 1, y: 0.5 }, b: { x: 2, y: 1.2 } }, ROOM), 2.2);
    assert.equal(SA.defaultEdge({ a: { x: 1, y: 5.5 } }, ROOM), 5);
    assert.equal(SA.defaultEdge({}, ROOM), 4.2);
    assert.equal(SA.defaultEdge({ a: { x: 1, y: 1.5 } }, { width: 4, height: 2 }), 1.5);
});
