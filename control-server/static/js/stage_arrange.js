/*
 * Stage arrange: the geometry behind the Stage tab's layout tools (align,
 * distribute, snap to grid, exact positions, line and arc, mirror, gaps,
 * aim at a point, where to put the stage edge).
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

    /* *v* to the nearest multiple of *step* (no snapping when step is 0 or missing). */
    function snap(v, step) {
        if (!(step > 0) || !Number.isFinite(v)) return v;
        return round(Math.round(v / step) * step);
    }

    /* Clamp a point into the room (0..width, 0..height) when *room* is given. */
    function clampPoint(p, room) {
        if (!room) return p;
        return {
            ...p,
            x: Math.min(room.width, Math.max(0, p.x)),
            y: Math.min(room.height, Math.max(0, p.y)),
        };
    }

    /* A point snapped to the grid, kept in the room. Other fields are kept. */
    function snapPoint(p, step, room) {
        const s = { ...p, x: snap(p.x, step), y: snap(p.y, step) };
        // Snapping the far wall can round past it (a 10.3 m room, 0.5 m grid).
        return clampPoint(s, room);
    }

    /*
     * Put the fixtures at an exact place: *at* is { x?, y? } in metres, and
     * only the coordinates given change. Kept in the room when *room* is given.
     */
    function setXY(positions, ids, at, room) {
        const moves = {};
        placed(positions, ids).forEach(([id, p]) => {
            const next = { x: p.x, y: p.y };
            if (at && Number.isFinite(at.x)) next.x = at.x;
            if (at && Number.isFinite(at.y)) next.y = at.y;
            moves[id] = clampPoint(next, room);
        });
        return withMoves(positions, moves);
    }

    /*
     * What the fixtures share, for the X / Y / aim fields: the value when
     * every placed fixture among *ids* has the same one, else null. aim is
     * also null when none of them is aimed. count is how many are placed,
 * aimed how many of those have an aim.
     */
    function shared(positions, ids) {
        const list = placed(positions, ids);
        const one = (get) => {
            if (!list.length) return null;
            const first = get(list[0][1]);
            return list.every(([, p]) => get(p) === first) ? first : null;
        };
        const aim = one(p => (Number.isFinite(p.rotation) ? p.rotation : null));
        const aimed = list.filter(([, p]) => Number.isFinite(p.rotation)).length;
        return { count: list.length, x: one(p => p.x), y: one(p => p.y), aim, aimed };
    }

    /*
     * The selection laid out along its own line: the two fixtures farthest
     * apart are the ends (the first is the one nearer the left wall, then the
     * back), and the rest are ordered by how far along that line they sit.
     * Returns { list: [[id, p], …] in that order, from, dir (unit vector),
     * length } or null when there are fewer than two or they all coincide.
     */
    function along(positions, ids) {
        const list = placed(positions, ids);
        if (list.length < 2) return null;
        let a = list[0][1], b = list[1][1], best = -1;
        for (let i = 0; i < list.length; i++) {
            for (let j = i + 1; j < list.length; j++) {
                const p = list[i][1], q = list[j][1];
                const d = Math.hypot(q.x - p.x, q.y - p.y);
                if (d > best + 1e-9) { best = d; a = p; b = q; }
            }
        }
        if (!(best > 0)) return null;
        if (b.x < a.x || (b.x === a.x && b.y < a.y)) { const t = a; a = b; b = t; }
        const dir = { x: (b.x - a.x) / best, y: (b.y - a.y) / best };
        const proj = (p) => (p.x - a.x) * dir.x + (p.y - a.y) * dir.y;
        list.sort((m, n) => (proj(m[1]) - proj(n[1])) || (m[0] < n[0] ? -1 : m[0] > n[0] ? 1 : 0));
        return { list, from: { x: a.x, y: a.y }, to: { x: b.x, y: b.y }, dir, length: best };
    }

    /*
     * A straight line (a truss): the two end fixtures stay, the rest go at
     * equal steps on the line between them, in order. Needs three or more.
     */
    function line(positions, ids) {
        const L = along(positions, ids);
        if (!L || L.list.length < 3) return { ...positions };
        const n = L.list.length;
        const moves = {};
        L.list.forEach(([id], i) => {
            const t = L.length * i / (n - 1);
            moves[id] = { x: L.from.x + L.dir.x * t, y: L.from.y + L.dir.y * t };
        });
        return withMoves(positions, moves);
    }

    /*
     * An arc through the two end fixtures, the rest at equal steps along it.
     * *depth* is how far the middle of the arc bows out, as a share of the
     * distance between the ends: 0.5 is a semicircle, 0.25 a gentle arc. It
     * bows toward the middle of the room (*room* { width, height }), or
     * toward the front when the ends are centred on it. Kept in the room.
     * Needs three or more.
     */
    function arc(positions, ids, depth, room) {
        const L = along(positions, ids);
        if (!L || L.list.length < 3 || !(depth > 0)) return { ...positions };
        const n = L.list.length;
        const half = L.length / 2;
        const mid = { x: L.from.x + L.dir.x * half, y: L.from.y + L.dir.y * half };
        let nrm = { x: -L.dir.y, y: L.dir.x };   // one of the two perpendiculars
        const centre = room ? { x: room.width / 2, y: room.height / 2 } : mid;
        const toward = (centre.x - mid.x) * nrm.x + (centre.y - mid.y) * nrm.y;
        if (toward < -1e-9 || (Math.abs(toward) <= 1e-9 && nrm.y < 0)) nrm = { x: -nrm.x, y: -nrm.y };
        const s = depth * L.length;                       // how far the middle bows out
        const R = (s * s + half * half) / (2 * s);        // radius of that circle
        const o = { x: mid.x + nrm.x * (s - R), y: mid.y + nrm.y * (s - R) };
        const theta = Math.atan2(half, R - s);            // half the angle the arc spans
        const moves = {};
        L.list.forEach(([id], i) => {
            const phi = -theta + 2 * theta * i / (n - 1);
            const pt = {
                x: o.x + R * (nrm.x * Math.cos(phi) + L.dir.x * Math.sin(phi)),
                y: o.y + R * (nrm.y * Math.cos(phi) + L.dir.y * Math.sin(phi)),
            };
            moves[id] = clampPoint(pt, room);
        });
        return withMoves(positions, moves);
    }

    /*
     * Flip the fixtures across the room's centre line (left ↔ right), aims
     * flipped too: a light aimed toward stage left now aims toward stage right.
     */
    function mirror(positions, ids, room) {
        const out = { ...positions };
        placed(positions, ids).forEach(([id, p]) => {
            const next = { ...p, x: round(room.width - p.x) };
            if (Number.isFinite(p.rotation)) next.rotation = (360 - p.rotation) % 360;
            if (next.x !== p.x || next.rotation !== p.rotation) out[id] = next;
        });
        return out;
    }

    /*
     * Spacing of the selection along its own line: the distance between
     * neighbours, in order. { gaps: [m, …], min, max, dx, dy } where dx and
     * dy are across and back-to-front between the two ends. Null for fewer
     * than two.
     */
    function spacing(positions, ids) {
        const L = along(positions, ids);
        if (!L) return null;
        const gaps = [];
        for (let i = 1; i < L.list.length; i++) {
            const p = L.list[i - 1][1], q = L.list[i][1];
            gaps.push(round(Math.hypot(q.x - p.x, q.y - p.y)));
        }
        return {
            gaps, min: Math.min(...gaps), max: Math.max(...gaps),
            dx: round(Math.abs(L.to.x - L.from.x)), dy: round(Math.abs(L.to.y - L.from.y)),
        };
    }

    /*
     * Set the gap between neighbours to *gap* metres, along the selection's
     * line: the first end (nearer the left wall, then the back) stays, and
     * the rest go at *gap* steps from it toward the other end. Kept in the
     * room. Returns { positions, clamped, maxGap }: clamped says the room's
     * walls stopped some of them short, and maxGap is the widest gap that
     * fits (null without a room).
     */
    function setGap(positions, ids, gap, room) {
        const L = along(positions, ids);
        if (!L || !(gap > 0)) return { positions: { ...positions }, clamped: false, maxGap: null };
        // How far the line can run from the first end before it meets a wall.
        let reach = Infinity;
        if (room) {
            if (L.dir.x > 1e-9) reach = Math.min(reach, (room.width - L.from.x) / L.dir.x);
            if (L.dir.x < -1e-9) reach = Math.min(reach, -L.from.x / L.dir.x);
            if (L.dir.y > 1e-9) reach = Math.min(reach, (room.height - L.from.y) / L.dir.y);
            if (L.dir.y < -1e-9) reach = Math.min(reach, -L.from.y / L.dir.y);
        }
        const maxGap = Number.isFinite(reach) ? Math.floor(reach / (L.list.length - 1) * 100 + 1e-6) / 100 : null;
        let clamped = false;
        const moves = {};
        L.list.forEach(([id], i) => {
            const pt = { x: L.from.x + L.dir.x * gap * i, y: L.from.y + L.dir.y * gap * i };
            const c = clampPoint(pt, room);
            if (Math.abs(c.x - pt.x) > 1e-6 || Math.abs(c.y - pt.y) > 1e-6) clamped = true;
            moves[id] = c;
        });
        return { positions: withMoves(positions, moves), clamped, maxGap };
    }

    /*
     * Aim of a fixture at (x, y) so it points at *target*, in whole degrees:
     * 0 toward the front of the room, clockwise from above (the beam leans
     * by (−sin a, cos a), as the virtual rig draws it). Null when the two
     * points are the same.
     */
    function aimToward(from, target) {
        const dx = target.x - from.x, dy = target.y - from.y;
        if (Math.hypot(dx, dy) < 1e-6) return null;
        const deg = Math.round(Math.atan2(-dx, dy) * 180 / Math.PI);
        return ((deg % 360) + 360) % 360;
    }

    /* Aim every fixture at one spot. A fixture standing on the spot keeps its aim. */
    function aimAt(positions, ids, target) {
        const out = { ...positions };
        placed(positions, ids).forEach(([id, p]) => {
            const r = aimToward(p, target);
            if (r != null && r !== p.rotation) out[id] = { ...p, rotation: r };
        });
        return out;
    }

    /*
     * Where a new stage edge goes, in metres from the back wall: a metre in
     * front of the frontmost fixture, but leaving at least a metre (or a
     * quarter of the room, if smaller) for the audience. With nothing placed,
     * at 70% of the depth.
     */
    function defaultEdge(positions, room) {
        const ys = Object.values(positions || {}).map(p => p && p.y).filter(Number.isFinite);
        const keep = Math.min(1, room.height / 4);
        const want = ys.length ? Math.max(...ys) + 1 : room.height * 0.7;
        return round(Math.min(room.height - keep, Math.max(0, want)));
    }

    /* How many fixtures moved or turned between two position maps (for "Already aligned"). */
    function countMoved(before, after) {
        let n = 0;
        Object.keys(after).forEach(id => {
            const a = before[id], b = after[id];
            if (a && b && (a.x !== b.x || a.y !== b.y || a.rotation !== b.rotation)) n++;
        });
        return n;
    }

    return {
        align, distribute, snap, snapPoint, clampPoint, setXY, shared,
        along, line, arc, mirror, spacing, setGap, aimToward, aimAt, defaultEdge, countMoved,
        EDGES: Object.keys(EDGES),
    };
});
