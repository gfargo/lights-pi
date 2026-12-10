/*
 * Stage arrange: the geometry behind the Stage tab's layout tools (align,
 * distribute).
 *
 * Pure: no DOM, no network. Loaded by templates/index.html as
 * window.StageArrange, and by tests/js/stage_arrange.test.js under node.
 *
 * Positions are what /api/stage_layout stores: a map of fixture id to
 * { x, y, rotation? } in metres from the back-left corner of the room, so
 * x grows to the right and y grows toward the front. Every function takes
 * that map and the ids to act on, and returns a new map: the fixtures it
 * moved are new objects (rotation and any other field kept), the rest are
 * the same objects as before. Ids with no position are ignored. Results are
 * rounded to the centimetre, as the tab rounds drags.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.StageArrange = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    function round(n) { return Math.round(n * 100) / 100; }

    /* The placed fixtures among *ids*, as [id, position] pairs. */
    function placed(positions, ids) {
        const out = [];
        const seen = new Set();
        (ids || []).forEach(raw => {
            const id = String(raw);
            const p = positions && positions[id];
            if (seen.has(id) || !p || !Number.isFinite(p.x) || !Number.isFinite(p.y)) return;
            seen.add(id);
            out.push([id, p]);
        });
        return out;
    }

    /* A copy of *positions* with *moves* ({ id: { x?, y? } }) applied. */
    function withMoves(positions, moves) {
        const out = { ...positions };
        Object.entries(moves).forEach(([id, m]) => {
            const p = positions[id];
            const next = { ...p, ...m };
            next.x = round(next.x); next.y = round(next.y);
            if (next.x !== p.x || next.y !== p.y) out[id] = next;
        });
        return out;
    }

    // Edge name → [axis, which end]. Back is y = 0 (the far wall on the
    // plan); front is the audience side.
    const EDGES = {
        left: ['x', 'min'], centre: ['x', 'mid'], right: ['x', 'max'],
        back: ['y', 'min'], middle: ['y', 'mid'], front: ['y', 'max'],
    };

    /*
     * Line the fixtures up on one edge of the selection's bounding box:
     * left, centre or right (they share an x), back, middle or front
     * (they share a y). Needs two or more placed fixtures.
     */
    function align(positions, ids, edge) {
        const spec = EDGES[edge];
        if (!spec) throw new Error('unknown edge: ' + edge);
        const list = placed(positions, ids);
        if (list.length < 2) return { ...positions };
        const [axis, end] = spec;
        const vals = list.map(([, p]) => p[axis]);
        const lo = Math.min(...vals), hi = Math.max(...vals);
        const target = end === 'min' ? lo : end === 'max' ? hi : (lo + hi) / 2;
        const moves = {};
        list.forEach(([id]) => { moves[id] = { [axis]: target }; });
        return withMoves(positions, moves);
    }

    /*
     * Space the fixtures evenly along one axis: 'x' (across the room) or
     * 'y' (toward the front). The two at the ends stay where they are and
     * the rest go at equal steps between them, keeping their order. Ties
     * keep their order by the other axis, then by id. Needs three or more.
     */
    function distribute(positions, ids, axis) {
        if (axis !== 'x' && axis !== 'y') throw new Error('unknown axis: ' + axis);
        const other = axis === 'x' ? 'y' : 'x';
        const list = placed(positions, ids);
        if (list.length < 3) return { ...positions };
        list.sort((a, b) => (a[1][axis] - b[1][axis]) || (a[1][other] - b[1][other])
            || (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
        const first = list[0][1][axis], last = list[list.length - 1][1][axis];
        const step = (last - first) / (list.length - 1);
        const moves = {};
        list.forEach(([id], i) => { moves[id] = { [axis]: first + step * i }; });
        return withMoves(positions, moves);
    }

    /* How many fixtures moved between two position maps (for "Already aligned"). */
    function countMoved(before, after) {
        let n = 0;
        Object.keys(after).forEach(id => {
            const a = before[id], b = after[id];
            if (a && b && (a.x !== b.x || a.y !== b.y)) n++;
        });
        return n;
    }

    return { align, distribute, countMoved, EDGES: Object.keys(EDGES) };
});
