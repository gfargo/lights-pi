// Tests for static/js/timeline_lanes.js. Run: node --test control-server/tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const TL = require(path.join(__dirname, '..', '..', 'static', 'js', 'timeline_lanes.js'));

let n = 0;
const cue = (at_ms, action, parameters = {}) => ({ key: 'k' + (++n), at_ms, action, parameters });
const byKey = (items) => new Map(items.map(it => [it.key, it]));

// The real "SW Review 6 Angel Mommy and Angels" cue list.
function swReview6() {
    return [
        cue(0, 'stop_effect', {}),
        cue(0, 'apply_palette', { palette: 'SW Black' }),
        cue(5, 'apply_palette', { palette: 'SW Angel Glow' }),
        cue(10, 'start_effect', { effect: 'SW Angel Glow' }),
        cue(120000, 'stop_effect', { effect: 'SW Angel Glow' }),
        cue(120005, 'apply_palette', { palette: 'SW Angel Dance' }),
        cue(310005, 'apply_palette', { palette: 'SW Angel Glow' }),
        cue(310010, 'start_effect', { effect: 'SW Angel Glow' }),
        cue(320000, 'stop_effect', {}),
        cue(320005, 'apply_palette', { palette: 'SW Black' }),
    ];
}

test('laneOf: looks in the base lane, effects / chases / audio react in fx', () => {
    for (const a of ['activate_scene', 'apply_palette', 'blackout', 'fade_all']) assert.equal(TL.laneOf(a), 'base');
    for (const a of ['start_effect', 'stop_effect', 'start_chase', 'stop_chase', 'audio_react', 'audio_react_stop']) {
        assert.equal(TL.laneOf(a), 'fx');
    }
});

test('layout: SW Review 6 — the effect no longer covers the looks under it', () => {
    const cues = swReview6();
    const { items, fxRows } = TL.layout(cues, 335000);
    assert.equal(items.length, cues.length);
    assert.equal(fxRows, 1);
    const k = byKey(items);
    const [stop0, black, glow, start1, stop1, dance, glow2, start2, stopAll, black2] = cues.map(c => k.get(c.key));
    // Base lane: palettes hold until the next palette, not until the next cue of any kind.
    assert.deepEqual([black, glow, dance, glow2, black2].map(i => i.lane), ['base', 'base', 'base', 'base', 'base']);
    assert.equal(glow.endMs, 120005);
    assert.equal(dance.endMs, 310005);
    assert.equal(black2.endMs, 335000);
    // The effect spans run from start to their stop, in the fx lane.
    assert.equal(start1.lane, 'fx');
    assert.equal(start1.endMs, 120000);
    assert.equal(start1.closedBy, stop1.key);
    assert.deepEqual(stop1.closes, [start1.key]);
    assert.equal(start2.endMs, 320000);
    assert.deepEqual(stopAll.closes, [start2.key]);
    // Stops are markers; the one at 0 stops nothing.
    assert.ok(stop0.marker && stop1.marker && stopAll.marker);
    assert.deepEqual(stop0.closes, []);
    assert.equal(stop0.endMs, 0);
});

test('layout: overlapping effects stack into separate rows', () => {
    const a = cue(0, 'start_effect', { effect: 'A' });
    const b = cue(1000, 'start_effect', { effect: 'B' });
    const c = cue(2000, 'start_chase', { chase: 'C' });
    const stopA = cue(3000, 'stop_effect', { effect: 'a' });   // names match case-insensitively
    const d = cue(4000, 'start_effect', { effect: 'D' });
    const { items, fxRows } = TL.layout([a, b, c, stopA, d], 10000);
    const k = byKey(items);
    assert.equal(fxRows, 3);
    assert.equal(k.get(a.key).row, 0);
    assert.equal(k.get(b.key).row, 1);
    assert.equal(k.get(c.key).row, 2);
    assert.equal(k.get(a.key).endMs, 3000);
    assert.equal(k.get(stopA.key).row, 0, 'a stop sits in the row of the span it ends');
    assert.equal(k.get(d.key).row, 0, 'row 0 is free again after the stop');
    assert.equal(k.get(b.key).endMs, 10000, 'never stopped: runs to the end');
});

test('layout: rows never hold overlapping spans', () => {
    const cues = [];
    for (let i = 0; i < 20; i++) cues.push(cue(i * 700, 'start_effect', { effect: 'E' + (i % 7) }));
    for (let i = 0; i < 10; i++) cues.push(cue(3000 + i * 1100, 'stop_effect', { effect: 'E' + i }));
    cues.sort((x, y) => x.at_ms - y.at_ms);
    const { items } = TL.layout(cues, 30000);
    const spans = items.filter(it => it.lane === 'fx' && !it.marker);
    for (const s of spans) for (const t of spans) {
        if (s === t || s.row !== t.row) continue;
        assert.ok(s.endMs <= t.startMs || t.endMs <= s.startMs, `${s.key} and ${t.key} overlap in row ${s.row}`);
    }
    for (const m of items.filter(it => it.marker)) {
        for (const s of spans) if (s.row === m.row) assert.ok(!(s.startMs < m.startMs && m.startMs < s.endMs), 'marker hidden under a span');
    }
});

test('layout: restarting the same effect ends the earlier span', () => {
    const a1 = cue(0, 'start_effect', { effect: 'A' });
    const a2 = cue(5000, 'start_effect', { effect: 'A' });
    const { items } = TL.layout([a1, a2], 9000);
    const k = byKey(items);
    assert.equal(k.get(a1.key).endMs, 5000);
    assert.equal(k.get(a2.key).row, 0);
});

test('layout: stop all ends every open effect but not chases', () => {
    const a = cue(0, 'start_effect', { effect: 'A' });
    const b = cue(0, 'start_effect', { effect: 'B' });
    const c = cue(0, 'start_chase', { chase: 'C' });
    const s = cue(1000, 'stop_effect', { effect: 'all' });
    const { items } = TL.layout([a, b, c, s], 5000);
    const k = byKey(items);
    assert.equal(k.get(a.key).endMs, 1000);
    assert.equal(k.get(b.key).endMs, 1000);
    assert.equal(k.get(c.key).endMs, 5000);
    assert.deepEqual(k.get(s.key).closes, [a.key, b.key]);
    assert.equal(k.get(s.key).row, 0);
});

test('layout: audio react ends at its stop or the next audio react', () => {
    const a = cue(0, 'audio_react', { mode: 'pulse' });
    const b = cue(2000, 'audio_react', { mode: 'color' });
    const s = cue(4000, 'audio_react_stop');
    const { items } = TL.layout([a, b, s], 9000);
    const k = byKey(items);
    assert.equal(k.get(a.key).endMs, 2000);
    assert.equal(k.get(b.key).endMs, 4000);
    assert.equal(k.get(b.key).row, 0);
});

test('layout: a stop that ends nothing finds a row no span covers', () => {
    const a = cue(0, 'start_chase', { chase: 'C' });
    const s = cue(1000, 'stop_effect', { effect: 'X' });
    const { items, fxRows } = TL.layout([a, s], 5000);
    assert.equal(fxRows, 2);
    assert.equal(byKey(items).get(s.key).row, 1);
});

test('layout: no fx cues → no fx rows; empty list is fine', () => {
    assert.equal(TL.layout([cue(0, 'activate_scene', { scene: 'x' })], 1000).fxRows, 0);
    assert.deepEqual(TL.layout([], 1000), { items: [], fxRows: 0 });
});

test('clusters: SW Review 6 at fit zoom — every cue is in exactly one group', () => {
    const cues = swReview6();
    const { items } = TL.layout(cues, 335000);
    const k = 1800 / 335000;   // px per ms, about a laptop-width fit
    const groups = TL.clusters(items, ms => 16 + ms * k, 18);
    const all = groups.flatMap(g => g.keys);
    assert.equal(all.length, cues.length);
    assert.equal(new Set(all).size, cues.length);
    const sizes = groups.map(g => `${g.lane}${g.row}:${g.keys.length}`).sort();
    // base: {Black, Glow} at 0, Dance, {Glow, Black} at 5:10/5:20 are 52 px apart so separate.
    const base = groups.filter(g => g.lane === 'base');
    assert.equal(base[0].keys.length, 2);
    assert.equal(base.reduce((s, g) => s + g.keys.length, 0), 5);
    // fx: {stop, start} at 0 cluster; the stop at 2:00 and the pair at 5:10 / 5:20 are apart.
    const fx = groups.filter(g => g.lane === 'fx');
    assert.equal(fx[0].keys.length, 2);
    assert.ok(sizes.length >= 6);
});

test('clusters: zoomed in far enough, nothing clusters', () => {
    const { items } = TL.layout(swReview6(), 335000);
    const groups = TL.clusters(items, ms => ms * 8, 18);   // max zoom: 8 px per ms
    assert.ok(groups.every(g => g.keys.length === 1));
});

test('clusters: chains neighbours closer than minPx, keeps rows apart', () => {
    const items = [
        { key: 'a', lane: 'base', row: 0, startMs: 0 },
        { key: 'b', lane: 'base', row: 0, startMs: 10 },
        { key: 'c', lane: 'base', row: 0, startMs: 20 },
        { key: 'd', lane: 'base', row: 0, startMs: 50 },
        { key: 'e', lane: 'fx', row: 0, startMs: 0 },
        { key: 'f', lane: 'fx', row: 1, startMs: 0 },
    ];
    const groups = TL.clusters(items, ms => ms, 15);
    assert.deepEqual(groups.map(g => g.keys), [['a', 'b', 'c'], ['d'], ['e'], ['f']]);
});

test('leadOf: the last selected member, else the last one', () => {
    assert.equal(TL.leadOf(['a', 'b', 'c'], () => false), 'c');
    assert.equal(TL.leadOf(['a', 'b', 'c'], k => k === 'a'), 'a');
    assert.equal(TL.leadOf(['a', 'b', 'c'], k => k !== 'c'), 'b');
});

test('layout: a stop with a fade-out has a tail, and its row stays taken until the fade ends', () => {
    const cues = [
        { key: 'a', at_ms: 0, action: 'start_effect', parameters: { effect: 'Storm' } },
        { key: 's', at_ms: 1000, action: 'stop_effect', parameters: { fade_ms: 18000 } },
        { key: 'b', at_ms: 5000, action: 'start_effect', parameters: { effect: 'Rain' } },
        { key: 'c', at_ms: 20000, action: 'start_effect', parameters: { effect: 'Sun' } },
    ];
    const { items } = TL.layout(cues, 30000);
    const by = Object.fromEntries(items.map(it => [it.key, it]));
    assert.equal(by.s.tailMs, 18000);
    assert.equal(by.s.row, by.a.row);
    assert.notEqual(by.b.row, by.s.row);          // starts inside the fade: not drawn over the tail
    assert.equal(by.c.row, by.s.row);             // after it: the row is free again
    assert.equal(TL.layout([{ key: 'x', at_ms: 0, action: 'stop_effect', parameters: {} }], 100).items[0].tailMs, 0);
});
