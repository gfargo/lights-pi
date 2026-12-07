/*
 * Lane layout for the cue list timeline.
 *
 * The timeline has one base lane for the look (scenes, palettes, blackouts
 * and any other one-shot action): each of those holds until the next one.
 * Things that run alongside the look (effects, chases, audio react) get
 * rows of their own underneath, so a running effect never hides the looks
 * that change under it. A start cue is a span that lasts until the cue that
 * stops it; overlapping spans go in separate rows. Stop cues are markers,
 * drawn in the row of the span they end.
 *
 * Cues a few pixels apart can't each be drawn at the current zoom, so
 * clusters() groups them; the editor shows one block and a "N cues" badge
 * that lists the rest.
 *
 * Pure: no DOM, no network. Loaded by templates/index.html as
 * window.TimelineLanes, and by tests/js/timeline_lanes.test.js under node.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.TimelineLanes = api;
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    // action → [family, 'start' | 'stop']
    const SIDE = {
        start_effect: ['effect', 'start'],
        stop_effect: ['effect', 'stop'],
        start_chase: ['chase', 'start'],
        stop_chase: ['chase', 'stop'],
        audio_react: ['audio', 'start'],
        audio_react_stop: ['audio', 'stop'],
    };
    const PARAM = { effect: 'effect', chase: 'chase' };

    /** 'base' for cues in the look lane, 'fx' for effect / chase / audio react cues. */
    function laneOf(action) {
        return SIDE[action] ? 'fx' : 'base';
    }

    // What a start or stop cue refers to: a lower-case name, or null for "all of them".
    function targetOf(cue, family) {
        if (family === 'audio') return null;
        const p = cue.parameters || {};
        const ref = p[PARAM[family]] != null ? p[PARAM[family]] : (p.name != null ? p.name : p.id);
        if (ref == null) return null;
        const s = String(ref).trim().toLowerCase();
        return s === '' || s === 'all' ? null : s;
    }

    // A stop cue's fade-out in ms (parameters.fade_ms), 0 when it has none.
    function fadeOf(cue) {
        const f = Number((cue.parameters || {}).fade_ms);
        return Number.isFinite(f) && f > 0 ? f : 0;
    }

    /**
     * cues: [{ key, at_ms, action, parameters }] in time order (ties in list order).
     * totalMs: where spans that never stop end (the end of the timeline).
     *
     * Returns { items, fxRows }. items line up with cues:
     *   { key, lane: 'base'|'fx', row, startMs, endMs, marker, tailMs, closes: [keys], closedBy }
     * Base cues end where the next base cue starts (or totalMs). An fx start
     * ends at the stop that matches it, a restart of the same effect or chase,
     * or for audio react the next audio react cue; never-stopped spans end at
     * totalMs. Stops are zero-length markers (endMs = startMs); closes lists
     * the starts they end; tailMs is a stop's fade-out (0 without one), drawn
 * after the marker, and the row stays taken until it's over. fxRows: how
 * many fx rows are needed.
     */
    function layout(cues, totalMs) {
        const items = cues.map((c) => ({
            key: c.key, lane: laneOf(c.action), row: 0, startMs: c.at_ms, endMs: c.at_ms,
            marker: !!(SIDE[c.action] && SIDE[c.action][1] === 'stop'), closes: [], closedBy: null,
            tailMs: c.action === 'stop_effect' ? fadeOf(c) : 0,
        }));

        // Base lane: each holds until the next base cue.
        let prevBase = null;
        items.forEach((it) => {
            if (it.lane !== 'base') return;
            if (prevBase) prevBase.endMs = it.startMs;
            prevBase = it;
        });
        if (prevBase) prevBase.endMs = Math.max(prevBase.startMs, totalMs);

        // Fx spans: pair starts with what ends them.
        const open = [];   // { item, family, target }
        cues.forEach((c, i) => {
            const side = SIDE[c.action];
            if (!side) return;
            const [family, what] = side;
            const target = targetOf(c, family);
            const it = items[i];
            for (let j = open.length - 1; j >= 0; j--) {
                const o = open[j];
                if (o.family !== family) continue;
                const hit = what === 'stop'
                    ? (target == null || o.target == null || o.target === target)
                    : (family === 'audio' || (o.target != null && o.target === target));
                if (!hit) continue;
                o.item.endMs = it.startMs;
                if (what === 'stop') { o.item.closedBy = it.key; it.closes.unshift(o.item.key); }
                open.splice(j, 1);
            }
            if (what === 'start') open.push({ item: it, family, target });
        });
        open.forEach((o) => { o.item.endMs = Math.max(o.item.startMs, totalMs); });

        // Rows: first row that's free when the item starts. A stop goes in the
        // row of the span it ends when it can, so the two read as a pair.
        const rowEnd = [];
        const rowOfKey = new Map();
        items.forEach((it) => {
            if (it.lane !== 'fx') return;
            let row = -1;
            if (it.marker && it.closes.length) {
                const pref = Math.min(...it.closes.map((k) => rowOfKey.get(k)));
                if (rowEnd[pref] <= it.startMs) row = pref;
            }
            if (row < 0) row = rowEnd.findIndex((end) => end <= it.startMs);
            if (row < 0) { row = rowEnd.length; rowEnd.push(-Infinity); }
            it.row = row;
            rowOfKey.set(it.key, row);
            rowEnd[row] = Math.max(rowEnd[row], it.marker ? it.startMs + it.tailMs : it.endMs);
        });

        return { items, fxRows: rowEnd.length };
    }

    /**
     * Groups items in the same lane and row whose starts are closer than
     * minPx at the current zoom, chaining (a, b, c each minPx apart from the
     * one before are one group). xOf(ms) → px. Returns groups in time order
     * per row: [{ lane, row, keys: [...] }]; a lone item is a group of one.
     */
    function clusters(items, xOf, minPx) {
        const byRow = new Map();
        items.forEach((it, i) => {
            const id = `${it.lane}:${it.row}`;
            if (!byRow.has(id)) byRow.set(id, []);
            byRow.get(id).push({ it, i });
        });
        const out = [];
        for (const list of byRow.values()) {
            list.sort((a, b) => (a.it.startMs - b.it.startMs) || (a.i - b.i));
            let cur = null, lastX = null;
            for (const { it } of list) {
                const x = xOf(it.startMs);
                if (cur && x - lastX < minPx) cur.keys.push(it.key);
                else { cur = { lane: it.lane, row: it.row, keys: [it.key] }; out.push(cur); }
                lastX = x;
            }
        }
        return out;
    }

    /**
     * Which member of a group to draw: the last selected one, so whatever
     * the user picked (from the list, [ ] stepping) is the block they can
     * drag; else the last in time, the one whose look holds.
     */
    function leadOf(keys, isSelected) {
        for (let i = keys.length - 1; i >= 0; i--) if (isSelected(keys[i])) return keys[i];
        return keys[keys.length - 1];
    }

    return { laneOf, layout, clusters, leadOf };
});
